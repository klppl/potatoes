"""Potato statistics: what the history in the database adds up to, for the Statistics page.

Reads only; changes nothing. The numbers come from two places: the running totals (db.stats), which
the line at the bottom of every page shows too, and the history (db.history), one short line per
video potato finished with. Both are written in the same transaction, so they agree, except for
videos shrunk before the history existed and no longer in the potato list: those are in the totals
only, and the page says so.
"""
from collections import Counter
from datetime import datetime

SOURCE_CODECS = {"h264": "H.264", "hevc": "HEVC", "av1": "AV1", "vp9": "VP9", "vp8": "VP8", "mpeg4": "MPEG-4",
                 "msmpeg4v3": "DivX 3", "mpeg2video": "MPEG-2", "mpeg1video": "MPEG-1", "vc1": "VC-1",
                 "wmv3": "WMV 9"}
TARGET_CODECS = {"x265": "x265", "av1": "AV1"}
# The rough share of a video's size potato saves, as the Least watched page guesses it.
ROUGH_SAVING = {"hevc": .10, "h265": .10, "av1": .10}
ROUGH_SAVING_OTHER = .35
GB = 1e9


def saved(row) -> int:
    return max((row["src_size"] or 0) - (row["new_size"] if row["new_size"] is not None else row["src_size"] or 0), 0)


def rough_saving(codec: str) -> float:
    return ROUGH_SAVING.get((codec or "").lower(), ROUGH_SAVING_OTHER)


def last_months(now: datetime, count: int = 12) -> list[tuple[int, int]]:
    """(year, month) of the last count months, oldest first, this month last."""
    months, year, month = [], now.year, now.month
    for _ in range(count):
        months.append((year, month))
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return months[::-1]


def _groups(done, key) -> list[dict]:
    found: dict[str, dict] = {}
    for row in done:
        group = found.setdefault(key(row), {"name": key(row), "count": 0, "saved": 0, "before": 0})
        group["count"] += 1
        group["saved"] += saved(row)
        group["before"] += row["src_size"] or 0
    for group in found.values():
        group["percent"] = round(100 * group["saved"] / group["before"]) if group["before"] else 0
    return sorted(found.values(), key=lambda g: (-g["saved"], g["name"].lower()))


def _codec_pair(row) -> str:
    source = SOURCE_CODECS.get(row["codec"] or "", (row["codec"] or "").upper() or "Unknown")
    return f"{source} → {TARGET_CODECS.get(row['target'] or '', 'unknown')}"


def _per_gb(rows) -> float | None:
    """Seconds per GB of original video, or None without anything to go on."""
    size = sum(r["src_size"] or 0 for r in rows)
    return sum(r["seconds"] for r in rows) / (size / GB) if size else None


def compute(rows, totals: dict, now: datetime | None = None, candidates: list[dict] | None = None) -> dict:
    """Everything the Statistics page shows. rows: db.history(); totals: db.stats(); candidates: the
    least-watched videos from the Tautulli cache, for the estimate (None leaves it out)."""
    now = now or datetime.now()
    done = [r for r in rows if r["status"] == "done"]
    count, total = totals.get("shrunk_count", 0), max(totals.get("saved_bytes", 0), 0)
    kept_saved, kept_before = sum(saved(r) for r in done), sum(r["src_size"] or 0 for r in done)
    result = {
        "count": count,
        "saved": total,
        "since": datetime.fromtimestamp(totals["created_at"]) if totals.get("created_at") else None,
        "percent": round(100 * kept_saved / kept_before) if kept_before else None,
        # Shrunk before the history was kept, and already gone from the potato list.
        "earlier_count": max(count - len(done), 0),
        "earlier_saved": max(total - kept_saved, 0),
    }

    by_month = Counter()
    for row in done:
        when = datetime.fromtimestamp(row["finished_at"])
        by_month[(when.year, when.month)] += saved(row)
    months = [{"year": y, "month": m, "label": datetime(y, m, 1).strftime("%b"), "saved": by_month[(y, m)]}
              for y, m in last_months(now)]
    top = max((m["saved"] for m in months), default=0)
    for i, month in enumerate(months):
        month["width"] = round(100 * month["saved"] / top, 1) if top else 0
        if i == 0 or month["month"] == 1:   # the year where it starts or changes
            month["label"] += f" {month['year']}"
    result["months"] = months
    result["months_saved"] = sum(m["saved"] for m in months)

    result["libraries"] = _groups(done, lambda r: r["library"] or "Home")
    result["codecs"] = _groups(done, _codec_pair)
    result["presets"] = _groups(done, lambda r: r["preset"] or "Unknown preset")
    result["biggest"] = [{"name": r["name"], "before": r["src_size"], "after": r["new_size"], "saved": saved(r),
                          "percent": round(100 * saved(r) / r["src_size"]) if r["src_size"] else 0}
                         for r in sorted(done, key=lambda r: (-saved(r), -r["finished_at"]))[:10]]

    outcomes = Counter(r["status"] for r in rows)
    result["skipped"], result["failed"], result["cancelled"] = outcomes["skipped"], outcomes["failed"], outcomes["cancelled"]
    reasons = Counter(r["reason"] for r in rows if r["status"] in ("skipped", "failed") and r["reason"])
    result["reasons"] = [{"text": text, "count": n} for text, n in reasons.most_common(5)]

    timed = [r for r in rows if r["seconds"] is not None]
    result["seconds"] = sum(r["seconds"] for r in timed)
    timed_done = [r for r in done if r["seconds"] is not None]
    result["per_gb"] = {kind: _per_gb([r for r in timed_done if r["encoder"] == kind]) for kind in ("gpu", "cpu")}

    if candidates:
        result["estimate"] = {"count": len(candidates),
                              "saved": round(sum(c["size"] * rough_saving(c.get("codec", "")) for c in candidates))}
    else:
        result["estimate"] = None
    return result


def duration(seconds: float) -> str:
    """A time span for people: 45 s, 12 min, 3 h 05 min, 2 days 4 h."""
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds} s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes:02d} min"
    days, hours = divmod(hours, 24)
    return f"{days} days {hours} h"
