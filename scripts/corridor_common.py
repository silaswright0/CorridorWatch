"""Shared constants and helpers for CorridorWatch scripts."""
from __future__ import annotations

import os
import string
import uuid

from pyproj import Transformer

DSN = os.environ.get("CW_ADMIN_DSN", "postgresql://corridor:corridor_dev_only@localhost:5434/corridorwatch")
NS = uuid.UUID("0c0f4010-6403-4a1e-8b17-401401401401")

TO_UTM = Transformer.from_crs("EPSG:4326", "EPSG:26917", always_xy=True)
TO_WGS = Transformer.from_crs("EPSG:26917", "EPSG:4326", always_xy=True)
TA_STEP_M = 78.12
# Corridor bounding box (lon_min, lat_min, lon_max, lat_max) used to clip national datasets.
CORRIDOR_BBOX = (-83.25, 41.95, -78.95, 44.05)

# Municipal anchor points (lon, lat) — Windsor -> Toronto.
PLACES = {
    "WIN": ("Windsor", -83.000, 42.300),
    "CHA": ("Chatham-Kent", -82.185, 42.405),
    "LON": ("London", -81.245, 42.985),
    "WDS": ("Woodstock", -80.750, 43.130),
    "KIT": ("Kitchener", -80.490, 43.450),
    "GUE": ("Guelph", -80.250, 43.545),
    "MIL": ("Milton", -79.880, 43.515),
    "MIS": ("Mississauga", -79.645, 43.590),
    "TOR": ("Toronto", -79.385, 43.700),
}

# Approximate highway centre-lines (lon, lat) used ONLY in --fixture mode when the real
# Ontario Road Network (ORN) is not supplied. Ordered west->east / south->north.
FIXTURE_ROADS = {
    "401": ("Highway 401 (Macdonald-Cartier Freeway)", [
        (-83.060, 42.252), (-82.990, 42.247), (-82.900, 42.240), (-82.830, 42.243), (-82.700, 42.255),
        (-82.560, 42.262), (-82.430, 42.272), (-82.300, 42.320), (-82.185, 42.375), (-82.050, 42.425),
        (-81.880, 42.480), (-81.700, 42.560), (-81.520, 42.655), (-81.380, 42.740), (-81.300, 42.800),
        (-81.245, 42.905), (-81.190, 42.935), (-81.020, 42.990), (-80.880, 43.030), (-80.750, 43.100),
        (-80.690, 43.125), (-80.600, 43.200), (-80.500, 43.300), (-80.430, 43.395), (-80.340, 43.410),
        (-80.230, 43.440), (-80.130, 43.460), (-80.000, 43.480), (-79.880, 43.505), (-79.780, 43.550),
        (-79.700, 43.600), (-79.660, 43.640), (-79.590, 43.690), (-79.530, 43.725), (-79.450, 43.735),
        (-79.410, 43.748), (-79.340, 43.762), (-79.230, 43.790), (-79.140, 43.805)]),
    "6": ("Highway 6 (Hanlon Expressway)", [
        (-80.130, 43.460), (-80.160, 43.490), (-80.200, 43.515), (-80.235, 43.535), (-80.260, 43.555)]),
    "403": ("Highway 403", [
        (-80.690, 43.125), (-80.560, 43.150), (-80.420, 43.160), (-80.290, 43.150), (-80.150, 43.180),
        (-80.000, 43.210), (-79.920, 43.250), (-79.850, 43.300), (-79.780, 43.360), (-79.720, 43.430),
        (-79.680, 43.500), (-79.645, 43.575), (-79.625, 43.620), (-79.660, 43.640)]),
}

# ALPR gantry locations (approximate interchanges); projected onto the highway line at load time.
GANTRIES = [
    ("401", "Hwy 401 @ Dougall Pkwy (Windsor)", -82.995, 42.247),
    ("401", "Hwy 401 @ Manning Rd (Tecumseh)", -82.830, 42.243),
    ("401", "Hwy 401 @ Hwy 40 (Chatham)", -82.185, 42.375),
    ("401", "Hwy 401 @ Hwy 4 / Colonel Talbot (London)", -81.300, 42.800),
    ("401", "Hwy 401 @ Wellington Rd (London)", -81.230, 42.915),
    ("401", "Hwy 401 @ Hwy 19 (Ingersoll)", -80.880, 43.030),
    ("401", "Hwy 401 @ Hwy 403 Jct (Woodstock)", -80.695, 43.123),
    ("401", "Hwy 401 @ Hwy 8 (Kitchener)", -80.430, 43.395),
    ("401", "Hwy 401 @ Hwy 6 S (Puslinch)", -80.135, 43.459),
    ("401", "Hwy 401 @ James Snow Pkwy (Milton)", -79.870, 43.508),
    ("401", "Hwy 401 @ Hwy 407 Jct", -79.760, 43.562),
    ("401", "Hwy 401 @ Hwy 403/410 (Mississauga)", -79.665, 43.636),
    ("401", "Hwy 401 @ Hwy 427 (Etobicoke)", -79.590, 43.690),
    ("401", "Hwy 401 @ Hwy 400 (North York)", -79.530, 43.725),
    ("401", "Hwy 401 @ Don Valley Pkwy / 404", -79.340, 43.762),
    ("403", "Hwy 403 @ Wayne Gretzky Pkwy (Brantford)", -80.270, 43.153),
    ("403", "Hwy 403 @ Hwy 6 (Hamilton)", -79.920, 43.250),
    ("6", "Hwy 6 @ Hanlon Expwy / Wellington Rd 34 (Guelph)", -80.180, 43.502),
]
DIRS = {"401": ("EB", "WB"), "403": ("EB", "WB"), "6": ("NB", "SB")}   # (increasing, decreasing chainage)


def sid(*parts) -> str:
    return str(uuid.uuid5(NS, "|".join(str(p) for p in parts)))


def luhn_digit(body: str) -> str:
    total = 0
    for i, ch in enumerate(reversed(body)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            d = d - 9 if d > 9 else d
        total += d
    return str((10 - total % 10) % 10)


def make_imei(rng) -> str:
    body = "35" + "".join(rng.choices(string.digits, k=12))
    return body + luhn_digit(body)
