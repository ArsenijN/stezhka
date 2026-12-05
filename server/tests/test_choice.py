"""Route choice learned from your rides (v0.7), and the status of background work. Offline."""

from fastapi.testclient import TestClient
from synth import commute
from test_routing import _ll, _model, _seg, _Source, _street

from stezhka import api, auth, choice, routing
from stezhka.config import Config
from stezhka.db import connect


def _map():
    """A -> B straight along a 600 m footway, or round by a 1200 m quiet service street."""
    return _Source([
        _street("minor", (-100, 0), (0, 0)),
        _street("path", (0, 0), (600, 0), subclass="footway"),
        _street("service", (0, 0), (0, 300), (600, 300), (600, 0)),
        _street("tertiary", (600, 0), (700, 0)),
    ])


def test_features_of_a_street():
    assert choice.features({"class": "path", "subclass": "footway"}, "x", set()) == ("footway",)
    assert choice.features({"class": "path", "brunnel": "bridge"}, "x", set()) == ("footbridge",)
    assert choice.features({"class": "path", "brunnel": "tunnel"}, "x", set()) == ("passage",)
    assert choice.features({"class": "primary", "surface": "unpaved"}, "s", {"s"}) == ("unpaved", "main_road", "marked_bad")
    assert choice.Prefs().factor({"class": "path", "subclass": "footway"}, "x") == 1.0


def test_the_planner_learns_the_way_you_ride_instead_of_the_quickest():
    src = _map()
    foot, quiet = _seg(src, "path"), _seg(src, "service")
    stubs = [_seg(src, "minor"), _seg(src, "tertiary")]
    model = _model([(foot, 5.0), (quiet, 5.0), *[(s, 5.0) for s in stubs]])
    cond = {"period": "day"}
    a, b = _ll(-50, 0), _ll(650, 0)
    mine = {quiet.id, *(s.id for s in stubs)}
    trips = [choice.Trip(i, a, b, mine, cond) for i in range(6)]

    def plan(t, prefs):
        parts = routing.plan(src, [t.start, t.end], model, t.cond, prefs=prefs, alternatives=False)["legs"][0]["yours"]["parts"]
        return parts, [(p["segment_id"], src.g.segments[p["segment_id"]].props, p["s"]) for p in parts]

    def ridden(_t):
        return [(s.id, s.props, s.length_m / 5.0) for s in (stubs[0], quiet, stubs[1])]

    # by time alone the footway wins: half the length at the same speed
    before = plan(trips[0], choice.Prefs())[0]
    assert choice.overlap(before, mine) < 0.5
    prefs = choice.learn(trips, plan, ridden)
    assert prefs.trained_on == 6
    assert prefs.weights["footway"] > 0  # now avoided...
    after = plan(trips[0], prefs)[0]
    assert choice.overlap(after, mine) > 0.95  # ...and the plan is your way
    # the weights survive the round trip through the settings table
    again = choice.Prefs.from_dict(prefs.as_dict())
    assert again.factor(foot.props, foot.id) > 1.0
    # time-only and your way both come back from the planner
    res = routing.plan(src, [a, b], model, cond, prefs=prefs)
    assert res["yours"]["dist_m"] > res["fastest"]["dist_m"]


def test_status_and_prefs_endpoints(tmp_path):
    cfg = Config(data_dir=tmp_path, cookie_secure=False, enrich=False)
    with TestClient(api.create_app(cfg)) as c:
        auth.set_password(connect(cfg.db_path), "correct horse")
        assert c.get("/api/status").status_code == 401
        c.post("/api/login", json={"password": "correct horse"})
        st = c.get("/api/status").json()
        assert st == {"rides": 0, "last_import": None, "matching": 0, "enriching": 0, "explaining": 0, "learning": False}
        c.post("/api/rides", content=commute().gpx())
        st = c.get("/api/status").json()
        assert st["rides"] == 1 and st["last_import"] is not None
        assert st["matching"] == 0 and st["enriching"] == 0  # no basemap, enrichment off: nothing to wait for
        p = c.get("/api/route/prefs").json()
        assert p["trained_on"] == 0 and p["factors"] == {} and p["learning"] is False
