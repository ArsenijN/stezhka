# Design decisions

Short records of what was decided and why. Original brainstorm: [notes.md](notes.md).

## D1. Record with OpenTracks + Syncthing first; own Android app later, maybe never
OpenTracks is open source, records GPX with Doppler speed and accuracy, and auto-exports finished
tracks to a folder. Syncthing moves that folder to the server without any cloud. That means no
app code, no upload auth, and no sync code in phase 1. Our own app becomes worth it only for
one-tap annotations (puddle, sidewalk) and on-device ETA. The HTTP upload endpoint already exists
for that day.

## D2. One road graph of our own instead of Valhalla
The core feature is a **custom cost per road segment** (own median speed, weather adjustment,
exploration bonus for unridden segments). Valhalla/GraphHopper are built around their own costing
models, and feeding them per-edge user weights is awkward. Plan:

* cut an OSM extract (Geofabrik Ukraine → `osmium extract` by bbox, starting with Zakarpattia),
* build our own graph with stable segment ids, **including** `highway=path|track|footway|bridleway`
  unless `bicycle=no` (forest and park dirt paths are part of the point of this project),
  keeping `surface`, `tracktype`, `smoothness`, `mtb:scale`, `incline` as features,
* match tracks to it with an HMM map matcher (Newson & Krumm 2009; `leuvenmapmatching`),
* route with Dijkstra/A* where the cost is predicted time × exploration factor.

Matching, stats and routing then share segment ids. An oblast-sized graph fits easily in RAM on
the 8 GB server. Regions are added as rides go further (Mukachevo, Antalovetska Polyana...).
Fallback if our own matcher is poor: Valhalla Meili for matching only.

## D3. SQLite, not PostgreSQL/PostGIS
One user, hundreds of rides, ~1M points: SQLite handles that trivially. It's a single file, there
are no upgrades to babysit, and online backup is built in. Spatial work happens in Python (shapely
+ STRtree) on the graph. Revisit only if a real query becomes slow.
**Never put the live DB on SMB.** SQLite locking over network shares corrupts data. The SMB
"cold storage" is for backups: nightly `stezhka backup` snapshot + `rsync` of `raw/`.

## D4. Raw is truth, everything else is derived
Original GPX bytes are stored once by SHA-256 (`data/raw/ab/abcd….gpx`); re-imports are no-ops.
Points, stops and summaries carry `processing_version`; `stezhka reprocess` rebuilds them after
algorithm changes without losing user edits (bike, notes).

## D5. Stop detection works on intervals, not points
OpenTracks may log nothing while stationary, so a red light can be one 40 s gap between two fixes.
A gap counts as stationary when displacement/time < 1 m/s. Stops shorter than 5 s or drifting more
than 20 m (pushing the bike up a path) are moving time. Over 3 min = *break*; recorder segment
boundary = *pause*. Why a stop happened (signal, crossing, junction) comes later from nearby OSM
nodes; if nothing is there, the reason stays unknown.

## D6. Elevation: Copernicus GLO-30 DEM (phone GPS only as fallback)
GLO-30 is cleaner than SRTM around valleys and towns. Tiles (1°×1°, ~45 MB, ~6 for Zakarpattia) are
downloaded on first use from AWS Open Data; only the 1024² blocks a ride touches are decoded, in pure
numpy (the TIFF floating-point predictor is 5 lines), so no GDAL or imagecodecs. Bilinear sampling,
then a 30 m along-track moving average, then ascent with 2 m hysteresis. Verified: Runa summit
reads 1477 m (official 1479 m).
Known limits, both from GLO-30 being a *surface* model:
* forests and built-up areas read canopy/roof height (+10..25 m). Matters for forest paths.
  Candidate fix: FABDEM (bare-earth Copernicus; CC BY-NC-SA, fine for personal use).
* water is flattened, so a bridge shows a dip to river level. Fix after map matching: interpolate
  elevation linearly across OSM `bridge=*` / `tunnel=*` ways.

## D7. Web: FastAPI + plain ES modules + vendored MapLibre, no build step
Nothing to rebuild when Node tooling changes. MapLibre and pmtiles.js are vendored
(`web/vendor/*`, see each VERSION) so the UI loads no third-party scripts.
Strict CSP, HttpOnly SameSite=Strict session cookie, scrypt password, server-side sessions.

