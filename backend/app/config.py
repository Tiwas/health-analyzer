from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Application settings loaded from environment variables or .env."""

    app_name: str = "Health Analyzer"
    garmin_personal_api_key: str = ""
    garmin_api_base_url: str = "https://personal.connectapi.garmin.com"

    # Optional OAuth2 / API credentials for additional providers (can also be configured in UI)
    oura_client_id: str = ""
    oura_client_secret: str = ""
    withings_client_id: str = ""
    withings_client_secret: str = ""
    strava_client_id: str = ""
    strava_client_secret: str = ""
    intervals_api_key: str = ""

    database_url: str = "sqlite:///./data/garmin_dashboard.db"
    alpha_import_dir: str = "./data/alpha_imports"
    valhalla_base_url: str = "https://valhalla1.openstreetmap.de"
    kartverket_elevation_url: str = "https://ws.geonorge.no/hoydedata/v1/punkt"
    opentopodata_url: str = "https://api.opentopodata.org/v1/eudem25m"
    seed_demo_data: bool = True
    backend_host: str = "127.0.0.1"
    backend_port: int = 8000
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    model_config = SettingsConfigDict(
        env_file=(str(BASE_DIR / ".env"), ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def sqlite_path(self) -> Path:
        raw = self.database_url
        if raw.startswith("sqlite:///"):
            raw = raw[len("sqlite:///") :]
        path = Path(raw)
        if not path.is_absolute():
            path = (BASE_DIR / path).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def alpha_dir_path(self) -> Path:
        path = Path(self.alpha_import_dir)
        if not path.is_absolute():
            path = (BASE_DIR / path).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


settings = Settings()
