"""Auto-fix: spotting a clog, choosing the next fix, and carrying it out.

qBittorrent is a small HTTP server on a free port, so the real client code
runs against real responses. Docker is still replaced, as in test_switch.
"""

import asyncio
import json
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NoReturn

import pytest
from fastapi.testclient import TestClient

from app.auth import hash_password
from app.autofix import Action, AutoFix, Event, Kind, Outcome, decide, untried_cities
from app.config import Settings
from app.dockerctl import VpnState, recreate_dependents, restart_service
from app.errors import DockerError, LocationError, QbittorrentError
from app.history import Happened, Incident
from app.ipcheck import ExitStatus
from app.locations import parse_locations
from app.main import create_app
from app.qbittorrent import Health, read_torrents
from app.switcher import CurrentLocation, SwitchGate

PASSWORD_HASH = hash_password("test-password")
KEY = "qbt_test-key"
MINUTE = 60.0
HOUR = 3600.0

DEAD, WORKING, REPLIED_WITH_ERROR = 4, 2, 5
AMSTERDAM, FRANKFURT, RIGA = ("Netherlands", "Amsterdam"), ("Germany", "Frankfurt"), ("Latvia", "Riga")

SERVERS = {
    "servers": [
        {"country_name": country, "location": city, "continent": "Europe", "health": "ok", "currentload": load}
        for (country, city), load in [(AMSTERDAM, 5), (FRANKFURT, 90), (FRANKFURT, 70), (RIGA, 10)]
    ]
}


class FakeQbittorrent:
    """The endpoints auto-fix uses. The built-in rows always say "working"."""

    def __init__(self) -> None:
        self.torrents: list[dict] = []
        self.tracker_status = DEAD
        self.dht_nodes = 0
        self.down = False
        self.reannounced: list[str] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, payload: object) -> None:
                allowed = self.headers.get("Authorization") == f"Bearer {KEY}"
                self.send_response(200 if allowed else 403)
                self.end_headers()
                self.wfile.write(json.dumps(payload if allowed else "Forbidden").encode())

            def do_GET(self) -> None:
                if fake.down:
                    self.close_connection = True
                elif self.path == "/api/v2/transfer/info":
                    self._reply({"dht_nodes": fake.dht_nodes})
                elif self.path.startswith("/api/v2/torrents/trackers"):
                    builtin = [{"url": f"** [{name}] **", "status": WORKING} for name in ("DHT", "PeX", "LSD")]
                    status = WORKING if self.path.endswith("hash=seeded") else fake.tracker_status
                    self._reply([*builtin, {"url": "udp://tracker.example:1337", "status": status}])
                else:
                    self._reply(fake.torrents)

            def do_POST(self) -> None:
                fake.reannounced.append(self.rfile.read(int(self.headers["Content-Length"])).decode())
                self._reply("")

            def log_message(self, *args: object) -> None:
                return None

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def clog(self) -> None:
        self.torrents = [_torrent("stalledDL")]
        self.tracker_status = DEAD

    def recover(self) -> None:
        self.torrents = [_torrent("downloading", seeds=3)]


@pytest.fixture
def qbit() -> Iterator[FakeQbittorrent]:
    fake = FakeQbittorrent()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


