"""ETA: how long a route takes *you*, learned from your own matched rides (v0.6).

A route is a list of legs: road segments with the distance covered on each, the turn into each
from the one before, and its slope. Its time is

    Σ  dist · pace(segment) · f(road state) · f(time of day) · f(bike) · f(slope) · k
     + Σ turn(junction, left / right / straight)  +  Σ stop(segment)

- pace: your typical moving time per metre on the segment (median over passes, with stopped time
  taken out), pulled towards the median of its road class and surface while it has few passes.
  Segments you have never ridden take that class-and-surface median.
- f(...): factors learned across all segments: how much slower than its own usual a pass is when
  the road is icy, in the evening, on the other bike, uphill. A factor needs FACTOR_MIN passes;
  until then it is 1. Paces are normalised by them, so a street ridden only on ice does not make it
  look slow on dry days, and one ridden only uphill not slow downhill.
- k: a median pace is not a mean; one ratio learned on the training passes.
- turn: the seconds you lose entering a segment by that turn at that junction (slowing for a left
  turn, waiting to cross), learned per junction and turn kind, shrunk towards the turn kind's mean.
- stop: the time you lose stopping on that segment per pass (lights, crossings, give-way), shrunk
  towards the class mean in the same way.
- Breaks (shop, waiting for a friend) are not riding time: they are taken out of both the training
  passes and the times compared in the backtest.

The backtest replays history: each ride is predicted from only the rides before it and compared
with what it really took, next to the naive "distance / your average speed". Its spread of
actual / predicted is the confidence band shown with every ETA.
"""

from __future__ import annotations

import json
import math
import sqlite3
import statistics
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from .segments import FULL_PASS, FULL_PASS_MISSING_M, daytype, period

FACTOR_MIN = 8  # passes in a condition group before its factor counts
SHRINK = 2.0  # pseudo-passes pulling a little-ridden segment or junction towards its group
PACE_MIN_M = 25.0  # passes shorter than this are too coarse to give a pace on their own
MIN_PACE, MAX_PACE = 1 / 16.0, 1 / 1.0  # s/m: 1 .. 16 m/s while moving; outside is a bad match
MIN_TRAIN_RIDES = 5  # the backtest starts once this many rides came before
MIN_ROUTE_M = 300.0  # shorter matched rides say nothing about an ETA
RIDE_DIMS = ("road", "period", "day", "bike")  # conditions of the whole ride (day: weekday / weekend)
DIMS = (*RIDE_DIMS, "grade")  # ... and of each leg
INTERRUPTS = ("break", "pause")  # not riding time
CHAIN_S = 5.0  # passes this close in time are one continuous ride through the junction
GRADE_MIN_M = 40.0  # shorter segments get no slope: 30 m DEM cells say nothing about them
BEARING_M = 15.0  # a segment's direction at an end is measured over this much of it
BUSY_MIN = 2  # passes of a segment at one time of the week before its own busyness counts


def time_cond(t: float) -> dict:
    """The time part of the conditions: time of day and weekday / weekend."""
    return {"period": period(t), "day": daytype(t)}


def busy_key(cond: dict) -> str | None:
    return f"{cond['day']}:{cond['period']}" if cond.get("day") and cond.get("period") else None


Elevation = Callable[[float, float], "float | None"]  # (lat, lon) -> metres


# --- geometry: turns and slopes -------------------------------------------------------------------

def node_key(lon: float, lat: float) -> str:
    """A junction's id: its position at ~1 m (stored segment lines are rounded to 6 decimals)."""
    return f"{round(lon, 6):.5f},{round(lat, 6):.5f}"


def _bearing(a, b) -> float:
    k = math.cos(math.radians((a[1] + b[1]) / 2))
    return math.degrees(math.atan2((b[0] - a[0]) * k, b[1] - a[1])) % 360


def end_bearing(geom: list, at_start: bool) -> float:
    """Direction of travel *leaving* the line's start (at_start) or *arriving* at its end."""
    pts = geom if at_start else geom[::-1]
    k = math.cos(math.radians(pts[0][1]))
    far = pts[-1]
    for q in pts[1:]:
        if math.hypot((q[0] - pts[0][0]) * k, q[1] - pts[0][1]) * 111_320 >= BEARING_M:
            far = q
            break
    b = _bearing(pts[0], far)
    return b if at_start else (b + 180) % 360


