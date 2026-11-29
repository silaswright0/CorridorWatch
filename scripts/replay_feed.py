#!/usr/bin/env python3
"""Feed the shared RTOC Redis stream (consumed by WS /ws/rtoc) with a time-paced replay.

  python scripts/replay_feed.py --start 2026-10-09T22:00:00-04:00 --end 2026-10-10T04:00:00-04:00 --speed 120
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))
from corridorwatch.db import LIVE_STREAM, Analyst, redis_client  # noqa: E402
from corridorwatch.services import replay  # noqa: E402


async def run(args):
    # The shared live stream is supervisor-scoped (and /ws/rtoc only admits supervisors).
    events = replay.fetch_events(Analyst(id="rtoc_feed", role="supervisor"), args.start, args.end,
                                 not args.no_cdr, not args.no_alpr, not args.no_cad)
    print(f"publishing {len(events)} events to {args.stream} at {args.speed}x")
    r = redis_client()
    try:
        await replay.publish(r, args.stream, events, args.speed)
    finally:
        await r.aclose()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=datetime.fromisoformat, required=True)
    ap.add_argument("--end", type=datetime.fromisoformat, required=True)
    ap.add_argument("--speed", type=float, default=60.0)
    ap.add_argument("--stream", default=LIVE_STREAM)
    ap.add_argument("--no-cdr", action="store_true")
    ap.add_argument("--no-alpr", action="store_true")
    ap.add_argument("--no-cad", action="store_true")
    asyncio.run(run(ap.parse_args()))
