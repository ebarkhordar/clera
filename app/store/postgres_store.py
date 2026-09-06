"""PostgreSQL-backed implementation of the shared store API.

The backend is optional and selected through ``STORE_BACKEND=postgres``.
It keeps the same function surface and dataclasses as the SQLite backend so
call sites do not need to know which database is in use.
"""

from __future__ import annotations

import os
import threading

import psycopg
from psycopg.rows import dict_row

from app.config import settings
from app.store.models import (
    Activity,
    Connection,
    Contact,
    Draft,
    ManagedBot,
    Message,
)
from app.store.models import (
    Settings as ConnectionSettings,
)

_lock = threading.RLock()
_conn: psycopg.Connection | None = None
_dsn_override: str | None = None

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS connections (
        business_connection_id TEXT PRIMARY KEY,
        owner_user_id INTEGER NOT NULL,
        can_reply BOOLEAN NOT NULL DEFAULT FALSE,
        is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
        spent_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
        tone TEXT NOT NULL,
        tier TEXT NOT NULL,
        auto_send BOOLEAN NOT NULL DEFAULT TRUE,
        paused BOOLEAN NOT NULL DEFAULT FALSE,
        active_start INTEGER NOT NULL DEFAULT 0,
        active_end INTEGER NOT NULL DEFAULT 24,
        allowlist JSONB NOT NULL DEFAULT '[]'::jsonb,
        digest_last_day TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS drafts (
        id BIGSERIAL PRIMARY KEY,
        business_connection_id TEXT NOT NULL,
        target_chat_id BIGINT NOT NULL,
        incoming_text TEXT NOT NULL,
        proposed_text TEXT NOT NULL,
        cost_usd DOUBLE PRECISION NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id BIGSERIAL PRIMARY KEY,
        business_connection_id TEXT NOT NULL,
        chat_id BIGINT NOT NULL,
        direction TEXT NOT NULL,
        sender_id BIGINT,
        text TEXT NOT NULL,
        ts BIGINT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_messages_thread
        ON messages (business_connection_id, chat_id, id)
    """,
    """
    CREATE TABLE IF NOT EXISTS managed_bots (
        bot_user_id BIGINT PRIMARY KEY,
        owner_user_id BIGINT NOT NULL,
        token TEXT NOT NULL,
        username TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        created_at BIGINT NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS contacts (
        business_connection_id TEXT NOT NULL,
        chat_id BIGINT NOT NULL,
        name TEXT,
        profile TEXT NOT NULL DEFAULT '',
        message_count INTEGER NOT NULL DEFAULT 0,
        updated_at BIGINT NOT NULL DEFAULT 0,
        muted BOOLEAN NOT NULL DEFAULT FALSE,
        PRIMARY KEY (business_connection_id, chat_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS activity (
        id BIGSERIAL PRIMARY KEY,
        business_connection_id TEXT NOT NULL,
        chat_id BIGINT NOT NULL,
        kind TEXT NOT NULL,
        snippet TEXT NOT NULL,
        ts BIGINT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_activity_conn_ts
        ON activity (business_connection_id, ts)
    """,
)


def _dsn() -> str:
    return _dsn_override or settings.postgres_dsn or os.environ.get("POSTGRES_DSN", "")


def _connect(dsn: str) -> psycopg.Connection:
    if not dsn:
        raise RuntimeError(
            "STORE_BACKEND=postgres requires POSTGRES_DSN, for example "
            "postgresql://clera:password@localhost:5432/clera"
        )
    conn = psycopg.connect(dsn, row_factory=dict_row)
    with conn.cursor() as cur:
        for statement in _SCHEMA:
            cur.execute(statement)
    conn.commit()
    return conn


def _c() -> psycopg.Connection:
    global _conn
    if _conn is None or _conn.closed:
        _conn = _connect(_dsn())
    return _conn


def reset_for_tests(dsn: str | None = None) -> None:
    """Reconnect and clear all tables for an integration test database."""
    global _conn, _dsn_override
    with _lock:
        if _conn is not None and not _conn.closed:
            _conn.close()
        _dsn_override = dsn
        conn = _c()
        conn.execute(
            "TRUNCATE activity, contacts, managed_bots, messages, drafts, connections "
            "RESTART IDENTITY CASCADE"
        )
        conn.commit()


def _fetchone(query: str, params: tuple = ()):
    with _lock:
        conn = _c()
        row = conn.execute(query, params).fetchone()
        conn.commit()
        return row


def _fetchall(query: str, params: tuple = ()):
    with _lock:
        conn = _c()
        rows = conn.execute(query, params).fetchall()
        conn.commit()
        return rows


def _row_to_connection(row) -> Connection:
    return Connection(
        business_connection_id=row["business_connection_id"],
        owner_user_id=row["owner_user_id"],
        can_reply=bool(row["can_reply"]),
        is_enabled=bool(row["is_enabled"]),
        spent_usd=row["spent_usd"],
        settings=ConnectionSettings(
            tone=row["tone"],
            tier=row["tier"],
            auto_send=bool(row["auto_send"]),
            paused=bool(row["paused"]),
            active_hours=(row["active_start"], row["active_end"]),
            allowlist=set(row["allowlist"]),
        ),
    )


def _row_to_draft(row) -> Draft:
    return Draft(
        draft_id=f"d{row['id']}",
        business_connection_id=row["business_connection_id"],
        target_chat_id=row["target_chat_id"],
        incoming_text=row["incoming_text"],
        proposed_text=row["proposed_text"],
        cost_usd=row["cost_usd"],
        status=row["status"],
    )


def _draft_pk(draft_id: str) -> int | None:
    try:
        return int(draft_id.lstrip("d"))
    except ValueError:
        return None


def upsert_connection(
    business_connection_id: str, owner_user_id: int, can_reply: bool
) -> Connection:
    with _lock:
        conn = _c()
        existing = conn.execute(
            "SELECT 1 FROM connections WHERE business_connection_id = %s",
            (business_connection_id,),
        ).fetchone()
        if existing is None:
            defaults = ConnectionSettings()
            conn.execute(
                "INSERT INTO connections "
                "(business_connection_id, owner_user_id, can_reply, is_enabled, tone, tier, "
                "auto_send) VALUES (%s, %s, %s, TRUE, %s, %s, %s)",
                (
                    business_connection_id,
                    owner_user_id,
                    can_reply,
                    defaults.tone,
                    settings.default_tier,
                    defaults.auto_send,
                ),
            )
        else:
            conn.execute(
                "UPDATE connections SET owner_user_id = %s, can_reply = %s, is_enabled = TRUE "
                "WHERE business_connection_id = %s",
                (owner_user_id, can_reply, business_connection_id),
            )
        conn.commit()
    got = get_connection(business_connection_id)
    assert got is not None
    return got


def disable_connection(business_connection_id: str) -> None:
    with _lock:
        conn = _c()
        conn.execute(
            "UPDATE connections SET is_enabled = FALSE WHERE business_connection_id = %s",
            (business_connection_id,),
        )
        conn.commit()


def get_connection(business_connection_id: str) -> Connection | None:
    row = _fetchone(
        "SELECT * FROM connections WHERE business_connection_id = %s",
        (business_connection_id,),
    )
    return _row_to_connection(row) if row else None


def list_connections(enabled_only: bool = True) -> list[Connection]:
    query = "SELECT * FROM connections"
    if enabled_only:
        query += " WHERE is_enabled = TRUE"
    return [_row_to_connection(row) for row in _fetchall(query)]


def get_connection_by_owner(owner_user_id: int) -> Connection | None:
    row = _fetchone(
        "SELECT * FROM connections WHERE owner_user_id = %s ORDER BY is_enabled DESC LIMIT 1",
        (owner_user_id,),
    )
    return _row_to_connection(row) if row else None


def update_connection_settings(
    business_connection_id: str,
    *,
    auto_send: bool | None = None,
    paused: bool | None = None,
    tone: str | None = None,
    tier: str | None = None,
) -> None:
    sets, args = [], []
    for column, value in (
        ("auto_send", auto_send),
        ("paused", paused),
        ("tone", tone),
        ("tier", tier),
    ):
        if value is not None:
            sets.append(f"{column} = %s")
            args.append(value)
    if not sets:
        return
    with _lock:
        conn = _c()
        conn.execute(
            f"UPDATE connections SET {', '.join(sets)} WHERE business_connection_id = %s",
            (*args, business_connection_id),
        )
        conn.commit()


def get_digest_marker(business_connection_id: str) -> str:
    row = _fetchone(
        "SELECT digest_last_day FROM connections WHERE business_connection_id = %s",
        (business_connection_id,),
    )
    return row["digest_last_day"] if row else ""


def set_digest_marker(business_connection_id: str, day: str) -> None:
    with _lock:
        conn = _c()
        conn.execute(
            "UPDATE connections SET digest_last_day = %s WHERE business_connection_id = %s",
            (day, business_connection_id),
        )
        conn.commit()


def create_draft(
    business_connection_id: str,
    target_chat_id: int,
    incoming_text: str,
    proposed_text: str,
    cost_usd: float,
) -> Draft:
    with _lock:
        conn = _c()
        row = conn.execute(
            "INSERT INTO drafts "
            "(business_connection_id, target_chat_id, incoming_text, proposed_text, cost_usd) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (business_connection_id, target_chat_id, incoming_text, proposed_text, cost_usd),
        ).fetchone()
        conn.commit()
    return get_draft(f"d{row['id']}")


def get_draft(draft_id: str) -> Draft | None:
    pk = _draft_pk(draft_id)
    if pk is None:
        return None
    row = _fetchone("SELECT * FROM drafts WHERE id = %s", (pk,))
    return _row_to_draft(row) if row else None


def set_draft_status(draft_id: str, status: str) -> None:
    pk = _draft_pk(draft_id)
    if pk is None:
        return
    with _lock:
        conn = _c()
        conn.execute("UPDATE drafts SET status = %s WHERE id = %s", (status, pk))
        conn.commit()


def record_spend(business_connection_id: str, cost_usd: float) -> None:
    with _lock:
        conn = _c()
        conn.execute(
            "UPDATE connections SET spent_usd = spent_usd + %s WHERE business_connection_id = %s",
            (cost_usd, business_connection_id),
        )
        conn.commit()


def record_message(
    business_connection_id: str,
    chat_id: int,
    direction: str,
    sender_id: int | None,
    text: str,
    ts: int,
) -> None:
    with _lock:
        conn = _c()
        conn.execute(
            "INSERT INTO messages "
            "(business_connection_id, chat_id, direction, sender_id, text, ts) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (business_connection_id, chat_id, direction, sender_id, text, ts),
        )
        conn.commit()


def has_message(business_connection_id: str, chat_id: int, ts: int, text: str) -> bool:
    row = _fetchone(
        "SELECT 1 FROM messages WHERE business_connection_id = %s AND chat_id = %s "
        "AND ts = %s AND text = %s LIMIT 1",
        (business_connection_id, chat_id, ts, text),
    )
    return row is not None


def recent_messages(business_connection_id: str, chat_id: int, limit: int) -> list[Message]:
    rows = _fetchall(
        "SELECT * FROM ("
        " SELECT * FROM messages WHERE business_connection_id = %s AND chat_id = %s "
        " ORDER BY id DESC LIMIT %s"
        ") AS recent ORDER BY id ASC",
        (business_connection_id, chat_id, limit),
    )
    return [
        Message(
            business_connection_id=row["business_connection_id"],
            chat_id=row["chat_id"],
            direction=row["direction"],
            sender_id=row["sender_id"],
            text=row["text"],
            ts=row["ts"],
        )
        for row in rows
    ]


def _row_to_managed_bot(row) -> ManagedBot:
    return ManagedBot(
        bot_user_id=row["bot_user_id"],
        owner_user_id=row["owner_user_id"],
        token=row["token"],
        username=row["username"],
        status=row["status"],
        created_at=row["created_at"],
    )


def upsert_managed_bot(
    bot_user_id: int,
    owner_user_id: int,
    token: str,
    username: str | None,
    created_at: int,
) -> ManagedBot:
    with _lock:
        conn = _c()
        conn.execute(
            "INSERT INTO managed_bots "
            "(bot_user_id, owner_user_id, token, username, status, created_at) "
            "VALUES (%s, %s, %s, %s, 'active', %s) "
            "ON CONFLICT (bot_user_id) DO UPDATE SET owner_user_id = EXCLUDED.owner_user_id, "
            "token = EXCLUDED.token, username = COALESCE(EXCLUDED.username, managed_bots.username), "
            "status = 'active'",
            (bot_user_id, owner_user_id, token, username, created_at),
        )
        conn.commit()
    got = get_managed_bot(bot_user_id)
    assert got is not None
    return got


def get_managed_bot(bot_user_id: int) -> ManagedBot | None:
    row = _fetchone("SELECT * FROM managed_bots WHERE bot_user_id = %s", (bot_user_id,))
    return _row_to_managed_bot(row) if row else None


def list_managed_bots(active_only: bool = True) -> list[ManagedBot]:
    query = "SELECT * FROM managed_bots"
    if active_only:
        query += " WHERE status = 'active'"
    return [_row_to_managed_bot(row) for row in _fetchall(query)]


def set_managed_bot_status(bot_user_id: int, status: str) -> None:
    with _lock:
        conn = _c()
        conn.execute(
            "UPDATE managed_bots SET status = %s WHERE bot_user_id = %s", (status, bot_user_id)
        )
        conn.commit()


def _row_to_contact(row) -> Contact:
    return Contact(
        business_connection_id=row["business_connection_id"],
        chat_id=row["chat_id"],
        name=row["name"],
        profile=row["profile"],
        message_count=row["message_count"],
        updated_at=row["updated_at"],
        muted=bool(row["muted"]),
    )


def bump_contact(business_connection_id: str, chat_id: int, name: str | None, ts: int) -> Contact:
    with _lock:
        conn = _c()
        row = conn.execute(
            "SELECT 1 FROM contacts WHERE business_connection_id = %s AND chat_id = %s",
            (business_connection_id, chat_id),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO contacts "
                "(business_connection_id, chat_id, name, message_count, updated_at) "
                "VALUES (%s, %s, %s, 1, %s)",
                (business_connection_id, chat_id, name, ts),
            )
        else:
            conn.execute(
                "UPDATE contacts SET message_count = message_count + 1, updated_at = %s, "
                "name = COALESCE(%s, name) WHERE business_connection_id = %s AND chat_id = %s",
                (ts, name, business_connection_id, chat_id),
            )
        conn.commit()
    got = get_contact(business_connection_id, chat_id)
    assert got is not None
    return got


def list_contacts(business_connection_id: str) -> list[Contact]:
    rows = _fetchall(
        "SELECT * FROM contacts WHERE business_connection_id = %s ORDER BY message_count DESC",
        (business_connection_id,),
    )
    return [_row_to_contact(row) for row in rows]


def set_contact_muted(business_connection_id: str, chat_id: int, muted: bool) -> None:
    with _lock:
        conn = _c()
        conn.execute(
            "UPDATE contacts SET muted = %s WHERE business_connection_id = %s AND chat_id = %s",
            (muted, business_connection_id, chat_id),
        )
        conn.commit()


def record_activity(
    business_connection_id: str, chat_id: int, kind: str, snippet: str, ts: int
) -> None:
    with _lock:
        conn = _c()
        conn.execute(
            "INSERT INTO activity (business_connection_id, chat_id, kind, snippet, ts) "
            "VALUES (%s, %s, %s, %s, %s)",
            (business_connection_id, chat_id, kind, snippet, ts),
        )
        conn.commit()


def activities_since(business_connection_id: str, since_ts: int) -> list[Activity]:
    rows = _fetchall(
        "SELECT * FROM activity WHERE business_connection_id = %s AND ts >= %s ORDER BY id",
        (business_connection_id, since_ts),
    )
    return [
        Activity(
            business_connection_id=row["business_connection_id"],
            chat_id=row["chat_id"],
            kind=row["kind"],
            snippet=row["snippet"],
            ts=row["ts"],
        )
        for row in rows
    ]


def get_contact(business_connection_id: str, chat_id: int) -> Contact | None:
    row = _fetchone(
        "SELECT * FROM contacts WHERE business_connection_id = %s AND chat_id = %s",
        (business_connection_id, chat_id),
    )
    return _row_to_contact(row) if row else None


def update_contact_profile(business_connection_id: str, chat_id: int, profile: str) -> None:
    with _lock:
        conn = _c()
        conn.execute(
            "UPDATE contacts SET profile = %s WHERE business_connection_id = %s AND chat_id = %s",
            (profile, business_connection_id, chat_id),
        )
        conn.commit()