def turn_of(arrive: float, leave: float) -> str:
    """straight / right / left / back, from the heading arriving at a junction and leaving it."""
    a = (leave - arrive + 540) % 360 - 180  # + = clockwise = right
    return "straight" if abs(a) < 30 else "back" if abs(a) > 150 else "right" if a > 0 else "left"


def grade_bin(rise_m: float | None, length_m: float) -> str | None:
    if rise_m is None or length_m < GRADE_MIN_M:
        return None
    g = rise_m / length_m
    return "down_steep" if g < -0.04 else "down" if g < -0.015 else "flat" if g <= 0.015 else "up" if g <= 0.04 else "up_steep"


# --- data -----------------------------------------------------------------------------------------

@dataclass(slots=True)
class Leg:
    """A piece of a route on one segment."""
    segment_id: str
    cls: str
    surface: str | None
    dist_m: float
    measurable: bool  # long and complete enough to give a pace (by geometry only)
    turn: str | None = None  # how it was entered from the previous leg; None at the start
    node: str | None = None  # the junction it was entered at
    grade: str | None = None


@dataclass(slots=True)
class Pass:
    ride_id: int
    leg: Leg
    time_s: float  # exit - enter, breaks taken out
    stop_s: float  # stopped inside the pass
    cond: dict  # ride conditions + period

    @property
    def segment_id(self) -> str:
        return self.leg.segment_id

    @property
    def dist_m(self) -> float:
        return self.leg.dist_m


@dataclass(slots=True)
class Ride:
    id: int
    started_at: float
    cond: dict
    passes: list[Pass] = field(default_factory=list)


def _overlap(a0: float, a1: float, spans: list[tuple[float, float]]) -> float:
    return sum(max(0.0, min(a1, b1) - max(a0, b0)) for b0, b1 in spans)


def load(conn: sqlite3.Connection, elevation: Elevation | None = None) -> list[Ride]:
    """Main recordings of non-trashed rides with their matched passes, oldest first. `elevation`
    (e.g. the DEM, offline) gives slopes; without it there are none."""
    rides: dict[int, Ride] = {}
    for r in conn.execute(
        "SELECT r.id, r.started_at, r.bike_id, w.road_state FROM rides r"
        " LEFT JOIN ride_weather w ON w.ride_id = r.id"
        " WHERE r.primary_id IS NULL AND r.trashed_at IS NULL ORDER BY r.started_at"
    ):
        rides[r["id"]] = Ride(r["id"], r["started_at"], {
            "road": r["road_state"], "bike": None if r["bike_id"] is None else str(r["bike_id"]),
        })
    stops: dict[int, list] = defaultdict(list)
    breaks: dict[int, list] = defaultdict(list)
    for s in conn.execute("SELECT ride_id, kind, start_t, end_t FROM stops WHERE kind != 'slowdown'"):
        (breaks if s["kind"] in INTERRUPTS else stops)[s["ride_id"]].append((s["start_t"], s["end_t"]))
    segs: dict[str, dict] = {}
    elev_cache: dict[str, float | None] = {}

    def elev(pt) -> float | None:
        key = node_key(*pt)
        if key not in elev_cache:
            elev_cache[key] = elevation(pt[1], pt[0]) if elevation else None
        return elev_cache[key]

    prev = None
    for p in conn.execute(
        "SELECT rs.ride_id, rs.segment_id, rs.enter_t, rs.exit_t, rs.from_off, rs.to_off, rs.dist_m,"
        " s.length_m, s.class, s.surface, s.geom"
        " FROM ride_segments rs JOIN road_segments s ON s.id = rs.segment_id ORDER BY rs.ride_id, rs.seq"
    ):
        ride = rides.get(p["ride_id"])
        if ride is None:
            continue
        sid = p["segment_id"]
        if sid not in segs:
            g = json.loads(p["geom"])
            rise = None
            if p["length_m"] >= GRADE_MIN_M and elevation:
                e0, e1 = elev(g[0]), elev(g[-1])
                rise = None if e0 is None or e1 is None else e1 - e0
            segs[sid] = {"geom": g, "rise": rise}
        info = segs[sid]
        geom, forward = info["geom"], p["to_off"] >= p["from_off"]
        length = p["length_m"]
        a, b = p["enter_t"], p["exit_t"]
        full = p["dist_m"] >= FULL_PASS * length or length - p["dist_m"] <= FULL_PASS_MISSING_M
        # entered at a junction (not mid-segment), straight from the previous pass: a turn
        at_end = (p["from_off"] <= FULL_PASS_MISSING_M) if forward else (length - p["from_off"] <= FULL_PASS_MISSING_M)
        turn = node = None
        entry = geom[0] if forward else geom[-1]
        if at_end and prev is not None and prev["ride_id"] == ride.id and a - prev["exit_t"] <= CHAIN_S:
            turn = turn_of(prev["arrive"], end_bearing(geom, True) if forward else end_bearing(geom[::-1], True))
            node = node_key(*entry)
        rise = info["rise"]
        leg = Leg(sid, p["class"] or "unknown", p["surface"], p["dist_m"], full and p["dist_m"] >= PACE_MIN_M,
                  turn, node, grade_bin(None if rise is None else (rise if forward else -rise), length))
        brk = _overlap(a, b, breaks[ride.id])
        ride.passes.append(Pass(ride.id, leg, max(0.0, b - a - brk), _overlap(a, b, stops[ride.id]),
                                {**ride.cond, **time_cond(a)}))
        prev = {"ride_id": ride.id, "exit_t": b,
                "arrive": end_bearing(geom, False) if forward else end_bearing(geom[::-1], False)}
    return list(rides.values())


