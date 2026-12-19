"""Which folders are mounted volumes. Reads only; changes nothing."""
import re
from pathlib import Path


def mounts() -> set[str]:
    """Every mount point in the container. Read once per page: asking about each folder is slow."""
    with open("/proc/self/mountinfo", encoding="utf-8") as f:
        # Spaces and such are written as octal, as in /data/My\040Movies.
        return {re.sub(r"\\(\d{3})", lambda m: chr(int(m[1], 8)), line.split()[4]) for line in f}


def has_volume(path: Path, mounted: set[str] | None = None) -> bool:
    """Whether a folder is a mounted volume or has one somewhere inside. Deleting or moving it would
    reach into that volume, so potato refuses."""
    own = str(path)
    return any(m == own or m.startswith(own + "/") for m in (mounts() if mounted is None else mounted))
