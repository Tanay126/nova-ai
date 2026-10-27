import pytest

from app.store import Store


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def test_round_trip_keeps_order_and_metadata(store):
    store.add("user", "hi", "web")
    store.add("assistant", "Hey.", "web", trace_id="abc", provider="ollama", input_tokens=10, output_tokens=2)
    msgs = store.recent()
    assert [m["content"] for m in msgs] == ["hi", "Hey."]
    assert msgs[1]["trace_id"] == "abc" and msgs[1]["output_tokens"] == 2


def test_recent_returns_latest_oldest_first(store):
    for i in range(5):
        store.add("user", f"m{i}", "web")
    assert [m["content"] for m in store.recent(2)] == ["m3", "m4"]


def test_one_thread_across_channels(store):
    store.add("user", "from web", "web")
    store.add("user", "from phone", "telegram")
    assert len(store.recent()) == 2


def test_bad_role_rejected(store):
    with pytest.raises(Exception):
        store.add("system", "nope", "web")


def test_persists_to_disk(tmp_path):
    path = tmp_path / "sub" / "nova.db"
    Store(path).add("user", "remember me", "web")
    assert Store(path).recent()[0]["content"] == "remember me"