## D7a. Basemap: regional extract of the OpenFreeMap planet, served by Stezhka
OFM publishes its planet as a single PMTiles file in immutable dated folders. `stezhka basemap`
reads only the directories and tiles inside a bbox via merged HTTP range requests (Python, using
the `pmtiles` library's format code; no extra binary on the server) and writes a clustered regional
PMTiles file. Identical tiles are deduplicated by exact source offset, not by hash. Styles are OFM's
own (positron for light, dark for dark mode), rewritten to point at local tiles, sprites, and fonts;
the low-zoom raster relief layer is dropped (327 MB for zooms 0-6 is not worth it).
Considered and rejected: Planetiler/tilemaker builds (need hundreds of MB of ocean/Natural Earth
inputs and diverge from OFM styles), Protomaps basemap (different schema, so not OFM styles).
Remote OFM is an opt-in fallback (`STEZHKA_BASEMAP_REMOTE=1`); when it is off, the CSP blocks it.
`/basemap/` requires login (a 60 s session cache avoids a DB hit per range request) and is never
gzip-encoded, because compressing 206 responses breaks range reads.

## D8. i18n: keys, never English-as-key
`t('stats.distance')` with i18next JSON v4 locale files (`web/locales/*.json`): nested keys,
CLDR plurals (`_one/_few/_many/_other`; Ukrainian needs all of them), `{{var}}` interpolation.
The format is supported natively by Weblate (Hosted Weblate is free for libre projects, the usual
route for F-Droid apps). The server never sends UI text, only error codes (`errors.<code>`).
`server/tests/test_i18n.py` fails on non-literal keys, missing/unused keys, undeclared dynamic
prefixes, and translation variables that English does not have.

## D9. Weather: Open-Meteo, coarse cell, cached
Requests carry only a ~10 km cell (lat/lon rounded to 0.1°) and whole UTC days, never the track;
hourly data is cached per cell (`weather_hourly`), so a day of commutes costs one request.
Source: Open-Meteo's **Historical Forecast API** (high-resolution models, available immediately,
kept from 2022 on); ERA5 reanalysis only for older dates. Evaluated against METAR rain reports at
Nyiregyhaza (LHNY, ~80 km away, Oct 1 - Nov 13 2026, 87 rain hours): rain hours detected 74.7 % vs
75.9 %, false alarms 32.3 % vs 35.9 %, CSI 0.55 vs 0.53 - equivalent, so the earlier plan to replace
recent data with the archive after 5 days was dropped (it bought nothing). Uzhhorod's own airport
station (UKLU) publishes no reports while the airspace is closed.
Per ride (`ride_weather`): mean temperature/humidity, vector-mean wind, gusts, **headwind component
along the track** (moving time-weighted; + = against the rider; note 10 m wind is stronger than at
rider height), rain during and 12 h before, and a wetness heuristic
(Σ precipitation × weight, weight 1 up to 3 h before start, falling linearly to 0 at 12 h;
dry < 0.2 ≤ damp < 1 ≤ wet < 4 ≤ soaked mm). Wetness ignores temperature/sun drying for now.

## D10. Enrichment runs after import, never inside it
Import must work offline and fast. A background worker in the server (woken by uploads and the
inbox) enriches pending rides; the CLI does it inline after `import`. Each enrichment has a version
(`dem_version`, `weather_version`) so algorithm changes re-run it. Failures are stored in
`enrich_error` and retried after an hour; reprocessing a ride resets its enrichment.
`STEZHKA_ENRICH=0` turns all of this (and every outbound request it makes) off.

