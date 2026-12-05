"""ETA: how long a route takes *you*, learned from your own matched rides (v0.6).

A route is a list of road segments with the distance covered on each. Its time is

    Σ  dist · pace(segment) · f(road state) · f(time of day) · f(bike)   +   Σ stop(segment)

- pace: your typical moving time per metre on the segment (median over passes, with stopped time
  taken out), pulled towards the median of its road class while it has few passes. Segments you
  have never ridden take the class median, or the overall one.
- f(...): condition factors learned across all segments: how much slower than its own usual a
  pass is when the road is icy, in the evening, on the other bike. A factor needs FACTOR_MIN
  passes; until then it is 1. Paces are normalised by them, so a segment ridden only on ice does
  not make dry days look slow.
- stop: the time you lose stopping on that segment per pass (lights, crossings, give-way), shrunk
  towards the class mean in the same way.
- Breaks (shop, waiting for a friend) are not riding time: they are taken out of both the training
  passes and the times compared in the backtest.

The backtest replays history: each ride is predicted from only the rides before it and compared
with what it really took, next to the naive "distance / your average speed". Its spread of
actual / predicted is the confidence band shown with every ETA.
"""

from __future__ import annotations

import sqlite3
import statistics
from collections import defaultdict
from dataclasses import dataclass, field

from .segments import FULL_PASS, FULL_PASS_MISSING_M, period

FACTOR_MIN = 8  # passes in a condition group before its factor counts
SHRINK = 2.0  # pseudo-passes pulling a little-ridden segment towards its class
PACE_MIN_M = 25.0  # passes shorter than this are too coarse to give a pace on their own
MIN_PACE, MAX_PACE = 1 / 16.0, 1 / 1.0  # s/m: 1 .. 16 m/s while moving; outside is a bad match
MIN_TRAIN_RIDES = 5  # the backtest starts once this many rides came before
MIN_ROUTE_M = 300.0  # shorter matched rides say nothing about an ETA
DIMS = ("road", "period", "bike")
INTERRUPTS = ("break", "pause")  # not riding time


@dataclass(slots=True)
class Pass:
    ride_id: int
    segment_id: str
    cls: str
    dist_m: float
    time_s: float  # exit - enter, breaks taken out
    stop_s: float  # stopped inside the pass
    full: bool
    cond: dict


@dataclass(slots=True)
class Ride:
    id: int
    started_at: float
    cond: dict
    passes: list[Pass] = field(default_factory=list)


def _overlap(a0: float, a1: float, spans: list[tuple[float, float]]) -> float:
    return sum(max(0.0, min(a1, b1) - max(a0, b0)) for b0, b1 in spans)


def load(conn: sqlite3.Connection) -> list[Ride]:
    """Main recordings of non-trashed rides with their matched passes, oldest first."""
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
    for p in conn.execute(
        "SELECT rs.ride_id, rs.segment_id, rs.enter_t, rs.exit_t, rs.dist_m, s.length_m, s.class"
        " FROM ride_segments rs JOIN road_segments s ON s.id = rs.segment_id ORDER BY rs.ride_id, rs.seq"
    ):
        ride = rides.get(p["ride_id"])
        if ride is None:
            continue
        a, b = p["enter_t"], p["exit_t"]
        brk = _overlap(a, b, breaks[ride.id])
        full = p["dist_m"] >= FULL_PASS * p["length_m"] or p["length_m"] - p["dist_m"] <= FULL_PASS_MISSING_M
        ride.passes.append(Pass(
            ride.id, p["segment_id"], p["class"] or "unknown", p["dist_m"], max(0.0, b - a - brk),
            _overlap(a, b, stops[ride.id]), full, {**ride.cond, "period": period(a)},
        ))
    return list(rides.values())


def _measurable(p: Pass) -> bool:
    """By geometry only (also used for routes being predicted): long enough to give a pace."""
    return p.full and p.dist_m >= PACE_MIN_M


def _pace(p: Pass) -> float | None:
    """Moving seconds per metre of a pass, when the pass is good enough to measure one."""
    if not _measurable(p):
        return None
    pace = (p.time_s - p.stop_s) / p.dist_m
    return pace if MIN_PACE <= pace <= MAX_PACE else None


def _shrunk(own: float, n: int, prior: float) -> float:
    return (own * n + prior * SHRINK) / (n + SHRINK)


