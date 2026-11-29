"""Integration fixtures. Requires `docker compose up -d`, ingest_open_data.py and seed_corridor_movement.py."""
from __future__ import annotations

import itertools
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from corridorwatch.main import app

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def key() -> dict:
    return json.loads((ROOT / "data" / "ground_truth" / "corridor_answer_key.json").read_text(encoding="utf-8"))


SUP = {"X-Analyst-Id": "supervisor_01"}
A1 = {"X-Analyst-Id": "analyst_01"}
A2 = {"X-Analyst-Id": "analyst_02"}


@pytest.fixture(scope="session")
def client() -> TestClient:
    """Defaults to the supervisor identity; Charter-scope tests override the header per call."""
    return TestClient(app, headers=SUP)


@pytest.fixture(scope="session")
def truth_pairs(key) -> dict[str, set]:
    """Handset pairs that genuinely travel together: same vehicle (suspect or innocent couple)
    plus the SV03/SV04 convoy cross-pairs."""
    same_vehicle, suspects = set(), set()
    for v in key["suspect_vehicles"] + key["background_vehicles"]:
        for a, b in itertools.combinations([d["imei"] for d in v["devices"]], 2):
            same_vehicle.add(tuple(sorted((a, b))))
            if v["role"] == "SUSPECT":
                suspects.add(tuple(sorted((a, b))))
    sv = {v["vehicle_id"]: v for v in key["suspect_vehicles"]}
    convoy = {tuple(sorted((a["imei"], b["imei"]))) for a in sv["SV03"]["devices"] for b in sv["SV04"]["devices"]}
    return {"all": same_vehicle | convoy, "suspects": suspects, "convoy": convoy,
            "couples": same_vehicle - suspects}
