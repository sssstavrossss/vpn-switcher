"""Ask qBittorrent whether its torrents can reach anyone.

Gluetun's own healthcheck only proves that a few big sites answer. A tunnel
can pass that and still carry no torrent traffic, so this module looks at
what qBittorrent sees: connected peers, and trackers that answer.

Needs qBittorrent 5.2 or newer, which is the first version with WebUI API
keys. The key is sent as a bearer token. qBittorrent refuses login and
logout calls made with a key, so nothing here holds the WebUI password.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

import httpx

from app.config import Settings
from app.errors import QbittorrentDownError, QbittorrentError

log = logging.getLogger(__name__)

_TIMEOUT = 10.0

# States that want data now. Queued and stopped downloads are left out:
# they have no peers because qBittorrent is not asking for any.
_WAITING = frozenset({"downloading", "forcedDL", "stalledDL", "metaDL", "forcedMetaDL"})

# Tracker status codes. 5 is "the tracker replied with an error", which
# still proves that a reply came back through the tunnel.
_ANSWERED = frozenset({2, 5})


class Health(StrEnum):
    IDLE = "idle"
    HEALTHY = "healthy"
    CLOGGED = "clogged"


@dataclass(frozen=True)
class Reading:
    """What qBittorrent reported at one moment. Torrents are named by hash."""

    waiting: frozenset[str]
    connected: frozenset[str]
    peers: int
    tracker_answered: bool

    @property
    def lonely(self) -> bool:
        """Downloads are waiting and nobody is connected."""
        return bool(self.waiting) and not self.connected

    @property
    def health(self) -> Health:
        """A dead torrent is lonely too, but its trackers still answer."""
        if self.connected or self.tracker_answered:
            return Health.HEALTHY
        return Health.CLOGGED if self.waiting else Health.IDLE


def read_torrents(settings: Settings) -> Reading:
    with _client(settings) as client:
        torrents = _get_list(client, "/api/v2/torrents/info")
        waiting = frozenset(_hash(item) for item in torrents if item.get("state") in _WAITING)
        peers = {_hash(item): _count(item, "num_seeds") + _count(item, "num_leechs") for item in torrents}
        connected = frozenset(torrent for torrent, count in peers.items() if count)
        answered = not connected and any(_tracker_answered(client, torrent) for torrent in waiting)
    return Reading(waiting, connected, sum(peers.values()), answered)


def ask_trackers_again(settings: Settings, torrents: Iterable[str]) -> None:
    """Have these torrents contact their trackers as soon as the trackers allow.

    A tracker keeps its last status until the next announce, so one that
    answered before the clog would go on reading as working. Trackers set a
    minimum time between announces, and qBittorrent respects it.
    """
    with _client(settings) as client:
        _send(client, "POST", "/api/v2/torrents/reannounce", data={"hashes": "|".join(sorted(torrents))})


def reached_anyone(settings: Settings) -> bool:
    """Has anything outside answered since qBittorrent started?

    Ask this only after a fresh start. DHT nodes and tracker replies both
    begin at none and are added when an answer arrives, so one of them proves
    that the tunnel carries torrent traffic. In a qBittorrent that has been
    running for a while they can be left over from before the clog.
    """
    with _client(settings) as client:
        info = _get(client, "/api/v2/transfer/info")
        nodes = _count(info, "dht_nodes") if isinstance(info, dict) else 0
        torrents = [item for item in _get_list(client, "/api/v2/torrents/info") if _is_active(item)]
        answered = nodes > 0 or any(_tracker_answered(client, _hash(item)) for item in torrents)
    log.info("Since qBittorrent started: %d DHT nodes, answered=%s", nodes, answered)
    return answered


def _tracker_answered(client: httpx.Client, torrent_hash: str) -> bool:
    rows = _get_list(client, "/api/v2/torrents/trackers", hash=torrent_hash)
    # The rows "** [DHT] **", "** [PeX] **" and "** [LSD] **" report whether
    # the feature is switched on. They say "working" with no network at all.
    return any(
        row.get("status") in _ANSWERED and not str(row.get("url", "")).startswith("** [") for row in rows
    )


def _client(settings: Settings) -> httpx.Client:
    return httpx.Client(
        base_url=settings.qbittorrent_url,
        headers={"Authorization": f"Bearer {settings.qbittorrent_api_key}"},
        timeout=_TIMEOUT,
        trust_env=False,
    )


def _send(client: httpx.Client, method: str, path: str, **kwargs: object) -> httpx.Response:
    try:
        response = client.request(method, path, **kwargs)
    except httpx.HTTPError as exc:
        raise QbittorrentDownError("Can't reach qBittorrent.") from exc
    if response.status_code in {401, 403}:
        raise QbittorrentError("qBittorrent rejected the API key.")
    if response.is_error:
        raise QbittorrentError(f"qBittorrent answered with an error ({response.status_code}).")
    return response


def _get(client: httpx.Client, path: str, **params: str) -> object:
    try:
        return _send(client, "GET", path, params=params).json()
    except ValueError as exc:
        raise QbittorrentError("qBittorrent sent an answer that is not JSON.") from exc


def _get_list(client: httpx.Client, path: str, **params: str) -> list[dict]:
    payload = _get(client, path, **params)
    if not isinstance(payload, list):
        raise QbittorrentError("qBittorrent sent an unexpected answer.")
    return [item for item in payload if isinstance(item, dict)]


def _hash(torrent: dict) -> str:
    return str(torrent.get("hash", ""))


def _is_active(torrent: dict) -> bool:
    return not str(torrent.get("state", "")).startswith("stopped")


def _count(item: dict, key: str) -> int:
    """A count from the API. It uses -1 for "unknown"."""
    value = item.get(key)
    return max(value, 0) if isinstance(value, int) else 0
