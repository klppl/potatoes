"""Build-time check: only worker.py may contain code that deletes, moves or overwrites files.

Runs in the Docker build (see Dockerfile), so an image with delete code anywhere
else in the app fails to build.
"""
import re
import sys
from pathlib import Path

ALLOWED = {"worker.py", "check_delete_isolation.py"}
FORBIDDEN = re.compile(
    r"\b(unlink|rmtree|rmdir|removedirs|os\.remove|os\.replace|os\.rename|truncate|move)\s*\("
    r"|\.rename\s*\(|\.replace\s*\(\s*[A-Za-z_]*(path|dest|target|ROOT)"
    r"|open\([^)]*['\"][wa]b?\+?['\"]"
    r"|\.save\s*\("
)

problems = []
for source in sorted(Path(__file__).parent.glob("*.py")):
    if source.name in ALLOWED:
        continue
    for number, line in enumerate(source.read_text().splitlines(), 1):
        if FORBIDDEN.search(line):
            problems.append(f"{source.name}:{number}: {line.strip()}")

if problems:
    print("Delete, move or overwrite code found outside worker.py:", *problems, sep="\n  ")
    sys.exit(1)
print("ok: only worker.py can delete files or folders")
