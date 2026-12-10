# Contributing to Health Analyzer

Thank you for your interest in contributing to **Health Analyzer**! This project is open source under the [MIT License](LICENSE), and contributions of all sizes—from new translations and bug reports to features and data-provider integrations—are welcome.

---

## Ways to Contribute

- **Add or improve translations** (no backend setup required!)
- **Report bugs or request features** via GitHub Issues
- **Improve documentation** (`README.md`, setup guides, troubleshooting tips)
- **Fix bugs or add features** across the FastAPI backend and React/TypeScript frontend
- **Add support for new health/GPS file formats or data providers**

---

## Contributing Translations (i18n)

Health Analyzer is built from the ground up with full internationalization in `frontend/src/i18n/`. TypeScript enforces that every translation file matches the exact structure of the English source dictionary (`TranslationDict`), so missing or mistyped keys are caught automatically at build time.

### Adding a New Language

1. **Copy the English template**
   Copy `frontend/src/i18n/locales/en.ts` to a new file named with its ISO 639-1 language code (for example `de.ts`, `fr.ts`, `sv.ts`, `es.ts`):
   ```bash
   cp frontend/src/i18n/locales/en.ts frontend/src/i18n/locales/de.ts
   ```
2. **Type the new dictionary against `TranslationDict`**
   The copy still declares the English source. Delete the line `export type TranslationDict = typeof en;` near the end of the file (only `en.ts` may define the type), rename `export const en = {` to your locale constant, and import the type from `./en` at the top instead (following `frontend/src/i18n/locales/nb.ts`):
   ```ts
   import type { TranslationDict } from './en';

   export const de: TranslationDict = {
     // ...translated keys
   };
   ```
3. **Translate the strings carefully**
   - **Keep placeholder names intact:** Tokens like `{{val}}`, `{{count}}`, `{{name}}`, `{{provider}}`, `{{hours}}`, and `{{sources}}` are interpolated at runtime. Translate the surrounding text and reorder placeholders naturally for your language, but do not rename the tokens inside `{{...}}`.
   - **Localize units and formats:** Translate unit strings under `common` (such as `speedUnit`, `bpmUnit`, `hourShort`, `percentValue`, `yearsShort`) where appropriate for your locale.
   - **Keep backend code keys unchanged:** Under `errors` and `messages`, the keys (for example `ACTIVITY_NOT_FOUND`, `GARMIN_SYNC_FAILED`, `AUTO_SWITCHED_TO_PERSONAL_MODE`) are structured codes sent by the backend. Translate only the string values, never the keys.
4. **Register the language in `frontend/src/i18n/index.tsx`**
   Import your new dictionary and add an entry to `LOCALES` with its native display `label`, BCP 47 `intlLocale` (used for number and date formatting), and `dict`:
   ```ts
   import { de } from './locales/de';

   export const LOCALES = {
     en: { label: 'English', intlLocale: 'en-US', dict: en },
     nb: { label: 'Norsk (Bokmål)', intlLocale: 'nb-NO', dict: nb },
     de: { label: 'Deutsch', intlLocale: 'de-DE', dict: de },
   } as const;
   ```
   Optionally, update `resolveInitialLocale()` in the same file so browsers configured with your language select it automatically on first visit.
5. **Verify the translation**
   Run the TypeScript check and production build:
   ```bash
   cd frontend
   npm install
   npm run build
   ```
   If any key is missing or has the wrong shape, `tsc -b` will report the exact missing path. If you want to preview the UI visually, start the dev server (`npm run dev`, with the backend running in demo mode) and switch to your new language in the sidebar dropdown.

### Updating Existing Translations or Adding New UI Keys

- Never hardcode user-facing text or units directly inside React components.
- Whenever a PR adds or renames a UI string, add it to `frontend/src/i18n/locales/en.ts` **and** every other registered locale file in `frontend/src/i18n/locales/` so the build stays green.
- If you spot awkward phrasing or typos in an existing locale file (such as `en.ts` or `nb.ts`), feel free to open a small PR fixing those strings directly.

---

## Local Development Setup

You do not need real Garmin, Oura, Withings, Strava, or Intervals.icu accounts to develop or test the app—synthetic demo data is seeded automatically by default (`SEED_DEMO_DATA=true`).

### Backend (FastAPI + SQLite)

```bash
cd backend
python -m venv .venv
```

Activate the virtual environment:
- **Windows (PowerShell):** `.\.venv\Scripts\Activate.ps1`
- **macOS / Linux:** `source .venv/bin/activate`

Install runtime and test dependencies, then run the server or test suite:

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m app.run
```

Run tests:

```bash
pytest
```

### Frontend (React + TypeScript + Vite)

```bash
cd frontend
npm install
npm run dev
```

Type-check and build for production:

```bash
npm run build
```

---

## Code, Security & Privacy Guidelines

- **Single source for application name (`APP_NAME`):** The display name defaults to `Health Analyzer` and is driven by the `APP_NAME` environment variable across `backend/app/config.py`, `frontend/vite.config.ts` (`__APP_NAME__`), `frontend/src/config/app.ts`, and `docker-compose.yml`.
- **Structured backend messages:** Return structured error and status codes via `backend/app/errors.py` (`api_error`, `DomainError`, `structured_msg`) rather than hardcoded localized text, and map every code in the frontend locale files.
- **No sensitive data in logs or API errors:** Never log credentials, tokens, personal coordinates, or personal health metrics (blood pressure, heart rate, HRV, etc.), and avoid exposing raw exception strings from external HTTP calls in API responses.
- **Privacy zone invariants:** Keep privacy-zone checks fail-closed and ensure masked coordinates are never sent to external elevation or routing services.
- **Deterministic, isolated tests:** Backend tests must use `make_app_client` from `backend/tests/conftest.py`, mock all external HTTP calls, avoid real sleeps/timers, and never read or modify the repository's `.env`, `data/`, or frontend source files.
- **Frontend compatibility:** `frontend/tsconfig.json` targets ES2020—use `hasOwnKey(obj, key)` from `frontend/src/i18n` instead of `Object.hasOwn(...)` for safe property lookups.

---

## Pull Request & Code Review Workflow

1. Create a branch from an up-to-date `main` (for example `docs/add-german-translation`, `fix/elevation-batch`, or `feat/new-provider`).
2. Keep pull requests focused and include tests for backend bug fixes or new behavior.
3. Verify locally before opening the PR:
   - Backend tests pass: `cd backend && pytest`
   - Frontend builds cleanly: `cd frontend && npm run build`
4. Make sure no private files are staged or committed (no `.env`, `data/`, SQLite databases (`*.db`, `*.sqlite`, `*.sqlite3`), API keys, or personal `.GPX`/`.FIT`/`.TCX`/`.KML`/`.KMZ` tracks).
5. **Mandatory code review:** All Pull Requests must be reviewed and approved via **`@codex review`** before merging to `main`. The PR template (`.github/pull_request_template.md`) includes `@codex review` automatically—leave it in place and address any findings before merge.
