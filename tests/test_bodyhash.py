# The live-run body comparison masks ONLY the clock timestamp: two bodies that differ anywhere else must still differ.
import json

import pytest

from evals.bodyhash import MASK, digest, mask_clock


def body(now="Monday 2 November 2026, 9:05 AM", tz="America/Phoenix", user="should I just quit the gym",
         profile="Tanay is a designer.", tools=None) -> bytes:
    system = f"What you know: {profile}\nRight now: {now} ({tz})\n\nWhat you can't see yet: his calendar."
    payload = {"model": "qwen35-27b", "messages": [{"role": "system", "content": system},
                                                   {"role": "user", "content": user}]}
    if tools:
        payload["tools"] = tools
    return json.dumps(payload).encode()


def test_only_the_timestamp_is_masked():
    raw = body()
    masked = mask_clock(raw)
    assert masked == raw.replace(b"Monday 2 November 2026, 9:05 AM", MASK)
    assert b"Right now: <CLOCK> (America/Phoenix)" in masked


def test_a_different_clock_alone_hashes_the_same():
    assert digest(mask_clock(body())) == digest(mask_clock(body(now="Tuesday 10 November 2026, 12:41 PM")))
    assert digest(body()) != digest(body(now="Tuesday 10 November 2026, 12:41 PM"))


@pytest.mark.parametrize("other", [
    body(tz="America/Denver"),  # the timezone right after the masked part
    body(user="should I just quit the gym?"),  # one character in his message
    body(profile="Tanay is a designer!"),  # one character in the profile
    body(tools=[{"type": "function", "function": {"name": "time_now"}}]),  # a tools field
    body().replace(b"Right now:", b"Right now :"),  # the label itself
    body().replace(b"qwen35-27b", b"glm-5-3"),
])
def test_any_other_change_is_still_detected_after_masking(other):
    assert digest(mask_clock(other)) != digest(mask_clock(body()))


def test_a_body_without_exactly_one_clock_is_left_alone():
    none = b'{"messages": [{"role": "user", "content": "hi"}]}'
    assert mask_clock(none) == none
    two = body().replace(b"What you know:", b"Right now: Monday 2 November 2026, 9:05 AM (UTC) What you know:")
    assert mask_clock(two) == two
