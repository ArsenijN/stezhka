"""Routes from A to B (and on to C, D...), fastest by *your* time model (v0.6.1).

The graph is the same one rides are matched on (roads.RoadSource, from the basemap tiles), built
around the waypoints. Every move costs what eta.Model says it costs you: your pace on that street
(or on streets like it), the slope, the turn into it at that junction, the stops you usually make
there, under today's conditions. So a slightly longer smooth road you hold speed on beats a short
cut through narrow broken lanes, if that is what your rides say.

The search is over (junction, segment you came in on) states, because the cost of the next segment
depends on the turn. A waypoint is snapped to the nearest routable road within SNAP_M; the route
starts and ends mid-segment there.

Rules that are not about time:
- motorways are never used;
- a one-way street is used against its direction only if you have ridden it before (a bicycle
  contraflow lane, or you know it is fine); the tiles cannot tell bicycle exceptions apart.

A street you have never ridden is charged at your slow-quarter pace for its class (eta.Model.
cls_risk), not the median: a known street with a known pace should beat an unknown one that is only
equal on paper. The times shown are the model's plain estimate, without that caution.

Alongside the fastest route the plain shortest one is computed and timed by the same model, so
the UI can show when a longer way is quicker.
"""

from __future__ import annotations

import heapq
import itertools
import math
from dataclasses import dataclass

from . import eta
from .matching import _Index
from .roads import Graph, RoadSource, Segment, grid, lonlat, metres_per_unit
from .segments import _slice

SNAP_M = 150.0  # a waypoint farther than this from any road is refused
MARGIN_M = 1500.0  # graph margin around the waypoints' box
MAX_SPAN_M = 30_000.0  # the waypoints' box diagonal: a city, not a country
MAX_POINTS = 10
MAIN_NETWORK_NODES = 200  # a connected piece this big counts as the street network
NEVER = {"motorway"}
UNKNOWN_RISK = 1.25  # a street you never rode, of a class you rarely ride: your slow quarter


class RouteError(ValueError):
    """code: no_road_near (with the waypoint index), no_route, too_far, too_many_points."""

    def __init__(self, code: str, index: int | None = None):
        super().__init__(code)
        self.code, self.index = code, index


def _metres(a: tuple[float, float], b: tuple[float, float]) -> float:
    k = math.cos(math.radians((a[1] + b[1]) / 2))
    return math.hypot((b[0] - a[0]) * k, b[1] - a[1]) * 111_320


@dataclass(slots=True)
class _Snap:
    seg: Segment
    offset: float  # metres from seg.a
    lonlat: tuple[float, float]


class _Costs:
    """Leg times from the model, with segment geometry, slopes and junction ids cached."""

    def __init__(self, model: eta.Model, cond: dict, elevation: eta.Elevation | None, by_length: bool = False,
                 cautious: bool = True, prefs=None):
        self.model, self.cond, self.elevation, self.by_length = model, cond, elevation, by_length
        self.cautious = cautious
        self.prefs = prefs  # choice.Prefs: how much you avoid or like kinds of street
        self._geom: dict[str, list] = {}
        self._elev: dict[tuple, float | None] = {}

    def geom(self, seg: Segment) -> list:
        g = self._geom.get(seg.id)
        if g is None:
            g = self._geom[seg.id] = [[round(x, 6), round(y, 6)] for x, y in (lonlat(*c) for c in seg.coords)]
        return g

    def _ele(self, pt) -> float | None:
        key = (pt[0], pt[1])
        if key not in self._elev:
            self._elev[key] = self.elevation(pt[1], pt[0]) if self.elevation else None
        return self._elev[key]

    def arrive(self, seg: Segment, forward: bool) -> float:
        g = self.geom(seg)
        return eta.end_bearing(g, False) if forward else eta.end_bearing(g[::-1], False)

    def leave(self, seg: Segment, forward: bool) -> float:
        g = self.geom(seg)
        return eta.end_bearing(g, True) if forward else eta.end_bearing(g[::-1], True)

    def allowed(self, seg: Segment, forward: bool) -> bool:
        if seg.props.get("class") in NEVER:
            return False
        ow = seg.props.get("oneway")
        against = (ow == 1 and not forward) or (ow == -1 and forward)
        return not against or seg.id in self.model.seg_pace

    def leg(self, seg: Segment, forward: bool, dist: float, turn: str | None, node: str | None) -> eta.Leg:
        rise = None
        if self.elevation and seg.length_m >= eta.GRADE_MIN_M:
            g = self.geom(seg)
            e0, e1 = self._ele(g[0]), self._ele(g[-1])
            if e0 is not None and e1 is not None:
                rise = (e1 - e0) if forward else (e0 - e1)
        full = dist >= 0.6 * seg.length_m or seg.length_m - dist <= 8.0
        return eta.Leg(seg.id, seg.props.get("class") or "unknown", seg.props.get("surface"), dist,
                       full and dist >= eta.PACE_MIN_M, turn, node, eta.grade_bin(rise, seg.length_m))

    def cost(self, leg: eta.Leg, seg: Segment) -> float:
        if self.by_length:
            return leg.dist_m
        moving, stopped = self.model.leg_time(leg, self.cond, stop_share=min(1.0, leg.dist_m / max(seg.length_m, 1.0)))
        if self.cautious and seg.id not in self.model.seg_pace:
            moving *= self.model.cls_risk.get(leg.cls, UNKNOWN_RISK)
        cost = moving + stopped
        return cost * self.prefs.factor(seg.props, seg.id) if self.prefs else cost


