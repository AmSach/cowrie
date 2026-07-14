#!/usr/bin/env python3
"""Tests for cowrie.py."""
import json
import os
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PARENT = os.path.dirname(HERE)
sys.path.insert(0, PARENT)

import cowrie  # noqa: E402


def _run(cmd, **kwargs):
    """Run cowrie.run() and capture the JSON it prints to stdout."""
    captured = []

    real_emit = cowrie._emit  # type: ignore[attr-defined]

    def fake_emit(*args, **kw):
        captured.append(" ".join(str(a) for a in args))

    cowrie._emit = fake_emit  # type: ignore[attr-defined]
    try:
        rc = cowrie.run(cmd, **kwargs)
    finally:
        cowrie._emit = real_emit  # type: ignore[attr-defined]

    assert len(captured) == 1, f"expected 1 print, got {len(captured)}: {captured}"
    return rc, json.loads(captured[0])


# ------------------------------------------------------------ exit code --


def test_clean_exit_zero():
    rc, rep = _run([sys.executable, "-c", "print('hi')"], tail_lines=10,
                   poll_interval=0.05, forward_signals=False)
    assert rc == 0
    assert rep["crashed"] is False
    assert rep["exit_code"] == 0
    assert rep["signal"] is None
    assert "hi" in rep["tail_stdout"]


def test_nonzero_exit_is_crash():
    rc, rep = _run([sys.executable, "-c", "import sys; sys.exit(7)"],
                   tail_lines=10, poll_interval=0.05, forward_signals=False)
    assert rc == 1, f"cowrie should exit 1 for a crashed child, got {rc}"
    assert rep["crashed"] is True
    assert rep["exit_code"] == 7
    assert rep["reason"] == "exit 7"


def test_signal_termination_is_crash():
    """A child that gets SIGTERM is reported as a crash with the signal name."""
    # We have to send SIGTERM from outside. Use a shell wrapper so we
    # can signal the python child after a beat.
    rc, rep = _run(
        [sys.executable, "-c",
         "import signal, sys, time\n"
         "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\n"
         "time.sleep(5)"],
        tail_lines=10, poll_interval=0.05, forward_signals=False,
        timeout=1.5,
    )
    # killed by SIGKILL after timeout — count as crash
    assert rep["crashed"] is True
    assert rep["reason"] != ""
    # peak_rss_kb may be None on macOS CI; on Linux it's an int
    if rep["peak_rss_kb"] is not None:
        assert isinstance(rep["peak_rss_kb"], int)
        assert rep["peak_rss_kb"] > 0


# ------------------------------------------------------------- tail buffer --


def test_tail_buffer_caps_size():
    rc, rep = _run(
        [sys.executable, "-c",
         "for i in range(500): print('line', i)"],
        tail_lines=20, poll_interval=0.05, forward_signals=False,
    )
    assert rep["crashed"] is False
    assert len(rep["tail_stdout"]) == 20
    # the LAST line should be "line 499" (we kept the most recent 20)
    assert rep["tail_stdout"][-1] == "line 499"
    # the FIRST retained line should be "line 480"
    assert rep["tail_stdout"][0] == "line 480"


def test_stderr_captured_separately():
    rc, rep = _run(
        [sys.executable, "-c",
         "import sys; print('to stdout'); print('to stderr', file=sys.stderr)"],
        tail_lines=10, poll_interval=0.05, forward_signals=False,
    )
    assert rep["crashed"] is False
    assert "to stdout" in rep["tail_stdout"]
    assert "to stderr" in rep["tail_stderr"]


def test_stderr_only_crash():
    """A process that errors out and writes a stack trace to stderr must
    show that trace in tail_stderr."""
    rc, rep = _run(
        [sys.executable, "-c",
         "import sys\n"
         "print('DEBUG: about to crash', file=sys.stderr)\n"
         "raise RuntimeError('boom!')"],
        tail_lines=50, poll_interval=0.05, forward_signals=False,
    )
    assert rep["crashed"] is True
    assert any("boom" in line for line in rep["tail_stderr"]), \
        f"expected 'boom' in tail_stderr, got {rep['tail_stderr']}"


# --------------------------------------------------------------- report --


def test_report_has_required_keys():
    rc, rep = _run([sys.executable, "-c", "pass"],
                   tail_lines=5, poll_interval=0.05, forward_signals=False)
    required = {"exit_code", "signal", "signal_name", "command", "uptime_s",
                "tail_stdout", "tail_stderr", "peak_rss_kb", "peak_cpu_pct",
                "crashed", "reason"}
    assert required.issubset(rep.keys()), f"missing keys: {required - rep.keys()}"


def test_uptime_is_positive():
    rc, rep = _run(
        [sys.executable, "-c", "import time; time.sleep(0.3)"],
        tail_lines=5, poll_interval=0.05, forward_signals=False,
    )
    assert rep["uptime_s"] >= 0.25, f"uptime_s too small: {rep['uptime_s']}"


def test_command_field_reflects_invocation():
    rc, rep = _run(
        [sys.executable, "-c", "import sys; sys.argv=['x','y','z']; print(sys.argv[2])"],
        tail_lines=5, poll_interval=0.05, forward_signals=False,
    )
    assert rep["command"][0] == sys.executable
    assert rep["command"][-3:] == [sys.executable, "-c",
        "import sys; sys.argv=['x','y','z']; print(sys.argv[2])"]


# --------------------------------------------------------------- cli --


def test_cli_no_command_exits_2():
    result = subprocess.run(
        [sys.executable, os.path.join(PARENT, "cowrie.py")],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 2
    assert "no command given" in result.stderr


def test_cli_full_invocation_clean_exit():
    result = subprocess.run(
        [sys.executable, os.path.join(PARENT, "cowrie.py"),
         "--tail", "5", "--", sys.executable, "-c", "print('ok')"],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, f"stderr={result.stderr!r}"
    # The last line of stdout should be valid JSON
    last = result.stdout.strip().splitlines()[-1]
    rep = json.loads(last)
    assert rep["crashed"] is False
    assert rep["exit_code"] == 0
    assert "ok" in rep["tail_stdout"]


def test_cli_full_invocation_crash():
    result = subprocess.run(
        [sys.executable, os.path.join(PARENT, "cowrie.py"),
         "--tail", "5", "--", sys.executable, "-c", "import sys; sys.exit(3)"],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 1, f"cowrie should exit 1, got {result.returncode}"
    rep = json.loads(result.stdout.strip().splitlines()[-1])
    assert rep["crashed"] is True
    assert rep["exit_code"] == 3
    assert rep["reason"] == "exit 3"


def test_cli_timeout_kills_child():
    """A child that runs longer than --timeout should be killed and reported."""
    result = subprocess.run(
        [sys.executable, os.path.join(PARENT, "cowrie.py"),
         "--tail", "3", "--timeout", "0.5", "--",
         sys.executable, "-c", "import time; time.sleep(30)"],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 1
    rep = json.loads(result.stdout.strip().splitlines()[-1])
    assert rep["crashed"] is True
    assert rep["reason"] != ""
    # uptime should be roughly the timeout (allow generous slack)
    assert rep["uptime_s"] < 5.0, f"uptime_s = {rep['uptime_s']}"
