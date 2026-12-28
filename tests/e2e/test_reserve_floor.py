from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import httpx
import pytest

from app.core.crypto import TokenEncryptor

REGULAR = "seat-regular"
RESERVE = "seat-reserve"
OPUS = "claude-opus-5-5"
FABLE = "claude-fable-5-2"
AGENT = "claude-cli/2.1.358 (external, t3-code, agent-sdk/0.3.321)"
DESKTOP = "claude-cli/2.1.355 (external, claude-desktop, agent-sdk/0.3.355)"
PROJECTS = "claude-cli/2.1.355 (external, local_projects, agent-sdk/0.3.355)"
CACHE_SECONDS = 5.5


class _Upstream(BaseHTTPRequestHandler):
    served: list[str] = []
    release = threading.Event()

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_POST(self) -> None:
        asked = self.rfile.read(int(self.headers.get("content-length", "0")))
        self.served.append(self.headers["authorization"].removeprefix("Bearer token-"))
        if b"hold this" in asked:
            self.release.wait(20)
        body = json.dumps(
            {
                "id": f"msg_{len(self.served)}",
                "type": "message",
                "role": "assistant",
                "model": OPUS,
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        ).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _Balancer:
    def __init__(self, client: httpx.Client, db: sqlite3.Connection) -> None:
        self.client = client
        self.db = db

    def read(self, account: str, weekly: float, short: float | None = None, *, age_minutes: float = 0) -> None:
        now = datetime.now(timezone.utc)
        recorded = (now - timedelta(minutes=age_minutes)).replace(tzinfo=None)
        windows = [("secondary", weekly, now + timedelta(days=4), 10080)]
        self.db.execute("DELETE FROM usage_history WHERE account_id = ?", (account,))
        if short is not None:
            windows.append(("primary", short, now + timedelta(hours=3), 300))
        for window, used, reset, minutes in windows:
            self.db.execute(
                "INSERT INTO usage_history (account_id, provider, window, used_percent, recorded_at, reset_at,"
                " window_minutes) VALUES (?, 'anthropic', ?, ?, ?, ?, ?)",
                (account, window, used, recorded.isoformat(" "), int(reset.timestamp()), minutes),
            )

    def fable(self, account: str, used: float) -> None:
        now = datetime.now(timezone.utc)
        self.db.execute(
            "INSERT INTO additional_usage_history (account_id, quota_key, limit_name, metered_feature, window,"
            " used_percent, recorded_at, reset_at, window_minutes) VALUES (?, 'anthropic_fable_scoped_weekly',"
            " 'anthropic_fable_scoped_weekly', 'anthropic_messages', 'primary', ?, ?, ?, 10080)",
            (account, used, now.replace(tzinfo=None).isoformat(" "), int((now + timedelta(days=4)).timestamp())),
        )

    def limit(self, account: str, status: str, minutes: int) -> None:
        now = int(time.time())
        reset, blocked = (now + minutes * 60, now) if status != "active" else (None, None)
        self.db.execute(
            "UPDATE accounts SET status = ?, reset_at = ?, blocked_at = ? WHERE id = ?",
            (status, reset, blocked, account),
        )

    def settle(self) -> None:
        time.sleep(CACHE_SECONDS)

    def ask(
        self,
        useragent: str,
        *,
        session: str | None = None,
        model: str = OPUS,
        thread: dict | None = None,
        text: str = "hi",
    ):
        before = len(_Upstream.served)
        body = {"model": model, "max_tokens": 16, "messages": [{"role": "user", "content": text}]}
        response = self.client.post(
            "/v1/messages",
            headers={"user-agent": useragent, "x-claude-code-session-id": session or str(uuid4())},
            json=body | ({"thread": thread} if thread else {}),
        )
        served = _Upstream.served[before:]
        return response, served[-1] if served else None


@pytest.fixture
def balancer(tmp_path):
    _Upstream.served = []
    _Upstream.release.clear()
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    key_file = tmp_path / "key"
    encryptor = TokenEncryptor(key_file=key_file)
    env = {
        **os.environ,
        "AGENT_LB_DATA_DIR": str(tmp_path),
        "AGENT_LB_ENCRYPTION_KEY_FILE": str(key_file),
        "AGENT_LB_DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'store.db'}",
        "AGENT_LB_ANTHROPIC_UPSTREAM_BASE_URL": f"http://127.0.0.1:{upstream.server_port}",
        "AGENT_LB_USAGE_REFRESH_ENABLED": "false",
        "AGENT_LB_PROXY_UNAUTHENTICATED_HEADROOM_FLOOR_PERCENT": "0",
        "AGENT_LB_PROXY_UNAUTHENTICATED_ACCOUNT_CONCURRENCY_LIMIT": "1",
        "AGENT_LB_PROXY_UNAUTHENTICATED_RESPECT_TEAM_POOL_SHARE": "false",
        "AGENT_LB_POOL_RESERVE_FLOORS": f"{RESERVE}=20",
    }
    with (tmp_path / "agent-lb.log").open("w") as log:
        with subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)], env=env, stdout=log, stderr=log
        ) as server:
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20, trust_env=False) as client:
                    for _ in range(300):
                        if server.poll() is not None:
                            pytest.fail((tmp_path / "agent-lb.log").read_text()[-3000:])
                        try:
                            if client.get("/health/ready").is_success:
                                break
                        except httpx.TransportError:
                            pass
                        time.sleep(0.1)
                    else:
                        pytest.fail("Fixture service never became ready")
                    db = sqlite3.connect(tmp_path / "store.db", isolation_level=None, timeout=10)
                    for account in (REGULAR, RESERVE):
                        db.execute(
                            "INSERT INTO accounts (id, email, provider, plan_type, access_token_encrypted,"
                            " refresh_token_encrypted, last_refresh, status, access_expires_at)"
                            " VALUES (?, ?, 'anthropic', 'claude', ?, ?, ?, 'active', ?)",
                            (
                                account,
                                f"{account}@example.invalid",
                                encryptor.encrypt(f"token-{account}"),
                                encryptor.encrypt("refresh"),
                                datetime.now(timezone.utc).replace(tzinfo=None).isoformat(" "),
                                (datetime.now(timezone.utc) + timedelta(days=1)).replace(tzinfo=None).isoformat(" "),
                            ),
                        )
                    yield _Balancer(client, db)
                    db.close()
            finally:
                server.terminate()
                server.wait(timeout=30)
                upstream.shutdown()