def _components(g: Graph) -> dict:
    """Node -> size of its connected piece of the network (a footpath cut off by the map's
    simplification is a tiny piece; a waypoint should not snap onto it)."""
    size: dict = {}
    for start in g.adj:
        if start in size:
            continue
        seen, todo = {start}, [start]
        while todo:
            n = todo.pop()
            for sid in g.adj[n]:
                m = g.other_end(g.segments[sid], n)
                if m not in seen:
                    seen.add(m)
                    todo.append(m)
        for n in seen:
            size[n] = len(seen)
    return size


def _snap(g: Graph, index: _Index, sizes: dict, lon: float, lat: float, i: int) -> _Snap:
    """The nearest routable road within SNAP_M on the main network (or the biggest piece in reach)."""
    x, y = grid(lon, lat)
    mpu = metres_per_unit(lat)
    cands = [c for c in index.candidates(x, y, SNAP_M / mpu, mpu) if c.seg.props.get("class") not in NEVER]
    if not cands:
        raise RouteError("no_road_near", i)
    main = max(sizes.values(), default=0)
    big = [c for c in cands if sizes.get(c.seg.a, 0) >= min(main, MAIN_NETWORK_NODES)]
    c = big[0] if big else max(cands, key=lambda c: sizes.get(c.seg.a, 0))
    return _Snap(c.seg, c.offset, lonlat(c.x, c.y))


def _search(g: Graph, costs: _Costs, a: _Snap, b: _Snap) -> list[tuple[Segment, bool, float, float, eta.Leg]]:
    """Cheapest path from snap a to snap b: [(segment, forward, from_off, to_off, leg)]."""
    tie = itertools.count()
    best: dict = {}
    prev: dict = {}
    heap: list = []

    def push(state, cost, back, piece):
        if cost < best.get(state, math.inf):
            best[state] = cost
            prev[state] = (back, piece)
            heapq.heappush(heap, (cost, next(tie), state))

    # same segment: straight along it
    if a.seg.id == b.seg.id:
        fwd = b.offset >= a.offset
        if costs.allowed(a.seg, fwd):
            d = abs(b.offset - a.offset)
            leg = costs.leg(a.seg, fwd, d, None, None)
            push(("T",), costs.cost(leg, a.seg), None, (a.seg, fwd, a.offset, b.offset, leg))
    # leave the start both ways along its segment
    for fwd, node, d in ((True, a.seg.b, a.seg.length_m - a.offset), (False, a.seg.a, a.offset)):
        if costs.allowed(a.seg, fwd):
            leg = costs.leg(a.seg, fwd, d, None, None)
            push((node, a.seg.id, fwd), costs.cost(leg, a.seg), None, (a.seg, fwd, a.offset, a.seg.length_m if fwd else 0.0, leg))

    while heap:
        cost, _, state = heapq.heappop(heap)
        if cost > best.get(state, math.inf):
            continue
        if state == ("T",):
            break
        node, in_id, in_fwd = state
        seg_in = g.segments[in_id]
        arrive = costs.arrive(seg_in, in_fwd)
        key = eta.node_key(*lonlat(*node))
        for sid in g.adj.get(node, ()):
            seg = g.segments[sid]
            for fwd in ((True,) if seg.a == node and seg.b != node else (False,) if seg.b == node and seg.a != node else (True, False)):
                if not costs.allowed(seg, fwd):
                    continue
                turn = eta.turn_of(arrive, costs.leave(seg, fwd))
                if turn == "back" and len(g.adj.get(node, ())) > 1:
                    continue  # a planned route never turns back, except out of a dead end
                if sid == b.seg.id:  # into the target's segment: stop at the target
                    off_from = 0.0 if fwd else seg.length_m
                    d = abs(b.offset - off_from)
                    leg = costs.leg(seg, fwd, d, turn, key)
                    push(("T",), cost + costs.cost(leg, seg), state, (seg, fwd, off_from, b.offset, leg))
                leg = costs.leg(seg, fwd, seg.length_m, turn, key)
                push((seg.b if fwd else seg.a, sid, fwd), cost + costs.cost(leg, seg), state,
                     (seg, fwd, 0.0 if fwd else seg.length_m, seg.length_m if fwd else 0.0, leg))
    if ("T",) not in prev:
        raise RouteError("no_route")
    out = []
    state = ("T",)
    while state is not None:
        back, piece = prev[state]
        out.append(piece)
        state = back
    return out[::-1]


