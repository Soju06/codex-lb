"""SQLite persistence for the Multi-Dot MCP Events bridge.

Stored in a dedicated ``dots.db`` next to ``store.db`` so it stays decoupled
from upstream Alembic migrations.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from app.core.config.settings import DEFAULT_HOME_DIR, get_settings

SCOPES = ("events:read", "messages:reply")
ACCESS_TTL_SECONDS = 3600
REFRESH_TTL_SECONDS = 30 * 24 * 3600
CONSENT_TTL_SECONDS = 300
CODE_TTL_SECONDS = 300
DEFAULT_SUBSCRIPTION_TTL_MS = 24 * 3600 * 1000


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class DotsStore:
    def __init__(self, db_path: Path | None = None) -> None:
        if db_path is None:
            data_dir = Path(getattr(get_settings(), "data_dir", DEFAULT_HOME_DIR))
            db_path = data_dir / "dots.db"
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS dots_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    public_base_url TEXT NOT NULL DEFAULT '',
                    owner_key TEXT NOT NULL,
                    api_key TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dots_slots (
                    slot_key TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL UNIQUE,
                    label TEXT NOT NULL DEFAULT '',
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dots_oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    slot_key TEXT NOT NULL,
                    redirect_uris_json TEXT NOT NULL,
                    client_name TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dots_oauth_pending (
                    request_id TEXT PRIMARY KEY,
                    slot_key TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dots_oauth_codes (
                    code_hash TEXT PRIMARY KEY,
                    slot_key TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dots_oauth_grants (
                    grant_id TEXT PRIMARY KEY,
                    slot_key TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    access_hash TEXT NOT NULL UNIQUE,
                    refresh_hash TEXT NOT NULL UNIQUE,
                    access_expires_at REAL NOT NULL,
                    refresh_expires_at REAL NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dots_subscriptions (
                    subscription_id TEXT PRIMARY KEY,
                    slot_key TEXT NOT NULL,
                    event_name TEXT NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'default',
                    callback_url TEXT NOT NULL,
                    secret TEXT NOT NULL,
                    expires_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dots_messages (
                    request_id TEXT PRIMARY KEY,
                    slot_key TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    account_email TEXT NOT NULL DEFAULT '',
                    direction TEXT NOT NULL DEFAULT 'outbound',
                    channel TEXT NOT NULL DEFAULT 'default',
                    prompt_text TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    progress_json TEXT NOT NULL DEFAULT '[]',
                    reply_text TEXT,
                    error_message TEXT,
                    idempotency_key TEXT,
                    superseded_by TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_dots_messages_created ON dots_messages(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_dots_subs_slot ON dots_subscriptions(slot_key);
                """
            )
            row = db.execute("SELECT id FROM dots_config WHERE id = 1").fetchone()
            if row is None:
                now = time.time()
                db.execute(
                    """
                    INSERT INTO dots_config (id, public_base_url, owner_key, api_key, updated_at)
                    VALUES (1, '', ?, ?, ?)
                    """,
                    (secrets.token_urlsafe(36), f"dlb_{secrets.token_urlsafe(32)}", now),
                )

    # ─── Config ───────────────────────────────────────────────────────────────

    def get_config(self) -> dict[str, Any]:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM dots_config WHERE id = 1").fetchone()
            return dict(row)

    def update_config(
        self,
        *,
        public_base_url: str | None = None,
        regenerate_owner_key: bool = False,
        regenerate_api_key: bool = False,
    ) -> dict[str, Any]:
        with closing(self._connect()) as db, db:
            cfg = dict(db.execute("SELECT * FROM dots_config WHERE id = 1").fetchone())
            if public_base_url is not None:
                cfg["public_base_url"] = public_base_url.strip().rstrip("/")
            if regenerate_owner_key:
                cfg["owner_key"] = secrets.token_urlsafe(36)
            if regenerate_api_key:
                cfg["api_key"] = f"dlb_{secrets.token_urlsafe(32)}"
            cfg["updated_at"] = time.time()
            db.execute(
                "UPDATE dots_config SET public_base_url = ?, owner_key = ?, api_key = ?, updated_at = ? WHERE id = 1",
                (cfg["public_base_url"], cfg["owner_key"], cfg["api_key"], cfg["updated_at"]),
            )
            return cfg

    def verify_owner_key(self, candidate: str) -> bool:
        cfg = self.get_config()
        return secrets.compare_digest(candidate.strip(), cfg["owner_key"])

    def verify_api_key(self, candidate: str) -> bool:
        cfg = self.get_config()
        return secrets.compare_digest(candidate.strip(), cfg["api_key"])

    # ─── Slots (1 slot per codex-lb account) ──────────────────────────────────

    def sync_accounts(self, accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = time.time()
        with closing(self._connect()) as db, db:
            existing = {
                row["account_id"]: dict(row)
                for row in db.execute("SELECT * FROM dots_slots ORDER BY CAST(slot_key AS INTEGER), slot_key")
            }
            used_keys = {row["slot_key"] for row in existing.values()}
            next_num = 1
            for acc in accounts:
                acc_id = str(acc.get("accountId") or "")
                if not acc_id:
                    continue
                if acc_id not in existing:
                    while str(next_num) in used_keys:
                        next_num += 1
                    slot_key = str(next_num)
                    used_keys.add(slot_key)
                    label = str(acc.get("alias") or acc.get("displayName") or acc.get("email") or f"Dot {slot_key}")
                    db.execute(
                        """
                        INSERT INTO dots_slots
                        (slot_key, account_id, label, client_id, redirect_uri, created_at, updated_at)
                        VALUES (?, ?, ?, ?, '', ?, ?)
                        """,
                        (slot_key, acc_id, label, f"dots-bridge-{slot_key}", now, now),
                    )
            rows = [
                dict(r) for r in db.execute("SELECT * FROM dots_slots ORDER BY CAST(slot_key AS INTEGER), slot_key")
            ]
            return rows

    def get_slot(self, slot_key: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM dots_slots WHERE slot_key = ?", (slot_key,)).fetchone()
            return dict(row) if row else None

    def list_slots(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            return [
                dict(r) for r in db.execute("SELECT * FROM dots_slots ORDER BY CAST(slot_key AS INTEGER), slot_key")
            ]

    def update_slot(
        self,
        slot_key: str,
        *,
        redirect_uri: str | None = None,
        label: str | None = None,
    ) -> dict[str, Any] | None:
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT * FROM dots_slots WHERE slot_key = ?", (slot_key,)).fetchone()
            if row is None:
                return None
            slot = dict(row)
            if redirect_uri is not None:
                slot["redirect_uri"] = redirect_uri.strip()
            if label is not None and label.strip():
                slot["label"] = label.strip()
            slot["updated_at"] = time.time()
            db.execute(
                "UPDATE dots_slots SET redirect_uri = ?, label = ?, updated_at = ? WHERE slot_key = ?",
                (slot["redirect_uri"], slot["label"], slot["updated_at"], slot_key),
            )
            return slot

    def disconnect_slot(self, slot_key: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM dots_oauth_grants WHERE slot_key = ?", (slot_key,))
            db.execute("DELETE FROM dots_oauth_codes WHERE slot_key = ?", (slot_key,))
            db.execute("DELETE FROM dots_oauth_pending WHERE slot_key = ?", (slot_key,))
            db.execute("DELETE FROM dots_subscriptions WHERE slot_key = ?", (slot_key,))

    # ─── OAuth 2.0 + PKCE S256 + RFC 7591 Dynamic Client Registration ────────

    def register_dynamic_client(
        self,
        slot_key: str,
        redirect_uris: list[str],
        client_name: str = "ChatGPT Dot",
    ) -> dict[str, Any]:
        client_id = f"dyn_{slot_key}_{secrets.token_hex(8)}"
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT INTO dots_oauth_clients (client_id, slot_key, redirect_uris_json, client_name, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (client_id, slot_key, json.dumps(redirect_uris), client_name, now),
            )
        return {
            "client_id": client_id,
            "client_name": client_name,
            "redirect_uris": redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": " ".join(SCOPES),
        }

    def is_valid_client(self, slot_key: str, client_id: str, redirect_uri: str | None = None) -> bool:
        slot = self.get_slot(slot_key)
        if slot is None:
            return False
        if client_id == slot["client_id"]:
            if redirect_uri and slot["redirect_uri"] and redirect_uri != slot["redirect_uri"]:
                return False
            return True
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT redirect_uris_json FROM dots_oauth_clients WHERE client_id = ? AND slot_key = ?",
                (client_id, slot_key),
            ).fetchone()
            if row is None:
                return False
            if redirect_uri:
                uris = json.loads(row["redirect_uris_json"] or "[]")
                if uris and redirect_uri not in uris:
                    return False
            return True

    def create_pending_auth(self, slot_key: str, params: dict[str, Any]) -> str:
        req_id = secrets.token_urlsafe(24)
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM dots_oauth_pending WHERE expires_at <= ?", (now,))
            db.execute(
                "INSERT INTO dots_oauth_pending (request_id, slot_key, params_json, expires_at) VALUES (?, ?, ?, ?)",
                (req_id, slot_key, json.dumps(params), now + CONSENT_TTL_SECONDS),
            )
        return req_id

    def consume_pending_auth(self, request_id: str, slot_key: str) -> dict[str, Any] | None:
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM dots_oauth_pending WHERE expires_at <= ?", (now,))
            row = db.execute(
                "SELECT params_json FROM dots_oauth_pending WHERE request_id = ? AND slot_key = ?",
                (request_id, slot_key),
            ).fetchone()
            if row is None:
                return None
            db.execute("DELETE FROM dots_oauth_pending WHERE request_id = ?", (request_id,))
            return json.loads(row["params_json"])

    def issue_auth_code(self, slot_key: str, params: dict[str, Any]) -> str:
        code = secrets.token_urlsafe(32)
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM dots_oauth_codes WHERE expires_at <= ?", (now,))
            db.execute(
                "INSERT INTO dots_oauth_codes (code_hash, slot_key, params_json, expires_at) VALUES (?, ?, ?, ?)",
                (_digest(code), slot_key, json.dumps(params), now + CODE_TTL_SECONDS),
            )
        return code

    def consume_auth_code(self, code: str, slot_key: str) -> dict[str, Any] | None:
        now = time.time()
        code_hash = _digest(code)
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM dots_oauth_codes WHERE expires_at <= ?", (now,))
            row = db.execute(
                "SELECT params_json FROM dots_oauth_codes WHERE code_hash = ? AND slot_key = ?",
                (code_hash, slot_key),
            ).fetchone()
            if row is None:
                return None
            db.execute("DELETE FROM dots_oauth_codes WHERE code_hash = ?", (code_hash,))
            return json.loads(row["params_json"])

    def issue_tokens(self, slot_key: str, client_id: str, scopes: list[str], resource: str) -> dict[str, Any]:
        access_token = f"dat_{secrets.token_urlsafe(36)}"
        refresh_token = f"drt_{secrets.token_urlsafe(36)}"
        grant_id = secrets.token_urlsafe(16)
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM dots_oauth_grants WHERE refresh_expires_at <= ?", (now,))
            db.execute(
                """
                INSERT INTO dots_oauth_grants (
                    grant_id, slot_key, client_id, scopes, resource,
                    access_hash, refresh_hash, access_expires_at, refresh_expires_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    grant_id,
                    slot_key,
                    client_id,
                    " ".join(scopes),
                    resource,
                    _digest(access_token),
                    _digest(refresh_token),
                    now + ACCESS_TTL_SECONDS,
                    now + REFRESH_TTL_SECONDS,
                    now,
                ),
            )
        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": ACCESS_TTL_SECONDS,
            "refresh_token": refresh_token,
            "scope": " ".join(scopes),
        }

    def refresh_tokens(self, slot_key: str, refresh_token: str, client_id: str) -> dict[str, Any] | None:
        now = time.time()
        rhash = _digest(refresh_token)
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM dots_oauth_grants WHERE refresh_expires_at <= ?", (now,))
            row = db.execute(
                "SELECT * FROM dots_oauth_grants WHERE refresh_hash = ? AND slot_key = ? AND client_id = ?",
                (rhash, slot_key, client_id),
            ).fetchone()
            if row is None:
                return None
            new_access = f"dat_{secrets.token_urlsafe(36)}"
            new_refresh = f"drt_{secrets.token_urlsafe(36)}"
            db.execute(
                """
                UPDATE dots_oauth_grants
                SET access_hash = ?, refresh_hash = ?, access_expires_at = ?, refresh_expires_at = ?
                WHERE grant_id = ?
                """,
                (
                    _digest(new_access),
                    _digest(new_refresh),
                    now + ACCESS_TTL_SECONDS,
                    now + REFRESH_TTL_SECONDS,
                    row["grant_id"],
                ),
            )
            return {
                "access_token": new_access,
                "token_type": "Bearer",
                "expires_in": ACCESS_TTL_SECONDS,
                "refresh_token": new_refresh,
                "scope": row["scopes"],
            }

    def verify_access_token(self, slot_key: str, token: str) -> dict[str, Any] | None:
        now = time.time()
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM dots_oauth_grants WHERE access_hash = ? AND slot_key = ? AND access_expires_at > ?",
                (_digest(token), slot_key, now),
            ).fetchone()
            if row is None:
                return None
            data = dict(row)
            data["scope_list"] = data["scopes"].split()
            return data

    def revoke_token(self, slot_key: str, token: str) -> None:
        thash = _digest(token)
        with closing(self._connect()) as db, db:
            db.execute(
                "DELETE FROM dots_oauth_grants WHERE slot_key = ? AND (access_hash = ? OR refresh_hash = ?)",
                (slot_key, thash, thash),
            )

    def has_active_grant(self, slot_key: str) -> bool:
        now = time.time()
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT 1 FROM dots_oauth_grants WHERE slot_key = ? AND refresh_expires_at > ? LIMIT 1",
                (slot_key, now),
            ).fetchone()
            return row is not None

    # ─── Subscriptions ────────────────────────────────────────────────────────

    def upsert_subscription(
        self,
        *,
        slot_key: str,
        event_name: str,
        channel: str,
        callback_url: str,
        secret: str,
        ttl_ms: int | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        expires_at = (now + (ttl_ms / 1000.0)) if ttl_ms else (now + DEFAULT_SUBSCRIPTION_TTL_MS / 1000.0)
        with closing(self._connect()) as db, db:
            existing = db.execute(
                """
                SELECT subscription_id FROM dots_subscriptions
                WHERE slot_key = ? AND event_name = ? AND channel = ? AND callback_url = ?
                """,
                (slot_key, event_name, channel, callback_url),
            ).fetchone()
            if existing:
                sub_id = existing["subscription_id"]
                db.execute(
                    """
                    UPDATE dots_subscriptions
                    SET secret = ?, expires_at = ?, updated_at = ?
                    WHERE subscription_id = ?
                    """,
                    (secret, expires_at, now, sub_id),
                )
            else:
                sub_id = f"sub_{secrets.token_hex(12)}"
                db.execute(
                    """
                    INSERT INTO dots_subscriptions (
                        subscription_id, slot_key, event_name, channel, callback_url,
                        secret, expires_at, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sub_id, slot_key, event_name, channel, callback_url, secret, expires_at, now, now),
                )
            row = db.execute("SELECT * FROM dots_subscriptions WHERE subscription_id = ?", (sub_id,)).fetchone()
            return dict(row)

    def delete_subscription(self, slot_key: str, event_name: str, channel: str, callback_url: str) -> bool:
        with closing(self._connect()) as db, db:
            cur = db.execute(
                """
                DELETE FROM dots_subscriptions
                WHERE slot_key = ? AND event_name = ? AND channel = ? AND callback_url = ?
                """,
                (slot_key, event_name, channel, callback_url),
            )
            return cur.rowcount > 0

    def list_subscriptions(self, slot_key: str | None = None) -> list[dict[str, Any]]:
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM dots_subscriptions WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,))
            if slot_key is not None:
                rows = db.execute(
                    "SELECT * FROM dots_subscriptions WHERE slot_key = ? ORDER BY updated_at DESC",
                    (slot_key,),
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM dots_subscriptions ORDER BY updated_at DESC").fetchall()
            return [dict(r) for r in rows]

    # ─── Messages & Requests ──────────────────────────────────────────────────

    def create_message(
        self,
        *,
        slot_key: str,
        account_id: str,
        account_email: str,
        prompt_text: str,
        direction: str = "outbound",
        channel: str = "default",
        status: str = "pending",
        reply_text: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with closing(self._connect()) as db, db:
            if idempotency_key:
                existing = db.execute(
                    "SELECT * FROM dots_messages WHERE slot_key = ? AND idempotency_key = ?",
                    (slot_key, idempotency_key),
                ).fetchone()
                if existing:
                    return self._hydrate_message(dict(existing))
            req_id = f"req_{secrets.token_hex(12)}"
            db.execute(
                """
                INSERT INTO dots_messages (
                    request_id, slot_key, account_id, account_email, direction, channel,
                    prompt_text, status, progress_json, reply_text, idempotency_key, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?)
                """,
                (
                    req_id,
                    slot_key,
                    account_id,
                    account_email,
                    direction,
                    channel,
                    prompt_text,
                    status,
                    reply_text,
                    idempotency_key,
                    now,
                    now,
                ),
            )
            row = db.execute("SELECT * FROM dots_messages WHERE request_id = ?", (req_id,)).fetchone()
            return self._hydrate_message(dict(row))

    def get_message(self, request_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM dots_messages WHERE request_id = ?", (request_id,)).fetchone()
            return self._hydrate_message(dict(row)) if row else None

    def list_messages(self, limit: int = 100) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM dots_messages ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._hydrate_message(dict(r)) for r in reversed(rows)]

    def count_active_by_slot(self) -> dict[str, int]:
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT slot_key, COUNT(*) AS cnt FROM dots_messages
                WHERE status IN ('pending', 'in_progress') GROUP BY slot_key
                """
            ).fetchall()
            return {r["slot_key"]: int(r["cnt"]) for r in rows}

    def add_progress(self, request_id: str, text: str, idempotency_key: str) -> dict[str, Any] | None:
        now = time.time()
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT * FROM dots_messages WHERE request_id = ?", (request_id,)).fetchone()
            if row is None:
                return None
            progress = json.loads(row["progress_json"] or "[]")
            if not any(p.get("idempotency_key") == idempotency_key for p in progress):
                progress.append({"text": text, "idempotency_key": idempotency_key, "created_at": now})
            new_status = row["status"] if row["status"] in ("completed", "cancelled") else "in_progress"
            db.execute(
                "UPDATE dots_messages SET status = ?, progress_json = ?, updated_at = ? WHERE request_id = ?",
                (new_status, json.dumps(progress), now, request_id),
            )
            updated = db.execute("SELECT * FROM dots_messages WHERE request_id = ?", (request_id,)).fetchone()
            return self._hydrate_message(dict(updated))

    def set_reply(self, request_id: str, text: str) -> dict[str, Any] | None:
        now = time.time()
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT * FROM dots_messages WHERE request_id = ?", (request_id,)).fetchone()
            if row is None:
                return None
            if row["reply_text"] is not None:
                if row["reply_text"] == text:
                    return self._hydrate_message(dict(row))
                raise ValueError("A different final reply has already been recorded for this request")
            db.execute(
                "UPDATE dots_messages SET status = 'completed', reply_text = ?, updated_at = ? WHERE request_id = ?",
                (text, now, request_id),
            )
            updated = db.execute("SELECT * FROM dots_messages WHERE request_id = ?", (request_id,)).fetchone()
            return self._hydrate_message(dict(updated))

    def set_failed(self, request_id: str, error_message: str) -> dict[str, Any] | None:
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE dots_messages SET status = 'failed', error_message = ?, updated_at = ? WHERE request_id = ?",
                (error_message, now, request_id),
            )
            row = db.execute("SELECT * FROM dots_messages WHERE request_id = ?", (request_id,)).fetchone()
            return self._hydrate_message(dict(row)) if row else None

    def cancel_message(self, request_id: str, superseded_by: str | None = None) -> dict[str, Any] | None:
        now = time.time()
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT * FROM dots_messages WHERE request_id = ?", (request_id,)).fetchone()
            if row is None:
                return None
            if row["status"] == "completed":
                return self._hydrate_message(dict(row))
            db.execute(
                "UPDATE dots_messages SET status = 'cancelled', superseded_by = ?, updated_at = ? WHERE request_id = ?",
                (superseded_by, now, request_id),
            )
            updated = db.execute("SELECT * FROM dots_messages WHERE request_id = ?", (request_id,)).fetchone()
            return self._hydrate_message(dict(updated))

    def clear_messages(self) -> None:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM dots_messages")

    @staticmethod
    def _hydrate_message(row: dict[str, Any]) -> dict[str, Any]:
        row["progress"] = json.loads(row.pop("progress_json", "[]") or "[]")
        return row
