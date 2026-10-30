"""Shared app dependencies, one instance each. Tests swap them with app.dependency_overrides."""
from functools import lru_cache

from app.config import get_settings
from app.llm import build_embedder, build_llm
from app.store import Store
from memory.learn import MemoryKeeper
from memory.recall import Recaller
from memory.store import MemoryStore


@lru_cache
def get_store() -> Store:
    return Store(get_settings().db_path)


@lru_cache
def get_memory() -> MemoryKeeper:
    """One keeper for the app, so its lock serialises learning across overlapping requests."""
    settings = get_settings()
    store = MemoryStore(settings.db_path, key=settings.memory_key.get_secret_value())
    return MemoryKeeper(store, build_llm(background=True, options={"temperature": 0}, format="json"),
                        Recaller(store, build_embedder()))
