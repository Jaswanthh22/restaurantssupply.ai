"""Builds the objects every request needs (settings, database, model registry, gateway) in one place.
Tests and evaluations build their own with an in-memory database, so they never touch real data."""
from __future__ import annotations

from dataclasses import dataclass

from app.ai.gateway import LLMGateway
from app.ai.providers import make_providers
from app.config import DEFAULT_DEMO_PASSWORD, ModelRegistry, Settings, build_registry
from app.db import Database, seed
from app.security import rotate_default_passwords


@dataclass
class AppContext:
    settings: Settings
    db: Database
    registry: ModelRegistry
    gateway: LLMGateway


def build_context(settings: Settings | None = None, db_path: str | None = None,
                  fast_hash: bool = False) -> AppContext:
    s = settings or Settings()
    if db_path:
        s.db_path = db_path
    s.check()
    db = Database(s.db_path)
    seed(db, s.demo_password, 1000 if fast_hash else s.pbkdf2_iters)
    if s.is_production:
        rotate_default_passwords(db, DEFAULT_DEMO_PASSWORD, s.demo_password, s.pbkdf2_iters)
    reg = build_registry(s)
    return AppContext(s, db, reg, LLMGateway(db, s, reg, make_providers(reg, s)))
