# Health Analyzer – Open Source Multi-Source Health, Sleep & GPS Dashboard

A local-first, privacy-friendly, multilingual (i18n: English and Norwegian) open-source dashboard for aggregating, prioritizing, and visualizing training, sleep, body metrics, and 3D GPS routes from **Garmin Connect Personal API**, **Garmin Alpha**, **Oura Ring (OAuth 2.0)**, **Withings (OAuth 2.0)**, **Strava (OAuth 2.0)**, **Intervals.icu**, and `.GPX` / `.FIT` / `.TCX` / `.KML` / `.KMZ` files.

Licensed under the [MIT License](LICENSE).

https://github.com/user-attachments/assets/502b2d87-e55d-4f36-bdb1-598fb48b29c0

---

## Features

- **Multi-Source Sync (OAuth 2.0 & API):**
  - **Garmin Connect Personal API:** Activities (including raw `.FIT` downloads), sleep, HRV, Body Battery, resting HR, stress, steps, SpO2, weight, body fat %, muscle mass, BMI, VO2 max, and **blood pressure** (fetched when the account exposes the blood-pressure endpoint, and skipped silently on `403`/`404`).
  - **Oura Ring (OAuth 2.0 / API v2):** Sleep stages, sleep score, nightly HRV, **Readiness**, **skin temperature deviation**, **Resilience**, **Cardiovascular Age**, tags, and workouts.
  - **Withings (OAuth 2.0):** Weight, body fat %, and systolic/diastolic **blood pressure**.
  - **Strava (OAuth 2.0) & Intervals.icu (API key):** Activities with GPS/HR/power streams and daily wellness metrics (including **blood pressure** from Intervals.icu).
  - **Daily Blood Pressure Aggregation & Validation:** Multiple valid blood pressure readings on the same day are averaged. Readings with invalid dates or out-of-range/non-numeric values (fixed bounds: systolic `50–300` mmHg, diastolic `20–200` mmHg, `diastolic < systolic`, finite numeric values only) are discarded without aborting the rest of the health sync. For Garmin daily summaries, every reported value (including the high and low readings) must be within the bounds. Other Intervals.icu wellness values that are not finite numbers within SQLite's 64-bit integer range are stored as empty instead of failing the sync.
  - **Garmin Alpha & Universal File Import (`.GPX`, `.FIT`, `.TCX`, `.KML`, `.KMZ`):** Multi-track 3D visualization for handler + multiple dog collars and waypoints, Garmin Explore `.KMZ`/`.KML` timestamp & speed extraction, folder scanning (`alpha_imports` with optional re-import), and files from Polar, Suunto, and Coros.
- **Training Log & Column Sorting:**
  - Filter by device category (`All`, `Fitness Watch`, `Alpha & handheld`, `Other`), search activities/devices, toggle overlapping duplicates, and sort across all columns (name, date, device, distance, duration, ascent, speed/pace). Optional custom dog-collar track names can be configured via `ALPHA_DOG_NAMES`.
- **Source Priorities & Overlapping Workouts:**
  - Configure source priority per category (*Sleep*, *Recovery/HRV/Temp*, *Weight & Blood Pressure*, *Steps & Stress*, *Workouts & GPS*) without overwriting raw source data. Activity timestamps are stored in UTC so concurrent workouts across timezones are matched reliably (existing records from earlier versions are migrated automatically on startup, including file imports).
  - Concurrent workouts recorded across multiple devices are automatically detected; lower-priority duplicates are hidden from aggregate totals and can be inspected, promoted, or **merged** (for example combining Garmin Alpha dog tracks with a watch activity).
