"""Junction costs: places where rides stop or brake, and what they cost per pass.

A place is the feature that explained a stop (a traffic light, crossing, junction...: reasons.py),
or, for stops nothing on the map explains, a cluster of them within CLUSTER_M. For each place:
how often a ride went through it (a *visit* = the track coming within the place's radius), how
often it stopped there, the time stopped, and the cost per visit = time stopped / visits. That is
what a route through it should expect to lose (v0.6 ETA), and it shows where the waiting is.
"""

from __future__ import annotations

import math
import sqlite3
from collections import Counter, defaultdict

from .reasons import REASONS, ride_stops

CLUSTER_M = 20.0  # unexplained stops this close are one place
UNKNOWN_RADIUS_M = 20.0
VISIT_GAP_S = 30.0  # back at the same place after this long = another visit
RADIUS = dict(REASONS)
CELL_M = max(max(RADIUS.values()), UNKNOWN_RADIUS_M)  # neighbour cells then cover every radius


def _xy(lat: float, lon: float) -> tuple[float, float]:
    return lon * 111_320.0 * math.cos(math.radians(48.6)), lat * 111_320.0  # local metres (one city)


def places(conn: sqlite3.Connection) -> list[dict]:
    mains = [r[0] for r in conn.execute("SELECT id FROM rides WHERE primary_id IS NULL AND trashed_at IS NULL")]
    found: dict[tuple, dict] = {}
    unknown: list[dict] = []
    for rid in mains:
        for s in ride_stops(conn, rid):
            if s["kind"] not in ("stop", "slowdown"):
                continue
            if s["reason"] and s["feature_lat"] is not None:
                key = (s["reason"], round(s["feature_lat"], 6), round(s["feature_lon"], 6))
                p = found.get(key)
                if p is None:
                    p = found[key] = {"reason": s["reason"], "lat": s["feature_lat"], "lon": s["feature_lon"],
                                      "radius_m": RADIUS.get(s["reason"], UNKNOWN_RADIUS_M), "events": []}
            else:  # cluster around the first stop seen there
                x, y = _xy(s["lat"], s["lon"])
                p = next((u for u in unknown if math.dist(u["xy"], (x, y)) <= CLUSTER_M), None)
                if p is None:
                    p = {"reason": None, "lat": s["lat"], "lon": s["lon"], "radius_m": UNKNOWN_RADIUS_M,
                         "events": [], "xy": (x, y)}
                    unknown.append(p)
            p["events"].append((rid, s))
    allp = list(found.values()) + unknown
    if not allp:
        return []
    # visits: every main ride's track against every place, through a grid of the track points
    grid: dict[tuple[int, int], list] = defaultdict(list)
    for p in allp:
        p["xy"] = _xy(p["lat"], p["lon"])
        p["visits"] = 0
        p["rides"] = set()
        grid[(int(p["xy"][0] // CELL_M), int(p["xy"][1] // CELL_M))].append(p)
    for rid in mains:
        last_in: dict[int, float] = {}  # place index -> last time the track was inside
        for t, lat, lon in conn.execute("SELECT t, lat, lon FROM points WHERE ride_id = ? ORDER BY idx", (rid,)):
            x, y = _xy(lat, lon)
            cx, cy = int(x // CELL_M), int(y // CELL_M)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for p in grid.get((cx + dx, cy + dy), ()):
                        if math.dist(p["xy"], (x, y)) <= p["radius_m"]:
                            k = id(p)
                            if k not in last_in or t - last_in[k] > VISIT_GAP_S:
                                p["visits"] += 1
                                p["rides"].add(rid)
                            last_in[k] = t
    out = []
    for p in allp:
        stops = [s for _, s in p["events"] if s["kind"] == "stop"]
        slow = [s for _, s in p["events"] if s["kind"] == "slowdown"]
        visits = max(p["visits"], len({(rid, round(s["start_t"] / VISIT_GAP_S)) for rid, s in p["events"]}))
        stopped_s = sum(s["end_t"] - s["start_t"] for s in stops)
        labels = Counter(s["user_reason"] for _, s in p["events"] if s["user_reason"])
        out.append({
            "reason": p["reason"], "lat": round(p["lat"], 6), "lon": round(p["lon"], 6),
            "visits": visits, "rides": len(p["rides"]),
            "stops": len(stops), "slowdowns": len(slow),
            "stopped_s": round(stopped_s, 1),
            "wait_s": round(stopped_s / len(stops), 1) if stops else None,  # mean wait when stopped
            "cost_s": round(stopped_s / visits, 1) if visits else None,  # expected loss per pass
            "user_reasons": dict(labels.most_common()),
        })
    out.sort(key=lambda p: -(p["cost_s"] or 0))
    return out
