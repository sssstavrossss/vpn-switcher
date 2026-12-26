"""Tests for turning AirVPN's status document into a sorted city list."""

import json
import subprocess
from dataclasses import replace

import pytest

from app.config import Settings
from app.dockerctl import gluetun_servers
from app.errors import DockerError, LocationError
from app.locations import Location, LocationCache, gluetun_city, match_observed, parse_locations

SAMPLE = {
    "servers": [
        {
            "public_name": "One",
            "country_name": "Germany",
            "location": "Frankfurt",
            "continent": "Europe",
            "health": "ok",
        },
        {
            # Same city, second server. The list should keep a single row.
            "public_name": "Two",
            "country_name": "Germany",
            "location": "Frankfurt",
            "continent": "Europe",
            "health": "ok",
        },
        {
            "public_name": "Three",
            "country_name": "Netherlands",
            "location": "Alblasserdam",
            "continent": "Europe",
            "health": "ok",
        },
        {
            "public_name": "Four",
            "country_name": "United States",
            "location": "Phoenix, Arizona",
            "continent": "America",
            "health": "ok",
        },
        {
            "public_name": "Five",
            "country_name": "Sweden",
            "location": "Stockholm",
            "continent": "Europe",
            "health": "down",
        },
        {
            "public_name": "Six",
            "country_name": "Japan",
            "location": "Tokyo",
            "continent": "Asia",
            "health": "ok",
        },
    ]
}


def test_gluetun_strips_commas_the_way_its_updater_does() -> None:
    # Gluetun replaces ", " with a space, then deletes any remaining commas,
    # because SERVER_CITIES is itself comma-separated.
    assert gluetun_city("Zurich") == "Zurich"
    assert gluetun_city("New York City") == "New York City"
    assert gluetun_city("Phoenix, Arizona") == "Phoenix Arizona"
    assert gluetun_city("Phoenix,Arizona") == "PhoenixArizona"


def test_europe_filter_dedupes_and_sorts_country_then_city() -> None:
    locations = parse_locations(SAMPLE, frozenset({"europe"}))
    assert [(item.country, item.city, item.label) for item in locations] == [
        ("Germany", "Frankfurt", "Frankfurt"),
        ("Netherlands", "Alblasserdam", "Alblasserdam"),
    ]


def test_region_filter_is_case_insensitive_and_keeps_other_continents() -> None:
    locations = parse_locations(SAMPLE, frozenset({"america"}))
    assert len(locations) == 1
    assert locations[0].country == "United States"
    assert locations[0].city == "Phoenix Arizona"
    assert locations[0].label == "Phoenix, Arizona"


def test_empty_region_set_keeps_every_healthy_server() -> None:
    locations = parse_locations(SAMPLE, frozenset())
    countries = {item.country for item in locations}
    assert countries == {"Germany", "Netherlands", "United States", "Japan"}
    assert "Sweden" not in countries


def test_a_city_stays_if_any_server_there_is_healthy() -> None:
    payload = {
        "servers": [
            {"country_name": "Germany", "location": "Berlin", "continent": "Europe", "health": "down"},
            {"country_name": "Germany", "location": "Berlin", "continent": "Europe", "health": "ok"},
        ]
    }
    locations = parse_locations(payload, frozenset({"europe"}))
    assert [item.city for item in locations] == ["Berlin"]


def test_country_code_is_kept_for_matching() -> None:
    payload = {
        "servers": [
            {
                "country_name": "Netherlands",
                "country_code": "nl",
                "location": "Amsterdam",
                "continent": "Europe",
                "health": "ok",
            }
        ]
    }
    locations = parse_locations(payload, frozenset())
    assert locations[0].country_code == "NL"


