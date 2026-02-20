"""Integration tests run against the *real* Compose stack (`make up-core up-streaming up-features`).

Each fixture skips (not fails) when its service is unreachable, so a developer who started only
`core` still gets meaningful results from the database tests.
"""

from __future__ import annotations

import socket

import pytest

from src.common.config import Settings


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def pytest_collection_modifyitems(items):
    for item in items:
        item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def settings() -> Settings:
    # Host-side defaults in Settings already target the published Compose ports.
    return Settings(_env_file=None, environment="local")


def require(host: str, port: int, what: str) -> None:
    if not port_open(host, port):
        pytest.skip(f"{what} not reachable at {host}:{port} (start the matching Compose profile)")
