# Stezhka

*стежка: a footpath, a trail.*

Self-hosted ride statistics for cyclists: record rides on your phone, keep them on your own
server, see where you are fast or slow, learn per-road-segment speeds, predict ETA, and plan routes by your own time on each street.

Status: **v0.7.0** - import (OpenTracks, Open GPX Tracker, any GPX), stop detection, self-hosted
map, terrain elevation, weather, bikes, ride comparison, two phones on one trip, how a ride felt
with marked spots, trash with undo, GPX export, and *My roads*: every ride matched to the road
network with typical and best speed per segment, each ride compared with your usual pace, all
marks on the roads, why you stopped or braked sharply (traffic lights, crossings, junctions…) and
what each junction costs you per pass; an **ETA** for a ridden route from your own speeds, stops and
the road state (dry, wet, icy), checked against your past rides; and **routes** from A to B (and on
to C, D…) that are fastest *for you*, next to the shortest way, ready to open in OsmAnd or Organic
Maps, with your live position on the map; how busy each street is for you by time of the week,
your own speed limits, and routes that learn which way *you* would take. Done and next:
[ROADMAP.md](ROADMAP.md).
Why things are built this way: [docs/decisions.md](docs/decisions.md).

## Layout

```
server/   Python package `stezhka` (FastAPI + SQLite): import, processing, API, CLI
web/      static UI (plain ES modules + vendored MapLibre GL, no build step)
deploy/   systemd unit + environment example
docs/     design notes and decisions
```

## Development

Once:

```sh
python3 -m venv ~/.venvs/stezhka            # outside the repo: exFAT/NTFS (fuseblk) drives break venv symlinks
~/.venvs/stezhka/bin/pip install -e 'server[dev]'
cd server && ~/.venvs/stezhka/bin/pytest
```

Running a local server (from the repo root; `data/` is gitignored):

```sh
export STEZHKA_DATA_DIR=$PWD/data/dev STEZHKA_COOKIE_SECURE=0   # plain http on localhost
export STEZHKA_ENRICH=0                     # optional: no elevation/weather downloads
~/.venvs/stezhka/bin/stezhka set-password   # once per data dir (12+ characters)
~/.venvs/stezhka/bin/stezhka basemap        # once: the map and the road network for *My roads*
~/.venvs/stezhka/bin/stezhka import ~/Downloads/*.gpx   # or upload in the UI / unzip an export
~/.venvs/stezhka/bin/stezhka serve          # http://127.0.0.1:8470 (STEZHKA_PORT to change)
```

The web UI is served straight from `web/`, so a browser reload picks up front-end edits; Python
changes need a restart of `serve`. On start the server updates the database schema, reprocesses
rides made by an older algorithm and matches rides to the roads in the background. To work on
your real rides, use *Settings → Export → Download all rides (.zip)* from the server and import the zip's GPX
files. All settings are listed in `server/src/stezhka/config.py`.

## Versions and releases

