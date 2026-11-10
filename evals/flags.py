"""Flags an eval case requires (e.g. forgetting: NOVA_LOCAL_UI=1), pinned for that case's run only.

A case declares `requires_flags: {NAME: value}`. Before anything runs, `preflight` refuses the whole run if a
required flag conflicts with what the process inherited (the shell environment or .env), or is unknown. During the
case, `pinned` sets the flags in this process's environment only, checks that they actually took effect (the memory
page can't be on inside a container), and restores everything afterwards. Nothing is ever written to .env, the
Dockerfile or the shell.
"""
import os
from contextlib import contextmanager

from app.config import Settings, get_settings, local_ui_enabled

# flag -> the settings field it sets
KNOWN = {"NOVA_TOOLS": "nova_tools", "NOVA_LOCAL_UI": "nova_local_ui"}


class FlagError(RuntimeError):
    """The run can't honour a case's required flags. Never caught by the runner: the run stops, loudly."""


def _on(value) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _inherited(name: str) -> bool | None:
    """The value the process inherited for this flag (shell or .env), or None if it was left at its default."""
    field = KNOWN[name]
    s = Settings()  # fresh, not cached: what the environment and .env say, before any pinning
    return getattr(s, field) if field in s.model_fields_set else None


def preflight(cases: list[dict]) -> None:
    for case in cases:
        for name, want in (case.get("requires_flags") or {}).items():
            if name not in KNOWN:
                raise FlagError(f"REFUSING TO RUN: case {case['name']} requires unknown flag {name}.")
            have = _inherited(name)
            if have is not None and have != _on(want):
                raise FlagError(f"REFUSING TO RUN: case {case['name']} requires {name}={want}, but the run inherited "
                                f"{name}={int(have)}. Unset it or run that case separately.")


@contextmanager
def pinned(required: dict | None):
    required = required or {}
    preflight([{"name": "?", "requires_flags": required}])
    saved = {n: os.environ.get(n) for n in required}
    try:
        for name, want in required.items():
            os.environ[name] = "1" if _on(want) else "0"
        get_settings.cache_clear()
        s = get_settings()
        for name, want in required.items():
            if getattr(s, KNOWN[name]) != _on(want):
                raise FlagError(f"REFUSING TO RUN: {name}={want} did not take effect.")
        if "NOVA_LOCAL_UI" in required and _on(required["NOVA_LOCAL_UI"]) and not local_ui_enabled():
            raise FlagError("REFUSING TO RUN: NOVA_LOCAL_UI=1 is required but the memory page can't be on here "
                            "(inside a container).")
        yield
    finally:
        for name, old in saved.items():
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old
        get_settings.cache_clear()


def describe(**extra) -> str:
    """Every flag that shapes a run, for the results file and each SUMMARY row."""
    s = get_settings()
    parts = [f"NOVA_TOOLS={int(s.nova_tools)}", f"NOVA_LOCAL_UI={int(local_ui_enabled())}"]
    parts += [f"{k}={v}" for k, v in extra.items() if v not in (None, "")]
    return " ".join(parts)
