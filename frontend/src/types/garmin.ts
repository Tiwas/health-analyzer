export type NavTab = 'overview' | 'training' | 'sleep' | 'route3d' | 'planner' | 'settings';

export type SourceId =
  | 'oura'
  | 'garmin_api'
  | 'withings'
  | 'strava'
  | 'intervals'
  | 'alpha_gpx'
  | 'manual_upload'
  | 'demo';

export interface DailyHealth {
  date: string;
  steps: number | null;
  step_goal: number | null;
  resting_hr: number | null;
  min_hr: number | null;
  max_hr: number | null;
  hrv_ms: number | null;
  hrv_status: string | null;
  body_battery_high: number | null;
  body_battery_low: number | null;
  body_battery_charged: number | null;
  body_battery_drained: number | null;
  stress_avg: number | null;
  stress_max: number | null;
  spo2_avg: number | null;
  respiration_avg: number | null;
  calories_active: number | null;
  calories_total: number | null;
  hydration_ml: number | null;
  weight_kg: number | null;
  body_fat_pct?: number | null;
  muscle_mass_kg?: number | null;
  bmi?: number | null;
  bp_systolic?: number | null;
  bp_diastolic?: number | null;
  temp_deviation_c?: number | null;
  readiness_score?: number | null;
  resilience_level?: string | null;
  vascular_age?: number | null;
  vo2_max: number | null;
  fitness_age: number | null;
  source: SourceId;
  available_sources?: SourceId[];
  sources_used?: Record<string, SourceId>;
  tags?: string[];
}

export interface SleepRecord {
  date: string;
  sleep_start: string | null;
  sleep_end: string | null;
  duration_sec: number;
  deep_sec: number;
  light_sec: number;
  rem_sec: number;
  awake_sec: number;
  sleep_score: number | null;
  sleep_quality: string | null;
  avg_hr: number | null;
  avg_hrv: number | null;
  avg_spo2: number | null;
  avg_respiration: number | null;
  restless_moments: number | null;
  readiness_score?: number | null;
  temp_deviation_c?: number | null;
  available_sources?: SourceId[];
  tags?: string[];
  stages?: unknown[];
  source: SourceId;
}

export interface CorrelationRow {
  date: string;
  hrv_ms: number | null;
  resting_hr: number | null;
  body_battery_high: number | null;
  stress_avg: number | null;
  steps: number | null;
  sleep_duration_sec: number | null;
  deep_sec: number | null;
  rem_sec: number | null;
  sleep_score: number | null;
  training_distance_m: number;
  training_duration_sec: number;
}

export interface TrackPoint {
  lat: number;
  lon: number;
  ele_raw: number | null;
  ele_corrected: number | null;
  time: string | null;
  speed_mps: number | null;
  hr: number | null;
  cadence: number | null;
  power: number | null;
  dist_m: number;
  grade_pct: number | null;
}

export interface Waypoint {
  lat: number;
  lon: number;
  ele: number | null;
  name: string;
  symbol: string;
  time?: string | null;
  description?: string;
}

export interface ActivityTrack {
  id: number;
  track_name: string;
  track_role: string;
  color: string;
  points: TrackPoint[];
  snapped_points: TrackPoint[] | null;
  waypoints: Waypoint[];
  stats: Record<string, number | null>;
}

export interface ActivitySummary {
  id: number;
  external_id: string | null;
  source: SourceId;
  device_name: string;
  device_type: string;
  name: string;
  activity_type: string;
  start_time: string;
  duration_sec: number | null;
  moving_duration_sec: number | null;
  distance_m: number | null;
  elevation_gain_m: number | null;
  elevation_loss_m: number | null;
  corrected_gain_m: number | null;
  corrected_loss_m: number | null;
  avg_speed_mps: number | null;
  max_speed_mps: number | null;
  avg_hr: number | null;
  max_hr: number | null;
  calories: number | null;
  avg_cadence: number | null;
  avg_power: number | null;
  training_effect_aerobic: number | null;
  training_effect_anaerobic: number | null;
  has_gps: boolean;
  is_snapped: boolean;
  is_elevation_corrected: boolean;
  elevation_provider?: string | null;
  start_time_estimated?: boolean;
  overlap_group_id?: string | null;
  is_duplicate_hidden?: boolean;
}

export interface ProviderStatus {
  provider: string;
  label: string;
  auth_type: 'oauth2' | 'api_key';
  credentials_configured: boolean;
  connected: boolean;
  client_id: string;
  redirect_uri?: string;
  last_sync_at: string | null;
}

export type SourcePriorities = Record<string, SourceId[]>;

export interface ActivityDetail extends ActivitySummary {
  tracks: ActivityTrack[];
}

export interface OverviewResponse {
  latest_health: DailyHealth | null;
  latest_sleep: SleepRecord | null;
  averages: {
    hrv_ms: number | null;
    resting_hr: number | null;
    sleep_score: number | null;
  };
  activity_totals: {
    count: number;
    total_distance_m: number;
    total_duration_sec: number;
    total_gain_m: number;
  };
  health_series: DailyHealth[];
  sleep_series: SleepRecord[];
  recent_activities: ActivitySummary[];
}

export type SegmentMode = 'freehand' | 'trail' | 'bicycle' | 'road' | 'curve';

export interface RouteAnchor {
  id: string;
  lat: number;
  lon: number;
  label: string;
}

export interface RouteSegment {
  id: string;
  from_anchor_id: string;
  to_anchor_id: string;
  mode: SegmentMode;
  control_point: [number, number] | null;
  coordinates: number[][];
  distance_m: number;
  snapped: boolean;
}

export interface PlannedRoute {
  id?: number;
  name: string;
  description: string;
  activity_profile: 'trail' | 'bicycle' | 'road' | 'offpiste';
  anchors: RouteAnchor[];
  segments: RouteSegment[];
  coordinates: number[][];
  distance_m: number;
  elevation_gain_m: number;
  elevation_loss_m: number;
  estimated_duration_sec: number;
  created_at?: string;
  updated_at?: string;
}

export interface SystemStatus {
  garmin_api_configured: boolean;
  garmin_api_key_masked: string;
  garmin_api_base_url: string;
  last_sync_at: string | null;
  alpha_import_dir: string;
  valhalla_base_url: string;
  activities_count: number;
  alpha_activities_count: number;
  has_demo_data: boolean;
  data_mode: 'demo' | 'personal';
  privacy_settings: {
    enabled: boolean;
    home_lat: number | null;
    home_lon: number | null;
    radius_m: number;
  };
  auto_sync: {
    interval_hours: 0 | 1 | 3 | 6 | 12 | 24;
    last_auto_sync_at: string | null;
    next_auto_sync_at: string | null;
  };
  any_source_connected: boolean;
}