[SemVer](https://semver.org) `0.y.z`: `y` for each roadmap milestone, `z` for fixes and smaller
additions. The version lives in `server/pyproject.toml` and `server/src/stezhka/__init__.py`
(shown on hover over the source-code link); each release is an annotated tag `vX.Y.Z`. What each version
brought: [ROADMAP.md](ROADMAP.md).

## Recording

Use [OpenTracks](https://opentracksapp.com/) (F-Droid). In its settings enable automatic GPX
export to a folder, and sync that folder to the server with Syncthing (server side: a
*Receive Only* folder). Point `STEZHKA_INBOX` at it; new rides are imported within a minute.
Stezhka never moves or deletes files in the inbox.

On Xiaomi/Poco (HyperOS/MIUI): Battery → *No restrictions* for OpenTracks, enable Autostart, and
lock it in Recents, or the system will kill recording with the screen off.

## Background map

The map is self-hosted: `stezhka basemap` cuts your region out of the weekly
[OpenFreeMap](https://openfreemap.org) planet build (HTTP range reads, no 90 GB download) and fetches
the OFM styles (light *positron*, *dark*), sprites and fonts into `$STEZHKA_DATA_DIR/basemap/`.
Zakarpattia at zoom 0–14 is about 130 MB of tiles + ~100 MB of fonts and takes ~20 s.

```sh
stezhka basemap --dry-run                       # what would be downloaded
stezhka basemap                                 # default bbox: Zakarpattia + border margin
stezhka basemap --bbox 21.9,47.7,25.5,49.2      # W,S,E,N - grow it when rides go further
```

Re-run it now and then to pick up OSM edits. Without a local extract the map shows a plain
background; set `STEZHKA_BASEMAP_REMOTE=1` to fall back to `tiles.openfreemap.org` instead (off by
default; when off, the Content-Security-Policy does not even allow it).

## Elevation and weather

After import, rides are enriched in the background (CLI: inline after `stezhka import`, or
`stezhka enrich [--all]`):

* **Elevation** from the Copernicus GLO-30 terrain model (AWS Open Data). Tiles of ~45 MB are
  downloaded on first use into `$STEZHKA_DATA_DIR/dem/`. It is a surface model: in forests it reads
  treetop height. On bridges and through tunnels the height is drawn straight between the two ends.
* **Weather** from [Open-Meteo](https://open-meteo.com): temperature, wind (with the head/tailwind
  component along your track), rain during and before the ride, a road-wetness estimate, and the
  road state: **icy** when it froze after rain or snow while the ride stayed cold. For "this
  route now" and "puddles are probably ice", the server also asks for the last two days and today,
  at most every 30 minutes while you use the map. Only a ~10 km grid cell and the date leave the
  server, never the track.

* **Traffic lights, crossings, stop / give-way signs and level crossings** from OpenStreetMap via
  the [Overpass API](https://overpass-api.de), to explain stops. Asked per 0.1° cell (~11 × 7 km)
  around your rides, refreshed monthly; the request names the cell, never a track.

`STEZHKA_ENRICH=0` disables all three, and with them every outbound request except `stezhka basemap`.

## Deployment

```sh
cp deploy/deploy.env.sample deploy/deploy.env   # once: SSH host, port, key (gitignored)
./deploy/deploy.sh                              # tests -> rsync -> sudo install.sh on the server
```

`deploy/install.sh` is idempotent: it creates the `stezhka` system user, `/srv/stezhka/{app,venv,data}`,
`/etc/stezhka.env` (once, from `deploy/stezhka.env.example`), the systemd unit and the
`stezhka-admin` wrapper, then restarts the service and checks it answers. Afterwards, on the server:

```sh
sudo stezhka-admin set-password
sudo stezhka-admin basemap        # ~230 MB map download, ~20 s
```

Getting rides in automatically: [docs/syncthing.md](docs/syncthing.md) (Android) and
[docs/ios-shortcut.md](docs/ios-shortcut.md) (iPhone). Backups: [docs/backup.md](docs/backup.md).

Stezhka binds to `127.0.0.1:8470` behind your HTTPS reverse proxy (subdomain or path prefix both
work; the UI uses relative URLs). Back up with `sudo stezhka-admin backup <file>` plus a copy of
`/srv/stezhka/data/raw/` (the basemap and DEM tiles can always be re-downloaded).

The reverse proxy must:
* forward the `Range` request header and pass `206 Partial Content` responses through unchanged
  (the map reads `/basemap/region.pmtiles` in byte ranges);
* not compress `/basemap/` responses (tiles are already gzipped; compressing a 206 breaks it);
* forward the `Cookie` header (login) and `X-Forwarded-Proto`.

Time of day in the road statistics (morning / day / evening / night) uses the server's local time.
If the machine runs on UTC, add `TZ=Europe/Kyiv` (your zone) to `/etc/stezhka.env`.

## AI disclosure

Large parts of this project were written with an AI coding assistant (Claude, by Anthropic) under
the maintainer's direction. Design decisions are recorded in [docs/decisions.md](docs/decisions.md);
all code is reviewed, tested, and owned by the maintainer.

## License

Copyright (C) 2026 Arsenii Nochevnyi (ArsenijN)

Stezhka is free software: you can redistribute it and/or modify it under the terms of the
[GNU Affero General Public License](LICENSE) as published by the Free Software Foundation, either
version 3 of the License, or (at your option) any later version. If you run a modified version as a
network service, you must offer its users the corresponding source code.

Bundled third-party code keeps its own license: MapLibre GL JS and PMTiles (BSD-3-Clause, see
`web/vendor/*/LICENSE.txt`). Map data © OpenStreetMap contributors (ODbL), tiles by OpenFreeMap /
OpenMapTiles, elevation © Copernicus DEM, weather by Open-Meteo (CC BY 4.0).
