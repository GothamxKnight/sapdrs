"""Road routing via the public OSRM demo server, plus traffic-jam modelling.

For any origin/destination pair we request alternative routes and then pick
  * the geometrically SHORTEST path   (min distance)
  * the dynamically FASTEST path      (min jam-adjusted travel time)

If OSRM is unreachable we fall back to a straight-line estimate so the demo
keeps working offline (marked with source="fallback").
"""
from __future__ import annotations

import asyncio
import math
from bisect import bisect_right
from typing import Any

import httpx

OSRM_BASE = "https://router.project-osrm.org"
HEADERS = {"User-Agent": "SAPDRS-local-prototype/1.0"}
EARTH_R = 6371000.0


# --------------------------------------------------------------------------- #
# Geometry helpers
# --------------------------------------------------------------------------- #
def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R * math.asin(math.sqrt(a))


def bearing_deg(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lng2 - lng1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


class Path:
    """A polyline that can be sampled by distance travelled along it."""

    def __init__(self, coords: list[list[float]]):
        pts: list[tuple[float, float]] = []
        for c in coords:
            if not pts or haversine_m(pts[-1][0], pts[-1][1], c[0], c[1]) > 0.01:
                pts.append((c[0], c[1]))
        if len(pts) == 1:
            pts.append(pts[0])
        self.pts = pts
        self.cum = [0.0]
        for a, b in zip(pts, pts[1:]):
            self.cum.append(self.cum[-1] + haversine_m(a[0], a[1], b[0], b[1]))
        self.length = self.cum[-1]

    def locate(self, s: float) -> tuple[float, float, float]:
        """Return (lat, lng, heading_deg) at distance s metres along the path."""
        if self.length <= 0:
            return self.pts[0][0], self.pts[0][1], 0.0
        s = max(0.0, min(s, self.length))
        i = min(bisect_right(self.cum, s) - 1, len(self.pts) - 2)
        seg = self.cum[i + 1] - self.cum[i]
        f = (s - self.cum[i]) / seg if seg > 0 else 0.0
        a, b = self.pts[i], self.pts[i + 1]
        lat = a[0] + (b[0] - a[0]) * f
        lng = a[1] + (b[1] - a[1]) * f
        return lat, lng, bearing_deg(a[0], a[1], b[0], b[1])


# --------------------------------------------------------------------------- #
# OSRM calls
# --------------------------------------------------------------------------- #
def fallback_route(origin: tuple[float, float], dest: tuple[float, float]) -> dict[str, Any]:
    dist = haversine_m(origin[0], origin[1], dest[0], dest[1]) * 1.3
    n = max(2, int(dist // 100) + 1)
    coords = [
        [origin[0] + (dest[0] - origin[0]) * i / n, origin[1] + (dest[1] - origin[1]) * i / n]
        for i in range(n + 1)
    ]
    return {"distance_m": dist, "duration_s": dist / (35 / 3.6), "coords": coords, "source": "fallback"}


async def osrm_routes(
    client: httpx.AsyncClient,
    origin: tuple[float, float],
    dest: tuple[float, float],
    alternatives: bool = True,
) -> list[dict[str, Any]]:
    """Return one or more routes as dicts with coords as [[lat, lng], ...]."""
    url = (
        f"{OSRM_BASE}/route/v1/driving/"
        f"{origin[1]:.6f},{origin[0]:.6f};{dest[1]:.6f},{dest[0]:.6f}"
    )
    params = {
        "overview": "full",
        "geometries": "geojson",
        "alternatives": "true" if alternatives else "false",
        "steps": "false",
    }
    for _ in range(2):
        try:
            resp = await client.get(url, params=params, headers=HEADERS, timeout=12.0)
            resp.raise_for_status()
            js = resp.json()
            if js.get("code") != "Ok" or not js.get("routes"):
                raise ValueError(js.get("code", "no routes"))
            return [
                {
                    "distance_m": float(rt["distance"]),
                    "duration_s": float(rt["duration"]),
                    "coords": [[c[1], c[0]] for c in rt["geometry"]["coordinates"]],
                    "source": "osrm",
                }
                for rt in js["routes"]
            ]
        except Exception:
            await asyncio.sleep(0.4)
    return [fallback_route(origin, dest)]


async def osrm_durations(
    client: httpx.AsyncClient,
    sources: list[tuple[float, float]],
    dest: tuple[float, float],
) -> list[float]:
    """Travel time (s) from every source point to dest, using one OSRM table call."""

    def estimate(p: tuple[float, float]) -> float:
        return haversine_m(p[0], p[1], dest[0], dest[1]) * 1.3 / (35 / 3.6)

    coords = ";".join(f"{p[1]:.6f},{p[0]:.6f}" for p in sources + [dest])
    params = {
        "sources": ";".join(str(i) for i in range(len(sources))),
        "destinations": str(len(sources)),
        "annotations": "duration",
    }
    try:
        resp = await client.get(f"{OSRM_BASE}/table/v1/driving/{coords}", params=params, headers=HEADERS, timeout=12.0)
        resp.raise_for_status()
        js = resp.json()
        if js.get("code") != "Ok":
            raise ValueError(js.get("code"))
        out = []
        for p, row in zip(sources, js["durations"]):
            val = row[0]
            out.append(float(val) if val is not None else estimate(p))
        return out
    except Exception:
        return [estimate(p) for p in sources]


async def snap_to_road(client: httpx.AsyncClient, lat: float, lng: float) -> tuple[float, float, bool]:
    """Snap a point to the nearest drivable road. Returns (lat, lng, snapped?)."""
    try:
        resp = await client.get(
            f"{OSRM_BASE}/nearest/v1/driving/{lng:.6f},{lat:.6f}",
            params={"number": 1},
            headers=HEADERS,
            timeout=8.0,
        )
        resp.raise_for_status()
        js = resp.json()
        if js.get("code") == "Ok" and js.get("waypoints"):
            lon, la = js["waypoints"][0]["location"]
            return la, lon, True
    except Exception:
        pass
    return lat, lng, False


# --------------------------------------------------------------------------- #
# Traffic-jam model
# --------------------------------------------------------------------------- #
def congestion_share(coords: list[list[float]], zones: list[dict[str, Any]]) -> float:
    """Fraction (0-1) of the route length that passes through a jam zone."""
    total = 0.0
    inside = 0.0
    for a, b in zip(coords, coords[1:]):
        seg = haversine_m(a[0], a[1], b[0], b[1])
        if seg <= 0:
            continue
        mid_lat, mid_lng = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
        total += seg
        if any(haversine_m(mid_lat, mid_lng, z["lat"], z["lng"]) <= z["radius_m"] for z in zones):
            inside += seg
    return inside / total if total else 0.0


def traffic_factor(share: float, jam_on: bool, multiplier: float) -> float:
    """Travel-time multiplier: 1.0 when off; grows with the share of route in jam zones."""
    if not jam_on:
        return 1.0
    return 1.0 + (multiplier - 1.0) * (0.35 + 0.65 * share)


def apply_traffic(route: dict[str, Any], jam_on: bool, zones: list[dict[str, Any]], multiplier: float) -> dict[str, Any]:
    r = dict(route)
    share = congestion_share(r["coords"], zones)
    factor = traffic_factor(share, jam_on, multiplier)
    r["congestion_share"] = round(share, 3)
    r["traffic_factor"] = round(factor, 3)
    r["adjusted_duration_s"] = r["duration_s"] * factor
    return r


def pick_routes(routes: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """(geometrically shortest, dynamically fastest) among the candidates."""
    shortest = min(routes, key=lambda r: r["distance_m"])
    fastest = min(routes, key=lambda r: r["adjusted_duration_s"])
    return shortest, fastest


def public_route(r: dict[str, Any], with_coords: bool = True) -> dict[str, Any]:
    out = {
        "distance_m": round(r["distance_m"], 1),
        "duration_s": round(r["duration_s"], 1),
        "adjusted_duration_s": round(r["adjusted_duration_s"], 1),
        "traffic_factor": r["traffic_factor"],
        "congestion_share": r["congestion_share"],
        "source": r["source"],
    }
    if with_coords:
        out["coords"] = r["coords"]
    return out


# --------------------------------------------------------------------------- #
# Planning helpers used by the API
# --------------------------------------------------------------------------- #
async def plan_hospital_options(
    client: httpx.AsyncClient,
    point: tuple[float, float],
    hospitals: list[dict[str, Any]],
    jam_on: bool,
    zones: list[dict[str, Any]],
    multiplier: float,
) -> list[dict[str, Any]]:
    """Route from any point to every hospital; returns options sorted by fastest time."""
    results = await asyncio.gather(
        *[osrm_routes(client, point, (h["lat"], h["lng"])) for h in hospitals]
    )
    options = []
    for hospital, routes in zip(hospitals, results):
        routes = [apply_traffic(r, jam_on, zones, multiplier) for r in routes]
        shortest, fastest = pick_routes(routes)
        options.append({"hospital": hospital, "shortest": shortest, "fastest": fastest})
    options.sort(key=lambda o: o["fastest"]["adjusted_duration_s"])
    return options


async def plan_unit_to_incident(
    client: httpx.AsyncClient,
    unit_pos: tuple[float, float],
    incident: tuple[float, float],
    jam_on: bool,
    zones: list[dict[str, Any]],
    multiplier: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    routes = await osrm_routes(client, unit_pos, incident)
    routes = [apply_traffic(r, jam_on, zones, multiplier) for r in routes]
    return pick_routes(routes)