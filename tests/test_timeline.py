"""The history card: its sentence, its 90 bars, and its list."""

import subprocess
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth import hash_password
from app.autofix import AutoFix, Event, Kind, Outcome
from app.config import Settings
from app.dockerctl import VpnState, vpn_state
from app.errors import DockerError
from app.history import Happened, Incident
from app.main import create_app
from app.switcher import CurrentLocation, SwitchGate
from app.timeline import DAYS, LINES, Level, timeline

NOW = datetime(2026, 12, 30, 12, 0)
RIGA = ("Latvia", "Riga")
MINUTE = 60.0


@pytest.fixture
def autofix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AutoFix:
    """One that has kept track for a year and saw nothing."""
    monkeypatch.setattr("app.timeline.time.time", NOW.timestamp)
    autofix = AutoFix(_settings(tmp_path), SwitchGate())
    autofix.history.since = _at(days_ago=365)
    return autofix


def test_quiet_months(autofix: AutoFix) -> None:
    history = timeline(autofix)
    assert history["summary"] == "No trouble in the last 90 days."
    assert [day["level"] for day in history["days"]] == [Level.QUIET] * DAYS
    assert (history["days"][0]["date"], history["days"][-1]["date"]) == ("2 Oct", "30 Dec")
    assert history["lines"] == []


def test_both_kinds_of_entries_share_one_list(autofix: AutoFix) -> None:
    autofix.events = [
        Event(_at(3), Kind.RESTART, outcome=Outcome.NO_HELP),
        Event(_at(3) + 5 * MINUTE, Kind.SWITCH, RIGA, outcome=Outcome.FIXED),
    ]
    autofix.history.incidents = [
        Incident(Happened.STUCK, _at(5), _at(5) + 8 * MINUTE),
        Incident(Happened.DOWN, _at(2), _at(2) + 180 * MINUTE),
        Incident(Happened.SWITCHED, _at(0), _at(0), "Riga"),
    ]
    history = timeline(autofix)
    assert [(line.day, line.what, line.result) for line in history["lines"]] == [
        ("", "You switched to Riga", ""),
        ("28 Dec", "The VPN was down", "For 3 hours."),
        ("27 Dec", "Switched to Riga", "That fixed it."),
        ("27 Dec", "Restarted qBittorrent", "Didn't help."),
        ("25 Dec", "Downloads got stuck", "They recovered after 8 min."),
    ]
    assert [day["level"] for day in history["days"][-6:]] == [
        Level.TROUBLE,
        Level.QUIET,
        Level.TROUBLE,
        Level.TROUBLE,
        Level.QUIET,
        Level.CHANGE,
    ]
    assert history["days"][-4]["what"] == "Restarted qBittorrent, Switched to Riga"
    assert history["summary"] == "Trouble on 3 days in the last 90 days."


def test_the_same_thing_on_one_day_is_one_line(autofix: AutoFix) -> None:
    restarts = [_at(2), _at(2) + MINUTE, _at(2) + 2 * MINUTE, _at(1)]
    autofix.history.incidents = [Incident(Happened.RESTARTED, at, at) for at in restarts]
    history = timeline(autofix)
    assert [(f"{line.at:%H:%M}", line.day, line.what) for line in history["lines"]] == [
        ("12:00", "29 Dec", "The VPN restarted"),
        ("12:02", "28 Dec", "The VPN restarted 3 times"),
    ]
    assert history["summary"] == "No trouble in the last 90 days."


def test_an_outage_is_on_top_while_it_lasts(autofix: AutoFix) -> None:
    for minutes_ago in reversed(range(23)):
        autofix.history.saw_vpn(VpnState(up=False, started_at=0), NOW.timestamp() - minutes_ago * MINUTE)
    history = timeline(autofix)
    assert (history["days"][-1]["level"], history["summary"]) == (Level.TROUBLE, "Trouble on 1 day in the last 90 days.")

    autofix.history.saw_vpn(VpnState(up=False, started_at=0), NOW.timestamp() + MINUTE)
    assert timeline(autofix)["latest"] == history["latest"]
    now = NOW.timestamp()
    autofix.history.add(Incident(Happened.SWITCH_FAILED, now, now, "Riga"))
    assert [(line.what, line.result) for line in timeline(autofix)["lines"]] == [
        ("The VPN is down", "Not back yet."),
        ("You switched to Riga", "It did not connect."),
    ]


def test_a_fix_nobody_watched_says_so(autofix: AutoFix) -> None:
    autofix.events = [Event(_at(1), Kind.RESTART)]
    assert timeline(autofix)["lines"][0].result == "Auto-fix was turned off before it could tell."


def test_an_outage_over_midnight_marks_both_days(autofix: AutoFix) -> None:
    autofix.history.incidents = [Incident(Happened.DOWN, _at(3), _at(1))]
    levels = [day["level"] for day in timeline(autofix)["days"][-5:]]
    assert levels == [Level.QUIET, Level.TROUBLE, Level.TROUBLE, Level.TROUBLE, Level.QUIET]


def test_a_dead_download_is_not_trouble(autofix: AutoFix) -> None:
    autofix.events = [Event(_at(1), Kind.RESTART, outcome=Outcome.VPN_FINE)]
    assert timeline(autofix)["summary"] == "No trouble in the last 90 days."


