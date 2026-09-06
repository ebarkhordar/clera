"""Integration tests for the optional PostgreSQL store backend.

Run with ``POSTGRES_DSN=postgresql://... pytest -q``. The suite is skipped in
the normal no-service CI path, as requested by Issue #3.
"""

from __future__ import annotations

import inspect
import os

import pytest

pytest.importorskip("psycopg")

from app.store import memory_store  # noqa: E402
from app.store import postgres_store as store

pytestmark = pytest.mark.skipif(
    not os.environ.get("POSTGRES_DSN"), reason="POSTGRES_DSN is not configured"
)


@pytest.fixture(autouse=True)
def fresh_db():
    store.reset_for_tests(os.environ["POSTGRES_DSN"])
    yield


def test_postgres_implements_the_shared_store_function_surface():
    expected = {
        name
        for name, value in inspect.getmembers(memory_store, inspect.isfunction)
        if not name.startswith("_")
    }
    actual = {
        name
        for name, value in inspect.getmembers(store, inspect.isfunction)
        if not name.startswith("_")
    }

    assert expected <= actual


def test_connection_settings_and_digest_round_trip():
    conn = store.upsert_connection("bc1", owner_user_id=42, can_reply=True)
    assert conn.settings.allowlist == set()

    store.update_connection_settings("bc1", auto_send=False, paused=True, tier="best")
    updated = store.get_connection("bc1")
    assert updated is not None
    assert updated.settings.auto_send is False
    assert updated.settings.paused is True
    assert updated.settings.tier == "best"

    store.record_spend("bc1", 0.03)
    assert store.get_connection("bc1").spent_usd == pytest.approx(0.03)
    store.set_digest_marker("bc1", "2026-08-16")
    assert store.get_digest_marker("bc1") == "2026-08-16"

    store.disable_connection("bc1")
    assert store.list_connections() == []
    assert len(store.list_connections(enabled_only=False)) == 1


def test_history_drafts_and_contact_state_round_trip():
    store.record_message("bc1", 100, "in", 5, "hi", 1)
    store.record_message("bc1", 100, "out", 42, "hello", 2)
    store.record_message("bc1", 200, "in", 9, "other thread", 3)
    assert store.has_message("bc1", 100, 1, "hi") is True
    assert [m.text for m in store.recent_messages("bc1", 100, 10)] == ["hi", "hello"]

    draft = store.create_draft("bc1", 999, "hi", "hello!", 0.0012)
    assert draft.draft_id.startswith("d")
    store.set_draft_status(draft.draft_id, "sent")
    assert store.get_draft(draft.draft_id).status == "sent"

    contact = store.bump_contact("bc1", 100, name="Amir", ts=1)
    assert contact.message_count == 1
    store.bump_contact("bc1", 100, name=None, ts=2)
    store.update_contact_profile("bc1", 100, "friend; casual Persian")
    store.set_contact_muted("bc1", 100, True)
    contact = store.get_contact("bc1", 100)
    assert contact is not None
    assert contact.name == "Amir"
    assert contact.profile == "friend; casual Persian"
    assert contact.muted is True


def test_managed_bots_and_activity_round_trip():
    bot = store.upsert_managed_bot(111, 42, "111:AAA", "amir_clera_bot", created_at=5)
    assert bot.status == "active"
    store.set_managed_bot_status(111, "revoked")
    assert store.list_managed_bots() == []
    assert store.list_managed_bots(active_only=False)[0].status == "revoked"

    store.record_activity("bc1", 100, "replied", "Amir: hey", ts=50)
    store.record_activity("bc1", 100, "silent", "Amir: ok", ts=60)
    activities = store.activities_since("bc1", 55)
    assert [(activity.kind, activity.snippet) for activity in activities] == [
        ("silent", "Amir: ok")
    ]
