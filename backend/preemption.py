"""350 m geofenced green-corridor signal pre-emption engine with an audit log.

Rules
-----
* An ambulance that is actively responding (en route / transporting) requests
  priority for any signal that is within GEOFENCE_M metres AND ahead of it
  (inside a +/-70 degree cone around its heading).
* A granted signal is forced to GREEN. It is released as soon as the ambulance
  has cleared the intersection, leaves the geofence, ends its trip, or a
  safety time-out expires (so normal traffic is not held indefinitely).
* Every grant / release / admin action is written to a timestamped audit log.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from backend.routing import bearing_deg, haversine_m

GEOFENCE_M = 350.0       # pre-emption radius
CLEARED_M = 60.0         # release once this far past the signal
MAX_HOLD_S = 120.0       # safety time-out (simulated seconds)
STOP_RADIUS_M = 35.0     # ambulances halt this close to a RED signal
AHEAD_CONE_DEG = 70.0

IST = timezone(timedelta(hours=5, minutes=30))


def now_ist_iso() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


def signal_phase(sig: dict[str, Any], clock: float) -> str:
    """Natural (non-pre-empted) phase of a fixed-time signal at simulated time `clock`."""
    cycle = sig["green_s"] + sig["yellow_s"] + sig["red_s"]
    t = (clock + sig["offset_s"]) % cycle
    if t < sig["green_s"]:
        return "green"
    if t < sig["green_s"] + sig["yellow_s"]:
        return "yellow"
    return "red"


def _angle_diff(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


class PreemptionEngine:
    def __init__(self, signals: list[dict[str, Any]]):
        self.signals: dict[str, dict[str, Any]] = {s["id"]: s for s in signals}
        self.holds: dict[str, dict[str, Any]] = {}
        self.audit_log: list[dict[str, Any]] = []
        self.grant_count: dict[str, int] = {}
        self.enabled = True
        self.seq = 0

    # ---- audit ----------------------------------------------------------- #
    def log_event(
        self,
        event: str,
        clock: float,
        sig: dict[str, Any] | None = None,
        unit_id: str | None = None,
        **extra: Any,
    ) -> None:
        self.seq += 1
        self.audit_log.append(
            {
                "seq": self.seq,
                "timestamp": now_ist_iso(),
                "sim_clock_s": round(clock, 1),
                "event": event,
                "signal_id": sig["id"] if sig else None,
                "signal_name": sig["name"] if sig else None,
                "unit_id": unit_id,
                **extra,
            }
        )
        if len(self.audit_log) > 500:
            del self.audit_log[:100]

    def recent(self, after: int = 0) -> list[dict[str, Any]]:
        return [e for e in self.audit_log if e["seq"] > after][-200:]

    # ---- state ----------------------------------------------------------- #
    def state(self, sig: dict[str, Any], clock: float) -> str:
        return "green" if sig["id"] in self.holds else signal_phase(sig, clock)

    def snapshot(self, clock: float) -> list[dict[str, Any]]:
        out = []
        for sig in self.signals.values():
            hold = self.holds.get(sig["id"])
            out.append(
                {
                    "id": sig["id"],
                    "name": sig["name"],
                    "lat": sig["lat"],
                    "lng": sig["lng"],
                    "state": "green" if hold else signal_phase(sig, clock),
                    "preempted_by": hold["unit_id"] if hold else None,
                    "snapped": sig.get("snapped", False),
                }
            )
        return out

    def set_enabled(self, enabled: bool, clock: float) -> None:
        if enabled == self.enabled:
            return
        self.enabled = enabled
        if not enabled:
            for sid in list(self.holds):
                self._release(sid, clock, "admin_disabled")
        self.log_event(
            "PREEMPTION_ENABLED" if enabled else "PREEMPTION_DISABLED",
            clock,
            detail="Traffic admin " + ("enabled" if enabled else "disabled") + " automatic priority corridors",
        )

    def reset(self) -> None:
        self.holds.clear()
        self.audit_log.clear()
        self.grant_count.clear()

    # ---- geometry -------------------------------------------------------- #
    @staticmethod
    def _is_ahead(lat: float, lng: float, heading: float, sig: dict[str, Any], cone: float) -> bool:
        brg = bearing_deg(lat, lng, sig["lat"], sig["lng"])
        return _angle_diff(brg, heading) <= cone

    def _release(self, sid: str, clock: float, reason: str) -> None:
        hold = self.holds.pop(sid)
        self.log_event(
            "PREEMPT_RELEASED",
            clock,
            self.signals[sid],
            hold["unit_id"],
            reason=reason,
            held_s=round(clock - hold["since"], 1),
        )

    # ---- main update ----------------------------------------------------- #
    def update(self, units: list[dict[str, Any]], clock: float) -> None:
        """units: dicts with id, lat, lng, heading, active."""
        if not self.enabled:
            return
        by_id = {u["id"]: u for u in units}

        # 1) releases
        for sid, hold in list(self.holds.items()):
            sig = self.signals[sid]
            unit = by_id.get(hold["unit_id"])
            if unit is None or not unit["active"]:
                self._release(sid, clock, "trip_ended")
                continue
            dist = haversine_m(unit["lat"], unit["lng"], sig["lat"], sig["lng"])
            ahead = self._is_ahead(unit["lat"], unit["lng"], unit["heading"], sig, AHEAD_CONE_DEG)
            if clock - hold["since"] > MAX_HOLD_S:
                self._release(sid, clock, "timeout")
            elif dist > GEOFENCE_M:
                self._release(sid, clock, "left_geofence")
            elif not ahead and dist > CLEARED_M:
                self._release(sid, clock, "cleared_intersection")

        # 2) grants
        for unit in units:
            if not unit["active"]:
                continue
            for sig in self.signals.values():
                if sig["id"] in self.holds:
                    continue
                dist = haversine_m(unit["lat"], unit["lng"], sig["lat"], sig["lng"])
                if dist <= GEOFENCE_M and self._is_ahead(unit["lat"], unit["lng"], unit["heading"], sig, AHEAD_CONE_DEG):
                    prev = signal_phase(sig, clock)
                    self.holds[sig["id"]] = {"unit_id": unit["id"], "since": clock}
                    self.grant_count[unit["id"]] = self.grant_count.get(unit["id"], 0) + 1
                    self.log_event(
                        "PREEMPT_GRANTED",
                        clock,
                        sig,
                        unit["id"],
                        distance_m=round(dist),
                        previous_phase=prev,
                    )

    def blocking_signal(self, lat: float, lng: float, heading: float, clock: float) -> dict[str, Any] | None:
        """A RED, un-pre-empted signal just ahead that would force the ambulance to stop."""
        for sig in self.signals.values():
            if self.state(sig, clock) != "red":
                continue
            dist = haversine_m(lat, lng, sig["lat"], sig["lng"])
            if 8.0 < dist <= STOP_RADIUS_M and self._is_ahead(lat, lng, heading, sig, 90.0):
                return sig
        return None
#uvicorn backend.main:app --reload