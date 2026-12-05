# Stezhka roadmap

What is done, what comes next, and what is known to be wrong. The *why* behind each choice lives in
[docs/decisions.md](docs/decisions.md); the original brainstorm in [docs/notes.md](docs/notes.md).
Versions follow SemVer `0.y.z`: each milestone below bumps `y`; fixes and smaller additions bump
`z`. Every release is an annotated git tag `vX.Y.Z`.

## Done

- **v0.1** GPX import (OpenTracks, Open GPX Tracker, any GPX 1.0/1.1), cleaning, stop/break/pause
  detection, web UI: ride list, speed-coloured map, elevation + speed profile, key-based i18n (en, uk).
- **v0.2** Self-hosted basemap: Zakarpattia extract of the OpenFreeMap planet, light + dark styles.
- **v0.3** DEM elevation (Copernicus GLO-30), weather per ride (Open-Meteo Historical Forecast,
  validated against METAR rain reports), background enrichment, AGPL-3.0.
- Deployment: `deploy/deploy.sh` → idempotent `install.sh`, `stezhka-admin`, login brute-force
  protection, live at `stezhka.arseniusgen.dev` behind `server_https.py`.
- **v0.4** Managing rides: bikes (settings dialog, per-ride bike, list filter), edit name/notes,
  delete with tombstone (the inbox never re-imports a deleted ride; an explicit upload restores it),
  change password in the UI, compare overlay of a second ride (nearest in time listed first),
  click the profile to pin a point and centre the map on it,
  source-code link for every user (AGPL §13, `STEZHKA_SOURCE_URL`), CI running the tests on GitHub.

- **v0.4.1** Upload keys + iOS share-sheet Shortcut, Syncthing inbox setup, nightly backup and
  monthly map refresh timers.
- Phone layout: rides drawer, compact stats with an expand toggle, tap the track to pin a point,
  finger scrubbing on the profile.
- Trash: deleting is one tap with **Undo**; *Settings → Recently deleted* restores or erases;
  erased automatically after 30 days.
- **v0.4.3** Two phones on one trip are linked into one ride automatically (≥ 60 % time overlap and
  ≤ 60 m median distance; the denser recording is main), with one-tap compare, *Make main* and
  *Split off*. Totals (week / month / all, last 14 days), counting each trip once.
- **v0.4.4** How a ride felt: 👍 / 😐 / 👎 (tap again = not rated) with reason chips (problems and
  good things), and any number of marked stretches or spots per ride, each with chips and a note,
  drawn on the map and the profile. Stored by time + position so v0.5 can attach them to road
  segments; routing (v0.7) will weigh them, puddles together with the ride's wetness.


## v0.5 - roads and segments

Done in **v0.5.0**: road network from the basemap tiles (D11), HMM map matching of every ride in
the background (`stezhka match` by hand), ridden segments with passes, typical (median) and best
speed; *My roads* map layer (colour = typical speed, width = how often).

Since then:
- v0.5.1: sidewalks reachable without a mapped link, impossible speeds rejected, standing fixes
  ignored, duplicate exports of one recording trashed automatically. Sidewalks stay separate.
- v0.5.2: going into a side path and back out no longer counts as riding it (it doubled the
  distance: "84 m path at 36 km/h"); routes between fixes limited to 1.5x the straight line + 30 m;
  short pieces at junctions get a speed measured over the ride around them.
- v0.5.3: GPS-dropout cleaning (settling after gaps, acceleration gate); original GPX download and
  zip export. v0.5.4: the main recording of a trip is the better-quality one (coverage, GPS jumps);
  the preferred app only breaks ties - iOS throttled Open GPX Tracker on some rides.
- v0.5.5: a phone started mid-ride is linked but never main (quality measured over the whole trip);
  the logo clears the ride and shows only *My roads*.
- v0.5.6: marks of every ride placed on the matched road segments and shown on *My roads* (red =
  problems, green = good things, blue = notes); tap one for the reasons, note and ride; the road
  popup counts the marks on it. Rides not matched yet show the mark on the recorded track.
