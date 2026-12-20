"""README.md: links and pictures that resolve, and every variable potato reads."""
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
README = (REPO / "README.md").read_text(encoding="utf-8")
CONFIGURATION = (REPO / "CONFIGURATION.md").read_text(encoding="utf-8")


def local_targets() -> list[str]:
    links = re.findall(r"\]\(([^)\s]+)\)", README) + re.findall(r'(?:src|href)="([^"]+)"', README)
    return sorted({t.split("#")[0] for t in links if not re.match(r"[a-z]+:", t) and not t.startswith("#")} - {""})


def test_links_and_pictures_resolve():
    targets = local_targets()
    assert "screenshots/tablet.png" in targets
    missing = [t for t in targets if not (REPO / t).exists()]
    assert missing == []


def test_every_screenshot_is_used_and_small():
    for picture in (REPO / "screenshots").glob("*.png"):
        assert f"screenshots/{picture.name}" in README, f"{picture.name} isn't used"
        assert picture.stat().st_size < 300_000, f"{picture.name} is too big"


def test_sections_the_links_point_to_exist():
    headings = {re.sub(r"[^\w\- ]", "", h).strip().lower().replace(" ", "-")
                for h in re.findall(r"^#+ (.+)$", README, re.MULTILINE)}
    for anchor in re.findall(r"\]\(#([^)]+)\)", README):
        assert anchor in headings


def test_every_variable_potato_reads_is_listed():
    found = set()
    for source in REPO.glob("*.py"):
        found |= set(re.findall(r"\bPOTATO_[A-Z0-9_]+[A-Z0-9]\b", source.read_text(encoding="utf-8")))
    import settings
    found |= {"POTATO_" + key.upper() for key in settings.TAUTULLI}
    found |= {option.env for option in settings.OPTIONS}
    missing = sorted(name for name in found if f"`{name}`" not in CONFIGURATION)
    assert missing == []


def test_the_variables_table_is_up_to_date():
    table = subprocess.run([sys.executable, str(REPO / "dev" / "env-table.py")], capture_output=True, text=True,
                           check=True).stdout
    for line in table.strip().splitlines():
        assert line in CONFIGURATION, f"run python3 dev/env-table.py and update CONFIGURATION.md: {line[:60]}"


# Private network addresses and Plex container mount names belong to someone's own server.
@pytest.mark.parametrize("pattern", [r"\b192\.168\.\d", r"\b10\.\d+\.\d+\.\d", r"\b172\.(1[6-9]|2\d|3[01])\.\d",
                                     r"PLEX_[A-Z]+\b(?<!PLEX_PATHS)"])
def test_nothing_from_a_particular_server(pattern):
    assert re.search(pattern, README + CONFIGURATION) is None
