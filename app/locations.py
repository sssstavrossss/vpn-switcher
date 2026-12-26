"""Load AirVPN's public server list and turn it into country/city rows.

The status document is https://airvpn.org/api/status/. Each server has a
country, a location (city), a continent, and a health flag. Many servers
share one city, so the page shows one row per city.

Gluetun reads the same API and then deletes commas from the location,
because SERVER_CITIES is itself a comma-separated list. "Phoenix, Arizona"
must be written as "Phoenix Arizona" or Gluetun will reject it. The
transformation below is the one in Gluetun's AirVPN updater:

    city = strings.ReplaceAll(location, ", ", " ")
    city = strings.ReplaceAll(city, ",", "")
"""

from __future__ import annotations

import logging
import math
import threading
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from statistics import fmean

import httpx

from app.config import Settings
from app.dockerctl import gluetun_servers
from app.errors import DockerError, LocationError

log = logging.getLogger(__name__)

# A server under this load, in percent, counts as having room.
ROOM_BELOW = 80


@dataclass(frozen=True)
class Location:
    """One city the user can select.

    `city` is the value written to the env file (Gluetun's spelling).
    `label` is AirVPN's own text, which is what the page shows. For most
    European cities the two are identical.
    """

    country: str
    city: str
    label: str
    region: str
    # ISO-style code from AirVPN ("NL"). Empty when the feed omitted it.
    # Used to match an exit lookup that only returned a code.
    country_code: str = ""
    # Average load of the city's working servers, in percent.
    load: float | None = None
    # Average unused bandwidth of those servers, in Gbit/s.
    free: float | None = None
    servers: int = 0
    servers_with_room: int | None = None
    users: int = 0


def gluetun_city(location: str) -> str:
    """Spell a city the way Gluetun's AirVPN server list spells it."""
    city = location.replace(", ", " ")
    city = city.replace(",", "")
    return city.strip()


def same_place(country_a: str, city_a: str, country_b: str, city_b: str) -> bool:
    """True when two country/city pairs name the same Gluetun location."""
    return (
        country_a.strip().casefold() == country_b.strip().casefold()
        and gluetun_city(city_a).casefold() == gluetun_city(city_b).casefold()
    )


def find_location(locations: list[Location], country: str, city: str) -> Location | None:
    for location in locations:
        if same_place(location.country, location.city, country, city):
            return location
    return None


def fold(text: str) -> str:
    """Compare place names without accents or case.

    Gluetun's control server says "Zürich"; AirVPN's list says "Zurich".
    NFKD splits ü into "u" plus a combining mark. Dropping the mark
    leaves "zurich" for both.
    """
    decomposed = unicodedata.normalize("NFKD", text.strip())
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return plain.casefold()


def match_observed(
    locations: list[Location],
    city: str | None,
    country: str | None,
    country_code: str | None = None,
) -> Location | None:
    """Find the list row for a city reported by the exit lookup.

    One city of that name in the whole list is enough. Several cities
    share names across countries (more than one Portland), so then the
    country name or code has to narrow it to a single row. No match
    means the switch stays off: we will not guess.
    """
    if not city or not city.strip():
        return None
    wanted = fold(gluetun_city(city))
    hits = [
        location
        for location in locations
        if fold(location.city) == wanted or fold(gluetun_city(location.label)) == wanted
    ]
    if not hits:
        return None
    if len(hits) == 1:
        if _country_conflicts(hits[0], country, country_code):
            return None
        return hits[0]
    narrowed = [location for location in hits if _country_matches(location, country, country_code)]
    if len(narrowed) == 1:
        return narrowed[0]
    return None


def _country_matches(location: Location, country: str | None, country_code: str | None) -> bool:
    code = _code_of(country, country_code)
    if code and location.country_code and code.casefold() == location.country_code.casefold():
        return True
    if country and not _is_country_code(country):
        return fold(country) == fold(location.country)
    return False


def _country_conflicts(location: Location, country: str | None, country_code: str | None) -> bool:
    """True only when both sides name a country and they disagree.

    A 2-letter code with no code on the list row is not a conflict: we
    cannot compare "NL" to "Netherlands" without the code.
    """
    if country and not _is_country_code(country):
        return fold(country) != fold(location.country)
    code = _code_of(country, country_code)
    if code and location.country_code:
        return code.casefold() != location.country_code.casefold()
    return False


def _code_of(country: str | None, country_code: str | None) -> str | None:
    if country_code and _is_country_code(country_code):
        return country_code
    if country and _is_country_code(country):
        return country
    return None


def _is_country_code(value: str) -> bool:
    return len(value) == 2 and value.isalpha()


