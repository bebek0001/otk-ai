"""Smoke-test the frozen GUI executable's stdin/stdout worker protocol."""
import json
import subprocess
import sys


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: smoke_frozen_worker.py <exe>")
    process = subprocess.Popen(
        [sys.argv[1], "--kompas-worker"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", bufsize=1,
    )
    try:
        stdout, stderr = process.communicate(
            json.dumps({"id": 1, "cmd": "quit"}) + "\n", timeout=20
        )
    except subprocess.TimeoutExpired:
        process.kill()
        raise RuntimeError("Frozen KOMPAS worker did not answer the quit request")
    lines = [line for line in stdout.splitlines() if line.strip()]
    if process.returncode != 0:
        raise RuntimeError(f"Frozen KOMPAS worker exited {process.returncode}: {stderr[-2000:]}")
    if not lines:
        raise RuntimeError(f"Frozen KOMPAS worker returned no protocol response: {stderr[-2000:]}")
    response = json.loads(lines[0])
    if response.get("id") != 1:
        raise RuntimeError(f"Unexpected frozen worker response: {response!r}")


if __name__ == "__main__":
    main()
