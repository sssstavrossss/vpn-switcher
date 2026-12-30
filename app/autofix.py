"""Notice a clogged VPN and fix it without anyone pressing a button.

Once a minute this asks qBittorrent whether its downloads can reach
anyone. When they have been cut off for a while, it tries the cheapest fix
first:

1. Restart qBittorrent. The tunnel, and any device using it, stays up.
2. If nothing at all has answered qBittorrent since, move to the least busy
   city on the shortlist that has not just been tried. If that city does
   not connect, go back to the one before it.

The restart is also a test. If anything answers afterwards, the tunnel
works and the downloads simply have no one sharing them, so the city stays.

It stops after a few switches, so a problem that switching cannot solve
(AirVPN is down, say) does not cause switching all night.

`decide` and `untried_cities` hold the rules. They are plain functions of
their arguments, and the tests call them directly. `AutoFix` owns the state
and does the work.

Everything on `AutoFix` is changed from the event loop only. Blocking calls
run in a worker thread and hand their result back, so no lock is needed
around the state. The switch gate still matters: it keeps an automatic
switch and one from the page from running at the same time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict, dataclass, replace
from enum import StrEnum

from app.config import Settings
from app.dockerctl import recreate_dependents, restart_service, vpn_is_healthy, vpn_state
from app.errors import AppError, LocationError, QbittorrentDownError, QbittorrentError, SwitchBusyError
from app.history import KEEP_FOR, WORTH_NOTING, Happened, History, Incident
from app.locations import Location, load_locations, same_place
from app.qbittorrent import Health, Reading, ask_trackers_again, reached_anyone, read_torrents
from app.statefile import write_json
from app.switcher import SwitchGate, apply_location, read_current

log = logging.getLogger(__name__)

# A download with a seed that comes and goes looks clogged again and again.
RESTART_EVERY = 60 * 60
SWITCH_WINDOW = 6 * 60 * 60
MAX_SWITCHES = 3
ASK_TRACKERS_EVERY = 10 * 60
# One stray answer is enough to call a tunnel fine, so that verdict expires.
IGNORE_FOR = 6 * 60 * 60
# This many checks missed in a row means the computer was asleep.
_ASLEEP_AFTER_CHECKS = 3

City = tuple[str, str]
"""Country and city, spelled the way Gluetun spells them."""


class Kind(StrEnum):
    RESTART = "restart"
    SWITCH = "switch"
    MANUAL = "manual"


class Outcome(StrEnum):
    PENDING = "pending"
    FIXED = "fixed"
    NO_HELP = "no_help"
    VPN_FINE = "vpn_fine"
    FAILED = "failed"


@dataclass(frozen=True)
class Event:
    """One thing that was tried during a clog, and whether it helped."""

    at: float
    kind: Kind
    city: City | None = None
    left: City | None = None
    outcome: Outcome = Outcome.PENDING
    note: str = ""


class Action(StrEnum):
    WAIT = "wait"
    RESTART = "restart"
    SWITCH = "switch"
    PAUSE = "pause"
    STOP = "stop"


@dataclass(frozen=True)
class Decision:
    action: Action
    until: float | None = None


def decide(
    settings: Settings, clogged_since: float, watching_since: float, events: list[Event], now: float
) -> Decision:
    """What to do about a clog that is still there at `now`.

    Everything after RESTART is only returned once qBittorrent has been
    started again during this clog, so `reached_anyone` can be trusted.
    """
    tried = [event for event in events if event.at >= clogged_since]
    if not any(_started_qbittorrent(event) for event in tried):
        ready_at = max(clogged_since, watching_since) + settings.autofix_stuck_seconds
        restarts = [event.at for event in events if event.kind is Kind.RESTART]
        if restarts:
            ready_at = max(ready_at, restarts[-1] + RESTART_EVERY)
        return Decision(Action.WAIT, ready_at) if now < ready_at else Decision(Action.RESTART)

    ready_at = settled_at(settings, watching_since, events)
    if now < ready_at:
        return Decision(Action.WAIT, ready_at)
    if sum(event.kind is Kind.SWITCH for event in tried) >= MAX_SWITCHES:
        return Decision(Action.STOP)
    switches = _recent_switches(events, now)
    if len(switches) >= MAX_SWITCHES:
        return Decision(Action.PAUSE, switches[-MAX_SWITCHES].at + SWITCH_WINDOW)
    return Decision(Action.SWITCH)


def settled_at(settings: Settings, watching_since: float, events: list[Event]) -> float:
    """When the readings can be trusted again.

    `watching_since` is when qBittorrent last became readable. Right after a
    start it lists no torrents, and then torrents without peers.
    """
    return max([watching_since, *(event.at for event in events[-1:])]) + settings.autofix_recheck_seconds


def untried_cities(shortlist: list[City], current: City, events: list[Event], now: float) -> list[City]:
    recent = _recent_switches(events, now)
    skip = [current, *(city for event in recent for city in (event.city, event.left) if city)]
    return [city for city in shortlist if not any(same_place(*city, *other) for other in skip)]


def _started_qbittorrent(event: Event) -> bool:
    """A city switch recreates it too, also when it had to go back.

    So does a switch by hand, but that one gets the full time to work.
    """
    return event.kind is Kind.SWITCH or (event.kind is Kind.RESTART and event.outcome is not Outcome.FAILED)


def _recent_switches(events: list[Event], now: float) -> list[Event]:
    return [event for event in events if event.kind is Kind.SWITCH and now - event.at < SWITCH_WINDOW]


class AutoFix:
    def __init__(self, settings: Settings, gate: SwitchGate) -> None:
        self._settings = settings
        self._gate = gate
        self.shortlist: list[City] = []
        self.events: list[Event] = []
        self.history = History(settings.history_path, _ASLEEP_AFTER_CHECKS * settings.autofix_check_seconds)
        self._on_since: float | None = None
        # Downloads that found nobody although the tunnel worked, and when.
        self._unshared: dict[str, float] = {}
        # The city to go back to. Set during a switch, and for as long as the
        # VPN stays down after one that failed.
        self._return_to: City | None = None
        self._return_tried_at = time.time()
        self._clogged_since: float | None = None
        self._watching_since: float | None = None
        self._checked_at = 0.0
        self._asked_trackers_at = 0.0
        self._status = "Checking…"
        self._healthy = False
        self._load()

    @property
    def enabled(self) -> bool:
        return self._on_since is not None

    @property
    def available(self) -> bool:
        return bool(self._settings.qbittorrent_url and self._settings.qbittorrent_api_key)

    @property
    def status(self) -> str:
        if not self.available:
            return "Needs a qBittorrent API key. The README says how to add one."
        return self._status if self.enabled else "Off"

    @property
    def mood(self) -> str:
        """Which icon goes next to the status."""
        if self._clogged_since is not None:
            return "bad"
        return "ok" if self._healthy else "wait"

    def turn(self, on: bool) -> None:
        """Turning it on starts over: nothing it did or learned before counts."""
        self._on_since = time.time() if on and self.available else None
        self._unshared = {}
        self._clogged_since = None
        self._watching_since = None
        self._healthy = False
        self._status = "Checking…"
        self._save()

    def choose_cities(self, shortlist: list[City]) -> None:
        self.shortlist = shortlist
        self._save()

    def allow_city(self, city: City, allowed: bool) -> None:
        self.shortlist = [other for other in self.shortlist if other != city] + ([city] if allowed else [])
        self._save()

    def note_manual_switch(self, country: str, city: str, connected: bool) -> None:
        """Someone picked a city on the page. Give it the full time to work."""
        if connected:
            self._return_to = None
        now = time.time()
        if self._clogged_since is not None:
            self._clogged_since = None
            outcome = Outcome.PENDING if connected else Outcome.FAILED
            self._record(Event(now, Kind.MANUAL, (country, city), outcome=outcome))
        else:
            self.history.add(Incident(Happened.SWITCHED if connected else Happened.SWITCH_FAILED, now, now, city))
        self._save()

    async def run(self) -> None:
        """Check for as long as the server runs."""
        await asyncio.gather(self._keep_checking(), self._keep_looking())

    async def _keep_looking(self) -> None:
        while True:
            try:
                await self.look_at_vpn()
            except Exception:
                log.exception("Looking at the VPN failed")
            await asyncio.sleep(self._settings.autofix_check_seconds)

    async def _keep_checking(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                # A bug in one check must not end the checking.
                log.exception("Auto-fix check failed")
                self._healthy = False
                self._status = "The last check failed. The server log has the details."
            await asyncio.sleep(self._settings.autofix_check_seconds)

    async def tick(self) -> None:
        now = time.time()
        if now - self._checked_at > _ASLEEP_AFTER_CHECKS * self._settings.autofix_check_seconds:
            # Peers and trackers need time after a laptop wakes up.
            self._watching_since = None
        try:
            if self.enabled and self.available and not self._gate.busy:
                await self._check(now)
        finally:
            self._checked_at = time.time()

    async def look_at_vpn(self) -> None:
        """For the history only. It goes on while auto-fix is off, or busy for minutes with a fix."""
        now = time.time()
        try:
            vpn = await asyncio.to_thread(vpn_state, self._settings)
        except AppError as exc:
            log.debug("Could not look at the VPN: %s", exc.message)
            return
        self.history.saw_vpn(vpn, now, switching=self._gate.busy)

    async def _check(self, now: float) -> None:
        on_since = self._on_since
        try:
            reading = await asyncio.to_thread(read_torrents, self._settings)
            still_unshared = {
                torrent: at
                for torrent, at in self._unshared.items()
                if torrent not in reading.connected and now - at < IGNORE_FOR
            }
            if still_unshared != self._unshared:
                self._unshared = still_unshared
                self._save()
            unshared = reading.waiting & still_unshared.keys()
            reading = replace(reading, waiting=reading.waiting - unshared)
            if reading.lonely and now - self._asked_trackers_at >= ASK_TRACKERS_EVERY:
                await asyncio.to_thread(ask_trackers_again, self._settings, reading.waiting)
                self._asked_trackers_at = now
        except QbittorrentError as exc:
            self._watching_since = None
            self._healthy = False
            self._status = exc.message
            if isinstance(exc, QbittorrentDownError) and self._return_to is not None:
                await self._retry_return(self._return_to)
            return
        if self._on_since != on_since or self._gate.busy:
            return

        self._healthy = reading.health is Health.HEALTHY
        if self._watching_since is None:
            self._watching_since = now
        if self._return_to is not None:
            self._return_to = None
            self._save()

        if reading.health is Health.HEALTHY:
            self._note_recovery(self._watching_since, now)
            self._end_clog()
            self._status = _calm_status(reading, unshared)
            self._settle(Outcome.FIXED)
            return
        if reading.health is Health.IDLE:
            if now >= settled_at(self._settings, self._watching_since, self._current_events()):
                self._end_clog()
            self._status = _calm_status(reading, unshared)
            return

        if self._clogged_since is None:
            self._clogged_since = now
            self._save()
            log.info("No peers and no tracker answers for %d waiting downloads", len(reading.waiting))
        await self._fix(reading, self._clogged_since, self._watching_since, now)

    async def _fix(self, reading: Reading, clogged_since: float, watching_since: float, now: float) -> None:
        clogged = f"Clogged for {duration(now - clogged_since)}."
        events = self._current_events()
        decision = decide(self._settings, clogged_since, watching_since, events, now)

        if decision.action in {Action.SWITCH, Action.PAUSE, Action.STOP}:
            try:
                tunnel_works = await asyncio.to_thread(reached_anyone, self._settings)
            except QbittorrentError as exc:
                self._status = exc.message
                return
            if tunnel_works:
                self._excuse(reading)
                return

        match decision.action:
            case Action.WAIT:
                self._status = f"{clogged} Next fix in {duration(decision.until - now)}."
            case Action.PAUSE:
                self._status = (
                    f"{clogged} It already switched {MAX_SWITCHES} times in the last few hours, "
                    f"so it waits {duration(decision.until - now)} before trying again."
                )
            case Action.STOP:
                self._status = (
                    f"{clogged} Switched {MAX_SWITCHES} times without luck, so it stopped. "
                    "Pick a city below, or turn this off and on to let it try again."
                )
            case Action.RESTART | Action.SWITCH:
                await self._act(decision.action, clogged)

    def _note_recovery(self, watching_since: float, now: float) -> None:
        """Downloads that got going again before anything was tried."""
        if self._clogged_since is None or any(event.at >= self._clogged_since for event in self.events):
            return
        stuck_since = max(self._clogged_since, watching_since)
        if now - stuck_since >= WORTH_NOTING:
            self.history.add(Incident(Happened.STUCK, stuck_since, now))

    def _end_clog(self) -> None:
        if self._clogged_since is not None:
            self._clogged_since = None
            self._save()

    def _excuse(self, reading: Reading) -> None:
        """The tunnel works, so these downloads are waiting for someone to share them."""
        self._unshared |= dict.fromkeys(reading.waiting, time.time())
        self._clogged_since = None
        self._status = _calm_status(reading, reading.waiting)
        switched = self.events[-1].kind is Kind.SWITCH
        self._settle(Outcome.FIXED if switched else Outcome.VPN_FINE)
        self._save()

    async def _act(self, action: Action, clogged: str) -> None:
        try:
            await self._gate.acquire()
        except SwitchBusyError:
            return
        on_since = self._on_since
        try:
            before = await asyncio.to_thread(read_current, self._settings)
            current = (before.country, before.city)
            untried = untried_cities(self.shortlist, current, self._current_events(), time.time())
            if action is Action.SWITCH and not untried:
                self._status = f"{clogged} There is no other city on the shortlist to try."
                return
            # The list comes from outside the tunnel. If it cannot be read,
            # the home connection is the likely problem, and neither fix helps.
            locations = await asyncio.to_thread(load_locations, self._settings)
            if self._on_since != on_since:
                return
            if action is Action.RESTART:
                await self._restart()
            else:
                options = [place for place in locations if _is_one_of(place, untried)]
                await self._switch(current, options, clogged)
        except LocationError:
            self._status = f"{clogged} AirVPN's website can't be reached either, so it is waiting."
        finally:
            await self._gate.release()

    async def _restart(self) -> None:
        self._status = "Restarting qBittorrent…"
        try:
            await asyncio.to_thread(restart_service, self._settings, self._settings.qbittorrent_service)
        except AppError as exc:
            self._record(Event(time.time(), Kind.RESTART, outcome=Outcome.FAILED, note=exc.message))
        else:
            self._record(Event(time.time(), Kind.RESTART))

    async def _switch(self, before: City, options: list[Location], clogged: str) -> None:
        if not options:
            self._status = f"{clogged} The other cities on the shortlist have no working servers."
            return
        # Gluetun picks a random server in the city, so the city's average
        # load is the best guess at how busy that server will be.
        target = min(options, key=lambda place: place.load if place.load is not None else float("inf"))
        city = (target.country, target.city)
        self._status = f"Switching to {target.label}…"
        # Saved first, so a crash halfway still leads back to a working city.
        self._return_to = before
        self._save()
        self.history.expect_start()
        try:
            await asyncio.to_thread(apply_location, self._settings, *city)
        except AppError as exc:
            log.warning("Auto-fix could not switch to %s: %s", target.label, exc.message)
            if await self._try_return(before):
                note = f"It did not connect. Went back to {_place(before)}."
            else:
                note = f"It did not connect, and neither did {_place(before)} afterwards."
            self._record(Event(time.time(), Kind.SWITCH, city, before, Outcome.FAILED, note))
        else:
            self._return_to = None
            self._record(Event(time.time(), Kind.SWITCH, city, before))

    async def _retry_return(self, before: City) -> None:
        """The VPN is still down after a failed switch. Nothing works until it is back."""
        down = "The VPN is down after a failed switch."
        wait = self._return_tried_at + self._settings.autofix_recheck_seconds - time.time()
        if wait > 0:
            self._status = f"{down} It tries {_place(before)} again in {duration(wait)}."
            return
        try:
            await self._gate.acquire()
        except SwitchBusyError:
            return
        try:
            await asyncio.to_thread(load_locations, self._settings)
            if self.enabled:
                self._status = f"{down} Trying {_place(before)} again…"
                await self._try_return(before, recovered=await self._vpn_recovered())
        except LocationError:
            self._status = f"{down} AirVPN's website can't be reached either, so it is waiting."
        finally:
            await self._gate.release()

    async def _vpn_recovered(self) -> bool:
        """Gluetun keeps reconnecting by itself. Do not recreate one that made it."""
        try:
            return await asyncio.to_thread(vpn_is_healthy, self._settings)
        except AppError:
            return False

    async def _try_return(self, before: City, recovered: bool = False) -> bool:
        try:
            if recovered:
                await asyncio.to_thread(recreate_dependents, self._settings)
            else:
                self.history.expect_start()
                await asyncio.to_thread(apply_location, self._settings, *before)
        except AppError as exc:
            log.error("Auto-fix could not return to %s: %s", _place(before), exc.message)
            self._return_tried_at = time.time()
            return False
        self._return_to = None
        self._save()
        return True

    def _current_events(self) -> list[Event]:
        return [event for event in self.events if self._on_since is not None and event.at >= self._on_since]

    def _record(self, event: Event) -> None:
        self._settle(Outcome.NO_HELP)
        self.events = [*(old for old in self.events if event.at - old.at < KEEP_FOR), event]
        self._status = "Waiting to see if that helped."
        log.info("Auto-fix: %s %s (%s)", event.kind, _place(event.city) if event.city else "", event.outcome)
        self._save()

    def _settle(self, outcome: Outcome) -> None:
        """Say how the last attempt turned out, once that is known."""
        if self.events and self.events[-1].outcome is Outcome.PENDING:
            self.events = [*self.events[:-1], replace(self.events[-1], outcome=outcome)]
            log.info("Auto-fix: the last %s ended as %s", self.events[-1].kind, outcome)
            self._save()

    def _load(self) -> None:
        path = self._settings.state_path
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.shortlist = [_city(item) for item in saved["shortlist"]]
            self.events = [
                Event(
                    at=float(item["at"]),
                    kind=Kind(item["kind"]),
                    city=_city(item["city"]) if item["city"] else None,
                    left=_city(item["left"]) if item["left"] else None,
                    outcome=Outcome(item["outcome"]),
                    note=str(item["note"]),
                )
                for item in saved["events"]
            ]
            self._unshared = {str(torrent): float(at) for torrent, at in saved["unshared"].items()}
            self._return_to = _city(saved["return_to"]) if saved["return_to"] else None
            self._clogged_since = float(saved["clogged_since"]) if saved["clogged_since"] is not None else None
            self._on_since = float(saved["on_since"]) if saved["on_since"] is not None else None
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            log.exception("Could not read %s, so auto-fix starts switched off", path)

    def _save(self) -> None:
        state = {
            "on_since": self._on_since,
            "shortlist": self.shortlist,
            "events": [asdict(event) for event in self.events],
            "unshared": self._unshared,
            "return_to": self._return_to,
            "clogged_since": self._clogged_since,
        }
        write_json(self._settings.state_path, state)


def _is_one_of(place: Location, cities: list[City]) -> bool:
    return any(same_place(place.country, place.city, *city) for city in cities)


def _city(saved: list[str]) -> City:
    country, city = saved
    return str(country), str(city)


def _place(city: City) -> str:
    return city[1] or "the automatic location"


def _calm_status(reading: Reading, unshared: frozenset[str]) -> str:
    if reading.peers:
        return f"Healthy. Connected to {reading.peers} peer{'' if reading.peers == 1 else 's'}."
    if reading.waiting or unshared:
        return "The VPN works, but nobody is sharing these downloads right now."
    return "Nothing is downloading."


def duration(seconds: float) -> str:
    minutes = max(round(seconds / 60), 0)
    if minutes >= 120:
        return f"{round(minutes / 60)} hours"
    return "less than a minute" if minutes == 0 else f"{minutes} min"
