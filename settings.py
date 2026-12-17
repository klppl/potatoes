"""Options, set in the Options dialog or fixed by an environment variable.

An environment variable always wins, and the dialog shows that option greyed out. Otherwise the
value saved from the dialog (in the database) applies, or else the default. Values are read
from the database each time, so the web app and the worker see a change at once.
"""
import os
from dataclasses import dataclass

import db


@dataclass(frozen=True)
class Option:
    key: str
    env: str
    kind: str          # "number" or "switch"
    default: float | bool
    label: str
    help: str
    unit: str = ""
    minimum: float = 0
    maximum: float = 0
    step: float = 1


OPTIONS = [
    Option("delete_delay_hours", "POTATO_DELETE_DELAY_HOURS", "number", 8, "Delete after",
           "How long deleted items wait in the trash before the worker removes them. "
           "Items already in the trash follow the new time.", "hours", 0, 720, 0.5),
    Option("read_only", "POTATO_READ_ONLY", "switch", False, "Read-only mode",
           "No uploads, new folders, copies, moves or deletes. The worker pauses too; "
           "nothing in the trash is removed until you turn this off."),
    Option("session_days", "POTATO_SESSION_DAYS", "number", 30, "Stay signed in for",
           "How long a sign-in lasts on each device.", "days", 1, 365, 1),
    Option("history_days", "POTATO_HISTORY_DAYS", "number", 30, "Keep history for",
           "How long the Log page and the lists of finished jobs keep their entries.", "days", 1, 365, 1),
]
BY_KEY = {o.key: o for o in OPTIONS}
TRUE, FALSE = {"1", "true", "yes", "on"}, {"0", "false", "no", "off", ""}


def parse(option: Option, raw) -> float | bool:
    """A valid value for the option, or ValueError."""
    if option.kind == "switch":
        text = str(raw).strip().lower()
        if text in TRUE:
            return True
        if text in FALSE:
            return False
        raise ValueError(f"{option.label}: use on or off")
    try:
        value = float(str(raw).strip())
    except ValueError:
        raise ValueError(f"{option.label}: not a number") from None
    if not option.minimum <= value <= option.maximum:
        raise ValueError(f"{option.label}: use {option.minimum:g} to {option.maximum:g} {option.unit}")
    return value


def from_env(option: Option):
    """The option's value from its environment variable, or None when unset or not valid."""
    raw = os.environ.get(option.env)
    if raw is None or raw.strip() == "":
        return None
    try:
        return parse(option, raw)
    except ValueError:
        return None  # reported by problems()


def current() -> list[dict]:
    """Every option with its value and where that value comes from: env, saved or default."""
    saved = db.read_settings()
    result = []
    for option in OPTIONS:
        value, source = from_env(option), "env"
        if value is None:
            value, source = option.default, "default"
            if option.key in saved:
                try:
                    value, source = parse(option, saved[option.key]), "saved"
                except ValueError:
                    pass
        result.append({"option": option, "value": value, "source": source})
    return result


def get(key: str):
    option = BY_KEY[key]
    value = from_env(option)
    if value is not None:
        return value
    saved = db.read_settings().get(key)
    if saved is not None:
        try:
            return parse(option, saved)
        except ValueError:
            pass
    return option.default


def delete_delay() -> int:
    """Seconds a deleted item waits before the worker removes it."""
    return int(get("delete_delay_hours") * 3600)


def problems() -> list[str]:
    """Environment variables that are set but not valid (they are ignored)."""
    found = []
    for option in OPTIONS:
        raw = os.environ.get(option.env)
        if raw is not None and raw.strip() and from_env(option) is None:
            found.append(f"{option.env}={raw!r} is not valid ({parse_error(option, raw)}); ignoring it")
    return found


def parse_error(option: Option, raw: str) -> str:
    try:
        parse(option, raw)
        return ""
    except ValueError as exc:
        return str(exc)
