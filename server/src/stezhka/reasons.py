"""Why a ride stopped or slowed down sharply: the nearest thing on the map that explains it.

Sources: OSM nodes (osm.py: traffic signals, crossings, stop / give-way signs, level crossings),
the basemap's `poi` layer (barriers such as gates and bollards, bus stops) and the road network
itself (junctions: three or more ways meet). The first reason in REASONS order within its radius
wins; nothing in reach leaves the reason "unknown" - never a guess. Breaks (long rests) and pauses
are not explained: they are the rider's choice.
"""

from __future__ import annotations

import bisect
import gzip
import logging
import math
import sqlite3
import time

from . import mvt
from .db import tx
from .roads import EXTENT, ZOOM, Graph, RoadSource, lonlat

log = logging.getLogger(__name__)

REASON_VERSION = 2  # 2: position of the explaining feature (junction costs)
# (reason, radius in metres): a stop line is often 10-20 m before a signal node at the junction
REASONS = (
    ("traffic_signals", 30.0),
    ("level_crossing", 25.0),
    ("crossing", 15.0),
    ("stop_sign", 20.0),
    ("barrier", 12.0),
    ("junction", 12.0),
    ("bus_stop", 20.0),
)
EXPLAINED_KINDS = ("stop", "slowdown")
# the rider's own reasons, for what the map cannot know
USER_REASONS = ("pedestrians", "car", "cyclist", "surface", "puddle", "ice", "waiting", "other")
LABEL_SLACK_S = 3.0  # a label at time t belongs to the stop / slowdown around it
BORROW_SLACK_S = 3.0  # a borrowed slowdown next to this recording's own stop is that stop
BARRIERS = {"gate", "lift_gate", "bollard", "barrier", "cycle_barrier", "kissing_gate", "stile", "turnstile", "entrance"}
M_PER_DEG = 111_320.0


def _dist_m(lat: float, lon: float, lat2: float, lon2: float) -> float:
    return math.hypot((lon2 - lon) * M_PER_DEG * math.cos(math.radians(lat)), (lat2 - lat) * M_PER_DEG)


class _Pois:
    """Barriers and bus stops from the basemap's poi layer, per z14 tile."""

    def __init__(self, source: RoadSource):
        self._reader = source._reader  # noqa: SLF001 (same file, separate layer)
        self._cache: dict[tuple[int, int], list[tuple[str, float, float]]] = {}

    def _tile(self, tx: int, ty: int) -> list[tuple[str, float, float]]:
        if (tx, ty) not in self._cache:
            out = []
            data = self._reader.get(ZOOM, tx, ty)
            if data:
                if data[:2] == b"\x1f\x8b":
                    data = gzip.decompress(data)
                layer = mvt.decode(data, {"poi"}).get("poi")
                if layer:
                    scale = EXTENT // layer.extent if layer.extent <= EXTENT else 1
                    for f in layer.features:
                        cls, sub = f.props.get("class"), f.props.get("subclass")
                        kind = "barrier" if cls in BARRIERS or sub in BARRIERS else "bus_stop" if sub == "bus_stop" else None
                        if kind:
                            for part in f.parts:
                                for x, y in part[:1]:
                                    lon, lat = lonlat(tx * EXTENT + x * scale, ty * EXTENT + y * scale)
                                    out.append((kind, lat, lon))
            self._cache[(tx, ty)] = out
            if len(self._cache) > 64:
                self._cache.pop(next(iter(self._cache)))
        return self._cache[(tx, ty)]

    def near(self, lat: float, lon: float) -> list[tuple[str, float, float]]:
        n = 2**ZOOM
        tx = int((lon + 180) / 360 * n)
        ty = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
        return [p for dx in (-1, 0, 1) for dy in (-1, 0, 1) for p in self._tile(tx + dx, ty + dy)]


def _junctions(g: Graph) -> list[tuple[float, float]]:
    """(lat, lon) of every node where three or more segments meet."""
    out = []
    for node, segs in g.adj.items():
        if len(set(segs)) >= 3:
            lon, lat = lonlat(*node)
            out.append((lat, lon))
    return out


def explain(lat: float, lon: float, candidates: list[tuple[str, float, float]]) -> tuple[str, float, float, float] | None:
    """The reason for a stop at (lat, lon) among (kind, lat, lon) candidates: (kind, distance, lat, lon)."""
    best: dict[str, tuple[float, float, float]] = {}
    for kind, la, lo in candidates:
        d = _dist_m(lat, lon, la, lo)
        if d < best.get(kind, (math.inf,))[0]:
            best[kind] = (d, la, lo)
    for kind, radius in REASONS:
        if kind in best and best[kind][0] <= radius:
            return (kind, *best[kind])
    return None


def explain_ride(conn: sqlite3.Connection, ride_id: int, source: RoadSource | None, pois: _Pois | None) -> int:
    """Set stops.reason for a ride's stops and slowdowns. Returns how many got a reason."""
    stops = conn.execute(
        f"SELECT id, lat, lon FROM stops WHERE ride_id = ? AND kind IN ({','.join('?' * len(EXPLAINED_KINDS))})",
        (ride_id, *EXPLAINED_KINDS),
    ).fetchall()
    found = []
    if stops:
        m = 0.0005  # ~50 m around the stops
        s = min(r["lat"] for r in stops) - m
        n = max(r["lat"] for r in stops) + m
        w = min(r["lon"] for r in stops) - m
        e = max(r["lon"] for r in stops) + m
        cands: list[tuple[str, float, float]] = [
            (k, la, lo) for k, la, lo in conn.execute(
                "SELECT kind, lat, lon FROM osm_nodes WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?", (s, n, w, e)
            )
        ]
        if source is not None:
            cands += [("junction", la, lo) for la, lo in _junctions(source.graph(w, s, e, n))]
        for r in stops:
            near = cands + (pois.near(r["lat"], r["lon"]) if pois is not None else [])
            res = explain(r["lat"], r["lon"], near)
            found.append((res[0], round(res[1], 1), res[2], res[3], r["id"]) if res else (None, None, None, None, r["id"]))
    with tx(conn):
        conn.executemany("UPDATE stops SET reason = ?, reason_m = ?, feature_lat = ?, feature_lon = ? WHERE id = ?", found)
        conn.execute("UPDATE rides SET reason_version = ? WHERE id = ?", (REASON_VERSION, ride_id))
    return sum(1 for f in found if f[0])


