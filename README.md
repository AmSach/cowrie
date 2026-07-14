# cowrie

A zero-dependency process crash-watcher in a single stdlib Python file.

Run any command under `cowrie` and get a structured crash report the moment it dies.
No infrastructure, no agent, no daemon — just `python cowrie.py -- <your command>`.

```bash
$ python cowrie.py --tail 50 -- ./my_server --port 8080 &
{"exit_code":139,"signal":11,"signal_name":"SIGSEGV","command":["./my_server","--port","8080"],"uptime_s":312.4,"tail_stdout":["[info] listening on :8080","[info] got request /healthz"],"tail_stderr":["Traceback (most recent call last):","  File \"my_server.py\", line 47, in ...","SegmentationFault"],"peak_rss_kb":24180,"peak_cpu_pct":62.4,"crashed":true,"reason":"SIGSEGV"}
```

## What it does

* Spawns your command as a child process
* Tails its stdout and stderr in separate bounded ring buffers (default: 200 lines each)
* Polls `/proc/<pid>/status` and `/proc/<pid>/stat` once per second for peak RSS and peak CPU%
* Forwards `SIGINT` / `SIGTERM` / `SIGHUP` to the child so it can shut down cleanly
* Reports the exit code (or POSIX signal name) and the last N lines of each stream as one JSON line
* Exits 0 if the child exited cleanly, 1 if it crashed

The JSON is a single line on stdout — it pipes straight into `jq`, a log shipper, an
alert, or a CI artifact.

## Why

You have a long-running service and you want to know *what* happened the moment it died,
without shipping a 50 MB observability agent. Run it under `cowrie` in a systemd unit,
a k8s pod, or a shell loop, and you get one JSON span per failure.

It's also handy in CI: run a flaky test under `cowrie --tail 500 --` and you'll get
the failing test's last 500 lines of output as a structured blob you can post as a
PR comment.

## Install

It's one file. Copy it where you want, or `pip install` it from this repo:

```bash
pip install git+https://github.com/AmSach/cowrie.git
cowrie --tail 100 -- ./my_binary
```

## CLI

```
cowrie --tail 200 -- <command> [args...]
cowrie --tail 50 --timeout 60 -- ./server.py
cowrie --no-forward-signals -- ./batch_job.sh
```

| Flag | Default | What it does |
|------|---------|--------------|
| `--tail N` | 200 | Lines of each stream to retain |
| `--poll-interval S` | 1.0 | Seconds between `/proc` samples |
| `--timeout S` | none | Kill child after N seconds |
| `--no-forward-signals` | off | Don't pass SIGINT/SIGTERM/SIGHUP to child |

## Output format

```json
{
  "exit_code": 139,
  "signal": 11,
  "signal_name": "SIGSEGV",
  "command": ["./my_server", "--port", "8080"],
  "uptime_s": 312.4,
  "tail_stdout": ["...", "..."],
  "tail_stderr": ["...", "..."],
  "peak_rss_kb": 24180,
  "peak_cpu_pct": 62.4,
  "crashed": true,
  "reason": "SIGSEGV"
}
```

* `exit_code` is `null` if the child was killed by a signal
* `signal` and `signal_name` are populated only on POSIX for signal-style terminations
* `peak_rss_kb` and `peak_cpu_pct` are `null` on macOS / Windows (no `/proc`)

## Stdlib only

`subprocess`, `threading`, `queue`, `signal`, `time`, `json`, `os`, `sys`, `argparse`.
Works on Linux and macOS. Windows is unsupported (`/proc` is needed for the resource
fields; the rest will work but the resource numbers will be `null`).

## Testing

```bash
python tests/test_cowrie.py
```

15 tests, no fixtures, no network, no deps. Runs in under 2 seconds.
