"""Configuration + connections. The API reads PostGIS as the read-only cw_reader role."""
from __future__ import annotations

import os
from functools import lru_cache

from sqlalchemy import create_engine

READER_DSN = os.environ.get("CW_API_DSN", "postgresql://cw_reader:cw_reader_dev_only@localhost:5434/corridorwatch")
REDIS_URL = os.environ.get("CW_REDIS_URL", "redis://localhost:6380/0")
LIVE_STREAM = os.environ.get("CW_LIVE_STREAM", "rtoc:events")
CORS = tuple(os.environ.get("CW_CORS", "http://localhost:5173").split(","))
LOCAL_TZ = "America/Toronto"


@lru_cache
def engine():
    return create_engine(READER_DSN.replace("postgresql://", "postgresql+psycopg://", 1), pool_size=5, pool_pre_ping=True)


def redis_client():
    import redis.asyncio as aioredis
    return aioredis.from_url(REDIS_URL, decode_responses=True)