- v0.5.7: *vs usual* - each matched piece of a ride against the segment's median speed on the
  other rides (needs 2+ passes there): map toggle (orange = slower, blue = faster), tap for both
  speeds and the seconds gained or lost, and the total in the stats ("42 s faster than usual on
  3.1 km"). A red-light wait counts as time lost on that piece: that is where the time went.
- v0.5.8: why you stopped: traffic lights, railway / pedestrian crossings, stop signs (OSM via
  Overpass, per area cell), barriers and bus stops (basemap), junctions (road network), else
  "unknown"; shown per stop and summed per ride. **Sharp slowdowns** (braking and riding on; only
  from the phone's own Doppler speed, so OpenTracks, not Open GPX Tracker) get reasons too.
  Elevation across bridges and tunnels is the line between their ends instead of the DEM's dip.
  A map drag released over the profile no longer pins a point.
- v0.5.9: **junction costs** - every place where rides stop (the traffic light, crossing or
  junction that explains it, or a cluster of unexplained stops), with stops per pass, average wait
  and time lost per pass, as dots on *My roads* (bigger and redder = costs more). **Your own
  reason** for a stop or slowdown (pedestrians, a car, a cyclist, surface, a puddle, waiting,
  other), kept by time like marks. iPhone rides **borrow sharp slowdowns** from the trip's
  OpenTracks recording. Road popup: middle half of the speeds with the sample count, typical speed
  by wetness / time of day / bike where two groups have data. **Compare chip** on the map; stats,
  profile and map ease in when a ride is picked (off with reduced motion).

v0.5 is complete. Small follow-ups when data asks for them: the wetness split appears once enough
rides of a segment have weather on both dry and wet days; bikes once rides are assigned to bikes.

## v0.6 - ETA

Done:
- v0.6.0: **ETA for a ridden route** (ride stats, "This route"): segment time from your own pace
  on it, plus the stops you typically make there, plus the slowdown of short pieces and turns, times
  learned factors for road state, time of day and bike; as ridden and under today's conditions,
  with a band from the backtest. **Backtest** on the overview: each past ride guessed only from the
  rides before it. On 60 rides (260 km, Nov-Dec 2026): typically 11 % off, within 10 % on 47 % of
  rides; "distance / average speed" is 14 % off and within 10 % on 33 %.
  **Road state** dry / wet / **icy** (frost after rain or snow): road splits, *vs usual* says how
  much of a slow ride the ice explains, and in frost your puddle marks show as ice. New mark tag
  and stop reason: ice.
- v0.6.1: **Routes** (map, "Route"): tap A, then B; "Add destination" for A → B → C...; drag the
  pins; "From my location". Fastest by your time model under today's conditions, the shortest way
  as a grey ghost when it differs, time per leg. Solid where you have ridden, dashed where the time
  is a guess. Streets you have never ridden are charged your slow-quarter pace for their class
  while choosing, so a route does not flee your known streets for ones that are only fast on paper.
  **Turn costs per junction** (left / right / straight / from a standstill) replace the single
  short-piece factor; **slope** from the DEM and **surface** as model factors for streets you have
  not ridden. Backtest now: typically 8 % off, within 10 % on 62 % of rides.
- v0.6.2: **Where am I**: the map's location button shows your position as a dot that follows you
  (it stays in the browser, never sent). **Open a planned route in a navigation app**: the phone's
  share sheet with a GPX file (OsmAnd: "Follow track"; Organic Maps imports it as a track), or a
  plain GPX download.
- v0.6.3: **Busyness by time of the week**, like "popular times" but from your own rides: each
  street's pace and stops per weekday / weekend x morning / day / evening / night, against its
  own usual, shrunk to "as usual" until it has a few passes there; plus citywide weekday / weekend
  factors (weekends are 4 % faster for you). Footways are 30-47 % slower on weekend evenings.
  Backtest: 7.7 % typical error (8.4 % without), within 10 % on 62 % of rides (58 %). Routes use it
  (planned "now"). **Why it is slow**, in the road popup: slower than roads like it, busy at which
  times, time lost stopping. **Your speed limit** per street (e.g. a footbridge at 5 km/h): routes
  and ETAs keep to it.

Next in v0.6:
- Alternatives beyond fastest / shortest (e.g. "the smooth way" from your marks): see v0.7.
- Slope and surface factors are learned but still close to 1 on 260 flat-ish km; they need rides
  that use the same street both ways, and more unpaved riding.

The plan:

The question is not "which way is shortest" but "which way is fastest *for me, today*". A short
cut through narrow household streets, steep downhills and broken surface can lose to a slightly
longer smooth road that lets you hold speed (the taxi-navigation failure in Uzhhorod: a
generic router picks the short way no local takes). So the time model is built from what you
actually ride, not from road class defaults:

- Segment time = length / *your* sustained speed on it (median of matched passes), plus the time
  you typically lose there to stops and slowdowns (signals, crossings, give-way junctions).
- **Junction and turn costs** learned from the data: time lost entering, crossing or turning at a
  node, so a route with many interruptions is penalised even if every piece is short.
- **Conditions**: speeds split by road wetness (dirt paths and broken asphalt slow down a lot after
  rain, good asphalt barely), by time of day (traffic, pedestrians), and by bike.
- Unknown segments: estimated from OSM tags (surface, smoothness, class, crossings) + DEM slope,
  calibrated on the segments you do know; low confidence until ridden.
- ETA for a picked or drawn route with a confidence band from sample counts.
- **Backtesting**: predict each past ride from the data before it, compare with the real time, and
  report the error. This is how we know the model beats "shortest path".

## v0.7 - routing and exploration

- v0.7.0: **Your way, learned from your rides** (the "predictability machine"). Route cost is
  time x exp(w . features of the street): pedestrian zone, footway, passage, footbridge, unpaved,
  main road, your bad marks, plus a weight per street. The weights come from your purposeful trips
  (destination at least 1 km away, at most 2.2x the straight line) by a structured perceptron:
  wherever the planner picks another way than the one you rode, it moves the weights so your way
  wins. Checked on trips it had not seen (trained on the first 60 %): the planned way shares a
  median 67 % of its distance with the way you rode, against 30 % by time alone. The route panel
  shows "Your way" with the time-only fastest and the shortest way as grey alternatives, and
  what it learned in plain words ("avoids main roads (+127 %); prefers footways (-28 %)").
  Relearned in the background, in its own low-priority process, after new rides or marks.
  **Upload status**: per-file upload progress, then a chip in the top bar that says what the
  server is still doing (matching, weather, explaining stops, learning) and refreshes the views
  when done; rides that arrive by Syncthing show up within a minute.
- Next for the learned way: features the tiles do not have (one rideable side of a street, like
  Shvabs'ka), time of day for crowded places, and "explore" vs "the way I know".
- **Address search** for route points, offline: street names and house numbers are in the
  basemap tiles (OpenMapTiles `transportation_name`, `housenumber`), so a search never leaves the
  server. Plus "places you often start or end" (home, uni) as one-tap points, named by you.
- Live "on the way": position on the planned route with time left (needs the phone screen on;
  the own Android app could do it in the background).

- Routing on the own graph with the v0.6 time model (fastest / shortest: done in v0.6.1); "explore level" 0-3 adds a bonus for unknown
  segments, so the map grows, but never sends you somewhere awful when level 0 ("I'm late").
- Alternatives: fastest, short, and "the smooth way" side by side with ETAs, so a slightly longer
  but faster road is visible as such.
- Weather-aware: the same trip can route differently after rain (avoid paths that turn to mud).
- Discovery loops: "about N minutes, as many new streets as possible" (orienteering heuristic).
- Puddle / bad-spot layer as a routing penalty.

## Recording

- Recommended now: iPhone + Open GPX Tracker (1 s fixes, low noise, keeps the small swerves
  around obstacles). Poco + OpenTracks works on the bar holder; avoid pockets (measured: ~4.5 s
  late, ~14 m off).
- OpenTracks minimum distance between records: **5 m** rather than 10 m. Measured on paired rides,
  10 m made Poco tracks 3-7 % shorter (corners cut). The worry about jitter clusters at stops does
  not apply here: Stezhka adds no distance while stationary. Accuracy filter 20-25 m is fine (Poco
  reported 2-3 m typical, 8 m worst on our rides).
- Getting rides onto the server: [docs/syncthing.md](docs/syncthing.md) (Android: Syncthing-Fork;
  iPhone: browser upload or Synctrain/Möbius Sync).
- iPhone in one tap: upload keys (Settings) + share-sheet Shortcut, [docs/ios-shortcut.md](docs/ios-shortcut.md).
- Own Android app only for what recorders cannot do: one-tap annotations (puddle, bad surface,
  "on sidewalk"), live ETA, and **Health Connect** heart rate and steps (Galaxy Fit3 via Samsung
  Health), merged into the ride by timestamp: effort on the profile (e.g. the climb to uni), steps
  to tell riding from pushing the bike. First: a Kotlin prototype that dumps heart-rate samples for a
  time window to JSON, to check density with and without a Fit3 cycling workout. Prototype battery
  survival on the Poco C65 first.

## Operations

- Syncthing inbox: `deploy/setup-inbox.sh` + [docs/syncthing.md](docs/syncthing.md); the watcher
  ignores Syncthing's own `.stfolder` / `.stversions`.
- Nightly backup to cold storage: `stezhka-backup.timer`, see [docs/backup.md](docs/backup.md)
  (needs `STEZHKA_BACKUP_DIR` + the SMB mount).
- Monthly basemap refresh: `stezhka-basemap.timer`.
- Translations through Weblate once the repository is public.
- F-Droid packaging once there is an Android app.

## Known issues

- GLO-30 is a surface model: forests read treetop height (+10..25 m). Candidate: FABDEM.
- Phone in a jacket pocket: fixes ~4.5 s late and ~14 m off (measured 2026-11-18); stops can land
  ~20 m from where they happened. Map matching will absorb most of it.
- Wetness ignores drying by sun/wind/temperature.
- Basemap line widths are in screen pixels (not metres), so roads are not drawn at their real
  width; zoom is capped at 19. Sidewalks/paths are drawn as dashed lines (OFM styles hide them).
- Rides imported before v0.3.x on the server show weather source `forecast`; same data as
  `historical_forecast`, label only.
- Routes: where a footpath in the simplified tiles stops a few metres short of a street, and the
  direct way is a one-way you have not ridden, a route can loop round a block to reach the path
  (seen once: 127 m for a 12 m gap). Bicycle exceptions to one-way streets are not in the tiles.
