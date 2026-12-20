"""Prints the README's table of POTATO_* variables, made from settings.py so none is left out.

    python3 dev/env-table.py

Paste the output over the table under "Configuration" in README.md. tests/test_readme.py fails
when a variable the code reads is missing from the README.
"""
import os
import re
import sys
from pathlib import Path

if not hasattr(os, "sched_getaffinity"):   # macOS: settings.py asks which CPUs it may use
    os.sched_getaffinity = lambda pid: set(range(os.cpu_count() or 1))
os.environ.setdefault("POTATO_DB", "/nonexistent/potato.db")   # nothing here opens the database
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import settings  # noqa: E402

# The variables outside settings.OPTIONS: (name, what it does, default).
REQUIRED = [("POTATO_PASSWORD", "The sign-in password. Without it potato stays locked. Changing it signs every "
                                "device out.", "required")]
TAUTULLI = {
    "tautulli_url": ("Tautulli's address as potato's container reaches it, including any base path.", "none"),
    "tautulli_api_key": ("Tautulli's API key (Settings → Web Interface). Set the URL with it.", "none"),
    "plex_paths": ("Where Plex's folders are in potato, separated by semicolons: "
                   "`/movies=/data/Movies;/tv=/data/TV`.", "none"),
    "tautulli_days": ("Leave out videos added in the last this many days. `0` includes them.", "`30`"),
    "tautulli_auto": ("`1` shrinks least-watched videos on its own: refreshes daily, tops up the queue hourly.",
                      "`0` (off)"),
    "tautulli_limit": ("How many videos automatic mode keeps queued, counting ones you queued yourself.", "`3`"),
    "tautulli_preset": ("The preset automatic mode uses: a preset's name or id.", "`x265-balanced`"),
}


def default(option) -> str:
    value = option.default
    if option.kind == "switch":
        return "`1` (on)" if value else "`0` (off)"
    if option.kind == "choice":
        others = [f"`{v}`" for v, _ in option.choices if v != value]
        return f"`{value}` (or {' or '.join(others)})"
    if option.kind == "cpus":
        return "all"
    if option.kind == "preset":
        return f"`{value}`"
    return f"`{value:g}` {option.unit}".strip()


def row(name: str, text: str, value: str) -> str:
    return f"| `{name}` | {text} | {value} |"


def main() -> None:
    missing = set(settings.TAUTULLI) - set(TAUTULLI)
    if missing:
        sys.exit(f"describe these Tautulli settings in dev/env-table.py: {', '.join(sorted(missing))}")
    lines = ["| Variable | What it does | Default |", "| --- | --- | --- |"]
    lines += [row(*item) for item in REQUIRED]
    for option in settings.OPTIONS:
        text = re.sub(r" \([\d,-]+\)", "", option.help)   # this machine's CPU numbers
        lines.append(row(option.env, f"**{option.label}.** {text}", default(option)))
    for key in settings.TAUTULLI:
        lines.append(row("POTATO_" + key.upper(), *TAUTULLI[key]))
    print("\n".join(lines))


if __name__ == "__main__":
    main()