class Model:
    def __init__(self, rides: list[Ride], conditions: bool = True, stops: bool = True, calibrate: bool = True):
        passes = [p for r in rides for p in r.passes]
        samples = [(p, pc) for p in passes if (pc := _pace(p)) is not None]
        self.conditions, self.use_stops = conditions, stops

        # 1. condition factors: a pass's pace against its segment's median, grouped by condition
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
                        if p.cond.get(d) is not None:
                            groups[p.cond[d]].append(x)
                    for k, xs in groups.items():
                        if len(xs) >= FACTOR_MIN:
                            self.factors[d][k] = statistics.median(xs) / overall

        # 2. paces normalised by those factors, per segment and per class
        seg: dict[str, list[float]] = defaultdict(list)
        cls: dict[str, list[float]] = defaultdict(list)
        for p, pc in samples:
            x = pc / self.factor(p.cond)
            seg[p.segment_id].append(x)
            cls[p.cls].append(x)
        every = [x for xs in seg.values() for x in xs]
        self.base = statistics.median(every) if every else 1 / 4.0  # 4 m/s with no data at all
        self.cls_pace = {k: statistics.median(v) for k, v in cls.items()}
        self.seg_pace = {k: (statistics.median(v), len(v)) for k, v in seg.items()}

        # 3. stopped time per pass, per segment and per class
        st: dict[str, list[float]] = defaultdict(list)
        cst: dict[str, list[float]] = defaultdict(list)
        for p in passes:
            st[p.segment_id].append(p.stop_s)
            cst[p.cls].append(p.stop_s)
        self.base_stop = statistics.fmean(p.stop_s for p in passes) if passes else 0.0
        self.cls_stop = {k: statistics.fmean(v) for k, v in cst.items()}
        self.seg_stop = {k: (statistics.fmean(v), len(v)) for k, v in st.items()}
        self.samples = len(samples)

        # 4. pieces: a median pace is not a mean, and short or partial pieces (into a junction, round
        # a turn, the first metres from a standstill) are slower than the segment's pace; one ratio
        # each of actual to modelled moving time, learned over all training passes
        self.piece = {True: 1.0, False: 1.0}
        if calibrate:
            num: dict[bool, float] = defaultdict(float)
            den: dict[bool, float] = defaultdict(float)
            for p in passes:
                full = _measurable(p)
                num[full] += p.time_s - p.stop_s
                den[full] += p.dist_m * self.pace(p.segment_id, p.cls) * (self.factor(p.cond) if conditions else 1.0)
            self.piece = {k: num[k] / den[k] if den[k] > 0 else 1.0 for k in (True, False)}

    def factor(self, cond: dict) -> float:
        f = 1.0
        for d in DIMS:
            f *= self.factors[d].get(cond.get(d), 1.0)
        return f

    def pace(self, segment_id: str, cls: str) -> float:
        prior = self.cls_pace.get(cls, self.base)
        if segment_id in self.seg_pace:
            own, n = self.seg_pace[segment_id]
            return _shrunk(own, n, prior)
        return prior

    def stop(self, segment_id: str, cls: str) -> float:
        if not self.use_stops:
            return 0.0
        prior = self.cls_stop.get(cls, self.base_stop)
        if segment_id in self.seg_stop:
            own, n = self.seg_stop[segment_id]
            return _shrunk(own, n, prior)
        return prior

    def predict(self, route: list[tuple[str, str, float, bool]], cond: dict) -> dict:
        """route: (segment_id, class, metres, measurable piece) in order. Returns seconds, moving and stopped parts,
        and how much of the distance is on segments you have ridden."""
        f = self.factor(cond) if self.conditions else 1.0
        moving = stopped = known = total = 0.0
        for sid, cls, d, full in route:
            moving += d * self.pace(sid, cls) * f * self.piece[full]
            stopped += self.stop(sid, cls)
            total += d
            known += d if sid in self.seg_pace else 0.0
        return {"s": moving + stopped, "moving_s": moving, "stopped_s": stopped,
                "dist_m": total, "known": known / total if total else 0.0}


def _route(ride: Ride) -> list[tuple[str, str, float, bool]]:
    return [(p.segment_id, p.cls, p.dist_m, _measurable(p))
            for p in ride.passes]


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


def backtest(conn: sqlite3.Connection, rides: list[Ride] | None = None) -> dict:
    """Predict every ride from the rides before it. Returns per-ride rows, error summaries for the
    model, the model without conditions and stops, and the naive average-speed estimate, and the
    band of actual / predicted (25th-75th percentile) used with every ETA."""
    rides = rides if rides is not None else load(conn)
    rows = []
    for i, ride in enumerate(rides):
        prior = [r for r in rides[:i] if r.started_at < ride.started_at and r.passes]
        route = _route(ride)
        dist = sum(r[2] for r in route)
        actual = _actual(ride)
        if len(prior) < MIN_TRAIN_RIDES or dist < MIN_ROUTE_M or actual <= 0:
            continue
        pd = sum(p.dist_m for r in prior for p in r.passes)
        pt = sum(p.time_s for r in prior for p in r.passes)
        cond = {**ride.cond, "period": period(ride.started_at)}
        full = Model(prior).predict(route, cond)
        rows.append({
            "ride_id": ride.id, "started_at": ride.started_at, "dist_m": round(dist, 1),
            "actual_s": round(actual, 1), "predicted_s": round(full["s"], 1),
            "segments_s": round(Model(prior, conditions=False, stops=False, calibrate=False).predict(route, cond)["s"], 1),
            "naive_s": round(dist / (pd / pt), 1) if pt else None,
            "known": round(full["known"], 3), "road": ride.cond.get("road"), "train_rides": len(prior),
        })
    out: dict = {"rides": rows, "count": len(rows)}
    if rows:
        out["model"] = _err_stats(rows, "predicted_s")
        out["segments"] = _err_stats(rows, "segments_s")
        out["naive"] = _err_stats([r for r in rows if r["naive_s"]], "naive_s")
        ratios = [r["actual_s"] / r["predicted_s"] for r in rows if r["predicted_s"] > 0]
        out["band"] = [round(q[0], 3), round(q[2], 3)] if len(ratios) >= 4 and (
            q := statistics.quantiles(ratios, n=4)) else None
    return out


def ride_eta(conn: sqlite3.Connection, ride_id: int, now_cond: dict | None, band: list | None) -> dict | None:
    """This ride's route predicted from all your other rides: as ridden (same conditions) and,
    when given, under today's conditions. None when the ride is not matched."""
    rides = load(conn)
    ride = next((r for r in rides if r.id == ride_id), None)
    if ride is None or not ride.passes:
        return None
    model = Model([r for r in rides if r.id != ride_id])
    route = _route(ride)
    as_ridden = model.predict(route, {**ride.cond, "period": period(ride.started_at)})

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


def condition_factors(conn: sqlite3.Connection) -> dict[str, dict[str, float]]:
    """The learned condition factors from all rides (e.g. how much slower icy days are)."""
    return Model(load(conn), stops=False).factors
