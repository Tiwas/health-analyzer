# Bidra til Health Analyzer

Takk for at du vil bidra! Dette prosjektet er open source under MIT-lisensen.

## Legge til et nytt språk (i18n)

Applikasjonen er bygget med full internasjonalisering (`frontend/src/i18n/`):
1. Kopier `frontend/src/i18n/locales/en.ts` til f.eks. `frontend/src/i18n/locales/de.ts` (TypeScript-typen `TranslationDict` sørger automatisk for at ingen nøkler mangler).
2. Oversett strengene i den nye filen.
3. Registrer språket i `LOCALES`-objektet i `frontend/src/i18n/index.tsx`.

## Endre applikasjonsnavn

Applikasjonsnavnet styres fra én felles kilde — miljøvariabelen `APP_NAME` (standard: `Health Analyzer`):
- Backend leser `APP_NAME` inn i `settings.app_name` i `backend/app/config.py`.
- Frontend injiserer den samme `APP_NAME`-variabelen ved oppstart/bygg via Vite (`__APP_NAME__` i `frontend/vite.config.ts`) inn i både HTML-tittelen og `APP_CONFIG.appName` i `frontend/src/config/app.ts`.
- I Docker videreføres `APP_NAME` til både backend og frontend i `docker-compose.yml`.

## Arbeidsflyt for Pull Requests

1. Opprett en ny branch fra `main` (f.eks. `feat/alpha-fit-improvements` eller `fix/elevation-batch`).
2. Sørg for at backend-tester og frontend-bygg passerer lokalt før du åpner PR:
   - Backend: `pytest` (fra `backend/`)
   - Frontend: `npm run build` (fra `frontend/`)
3. **Obligatorisk code review:** Alle Pull Requests skal gjennomgås og godkjennes med **`@codex review`** før de kan merges til `main`. PR-malen inkluderer `@codex review` automatisk — ikke fjern denne før gjennomgangen er bestått og eventuelle merknader er løst.
4. Sjekk alltid at ingen private `.GPX`/`.FIT`-filer, SQLite-databaser eller API-nøkler blir committet.
