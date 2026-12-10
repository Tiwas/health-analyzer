from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field, conlist, model_validator

from .services.privacy import DEFAULT_PRIVACY_RADIUS_M, MAX_PRIVACY_RADIUS_M

SourceId = Literal[
    "oura",
    "garmin_api",
    "withings",
    "strava",
    "intervals",
    "alpha_gpx",
    "manual_upload",
    "demo",
]
CoordinatePoint = conlist(float, min_length=2, max_length=3)


class TrackPoint(BaseModel):
    lat: float
    lon: float
    ele_raw: float | None = None
    ele_corrected: float | None = None
    time: str | None = None
    speed_mps: float | None = None
    hr: int | None = None
    cadence: float | None = None
    power: float | None = None
    dist_m: float = 0.0
    grade_pct: float | None = None


class Waypoint(BaseModel):
    lat: float
    lon: float
    ele: float | None = None
    name: str = ""
    symbol: str = "pin"
    time: str | None = None
    description: str = ""


class ActivityTrackOut(BaseModel):
    id: int
    track_name: str
    track_role: str
    color: str
    points: list[TrackPoint]
    snapped_points: list[TrackPoint] | None = None
    waypoints: list[Waypoint] = Field(default_factory=list)
    stats: dict[str, Any] = Field(default_factory=dict)


class ActivitySummary(BaseModel):
    id: int
    external_id: str | None = None
    source: SourceId
    device_name: str
    device_type: str
    name: str
    activity_type: str
    start_time: str
    duration_sec: float | None = None
    moving_duration_sec: float | None = None
    distance_m: float | None = None
    elevation_gain_m: float | None = None
    elevation_loss_m: float | None = None
    corrected_gain_m: float | None = None
    corrected_loss_m: float | None = None
    avg_speed_mps: float | None = None
    max_speed_mps: float | None = None
    avg_hr: int | None = None
    max_hr: int | None = None
    calories: int | None = None
    avg_cadence: float | None = None
    avg_power: float | None = None
    training_effect_aerobic: float | None = None
    training_effect_anaerobic: float | None = None
    has_gps: bool
    is_snapped: bool
    is_elevation_corrected: bool


class ActivityDetail(ActivitySummary):
    tracks: list[ActivityTrackOut] = Field(default_factory=list)


class CorrectionRequest(BaseModel):
    correct_elevation: bool = True
    position_mode: Literal["none", "filter", "snap_trail", "snap_bicycle", "snap_road"] = "filter"
    privacy_radius_m: float = 0.0


class SegmentStatsRequest(BaseModel):
    track_index: int = 0
    start_idx: int
    end_idx: int
    use_snapped: bool = False
    apply_privacy: bool | None = None


class RouteAnchor(BaseModel):
    id: str
    lat: float
    lon: float
    label: str = ""


class RouteSegment(BaseModel):
    id: str
    from_anchor_id: str
    to_anchor_id: str
    mode: Literal["freehand", "trail", "bicycle", "road", "curve"] = "freehand"
    control_point: tuple[float, float] | None = None  # (lon, lat) for curved arc
    coordinates: list[CoordinatePoint] = Field(default_factory=list)  # [[lon, lat, ele?], ...]
    distance_m: float = 0.0
    snapped: bool = False


class PlannedRouteIn(BaseModel):
    name: str = Field(..., max_length=200)
    description: str = ""
    activity_profile: Literal["trail", "bicycle", "road", "offpiste"] = "trail"
    anchors: list[RouteAnchor]
    segments: list[RouteSegment]
    coordinates: list[CoordinatePoint]  # [[lon, lat, ele?], ...]
    distance_m: float = 0.0
    elevation_gain_m: float = 0.0
    elevation_loss_m: float = 0.0
    estimated_duration_sec: float = 0.0


class PlannedRouteOut(PlannedRouteIn):
    id: int
    created_at: str
    updated_at: str


class SnapSegmentRequest(BaseModel):
    points: list[tuple[float, float]]  # [(lon, lat), ...]
    mode: Literal["trail", "bicycle", "road"] = "trail"
    route_start: tuple[float, float] | None = None  # (lon, lat) of overall route start
    route_end: tuple[float, float] | None = None  # (lon, lat) of overall route end


class ElevationProfileRequest(BaseModel):
    coordinates: list[CoordinatePoint]  # [[lon, lat], ...]


class SendToGarminRequest(BaseModel):
    route: PlannedRouteIn
    target_dir: str


class SyncRequest(BaseModel):
    days_back: int = Field(default=14, ge=1, le=3650)
    include_fit_files: bool = True


class PrivacySettingsIn(BaseModel):
    enabled: bool = False
    home_lat: float | None = Field(default=None, ge=-90.0, le=90.0, allow_inf_nan=False)
    home_lon: float | None = Field(default=None, ge=-180.0, le=180.0, allow_inf_nan=False)
    radius_m: float = Field(default=DEFAULT_PRIVACY_RADIUS_M, gt=0.0, le=MAX_PRIVACY_RADIUS_M, allow_inf_nan=False)

    @model_validator(mode="after")
    def _validate_home_pair(self) -> PrivacySettingsIn:
        if (self.home_lat is None) != (self.home_lon is None):
            raise ValueError("Both home_lat and home_lon must be provided together, or both omitted.")
        return self


class ApiKeyUpdateIn(BaseModel):
    api_key: str
    clear_demo: bool = True


class DataModeUpdateIn(BaseModel):
    mode: Literal["demo", "personal"]


class AutoSyncSettingsIn(BaseModel):
    interval_hours: Literal[0, 1, 3, 6, 12, 24] = 0
