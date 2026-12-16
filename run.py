"""Container entry point: runs the web app and the cleanup worker side by side.

If either process exits, the other is stopped and the container exits, so Docker's
restart policy brings both back.
"""
import signal
import subprocess
import sys
import time

# One gunicorn process keeps the sign-in lockout counts in one place; its threads serve
# requests side by side, so a long upload or a playing video doesn't hold up the rest.
# Extra gunicorn options can be given in GUNICORN_CMD_ARGS.
WEB = [
    sys.executable, "-m", "gunicorn", "app:app",
    "--bind", "0.0.0.0:5000",
    "--workers", "1",
    "--worker-class", "gthread",
    "--threads", "16",
    "--timeout", "60",
    "--graceful-timeout", "10",
    "--worker-tmp-dir", "/dev/shm",
    "--access-logfile", "-",
]

procs = [
    subprocess.Popen([sys.executable, "worker.py"]),
    subprocess.Popen(WEB),
]


def stop(*_):
    for p in procs:
        if p.poll() is None:
            p.terminate()
    for p in procs:
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
    sys.exit(0)


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)

while all(p.poll() is None for p in procs):
    time.sleep(1)
exited = next(p for p in procs if p.poll() is not None)
print(f"[run] {exited.args[1] if len(exited.args) == 2 else 'gunicorn'} exited with code {exited.returncode}; stopping the container", flush=True)
for p in procs:
    if p.poll() is None:
        p.terminate()
sys.exit(exited.returncode or 1)
