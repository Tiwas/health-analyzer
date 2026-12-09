from app.services.geo import (
    apply_privacy_mask,
    compute_elevation_stats,
    decode_polyline,
    encode_polyline,
    filter_gps_outliers_and_smooth,
    haversine_m,
)


def test_haversine_and_elevation_stats():
    d = haversine_m(59.9139, 10.7522, 59.9239, 10.7522)
    assert 1050 < d < 1150

    gain, loss = compute_elevation_stats([100.0, 101.0, 105.0, 104.2, 110.0, 102.0], threshold_m=2.0)
    assert gain == 10.0
    assert loss == 8.0


def test_gps_outlier_filtering():
    pts = [
        {"lat": 60.0000, "lon": 10.0000, "time": "2026-10-01T10:00:00+00:00"},
        {"lat": 60.0002, "lon": 10.0002, "time": "2026-10-01T10:00:10+00:00"},
        # Unrealistic teleport spike (>1000 m in 5 seconds)
        {"lat": 60.0200, "lon": 10.0200, "time": "2026-10-01T10:00:15+00:00"},
        {"lat": 60.0004, "lon": 10.0004, "time": "2026-10-01T10:00:20+00:00"},
    ]
    cleaned = filter_gps_outliers_and_smooth(pts)
    assert len(cleaned) == 3
    assert all(p["lat"] < 60.005 for p in cleaned)


def test_privacy_mask_and_polyline_roundtrip():
    pts = [
        {"lat": 60.0000, "lon": 10.0000},
        {"lat": 60.0050, "lon": 10.0050},
        {"lat": 60.0100, "lon": 10.0100},
    ]
    masked = apply_privacy_mask(pts, home_lat=60.0, home_lon=10.0, radius_m=400.0)
    assert len(masked) == 2

    coords = [(10.7522, 59.9139), (10.7611, 59.9215), (10.7700, 59.9301)]
    enc = encode_polyline(coords, precision=6)
    dec = decode_polyline(enc, precision=6)
    assert len(dec) == len(coords)
    for (lon0, lat0), (lon1, lat1) in zip(coords, dec):
        assert abs(lon0 - lon1) < 1e-5
        assert abs(lat0 - lat1) < 1e-5
