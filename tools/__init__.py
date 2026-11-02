"""NOVA's tools. Every tool is registered in tools.registry.REGISTRY when its module is imported.

Tools are disabled in chat unless NOVA_TOOLS=1 (default off until sub-step 3.3 adds the capability statement; see
docs/phase3-plan.md, section 3). With them off, a chat turn is byte-identical to before Phase 3.
"""
import importlib

from tools.registry import REGISTRY

TOOL_MODULES = ["tools.time_now"]


def load_tools() -> list[str]:
    """Import every tool module (registering it once) and return the registered names."""
    for mod in TOOL_MODULES:
        importlib.import_module(mod)
    return REGISTRY.names()


def enabled_tools() -> list[str]:
    """Tools offered to the chat model this turn: none unless NOVA_TOOLS=1."""
    from app.config import get_settings
    return load_tools() if get_settings().nova_tools else []
