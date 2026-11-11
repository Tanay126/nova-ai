"""NOVA's tools. Every tool is registered in tools.registry.REGISTRY when its module is imported.

Tools are disabled in chat unless NOVA_TOOLS=1 (default off until sub-step 3.3 adds the capability statement; see
docs/phase3-plan.md, section 3). With them off, a chat turn is byte-identical to before Phase 3.
"""
import importlib

from tools.registry import REGISTRY

TOOL_MODULES = ["tools.time_now", "tools.notes", "tools.connected"]


def load_tools() -> list[str]:
    """Import every tool module (registering it once) and return the registered names."""
    for mod in TOOL_MODULES:
        importlib.import_module(mod)
    return REGISTRY.names()


# How often the pre-check fires (counts only, never text). Shown on /health.
PRECHECK = {"turns": 0, "fired": 0}


def enabled_tools(text: str) -> list[str]:
    """Tools offered to the chat model this turn (sub-step 3.3 pre-check): none unless NOVA_TOOLS=1, and then only
    tools whose trigger patterns match his CURRENT typed message. It reads nothing else: no history, memory, tool
    results, email or other external content. When nothing matches, the turn is exactly a tools-off turn (golden
    bytes). False negative: a question no pattern recognises gets the tools-off answer, and he rephrases."""
    from app.config import get_settings
    if not get_settings().nova_tools:
        return []
    # a tool whose source isn't configured (calendar, mail, search) is never offered
    names = [n for n in load_tools() if REGISTRY.get(n).is_available() and REGISTRY.get(n).matches(text)]
    PRECHECK["turns"] += 1
    PRECHECK["fired"] += bool(names)
    return names
