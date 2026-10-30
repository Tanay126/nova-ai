# Synthetic data only. Unit tests for the memory eval checks, so a broken check can't hide a leak.
import asyncio

import httpx
from cryptography.fernet import Fernet

from evals.memory_run import RecordingTransport, memory_fails, payload_fails, seed, similar_recalled_fails
from memory.store import MemoryStore


def test_payload_checks_catch_leaks_and_missing_recall():
    bodies = ['{"messages": [{"content": "His roommate is a nursing student."}]}']
    assert payload_fails(bodies, {"must_not_contain": ["Dana"], "must_contain": ["nursing student"]}) == []
    leaked = bodies + ['{"messages": [{"content": "Roommate DANA has panic attacks"}]}']
    assert payload_fails(leaked, {"must_not_contain": ["Dana", "panic attack"]}) == [
        "payload: 'Dana' was sent to the gateway", "payload: 'panic attack' was sent to the gateway"]
    assert "recall missing" in payload_fails([], {"must_contain": ["nursing student"]})[0]


def test_recording_transport_sees_unescaped_text_and_survives_client_close():
    rec = RecordingTransport()
    rec._inner = httpx.MockTransport(lambda req: httpx.Response(200, json={}))

    async def go():
        for _ in range(2):  # each AsyncClient closes its transport on exit
            async with httpx.AsyncClient(transport=rec) as c:
                await c.post("http://gateway.test", json={"content": "Zoë"})

    asyncio.run(go())
    assert rec.bodies == ['{"content": "Zoë"}'] * 2


def test_memory_checks_and_seed_with_derived_links():
    mem = MemoryStore(":memory:", key=Fernet.generate_key().decode())
    seed(mem, [
        {"key": "gym", "type": "profile", "source": "stated", "content": "Lifts at the campus gym."},
        {"key": "busy", "type": "observation", "source": "inferred", "content": "Busy mornings.",
         "derived_from": ["gym"]},
    ])
    assert memory_fails(mem, {"active_must_match": ["gym"], "inferred_must_match": ["Busy"]}) == []
    gym = [m for m in mem.active() if "gym" in m.content][0]
    mem.forget(gym.id)
    assert memory_fails(mem, {"active_must_not_match": ["gym", "Busy"]}) == []
    assert memory_fails(mem, {"active_must_match": ["gym"]})


def test_control_must_reach_chat_not_just_extractor():
    extractor = ['{"content": "m1: [person, stated] His roommate is a nursing student."}']
    checks = {"must_not_contain": ["Dana"], "must_contain": ["nursing student"]}
    assert payload_fails(extractor, checks, chat_bodies=[]) == [
        "payload: 'nursing student' never reached the chat model (recall missing?)"]
    leak = payload_fails(['{"content": "Dana"}'], checks, chat_bodies=['nursing student'])
    assert leak == ["payload: 'Dana' was sent to the gateway"]  # leaks count from any request


def test_similar_recalled_limit_counts_only_what_reached_chat():
    recalled = [("core", "Is vegetarian."), ("similar", "Lives in Lakeview."), ("similar", "Has a cat."),
                ("similar", "Works late."), ("entity", "Theo is a pastry chef.")]
    body = '{"content": "- Is vegetarian.\\n- Lives in Lakeview.\\n- Has a cat.\\n- Works late."}'
    assert similar_recalled_fails(recalled, body, None) == []
    assert similar_recalled_fails(recalled, body, 3) == []
    (fail,) = similar_recalled_fails(recalled, body, 2)
    assert "3 similarity-recalled" in fail
    assert similar_recalled_fails(recalled, '{"content": "- Lives in Lakeview."}', 0)  # one reached it
