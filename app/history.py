"""What happened to the VPN, apart from what auto-fix tried.

Auto-fix keeps its own list, because its rules read that one. This is the
rest of the story: switches while nothing was wrong, downloads that got
stuck and recovered before a fix was due, the VPN being down, and the VPN
starting again. `app.timeline` puts the two together for the page.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path

from app.dockerctl import VpnState
from app.statefile import write_json

log = logging.getLogger(__name__)

KEEP_FOR = 90 * 24 * 60 * 60
# Peers come and go, and Gluetun reconnects by itself. Anything shorter than
# this is over before someone would notice.
WORTH_NOTING = 5 * 60


class Happened(StrEnum):
    STUCK = "stuck"
    DOWN = "down"
    RESTARTED = "restarted"
    SWITCHED = "switched"
    SWITCH_FAILED = "switch_failed"


@dataclass(frozen=True)
class Incident:
    kind: Happened
    at: float
    until: float
    city: str = ""

    @property
    def lasted(self) -> float:
        return self.until - self.at


class History:
    def __init__(self, path: Path, asleep_after: float) -> None:
        """Two looks further apart than `asleep_after` say nothing about the time between them."""
        self._path = path
        self._asleep_after = asleep_after
        self.since = time.time()
        self.incidents: list[Incident] = []
        # From the first to the last look that found the VPN down. Saved while
        # it lasts, because restarting the computer is a common way to end it.
        self._down: Incident | None = None
        self._vpn_started_at: float | None = None
        self._load()

    @property
    def outage(self) -> Incident | None:
        """The one that is not over yet."""
        return self._down if self._down and self._down.lasted >= WORTH_NOTING else None

    def add(self, incident: Incident) -> None:
        kept = [old for old in self.incidents if incident.until - old.at < KEEP_FOR]
        self.incidents = [*kept, incident]
        log.info("History: %s %s for %.0f seconds", incident.kind, incident.city, incident.lasted)
        self._save()

    def expect_start(self) -> None:
        """This app is about to start the VPN, so its next start time is no news."""
        self._vpn_started_at = None
        self._save()

    def saw_vpn(self, vpn: VpnState, now: float, switching: bool = False) -> None:
        """Compare the VPN with the last look at it. `switching` means this app is starting it."""
        down, self._down = self._down, None
        watched = down is not None and now - down.until <= self._asleep_after
        if watched:
            down = replace(down, until=now)
        if not vpn.up:
            self._down = down if watched else Incident(Happened.DOWN, now, now)
        noted = down is not None and down is not self._down and down.lasted >= WORTH_NOTING
        if noted:
            self.add(down)

        known = self._vpn_started_at
        if switching:
            self._vpn_started_at = None
        elif vpn.up or known is None:
            self._vpn_started_at = vpn.started_at
            if known not in (None, vpn.started_at) and not noted:
                self.add(Incident(Happened.RESTARTED, vpn.started_at, vpn.started_at))
        if down or self._down or self._vpn_started_at != known:
            self._save()

    def _load(self) -> None:
        try:
            saved = json.loads(self._path.read_text(encoding="utf-8"))
            incidents = [_incident(item) for item in saved["incidents"]]
            down = _incident(saved["down"]) if saved["down"] else None
            started_at = float(saved["vpn_started_at"]) if saved["vpn_started_at"] is not None else None
            self.since = float(saved["since"])
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            log.exception("Could not read %s, so the history starts again", self._path)
            return
        self.incidents, self._down, self._vpn_started_at = incidents, down, started_at

    def _save(self) -> None:
        state = {
            "since": self.since,
            "vpn_started_at": self._vpn_started_at,
            "down": asdict(self._down) if self._down else None,
            "incidents": [asdict(incident) for incident in self.incidents],
        }
        try:
            write_json(self._path, state)
        except OSError:
            # Switching and fixing matter more than remembering it.
            log.exception("Could not save %s", self._path)


def _incident(saved: dict) -> Incident:
    return Incident(Happened(saved["kind"]), float(saved["at"]), float(saved["until"]), str(saved["city"]))