class World:
    """A clock, a fake Docker, and the city the VPN is in."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1_000_000.0
        self.city = AMSTERDAM
        self.vpn = VpnState(up=True, started_at=self.now - HOUR)
        self.did: list[object] = []
        self.unreachable: set[tuple[str, str]] = set()
        self.recovered = False
        self.qbit: FakeQbittorrent | None = None
        self.mid_switch: Callable[[], None] = lambda: None
        monkeypatch.setattr("app.autofix.time.time", lambda: self.now)
        monkeypatch.setattr("app.locations.fetch_status", lambda url, timeout: SERVERS)
        monkeypatch.setattr("app.autofix.read_current", lambda settings: CurrentLocation(*self.city))
        monkeypatch.setattr("app.autofix.restart_service", lambda settings, service: self.did.append(service))
        monkeypatch.setattr("app.autofix.vpn_state", lambda settings: self.vpn)
        monkeypatch.setattr("app.autofix.vpn_is_healthy", lambda settings: self.recovered)
        monkeypatch.setattr("app.autofix.recreate_dependents", self._recreate_dependents)
        monkeypatch.setattr("app.autofix.apply_location", self._apply)

    def _recreate_dependents(self, settings: Settings) -> None:
        self.did.append("dependents")
        self.qbit.down = False

    def _apply(self, settings: Settings, country: str, city: str) -> None:
        self.did.append((country, city))
        self.city = (country, city)
        connected = self.city not in self.unreachable
        self.vpn = VpnState(up=connected, started_at=self.now)
        self.mid_switch()
        if self.qbit:
            self.qbit.down = not connected
        if not connected:
            raise DockerError("Gluetun did not become healthy")

    def run(self, autofix: AutoFix, minutes: float, every: float = 1) -> None:
        async def ticks() -> None:
            for _ in range(round(minutes / every)):
                await autofix.look_at_vpn()
                await autofix.tick()
                self.now += every * MINUTE

        asyncio.run(ticks())


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


# --- spotting a clog ---------------------------------------------------


@pytest.mark.parametrize(
    ("torrents", "tracker_status", "expected"),
    [
        pytest.param([("stalledDL", 0)], DEAD, Health.CLOGGED, id="cut off"),
        pytest.param([("metaDL", 0)], DEAD, Health.CLOGGED, id="magnet that never resolves"),
        pytest.param([("stalledDL", 0)], WORKING, Health.HEALTHY, id="dead torrent, tracker answers"),
        pytest.param([("stalledDL", 0)], REPLIED_WITH_ERROR, Health.HEALTHY, id="tracker replies with an error"),
        pytest.param([("stalledDL", 0), ("uploading", 2)], DEAD, Health.HEALTHY, id="another torrent has peers"),
        pytest.param([("stoppedDL", 0), ("queuedDL", 0)], DEAD, Health.IDLE, id="nothing wants data"),
        pytest.param([], DEAD, Health.IDLE, id="no torrents"),
    ],
)
def test_health(
    tmp_path: Path, qbit: FakeQbittorrent, torrents: list[tuple[str, int]], tracker_status: int, expected: Health
) -> None:
    qbit.torrents = [_torrent(state, seeds=seeds) for state, seeds in torrents]
    qbit.tracker_status = tracker_status
    assert read_torrents(_settings(tmp_path, qbit)).health is expected


def test_a_wrong_key_and_a_missing_qbittorrent_are_named(tmp_path: Path, qbit: FakeQbittorrent) -> None:
    settings = _settings(tmp_path, qbit)
    with pytest.raises(QbittorrentError, match="rejected the API key"):
        read_torrents(replace(settings, qbittorrent_api_key="wrong"))
    with pytest.raises(QbittorrentError, match="Can't reach"):
        read_torrents(replace(settings, qbittorrent_url="http://127.0.0.1:1"))


# --- choosing the next fix ---------------------------------------------


def _switches(*hours_ago: float, now: float) -> list[Event]:
    return [Event(now - hours * HOUR, Kind.SWITCH, RIGA, outcome=Outcome.NO_HELP) for hours in hours_ago]


def test_decide(tmp_path: Path) -> None:
    settings = _bare_settings(tmp_path)
    now = 1_000_000.0
    restarted = Event(now - 6 * MINUTE, Kind.RESTART)

    def action(clogged_for: float, events: list[Event], watching_for: float = 24 * HOUR) -> Action:
        return decide(settings, now - clogged_for, now - watching_for, events, now).action

    assert action(9 * MINUTE, []) is Action.WAIT
    assert action(HOUR, [], watching_for=9 * MINUTE) is Action.WAIT
    assert action(10 * MINUTE, []) is Action.RESTART
    assert action(HOUR, [replace(restarted, at=now - 4 * MINUTE)]) is Action.WAIT
    assert action(HOUR, [restarted]) is Action.SWITCH
    # qBittorrent only just came back, so its readings are not settled yet.
    assert action(HOUR, [restarted], watching_for=4 * MINUTE) is Action.WAIT
    # One restart per clog, however long it lasts.
    assert action(9 * HOUR, [replace(restarted, at=now - 8 * HOUR)]) is Action.SWITCH


def test_a_new_clog_never_switches_before_its_own_restart(tmp_path: Path) -> None:
    now = 1_000_000.0
    settings = _bare_settings(tmp_path)
    for outcome in (Outcome.FIXED, Outcome.VPN_FINE, Outcome.FAILED):
        earlier = Event(now - 50 * MINUTE, Kind.RESTART, outcome=outcome)
        waiting = decide(settings, now - 20 * MINUTE, 0, [earlier], now)
        assert (waiting.action, waiting.until) == (Action.WAIT, now + 10 * MINUTE)
        assert decide(settings, now - 20 * MINUTE, 0, [earlier], now + 10 * MINUTE).action is Action.RESTART


def test_switch_limits(tmp_path: Path) -> None:
    settings = _bare_settings(tmp_path)
    now = 1_000_000.0
    restarted = Event(now - 6 * MINUTE, Kind.RESTART)

    three = [*_switches(3, 2, 1, now=now), restarted]
    # All three in this clog: stop. Spread over earlier clogs: wait for the window.
    assert decide(settings, now - 4 * HOUR, 0, three, now).action is Action.STOP
    paused = decide(settings, now - HOUR / 2, 0, three, now)
    assert (paused.action, paused.until) == (Action.PAUSE, now + 3 * HOUR)
    older = [*_switches(7, 2, 1, now=now), restarted]
    assert decide(settings, now - HOUR / 2, 0, older, now).action is Action.SWITCH


def test_untried_cities_leaves_out_the_current_and_recent_ones() -> None:
    now = 1_000_000.0
    shortlist = [AMSTERDAM, FRANKFURT, RIGA]
    assert untried_cities(shortlist, AMSTERDAM, _switches(1, now=now), now) == [FRANKFURT]
    assert untried_cities(shortlist, AMSTERDAM, _switches(7, now=now), now) == [FRANKFURT, RIGA]
    left_amsterdam = [Event(now - HOUR, Kind.SWITCH, RIGA, AMSTERDAM, Outcome.NO_HELP)]
    assert untried_cities(shortlist, RIGA, left_amsterdam, now) == [FRANKFURT]


def test_city_load_is_the_average_of_its_servers() -> None:
    loads = {place.city: place.load for place in parse_locations(SERVERS, frozenset())}
    assert loads == {"Amsterdam": 5, "Frankfurt": 80, "Riga": 10}


# --- carrying it out ---------------------------------------------------


def test_restart_first_then_the_least_busy_city(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [AMSTERDAM, FRANKFURT, RIGA])
    qbit.clog()

    world.run(autofix, 10)
    assert world.did == []
    world.run(autofix, 1)
    assert world.did == ["qbittorrent"]
    world.run(autofix, 5)
    assert world.did == ["qbittorrent", RIGA]

    qbit.recover()
    world.run(autofix, 1)
    assert [(event.kind, event.outcome) for event in autofix.events] == [
        (Kind.RESTART, Outcome.NO_HELP),
        (Kind.SWITCH, Outcome.FIXED),
    ]
    assert autofix.status == "Healthy. Connected to 3 peers."


def test_it_never_picks_a_city_gluetun_does_not_know(
    tmp_path: Path, qbit: FakeQbittorrent, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    known = {("netherlands", "amsterdam"): {"192.0.2.1"}, ("germany", "frankfurt"): {"192.0.2.2"}}
    monkeypatch.setattr("app.locations.gluetun_servers", lambda settings: known)
    autofix = _autofix(tmp_path, qbit, [FRANKFURT, RIGA])
    qbit.clog()
    world.run(autofix, 16)
    assert world.did == ["qbittorrent", FRANKFURT]


def test_no_switch_when_the_restart_was_enough(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    qbit.clog()
    world.run(autofix, 11)
    qbit.recover()
    world.run(autofix, 30)
    assert world.did == ["qbittorrent"]
    assert autofix.events[-1].outcome is Outcome.FIXED


def test_an_empty_list_while_qbittorrent_starts_does_not_end_the_clog(
    tmp_path: Path, qbit: FakeQbittorrent, world: World
) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    qbit.clog()
    world.run(autofix, 11)
    qbit.torrents = []
    world.run(autofix, 1)
    qbit.clog()
    world.run(autofix, 5)
    assert world.did == ["qbittorrent", RIGA]


def test_a_dead_download_never_moves_a_working_vpn(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [FRANKFURT, RIGA], check_minutes=5)
    qbit.clog()
    qbit.dht_nodes = 300
    world.run(autofix, 5 * 60, every=5)
    assert world.did == ["qbittorrent"]
    # The verdict expires after six hours, and the check is repeated.
    world.run(autofix, 8 * 60, every=5)
    assert world.did == ["qbittorrent"] * 3
    assert autofix.events[-1].outcome is Outcome.VPN_FINE
    assert "nobody is sharing" in autofix.status

    # A download it has not judged yet starts a new check.
    qbit.torrents.append(_torrent("stalledDL", name="another"))
    world.run(autofix, 60, every=5)
    assert world.did == ["qbittorrent"] * 4


def test_an_answer_for_a_seeding_torrent_also_proves_the_tunnel(
    tmp_path: Path, qbit: FakeQbittorrent, world: World
) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    qbit.clog()
    qbit.torrents.append(_torrent("stalledUP", name="seeded"))
    world.run(autofix, 60)
    assert world.did == ["qbittorrent"]


def test_a_seed_that_comes_and_goes_never_moves_a_working_vpn(
    tmp_path: Path, qbit: FakeQbittorrent, world: World
) -> None:
    autofix = _autofix(tmp_path, qbit, [FRANKFURT, RIGA])
    qbit.dht_nodes = 300
    for _ in range(14):
        qbit.clog()
        world.run(autofix, 12)
        qbit.recover()
        world.run(autofix, 1)
    assert world.did == ["qbittorrent"] * 3


def test_a_real_clog_is_noticed_after_a_dead_download_found_someone(
    tmp_path: Path, qbit: FakeQbittorrent, world: World
) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    qbit.clog()
    qbit.dht_nodes = 300
    world.run(autofix, 30)
    qbit.recover()
    world.run(autofix, 60)
    # The whole computer restarts, and the tunnel comes up dead.
    autofix = AutoFix(_settings(tmp_path, qbit), SwitchGate())
    qbit.clog()
    qbit.dht_nodes = 0
    world.run(autofix, 17)
    assert world.did == ["qbittorrent", "qbittorrent", RIGA]


def test_a_city_that_does_not_connect_is_undone(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [FRANKFURT, RIGA])
    world.qbit = qbit
    world.unreachable = {RIGA}
    qbit.clog()
    world.run(autofix, 16)
    assert world.did == ["qbittorrent", RIGA, AMSTERDAM]
    assert world.city == AMSTERDAM
    assert autofix.events[-1].outcome is Outcome.FAILED
    world.run(autofix, 5)
    assert world.city == FRANKFURT


def test_it_keeps_trying_to_bring_a_dead_vpn_back(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    world.qbit = qbit
    world.unreachable = {RIGA, AMSTERDAM}
    qbit.clog()
    world.run(autofix, 16)
    assert world.did == ["qbittorrent", RIGA, AMSTERDAM]
    world.run(autofix, 3)
    assert "The VPN is down after a failed switch" in autofix.status
    assert world.did[3:] == []

    # The switcher itself restarts, and AirVPN comes back a while later.
    autofix = AutoFix(_settings(tmp_path, qbit), SwitchGate())
    world.run(autofix, 11)
    assert world.did[3:] == [AMSTERDAM, AMSTERDAM]
    world.unreachable = set()
    world.run(autofix, 6)
    tries = len(world.did)
    assert qbit.down is False
    qbit.recover()
    world.run(autofix, 30)
    assert (len(world.did), world.city) == (tries, AMSTERDAM)


def test_a_vpn_that_came_back_by_itself_is_not_recreated(
    tmp_path: Path, qbit: FakeQbittorrent, world: World
) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    world.qbit = qbit
    world.unreachable = {RIGA, AMSTERDAM}
    qbit.clog()
    world.run(autofix, 16)
    world.recovered = True
    world.run(autofix, 5)
    assert world.did == ["qbittorrent", RIGA, AMSTERDAM, "dependents"]
    assert qbit.down is False


def test_it_stops_after_three_switches(
    tmp_path: Path, qbit: FakeQbittorrent, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    cities = [("Latvia", f"City {number}") for number in range(6)]
    servers = [
        {"country_name": country, "location": city, "continent": "Europe", "health": "ok"} for country, city in cities
    ]
    monkeypatch.setattr("app.locations.fetch_status", lambda url, timeout: {"servers": servers})
    autofix = _autofix(tmp_path, qbit, cities, check_minutes=5)
    qbit.clog()
    # Long enough to pass the six-hour window twice.
    world.run(autofix, 13 * 60, every=5)
    assert world.did == ["qbittorrent", *cities[:3]]
    assert "so it stopped" in autofix.status

    # Neither a night's sleep nor a reboot counts as a new clog.
    world.now += 8 * HOUR
    world.run(autofix, 60, every=5)
    autofix = AutoFix(autofix._settings, SwitchGate())
    world.now += 8 * HOUR
    world.run(autofix, 60, every=5)
    assert len(world.did) == 4

    # Off and on is a request to try again.
    autofix.turn(False)
    autofix.turn(True)
    world.run(autofix, 60, every=5)
    assert len(world.did) == 8


def test_an_empty_shortlist_restarts_once_and_never_switches(
    tmp_path: Path, qbit: FakeQbittorrent, world: World
) -> None:
    autofix = _autofix(tmp_path, qbit, [], check_minutes=5)
    qbit.clog()
    world.run(autofix, 5 * 60, every=5)
    assert world.did == ["qbittorrent"]
    assert "no other city on the shortlist" in autofix.status


def test_a_restart_that_fails_never_leads_to_a_switch(
    tmp_path: Path, qbit: FakeQbittorrent, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(settings: Settings, service: str) -> None:
        world.did.append("failed restart")
        raise DockerError("no such service")

    monkeypatch.setattr("app.autofix.restart_service", broken)
    autofix = _autofix(tmp_path, qbit, [RIGA], check_minutes=5)
    qbit.clog()
    world.run(autofix, 3 * 60, every=5)
    assert set(world.did) == {"failed restart"}


@pytest.mark.parametrize("interruption", ["qbittorrent down", "asleep"])
def test_time_without_readings_is_not_clogged_time(
    tmp_path: Path, qbit: FakeQbittorrent, world: World, interruption: str
) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    qbit.clog()
    world.run(autofix, 2)
    if interruption == "asleep":
        world.now += 8 * HOUR
    else:
        qbit.down = True
        world.run(autofix, 30)
        qbit.down = False
    world.run(autofix, 10)
    assert world.did == []
    world.run(autofix, 1)
    assert world.did == ["qbittorrent"]


@pytest.mark.parametrize("back_on", [False, True])
def test_turning_it_off_cancels_a_fix_that_is_about_to_start(
    tmp_path: Path, qbit: FakeQbittorrent, world: World, monkeypatch: pytest.MonkeyPatch, back_on: bool
) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])

    def slow_list(url: str, timeout: float) -> dict:
        world.now += 5
        autofix.turn(False)
        if back_on:
            autofix.turn(True)
        return SERVERS

    monkeypatch.setattr("app.locations.fetch_status", slow_list)
    qbit.clog()
    world.run(autofix, 30)
    assert world.did == []


def test_nothing_is_touched_when_the_home_connection_is_down(
    tmp_path: Path, qbit: FakeQbittorrent, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def offline(url: str, timeout: float) -> dict:
        raise LocationError("no route")

    monkeypatch.setattr("app.locations.fetch_status", offline)
    autofix = _autofix(tmp_path, qbit, [RIGA])
    qbit.clog()
    world.run(autofix, 60)
    assert world.did == []
    assert "can't be reached" in autofix.status


def test_a_manual_switch_restarts_the_clock(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    qbit.clog()
    world.run(autofix, 9)
    autofix.note_manual_switch(*FRANKFURT, connected=True)
    world.run(autofix, 9)
    assert world.did == []
    qbit.recover()
    world.run(autofix, 1)
    assert [(event.kind, event.outcome) for event in autofix.events] == [(Kind.MANUAL, Outcome.FIXED)]


def test_trackers_are_asked_again_every_ten_minutes(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [])
    qbit.clog()
    qbit.tracker_status = WORKING
    world.run(autofix, 25)
    assert qbit.reannounced == ["hashes=abc"] * 3
    qbit.recover()
    world.run(autofix, 25)
    assert len(qbit.reannounced) == 3


def test_it_waits_for_a_switch_from_the_page(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    gate = SwitchGate()
    autofix = _autofix(tmp_path, qbit, [RIGA], gate)
    qbit.clog()
    asyncio.run(gate.acquire())
    world.run(autofix, 30)
    assert world.did == []


def test_the_mood_follows_the_checks(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [FRANKFURT])
    assert autofix.mood == "wait"
    qbit.clog()
    world.run(autofix, 1)
    assert autofix.mood == "bad"
    qbit.recover()
    world.run(autofix, 1)
    assert autofix.mood == "ok"
    qbit.down = True
    world.run(autofix, 1)
    assert autofix.mood == "wait"


def test_state_survives_a_restart_and_a_damaged_file_turns_it_off(
    tmp_path: Path, qbit: FakeQbittorrent, world: World
) -> None:
    autofix = _autofix(tmp_path, qbit, [FRANKFURT, RIGA])
    qbit.clog()
    world.run(autofix, 16)
    again = AutoFix(_settings(tmp_path, qbit), SwitchGate())
    assert (again.enabled, again.shortlist, again.events) == (True, [FRANKFURT, RIGA], autofix.events)

    path = _settings(tmp_path, qbit).state_path
    assert KEY not in path.read_text(encoding="utf-8")
    path.write_text("{ not json", encoding="utf-8")
    assert AutoFix(_settings(tmp_path, qbit), SwitchGate()).enabled is False


# --- the history -------------------------------------------------------


def test_downloads_that_recover_alone_are_kept(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    qbit.clog()
    world.run(autofix, 4)
    qbit.recover()
    world.run(autofix, 1)
    assert autofix.history.incidents == []

    qbit.clog()
    stuck_at = world.now
    world.run(autofix, 7)
    qbit.recover()
    world.run(autofix, 5)
    assert autofix.history.incidents == [Incident(Happened.STUCK, stuck_at, stuck_at + 7 * MINUTE)]
    assert (world.did, autofix.events) == ([], [])


def test_a_clog_that_was_worked_on_is_told_once(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    qbit.clog()
    world.run(autofix, 17)
    qbit.recover()
    world.run(autofix, 5)
    assert [event.kind for event in autofix.events] == [Kind.RESTART, Kind.SWITCH]
    assert autofix.history.incidents == []


def test_a_sleeping_computer_is_not_trouble(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    qbit.clog()
    world.vpn = replace(world.vpn, up=False)
    world.run(autofix, 2)
    world.now += 8 * HOUR
    world.run(autofix, 2)
    world.vpn = replace(world.vpn, up=True)
    qbit.recover()
    world.run(autofix, 5)
    assert autofix.history.incidents == []


@pytest.mark.parametrize("on", [True, False])
def test_the_vpn_being_down_is_kept(tmp_path: Path, qbit: FakeQbittorrent, world: World, on: bool) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    autofix.turn(on)
    world.run(autofix, 5)
    down_at = world.now
    world.vpn = replace(world.vpn, up=False)
    world.run(autofix, 5)
    assert autofix.history.outage is None
    world.run(autofix, 15)
    assert autofix.history.outage == Incident(Happened.DOWN, down_at, down_at + 19 * MINUTE)
    # Docker starts it again to get it going. That is one story, not two.
    world.vpn = VpnState(up=True, started_at=world.now)
    world.run(autofix, 5)
    assert autofix.history.incidents == [Incident(Happened.DOWN, down_at, down_at + 20 * MINUTE)]
    assert autofix.history.outage is None


@pytest.mark.parametrize("still_down", [True, False])
@pytest.mark.parametrize("interruption", ["asleep", "computer restarts"])
def test_an_outage_nobody_saw_the_end_of(
    tmp_path: Path, qbit: FakeQbittorrent, world: World, interruption: str, still_down: bool
) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    down_at = world.now
    world.vpn = replace(world.vpn, up=False)
    world.run(autofix, 61)
    world.now += 8 * HOUR
    if interruption == "computer restarts":
        autofix = AutoFix(_settings(tmp_path, qbit), SwitchGate())
    if not still_down:
        world.vpn = VpnState(up=True, started_at=world.now)
    world.run(autofix, 2)
    # Only the hour that was watched, not the eight that nobody can tell.
    assert autofix.history.incidents == [Incident(Happened.DOWN, down_at, down_at + HOUR)]


def test_an_outage_is_one_piece_while_a_switch_takes_minutes(
    tmp_path: Path, qbit: FakeQbittorrent, world: World
) -> None:
    gate = SwitchGate()
    autofix = _autofix(tmp_path, qbit, [RIGA], gate)
    autofix.turn(False)
    down_at = world.now
    world.vpn = replace(world.vpn, up=False)
    world.run(autofix, 3)
    asyncio.run(gate.acquire())
    world.vpn = VpnState(up=False, started_at=world.now)
    world.run(autofix, 9)
    asyncio.run(gate.release())
    world.run(autofix, 3)
    assert autofix.history.outage == Incident(Happened.DOWN, down_at, down_at + 14 * MINUTE)
    world.vpn = replace(world.vpn, up=True)
    world.run(autofix, 2)
    assert autofix.history.incidents == [Incident(Happened.DOWN, down_at, down_at + 15 * MINUTE)]


def test_it_keeps_looking_at_the_vpn_while_a_check_hangs(
    tmp_path: Path, qbit: FakeQbittorrent, monkeypatch: pytest.MonkeyPatch
) -> None:
    autofix = AutoFix(replace(_settings(tmp_path, qbit), autofix_check_seconds=0.01), SwitchGate())
    autofix.turn(True)
    hanging, let_go, looked = threading.Event(), threading.Event(), threading.Semaphore(0)

    def read_nothing(settings: Settings) -> NoReturn:
        hanging.set()
        let_go.wait(5)
        raise QbittorrentError("nothing to read")

    def look(settings: Settings) -> VpnState:
        looked.release()
        return VpnState(up=True, started_at=0)

    async def story() -> bool:
        running = asyncio.create_task(autofix.run())
        await asyncio.to_thread(hanging.wait, 5)
        still_looking = all([await asyncio.to_thread(looked.acquire, timeout=5) for _ in range(5)])
        let_go.set()
        running.cancel()
        return still_looking

    monkeypatch.setattr("app.autofix.read_torrents", read_nothing)
    monkeypatch.setattr("app.autofix.vpn_state", look)
    assert asyncio.run(story())


def test_a_start_nobody_asked_for_is_kept(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    world.run(autofix, 5)
    # The whole stack starts again, this app too.
    world.vpn = VpnState(up=True, started_at=world.now)
    restarted = [Incident(Happened.RESTARTED, world.now, world.now)]
    autofix = AutoFix(_settings(tmp_path, qbit), SwitchGate())
    world.run(autofix, 5)
    assert autofix.history.incidents == restarted
    assert AutoFix(_settings(tmp_path, qbit), SwitchGate()).history.incidents == restarted


def test_a_start_after_a_failed_switch_is_kept(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    autofix.history.expect_start()
    world.vpn = VpnState(up=False, started_at=world.now)
    world.run(autofix, 2)
    world.vpn = VpnState(up=True, started_at=world.now)
    restarted = [Incident(Happened.RESTARTED, world.now, world.now)]
    world.run(autofix, 2)
    assert autofix.history.incidents == restarted


def test_a_look_just_before_the_switch_does_not_make_it_a_restart(
    tmp_path: Path, qbit: FakeQbittorrent, world: World
) -> None:
    gate = SwitchGate()
    autofix = _autofix(tmp_path, qbit, [RIGA], gate)
    world.run(autofix, 2)
    asyncio.run(gate.acquire())
    autofix.history.expect_start()
    world.run(autofix, 1)
    world.vpn = VpnState(up=True, started_at=world.now)
    asyncio.run(gate.release())
    world.run(autofix, 2)
    assert autofix.history.incidents == []


def test_a_crash_during_a_fix_is_not_a_restart(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    after_crash: list[AutoFix] = []
    world.mid_switch = lambda: after_crash.append(AutoFix(_settings(tmp_path, qbit), SwitchGate()))
    qbit.clog()
    world.run(autofix, 16)
    world.run(after_crash[0], 5)
    assert (world.city, after_crash[0].history.incidents) == (RIGA, [])


def test_a_switch_by_autofix_is_not_also_a_restart(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    world.run(autofix, 5)
    qbit.clog()
    world.run(autofix, 30)
    assert world.city == RIGA
    assert autofix.history.incidents == []


def test_going_back_later_is_not_a_restart(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    world.qbit = qbit
    world.unreachable = {RIGA, AMSTERDAM}
    qbit.clog()
    world.run(autofix, 16)
    world.now += HOUR
    world.unreachable = set()
    world.run(autofix, 10)
    assert (world.city, world.vpn.up) == (AMSTERDAM, True)
    assert autofix.history.incidents == []


def test_a_switch_for_no_reason_goes_in_the_history_only(
    tmp_path: Path, qbit: FakeQbittorrent, world: World
) -> None:
    autofix = _autofix(tmp_path, qbit, [AMSTERDAM])
    qbit.recover()
    world.run(autofix, 2)
    switched_at = world.now
    for city, connected in [(RIGA, True), (FRANKFURT, False)]:
        autofix.note_manual_switch(*city, connected=connected)
        world.run(autofix, 2)
    assert autofix.history.incidents == [
        Incident(Happened.SWITCHED, switched_at, switched_at, "Riga"),
        Incident(Happened.SWITCH_FAILED, switched_at + 2 * MINUTE, switched_at + 2 * MINUTE, "Frankfurt"),
    ]
    assert autofix.events == []


def test_three_months_are_kept(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [], check_minutes=30)
    qbit.dht_nodes = 300
    start = world.now
    for days_ago in (100, 80, 1, 0):
        world.now = start - days_ago * 24 * HOUR
        autofix.note_manual_switch(*RIGA, connected=True)
        qbit.clog()
        world.run(autofix, 60, every=30)
        qbit.recover()
        world.run(autofix, 30, every=30)
    kept = [start - days_ago * 24 * HOUR for days_ago in (80, 1, 0)]
    assert [incident.at for incident in autofix.history.incidents] == kept
    assert [event.at for event in autofix.events] == [at + 30 * MINUTE for at in kept]


def test_a_damaged_history_leaves_autofix_alone(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    autofix = _autofix(tmp_path, qbit, [RIGA])
    autofix.note_manual_switch(*RIGA, connected=True)
    autofix._settings.history_path.write_text("{ not json", encoding="utf-8")
    again = AutoFix(_settings(tmp_path, qbit), SwitchGate())
    assert (again.enabled, again.shortlist, again.history.incidents) == (True, [RIGA], [])
    world.run(again, 1)
    assert json.loads(again._settings.history_path.read_text(encoding="utf-8"))["since"] == again.history.since


def test_a_history_that_cannot_be_saved_stops_nothing(tmp_path: Path, qbit: FakeQbittorrent, world: World) -> None:
    _settings(tmp_path, qbit).history_path.mkdir()
    autofix = _autofix(tmp_path, qbit, [RIGA])
    qbit.clog()
    world.run(autofix, 17)
    assert world.did == ["qbittorrent", RIGA]


# --- the page ----------------------------------------------------------


def test_the_page_turns_it_on_and_saves_cities(
    tmp_path: Path, qbit: FakeQbittorrent, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, csrf = _signed_in(_settings(tmp_path, qbit), monkeypatch)
    page = client.post("/autofix/cities", data={"csrf_token": csrf, "city": ["Latvia|Riga", "Germany|Frankfurt"]})
    assert "the 2 cities you ticked" in page.text
    page = client.post("/autofix", data={"csrf_token": csrf, "on": "true"})
    assert 'aria-checked="true"' in page.text
    # Turning it on must not lose the cities.
    assert client.app.state.autofix.shortlist == [RIGA, FRANKFURT]
    assert client.get("/autofix").json()["status"] == "Checking…"

    client.post("/autofix", data={"csrf_token": "forged", "on": "false"})
    assert client.app.state.autofix.enabled is True


def test_the_script_gets_json_answers(tmp_path: Path, qbit: FakeQbittorrent, monkeypatch: pytest.MonkeyPatch) -> None:
    client, csrf = _signed_in(_settings(tmp_path, qbit), monkeypatch)
    client.headers["Accept"] = "application/json"
    tick = {"csrf_token": csrf, "city": "Latvia|Riga", "allowed": "true"}
    saved = client.post("/autofix/city", data=tick).json()
    assert (saved["ok"], saved["on"], saved["cities"]) == (True, False, ["Latvia|Riga"])
    assert "the city you ticked" in saved["plan"]
    turned_on = client.post("/autofix", data={"csrf_token": csrf, "on": "true"}).json()
    assert (turned_on["on"], turned_on["mood"]) == (True, "wait")

    changes = ("/autofix", "/autofix/cities", "/autofix/city")
    for path in changes:
        assert client.post(path, data={**tick, "csrf_token": "forged"}).status_code == 403
    client.post("/logout", data={"csrf_token": csrf})
    for path in changes:
        assert client.post(path, data=tick).status_code == 401
    assert client.app.state.autofix.enabled is True
    assert client.app.state.autofix.shortlist == [RIGA]


def test_one_tick_leaves_the_other_cities_alone(
    tmp_path: Path, qbit: FakeQbittorrent, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, csrf = _signed_in(_settings(tmp_path, qbit), monkeypatch)
    client.post("/autofix/cities", data={"csrf_token": csrf, "city": ["Latvia|Riga", "Germany|Frankfurt"]})

    def tick(city: str, allowed: str) -> list[tuple[str, str]]:
        client.post("/autofix/city", data={"csrf_token": csrf, "city": city, "allowed": allowed})
        return client.app.state.autofix.shortlist

    assert tick("Netherlands|Amsterdam", "true") == [RIGA, FRANKFURT, AMSTERDAM]
    assert tick("Netherlands|Amsterdam", "true") == [RIGA, FRANKFURT, AMSTERDAM]
    assert tick("Latvia|Riga", "false") == [FRANKFURT, AMSTERDAM]
    assert tick("nonsense", "true") == [FRANKFURT, AMSTERDAM]


def test_a_ticked_city_that_is_down_stays_ticked(
    tmp_path: Path, qbit: FakeQbittorrent, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, csrf = _signed_in(_settings(tmp_path, qbit), monkeypatch)
    client.post("/autofix/cities", data={"csrf_token": csrf, "city": ["Latvia|Riga", "Norway|Oslo"]})
    page = client.get("/").text
    assert '<input type="hidden" name="city" value="Norway|Oslo">' in page
    assert '<input type="hidden" name="city" value="Latvia|Riga">' not in page


def test_the_server_runs_the_checks(tmp_path: Path, qbit: FakeQbittorrent, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = replace(_settings(tmp_path, qbit), autofix_check_seconds=0.01)
    qbit.recover()
    with TestClient(create_app(settings)) as client:
        client.app.state.autofix.turn(True)
        deadline = time.monotonic() + 5
        while "Healthy" not in client.app.state.autofix.status and time.monotonic() < deadline:
            time.sleep(0.01)
        assert client.app.state.autofix.status == "Healthy. Connected to 3 peers."


def test_a_switch_from_the_page_is_noted(
    tmp_path: Path, qbit: FakeQbittorrent, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, csrf = _signed_in(_settings(tmp_path, qbit), monkeypatch)
    after_crash: list[AutoFix] = []
    world.mid_switch = lambda: after_crash.append(AutoFix(_settings(tmp_path, qbit), SwitchGate()))
    monkeypatch.setattr("app.switcher.read_current", lambda settings: CurrentLocation(*AMSTERDAM))
    monkeypatch.setattr("app.switcher.apply_location", world._apply)
    monkeypatch.setattr("app.switcher.fetch_exit_info", lambda settings: ExitStatus(ip="203.0.113.1"))
    autofix = client.app.state.autofix
    autofix.turn(True)
    qbit.clog()
    world.run(autofix, 2)
    client.post("/switch", data={"csrf_token": csrf, "country": "Latvia", "city": "Riga"})
    assert [(event.kind, event.city) for event in autofix.events] == [(Kind.MANUAL, RIGA)]
    assert "You switched to Riga" in client.get("/").text
    for either in (autofix, after_crash[0]):
        world.run(either, 2)
        assert either.history.incidents == []


def test_the_restart_leaves_the_vpn_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("app.dockerctl.subprocess.run", fake_run)
    restart_service(_bare_settings(tmp_path), "qbittorrent")
    recreate_dependents(_bare_settings(tmp_path))
    project = ["docker", "compose", "--project-directory", str(tmp_path)]
    assert commands == [
        [*project, "restart", "--no-deps", "qbittorrent"],
        [*project, "up", "-d", "--force-recreate", "--no-deps", "qbittorrent"],
    ]


def test_the_page_says_when_the_key_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, csrf = _signed_in(_bare_settings(tmp_path), monkeypatch)
    page = client.post("/autofix", data={"csrf_token": csrf, "on": "true"})
    assert "Needs a qBittorrent API key" in page.text
    assert 'role="switch"' not in page.text
    assert client.app.state.autofix.enabled is False


def test_a_press_during_another_switch_gets_a_clear_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, csrf = _signed_in(_bare_settings(tmp_path), monkeypatch)
    asyncio.run(client.app.state.gate.acquire())
    response = client.post(
        "/switch",
        data={"csrf_token": csrf, "country": "Latvia", "city": "Riga"},
        headers={"Accept": "application/json"},
    )
    assert response.status_code == 409
    assert "already running" in response.json()["detail"]


def _signed_in(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, str]:
    monkeypatch.setattr("app.locations.fetch_status", lambda url, timeout: SERVERS)
    monkeypatch.setattr("app.main.read_current", lambda settings: CurrentLocation(*AMSTERDAM))
    client = TestClient(create_app(settings))
    client.post("/login", data={"password": "test-password", "csrf_token": _csrf(client.get("/login").text)})
    return client, _csrf(client.get("/").text)


def _csrf(html: str) -> str:
    return html.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]


def _torrent(state: str, seeds: int = 0, name: str = "abc") -> dict:
    return {"hash": name, "state": state, "num_seeds": seeds, "num_leechs": 0}


def _autofix(
    tmp_path: Path,
    qbit: FakeQbittorrent,
    shortlist: list[tuple[str, str]],
    gate: SwitchGate | None = None,
    check_minutes: int = 1,
) -> AutoFix:
    settings = replace(_settings(tmp_path, qbit), autofix_check_seconds=check_minutes * MINUTE)
    autofix = AutoFix(settings, gate or SwitchGate())
    autofix.choose_cities(shortlist)
    autofix.turn(True)
    return autofix


def _settings(tmp_path: Path, qbit: FakeQbittorrent) -> Settings:
    return replace(_bare_settings(tmp_path), qbittorrent_url=qbit.url, qbittorrent_api_key=KEY)


def _bare_settings(tmp_path: Path) -> Settings:
    (tmp_path / ".env").touch()
    return Settings(
        password_hash=PASSWORD_HASH,
        session_secret="test-session-secret-value",
        stack_dir=tmp_path,
        vpn_container="gluetun",
        dependent_services=("qbittorrent",),
    )
