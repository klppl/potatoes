"""Container entry point: runs the web app and the cleanup worker side by side.

If either process exits, the other is stopped and the container exits, so Docker's
restart policy brings both back.
"""
import signal
import subprocess
import sys
import time

procs = [
    subprocess.Popen([sys.executable, "worker.py"]),
    subprocess.Popen([sys.executable, "app.py"]),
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
print(f"[run] {exited.args[1]} exited with code {exited.returncode}; stopping the container", flush=True)
for p in procs:
    if p.poll() is None:
        p.terminate()
sys.exit(exited.returncode or 1)