def test_it_does_not_claim_days_it_did_not_see(autofix: AutoFix) -> None:
    autofix.history.since = _at(0)
    # From before it kept track, for example put there by hand.
    autofix.history.incidents = [Incident(Happened.RESTARTED, _at(10), _at(10))]
    autofix.events = [Event(_at(8), Kind.RESTART, outcome=Outcome.FIXED)]
    history = timeline(autofix)
    assert history["summary"] == "It started keeping track today."
    assert [day["what"] for day in history["days"][-12:-9]] == ["Not recorded", "The VPN restarted", "Not recorded"]
    assert history["days"][-1] == {"date": "30 Dec", "level": Level.QUIET, "what": "Quiet"}

    autofix.history.since = _at(4)
    assert timeline(autofix)["summary"] == "No trouble since 26 Dec."
    autofix.history.incidents = [Incident(Happened.STUCK, _at(1), _at(1) + 6 * MINUTE)]
    assert timeline(autofix)["summary"] == "Trouble on 1 day since 26 Dec."


def test_old_entries_leave_the_list_with_their_bar(autofix: AutoFix) -> None:
    autofix.history.incidents = [Incident(Happened.STUCK, _at(ago), _at(ago)) for ago in (DAYS, DAYS - 1)]
    history = timeline(autofix)
    assert [line.day for line in history["lines"]] == ["2 Oct"]
    assert history["summary"] == "Trouble on 1 day in the last 90 days."


def test_the_list_stays_short(autofix: AutoFix) -> None:
    autofix.events = [Event(_at(ago), Kind.RESTART, outcome=Outcome.VPN_FINE) for ago in reversed(range(60))]
    lines = timeline(autofix)["lines"]
    assert (len(lines), lines[0].day) == (LINES, "")


def test_an_open_page_hears_about_every_change(autofix: AutoFix, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {timeline(autofix)["latest"]}
    autofix.events = [Event(_at(1), Kind.RESTART)]
    seen.add(timeline(autofix)["latest"])
    autofix._on_since = _at(2)
    seen.add(timeline(autofix)["latest"])
    autofix.events = [Event(_at(1), Kind.RESTART, outcome=Outcome.FIXED)]
    seen.add(timeline(autofix)["latest"])
    autofix.history.incidents = [Incident(Happened.STUCK, _at(0), _at(0) + 6 * MINUTE)]
    seen.add(timeline(autofix)["latest"])
    monkeypatch.setattr("app.timeline.time.time", (NOW + timedelta(days=1)).timestamp)
    seen.add(timeline(autofix)["latest"])
    assert len(seen) == 6


def test_the_page_shows_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.locations.fetch_status", lambda url, timeout: {"servers": []})
    monkeypatch.setattr("app.main.read_current", lambda settings: CurrentLocation(*RIGA))
    client = TestClient(create_app(_settings(tmp_path)))
    assert "History" not in client.get("/").text
    csrf = client.get("/login").text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
    page = client.post("/login", data={"password": "test-password", "csrf_token": csrf}).text
    assert "It started keeping track today." in page
    assert page.count("<i data-level=") == DAYS
    assert "Earlier" not in page

    now = datetime.now().timestamp()
    history = client.app.state.autofix.history
    for minutes in (6, 7, 8, 9):
        history.add(Incident(Happened.STUCK, now - minutes * MINUTE, now))
        assert f"<b>Downloads got stuck</b><br>They recovered after {minutes} min." in client.get("/").text
    page = client.get("/").text
    assert "<summary>Earlier</summary>" in page
    assert f'data-latest="{client.get("/autofix").json()["latest"]}"' in page


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("healthy running 2026-12-27T10:35:00.123456789Z\n", True),
        ("none running 2026-12-27T10:35:00Z\n", True),
        ("starting running 2026-12-27T10:35:00Z\n", False),
        ("unhealthy running 2026-12-27T10:35:00Z\n", False),
        ("none exited 2026-12-27T10:35:00Z\n", False),
    ],
)
def test_vpn_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, expected: bool) -> None:
    monkeypatch.setattr(
        "app.dockerctl.subprocess.run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, answer, ""),
    )
    state = vpn_state(_settings(tmp_path))
    assert (state.up, int(state.started_at)) == (expected, 1_798_367_700)


def test_a_stopped_vpn_is_found_without_its_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "ps" in command:
            return subprocess.CompletedProcess(command, 0, "abc123\n" if "--all" in command else "", "")
        assert command[-1] == "abc123"
        return subprocess.CompletedProcess(command, 0, "none exited 2026-12-27T10:35:00Z\n", "")

    monkeypatch.setattr("app.dockerctl.subprocess.run", fake_run)
    assert vpn_state(replace(_settings(tmp_path), vpn_container=None)).up is False


def test_an_unreadable_vpn_state_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.dockerctl.subprocess.run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "healthy running never\n", ""),
    )
    with pytest.raises(DockerError):
        vpn_state(_settings(tmp_path))


def _at(days_ago: float) -> float:
    return (NOW - timedelta(days=days_ago)).timestamp()


def _settings(tmp_path: Path) -> Settings:
    (tmp_path / ".env").touch()
    return Settings(
        password_hash=hash_password("test-password"),
        session_secret="test-session-secret-value",
        stack_dir=tmp_path,
        vpn_container="gluetun",
        dependent_services=("qbittorrent",),
    )
