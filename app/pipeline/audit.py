"""Audit trail (Phase 12). Every stage writes one row, whether it succeeded, failed or was skipped.

The same event is also pushed to the browser while the request is running: api.py puts a callback into `sink`,
and the row that was just stored is emitted to it. The live view therefore can never show something that the
database does not contain.
"""
from __future__ import annotations

import json
import time
from contextvars import ContextVar
from typing import Callable

from app.db import Database


# Set per request by the streaming endpoint; asyncio copies it into every task the request starts.
sink: ContextVar[Callable[[dict], None] | None] = ContextVar("sink", default=None)


def emit(event: dict) -> None:
    push = sink.get()
    if push:
        push(event)


def audit(db: Database, rid: str | None, stage: str, status: str, actor: str | None = None,
          provider: str | None = None, model: str | None = None, validation=None, **detail) -> None:
    db.execute(
        "INSERT INTO audit_log(request_id,ts,stage,status,actor,provider,model,validation,detail) VALUES(?,?,?,?,?,?,?,?,?)",
        (rid, time.time(), stage, status, actor, provider, model,
         None if validation is None else json.dumps(validation, default=str),
         json.dumps(detail, default=str)))
    emit({"type": "stage", "stage": stage, "status": status, "model": provider, "ts": time.time(),
          "detail": validation if validation is not None else detail})


def trace(db: Database, rid: str) -> dict:
    return {"request_id": rid,
            "audit": db.query("SELECT * FROM audit_log WHERE request_id=? ORDER BY id", (rid,)),
            "ai_calls": db.query("SELECT * FROM ai_calls WHERE request_id=? ORDER BY id", (rid,))}