- **3D Topographic Route Analysis & Replay:**
  - **MapLibre GL JS** with 3D terrain (`raster-dem`), **Kartverket Topo / Hiking / Grayscale**, **Carto Voyager** (lightweight overview map), **OpenTopoMap**, and **Satellite (World Imagery / Hybrid)**.
  - Elevation correction via **Kartverket Høydedata API** (Norway) and **OpenTopoData** (global), plus optional GPS noise filtering (off-piste) or OSM snapping (Valhalla).
  - WebGL-rendered colored waypoint markers (`Start`, `Finish`, `Named waypoints`, `Dog / Stand / Bark`, `Track points`) with hover popups and an interactive legend.
  - Tilt (`0°–80°`), rotation (`-180°` to `+180°`), quick *Side view* (`72°`), directional *Follow camera* with terrain-obstacle avoidance, timeline scrub slider (active when paused or playing), and `0.5x–8x` replay speed.
  - **Parallel Multi-Track Replay & Track Comparison:** Replay handler + multiple dogs (or overlaid activities/planned routes) simultaneously with automatic zoom adaptation keeping all active units inside the viewport. Overlay a reference track (e.g. a laid-out training track) to compute cross-track deviation metrics (% within configurable corridor, avg/max deviation, deviation coloring & chart), and adjust per-track time offsets visually by dragging a track's live marker on the map or using the offset slider (showing signed differences like `+26s` / `-19s` relative to the reference).
    - **Offset sign convention:** An offset indicates how many seconds a track's own clock is ahead of the reference track at the same playback instant (`-26s` means the track started 26 seconds after the reference).
    - **Automatic sync:** Tracks are automatically synchronized by UTC start time when both tracks have recorded timestamps and their start times are within 6 hours; otherwise the base offset defaults to `0s` and the offset is prefixed with `≈` (with a tooltip explaining why).
    - **Estimated timelines:** Tracks without recorded timestamps—such as saved planned routes or timestamp-less KML files—receive an estimated timeline computed from cumulative distance at a fixed pace of `1.4 m/s`.
    - **Deviation target:** Cross-track deviation KPIs, map deviation coloring, and *Jump to max* apply to the track currently selected in the comparison list (when it is not the reference), or to the primary track otherwise; the profile chart deviation curve is displayed when the primary track is the deviation subject.
    - **Playback timeline:** The playback timeline follows the primary track; other tracks remain clamped at their start or end point outside their own time span.
    - **External activity reference:** When another logged activity is chosen as the reference track, only that activity's first track is used as the reference.
    - **Privacy in 3D comparison:** When the Privacy Zone is enabled, both activities (`GET /api/activities/{id}`) and planned route reference tracks (`GET /api/routes/{route_id}/track`) are masked in 3D, while the Route Planner continues to load your own planned routes unmasked (`GET /api/routes`) for editing.
- **Route Planner:**
  - Address, place-name, and coordinate search plus optional opt-in browser geolocation fallback (`Settings → Privacy Zone & Browser Location`).
  - Import existing `.GPX`, `.KML`, or `.KMZ` routes into editable anchors & legs, switch seamlessly mid-route between **Freehand**, **Trail**, **Bike**, and **Road**, pull vectors into smooth arcs, split/offset straight sub-vectors, inspect planned elevation profiles, export `.GPX`, or use **Send to Garmin** (direct USB copy to `GARMIN/NEWFILES` / `GARMIN/GPX`, configurable via `GARMIN_DEVICE_PATH`, or 1-click GPX download + Garmin Connect / Explore import).
- **Privacy, i18n & Demo vs. Personal Data:**
  - Built from the ground up with i18n (`frontend/src/i18n/`) for English and Norwegian Bokmål.
  - Optional **Privacy Zone** masking start/end points near your home location.
  - Automatically switches from demo mode to personal mode the first time you import or sync your own data, and lets you switch freely between synthetic demo data and personal data at any time under **Settings**.

---

## Prerequisites

- **Python 3.11+** (3.12 or 3.13 recommended)
- **Node.js 22+** and **npm**
- Optional: **Docker** and **Docker Compose**

---

## Local Setup

### 1. Configure Environment Variables

Copy [.env.example](.env.example) to `.env` in the repository root:

```bash
cp .env.example .env
```

Credentials for Garmin, Oura, Withings, Strava, and Intervals.icu can be placed in `.env` or configured directly in the UI under **API & Import**.

