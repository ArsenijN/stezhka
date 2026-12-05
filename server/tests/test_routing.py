"""Routing A -> B (-> C) by the ETA model, on a small synthetic street map. Offline."""

import pytest

from stezhka import eta, routing
from stezhka.roads import Line, build_graph, grid, lonlat, metres_per_unit

LAT0, LON0 = 48.62, 22.29


def _g(east_m, north_m):
    x0, y0 = grid(LON0, LAT0)
    mpu = metres_per_unit(LAT0)
    return (round(x0 + east_m / mpu), round(y0 - north_m / mpu))


def _ll(east_m, north_m):
    return lonlat(*_g(east_m, north_m))


def _street(cls, *pts_m, **props):
    return Line({"class": cls, **props}, [_g(e, n) for e, n in pts_m])


class _Source:
    def __init__(self, lines):
        self.g = build_graph(lines)

    def graph(self, *_bbox):
        return self.g


def _seg(src, cls):
    return next(s for s in src.g.segments.values() if s.props["class"] == cls)


def _model(rides_on):
    """rides_on: [(segment, speed m/s)] -> a model that has seen 10 passes of each."""
    rides = []
    for i in range(10):
        r = eta.Ride(i, 1_796_000_000 + i * 86_400, {"road": "dry", "bike": None})
        for seg, v in rides_on:
            leg = eta.Leg(seg.id, seg.props["class"], None, seg.length_m, True)
            r.passes.append(eta.Pass(i, leg, seg.length_m / v, 0.0, {**r.cond, "period": "day"}))
        rides.append(r)
    return eta.Model(rides)


def _map():
    """A stub west of A, a stub east of B; A-B directly on a crowded 600 m lane, or round by a
    1200 m main road you hold speed on."""
    return _Source([
        _street("minor", (-100, 0), (0, 0)),
        _street("service", (0, 0), (600, 0)),
        _street("secondary", (0, 0), (0, 300), (600, 300), (600, 0)),
        _street("tertiary", (600, 0), (700, 0)),
    ])


def test_a_longer_road_you_hold_speed_on_beats_a_slow_short_cut():
    src = _map()
    lane, main = _seg(src, "service"), _seg(src, "secondary")
    model = _model([(lane, 2.0), (main, 7.0)])
    res = routing.plan(src, [_ll(-50, 0), _ll(650, 0)], model, {"period": "day"})
    leg = res["legs"][0]
    fast_ids = {p["segment_id"] for p in leg["fastest"]["parts"]}
    assert main.id in fast_ids and lane.id not in fast_ids
    assert leg["shortest"] is not None and lane.id in {p["segment_id"] for p in leg["shortest"]["parts"]}
    assert leg["fastest"]["s"] < leg["shortest"]["s"]
    assert leg["fastest"]["dist_m"] == pytest.approx(100 + 1200, abs=15)
    # the line starts and ends at the snapped waypoints
    assert res["snapped"][0] == pytest.approx(list(_ll(-50, 0)), abs=1e-5)
    assert leg["fastest"]["line"][0] == pytest.approx(list(_ll(-50, 0)), abs=1e-5)


def test_one_way_against_traffic_only_if_ridden_and_never_a_motorway():
    src = _Source([
        _street("minor", (-100, 0), (0, 0)),
        _street("service", (600, 0), (0, 0), oneway=1),  # one-way towards A: B -> A only
        _street("motorway", (0, 0), (0, -50), (600, -50), (600, 0)),
        _street("path", (0, 0), (0, 400), (600, 400), (600, 0)),
        _street("tertiary", (600, 0), (700, 0)),
    ])
    lane = _seg(src, "service")
    unknown = _model([(_seg(src, "path"), 4.0)])
    ids = {p["segment_id"] for p in routing.plan(src, [_ll(-50, 0), _ll(650, 0)], unknown, {})["legs"][0]["fastest"]["parts"]}
    assert lane.id not in ids and _seg(src, "motorway").id not in ids and _seg(src, "path").id in ids
    ridden = _model([(_seg(src, "path"), 4.0), (lane, 4.0)])
    ids = {p["segment_id"] for p in routing.plan(src, [_ll(-50, 0), _ll(650, 0)], ridden, {})["legs"][0]["fastest"]["parts"]}
    assert lane.id in ids


def test_more_destinations_and_errors():
    src = _map()
    model = _model([(_seg(src, "service"), 4.0), (_seg(src, "secondary"), 5.0)])
    res = routing.plan(src, [_ll(-50, 0), _ll(300, 300), _ll(650, 0)], model, {}, band=[0.9, 1.1])
    assert len(res["legs"]) == 2
    assert res["fastest"]["s"] == pytest.approx(sum(leg["fastest"]["s"] for leg in res["legs"]), abs=0.5)
    assert res["fastest"]["band_s"][0] < res["fastest"]["s"] < res["fastest"]["band_s"][1]
    with pytest.raises(routing.RouteError) as e:
        routing.plan(src, [_ll(-50, 0), _ll(300, 900)], model, {})
    assert e.value.code == "no_road_near" and e.value.index == 1
    with pytest.raises(routing.RouteError) as e:
        routing.plan(src, [_ll(0, 0), _ll(0, 40_000)], model, {})
    assert e.value.code == "too_far"


def test_turns_and_slopes_from_geometry():
    assert eta.turn_of(0, 90) == "right" and eta.turn_of(0, 270) == "left"
    assert eta.turn_of(350, 10) == "straight" and eta.turn_of(90, 265) == "back"
    assert eta.grade_bin(3.0, 100) == "up" and eta.grade_bin(-5.0, 100) == "down_steep"
    assert eta.grade_bin(0.5, 100) == "flat" and eta.grade_bin(5.0, 20) is None
    east = [[22.29, 48.62], [22.2915, 48.62]]
    assert eta.end_bearing(east, True) == pytest.approx(90, abs=0.5)
    assert eta.end_bearing(east, False) == pytest.approx(90, abs=0.5)  # arriving at the east end, heading east
