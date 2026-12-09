from app.services.gpx_export import export_route_to_gpx
from app.services.parsers import parse_gpx_bytes, parse_kml_bytes


ALPHA_MULTI_GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Garmin Alpha 300i" xmlns="http://www.topografix.com/GPX/1/1">
  <wpt lat="61.2610" lon="10.5560"><ele>860</ele><name>Slipp</name><sym>Flag</sym></wpt>
  <wpt lat="61.2750" lon="10.5780"><ele>960</ele><name>Birk Stand</name><sym>Dog</sym></wpt>
  <trk>
    <name>Handler Track</name>
    <trkseg>
      <trkpt lat="61.2610" lon="10.5560"><ele>860</ele><time>2026-10-01T08:00:00Z</time></trkpt>
      <trkpt lat="61.2640" lon="10.5600"><ele>885</ele><time>2026-10-01T08:05:00Z</time></trkpt>
      <trkpt lat="61.2670" lon="10.5640"><ele>910</ele><time>2026-10-01T08:10:00Z</time></trkpt>
    </trkseg>
  </trk>
  <trk>
    <name>Birk T20 Dog</name>
    <trkseg>
      <trkpt lat="61.2610" lon="10.5560"><ele>860</ele><time>2026-10-01T08:00:00Z</time></trkpt>
      <trkpt lat="61.2700" lon="10.5710"><ele>935</ele><time>2026-10-01T08:04:00Z</time></trkpt>
      <trkpt lat="61.2750" lon="10.5780"><ele>960</ele><time>2026-10-01T08:08:00Z</time></trkpt>
    </trkseg>
  </trk>
</gpx>
"""


def test_parse_alpha_multi_track_gpx():
    parsed = parse_gpx_bytes(ALPHA_MULTI_GPX, "alpha_jakt.gpx")
    assert parsed["device_type"] == "alpha"
    assert len(parsed["tracks"]) == 2
    assert parsed["tracks"][0]["track_role"] == "handler"
    assert parsed["tracks"][1]["track_role"] == "dog"
    assert len(parsed["tracks"][0]["waypoints"]) == 2
    assert parsed["distance_m"] > 500
    assert parsed["elevation_gain_m"] > 40


def test_parse_kml_and_export_gpx_roundtrip():
    kml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <kml xmlns="http://www.opengis.net/kml/2.2">
      <Document>
        <Placemark><name>Leir</name><Point><coordinates>10.55,61.26,860</coordinates></Point></Placemark>
        <Placemark><name>Turspor</name><LineString><coordinates>10.55,61.26,860 10.56,61.27,910</coordinates></LineString></Placemark>
      </Document>
    </kml>"""
    parsed = parse_kml_bytes(kml, "explore.kml")
    assert len(parsed["tracks"]) == 1
    assert len(parsed["tracks"][0]["waypoints"]) == 1

    exported = export_route_to_gpx(
        name="Planlagt fjelltur",
        coordinates=[[10.55, 61.26, 860], [10.56, 61.27, 910]],
        anchors=[{"lat": 61.26, "lon": 10.55, "label": "Start"}],
    )
    reparsed = parse_gpx_bytes(exported.encode("utf-8"), "export.gpx")
    assert len(reparsed["tracks"]) == 1
    assert len(reparsed["tracks"][0]["points"]) == 2
    assert reparsed["tracks"][0]["waypoints"][0]["name"] == "Start"
