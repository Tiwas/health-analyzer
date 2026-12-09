# Health Analyzer – Open Source Multi-Source Health, Sleep & GPS Dashboard

Et lokalt, personvernvennlig og flerspråklig (i18n: engelsk og norsk) open source-dashboard for å samle, prioritere og visualisere trenings-, søvn-, kropps- og GPS-data fra **Garmin Connect Personal API**, **Garmin Alpha-serien**, **Oura Ring (OAuth 2.0)**, **Withings (OAuth 2.0)**, **Strava (OAuth 2.0)**, **Intervals.icu** samt `.GPX` / `.FIT` / `.TCX` / `.KML`-filer.

> **Merk om repo-status:** Repoet holdes privat gjennom den første prototypen og åpnes som open source under [MIT-lisensen](LICENSE) når grunnfunksjonaliteten er ferdig testet. Alle PR-er skal gjennomgås og godkjennes via `@codex review` før merge (se [CONTRIBUTING.md](CONTRIBUTING.md)).

---

## Funksjoner

- **Flerkilde-synkronisering (OAuth 2.0 & API):**
  - **Garmin Connect Personal API:** Aktiviteter (inkl. rå `.FIT`-filer), søvn, HRV, Body Battery, hvilepuls, stress, skritt, SpO2, vekt, fettprosent, muskelmasse, BMI og VO2 max. *(Merk: Garmins åpne Personal API eksponerer foreløpig ikke blodtrykk; bruk Withings for automatisk blodtrykk- og kroppssammensetningssynk.)*
  - **Oura Ring (OAuth 2.0 / API v2):** Søvnstadier, søvnscore, nattlig HRV, **Readiness**, **hudtemperaturavvik**, **Resilience**, **Cardiovascular Age**, tags og treningsøkter.
  - **Withings (OAuth 2.0):** Vekt, fettprosent samt systolisk og diastolisk **blodtrykk**.
  - **Strava (OAuth 2.0) & Intervals.icu (API-nøkkel):** Aktiviteter med GPS-/puls-/watt-strømmer og daglig wellness.
  - **Garmin Alpha & universell filimport (`.GPX`, `.FIT`, `.TCX`, `.KML`):** Flerspor-visning i 3D for fører + flere hundehalsbånd og veipunkter (slipp, stand, los), samt filer fra Polar, Suunto og Coros.
- **Kildeprioritering & overlappende økter:**
  - Velg prioritet per kategori (*Søvn*, *Restitusjon/HRV/Temp*, *Vekt & Blodtrykk*, *Skritt & Stress*, *Trening & GPS*) uten å overskrive rådata mellom kilder.
  - Samtidige aktiviteter fra flere enheter oppdages automatisk: lavere prioriterte duplikater skjules fra totalvolumet, men kan inspiseres, fremheves eller **slås sammen** (f.eks. legge Alpha-hundespor inn i samme 3D-økt som Garmin-klokken).
- **3D Topografisk Ruteanalyse & Turplanlegger:**
  - **MapLibre GL JS** med 3D-terreng (`raster-dem`), **Kartverket Topo / Turkart / Gråtone**, **OpenTopoMap** og **Satellitt (World Imagery / Hybrid)**.
  - Høydekorreksjon via **Kartverket Høydedata API** i Norge og **OpenTopoData** internasjonalt, samt valgfri GPS-støyfiltrering (off-piste) eller OSM-snapping (Valhalla).
  - Turplanlegger med adresse-/stedsnavn-/koordinatsøk, sømløst bytte mellom **Sti**, **Off-road**, **Sykkel** og **Vei** underveis, bue-trekking, vektordeling, punktsletting og `.GPX`-eksport.
- **Personvern, flerspråklighet (i18n) & testdata vs. egne data:**
  - Bygget fra bunnen med i18n (`frontend/src/i18n/`) for engelsk og norsk bokmål – enkelt å utvide med nye språk.
  - Valgfri **personvernsone** som maskerer start-/sluttpunkter rundt hjemmeadresse.

---

## Forutsetninger

- **Python 3.11+** (anbefalt 3.12 eller 3.13 for `garmin-personal-api`)
- **Node.js 20+** og **npm**
- Valgfritt: **Docker** og **Docker Compose**

---

## Installasjon og oppsett (lokal utvikling)

### 1. Konfigurer miljøvariabler

Kopier [.env.example](.env.example) til `.env` i rotmappen:

```bash
cp .env.example .env
```

Nøkler for Garmin, Oura, Withings, Strava og Intervals.icu kan enten legges i `.env` eller direkte i UI under **API & Import**.

### 2. Start Backend (FastAPI)

```bash
cd backend
python -m venv .venv
```

Aktiver virtuelt miljø:
- **Windows (PowerShell):** `.\.venv\Scripts\Activate.ps1`
- **macOS / Linux:** `source .venv/bin/activate`

Installer avhengigheter og start server:

```bash
pip install -r requirements.txt
python -m app.run
```

Backend velger automatisk første ledige port fra `8000` og skriver ut aktiv URL i konsollen.

### 3. Start Frontend (React + Vite)

Åpne en ny terminal i rotmappen:

```bash
cd frontend
npm install
npm run dev
```

Åpne URL-en som skrives ut i konsollen (standard `http://localhost:5173`, eller neste ledige port).

---

## Installasjon med Docker (valgfritt)

```bash
cp .env.example .env
docker compose up --build
```

---

## Kjøre tester og bygg

**Backend-tester:**
```bash
cd backend
pytest
```

**Frontend typesjekk og produksjonsbygg:**
```bash
cd frontend
npm run build
```

---

## Pull Requests og Code Review

Se [CONTRIBUTING.md](CONTRIBUTING.md). Alle Pull Requests må gjennomgås og godkjennes med `@codex review` før merge.