## D11. Road network from the basemap tiles, built on demand
The planned Geofabrik/osmium extract was replaced by the self-hosted basemap's z14 vector tiles
(OpenMapTiles `transportation` layer): no second download (Ukraine's extract is > 1 GB), no new
external service, offline, refreshed with the map. The tiles keep every road and path at full
detail with class, subclass (footway, cycleway…), paved/unpaved, bridge/tunnel and names
(`transportation_name`). Missing: OSM ids and detailed tags (`smoothness`, `tracktype`,
`mtb:scale`, `incline`, `bicycle=*`); if routing needs them, a per-area Overpass fetch can add them
to the stored segments later.
Graph: lines clipped to each tile's own square (neighbours meet on the border, where nodes are
merged), split into segments at shared vertices and line ends. Measured: 27 % of street ends lie on
the other street's line without a shared vertex (tile simplification), so ends are snapped onto
lines within ~1.5 m. Result around Uzhhorod: 98 % of nodes in one connected network. Segment id =
hash of class + geometry: stable while the map does not change there; a basemap refresh re-matches
every ride.
Matching: HMM after Newson & Krumm (σ 10 m, β 10 m, candidates within 35 m, a fix every ~8 m),
routes between candidates by bounded Dijkstra; the full route is reconstructed, so short segments
between fixes count too.
v0.5.1 fixes from real rides: (1) a **sideways switch** of up to 25 m between ways the map does not
link (road <-> its sidewalk, linked only at a few crossings) - without it a ride that began on the
road stayed there for a whole street although every fix was closer to the sidewalk (prospekt
Svobody: fixes 4 m from the footway, 8 m from the road; the user rides the sidewalk there);
(2) routes that would need > 16 m/s between two fixes are rejected (a detour through the network
had produced "133 km/h" on a 36 m yard lane); (3) fixes while standing are not matched (tangles
near home). Sidewalks stay separate segments in the statistics: the user's sidewalk riding has more
slowdowns (pedestrians, puddles) than the road, so merging them would blur both.
Two-phone agreement on identical segments: 90 % and 78 %; 52 % on the pair with the chest-pocket
phone that lags ~14 m (it sits between road and sidewalk; it is not the main recording).
Marks on roads (v0.5.6) are placed when *My roads* is requested, not stored per segment: a mark
keeps its time range, and the ride's passes say which segments and offsets that time covered. So
marks follow every re-match and basemap refresh with no migration, and a mark made before its ride
was matched simply lands later. Placed on the road line, not the raw track: marks from several
rides on one street overlap instead of fanning out with GPS noise.

## D12. Stop reasons: nearest explaining feature, never a guess
A stop or sharp slowdown gets the first reason, in a fixed order, that has a feature within its
radius: traffic signals 30 m (the node sits at the junction centre, the stop line 10-20 m before),
level crossing 25 m, pedestrian crossing 15 m, stop / give-way sign 20 m, barrier 12 m, junction
12 m, bus stop 20 m; otherwise "unknown". Signals, crossings and signs are not in the basemap tiles
(checked: the `poi` layer has gates, bollards and bus stops, nothing for crossings), so they come
from Overpass per 0.1° cell, cached in `osm_nodes`, refetched monthly - the same privacy level as
the weather grid cell. Junctions come from the road graph (3+ segments meet). Reasons are computed
after matching (the graph is open then) and again whenever new OSM data arrives.
Sharp slowdowns: drop of 8+ km/h from 12+ km/h at 0.8+ m/s² within 2-5 s. Calibrated on real rides:
the stored speed is median-smoothed, so decelerations read lower than the brakes' peak (max seen
1.1 m/s²); this is about the top 1 % of 3 s windows, ~1 per ride. Only with the phone's Doppler
speed: speed derived from positions is a ±5 s chord and hides braking. Braking that ends in a stop
is the stop's story and is not listed twice.

