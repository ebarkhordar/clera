"""Telegram Desktop export parsing and resumable voice transcription."""

import json
from types import SimpleNamespace

import app.import_export as import_export
from app.import_export import (
    flatten_text,
    iter_personal_chats,
    message_row,
    sender_id_of,
    voice_file_path,
)

OWNER = 42


def msg(**kwargs):
    base = {"type": "message", "date_unixtime": "1700000000", "from_id": "user7", "text": "hi"}
    base.update(kwargs)
    return base


def test_flatten_plain_and_entity_text():
    assert flatten_text("سلام") == "سلام"
    assert (
        flatten_text(["see ", {"type": "link", "text": "https://x.y"}, " ok"])
        == "see https://x.y ok"
    )
    assert flatten_text(None) == ""


def test_sender_parsing():
    assert sender_id_of({"from_id": "user123"}) == 123
    assert sender_id_of({"from_id": "channel55"}) is None
    assert sender_id_of({}) is None


def test_message_row_direction_data():
    text, ts, sender = message_row(msg(from_id=f"user{OWNER}", text="من"), OWNER)
    assert (text, ts, sender) == ("من", 1700000000, OWNER)


def test_service_messages_and_empty_are_skipped():
    assert message_row(msg(type="service"), OWNER) is None
    assert message_row(msg(text=""), OWNER) is None
    assert message_row(msg(date_unixtime="0"), OWNER) is None


def test_media_become_stubs():
    text, _, _ = message_row(msg(text="", media_type="voice_message"), OWNER)
    assert text == "[voice] (from export, no transcript)"
    text, _, _ = message_row(msg(text="نگاه کن", photo="photos/x.jpg"), OWNER)
    assert text == "[photo] (caption: نگاه کن)"
    text, _, _ = message_row(msg(text="", media_type="sticker", sticker_emoji="😂"), OWNER)
    assert text == "[sticker 😂]"


def test_chat_iteration_both_shapes():
    single = {"type": "personal_chat", "id": 1, "messages": []}
    assert iter_personal_chats(single) == [single]

    full = {"chats": {"list": [single, {"type": "public_channel", "id": 2}]}}
    assert iter_personal_chats(full) == [single]


class FakeStore:
    def __init__(self):
        self.messages = []
        self.record_calls = 0

    def list_connections(self, enabled_only=True):
        return []

    def get_message(self, business_connection_id, chat_id, ts):
        for message in reversed(self.messages):
            if (
                message.business_connection_id == business_connection_id
                and message.chat_id == chat_id
                and message.ts == ts
            ):
                return message
        return None

    def has_message(self, business_connection_id, chat_id, ts, text):
        return any(
            message.business_connection_id == business_connection_id
            and message.chat_id == chat_id
            and message.ts == ts
            and message.text == text
            for message in self.messages
        )

    def record_message(self, business_connection_id, chat_id, direction, sender_id, text, ts):
        self.record_calls += 1
        self.messages.append(
            SimpleNamespace(
                business_connection_id=business_connection_id,
                chat_id=chat_id,
                direction=direction,
                sender_id=sender_id,
                text=text,
                ts=ts,
            )
        )

    def bump_contact(self, business_connection_id, chat_id, name, ts):
        return None

    def update_message_text(self, business_connection_id, chat_id, ts, old_text, new_text):
        message = self.get_message(business_connection_id, chat_id, ts)
        if message is None or message.text != old_text:
            return False
        message.text = new_text
        return True


def export_with_voice(tmp_path):
    media_dir = tmp_path / "voice_messages"
    media_dir.mkdir()
    (media_dir / "audio_1.ogg").write_bytes(b"not audio; the transcriber is mocked")
    result = tmp_path / "result.json"
    result.write_text(
        json.dumps(
            {
                "type": "personal_chat",
                "id": 7,
                "name": "Amir",
                "messages": [
                    {
                        "type": "message",
                        "date_unixtime": "1700000000",
                        "from_id": "user7",
                        "media_type": "voice_message",
                        "file": "voice_messages/audio_1.ogg",
                        "text": "",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return result


def test_voice_file_path_stays_inside_export_directory(tmp_path):
    result = tmp_path / "result.json"
    assert (
        voice_file_path(result, {"file": "voice_messages/a.ogg"})
        == (tmp_path / "voice_messages/a.ogg").resolve()
    )
    assert voice_file_path(result, {"file": "../outside.ogg"}) is None


def test_transcribe_import_updates_stub_and_is_resumable(tmp_path, monkeypatch):
    fake_store = FakeStore()
    result = export_with_voice(tmp_path)
    calls = []

    def fake_transcribe(path):
        calls.append(path)
        return "heard clearly"

    monkeypatch.setattr(import_export, "store", fake_store)
    monkeypatch.setattr(import_export, "transcribe_voice_file", fake_transcribe)

    import_export.run(str(result), "bc1", 42, transcribe=True)
    assert fake_store.record_calls == 1
    assert fake_store.messages[0].text == "[voice] heard clearly"
    assert calls == [(tmp_path / "voice_messages/audio_1.ogg").resolve()]

    import_export.run(str(result), "bc1", 42, transcribe=True)
    assert fake_store.record_calls == 1
    assert len(calls) == 1


def test_transcribe_import_retries_a_stub_after_failure(tmp_path, monkeypatch):
    fake_store = FakeStore()
    result = export_with_voice(tmp_path)
    transcripts = iter([None, "heard on retry"])
    monkeypatch.setattr(import_export, "store", fake_store)
    monkeypatch.setattr(import_export, "transcribe_voice_file", lambda path: next(transcripts))

    import_export.run(str(result), "bc1", 42, transcribe=True)
    assert fake_store.messages[0].text == "[voice] (from export, no transcript)"

    import_export.run(str(result), "bc1", 42, transcribe=True)
    assert fake_store.messages[0].text == "[voice] heard on retry"
    assert fake_store.record_calls == 1
