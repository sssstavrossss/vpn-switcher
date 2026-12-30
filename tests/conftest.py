"""Shared by every test file."""

from typing import NoReturn

import pytest

from app.config import Settings
from app.errors import DockerError


@pytest.fixture(autouse=True)
def no_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests away from the real Docker. One that needs an answer sets it."""

    def unavailable(settings: Settings) -> NoReturn:
        raise DockerError("no Docker in tests")

    monkeypatch.setattr("app.locations.gluetun_servers", unavailable)
    monkeypatch.setattr("app.autofix.vpn_state", unavailable)