def test_observed_exit_matches_a_list_row() -> None:
    locations = [
        Location("Netherlands", "Amsterdam", "Amsterdam", "Europe", "NL"),
        Location("Switzerland", "Zurich", "Zurich", "Europe", "CH"),
        Location("United States", "Phoenix Arizona", "Phoenix, Arizona", "America", "US"),
        Location("United States", "Portland", "Portland", "America", "US"),
        Location("United Kingdom", "Portland", "Portland", "Europe", "GB"),
    ]
    # ipinfo.io sends the country as a code. One Amsterdam in the list.
    assert match_observed(locations, "Amsterdam", "NL").city == "Amsterdam"
    # Gluetun spells the city with an umlaut; AirVPN does not.
    zurich = match_observed(locations, "Zürich", "Switzerland")
    assert zurich is not None and zurich.city == "Zurich"
    # The comma form is Gluetun's "Phoenix Arizona".
    phoenix = match_observed(locations, "Phoenix, Arizona", "US", "US")
    assert phoenix is not None and phoenix.city == "Phoenix Arizona"
    # Two Portlands. No country, so do not guess. A country picks one.
    assert match_observed(locations, "Portland", None) is None
    portland = match_observed(locations, "Portland", "United States")
    assert portland is not None and portland.country_code == "US"
    # The city exists, but the country disagrees.
    assert match_observed(locations, "Amsterdam", "Germany") is None
    assert match_observed(locations, "Berlin", "Germany") is None


def test_missing_servers_list_is_an_error() -> None:
    with pytest.raises(LocationError):
        parse_locations({"nope": []}, frozenset())