### 2. Start Backend (FastAPI)

```bash
cd backend
python -m venv .venv
```

Activate the virtual environment:
- **Windows (PowerShell):** `.\.venv\Scripts\Activate.ps1`
- **macOS / Linux:** `source .venv/bin/activate`

Install dependencies and start the server:

```bash
pip install -r requirements.txt
python -m app.run
```

The backend automatically selects the first available port starting from `8000`, writes the active port to `data/.backend_port`, and logs the active URL in the console. Auto-reload is disabled by default (`DEV_RELOAD=false`; set `DEV_RELOAD=true` in `.env` during backend development).

### 3. Start Frontend (React + Vite)

Open a second terminal in the repository root:

```bash
cd frontend
npm install
npm run dev
```

Vite reads `.env` from the repository root (`VITE_PORT`, default `5173`; and optional `VITE_API_PROXY`, otherwise auto-detected from `data/.backend_port` or `http://127.0.0.1:8000`). Open the URL printed in the console.

---

## Docker (Optional)

```bash
cp .env.example .env
docker compose up --build
```

Both ports (`8000` and `5173`) are published on `127.0.0.1` only. The API has no authentication, so do not change the bindings to `0.0.0.0` unless the machine is on a network you fully trust. The `data-init` service automatically prepares `./data` ownership using `APP_UID`/`APP_GID` (default `10001:10001`) before starting the backend. On Linux and macOS, if you also run the app locally outside Docker, set `APP_UID=$(id -u)` and `APP_GID=$(id -g)` in `.env` so `./data` remains readable and writable by your host user (on Windows with Docker Desktop this has no effect). If you run the backend container standalone with a host bind mount, ensure the mounted data directory is writable by the configured UID/GID.

---

## Security & Configuration

