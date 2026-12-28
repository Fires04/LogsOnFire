"""The login log and login rate limit must see the real client IP behind a
reverse proxy, and must not be fooled by a forged X-Forwarded-For."""
from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

NPM = "192.168.150.10"
CF_EDGE = "172.70.1.2"
CLIENT = "203.0.113.7"


async def _failed_login(app, headers: dict[str, str], peer: str = NPM) -> int:
    transport = ASGITransport(app=app, client=(peer, 1234))
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        resp = await ac.post(
            "/api/auth/login", json={"email": "admin@example.com", "password": "nope"}, headers=headers
        )
    return resp.status_code


@pytest.mark.parametrize("trusted", [None, f"{NPM},cloudflare"])
@pytest.mark.parametrize(
    ("peer", "headers", "expected"),
    [
        (NPM, {"X-Forwarded-For": CLIENT}, CLIENT),
        (NPM, {"X-Forwarded-For": f"6.6.6.6, {CLIENT}"}, CLIENT),
        (NPM, {"X-Forwarded-For": f"{CLIENT}, {CF_EDGE}", "CF-Connecting-IP": CLIENT}, CLIENT),
        (NPM, {"X-Forwarded-For": CLIENT, "CF-Connecting-IP": "6.6.6.6"}, CLIENT),
        ("198.51.100.9", {"X-Forwarded-For": "6.6.6.6"}, "198.51.100.9"),
    ],
)
async def test_failed_login_logs_real_client_ip(
    client: AsyncClient, capfd, monkeypatch, trusted, peer, headers, expected
):
    if trusted is None:
        monkeypatch.delenv("FIREAUTH_TRUSTED_PROXIES", raising=False)
    else:
        monkeypatch.setenv("FIREAUTH_TRUSTED_PROXIES", trusted)
    assert await _failed_login(client._transport.app, headers, peer) == 401
    lines = [json.loads(line) for line in capfd.readouterr().out.splitlines() if line.startswith("{")]
    record = next(r for r in lines if r.get("event") == "login_failed")
    assert record["ip"] == expected


async def test_login_rate_limit_is_per_real_client(client: AsyncClient):
    app = client._transport.app
    attacker = [await _failed_login(app, {"X-Forwarded-For": "203.0.113.66"}) for _ in range(11)]
    assert attacker[-1] == 429
    assert await _failed_login(app, {"X-Forwarded-For": CLIENT}) == 401


def test_entrypoint_leaves_proxy_headers_to_fireauth(monkeypatch):
    from app import entrypoint

    captured = {}
    monkeypatch.setattr(entrypoint.uvicorn, "run", lambda *a, **kw: captured.update(kw))
    entrypoint.main()
    assert captured["proxy_headers"] is False
    assert "forwarded_allow_ips" not in captured


async def test_malformed_trusted_proxies_fails_at_startup(client: AsyncClient, monkeypatch):
    from app.main import create_app

    monkeypatch.setenv("FIREAUTH_TRUSTED_PROXIES", "private,not-an-ip")
    with pytest.raises(ValueError):
        create_app()