def _refused(response: httpx.Response, served: str | None) -> bool:
    return response.status_code == 429 and served is None


@pytest.mark.e2e
def test_agents_stop_at_the_floor_and_projects_do_not(balancer):
    session = str(uuid4())

    balancer.read(REGULAR, 96)
    balancer.read(RESERVE, 5)
    assert balancer.ask(AGENT)[1] == REGULAR
    assert balancer.ask(PROJECTS)[1] == REGULAR

    balancer.read(REGULAR, 100)
    balancer.read(RESERVE, 79)
    balancer.settle()
    assert balancer.ask(AGENT, session=session)[1] == RESERVE
    started, served = balancer.ask(AGENT, session=session, thread={"type": "create"})
    assert served == RESERVE
    resumed = {"type": "continue", "previous_message_id": started.json()["id"]}
    assert balancer.ask(AGENT, thread=resumed)[1] == RESERVE

    balancer.read(RESERVE, 80)
    balancer.settle()
    for useragent, key in ((AGENT, session), (AGENT, None), (DESKTOP, None), ("claude-cli/2.1.358", None)):
        response, served = balancer.ask(useragent, session=key)
        assert _refused(response, served), response.text
        assert "kept for its owner" in response.text and "Reset at" in response.text
        assert int(response.headers["retry-after"]) > 3600
    route = balancer.client.post("/api/anthropic/session-route", json={"sessionId": str(uuid4()), "model": OPUS})
    assert route.status_code == 429
    pool = balancer.client.get("/api/pools/headroom").json()["pools"]["anthropic"]
    assert pool["exhausted"] is True and pool["usable"] == 0
    assert balancer.ask(PROJECTS)[1] == RESERVE

    response, served = balancer.ask(AGENT, thread=resumed)
    assert response.status_code == 404 and "Replay the full conversation" in response.text and served is None
    assert balancer.ask(PROJECTS, thread=resumed)[1] == RESERVE

    balancer.read(REGULAR, 10)
    balancer.settle()
    assert balancer.ask(AGENT, session=session)[1] == REGULAR
    assert balancer.ask(PROJECTS)[1] == REGULAR


