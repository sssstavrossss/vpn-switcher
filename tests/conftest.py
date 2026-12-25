"""Shared by every test file."""

import pytest

from app.config import Settings
from app.errors import DockerError


@pytest.fixture(autouse=True)
def no_gluetun_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests away from the real Docker. One that needs the list sets it."""

    def unavailable(settings: Settings) -> dict[tuple[str, str], set[str]]:
        raise DockerError("no Docker in tests")

    monkeypatch.setattr("app.locations.gluetun_servers", unavailable)