def _pace(p: Pass) -> float | None:
    """Moving seconds per metre of a pass, when the pass is good enough to measure one."""
    if not p.leg.measurable:
        return None
    pace = (p.time_s - p.stop_s) / p.dist_m
    return pace if MIN_PACE <= pace <= MAX_PACE else None


def _shrunk(own: float, n: int, prior: float) -> float:
    return (own * n + prior * SHRINK) / (n + SHRINK)


class Model:
    def __init__(self, rides: list[Ride], conditions: bool = True, stops: bool = True,
                 calibrate: bool = True, turns: bool = True, busy: bool = True,
                 limits: dict[str, float] | None = None):
        passes = [p for r in rides for p in r.passes]
        samples = [(p, pc) for p in passes if (pc := _pace(p)) is not None]
        self.conditions, self.use_stops = conditions, stops
        self.limits = limits or {}  # segment -> your speed limit there, km/h (e.g. a footbridge)

        # 1. factors: a pass's pace against its segment's median, grouped by condition
        raw: dict[str, list[float]] = defaultdict(list)
        for p, pc in samples:
            raw[p.segment_id].append(pc)
        med = {k: statistics.median(v) for k, v in raw.items() if len(v) >= 2}
        self.factors: dict[str, dict[str, float]] = {d: {} for d in DIMS}
        if conditions:
            ratios = [(p, pc / med[p.segment_id]) for p, pc in samples if p.segment_id in med]
            if ratios:
                overall = statistics.median(x for _, x in ratios)
                for d in DIMS:
                    groups: dict[str, list[float]] = defaultdict(list)
                    for p, x in ratios:
                        v = p.leg.grade if d == "grade" else p.cond.get(d)
                        if v is not None:
                            groups[v].append(x)
                    for k, xs in groups.items():
                        if len(xs) >= FACTOR_MIN:
                            self.factors[d][k] = statistics.median(xs) / overall

        # 2. paces normalised by those factors: per segment, per class and surface, per class
        seg: dict[str, list[float]] = defaultdict(list)
        cls: dict[str, list[float]] = defaultdict(list)
        surf: dict[tuple, list[float]] = defaultdict(list)
        for p, pc in samples:
            x = pc / self.factor(p.cond, p.leg)
            seg[p.segment_id].append(x)
            cls[p.leg.cls].append(x)
            surf[(p.leg.cls, p.leg.surface)].append(x)
        every = [x for xs in seg.values() for x in xs]
        self.base = statistics.median(every) if every else 1 / 4.0  # 4 m/s with no data at all
        self.cls_pace = {k: statistics.median(v) for k, v in cls.items()}
        # how much slower than the median your slow quarter is on a class: the risk of a street you
        # do not know yet (routing charges it; ETAs stay at the median)
        self.cls_risk = {k: max(1.0, statistics.quantiles(v, n=4)[2] / statistics.median(v))
                         for k, v in cls.items() if len(v) >= FACTOR_MIN}
        self.surf_pace = {k: statistics.median(v) for k, v in surf.items() if len(v) >= FACTOR_MIN}
        # unpaved against paved within a class, for classes ridden only on one surface
        rel = defaultdict(list)
        for (c, sf), xs in surf.items():
            if sf and c in self.cls_pace:
                rel[sf].extend(x / self.cls_pace[c] for x in xs)
        self.surface_factor = {k: statistics.median(v) for k, v in rel.items() if len(v) >= FACTOR_MIN}
        self.seg_pace = {k: (statistics.median(v), len(v)) for k, v in seg.items()}

        # 3. stopped time per pass, per segment and per class
        st: dict[str, list[float]] = defaultdict(list)
        cst: dict[str, list[float]] = defaultdict(list)
        for p in passes:
            st[p.segment_id].append(p.stop_s)
            cst[p.leg.cls].append(p.stop_s)
        self.base_stop = statistics.fmean(p.stop_s for p in passes) if passes else 0.0
        self.cls_stop = {k: statistics.fmean(v) for k, v in cst.items()}
        self.seg_stop = {k: (statistics.fmean(v), len(v)) for k, v in st.items()}
        self.samples = len(samples)

        # 3b. busyness: how a segment's own pace and stops change with the time of the week
        # (crowds, traffic), beyond the citywide time-of-day factors; per segment and time bucket,
        # shrunk towards "as usual" until it has a few passes there
        self.busy_pace: dict[tuple, tuple[float, int]] = {}
        self.busy_stop: dict[tuple, tuple[float, int]] = {}
        if busy and conditions:
            bp: dict[tuple, list[float]] = defaultdict(list)
            for p, pc in samples:
                key = busy_key(p.cond)
                own = self.seg_pace.get(p.segment_id)
                if key and own and own[1] >= 2:
                    bp[(p.segment_id, key)].append(pc / self.factor(p.cond, p.leg) / own[0])
            self.busy_pace = {k: (statistics.median(v), len(v)) for k, v in bp.items()}
            bs: dict[tuple, list[float]] = defaultdict(list)
            for p in passes:
                if key := busy_key(p.cond):
                    bs[(p.segment_id, key)].append(p.stop_s)
            self.busy_stop = {k: (statistics.fmean(v), len(v)) for k, v in bs.items()}

        # 4. a median pace is not a mean: one ratio over the measurable passes
        self.k = 1.0
        if calibrate:
            num = sum(p.time_s - p.stop_s for p in passes if p.leg.measurable)
            den = sum(self._moving(p.leg, p.cond) for p in passes if p.leg.measurable)
            self.k = num / den if den > 0 else 1.0

        # 5. turns: what is typically left of each pass's moving time, by the turn it was entered with, per
        # turn kind and per junction; passes entered mid-segment or after a gap are the "start" kind
        self.turn_kind: dict[str, float] = {}
        self.turn_node: dict[tuple, tuple[float, int]] = {}
        if calibrate and turns:
            kind: dict[str, list[float]] = defaultdict(list)
            node: dict[tuple, list[float]] = defaultdict(list)
            for p in passes:
                r = p.time_s - p.stop_s - self._moving(p.leg, p.cond) * self.k
                kind[p.leg.turn or "start"].append(r)
                if p.leg.node:
                    node[(p.leg.node, p.leg.turn)].append(r)
            # medians: the ETA is for a typical ride; the band covers the slow ones (D15)
            self.turn_kind = {k: statistics.median(v) for k, v in kind.items()}
            self.turn_node = {k: (statistics.median(v), len(v)) for k, v in node.items()}

    def factor(self, cond: dict, leg: Leg | None = None) -> float:
        f = 1.0
        for d in RIDE_DIMS:
            f *= self.factors[d].get(cond.get(d), 1.0)
        if leg is not None and leg.grade is not None:
            f *= self.factors["grade"].get(leg.grade, 1.0)
        return f

    def pace(self, segment_id: str, cls: str, surface: str | None = None) -> float:
        prior = self.surf_pace.get((cls, surface))
        if prior is None:
            prior = self.cls_pace.get(cls, self.base) * self.surface_factor.get(surface, 1.0)
        if segment_id in self.seg_pace:
            own, n = self.seg_pace[segment_id]
            return _shrunk(own, n, prior)
        return prior

    def busyness(self, segment_id: str, cond: dict) -> float:
        """This segment at this time of the week against its usual pace (1 = as usual)."""
        key = busy_key(cond)
        hit = self.busy_pace.get((segment_id, key)) if key else None
        return _shrunk(hit[0], hit[1], 1.0) if hit and hit[1] >= BUSY_MIN else 1.0

    def _moving(self, leg: Leg, cond: dict) -> float:
        f = self.factor(cond, leg) * self.busyness(leg.segment_id, cond) if self.conditions else 1.0
        return leg.dist_m * self.pace(leg.segment_id, leg.cls, leg.surface) * f

    def stop(self, segment_id: str, cls: str, cond: dict | None = None) -> float:
        if not self.use_stops:
            return 0.0
        prior = self.cls_stop.get(cls, self.base_stop)
        if segment_id in self.seg_stop:
            own, n = self.seg_stop[segment_id]
            prior = _shrunk(own, n, prior)
        key = busy_key(cond) if cond else None
        hit = self.busy_stop.get((segment_id, key)) if key else None
        return _shrunk(hit[0], hit[1], prior) if hit and hit[1] >= BUSY_MIN else prior

    def turn(self, leg: Leg) -> float:
        kind = self.turn_kind.get(leg.turn or "start", 0.0)
        if leg.node and (leg.node, leg.turn) in self.turn_node:
            own, n = self.turn_node[(leg.node, leg.turn)]
            return _shrunk(own, n, kind)
        return kind

    def leg_time(self, leg: Leg, cond: dict, stop_share: float = 1.0) -> tuple[float, float]:
        """(moving incl. turn, stopped) seconds of one leg. `stop_share` < 1 for a partial piece
        of a segment in a planned route (a pass's stop chance scales with how much of it you ride)."""
        moving = max(self._moving(leg, cond) * self.k + self.turn(leg), 0.0)
        limit = self.limits.get(leg.segment_id)
        if limit:  # never faster than your limit there
            moving = max(moving, leg.dist_m / (limit / 3.6))
        return moving, self.stop(leg.segment_id, leg.cls, cond) * stop_share

    def predict(self, route: list[Leg], cond: dict) -> dict:
        """Seconds for the legs in order, moving and stopped parts, and how much of the distance is
        on segments you have ridden."""
        moving = stopped = known = total = 0.0
        for leg in route:
            m, s = self.leg_time(leg, cond)
            moving += m
            stopped += s
            total += leg.dist_m
            known += leg.dist_m if leg.segment_id in self.seg_pace else 0.0
        return {"s": moving + stopped, "moving_s": moving, "stopped_s": stopped,
                "dist_m": total, "known": known / total if total else 0.0}


