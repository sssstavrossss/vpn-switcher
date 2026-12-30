"""The history as the page shows it: a sentence, one bar per day, and a list.

It joins what auto-fix tried (`AutoFix.events`) with everything else that
happened (`AutoFix.history`).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import IntEnum
from itertools import groupby

from app.autofix import AutoFix, Event, Kind, Outcome, duration
from app.history import Happened, Incident

DAYS = 90
LINES = 40


class Level(IntEnum):
    """How a day looks. The highest one of the day wins."""

    UNKNOWN = 0
    QUIET = 1
    CHANGE = 2
    TROUBLE = 3


@dataclass(frozen=True)
class Line:
    at: datetime
    until: datetime
    level: Level
    mark: str
    what: str
    result: str

    @property
    def day(self) -> str:
        return "" if self.at.date() == _today() else _day(self.at)


_OUTCOME_TEXT = {
    Outcome.PENDING: "Waiting to see if it helped.",
    Outcome.FIXED: "That fixed it.",
    Outcome.NO_HELP: "Didn't help.",
    Outcome.VPN_FINE: "The VPN was fine. Nobody is sharing those downloads.",
    Outcome.FAILED: "Failed.",
}


def timeline(autofix: AutoFix) -> dict:
    history = autofix.history
    lines = [_tried(event, autofix.enabled) for event in autofix.events]
    lines += [_happened(incident) for incident in history.incidents]
    if history.outage:
        lines.append(replace(_happened(history.outage), what="The VPN is down", result="Not back yet."))
    # The files keep an old entry until a new one is added.
    lines = [line for line in lines if line.until.date() > _today() - timedelta(days=DAYS)]
    lines.sort(key=lambda line: line.at, reverse=True)
    lines = [_as_one(list(same)) for _, same in groupby(lines, key=_reads_as)]
    since = date.fromtimestamp(history.since)
    days = _days(lines, since)
    return {"lines": lines[:LINES], "days": days, "summary": _summary(days, since), "latest": latest(autofix)}


def latest(autofix: AutoFix) -> str:
    """Changes when the history does, so the page knows to ask for it again."""
    tried = [f"{event.at}-{event.outcome}" for event in autofix.events[-1:]]
    happened = [f"{incident.until}" for incident in autofix.history.incidents[-1:]]
    outage = [f"{autofix.history.outage.at}"] if autofix.history.outage else []
    return "/".join(tried + happened + outage)


def _tried(event: Event, enabled: bool) -> Line:
    city = event.city[1] if event.city else ""
    what = {
        Kind.RESTART: "Restarted qBittorrent",
        Kind.SWITCH: f"Switched to {city}",
        Kind.MANUAL: f"You switched to {city}",
    }[event.kind]
    result = event.note or _OUTCOME_TEXT[event.outcome]
    if event.outcome is Outcome.PENDING and not enabled:
        result = "Auto-fix was turned off before it could tell."
    at = datetime.fromtimestamp(event.at)
    level = Level.CHANGE if event.outcome is Outcome.VPN_FINE else Level.TROUBLE
    return Line(at, at, level, event.outcome, what, result)


def _happened(incident: Incident) -> Line:
    lasted = duration(incident.lasted)
    level, what, result = {
        Happened.STUCK: (Level.TROUBLE, "Downloads got stuck", f"They recovered after {lasted}."),
        Happened.DOWN: (Level.TROUBLE, "The VPN was down", f"For {lasted}."),
        Happened.RESTARTED: (Level.CHANGE, "The VPN restarted", "Docker started it again."),
        Happened.SWITCHED: (Level.CHANGE, f"You switched to {incident.city}", ""),
        Happened.SWITCH_FAILED: (Level.TROUBLE, f"You switched to {incident.city}", "It did not connect."),
    }[incident.kind]
    at, until = datetime.fromtimestamp(incident.at), datetime.fromtimestamp(incident.until)
    return Line(at, until, level, incident.kind, what, result)


def _reads_as(line: Line) -> tuple[date, str, str]:
    return line.at.date(), line.what, line.result


def _as_one(same: list[Line]) -> Line:
    """An afternoon of restarting containers is one line, not ten."""
    newest = same[0]
    return replace(newest, what=f"{newest.what} {len(same)} times") if len(same) > 1 else newest


def _days(lines: list[Line], since: date) -> list[dict]:
    days = []
    for day in (_today() - timedelta(days=ago) for ago in reversed(range(DAYS))):
        of_day = [line for line in reversed(lines) if line.at.date() <= day <= line.until.date()]
        nothing, text = (Level.QUIET, "Quiet") if day >= since else (Level.UNKNOWN, "Not recorded")
        level = max((line.level for line in of_day), default=nothing)
        what = ", ".join(dict.fromkeys(line.what for line in of_day)) or text
        days.append({"date": _day(day), "level": level, "what": what})
    return days


def _summary(days: list[dict], since: date) -> str:
    """Only about the days it kept track, also when the list knows about older ones."""
    recorded = (_today() - since).days + 1
    bad = sum(day["level"] is Level.TROUBLE for day in days[-recorded:])
    if recorded == 1:
        return "Trouble today." if bad else "It started keeping track today."
    period = f"since {_day(since)}" if recorded < DAYS else f"in the last {DAYS} days"
    return f"Trouble on {bad} day{'' if bad == 1 else 's'} {period}." if bad else f"No trouble {period}."


def _today() -> date:
    return date.fromtimestamp(time.time())


def _day(day: date) -> str:
    return f"{day:%-d %b}"
