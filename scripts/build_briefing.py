#!/usr/bin/env python3
"""
One command for the QGIS tactical briefing deliverable (docs/briefing_maps/).

  python scripts/build_briefing.py                      # top co-traveller pair from the API
  python scripts/build_briefing.py --msisdn +1416... --msisdn +1416... [--plate ABCD123]

Runs, inside the qgis/qgis:3.40 container on the compose network:
  1. qgis/terrain_check.py      NRCan MRDEM corridor window, hillshade, tower elevations, sector terrain check
  2. qgis/build_briefing_map.py PyQGIS project -> A3 PDF + PNG preview + .qgz (opens in desktop QGIS on localhost:5434)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE = os.environ.get("CW_QGIS_IMAGE", "qgis/qgis:3.40")
NETWORK = os.environ.get("CW_DOCKER_NETWORK", "corridorwatch_default")


def top_pair(api: str) -> list[str]:
    req = urllib.request.Request(f"{api}/spatial/cotravelers?limit=1", headers={"X-Analyst-Id": "supervisor_01"})
    with urllib.request.urlopen(req, timeout=120) as r:
        res = json.loads(r.read())["results"]
    if not res:
        raise SystemExit("no co-traveller pairs found")
    return res[0]["msisdns_a"] + res[0]["msisdns_b"]


def run(script: str, extra: list[str]) -> None:
    cmd = ["docker", "run", "--rm", "--network", NETWORK, "-v", f"{ROOT.as_posix()}:/work", IMAGE, "python3", f"/work/qgis/{script}", *extra]
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    print("+", " ".join(cmd[:8]), "…", script)
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
    noise = ("Warning", "QStandardPaths", "propagateSize", "PNG driver")
    for line in (proc.stdout + proc.stderr).splitlines():
        if line.strip() and not any(n in line for n in noise):
            print("  ", line[:200])
    if proc.returncode:
        raise SystemExit(f"{script} failed ({proc.returncode})")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--msisdn", action="append")
    ap.add_argument("--plate")
    ap.add_argument("--api", default="http://localhost:8002")
    args = ap.parse_args()
    ids = args.msisdn or top_pair(args.api)
    flags = [x for m in ids for x in ("--msisdn", m)]
    run("terrain_check.py", flags)
    run("build_briefing_map.py", flags + (["--plate", args.plate] if args.plate else []))
    print("done:", ", ".join(str(p.relative_to(ROOT)) for p in sorted((ROOT / "docs" / "briefing_maps").glob("corridor_briefing.*"))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
