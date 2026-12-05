"""ETA model (v0.6), backtest, the current road state, and the endpoints. Offline."""

import pytest
from fastapi.testclient import TestClient
from synth import commute

from stezhka import api, auth, eta, weather
from stezhka.config import Config
from stezhka.db import connect
from stezhka.ingest import import_bytes

DAY = 86_400
T0 = 1_796_000_000  # an afternoon (local time does not matter: every ride is in the same period)


def _ride(i, speed, road="dry", light_s=0.0, start=None):
    """Home -> A (300 m street with a light) -> B (500 m path); a ride per day."""
    t = start if start is not None else T0 + i * DAY
    ride = eta.Ride(i, t, {"road": road, "bike": None})
    for sid, cls, d, stop in (("A", "secondary", 300.0, light_s), ("B", "path", 500.0, 0.0)):
        moving = d / speed
        ride.passes.append(eta.Pass(i, eta.Leg(sid, cls, None, d, True), moving + stop, stop, {**ride.cond, "period": "day"}))
        t += moving + stop
    return ride


def test_model_learns_pace_stops_and_how_much_slower_ice_is():
    rides = [_ride(i, 5.0, light_s=30.0 if i % 2 else 0.0) for i in range(10)]
    rides += [_ride(10 + i, 4.0, road="icy") for i in range(5)]  # ice: 20 % slower
    m = eta.Model(rides)
    assert m.factors["road"]["icy"] == pytest.approx(1.25, rel=0.02)  # pace ratio 5/4
    assert m.pace("A", "secondary") == pytest.approx(1 / 5.0, rel=0.02)  # normalised: dry pace
    assert m.stop("A", "secondary") == pytest.approx(10.0)  # 150 s of lights over 15 passes
    dry = m.predict(eta._route(rides[0]), {"road": "dry", "period": "day"})
    icy = m.predict(eta._route(rides[0]), {"road": "icy", "period": "day"})
    assert icy["moving_s"] == pytest.approx(dry["moving_s"] * 1.25, rel=0.02)
    assert dry["known"] == 1.0
    # a segment never ridden takes its class pace; an unknown class the overall one
    assert m.pace("C", "path") == m.cls_pace["path"]
    assert m.pace("D", "motorway") == m.base


def test_backtest_predicts_from_the_past_only_and_beats_the_naive_guess():
    # a slow route with a long light and a fast one without: the average speed fits neither
    rides = []
    for i in range(16):
        r = _ride(i, 5.0)
        if i % 2:
            r = eta.Ride(i, T0 + i * DAY, {"road": "dry", "bike": None})
            r.passes = [eta.Pass(i, eta.Leg("S", "residential", None, 600.0, True), 600 / 3.0 + 60, 60.0,
                                 {"road": "dry", "bike": None, "period": "day"})]
        rides.append(r)
    bt = eta.backtest(None, rides)
    assert bt["count"] == 16 - eta.MIN_TRAIN_RIDES
    assert all(row["train_rides"] < 16 for row in bt["rides"])
    assert bt["model"]["mae_s"] < 1.0 < bt["naive"]["mae_s"]
    assert bt["band"] == [pytest.approx(1.0, abs=0.01), pytest.approx(1.0, abs=0.01)]


def _db_with_ride(tmp_path):
    conn = connect(tmp_path / "db.sqlite3")
    import_bytes(conn, tmp_path / "raw", commute().gpx(), "c.gpx")
    return conn


