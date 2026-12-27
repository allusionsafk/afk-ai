"""The dashboard answers only to its own address, not to a name a web page made up."""

from __future__ import annotations

import asyncio

import pytest

from localai import dashboard


def status_for(host: str, served_on: str = "127.0.0.1") -> int:
    """POST to an endpoint that does not exist; 404 means the app was reached."""
    seen: list[int] = []

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.start":
            seen.append(int(str(message["status"])))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/checks/no-such-check",
        "raw_path": b"/api/checks/no-such-check",
        "query_string": b"",
        "headers": [(b"host", host.encode())],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8765),
    }
    asyncio.run(dashboard.create_app(served_on)(scope, receive, send))
    return seen[0]


@pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost:8765"])
def test_own_address_reaches_the_app(host: str) -> None:
    assert status_for(host) == 404


@pytest.mark.parametrize(
    "host", ["attacker.example", "attacker.example:8765", "127.0.0.1.nip.io"]
)
def test_rebound_name_is_refused(host: str) -> None:
    assert status_for(host) == 400


def test_a_chosen_address_is_answered_too() -> None:
    assert status_for("192.0.2.7:8765", served_on="192.0.2.7") == 404