- **Local credential storage:** Garmin API keys, OAuth 2.0 client secrets, and access/refresh tokens configured via the UI are stored in your local SQLite database (`data/garmin_dashboard.db`). On startup, permissions are automatically restricted to the current user for `data/` (`0700` on POSIX; owner-only inherited ACL `(OI)(CI)F` via `icacls` on Windows), `data/garmin_dashboard.db`, and `.env` (`0600` on POSIX; owner-only `icacls` on Windows). Because secrets are **not encrypted at rest**, treat `data/` and `.env` as sensitive files and keep them out of version control or shared backups.
- **Host, CSRF & OAuth protection (`ALLOWED_HOSTS`, `CORS_ORIGINS`):** Requests with unrecognized `Host` headers (`TrustedHostMiddleware`) or mutating requests (`POST`/`PUT`/`PATCH`/`DELETE`, including `POST /api/providers/{provider}/authorize`) from disallowed `Origin` headers are rejected (`403`). Only origins listed in `CORS_ORIGINS` (plus the active Vite dev port written to `data/.frontend_port`) are allowed — arbitrary `localhost` ports are blocked. OAuth `state` tokens expire after a fixed, non-configurable TTL of 10 minutes (`OAUTH_STATE_TTL_S = 600`) and are deleted only when the returned `state` matches. Add custom hostnames/origins to `.env` if you run behind a local reverse proxy.
- **Upload, archive & XML limits (`MAX_UPLOAD_MB`, `MAX_UNZIPPED_MB`, `MAX_XML_MB`, `MAX_XML_ELEMENTS`):** Defaults are `50` MB per upload, `150` MB total extracted archive size (`.FIT` inside `.ZIP`), `50` MB per XML document, and `2,000,000` XML elements. Because `.KMZ` archives contain KML XML, their extracted KML limit is `min(MAX_UNZIPPED_MB, MAX_XML_MB)` (`50` MB by default). In addition, three fixed, non-configurable safety caps are always enforced: maximum XML nesting depth (`MAX_XML_DEPTH = 64`), maximum KML files per `.KMZ` archive (`MAX_KMZ_KML_FILES = 50`), and maximum ZIP archive entries (`MAX_ZIP_ENTRIES = 1000`, checked before opening the ZIP central directory). GPX/KML/TCX files are validated/streamed with `defusedxml` (rejecting DTDs and entity expansion) and parsed with bounded concurrency.
- **API Docs (`ENABLE_API_DOCS`):** Interactive Swagger UI (`/docs`, `/redoc`, `/openapi.json`) is disabled by default so no external CDN assets are loaded. Set `ENABLE_API_DOCS=true` in `.env` to opt in during local API development.
- **Privacy Zone:** When enabled under **Settings**, points and waypoints near your home location (or route start/end when home coordinates are unset) are masked using a locally generated secret salt stored only in the SQLite database (never sent to any client). The API validates coordinates (`[-90, 90]` / `[-180, 180]`, both or neither) and radius (`(0, 10000]` m, finite numbers only, fixed non-configurable bounds, rejecting invalid values with `422`). On load, invalid stored radii (non-numeric, non-finite, or `<= 0`) fall back to the fixed default radius (`300` m), invalid stored home coordinates fall back to masking the start and end of the track, previously stored radii above `10,000` m are preserved while new saves are capped at `10,000` m, corrupt `privacy_settings` rows (unparseable JSON or not a JSON object) fail closed with masking enabled (`300` m start/end fallback), and in an otherwise valid row a missing or non-boolean `enabled` also turns masking on while the stored home coordinates and radius are validated as described above. The zone center is deterministically shifted by a secret offset and combined with a per-activity HMAC-salted effective radius so that your home is always covered by at least the configured radius while preventing triangulation across multiple tracks. Masked tracks have re-zeroed `dist_m`, planned route reference tracks loaded into 3D are masked via `GET /api/routes/{route_id}/track` (while `GET /api/routes` stays unmasked for editing in the Route Planner), raw provider metadata (`raw_metadata`) is omitted from activity detail API responses, and in-zone coordinates are excluded from external elevation/map-matching API calls (Kartverket, OpenTopoData, Valhalla) across both activity corrections and the route planner.
- **Scheduled Background Auto-Sync (`AUTO_SYNC_INTERVAL_HOURS`):** Optional background refresh across all connected sources (`0` = off, or `1`, `3`, `6`, `12`, `24` hours). A value saved in **Settings** overrides `AUTO_SYNC_INTERVAL_HOURS`; integer env values outside the allowed list fall back to `0` (off) with a single startup warning in the log, while non-integer values stop the backend at startup with a configuration error. The scheduler checks every `60` seconds, fetches the last `7` days when due, never switches automatically from demo mode to personal mode (only manual sync/import switches mode), and waits at least one full configured interval after any sync attempt—even if the sync fails or its timestamp cannot be persisted. A last run that lies in the future (for example after the system clock was set back) counts as due, so auto-sync does not stall until the clock catches up.

### Environment Variables (`.env`)

All configuration options in [`.env.example`](.env.example):