def _route(ride: Ride) -> list[Leg]:
    return [p.leg for p in ride.passes]


def _actual(ride: Ride) -> float:
    return sum(p.time_s for p in ride.passes)


def _err_stats(rows: list[dict], key: str) -> dict:
    errs = [r[key] - r["actual_s"] for r in rows]
    rel = [abs(e) / r["actual_s"] for e, r in zip(errs, rows)]
    return {
        "mae_s": round(statistics.fmean(abs(e) for e in errs), 1),
        "mape": round(statistics.fmean(rel), 4),
        "median_ape": round(statistics.median(rel), 4),  # robust to the odd ride with a friend
        "bias_s": round(statistics.fmean(errs), 1),  # + = predicted too long
        "within_10pct": round(sum(x <= 0.10 for x in rel) / len(rel), 3),
    }


def backtest(conn: sqlite3.Connection | None, rides: list[Ride] | None = None, elevation: Elevation | None = None,
             lims: dict[str, float] | None = None) -> dict:
    """Predict every ride from the rides before it. Returns per-ride rows, error summaries for the
    model, the model without conditions and stops, and the naive average-speed estimate, and the
    band of actual / predicted (25th-75th percentile) used with every ETA."""
    rides = rides if rides is not None else load(conn, elevation)
    rows = []
    for i, ride in enumerate(rides):
        prior = [r for r in rides[:i] if r.started_at < ride.started_at and r.passes]
        route = _route(ride)
        dist = sum(leg.dist_m for leg in route)
        actual = _actual(ride)
        if len(prior) < MIN_TRAIN_RIDES or dist < MIN_ROUTE_M or actual <= 0:
            continue
        pd = sum(p.dist_m for r in prior for p in r.passes)
        pt = sum(p.time_s for r in prior for p in r.passes)
        cond = {**ride.cond, **time_cond(ride.started_at)}
        full = Model(prior, limits=lims).predict(route, cond)
        rows.append({
            "ride_id": ride.id, "started_at": ride.started_at, "dist_m": round(dist, 1),
            "actual_s": round(actual, 1), "predicted_s": round(full["s"], 1),
            "segments_s": round(Model(prior, conditions=False, stops=False, calibrate=False).predict(route, cond)["s"], 1),
            "no_busy_s": round(Model(prior, busy=False, limits=lims).predict(route, cond)["s"], 1),
            "naive_s": round(dist / (pd / pt), 1) if pt else None,
            "known": round(full["known"], 3), "road": ride.cond.get("road"), "train_rides": len(prior),
        })
    out: dict = {"rides": rows, "count": len(rows)}
    if rows:
        out["model"] = _err_stats(rows, "predicted_s")
        out["segments"] = _err_stats(rows, "segments_s")
        out["no_busy"] = _err_stats(rows, "no_busy_s")
        out["naive"] = _err_stats([r for r in rows if r["naive_s"]], "naive_s")
        ratios = [r["actual_s"] / r["predicted_s"] for r in rows if r["predicted_s"] > 0]
        out["band"] = [round(q[0], 3), round(q[2], 3)] if len(ratios) >= 4 and (
            q := statistics.quantiles(ratios, n=4)) else None
    return out