## D13. Junction costs, own reasons, borrowed slowdowns
A *place* is the feature that explained a stop (signal, crossing, junction...) or, for unexplained
stops, a 20 m cluster of them. Its cost = time stopped there / passes through it (the track inside
the feature's radius; back after 30 s = another pass). Per pass, not per stop: a light you catch
green 3 times out of 4 costs a quarter of its wait, which is what a route should expect (v0.6).
Measured on 260 km / 67 trips: 203 places, stopped on 12 % of passes at places passed 5+ times.
The rider's reasons are stored per trip by time (`stop_labels`), like marks, because stops are
rebuilt on every reprocessing; they move with the main recording. A recording without Doppler
speed (Open GPX Tracker) borrows the sharp slowdowns of the trip's OpenTracks recording, placed by
time; one that touches its own stop is that stop and is dropped.

## D14. ETA: own paces, stops per pass, conditions as factors, judged by backtest
Time of a route = Σ dist × pace(segment) × piece factor × condition factors + Σ stop(segment).
Pace is the median moving time per metre over measurable passes (full, ≥ 25 m), shrunk towards
the road-class median with 2 pseudo-passes; stop is the mean stopped seconds per pass (lights you
catch green count as 0), shrunk the same way. Conditions (road state, time of day, bike) are
factors learned across all segments from each pass against its segment's median, used once a group
has 8 passes, and paces are normalised by them, so a street ridden only on ice does not make it
look slow on dry days. Breaks and recorder pauses are not riding time, in training or in the check.

Why the piece factor: on the first backtest the model was 76 s short per ride. Long passes were
only 3.5 % off (a median pace is not a mean) but short and partial pieces (into a junction, round a
turn, starting from a stop) took 33 % longer than their segment's pace. One ratio each, learned on
the training rides, removed the bias (now +10 s) - a stand-in for real turn costs.

Judged only by the backtest (each ride guessed from the rides before it): the median error and the
share within 10 % matter more than the mean, which a single slow ride with a friend dominates. The
25th-75th percentile of actual / predicted is the band shown with every ETA.

Road state "icy": some hour ≤ 0 °C from 12 h before the start to the end, the ride itself ≤ 3 °C
on average, and ≥ 0.5 mm of precipitation or any snow in the 48 h before. Puddles outlast the 12 h
wetness window, hence the longer lookback. A heuristic like wetness: no road sensors. Marked puddles
show as ice whenever it froze in the last 12 h and is still ≤ 3 °C, whatever the rain total.

## D15. Routing: your time, cautious on the unknown, turns per junction, medians
Routes are searched over (junction, segment you came in on), because the next segment's cost
depends on the turn, and cost what eta.Model says: pace x factors x k + turn(junction, kind) +
stops per pass (a partial first or last piece pays its share). Rules that are not time: never a
motorway; a one-way street against its direction only if you have ridden it (the tiles cannot tell
bicycle contraflow apart); never turning back except out of a dead end. Waypoints snap to the
nearest road on the main connected network (simplified tiles leave tiny cut-off footpaths).

Unknown streets cost your slow-quarter pace for their class while choosing. Without that, the first
real-data test took a route on 7 % known streets: your commute streets carry their real, slower
paces and real stops, so every unknown street looked better. With it, planned routes overlap the
streets you actually rode twice as much (median 32 % vs 16 %). Overlap stays low for a reason the
planner should not "fix": your regular trip is 1.8x the straight line (4.3 km for 2.4 km), chosen
for something other than time. Choosing *that* way belongs to v0.7 (preferences from marks).

Turn costs and the median: learned as the residual moving time of each pass by the turn it was
entered with, per junction and turn kind (shrunk to the kind). Mean residuals gave the lowest mean
error (MAE 102 s) but medians the better typical ride (median error 7.8 % vs 10.5 %, within 10 %
on 62 % vs 48 % of rides) at a bias of -29 s: the ETA is for a usual ride, the band covers the
slow ones. Slopes: DEM height at segment ends (>= 40 m), five grade bins as a factor; surface as
class-and-surface medians for unknown streets. Both learn little yet on this data.

## D16. Busyness from your own rides; your limits are rules, not data
Like "popular times", but nothing leaves the server and nobody else's phone is counted: each
segment's pace and stop time per time-of-week bucket (weekday / weekend x 4 periods), as a ratio
to its own usual after the citywide factors, shrunk towards 1 with SHRINK pseudo-passes and used
from 2 passes. With little data a street is "as usual", so the planner falls back to plain time.
Kept per segment, not per area: a footway and the road next to it differ in crowds.
"Why slow" is said in categories the data can separate: slower than roads like it (consistently:
surface, layout), busy at certain times (crowds, traffic), stops (lights, crossings), your limit.
A speed limit is a rule you set, not a measurement: it caps the moving pace in ETAs and routes
(a footbridge at walking pace however fast you once crossed it at night).

## D17. Route choice: learned weights on features, judged on unseen trips
Time explains most of a route but not the choice between two ways of about the same time: the
planner's shortcut through a pedestrian square, a passage and a footbridge is as quick on paper as
the cycle path you take. So the cost of a street is its time x exp(sum of feature weights + its own
weight), and the weights are learned from your trips with a structured perceptron: plan with the
current weights; where the plan is not your way, raise what the plan used more and lower what your
way used, by time share. Features are kept to what the basemap knows plus your marks, so each one
can be shown in plain words; per-street weights catch the rest (a street with one rideable side).
Bounded (a kind of street counts at most ~2.7x or 0.6x its time): a preference, never a ban, so an
unusual trip still gets a route. Judged like the ETA on trips it has not seen: median overlap with
the way you rode 67 % vs 30 % by time alone. Training is minutes of pure Python, so it runs in a
separate low-priority process, never in a server thread (in a thread it doubled route planning time).

## Roadmap
Moved to [ROADMAP.md](../ROADMAP.md).