def parse_locations(
    payload: dict,
    regions: frozenset[str],
    known: Mapping[tuple[str, str], set[str]] | None = None,
) -> list[Location]:
    """Filter, group by city, and sort the status document.

    `regions` holds lower-case continent names. An empty set keeps every
    continent. Servers Gluetun would skip (health other than "ok") are
    skipped here too, so the page does not offer a city that is down.

    `known` is Gluetun's own list, by city. With it, a city is offered only
    if one of the servers Gluetun would use there still works, and the
    city's numbers come from those servers.
    """
    servers = payload.get("servers")
    if not isinstance(servers, list):
        raise LocationError("AirVPN status response has no servers list.")
    working = [
        server
        for server in servers
        if isinstance(server, dict) and str(server.get("health", "")).casefold() == "ok"
    ]
    # Without addresses in AirVPN's answer, knowing the city has to do.
    has_addresses = any(_addresses(server) for server in working)

    by_city: dict[tuple[str, str], list[dict]] = {}
    for server in working:
        country, city = _text(server, "country_name"), gluetun_city(_text(server, "location"))
        if not country or not city:
            continue
        if regions and _text(server, "continent").casefold() not in regions:
            continue
        by_city.setdefault((country.casefold(), city.casefold()), []).append(server)

    places = []
    for key, listed in by_city.items():
        used = listed
        if known is not None:
            addresses = known.get(key, set())
            if not addresses:
                continue
            if has_addresses:
                used = [server for server in working if addresses & _addresses(server)]
        if used:
            places.append(_location(listed[0], used))
    return sorted(places, key=lambda item: (item.country.casefold(), item.label.casefold()))


def _location(named: dict, servers: list[dict]) -> Location:
    """One city: its name from one server, and its numbers from all it has."""
    loads = [load for server in servers if (load := _number(server, "currentload")) is not None]
    free = [
        max(limit - used, 0) / 1000
        for server in servers
        if (limit := _number(server, "bw_max")) is not None and (used := _number(server, "bw")) is not None
    ]
    return Location(
        country=_text(named, "country_name"),
        city=gluetun_city(_text(named, "location")),
        label=_text(named, "location"),
        region=_text(named, "continent"),
        country_code=_text(named, "country_code").upper(),
        load=fmean(loads) if loads else None,
        free=fmean(free) if free else None,
        servers=len(servers),
        servers_with_room=sum(load < ROOM_BELOW for load in loads) if loads else None,
        users=int(sum(_number(server, "users") or 0 for server in servers)),
    )


def _text(server: dict, key: str) -> str:
    return str(server.get(key) or "").strip()


def _number(server: dict, key: str) -> float | None:
    value = server.get(key)
    return value if isinstance(value, (int, float)) and math.isfinite(value) else None


def _addresses(server: dict) -> set[str]:
    """A server's entry addresses. AirVPN calls them ip_v4_in1, ip_v4_in2, and so on."""
    return {str(value) for key, value in server.items() if key.startswith(("ip_v4_in", "ip_v6_in")) and value}


def load_locations(settings: Settings) -> list[Location]:
    """The cities to offer: AirVPN says they work, and Gluetun can connect.

    AirVPN opens cities and replaces servers after Gluetun's image was built.
    Gluetun refuses to start with a city it does not know, and it cannot
    connect to servers that are gone. Both leave the VPN down.
    """
    payload = fetch_status(settings.airvpn_status_url, settings.location_fetch_timeout)
    every = parse_locations(payload, settings.regions)
    try:
        known = gluetun_servers(settings)
    except DockerError as exc:
        log.warning("Offering every AirVPN city, because Gluetun's list could not be read: %s", exc.message)
        return every
    offered = parse_locations(payload, settings.regions, known)
    cities = {(place.country, place.city) for place in offered}
    left_out = [place.label for place in every if (place.country, place.city) not in cities]
    if left_out:
        log.info("Not offered, because this Gluetun has no server there that still exists: %s", ", ".join(left_out))
    return offered


def fetch_status(url: str, timeout: float) -> dict:
    """GET the status URL. trust_env is off so HTTP_PROXY cannot redirect this call."""
    headers = {"Accept": "application/json", "User-Agent": "vpn-switcher"}
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, trust_env=False) as client:
            response = client.get(url, headers=headers)
            response.raise_for_status()
            payload = response.json()
    except httpx.HTTPError as exc:
        raise LocationError(f"Couldn't reach the AirVPN status API: {exc}") from exc
    except ValueError as exc:
        raise LocationError("AirVPN status API did not return JSON.") from exc
    if not isinstance(payload, dict):
        raise LocationError("AirVPN status API returned an unexpected document.")
    return payload


class LocationCache:
    """Remember the parsed list for a short time.

    A phone reload should not hit AirVPN on every request. The lock is
    held during the fetch so two requests cannot download the list at
    once (a "stampede"). If a later fetch fails and a previous list is
    still in memory, that previous list is used.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._locations: list[Location] | None = None
        self._loaded_at = 0.0
        # After a failed refresh, don't call AirVPN again until this time.
        self._retry_not_before = 0.0

    def get(self) -> list[Location]:
        with self._lock:
            now = time.monotonic()
            if self._fresh(now):
                assert self._locations is not None
                return list(self._locations)
            if self._locations is not None and now < self._retry_not_before:
                return list(self._locations)
            try:
                locations = load_locations(self._settings)
            except LocationError:
                if self._locations is not None:
                    self._retry_not_before = now + 30
                    return list(self._locations)
                raise
            self._locations = locations
            self._loaded_at = now
            self._retry_not_before = 0.0
            return list(locations)

    def _fresh(self, now: float) -> bool:
        return (
            self._locations is not None
            and now - self._loaded_at < self._settings.location_cache_seconds
        )