def explain_pending(conn: sqlite3.Connection, source: RoadSource | None, should_stop=lambda: False) -> int:
    pois = _Pois(source) if source is not None else None
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM rides WHERE reason_version < ? AND trashed_at IS NULL ORDER BY started_at DESC", (REASON_VERSION,)
    )]
    for rid in ids:
        if should_stop():
            break
        try:
            explain_ride(conn, rid, source, pois)
        except Exception:  # one bad ride must not stop the others; logged
            log.exception("explaining stops of ride %s failed", rid)
            conn.execute("UPDATE rides SET reason_version = ? WHERE id = ?", (REASON_VERSION, rid))
    return len(ids)


# --- what the API shows: this recording's stops, slowdowns borrowed from the trip's other phone,
# --- and the rider's own reasons ------------------------------------------------------------------


def _index_at(ts: list[float], t: float) -> int:
    i = bisect.bisect_left(ts, t)
    if i <= 0:
        return 0
    if i >= len(ts):
        return len(ts) - 1
    return i if ts[i] - t < t - ts[i - 1] else i - 1


def trip_main(conn: sqlite3.Connection, ride_id: int) -> int:
    row = conn.execute("SELECT primary_id FROM rides WHERE id = ?", (ride_id,)).fetchone()
    return row["primary_id"] or ride_id if row else ride_id


def ride_stops(conn: sqlite3.Connection, ride_id: int) -> list[dict]:
    """Stops, breaks, pauses and sharp slowdowns of one recording, each with `reason` (the map's),
    `user_reason` (the rider's label) and `borrowed` (a slowdown seen by the trip's other phone).

    A recording without the phone's own speed (Open GPX Tracker) cannot show braking; when the trip
    has a recording that can, its slowdowns are placed on this one by time.
    """
    stops = [dict(r) | {"borrowed": False} for r in conn.execute(
        "SELECT id, kind, start_idx, end_idx, start_t, end_t, lat, lon, reason, reason_m, feature_lat, feature_lon"
        " FROM stops WHERE ride_id = ? ORDER BY start_t", (ride_id,)
    )]
    ride = conn.execute("SELECT speed_source FROM rides WHERE id = ?", (ride_id,)).fetchone()
    if ride and ride["speed_source"] != "device":
        main = trip_main(conn, ride_id)
        partner = conn.execute(
            "SELECT id FROM rides WHERE (id = ? OR primary_id = ?) AND id != ? AND trashed_at IS NULL"
            " AND speed_source = 'device' ORDER BY point_count DESC LIMIT 1", (main, main, ride_id),
        ).fetchone()
        if partner:
            ts = [r[0] for r in conn.execute("SELECT t FROM points WHERE ride_id = ? ORDER BY idx", (ride_id,))]
            halts = [s for s in stops if s["kind"] in ("stop", "break")]
            for s in conn.execute(
                "SELECT id, kind, start_t, end_t, lat, lon, reason, reason_m, feature_lat, feature_lon"
                " FROM stops WHERE ride_id = ? AND kind = 'slowdown'", (partner["id"],)
            ):
                s = dict(s)
                if not ts or s["end_t"] < ts[0] or s["start_t"] > ts[-1]:
                    continue
                if any(h["start_t"] - BORROW_SLACK_S <= s["end_t"] and s["start_t"] <= h["end_t"] + BORROW_SLACK_S for h in halts):
                    continue
                s.update(start_idx=_index_at(ts, s["start_t"]), end_idx=_index_at(ts, s["end_t"]), borrowed=True)
                stops.append(s)
            stops.sort(key=lambda s: s["start_t"])
    labels = conn.execute(
        "SELECT t, reason FROM stop_labels WHERE ride_id = ? ORDER BY created_at", (trip_main(conn, ride_id),)
    ).fetchall()
    for s in stops:
        s["user_reason"] = None
        if s["kind"] in EXPLAINED_KINDS:
            for lb in labels:  # the latest label wins
                if s["start_t"] - LABEL_SLACK_S <= lb["t"] <= s["end_t"] + LABEL_SLACK_S:
                    s["user_reason"] = lb["reason"]
    return stops


def set_label(conn: sqlite3.Connection, ride_id: int, t: float, reason: str | None) -> None:
    """The rider's reason for the stop / slowdown at time t of this trip (None removes it)."""
    if reason is not None and reason not in USER_REASONS:
        raise ValueError(f"unknown reason: {reason}")
    main = trip_main(conn, ride_id)
    with tx(conn):
        conn.execute(
            "DELETE FROM stop_labels WHERE ride_id = ? AND t BETWEEN ? AND ?", (main, t - LABEL_SLACK_S, t + LABEL_SLACK_S)
        )
        if reason is not None:
            conn.execute("INSERT INTO stop_labels(ride_id, t, reason, created_at) VALUES (?,?,?,?)",
                         (main, t, reason, time.time()))
