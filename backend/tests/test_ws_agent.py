"""Wire-level /ws/agent protocol tests: real WebSocket handshake + auth +
hello, using Starlette's synchronous TestClient (same reasoning as
test_ws_logs.py — httpx's AsyncClient has no WebSocket support). Complements
the higher-level, in-process fake_agent.py-based tests (test_agents_api.py,
test_browse.py, test_log_sources_resolve.py) which exercise the
resolve/browse/start_tail *logic* without needing a real socket.
"""
from __future__ import annotations

import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


def _fresh_app(tmp_path: Path):
    os.environ["DB_PATH"] = str(tmp_path / "test.db")
    os.environ["AGENT_TOKEN_PEPPER"] = "test-pepper-not-for-production-32bytes+"
    os.environ["JWT_SECRET"] = "test-secret-not-for-production-32bytes+"
    os.environ["ADMIN_EMAIL"] = "admin@example.com"
    os.environ["ADMIN_PASSWORD"] = "test-admin-password"
    os.environ["ENV"] = "development"

    from app import config as config_module
    from app import database as database_module
    from app.agents import registry as agent_registry_module
    from app.security import jwt as jwt_module
    from app.tailing import manager as tailing_manager_module

    config_module.get_settings.cache_clear()
    database_module.reset_engine_cache()
    jwt_module.reset_secret_cache()
    agent_registry_module.reset_agent_registry_for_tests()
    tailing_manager_module.reset_tail_manager_for_tests()

    from app.core.rate_limit import limiter as rate_limiter

    rate_limiter.reset()

    from app.main import create_app

    return create_app()


def _enroll_agent(client: TestClient, headers: dict, name: str) -> tuple[str, str]:
    resp = client.post("/api/agents", json={"name": name}, headers=headers)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return body["agent"]["id"], body["token"]


def test_ws_agent_rejects_missing_or_invalid_token(tmp_path: Path):
    app = _fresh_app(tmp_path)
    with TestClient(app) as client:
        try:
            with client.websocket_connect("/ws/agent"):
                raise AssertionError("expected rejection with no Authorization header")
        except Exception:
            pass

        try:
            with client.websocket_connect("/ws/agent", headers={"authorization": "Bearer not-a-real-token"}):
                raise AssertionError("expected rejection with an invalid token")
        except Exception:
            pass


def test_ws_agent_connect_and_hello_update_status(tmp_path: Path):
    app = _fresh_app(tmp_path)
    with TestClient(app) as client:
        client.post("/api/auth/login", json={"email": "admin@example.com", "password": "test-admin-password"})
        headers = {"X-CSRF-Token": client.cookies["csrf_token"]}
        agent_id, token = _enroll_agent(client, headers, "wire-test-agent")

        status_before = client.get(f"/api/agents/{agent_id}").json()
        assert status_before["online"] is False

        with client.websocket_connect("/ws/agent", headers={"authorization": f"Bearer {token}"}) as agent_ws:
            status_during = client.get(f"/api/agents/{agent_id}").json()
            assert status_during["online"] is True

            agent_ws.send_json({"type": "hello", "agent_version": "0.1.0-test"})
            # Give the server a moment to process the hello message and commit.
            for _ in range(20):
                status = client.get(f"/api/agents/{agent_id}").json()
                if status["agent_version"] == "0.1.0-test":
                    break
                time.sleep(0.05)
            else:
                raise AssertionError("agent_version was never updated from hello")

            # Close explicitly *while still inside* the `with` block (i.e.
            # while TestClient's background portal/event loop is still
            # fully alive) and poll here too — exiting the `with` block
            # tears down the portal's task group immediately and can cut
            # off the server's still-running disconnect handler
            # (finally: await mark_disconnected(...)) mid-flight, which
            # would make any assertion made *after* the `with` block
            # unreliable no matter how long it polls.
            agent_ws.close()
            for _ in range(40):
                status_after = client.get(f"/api/agents/{agent_id}").json()
                if status_after["online"] is False:
                    break
                time.sleep(0.05)
            else:
                raise AssertionError("agent was never marked offline after disconnect")


def _login(client: TestClient) -> dict:
    client.post("/api/auth/login", json={"email": "admin@example.com", "password": "test-admin-password"})
    return {"X-CSRF-Token": client.cookies["csrf_token"]}


def _expect_close(ws, code: int) -> None:
    with pytest.raises(WebSocketDisconnect) as exc:
        ws.receive_json()
    assert exc.value.code == code


def _wait_offline(client: TestClient, agent_id: str) -> None:
    for _ in range(40):
        if client.get(f"/api/agents/{agent_id}").json()["online"] is False:
            return
        time.sleep(0.05)
    raise AssertionError("agent was never marked offline after disconnect")


def test_old_connection_closing_does_not_take_down_its_replacement(tmp_path: Path):
    app = _fresh_app(tmp_path)
    with TestClient(app) as client:
        agent_id, token = _enroll_agent(client, _login(client), "reconnecting-agent")
        auth = {"authorization": f"Bearer {token}"}

        with client.websocket_connect("/ws/agent", headers=auth) as old_ws:
            with client.websocket_connect("/ws/agent", headers=auth) as new_ws:
                _expect_close(old_ws, 4401)
                time.sleep(0.2)

                assert client.get(f"/api/agents/{agent_id}").json()["online"] is True
                # The server can still reach the agent over the new socket.
                with ThreadPoolExecutor(1) as pool:
                    pending = pool.submit(client.get, f"/api/agents/{agent_id}/journal-units")
                    request = new_ws.receive_json()
                    assert request["type"] == "list_units"
                    new_ws.send_json(
                        {"type": "list_units_result", "req_id": request["req_id"], "units": ["x.service"]}
                    )
                    assert pending.result(timeout=5).json() == {"units": ["x.service"], "error": None}

                # Finish the server-side cleanup before leaving the `with`
                # block, see test_ws_agent_connect_and_hello_update_status.
                new_ws.close()
                _wait_offline(client, agent_id)


def test_reissuing_token_closes_the_live_connection(tmp_path: Path):
    app = _fresh_app(tmp_path)
    with TestClient(app) as client:
        headers = _login(client)
        agent_id, token = _enroll_agent(client, headers, "leaked-token-agent")

        with client.websocket_connect("/ws/agent", headers={"authorization": f"Bearer {token}"}) as ws:
            assert client.post(f"/api/agents/{agent_id}/reissue-token", headers=headers).status_code == 200
            _expect_close(ws, 4401)
            _wait_offline(client, agent_id)


async def test_replacing_a_connection_closes_its_tails_and_pending_requests(client):
    from app.agents.registry import AgentOfflineError, get_agent_registry
    from app.agents.service import attach_connection
    from app.tailing.manager import get_tail_manager
    from tests.fake_agent import attach_fake_agent

    attach_fake_agent("a1", lambda m: {"lines": []} if m["type"] == "start_tail" else None)
    session, _queue, _ = await get_tail_manager().subscribe("a1", "/var/log/x")
    pending = asyncio.create_task(get_agent_registry().request("a1", {"type": "browse"}))
    await asyncio.sleep(0)

    attach_connection("a1", object())  # type: ignore[arg-type]

    assert session.status == "closed"
    with pytest.raises(AgentOfflineError):
        await pending
