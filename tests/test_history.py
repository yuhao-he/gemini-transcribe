"""HistoryStore round-trips, ordering, deletion and change notifications.

Everything runs against a temp dir; nothing here touches the real data dir.
"""

from __future__ import annotations

import json

import pytest

from transcribe.history import HistoryStore, Record


@pytest.fixture
def store(tmp_path):
    return HistoryStore(tmp_path / "history.jsonl")


def test_empty_store_reads_as_empty(store):
    assert store.all() == []
    assert store.last() is None


def test_append_returns_a_record_with_an_id_and_timestamp(store):
    record = store.append("Hello there.", 3.5)
    assert record.text == "Hello there."
    assert record.duration_s == 3.5
    assert record.id
    assert record.datetime() is not None


def test_all_is_newest_first(store):
    store.append("first", 1.0)
    store.append("second", 2.0)
    store.append("third", 3.0)
    assert [r.text for r in store.all()] == ["third", "second", "first"]


def test_last_is_the_most_recent(store):
    store.append("old", 1.0)
    store.append("new", 1.0)
    assert store.last().text == "new"


def test_records_survive_a_reload(tmp_path):
    path = tmp_path / "history.jsonl"
    first = HistoryStore(path)
    first.append("persisted", 2.0)
    first.append("also persisted", 1.0)

    reloaded = HistoryStore(path)
    assert [r.text for r in reloaded.all()] == ["also persisted", "persisted"]


def test_file_is_one_json_object_per_line_oldest_first(tmp_path):
    path = tmp_path / "history.jsonl"
    store = HistoryStore(path)
    store.append("one", 1.0)
    store.append("two", 2.0)
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert [json.loads(line)["text"] for line in lines] == ["one", "two"]


def test_delete_removes_the_record_and_rewrites_the_file(tmp_path):
    path = tmp_path / "history.jsonl"
    store = HistoryStore(path)
    keep = store.append("keep me", 1.0)
    drop = store.append("drop me", 1.0)

    assert store.delete(drop.id) is True
    assert [r.id for r in store.all()] == [keep.id]
    assert [r.id for r in HistoryStore(path).all()] == [keep.id]


def test_delete_of_an_unknown_id_is_false(store):
    store.append("something", 1.0)
    assert store.delete("not-an-id") is False
    assert len(store.all()) == 1


def test_get_finds_by_id(store):
    record = store.append("findable", 1.0)
    assert store.get(record.id) == record
    assert store.get("nope") is None


def test_clear_empties_the_store_and_the_file(tmp_path):
    path = tmp_path / "history.jsonl"
    store = HistoryStore(path)
    store.append("gone", 1.0)
    store.clear()
    assert store.all() == []
    assert path.read_text(encoding="utf-8") == ""


def test_unicode_survives_the_round_trip(tmp_path):
    path = tmp_path / "history.jsonl"
    store = HistoryStore(path)
    store.append("émoji 🎤 and ünicode", 1.0)
    assert HistoryStore(path).last().text == "émoji 🎤 and ünicode"


def test_malformed_lines_are_skipped_not_fatal(tmp_path):
    path = tmp_path / "history.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps({"id": "1", "ts": "2026-01-01T00:00:00+00:00", "text": "good", "duration_s": 1}),
                "{ not json",
                json.dumps(["not", "an", "object"]),
                json.dumps({"id": "2", "ts": "2026-01-01T00:00:01+00:00", "duration_s": 1}),
                json.dumps({"id": "3", "ts": "2026-01-01T00:00:02+00:00", "text": "also good", "duration_s": 2}),
                "",
            ]
        ),
        encoding="utf-8",
    )
    assert [r.text for r in HistoryStore(path).all()] == ["also good", "good"]


def test_change_listeners_fire_on_every_mutation(store):
    calls = []
    store.add_change_listener(lambda: calls.append("changed"))

    record = store.append("one", 1.0)
    assert len(calls) == 1
    store.delete(record.id)
    assert len(calls) == 2
    store.clear()
    assert len(calls) == 3


def test_a_failed_delete_does_not_notify(store):
    calls = []
    store.add_change_listener(lambda: calls.append(1))
    store.delete("missing")
    assert calls == []


def test_listeners_can_be_removed(store):
    calls = []
    listener = lambda: calls.append(1)  # noqa: E731
    store.add_change_listener(listener)
    store.remove_change_listener(listener)
    store.append("quiet", 1.0)
    assert calls == []


def test_a_raising_listener_does_not_lose_the_transcript(store):
    def boom() -> None:
        raise RuntimeError("observer exploded")

    store.add_change_listener(boom)
    store.append("still here", 1.0)
    assert store.last().text == "still here"


def test_record_dict_round_trip():
    record = Record(id="x", ts="2026-01-01T00:00:00+00:00", text="hi", duration_s=1.5)
    assert Record.from_dict(record.to_dict()) == record


def test_record_from_dict_rejects_a_missing_text():
    assert Record.from_dict({"id": "x", "ts": "now"}) is None
    assert Record.from_dict({"text": 42}) is None


def test_record_datetime_is_none_for_a_bad_timestamp():
    assert Record(id="x", ts="whenever", text="t", duration_s=0).datetime() is None


def test_listener_aliases_match_the_settings_window(store):
    # settings_window.py observes the store as `add_listener`.
    calls = []
    store.add_listener(lambda: calls.append(1))
    store.append("observed", 1.0)
    assert calls == [1]
    assert HistoryStore.add_listener is HistoryStore.add_change_listener
    assert HistoryStore.remove_listener is HistoryStore.remove_change_listener
