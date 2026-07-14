#!/usr/bin/env python3
"""
cowrie — zero-dep process crash-watcher
========================================

Run any command under `cowrie` and get a structured crash report the moment
it dies. No infra, no agent, no daemon — just a single stdlib Python file
that runs your process, tails its output, and prints a JSON crash span on
non-zero exit or signal.

USAGE
    python cowrie.py --tail 200 -- ./my_server --port 8080
    python cowrie.py --json -- python -c "import sys; sys.exit(2)"
    python cowrie.py -- ./long_job.sh

OUTPUT
    A single line on stdout, AFTER the child exits:

        exit_code: int or None
        signal: int or None (POSIX only)
        signal_name: "SIGSEGV" or "" (POSIX only)
        command: ["./my_server", "--port", "8080"]
        uptime_s: float
        tail_stdout: ["last", "N", "lines", "..."]
        tail_stderr: ["last", "N", "lines", "..."]
        peak_rss_kb: int (Linux /proc)
        peak_cpu_pct: float (Linux /proc)
        crashed: bool  (true if exit code != 0 OR killed by signal)
        reason: "exit 2" | "SIGSEGV" | "" (only set if crashed)

WHY
    You have a long-running service and want to know *what* happened the
    moment it died, without shipping a 50 MB observability agent. Run it
    under cowrie in a systemd unit, k8s pod, or a shell loop, and you get
    a single JSON line per failure that fits in a log aggregator, an
    alert, a CI artifact, or a SIEM.

STDLIB ONLY
    subprocess, threading, queue, signal, time, json, os, sys, argparse.
    Works on Linux and macOS. Peak RSS and CPU are read from /proc when
    available; otherwise reported as None.

Test: python tests/test_cowrie.py
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from typing import Deque, Dict, List, Optional


# Module-level emit/warn so tests can patch them.
_emit = print  # type: ignore[assignment]
_warn = print  # type: ignore[assignment]


# --------------------------------------------------------------------- tail --


class _LineBuffer:
    """Thread-safe bounded FIFO of lines per stream."""
    def __init__(self, capacity: int) -> None:
        self._cap = capacity
        self._buf: Deque[str] = deque(maxlen=capacity)
        self._lock = threading.Lock()

    def push(self, line: str) -> None:
        with self._lock:
            self._buf.append(line)

    def snapshot(self) -> List[str]:
        with self._lock:
            return list(self._buf)


class _Reader(threading.Thread):
    """Reads lines from a stream and pushes them into a buffer. Stops on EOF."""
    def __init__(self, stream, buf: _LineBuffer) -> None:
        super().__init__(daemon=True, name="cowrie-reader")
        self._stream = stream
        self._buf = buf

    def run(self) -> None:
        try:
            for line in self._stream:
                # strip trailing newlines but keep content
                self._buf.push(line.rstrip("\n").rstrip("\r"))
        except (ValueError, OSError):
            # stream was closed under us
            pass


# ---------------------------------------------------------- /proc resource --


def _read_status_kb(pid: int) -> Optional[int]:
    """Peak RSS in KB from /proc/<pid>/status (VmHMP). Returns None if unavailable."""
    try:
        with open(f"/proc/{pid}/status", "r") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _read_stat_fields(pid: int) -> Optional[Dict[str, int]]:
    """Read /proc/<pid>/stat and return (utime, stime) in clock ticks, or None."""
    try:
        with open(f"/proc/{pid}/stat", "r") as f:
            data = f.read()
        # the comm field is parenthesized and may contain spaces, so we
        # find the LAST ')' to split safely
        close = data.rfind(")")
        if close < 0:
            return None
        rest = data[close + 1:].split()
        # field 12 = utime, 13 = stime (1-indexed) -> 11, 12 in 0-indexed post-paren
        utime = int(rest[11])
        stime = int(rest[12])
        return {"utime": utime, "stime": stime}
    except (OSError, ValueError, IndexError):
        return None


def _poll_resources(pid: int, stop_evt: threading.Event, interval: float,
                    out: Dict[str, Optional[float]]) -> None:
    """Background poller that samples /proc every `interval` seconds.
    Records peak RSS and peak CPU% (per-interval, not lifetime)."""
    clk_tck = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    last = _read_stat_fields(pid)
    last_t = time.monotonic()
    peak_cpu = 0.0
    peak_rss: Optional[int] = None
    while not stop_evt.is_set():
        time.sleep(interval)
        cur = _read_stat_fields(pid)
        cur_t = time.monotonic()
        rss = _read_status_kb(pid)
        if rss is not None and (peak_rss is None or rss > peak_rss):
            peak_rss = rss
        if last and cur:
            dt = cur_t - last_t
            if dt > 0:
                dcpu = (cur["utime"] - last["utime"]) + (cur["stime"] - last["stime"])
                pct = 100.0 * dcpu / (dt * clk_tck)
                if pct > peak_cpu:
                    peak_cpu = pct
        last, last_t = cur, cur_t
    out["peak_rss_kb"] = peak_rss
    out["peak_cpu_pct"] = round(peak_cpu, 2)


# --------------------------------------------------------------- main run --


def run(cmd: List[str], tail_lines: int = 50, poll_interval: float = 0.1,
        forward_signals: bool = True, timeout: Optional[float] = None) -> int:
    """Spawn `cmd`, follow it, return its exit code (or 128+N for signal)."""
    started = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,  # line buffered
    )

    out_buf = _LineBuffer(tail_lines)
    err_buf = _LineBuffer(tail_lines)
    _Reader(proc.stdout, out_buf).start()
    _Reader(proc.stderr, err_buf).start()

    res: Dict[str, Optional[float]] = {"peak_rss_kb": None, "peak_cpu_pct": None}
    stop_evt = threading.Event()
    poller = threading.Thread(
        target=_poll_resources,
        args=(proc.pid, stop_evt, poll_interval, res),
        daemon=True, name="cowrie-poller",
    )
    poller.start()

    # Propagate Ctrl-C / SIGTERM to the child so it gets a chance to clean up.
    parent_pgid = os.getpgrp() if hasattr(os, "getpgrp") else None
    if forward_signals and parent_pgid is not None:
        try:
            os.setpgid(proc.pid, proc.pid)
        except OSError:
            pass

    def _forward(signum, _frame):
        try:
            proc.send_signal(signum)
        except (OSError, ProcessLookupError):
            pass

    installed_sigs = []
    if forward_signals:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            try:
                signal.signal(sig, _forward)
                installed_sigs.append(sig)
            except (ValueError, OSError):
                # SIGTERM/SIGHUP may not be installable from a non-main thread
                pass

    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    finally:
        stop_evt.set()
        poller.join(timeout=2.0)
        for sig in installed_sigs:
            try:
                signal.signal(sig, signal.SIG_DFL)
            except (ValueError, OSError):
                pass

    # wait a beat for the readers to drain whatever is in the pipe
    time.sleep(0.05)

    elapsed = time.monotonic() - started
    rc = proc.returncode

    # Decode signal-style returncode: on POSIX, a negative returncode means
    # the child was killed by signal N (-N). On Linux specifically, 128+N is
    # the shell convention but Popen.returncode uses the negative form.
    sig_num: Optional[int] = None
    sig_name: str = ""
    if rc is not None and rc < 0:
        sig_num = -rc
        try:
            sig_name = signal.Signals(sig_num).name
        except ValueError:
            sig_name = f"SIG{sig_num}"

    crashed = (rc is None) or (rc != 0)
    reason = ""
    if rc is None:
        reason = "killed (no return code)"
    elif sig_num is not None:
        reason = sig_name or f"signal {sig_num}"
    elif rc != 0:
        reason = f"exit {rc}"

    report = {
        "exit_code": rc if sig_num is None else None,
        "signal": sig_num,
        "signal_name": sig_name,
        "command": cmd,
        "uptime_s": round(elapsed, 3),
        "tail_stdout": out_buf.snapshot(),
        "tail_stderr": err_buf.snapshot(),
        "peak_rss_kb": res["peak_rss_kb"],
        "peak_cpu_pct": res["peak_cpu_pct"],
        "crashed": crashed,
        "reason": reason,
    }
    _emit(json.dumps(report, indent=None, separators=(",", ":")))
    return 0 if not crashed else 1


# --------------------------------------------------------------------- cli --


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cowrie",
        description="Run a command and emit a JSON crash report when it dies.",
    )
    p.add_argument("--tail", type=int, default=200,
                   help="lines of stdout/stderr to retain (default: 200)")
    p.add_argument("--poll-interval", type=float, default=1.0,
                   help="seconds between /proc samples (default: 1.0)")
    p.add_argument("--no-forward-signals", action="store_true",
                   help="do not forward SIGINT/SIGTERM/SIGHUP to child")
    p.add_argument("--timeout", type=float, default=None,
                   help="kill child after N seconds (default: no timeout)")
    p.add_argument("command", nargs=argparse.REMAINDER,
                   help="command to run (after --)")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    if not args.command or args.command[0] == "--":
        # argparse leaves the literal "--" in the list; strip it
        cmd = args.command[1:] if args.command and args.command[0] == "--" else args.command
    else:
        cmd = args.command
    if not cmd:
        _warn("cowrie: no command given. usage: cowrie --tail 200 -- <cmd> [args...]",
              file=sys.stderr)
        return 2
    return run(
        cmd=cmd,
        tail_lines=args.tail,
        poll_interval=args.poll_interval,
        forward_signals=not args.no_forward_signals,
        timeout=args.timeout,
    )


if __name__ == "__main__":
    sys.exit(main())
