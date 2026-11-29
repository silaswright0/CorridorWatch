"""RTOC replay over Redis Streams + WebSockets."""
import asyncio
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import urlencode

from sqlalchemy import text

from corridorwatch.db import Analyst, engine, redis_client, scoped

SUPV = Analyst(id="supervisor_01", role="supervisor")
from corridorwatch.services import replay


def _window(key, hours=2):
    s = datetime.fromisoformat(key["window_utc"][0]) + timedelta(days=4, hours=2)
    return s, s + timedelta(hours=hours)


def test_ws_replay_streams_all_events_in_order(client, key):
    s, e = _window(key)
    with scoped(SUPV) as c:
        n_cad = c.execute(text("SELECT count(*) FROM investigative_events.cad_events WHERE received_utc >= :s AND received_utc < :e"),
                          {"s": s, "e": e}).scalar_one()
        n_cdr = c.execute(text("SELECT count(*) FROM investigative_events.cdr_pings WHERE ping_utc >= :s AND ping_utc < :e"),
                          {"s": s, "e": e}).scalar_one()
        n_alpr = c.execute(text("SELECT count(*) FROM investigative_events.alpr_reads WHERE read_utc >= :s AND read_utc < :e"),
                           {"s": s, "e": e}).scalar_one()
    got = []
    qs = urlencode({"start": s.isoformat(), "end": e.isoformat(), "speed": 0, "analyst": "supervisor_01"})
    with client.websocket_connect(f"/ws/replay?{qs}") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "start" and hello["events"] == n_cdr + n_alpr + n_cad
        while True:
            ev = ws.receive_json()
            if ev["type"] == "end":
                break
            got.append(ev)
    assert len(got) == n_cdr + n_alpr + n_cad
    assert sum(1 for g in got if g["type"] == "CAD") == n_cad > 0
    assert sum(1 for g in got if g["type"] == "ALPR") == n_alpr > 0
    ts = [g["ts"] for g in got]
    assert ts == sorted(ts)
    cdr = next(g for g in got if g["type"] == "CDR")
    assert {"lon", "lat", "site_lon", "site_lat", "ta_outer_m", "tower_id"} <= set(cdr)


def test_replay_pacing_respects_speed(key):
    s, _ = _window(key)
    events = replay.fetch_events(SUPV, s, s + timedelta(minutes=30))
    span = (datetime.fromisoformat(events[-1]["ts"]) - datetime.fromisoformat(events[0]["ts"])).total_seconds()

    async def go():
        r = redis_client()
        stream = "rtoc:test:pacing"
        await r.delete(stream)
        t0 = time.perf_counter()
        n = await replay.publish(r, stream, events, speed=span / 1.0, max_sleep=1.0)   # ~1 s wall clock
        dt = time.perf_counter() - t0
        assert await r.xlen(stream) == n + 1
        await r.delete(stream)
        await r.aclose()
        return dt
    dt = asyncio.run(go())
    assert 0.7 < dt < 3.0


def test_live_rtoc_stream_tail(client, key):
    s, _ = _window(key)
    events = replay.fetch_events(SUPV, s, s + timedelta(minutes=20))[:25]

    def produce():
        time.sleep(0.5)
        async def go():
            r = redis_client()
            await replay.publish(r, "rtoc:events", events, speed=0)
            await r.aclose()
        asyncio.run(go())

    th = threading.Thread(target=produce)
    with client.websocket_connect("/ws/rtoc?analyst=supervisor_01") as ws:
        th.start()
        got = [ws.receive_json() for _ in range(len(events) + 1)]
    th.join()
    assert [g["id"] for g in got[:-1]] == [e["id"] for e in events] and got[-1]["type"] == "end"
