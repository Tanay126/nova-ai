# Synthetic data only. Decision 3a, enforced from sub-step 3.1 on: with tools disabled (NOVA_TOOLS=0, the default
# until 3.3), the assembled prompt and the exact request body a chat turn sends are byte-identical to the golden
# files, which were captured from the code as it was before 3.1 (commit 18b5834). A change here is a prompt change:
# it needs gym at 10 runs (decision 3b) and Tanay's go-ahead, and the golden files are regenerated only then, with
# NOVA_UPDATE_GOLDEN=1.
import asyncio
import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app import agent as agent_mod
from app import context
from app.agent import handle_turn
from app.llm import build_llm
from app.store import Store
from channels.base import IncomingMessage
from memory.learn import MemoryKeeper
from memory.recall import Recaller
from memory.store import MemoryStore
from tests.test_gateway_addons import PRIMARY, Gateway, assert_addons_off, gateway_env  # noqa: F401 (fixture)

GOLDEN = Path(__file__).parent / "golden"
TZ = ZoneInfo("America/Phoenix")
FIXED_NOW = datetime(2026, 11, 2, 9, 5, tzinfo=TZ)


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FIXED_NOW.astimezone(tz) if tz else FIXED_NOW.replace(tzinfo=None)


@pytest.fixture
def frozen(gateway_env, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(context, "datetime", FrozenDatetime)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "nova.db"))  # no data/profile.md next to it: the default profile
    monkeypatch.delenv("NOVA_TOOLS", raising=False)  # the default: tools disabled in chat
    from app import config
    config.get_settings.cache_clear()
    yield
    config.get_settings.cache_clear()


def _chat_bodies(gw: Gateway) -> list[bytes]:
    return [r["content"] for r in gw.requests if r["path"].endswith("/chat/completions") and r["model"] == PRIMARY]


async def _turn(memory: bool) -> tuple[Gateway, Store]:
    gw = Gateway()
    store = Store(":memory:")
    store.add("user", "I have a design crit Thursday.", "web")
    store.add("assistant", "Good luck with it. Want to run through it Wednesday night?", "web")
    keeper = None
    if memory:
        mem = MemoryStore(":memory:")
        mem.add("profile", "Studies industrial design at ASU.", source="stated", actor="test")
        mem.add("preference", "Doesn't eat onions.", source="stated", actor="test", restriction=True)
        mem.add("commitment", "Design crit on Thursday.", source="stated", actor="test", due_at="2026-11-05T14:00")
        mem.add("preference", "Probably prefers mornings for gym.", source="inferred", actor="test", confidence=0.6)
        keeper = MemoryKeeper(mem, build_llm(background=True, format="json", transport=gw.transport),
                              Recaller(mem, None))
    msg = IncomingMessage(channel="web", text="what does my week look like?", received_at=FIXED_NOW)
    r = await handle_turn(msg, build_llm(transport=gw.transport), store, keeper)
    if r.memory_task:
        await r.memory_task
    return gw, store


@pytest.mark.parametrize("case", ["no_memory", "with_memories"])
def test_tools_disabled_turn_is_byte_identical_to_golden(frozen, case):
    gw, _ = asyncio.run(_turn(memory=case == "with_memories"))
    bodies = _chat_bodies(gw)
    assert len(bodies) == 1, "a tools-disabled turn makes exactly one chat call"
    body = bodies[0]
    sent = json.loads(body)
    assert "tools" not in sent and "tool_choice" not in sent
    prompt = sent["messages"][0]["content"]
    assert_addons_off(gw.requests)

    body_file, prompt_file = GOLDEN / f"{case}.request.json", GOLDEN / f"{case}.system.txt"
    if os.environ.get("NOVA_UPDATE_GOLDEN") == "1":
        GOLDEN.mkdir(exist_ok=True)
        body_file.write_bytes(body)
        prompt_file.write_text(prompt)
    assert body == body_file.read_bytes(), f"request body differs from {body_file.name} (decision 3a)"
    assert prompt == prompt_file.read_text(), f"assembled prompt differs from {prompt_file.name} (decision 3a)"


def test_golden_files_hold_todays_system_md():
    """The golden prompt was built from system.md as committed; system.md has 0 changed lines in 3.1."""
    system_md = (Path(agent_mod.__file__).parent / "prompts" / "system.md").read_text()
    golden = (GOLDEN / "no_memory.system.txt").read_text()
    head = system_md.split("{profile}")[0]
    assert golden.startswith(head)
    assert "You have no tools in this chat yet" in golden
