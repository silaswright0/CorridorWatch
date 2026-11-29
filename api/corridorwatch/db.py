"""Configuration, connections and Charter s. 8 scoping.

* Public open data (towers, roads, TPS occurrences, gantries) is read through the read-only
  `cw_reader` login; no identity is needed.
* Sensitive data (phone pings, plate reads, CAD) is read through the NOINHERIT `cw_api` login, which
  holds no privileges until each request runs SET LOCAL ROLE cw_analyst|cw_supervisor and sets
  app.analyst_id. Postgres RLS then returns only rows inside that analyst's judicial authorizations.
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from functools import lru_cache
from typing import Iterator

from fastapi import Depends, Header, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import Connection, create_engine, text

READER_DSN = os.environ.get("CW_API_DSN", "postgresql://cw_reader:cw_reader_dev_only@localhost:5434/corridorwatch")
SCOPED_DSN = os.environ.get("CW_SCOPED_DSN", "postgresql://cw_api:cw_api_dev_only@localhost:5434/corridorwatch")
REDIS_URL = os.environ.get("CW_REDIS_URL", "redis://localhost:6380/0")
LIVE_STREAM = os.environ.get("CW_LIVE_STREAM", "rtoc:events")
CORS = tuple(os.environ.get("CW_CORS", "http://localhost:5173").split(","))
LOCAL_TZ = "America/Toronto"
# DEV-ONLY identity registry "<id>:<analyst|supervisor>,..." — replace with OIDC/SAML before real use.
ANALYSTS = {k: v for k, v in (i.split(":", 1) for i in os.environ.get(
    "CW_ANALYSTS", "analyst_01:analyst,analyst_02:analyst,supervisor_01:supervisor").split(",") if ":" in i)}
PG_ROLE = {"analyst": "cw_analyst", "supervisor": "cw_supervisor"}   # fixed map: never interpolate user input


class Analyst(BaseModel):
    id: str
    role: str


def _sa(dsn: str) -> str:
    return dsn.replace("postgresql://", "postgresql+psycopg://", 1)


@lru_cache
def engine():
    """Public open-data reads (cw_reader)."""
    return create_engine(_sa(READER_DSN), pool_size=5, pool_pre_ping=True)


@lru_cache
def scoped_engine():
    return create_engine(_sa(SCOPED_DSN), pool_size=5, max_overflow=5, pool_pre_ping=True)


def resolve_analyst(analyst_id: str | None) -> Analyst:
    role = ANALYSTS.get(analyst_id or "")
    if role not in PG_ROLE:
        raise HTTPException(401, "unknown or missing analyst identity (X-Analyst-Id)")
    return Analyst(id=analyst_id, role=role)


def current_analyst(x_analyst_id: str | None = Header(None, alias="X-Analyst-Id")) -> Analyst:
    return resolve_analyst(x_analyst_id)


def ws_analyst(analyst: str | None = Query(None)) -> Analyst:
    """Browsers cannot set headers on WebSockets, so the (dev-only) identity rides in the query string."""
    return resolve_analyst(analyst)


def require_supervisor(a: Analyst = Depends(current_analyst)) -> Analyst:
    if a.role != "supervisor":
        raise HTTPException(403, "supervisor role required")
    return a


@contextmanager
def scoped(analyst: Analyst) -> Iterator[Connection]:
    with scoped_engine().begin() as conn:
        conn.execute(text(f"SET LOCAL ROLE {PG_ROLE[analyst.role]}"))
        conn.execute(text("SELECT set_config('app.analyst_id', :a, true)"), {"a": analyst.id})
        yield conn


def audit(conn: Connection, action: str, query: str | None = None, payload: dict | None = None) -> str:
    return str(conn.execute(text("SELECT governance.log_action(:a, :q, CAST(:p AS jsonb))"),
                            {"a": action, "q": query, "p": json.dumps(payload or {}, default=str)}).scalar_one())


def redis_client():
    import redis.asyncio as aioredis
    return aioredis.from_url(REDIS_URL, decode_responses=True)