def _describe(pieces, costs: _Costs, model: eta.Model, cond: dict) -> dict:
    legs = [p[4] for p in pieces]
    pr = model.predict(legs, cond)
    # predict() charges whole-segment stops; a partial first/last piece gets its share, as in the search
    stopped = sum(model.leg_time(leg, cond, stop_share=min(1.0, leg.dist_m / max(seg.length_m, 1.0)))[1]
                  for (seg, *_), leg in zip(pieces, legs))
    line: list = []
    parts = []
    for seg, fwd, a, b, leg in pieces:
        g = costs.geom(seg)
        piece = _slice(g, seg.length_m, a, b) if len(g) > 1 else g
        if not fwd:
            piece = piece[::-1]
        if line and piece and line[-1] == piece[0]:
            piece = piece[1:]
        line.extend(piece)
        sec = sum(model.leg_time(leg, cond, stop_share=min(1.0, leg.dist_m / max(seg.length_m, 1.0))))
        parts.append({"segment_id": seg.id, "known": seg.id in model.seg_pace, "dist_m": round(leg.dist_m, 1),
                      "s": round(sec, 1),
                      "geom": _slice(g, seg.length_m, a, b) if len(g) > 1 else g})
    s = pr["moving_s"] + stopped
    return {"s": round(s, 1), "moving_s": round(pr["moving_s"], 1), "stopped_s": round(stopped, 1),
            "dist_m": round(pr["dist_m"], 1), "known": round(pr["known"], 3), "line": line, "parts": parts}


def plan(source: RoadSource, waypoints: list[tuple[float, float]], model: eta.Model, cond: dict,
         elevation: eta.Elevation | None = None, band: list | None = None, prefs=None,
         alternatives: bool = True) -> dict:
    """waypoints: (lon, lat), at least two. Returns per leg (A->B, B->C...) "yours" (with the learned
    route preferences, choice.Prefs; None without them), "fastest" (by time alone) and the shortest
    way timed by the same model, and the totals. `alternatives=False`: only the main route."""
    if not 2 <= len(waypoints) <= MAX_POINTS:
        raise RouteError("too_many_points")
    lons = [p[0] for p in waypoints]
    lats = [p[1] for p in waypoints]
    if _metres((min(lons), min(lats)), (max(lons), max(lats))) > MAX_SPAN_M:
        raise RouteError("too_far")
    mid = (min(lats) + max(lats)) / 2
    dlat = MARGIN_M / 111_320
    dlon = dlat / math.cos(math.radians(mid))
    g = source.graph(min(lons) - dlon, min(lats) - dlat, max(lons) + dlon, max(lats) + dlat)
    index = _Index(g)
    sizes = _components(g)
    snaps = [_snap(g, index, sizes, lon, lat, i) for i, (lon, lat) in enumerate(waypoints)]
    fast = _Costs(model, cond, elevation)
    mine = _Costs(model, cond, elevation, prefs=prefs) if prefs else None
    short = _Costs(model, cond, elevation, by_length=True)
    legs = []
    for a, b in zip(snaps, snaps[1:]):
        y = _describe(_search(g, mine, a, b), fast, model, cond) if mine else None
        f = _describe(_search(g, fast, a, b), fast, model, cond) if alternatives or not mine else None
        s = _describe(_search(g, short, a, b), fast, model, cond) if alternatives else None
        main = y or f
        legs.append({"yours": y, "fastest": f,
                     "shortest": s if s and s["dist_m"] < main["dist_m"] - 1 else None})

    def total(key):
        if any(leg[key] is None for leg in legs) and key != "shortest":
            return None
        vals = [leg[key] or leg["yours"] or leg["fastest"] for leg in legs]
        sec = sum(v["s"] for v in vals)
        dist = sum(v["dist_m"] for v in vals)
        return {"s": round(sec, 1), "dist_m": round(dist, 1),
                "known": round(sum(v["known"] * v["dist_m"] for v in vals) / dist, 3) if dist else 0.0,
                "band_s": [round(sec * band[0], 1), round(sec * band[1], 1)] if band else None}

    return {"legs": legs, "yours": total("yours"), "fastest": total("fastest"), "shortest": total("shortest"),
            "snapped": [list(s.lonlat) for s in snaps], "cond": cond}
