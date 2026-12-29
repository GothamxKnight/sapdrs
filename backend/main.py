"""FastAPI server for the SAPDRS Greater Noida prototype.

Serves REST endpoints, a WebSocket live feed and the static frontend.
Run from the project root:  uvicorn backend.main:app --reload
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, WebSocket
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend import data, routing
from backend.preemption import GEOFENCE_M, PreemptionEngine, now_ist_iso

log = logging.getLogger("sapdrs")

TICK_S = 0.5
ACTIVE_STATES = ("en_route", "transporting")
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


# --------------------------------------------------------------------------- #
# Request models
# --------------------------------------------------------------------------- #
class IncidentIn(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)


class ToggleIn(BaseModel):
    enabled: bool


class SpeedIn(BaseModel):
    speed: float = Field(..., ge=1, le=30)


# --------------------------------------------------------------------------- #
# Simulation world
# --------------------------------------------------------------------------- #
class World:
    def __init__(self) -> None:
        self.clock = 0.0          # simulated seconds
        self.speed = 6.0          # simulated seconds per real second
        self.jam = False
        self.signals = [dict(s) for s in data.SIGNALS]
        self.engine = PreemptionEngine(self.signals)
        self.units: dict[str, dict[str, Any]] = {u["id"]: self._make_unit(u) for u in data.AMBULANCES}
        self.trips: dict[str, dict[str, Any]] = {}
        self._trip_counter = itertools.count(1)

    # ---- construction ---------------------------------------------------- #
    @staticmethod
    def _make_unit(u: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": u["id"],
            "name": u["name"],
            "lat": u["lat"],
            "lng": u["lng"],
            "home": (u["lat"], u["lng"]),
            "heading": 0.0,
            "status": "available",
            "trip_id": None,
            "legs": [],
            "leg_idx": 0,
            "s": 0.0,
            "hold_until": 0.0,
            "moving": False,
            "speed_mps": 0.0,
        }

    @staticmethod
    def _make_leg(label: str, route: dict[str, Any]) -> dict[str, Any]:
        path = routing.Path(route["coords"])
        base = max(3.0, route["distance_m"] / max(route["duration_s"], 1.0))
        return {
            "label": label,
            "path": path,
            "base_speed_mps": base,
            "congestion_share": route["congestion_share"],
        }

    def reset(self) -> None:
        self.trips.clear()
        for uid, u in list(self.units.items()):
            fresh = self._make_unit({"id": uid, "name": u["name"], "lat": u["home"][0], "lng": u["home"][1]})
            u.clear()
            u.update(fresh)
        self.engine.reset()

    # ---- trips ----------------------------------------------------------- #
    def start_trip(
        self,
        unit: dict[str, Any],
        incident: tuple[float, float],
        leg1: dict[str, Any],
        leg2: dict[str, Any],
        hospital: dict[str, Any],
        routes: dict[str, Any],
    ) -> dict[str, Any]:
        trip_id = f"T{next(self._trip_counter):03d}"
        legs = [self._make_leg("to_scene", leg1), self._make_leg("to_hospital", leg2)]
        trip = {
            "id": trip_id,
            "unit_id": unit["id"],
            "incident": {"lat": incident[0], "lng": incident[1]},
            "hospital": hospital,
            "status": "en_route",
            "created_at": now_ist_iso(),
            "red_delay_s": 0.0,
            "grant_base": self.engine.grant_count.get(unit["id"], 0),
            "routes": routes,
        }
        self.trips[trip_id] = trip
        lat, lng, heading = legs[0]["path"].locate(0.0)
        unit.update(
            status="en_route", trip_id=trip_id, legs=legs, leg_idx=0, s=0.0,
            lat=lat, lng=lng, heading=heading,
        )
        return trip

    def remaining_m(self, u: dict[str, Any]) -> float:
        if not u["legs"]:
            return 0.0
        total = 0.0
        for i in range(u["leg_idx"], len(u["legs"])):
            length = u["legs"][i]["path"].length
            total += max(0.0, length - u["s"]) if i == u["leg_idx"] else length
        return total

    def eta_s(self, u: dict[str, Any]) -> float:
        """Real-world ETA in seconds (independent of simulation speed-up)."""
        if not u["legs"]:
            return 0.0
        total = 0.0
        for i in range(u["leg_idx"], len(u["legs"])):
            leg = u["legs"][i]
            v = leg["base_speed_mps"] / routing.traffic_factor(leg["congestion_share"], self.jam, data.JAM_MULTIPLIER)
            rem = max(0.0, leg["path"].length - u["s"]) if i == u["leg_idx"] else leg["path"].length
            total += rem / v
        return total

    def progress(self, u: dict[str, Any]) -> float:
        if not u["legs"]:
            return 0.0
        total = sum(leg["path"].length for leg in u["legs"]) or 1.0
        done = sum(u["legs"][i]["path"].length for i in range(u["leg_idx"])) + u["s"]
        return max(0.0, min(1.0, done / total))

    # ---- simulation step ------------------------------------------------- #
    def step(self, dt_real: float) -> None:
        dt = dt_real * self.speed
        self.clock += dt
        self.engine.update(
            [
                {
                    "id": u["id"],
                    "lat": u["lat"],
                    "lng": u["lng"],
                    "heading": u["heading"],
                    "active": u["status"] in ACTIVE_STATES,
                }
                for u in self.units.values()
            ],
            self.clock,
        )
        for u in self.units.values():
            self._move(u, dt)
        done = [tid for tid, t in self.trips.items() if t["status"] == "completed"]
        for tid in done[:-5]:
            del self.trips[tid]

    def _move(self, u: dict[str, Any], dt: float) -> None:
        u["moving"] = False
        u["speed_mps"] = 0.0

        if u["status"] in ("on_scene", "at_hospital"):
            if self.clock >= u["hold_until"]:
                self._advance_leg(u)
            return
        if u["status"] not in ACTIVE_STATES:
            return

        trip = self.trips[u["trip_id"]]
        leg = u["legs"][u["leg_idx"]]
        path: routing.Path = leg["path"]
        v = leg["base_speed_mps"] / routing.traffic_factor(leg["congestion_share"], self.jam, data.JAM_MULTIPLIER)
        remaining = v * dt
        blocked = False

        while remaining > 1e-6 and u["s"] < path.length:
            step = min(10.0, remaining, path.length - u["s"])
            lat, lng, heading = path.locate(u["s"] + step)
            if self.engine.blocking_signal(lat, lng, heading, self.clock):
                blocked = True
                trip["red_delay_s"] += remaining / v
                break
            u["s"] += step
            u["lat"], u["lng"], u["heading"] = lat, lng, heading
            remaining -= step

        if not blocked:
            u["moving"] = True
            u["speed_mps"] = v
        if u["s"] >= path.length - 0.01:
            self._arrive(u)

    def _arrive(self, u: dict[str, Any]) -> None:
        trip = self.trips[u["trip_id"]]
        leg = u["legs"][u["leg_idx"]]
        if leg["label"] == "to_scene":
            u["status"] = "on_scene"
            u["hold_until"] = self.clock + data.SCENE_HOLD_S
            trip["status"] = "on_scene"
            self.engine.log_event("UNIT_ON_SCENE", self.clock, unit_id=u["id"], detail=f"{u['id']} reached incident {trip['id']}")
        else:
            u["status"] = "at_hospital"
            u["hold_until"] = self.clock + data.HOSPITAL_HOLD_S
            trip["status"] = "at_hospital"
            self.engine.log_event(
                "UNIT_AT_HOSPITAL", self.clock, unit_id=u["id"],
                detail=f"{u['id']} delivered patient to {trip['hospital']['short']}",
            )

    def _advance_leg(self, u: dict[str, Any]) -> None:
        trip = self.trips[u["trip_id"]]
        if u["status"] == "on_scene":
            u["leg_idx"] = 1
            u["s"] = 0.0
            u["status"] = "transporting"
            trip["status"] = "transporting"
            lat, lng, heading = u["legs"][1]["path"].locate(0.0)
            u.update(lat=lat, lng=lng, heading=heading)
        else:
            trip["status"] = "completed"
            trip["final_preemptions"] = self.engine.grant_count.get(u["id"], 0) - trip["grant_base"]
            u.update(status="available", trip_id=None, legs=[], leg_idx=0, s=0.0)

    # ---- views ----------------------------------------------------------- #
    def trip_summary(self, trip: dict[str, Any]) -> dict[str, Any]:
        active = trip["status"] != "completed"
        u = self.units[trip["unit_id"]]
        preempts = (
            self.engine.grant_count.get(u["id"], 0) - trip["grant_base"]
            if active
            else trip.get("final_preemptions", 0)
        )
        h = trip["hospital"]
        return {
            "id": trip["id"],
            "unit_id": trip["unit_id"],
            "status": trip["status"],
            "created_at": trip["created_at"],
            "incident": trip["incident"],
            "hospital": {"id": h["id"], "name": h["name"], "short": h["short"], "lat": h["lat"], "lng": h["lng"]},
            "eta_s": round(self.eta_s(u)) if active else 0,
            "remaining_m": round(self.remaining_m(u)) if active else 0,
            "progress": round(self.progress(u), 3) if active else 1.0,
            "red_delay_s": round(trip["red_delay_s"], 1),
            "preemptions": preempts,
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "type": "state",
            "clock": round(self.clock, 1),
            "speed": self.speed,
            "jam": self.jam,
            "preemption_enabled": self.engine.enabled,
            "geofence_m": GEOFENCE_M,
            "audit_seq": self.engine.seq,
            "units": [
                {
                    "id": u["id"],
                    "name": u["name"],
                    "lat": round(u["lat"], 6),
                    "lng": round(u["lng"], 6),
                    "heading": round(u["heading"], 1),
                    "status": u["status"],
                    "trip_id": u["trip_id"],
                    "speed_kmh": round(u["speed_mps"] * 3.6) if u["moving"] else 0,
                    "moving": u["moving"],
                }
                for u in self.units.values()
            ],
            "signals": self.engine.snapshot(self.clock),
            "trips": [self.trip_summary(t) for t in self.trips.values()],
        }


world = World()
dispatch_lock = asyncio.Lock()


# --------------------------------------------------------------------------- #
# WebSocket broadcaster
# --------------------------------------------------------------------------- #
class ConnectionManager:
    def __init__(self) -> None:
        self.active: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.active.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self.active.discard(ws)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        dead = []
        for ws in list(self.active):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


manager = ConnectionManager()


async def simulation_loop() -> None:
    last = time.monotonic()
    while True:
        await asyncio.sleep(TICK_S)
        now = time.monotonic()
        dt = min(now - last, 1.0)
        last = now
        try:
            world.step(dt)
            if manager.active:
                await manager.broadcast(world.snapshot())
        except Exception:
            log.exception("simulation tick failed")


async def snap_positions(client: httpx.AsyncClient) -> None:
    """Snap signals and idle ambulances onto the real road network (best effort)."""
    for sig in world.signals:
        lat, lng, ok = await routing.snap_to_road(client, sig["lat"], sig["lng"])
        sig.update(lat=lat, lng=lng, snapped=ok)
        await asyncio.sleep(0.12)
    for u in world.units.values():
        lat, lng, ok = await routing.snap_to_road(client, u["home"][0], u["home"][1])
        if ok:
            u["home"] = (lat, lng)
            if u["status"] == "available":
                u["lat"], u["lng"] = lat, lng
        await asyncio.sleep(0.12)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with httpx.AsyncClient() as client:
        app.state.http = client
        tasks = [asyncio.create_task(snap_positions(client)), asyncio.create_task(simulation_loop())]
        yield
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="SAPDRS – Smart Ambulance Priority & Dynamic Routing", lifespan=lifespan)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def trip_view(trip: dict[str, Any], with_routes: bool = False) -> dict[str, Any]:
    view = world.trip_summary(trip)
    if with_routes:
        view["routes"] = trip["routes"]
    return view


# --------------------------------------------------------------------------- #
# REST API
# --------------------------------------------------------------------------- #
@app.get("/api/bootstrap")
async def bootstrap() -> dict[str, Any]:
    return {
        "city": data.CITY_CENTER,
        "hospitals": data.HOSPITALS,
        "jam_zones": data.JAM_ZONES,
        "jam_multiplier": data.JAM_MULTIPLIER,
        "geofence_m": GEOFENCE_M,
        "trips": [trip_view(t, True) for t in world.trips.values() if t["status"] != "completed"],
        "audit": {"seq": world.engine.seq, "entries": world.engine.recent(0)},
        "state": world.snapshot(),
    }


@app.get("/api/state")
async def get_state() -> dict[str, Any]:
    return world.snapshot()


@app.get("/api/trips/{trip_id}")
async def get_trip(trip_id: str) -> dict[str, Any]:
    trip = world.trips.get(trip_id)
    if not trip:
        raise HTTPException(404, "Trip not found")
    return trip_view(trip, True)


@app.get("/api/audit")
async def get_audit(after: int = Query(0, ge=0)) -> dict[str, Any]:
    return {"seq": world.engine.seq, "entries": world.engine.recent(after)}


@app.post("/api/jam")
async def set_jam(body: ToggleIn) -> dict[str, Any]:
    world.jam = body.enabled
    world.engine.log_event(
        "TRAFFIC_JAM_ON" if body.enabled else "TRAFFIC_JAM_OFF",
        world.clock,
        detail=f"Congestion model {'enabled' if body.enabled else 'disabled'} (x{data.JAM_MULTIPLIER} in hot-spots)",
    )
    return {"jam": world.jam}


@app.post("/api/preemption")
async def set_preemption(body: ToggleIn) -> dict[str, Any]:
    world.engine.set_enabled(body.enabled, world.clock)
    return {"preemption_enabled": world.engine.enabled}


@app.post("/api/speed")
async def set_speed(body: SpeedIn) -> dict[str, Any]:
    world.speed = body.speed
    return {"speed": world.speed}


@app.post("/api/reset")
async def reset() -> dict[str, Any]:
    world.reset()
    return {"ok": True}


@app.post("/api/incident")
async def create_incident(body: IncidentIn) -> dict[str, Any]:
    client: httpx.AsyncClient = app.state.http
    incident = (body.lat, body.lng)

    async with dispatch_lock:
        free = [u for u in world.units.values() if u["status"] == "available"]
        if not free:
            raise HTTPException(409, "No ambulance is currently available. Wait for a unit to finish or press Reset.")

        # 1) nearest available unit by road travel time (one OSRM table call)
        durations = await routing.osrm_durations(client, [(u["lat"], u["lng"]) for u in free], incident)
        ranked = sorted(zip(free, durations), key=lambda x: x[1])
        unit = ranked[0][0]

        # 2) leg 1: unit -> incident (fastest, jam-adjusted)
        leg1_short, leg1_fast = await routing.plan_unit_to_incident(
            client, (unit["lat"], unit["lng"]), incident, world.jam, data.JAM_ZONES, data.JAM_MULTIPLIER
        )

        # 3) leg 2: incident -> every hospital; choose the nearest by travel time
        options = await routing.plan_hospital_options(
            client, incident, data.HOSPITALS, world.jam, data.JAM_ZONES, data.JAM_MULTIPLIER
        )
        chosen = options[0]
        nearest_by_distance = min(options, key=lambda o: o["shortest"]["distance_m"])

        routes = {
            "leg1": {
                "fastest": routing.public_route(leg1_fast),
                "shortest": routing.public_route(leg1_short),
            },
            "leg2": {
                "fastest": routing.public_route(chosen["fastest"]),
                "shortest": routing.public_route(chosen["shortest"]),
            },
        }
        trip = world.start_trip(unit, incident, leg1_fast, chosen["fastest"], chosen["hospital"], routes)
        world.engine.log_event(
            "UNIT_DISPATCHED",
            world.clock,
            unit_id=unit["id"],
            detail=f"{unit['id']} -> incident {trip['id']} -> {chosen['hospital']['short']}",
        )

    hospital_options = [
        {
            "hospital_id": o["hospital"]["id"],
            "name": o["hospital"]["name"],
            "short": o["hospital"]["short"],
            "shortest": routing.public_route(o["shortest"], with_coords=False),
            "fastest": routing.public_route(o["fastest"], with_coords=False),
            "is_chosen": o is chosen,
            "is_nearest_by_distance": o is nearest_by_distance,
        }
        for o in options
    ]
    return {
        "trip": trip_view(trip, True),
        "unit_ranking": [{"unit_id": u["id"], "name": u["name"], "eta_s": round(d)} for u, d in ranked],
        "hospital_options": hospital_options,
        "jam": world.jam,
    }


# --------------------------------------------------------------------------- #
# WebSocket
# --------------------------------------------------------------------------- #
@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await manager.connect(ws)
    try:
        await ws.send_json(world.snapshot())
        while True:
            await ws.receive_text()
    except Exception:
        pass
    finally:
        manager.disconnect(ws)


# Static frontend (mounted last so the API routes above take priority).
app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")