def test_a_city_gluetun_does_not_know_is_not_offered(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr("app.locations.fetch_status", lambda url, timeout: SAMPLE)
    assert [item.city for item in LocationCache(_settings(tmp_path)).get()] == ["Frankfurt", "Alblasserdam"]

    known = {("netherlands", "alblasserdam"): {"192.0.2.1"}, ("united states", "phoenix arizona"): {"192.0.2.2"}}
    monkeypatch.setattr("app.locations.gluetun_servers", lambda settings: known)
    assert [item.city for item in LocationCache(_settings(tmp_path)).get()] == ["Alblasserdam"]
    everywhere = replace(_settings(tmp_path), regions=frozenset())
    assert [item.label for item in LocationCache(everywhere).get()] == ["Alblasserdam", "Phoenix, Arizona"]


def test_a_city_whose_servers_were_all_replaced_is_not_offered(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    def server(country: str, city: str, address: str, health: str = "ok") -> dict:
        place = {"country_name": country, "location": city, "continent": "Europe"}
        return {**place, "health": health, "ip_v4_in1": "198.51.100.1", "ip_v4_in3": address}

    payload = {
        "servers": [
            server("Latvia", "Riga", "192.0.2.99"),
            server("Sweden", "Stockholm", "192.0.2.10"),
            server("Sweden", "Stockholm", "192.0.2.98"),
            # Still listed, but the one server Gluetun knows here is down.
            server("Norway", "Oslo", "192.0.2.20", health="down"),
            server("Norway", "Oslo", "192.0.2.97"),
        ]
    }
    known = {
        ("latvia", "riga"): {"192.0.2.1", "192.0.2.2"},
        ("sweden", "stockholm"): {"192.0.2.10", "192.0.2.11"},
        ("norway", "oslo"): {"192.0.2.20"},
    }
    monkeypatch.setattr("app.locations.fetch_status", lambda url, timeout: payload)
    monkeypatch.setattr("app.locations.gluetun_servers", lambda settings: known)
    assert [item.city for item in LocationCache(_settings(tmp_path)).get()] == ["Stockholm"]


def test_city_numbers_count_only_servers_gluetun_can_reach() -> None:
    def server(address: str, **numbers: object) -> dict:
        place = {"country_name": "Latvia", "location": "Riga", "continent": "Europe", "health": "ok"}
        return {**place, "ip_v4_in1": address, **numbers}

    payload = {
        "servers": [
            server("192.0.2.1", currentload=20, bw=2000, bw_max=10000, users=100),
            server("192.0.2.2", currentload=80, bw=12000, bw_max=10000, users=50),
            server("192.0.2.3", users=7),
            server("192.0.2.99", currentload=1, bw=0, bw_max=20000, users=900),
        ]
    }
    known = {("latvia", "riga"): {"192.0.2.1", "192.0.2.2", "192.0.2.3"}}
    [riga] = parse_locations(payload, frozenset(), known)
    assert (riga.load, riga.free) == (50, 4)
    assert (riga.servers, riga.servers_with_room, riga.users) == (3, 1, 157)


def test_city_numbers_are_unknown_when_airvpn_leaves_them_out() -> None:
    [frankfurt, _] = parse_locations(SAMPLE, frozenset({"europe"}))
    assert (frankfurt.load, frankfurt.free) == (None, None)
    assert (frankfurt.servers, frankfurt.servers_with_room) == (2, None)


@pytest.mark.parametrize("number", [float("nan"), float("inf"), "12", None])
def test_a_number_that_is_not_one_is_left_out(number: object) -> None:
    server = {"country_name": "Latvia", "location": "Riga", "health": "ok"}
    [riga] = parse_locations({"servers": [{**server, "currentload": number, "users": number}]}, frozenset())
    assert (riga.load, riga.users) == (None, 0)


def test_a_server_airvpn_moved_still_counts_for_the_city_gluetun_has_it_in() -> None:
    def server(city: str, address: str, load: int) -> dict:
        place = {"country_name": "Netherlands", "location": city, "continent": "Europe", "health": "ok"}
        return {**place, "ip_v4_in1": address, "currentload": load}

    payload = {"servers": [server("Alblasserdam", "192.0.2.1", 30), server("Amsterdam", "192.0.2.99", 90)]}
    [amsterdam] = parse_locations(payload, frozenset(), {("netherlands", "amsterdam"): {"192.0.2.1"}})
    assert (amsterdam.city, amsterdam.load, amsterdam.servers) == ("Amsterdam", 30, 1)


def test_gluetun_servers_reads_the_running_container(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    riga = {"vpn": "wireguard", "country": "Latvia", "city": "Riga"}
    printed = json.dumps([{**riga, "ips": ["192.0.2.1"]}, {**riga, "ips": ["192.0.2.2", "2001:db8::2"]}])
    commands = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, printed, "")

    monkeypatch.setattr("app.dockerctl.subprocess.run", fake_run)
    settings = replace(_settings(tmp_path), vpn_container="gluetun")
    assert gluetun_servers(settings) == {("latvia", "riga"): {"192.0.2.1", "192.0.2.2", "2001:db8::2"}}
    assert commands[0][:4] == ["docker", "exec", "gluetun", "/gluetun-entrypoint"]

    for unreadable in ("", "[]", "| Region | Country |", '{"servers": 1}', '[{"country": "Latvia"}]'):
        printed = unreadable
        with pytest.raises(DockerError):
            gluetun_servers(settings)


def test_cache_calls_the_api_once_until_it_expires(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    calls = {"n": 0}

    def fake(url: str, timeout: float) -> dict:
        calls["n"] += 1
        return SAMPLE

    monkeypatch.setattr("app.locations.fetch_status", fake)
    settings = _settings(tmp_path)
    cache = LocationCache(settings)
    assert cache.get() == cache.get()
    assert calls["n"] == 1


def test_cache_serves_the_previous_list_when_a_refresh_fails(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    calls = {"n": 0}

    def fake(url: str, timeout: float) -> dict:
        calls["n"] += 1
        if calls["n"] == 1:
            return SAMPLE
        raise LocationError("down")

    monkeypatch.setattr("app.locations.fetch_status", fake)
    # TTL of zero means the next call is already expired, so it tries again.
    settings = replace(_settings(tmp_path), location_cache_seconds=0)
    cache = LocationCache(settings)
    first = cache.get()
    second = cache.get()
    third = cache.get()
    assert second == first == third
    assert calls["n"] == 2


def test_cache_raises_when_it_has_nothing_to_fall_back_on(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    def fake(url: str, timeout: float) -> dict:
        raise LocationError("down")

    monkeypatch.setattr("app.locations.fetch_status", fake)
    cache = LocationCache(_settings(tmp_path))
    with pytest.raises(LocationError):
        cache.get()


def _settings(tmp_path) -> Settings:
    return Settings(
        password_hash="$2b$" + "x" * 50,
        session_secret="test-session-secret-value",
        stack_dir=tmp_path,
        regions=frozenset({"europe"}),
    )
