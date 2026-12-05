"""Why you ride the way you ride: route preferences learned from your own choices (v0.7).

Time alone does not explain a route choice. On the home-uni trips the planner, by time, takes a
shorter way through pedestrian squares, a passage and a footbridge; the rider takes a longer way by
the cycle path and quiet streets in about the same time. What separates the two are properties
of the streets, not the clock.

So the planner's cost of a piece of street is

    time x exp(Σ w_f · x_f)

with yes/no features x_f of the street (pedestrian zone, footway, passage, footbridge, unpaved,
main road, your bad marks) and weights w_f learned from your rides by the structured perceptron
(as in "learning to route from demonstrations" / max-margin planning): for each ride from A to B,
plan from A to B with the current weights; if the plan is not the way you rode, the planner found
something it thinks is cheaper, so raise the weights of what the plan used more than your way, and
lower those your way used more, each by its share of the travel time. Repeated over the rides, the
weights settle where your ways win. Weights stay in [W_MIN, W_MAX]: a feature can at most make a
street ~2.7x as "expensive" or 0.6x as cheap; that is a preference, not a ban.

Only rides that go somewhere count (a destination at least MIN_CROW_M away, ridden at most
MAX_DETOUR times the straight line): a loop for fun says nothing about how to get from A to B.

Judged like the ETA, on rides the weights have not seen: how much of the planned way you actually
rode, with the learned weights against plain time.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from . import eta, routing
from .db import get_setting, set_setting
from .roads import RoadSource

log = logging.getLogger(__name__)

FEATURES = ("pedestrian", "footway", "passage", "footbridge", "unpaved", "main_road", "marked_bad")
W_MIN, W_MAX = -0.5, 1.0
SEG_MIN, SEG_MAX = -0.7, 1.5  # a single street can be liked or avoided more strongly than a kind
SEG_RATE = 1.5
MIN_CROW_M = 1000.0
MAX_DETOUR = 2.2
EPOCHS = 5
RATE = 2.0
SAME = 0.85  # a plan sharing this much of its time with your way counts as your way
BAD_TAGS = ("surface", "puddles", "ice", "traffic", "pedestrians", "turns", "steep", "unsafe")
MAIN = {"trunk", "primary", "secondary"}


def features(props: dict, segment_id: str, marked_bad: set[str]) -> tuple[str, ...]:
    """The yes/no features of one street segment (props: class, subclass, brunnel, surface)."""
    cls, sub, brunnel = props.get("class"), props.get("subclass"), props.get("brunnel")
    out = []
    if sub == "pedestrian":
        out.append("pedestrian")
    if sub == "footway":
        out.append("footway")
    if brunnel == "tunnel" and cls == "path":
        out.append("passage")
    if brunnel == "bridge" and cls == "path":
        out.append("footbridge")
    if props.get("surface") == "unpaved":
        out.append("unpaved")
    if cls in MAIN:
        out.append("main_road")
    if segment_id in marked_bad:
        out.append("marked_bad")
    return tuple(out)


@dataclass
class Prefs:
    weights: dict[str, float] = field(default_factory=lambda: dict.fromkeys(FEATURES, 0.0))
    segments: dict[str, float] = field(default_factory=dict)  # this very street: avoided (+) or liked (-)
    marked_bad: set[str] = field(default_factory=set)
    trained_on: int = 0

    def factor(self, props: dict, segment_id: str) -> float:
        w = sum(self.weights.get(f, 0.0) for f in features(props, segment_id, self.marked_bad))
        return math.exp(w + self.segments.get(segment_id, 0.0))

    def as_dict(self) -> dict:
        return {"weights": {k: round(v, 3) for k, v in self.weights.items()}, "trained_on": self.trained_on,
                "factors": {k: round(math.exp(v), 2) for k, v in self.weights.items()},
                "segments": {k: round(v, 3) for k, v in self.segments.items() if abs(v) >= 0.01}}

    @classmethod
    def from_dict(cls, d: dict, marked: set[str] | None = None) -> Prefs:
        return cls({**dict.fromkeys(FEATURES, 0.0), **d.get("weights", {})}, dict(d.get("segments", {})),
                   marked or set(), d.get("trained_on", 0))


def marked_bad(conn: sqlite3.Connection) -> set[str]:
    """Segments where any main recording has a mark with a problem tag."""
    rows = conn.execute(
        """
        SELECT DISTINCT rs.segment_id, m.tags FROM ride_marks m
        JOIN rides r ON r.id = m.ride_id AND r.primary_id IS NULL AND r.trashed_at IS NULL
        JOIN ride_segments rs ON rs.ride_id = m.ride_id AND rs.exit_t >= m.start_t AND rs.enter_t <= m.end_t
        WHERE m.tags IS NOT NULL
        """
    ).fetchall()
    return {r[0] for r in rows if any(f'"{t}"' in r[1] for t in BAD_TAGS)}


@dataclass
class Trip:
    """A ride that went somewhere: its ends and the time share of each feature on the way it took."""
    ride_id: int
    start: tuple[float, float]
    end: tuple[float, float]
    segments: set[str]
    cond: dict


def _crow(a, b) -> float:
    k = math.cos(math.radians((a[1] + b[1]) / 2))
    return math.hypot((b[0] - a[0]) * k, b[1] - a[1]) * 111_320


def trips(conn: sqlite3.Connection, rides) -> list[Trip]:
    """Purposeful rides (eta.Ride list, oldest first) with their recorded ends."""
    out = []
    for r in rides:
        if not r.passes:
            continue
        ends = conn.execute(
            "SELECT (SELECT lon || ',' || lat FROM points WHERE ride_id = ? ORDER BY idx LIMIT 1),"
            " (SELECT lon || ',' || lat FROM points WHERE ride_id = ? ORDER BY idx DESC LIMIT 1)", (r.id, r.id)
        ).fetchone()
        a, b = (tuple(map(float, e.split(","))) for e in ends)
        crow = _crow(a, b)
        dist = sum(p.dist_m for p in r.passes)
        if crow >= MIN_CROW_M and dist <= MAX_DETOUR * crow:
            out.append(Trip(r.id, a, b, {p.segment_id for p in r.passes}, {**r.cond, **eta.time_cond(r.started_at)}))
    return out


def _shares(parts: list[tuple[str, dict, float]], prefs: Prefs) -> dict[str, float]:
    """Time share of each feature along a way: parts are (segment id, props, seconds)."""
    total = sum(s for _, _, s in parts) or 1.0
    out = dict.fromkeys(FEATURES, 0.0)
    for sid, props, s in parts:
        for f in features(props, sid, prefs.marked_bad):
            out[f] += s / total
    return out


def _seg_shares(parts: list[tuple[str, dict, float]]) -> dict[str, float]:
    total = sum(s for _, _, s in parts) or 1.0
    out: dict[str, float] = {}
    for sid, _, s in parts:
        out[sid] = out.get(sid, 0.0) + s / total
    return out


def overlap(planned_parts: list[dict], ridden: set[str]) -> float:
    """Share of the planned distance on segments of the way you rode."""
    total = sum(p["dist_m"] for p in planned_parts) or 1.0
    return sum(p["dist_m"] for p in planned_parts if p["segment_id"] in ridden) / total


Planner = Callable[[Trip, Prefs], tuple[list[dict], list[tuple[str, dict, float]]]]
Ridden = Callable[[Trip], list[tuple[str, dict, float]]]


def learn(trips_: list[Trip], plan: Planner, ridden: Ridden, prefs: Prefs | None = None,
          epochs: int = EPOCHS) -> Prefs:
    """Structured perceptron over the trips. `plan(trip, prefs)` returns the planned route's parts
    (with segment_id, dist_m) and its (segment, props, seconds); `ridden(trip)` the same for the way
    you rode. Weights move by the difference of time shares where the plan is not your way."""
    prefs = prefs or Prefs()
    ridden_parts = {t.ride_id: ridden(t) for t in trips_}
    mine = {t.ride_id: _shares(ridden_parts[t.ride_id], prefs) for t in trips_}
    for e in range(epochs):
        rate = RATE / (1 + e)
        for t in trips_:
            parts, timed = plan(t, prefs)
            if overlap(parts, t.segments) >= SAME:
                continue
            theirs = _shares(timed, prefs)
            for f in FEATURES:
                w = prefs.weights[f] + rate * (theirs[f] - mine[t.ride_id][f])
                prefs.weights[f] = min(W_MAX, max(W_MIN, w))
            # the streets themselves: what the plan used and you did not, and the other way round
            plan_s = _seg_shares(timed)
            mine_s = _seg_shares(ridden_parts[t.ride_id])
            for sid in plan_s.keys() ^ mine_s.keys():
                d = plan_s.get(sid, 0.0) - mine_s.get(sid, 0.0)
                w = prefs.segments.get(sid, 0.0) + SEG_RATE / (1 + e) * d * len(plan_s)
                prefs.segments[sid] = min(SEG_MAX, max(SEG_MIN, w))
    prefs.trained_on = len(trips_)
    return prefs


# --- training on the server -----------------------------------------------------------------------

SETTING = "route_prefs"
GRAPH_MARGIN_DEG = 0.015


def fingerprint(conn: sqlite3.Connection) -> str:
    """Changes when matched rides or marks change: time to learn again."""
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM ride_segments), (SELECT TOTAL(enter_t) FROM ride_segments),"
        " (SELECT COUNT(*) FROM rides WHERE trashed_at IS NULL AND primary_id IS NULL),"
        " (SELECT COUNT(*) || ':' || COALESCE(GROUP_CONCAT(tags), '') FROM ride_marks)"
    ).fetchone()
    return ":".join(str(x) for x in row)


def load_prefs(conn: sqlite3.Connection) -> Prefs | None:
    raw = get_setting(conn, SETTING)
    if not raw:
        return None
    return Prefs.from_dict(json.loads(raw), marked_bad(conn))


def stored(conn: sqlite3.Connection) -> dict | None:
    raw = get_setting(conn, SETTING)
    return json.loads(raw) if raw else None


def train(conn: sqlite3.Connection, source, elevation=None, stop: Callable[[], bool] | None = None) -> Prefs | None:
    """Learn the preferences from every purposeful ride; None when there are too few."""
    rides = eta.load(conn, elevation)
    trips_ = trips(conn, rides)
    if len(trips_) < MIN_TRIPS:
        return None
    lons = [x for t in trips_ for x in (t.start[0], t.end[0])]
    lats = [x for t in trips_ for x in (t.start[1], t.end[1])]
    g = source.graph(min(lons) - GRAPH_MARGIN_DEG, min(lats) - GRAPH_MARGIN_DEG,
                     max(lons) + GRAPH_MARGIN_DEG, max(lats) + GRAPH_MARGIN_DEG)

    class _One:  # one graph for the whole town, built once
        def graph(self, *_bbox):
            return g

    one = _One()
    model = eta.Model(rides, limits=eta.limits(conn))
    props = {r["id"]: dict(r) for r in conn.execute("SELECT id, class, subclass, brunnel, surface FROM road_segments")}
    by_id = {r.id: r for r in rides}

    def ridden(t: Trip):
        return [(p.segment_id, props.get(p.segment_id, {}), sum(model.leg_time(p.leg, t.cond))) for p in by_id[t.ride_id].passes]

    def plan(t: Trip, prefs: Prefs):
        if stop and stop():
            raise InterruptedError
        res = routing.plan(one, [t.start, t.end], model, t.cond, elevation, prefs=prefs, alternatives=False)
        parts = res["legs"][0]["yours"]["parts"]
        return parts, [(p["segment_id"], g.segments[p["segment_id"]].props, p["s"]) for p in parts]

    good = []
    for t in trips_:  # rides whose ends the planner cannot reach teach nothing
        try:
            plan(t, Prefs())
            good.append(t)
        except routing.RouteError:
            continue
    return learn(good, plan, ridden, Prefs(marked_bad=marked_bad(conn)))


MIN_TRIPS = 5


def _train_job(db_path: str, basemap: str, dem_dir: str, key: str) -> None:
    """Runs in its own process (see Learner): trains and stores the result."""
    import os
    from pathlib import Path

    from .db import connect
    from .dem import Dem

    try:
        os.nice(10)  # the server's requests first
    except OSError:
        pass
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    conn = connect(db_path)
    src = RoadSource(basemap)
    try:
        started = time.time()
        prefs = train(conn, src, Dem(Path(dem_dir), network=False).elevation)
        if prefs is None:
            set_setting(conn, SETTING, json.dumps({"key": key, "trained_on": 0}))
            return
        set_setting(conn, SETTING, json.dumps({**prefs.as_dict(), "key": key, "updated_at": time.time()}))
        log.info("route preferences learned from %d trips in %.0f s", prefs.trained_on, time.time() - started)
    finally:
        src.close()
        conn.close()


class Learner:
    """Learns again when rides or marks changed (checked every `poll_s`, or on wake()).

    Training takes minutes of pure Python; in a thread it would hold the interpreter lock and slow
    every request meanwhile, so it runs in a separate, lower-priority process. This thread only
    checks whether anything changed and waits for that process."""

    def __init__(self, db_path, basemap_file: Callable, dem_dir, poll_s: float = 900.0):
        self._db_path, self._basemap_file, self._dem_dir, self._poll_s = str(db_path), basemap_file, str(dem_dir), poll_s
        self._wake, self._stop = threading.Event(), threading.Event()
        self._thread = None
        self._proc = None
        self.state = "idle"  # idle / learning

    def wake(self) -> None:
        self._wake.set()

    def _once(self) -> None:
        import multiprocessing

        from .db import connect

        path = self._basemap_file()
        if not path.is_file():
            return
        conn = connect(self._db_path)
        try:
            key = fingerprint(conn)
            old = stored(conn)
        finally:
            conn.close()
        if old and old.get("key") == key:
            return
        self.state = "learning"
        try:
            ctx = multiprocessing.get_context("spawn")  # never fork a server with threads
            self._proc = ctx.Process(target=_train_job, args=(self._db_path, str(path), self._dem_dir, key),
                                     name="stezhka-learn", daemon=True)
            self._proc.start()
            while self._proc.is_alive() and not self._stop.is_set():
                self._proc.join(timeout=1.0)
            if self._proc.is_alive():  # shutting down
                self._proc.terminate()
                self._proc.join(timeout=5)
            elif self._proc.exitcode:
                log.error("route preference learner exited with %s", self._proc.exitcode)
        finally:
            self._proc = None
            self.state = "idle"

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._once()
            except Exception:
                log.exception("route preference learner failed")
            self._wake.wait(self._poll_s)
            self._wake.clear()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="stezhka-prefs", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=10)