| Variable | Default | Description |
|---|---|---|
| `APP_NAME` | `Health Analyzer` | Application display name used by backend, Vite HTML title, and frontend UI (single source of truth) |
| `GARMIN_PERSONAL_API_KEY` | *(empty)* | Garmin Connect Personal API token (can also be configured in the UI) |
| `GARMIN_API_BASE_URL` | `https://personal.connectapi.garmin.com` | Base URL for Garmin Personal API |
| `OURA_CLIENT_ID` / `OURA_CLIENT_SECRET` | *(empty)* | Optional Oura OAuth 2.0 credentials |
| `WITHINGS_CLIENT_ID` / `WITHINGS_CLIENT_SECRET` | *(empty)* | Optional Withings OAuth 2.0 credentials |
| `STRAVA_CLIENT_ID` / `STRAVA_CLIENT_SECRET` | *(empty)* | Optional Strava OAuth 2.0 credentials |
| `INTERVALS_API_KEY` | *(empty)* | Optional Intervals.icu personal API key |
| `DATABASE_URL` | `sqlite:///./data/garmin_dashboard.db` | Local SQLite database path |
| `ALPHA_IMPORT_DIR` | `./data/alpha_imports` | Folder scanned for `.FIT`/`.GPX`/`.TCX`/`.KML`/`.KMZ` imports |
| `ALPHA_DOG_NAMES` | *(empty)* | Comma-separated dog names automatically tagged as dog tracks |
| `GARMIN_DEVICE_PATH` | *(empty)* | Optional override path to a mounted Garmin USB mass-storage device (`GARMIN/` or `GARMIN/NewFiles/`); MTP-only watches and Docker containers should use wireless Garmin Connect/Explore GPX import |
| `VALHALLA_BASE_URL` | `https://valhalla1.openstreetmap.de` | Valhalla routing/map-matching endpoint for trail, bicycle, and road snapping |
| `KARTVERKET_ELEVATION_URL` | `https://ws.geonorge.no/hoydedata/v1/punkt` | Kartverket Høydedata endpoint used automatically inside Norway |
| `OPENTOPODATA_URL` | `https://api.opentopodata.org/v1/eudem25m,srtm30m` | Global elevation fallback endpoint outside Norway |
| `SEED_DEMO_DATA` | `true` | Seed anonymized demo data on startup when the database is empty |
| `BACKEND_HOST` | `127.0.0.1` | Host interface bound by the FastAPI server |
| `BACKEND_PORT` | `8000` | Default backend port (auto-increments if busy when launched via `app.run`) |
| `PUBLIC_API_BASE_URL` | *(auto)* | Optional browser-reachable API base URL for OAuth callbacks (e.g. `http://localhost:8000` in Docker) |
| `DEV_RELOAD` | `false` | Enable Uvicorn auto-reload during local backend development |
| `FRONTEND_URL` | `http://localhost:5173` | Primary frontend URL displayed on backend root page |
| `VITE_PORT` | `5173` | Preferred Vite dev server port (auto-increments if busy) |
| `VITE_API_PROXY` | *(auto)* | Explicit backend URL for Vite `/api` proxy (otherwise read from `data/.backend_port`) |
| `CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | Explicit comma-separated allowed browser origins |
| `FRONTEND_PORT_FILE_PATH` | `./data/.frontend_port` | Shared file where Vite writes its active dev port so the backend allows that localhost origin |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1` | Allowed `Host` headers enforced by `TrustedHostMiddleware` |
| `MAX_UPLOAD_MB` | `50` | Maximum uploaded file size in MB |
| `MAX_UNZIPPED_MB` | `150` | Maximum total extracted size for `.KMZ` / zipped `.FIT` archives in MB |
| `MAX_XML_MB` | `50` | Maximum XML document size (`.GPX`, `.KML`, `.TCX`) in MB |
| `MAX_XML_ELEMENTS` | `2000000` | Maximum number of XML elements parsed per file |
| `ENABLE_API_DOCS` | `false` | Set `true` to enable `/docs`, `/redoc`, and `/openapi.json` |
| `AUTO_SYNC_INTERVAL_HOURS` | `0` | Optional scheduled background sync interval in hours (`0` = off, or `1`, `3`, `6`, `12`, `24`; can also be changed in Settings) |
| `APP_UID` / `APP_GID` | `10001` | UID/GID used by Docker Compose (`data-init` and `backend`); on Linux/macOS set to `id -u` / `id -g` if also running locally |
| `RUNNING_IN_DOCKER` | `false` | Set `true` in container environments without `/.dockerenv` to disable host USB drive scanning for Garmin devices |

---

## Running Tests & Build

**Backend tests:**
```bash
cd backend
pip install -r requirements-dev.txt
pytest
```

**Frontend typecheck & production build:**
```bash
cd frontend
npm run build
```

---

## Contributing & Code Review

Contributions—including new translations, bug fixes, documentation improvements, and features—are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) for a step-by-step guide to adding a new language, setting up local development, and submitting a Pull Request. All Pull Requests must be reviewed and approved via `@codex review` before merging.

---

*This project has been created with the help of AI agents.*