@pytest.mark.e2e
def test_short_window_stale_reading_and_fable_share_hold_the_floor(balancer):
    balancer.read(REGULAR, 100)
    balancer.read(RESERVE, 10, 80)
    response, served = balancer.ask(AGENT)
    assert _refused(response, served), response.text
    assert balancer.ask(PROJECTS)[1] == RESERVE

    balancer.read(RESERVE, 10, 79)
    balancer.settle()
    response, served = balancer.ask(AGENT, model=FABLE)
    assert _refused(response, served), response.text
    balancer.fable(RESERVE, 79)
    balancer.settle()
    assert balancer.ask(AGENT, model=FABLE)[1] == RESERVE
    balancer.fable(RESERVE, 80)
    balancer.settle()
    assert balancer.ask(AGENT)[1] == RESERVE
    response, served = balancer.ask(AGENT, model=FABLE)
    assert _refused(response, served), response.text
    assert balancer.ask(PROJECTS, model=FABLE)[1] == RESERVE

    balancer.read(RESERVE, 10, age_minutes=45)
    balancer.settle()
    response, served = balancer.ask(AGENT)
    assert _refused(response, served), response.text
    assert balancer.ask(PROJECTS)[1] == RESERVE


@pytest.mark.e2e
def test_a_briefly_full_regular_account_does_not_report_the_floor_reset(balancer):
    balancer.read(REGULAR, 10)
    balancer.read(RESERVE, 85)
    holder = threading.Thread(target=balancer.ask, args=(AGENT,), kwargs={"text": "hold this"})
    holder.start()
    for _ in range(100):
        if _Upstream.served:
            break
        time.sleep(0.1)
    assert _Upstream.served == [REGULAR]
    response, served = balancer.ask(AGENT)
    assert served is None and response.status_code in {429, 503}, response.text
    assert int(response.headers.get("retry-after", "0")) < 3600
    assert balancer.ask(PROJECTS)[1] == RESERVE
    _Upstream.release.set()
    holder.join(timeout=20)
    assert balancer.ask(AGENT)[1] == REGULAR


@pytest.mark.e2e
@pytest.mark.parametrize("useragent", [AGENT, PROJECTS])
def test_reserve_keeps_serving_while_the_regular_account_cannot(balancer, useragent):
    balancer.read(REGULAR, 10)
    balancer.read(RESERVE, 10)
    session = str(uuid4())
    holder = threading.Thread(target=balancer.ask, args=(AGENT,), kwargs={"text": "hold this"})
    holder.start()
    for _ in range(100):
        if _Upstream.served:
            break
        time.sleep(0.1)
    assert _Upstream.served == [REGULAR]
    for _ in range(3):
        response, served = balancer.ask(useragent, session=session)
        assert served == RESERVE, response.text
    started, served = balancer.ask(useragent, thread={"type": "create"})
    assert served == RESERVE
    resumed = {"type": "continue", "previous_message_id": started.json()["id"]}
    assert balancer.ask(useragent, thread=resumed)[1] == RESERVE
    _Upstream.release.set()
    holder.join(timeout=20)

    balancer.limit(REGULAR, "rate_limited", 60)
    balancer.settle()
    assert balancer.ask(useragent, thread=resumed)[1] == RESERVE
    assert balancer.ask(useragent, session=session)[1] == RESERVE

    balancer.limit(REGULAR, "active", 0)
    balancer.settle()
    assert balancer.ask(useragent, session=session)[1] == REGULAR
    response, served = balancer.ask(useragent, thread=resumed)
    if useragent == AGENT:
        assert response.status_code == 404 and served is None
    else:
        assert served == RESERVE