def ride_eta(conn: sqlite3.Connection, ride_id: int, now_cond: dict | None, band: list | None,
             elevation: Elevation | None = None) -> dict | None:
    """This ride's route predicted from all your other rides: as ridden (same conditions) and,
    when given, under today's conditions. None when the ride is not matched."""
    rides = load(conn, elevation)
    ride = next((r for r in rides if r.id == ride_id), None)
    if ride is None or not ride.passes:
        return None
    model = Model([r for r in rides if r.id != ride_id], limits=limits(conn))  # this ride does not predict itself
    route = _route(ride)
    as_ridden = model.predict(route, {**ride.cond, **time_cond(ride.started_at)})

    def view(pr: dict) -> dict:
        s = pr["s"]
        return {"s": round(s, 1), "moving_s": round(pr["moving_s"], 1), "stopped_s": round(pr["stopped_s"], 1),
                "band_s": [round(s * band[0], 1), round(s * band[1], 1)] if band else None}

    out = {"dist_m": round(as_ridden["dist_m"], 1), "known": round(as_ridden["known"], 3),
           "actual_s": round(_actual(ride), 1), "as_ridden": view(as_ridden), "now": None,
           "factors": {d: {k: round(v, 3) for k, v in fs.items()} for d, fs in model.factors.items()}}
    if now_cond is not None:
        out["now"] = {**view(model.predict(route, {**now_cond, "bike": ride.cond.get("bike")})),
                      "cond": now_cond}
    return out


