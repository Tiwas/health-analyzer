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
    alpha_dog_names: str = ""
    garmin_device_path: str = ""
    valhalla_base_url: str = "https://valhalla1.openstreetmap.de"
    kartverket_elevation_url: str = "https://ws.geonorge.no/hoydedata/v1/punkt"
    opentopodata_url: str = "https://api.opentopodata.org/v1/eudem25m,srtm30m"
    seed_demo_data: bool = True
    backend_host: str = "127.0.0.1"
    backend_port: int = 8000
    public_api_base_url: str = ""
    dev_reload: bool = False
    frontend_url: str = "http://localhost:5173"
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    frontend_port_file_path: str = ""
    allowed_hosts: str = "localhost,127.0.0.1"
    max_upload_mb: int = 50
    max_unzipped_mb: int = 150
    max_xml_mb: int = 50
    max_xml_elements: int = 2_000_000
    enable_api_docs: bool = False
    auto_sync_interval_hours: int = 0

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

    @property
    def allowed_host_list(self) -> list[str]:
        return [h.strip() for h in self.allowed_hosts.split(",") if h.strip()]

    @property
    def alpha_dog_name_list(self) -> list[str]:
        return [n.strip().lower() for n in self.alpha_dog_names.split(",") if n.strip()]

    @property
    def frontend_port_file(self) -> Path:
        raw = (self.frontend_port_file_path or "").strip()
        if raw:
            p = Path(raw)
            return p if p.is_absolute() else (BASE_DIR / p).resolve()
        return BASE_DIR / "data" / ".frontend_port"

    @property
    def effective_cors_origins(self) -> list[str]:
        origins = list(self.cors_origin_list)
        port_file = self.frontend_port_file
        try:
            if port_file.is_file():
                raw_port = port_file.read_text(encoding="utf-8").strip()
                if raw_port.isdigit():
                    port = int(raw_port)
                    if 1 <= port <= 65535:
                        for host in ("localhost", "127.0.0.1"):
                            candidate = f"http://{host}:{port}"
                            if candidate not in origins:
                                origins.append(candidate)
        except OSError:
            pass
        return origins

    def is_allowed_origin(self, origin: str | None) -> bool:
        if not origin:
            return False
        normalized = origin.strip().rstrip("/")
        if not normalized:
            return False
        allowed = {o.rstrip("/") for o in self.effective_cors_origins}
        return normalized in allowed


settings = Settings()