def _hours(at, temp, precip=0.0, snow=0.0):
    first = int(at // 3600 * 3600) - 49 * 3600
    return [{"t": float(first + k * 3600), "temperature_c": temp, "humidity_pct": 80.0, "precipitation_mm": precip,
             "rain_mm": precip, "snowfall_cm": snow, "weather_code": 3, "wind_speed_mps": 2.0, "wind_dir_deg": 0.0,
             "wind_gust_mps": 4.0} for k in range(52)]


def test_road_state_now_is_cached_and_survives_a_dead_weather_service(tmp_path):
    conn = _db_with_ride(tmp_path)
    weather._now_cache.clear()
    calls = []

    def fetch(lat, lon):
        calls.append((lat, lon))
        return _hours(T0, -1.0, snow=0.2)

    w = weather.now(conn, fetch=fetch, at=T0)
    assert w["road_state"] == "icy" and w["freezing"] and w["snow_48h_cm"] > 0
    assert calls == [weather.cell(*calls[0])]  # only the coarse cell is sent
    assert weather.now(conn, fetch=fetch, at=T0 + 60) == w and len(calls) == 1
    weather._now_cache.clear()

    def down(lat, lon):
        raise OSError("offline")

    assert weather.now(conn, fetch=down, at=T0) is None


def test_eta_endpoints(tmp_path):
    cfg = Config(data_dir=tmp_path, cookie_secure=False, enrich=False)
    with TestClient(api.create_app(cfg)) as c:
        auth.set_password(connect(cfg.db_path), "correct horse")
        c.post("/api/login", json={"password": "correct horse"})
        rid = c.post("/api/rides", content=commute().gpx()).json()["id"]
        assert c.get("/api/conditions").json()["weather"] is None  # enrichment off: no weather calls
        bt = c.get("/api/eta/backtest").json()
        assert bt["count"] == 0 and "road" in bt["factors"]
        assert c.get(f"/api/rides/{rid}/eta").json() is None  # no basemap: not matched
        assert c.get("/api/rides/999/eta").status_code == 404
        r = c.post("/api/route", json={"points": [[22.29, 48.62], [22.30, 48.63]]})
        assert r.status_code == 409 and r.json()["error"] == "no_basemap"
        assert c.post("/api/route", json={"points": [[22.29, 48.62]]}).status_code == 422  # one point is no route


def _bridge_rides():
    """A footbridge: 4 m/s on weekday mornings, crowded (2 m/s) on weekend evenings."""
    rides = []
    for i in range(12):
        busy = i % 3 == 0
        cond = {"road": "dry", "bike": None, "period": "evening" if busy else "morning",
                "day": "weekend" if busy else "weekday"}
        r = eta.Ride(i, T0 + i * DAY, {"road": "dry", "bike": None})
        v = 2.0 if busy else 4.0
        r.passes.append(eta.Pass(i, eta.Leg("F", "path", None, 200.0, True), 200 / v, 0.0, cond))
        for q in ("Q", "Q2", "Q3", "Q4"):  # the rest of town: the same at any time
            r.passes.append(eta.Pass(i, eta.Leg(q, "minor", None, 400.0, True), 100.0, 0.0, cond))
        rides.append(r)
    return rides


def test_busyness_is_per_segment_and_time_of_week_and_limits_cap_speed():
    m = eta.Model(_bridge_rides())
    weekend = {"period": "evening", "day": "weekend"}
    weekday = {"period": "morning", "day": "weekday"}
    assert m.busyness("F", weekend) > 1.3 and m.busyness("F", weekday) == pytest.approx(1.0, abs=0.05)
    leg = eta.Leg("F", "path", None, 200.0, True)
    assert m.leg_time(leg, weekend)[0] > 1.3 * m.leg_time(leg, weekday)[0]
    why = eta.segment_why(m, [{"id": "F", "class": "path", "surface": None}, {"id": "Q", "class": "minor", "surface": None}])
    assert [(b["day"], b["period"]) for b in why["F"]["busy"]] == [("weekend", "evening")]
    assert why["Q"]["busy"] == []
    # your limit: 5 km/h on the bridge, whatever your pace there
    capped = eta.Model(_bridge_rides(), limits={"F": 5.0})
    assert capped.leg_time(leg, weekday)[0] == pytest.approx(200 / (5 / 3.6))
    assert eta.segment_why(capped, [{"id": "F", "class": "path", "surface": None}])["F"]["limit_kmh"] == 5.0


def test_speed_limit_endpoint(tmp_path):
    cfg = Config(data_dir=tmp_path, cookie_secure=False, enrich=False)
    with TestClient(api.create_app(cfg)) as c:
        conn = connect(cfg.db_path)
        auth.set_password(conn, "correct horse")
        c.post("/api/login", json={"password": "correct horse"})
        conn.execute("INSERT INTO road_segments(id, class, length_m, geom) VALUES ('seg1', 'path', 80, '[[22.29,48.62],[22.291,48.62]]')")
        assert c.put("/api/roads/seg1/limit", json={"kmh": 5}).json() == {"segment_id": "seg1", "kmh": 5}
        assert eta.limits(conn) == {"seg1": 5.0}
        assert c.put("/api/roads/seg1/limit", json={"kmh": 0.2}).status_code == 422
        assert c.put("/api/roads/nope/limit", json={"kmh": 5}).status_code == 404
        c.put("/api/roads/seg1/limit", json={"kmh": None})
        assert eta.limits(conn) == {}