SLOWER = 1.15  # a segment or a time of the week this much slower than usual is worth saying
STOPS_S = 5.0  # ... and this much stopping per pass


def segment_why(model: Model, segments: list[dict]) -> dict[str, dict]:
    """Why each ridden segment is slow for you, in categories the UI can say in words:
    `slower`: your pace there against your usual on that kind of road (1.2 = 20 % slower);
    `busy`: the times of the week it is slower than its own usual (crowds, traffic);
    `stop_s`: time lost stopping per pass (lights, crossings, waiting);
    `limit_kmh`: your own speed limit there. Surface and marks come with the segment itself."""
    out = {}
    for s in segments:
        sid = s["id"]
        own = model.seg_pace.get(sid)
        prior = model.surf_pace.get((s["class"], s["surface"])) or model.cls_pace.get(s["class"])
        slower = own[0] / prior if own and prior and own[1] >= 2 else None
        busy = []
        for (seg, key), (r, n) in model.busy_pace.items():
            if seg != sid or n < BUSY_MIN:
                continue
            f = _shrunk(r, n, 1.0)
            if f >= SLOWER:
                day, per = key.split(":")
                busy.append({"day": day, "period": per, "factor": round(f, 2), "passes": n})
        stop = model.seg_stop.get(sid)
        out[sid] = {
            "slower": round(slower, 2) if slower else None,
            "busy": sorted(busy, key=lambda b: -b["factor"]),
            "stop_s": round(stop[0], 1) if stop and stop[1] >= 2 and stop[0] >= STOPS_S else None,
            "limit_kmh": model.limits.get(sid),
        }
    return out


def limits(conn: sqlite3.Connection) -> dict[str, float]:
    """Your speed limits per segment, km/h."""
    return {r[0]: r[1] for r in conn.execute("SELECT segment_id, kmh FROM segment_limits")}


def condition_factors(conn: sqlite3.Connection, elevation: Elevation | None = None) -> dict[str, dict[str, float]]:
    """The learned condition factors from all rides (e.g. how much slower icy days are)."""
    return Model(load(conn, elevation), stops=False).factors
