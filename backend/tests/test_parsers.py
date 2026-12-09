import io
import zipfile

from app.services.gpx_export import export_route_to_gpx
from app.services.parsers import parse_activity_file, parse_gpx_bytes, parse_kml_bytes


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


def test_parse_kmz_with_gx_track():
    doc_kml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2">
      <Document>
        <Placemark>
          <name>Slipp</name>
          <Point><coordinates>10.556,61.261,860</coordinates></Point>
        </Placemark>
        <Placemark>
          <name>Handler</name>
          <gx:Track>
            <when>2026-10-01T08:00:00Z</when>
            <gx:coord>10.556 61.261 860</gx:coord>
            <when>2026-10-01T08:05:00Z</when>
            <gx:coord>10.560 61.264 885</gx:coord>
          </gx:Track>
        </Placemark>
        <Placemark>
          <name>Birk T20 Dog</name>
          <gx:Track>
            <when>2026-10-01T08:00:00Z</when>
            <gx:coord>10.556 61.261 860</gx:coord>
            <when>2026-10-01T08:04:00Z</when>
            <gx:coord>10.571 61.270 935</gx:coord>
          </gx:Track>
        </Placemark>
      </Document>
    </kml>"""

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", doc_kml)

    parsed = parse_activity_file(buf.getvalue(), "explore_tur.kmz")
    assert parsed["device_name"] == "Garmin Explore KMZ"
    assert parsed["device_type"] == "alpha"
    assert parsed["start_time"].startswith("2026-10-01T08:00:00")
    assert len(parsed["tracks"]) == 2
    assert parsed["tracks"][0]["track_role"] == "handler"
    assert parsed["tracks"][1]["track_role"] == "dog"
    assert len(parsed["tracks"][0]["waypoints"]) == 1
    assert parsed["tracks"][0]["waypoints"][0]["name"] == "Slipp"
    assert parsed["distance_m"] > 300
    assert parsed["duration_sec"] == 300.0


def test_parse_explore_folder_point_timestamps_merged_into_linestring():
    mapdata_kml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <kml xmlns="http://www.opengis.net/kml/2.2">
      <Document>
        <Folder>
          <name>Tur</name>
          <Placemark>
            <name />
            <TimeStamp><when>2026-09-10T04:00:00Z</when></TimeStamp>
            <Point><coordinates>10.420000,59.830000,130.0</coordinates></Point>
          </Placemark>
          <Placemark>
            <name />
            <TimeStamp><when>2026-09-10T04:00:30Z</when></TimeStamp>
            <Point><coordinates>10.421000,59.830000,132.0</coordinates></Point>
          </Placemark>
          <Placemark>
            <name>Slipp</name>
            <TimeStamp><when>2026-09-10T04:01:00Z</when></TimeStamp>
            <Point><coordinates>10.422000,59.830000,134.0</coordinates></Point>
          </Placemark>
          <Placemark>
            <name>Hovedspor</name>
            <LineString>
              <coordinates>10.420000,59.830000,130.0 10.421000,59.830000,132.0 10.422000,59.830000,134.0</coordinates>
            </LineString>
          </Placemark>
        </Folder>
      </Document>
    </kml>"""

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mapdata.kml", mapdata_kml)

    parsed = parse_activity_file(buf.getvalue(), "explore_folder.kmz")
    assert len(parsed["tracks"]) == 1
    trk = parsed["tracks"][0]
    assert parsed["duration_sec"] == 60.0
    assert parsed["avg_speed_mps"] > 1.0
    assert trk["points"][1]["speed_mps"] > 1.0
    assert trk["points"][0]["time"].startswith("2026-09-10T04:00:00")
    # Generic unnamed trackpoints merged into the track are not duplicated as waypoints; named POIs remain
    assert len(trk["waypoints"]) == 1
    assert trk["waypoints"][0]["name"] == "Slipp"


def test_parse_kml_preserves_top_level_and_folder_track_order():
    kml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <kml xmlns="http://www.opengis.net/kml/2.2">
      <Document>
        <Placemark>
          <name>Handler Track</name>
          <LineString><coordinates>10.55,61.26,860 10.56,61.27,910</coordinates></LineString>
        </Placemark>
        <Folder>
          <name>Dogs</name>
          <Placemark>
            <name>Birk Dog</name>
            <LineString><coordinates>10.55,61.26,860 10.57,61.28,940</coordinates></LineString>
          </Placemark>
        </Folder>
      </Document>
    </kml>"""
    parsed = parse_kml_bytes(kml, "order.kml")
    assert [t["track_name"] for t in parsed["tracks"]] == ["Handler Track", "Birk Dog"]


def test_parse_kmz_retains_waypoints_from_trackless_kml():
    track_kml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <kml xmlns="http://www.opengis.net/kml/2.2">
      <Document>
        <Placemark>
          <name>Main</name>
          <LineString><coordinates>10.55,61.26,860 10.56,61.27,910</coordinates></LineString>
        </Placemark>
      </Document>
    </kml>"""
    wpt_kml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <kml xmlns="http://www.opengis.net/kml/2.2">
      <Document>
        <Placemark><name>Camp</name><Point><coordinates>10.55,61.26,860</coordinates></Point></Placemark>
      </Document>
    </kml>"""

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", track_kml)
        zf.writestr("waypoints.kml", wpt_kml)

    parsed = parse_activity_file(buf.getvalue(), "split.kmz")
    assert len(parsed["tracks"]) == 1
    assert any(w["name"] == "Camp" for w in parsed["tracks"][0]["waypoints"])


def test_parse_kml_does_not_turn_timestamped_poi_folder_into_track():
    kml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <kml xmlns="http://www.opengis.net/kml/2.2">
      <Document>
        <Folder>
          <name>Waypoints</name>
          <Placemark>
            <name>Parking</name>
            <TimeStamp><when>2026-09-10T04:00:00Z</when></TimeStamp>
            <Point><coordinates>10.420,59.830,100</coordinates></Point>
          </Placemark>
          <Placemark>
            <name>Summit</name>
            <TimeStamp><when>2026-09-10T05:30:00Z</when></TimeStamp>
            <Point><coordinates>10.450,59.850,450</coordinates></Point>
          </Placemark>
        </Folder>
        <Folder>
          <name>Recorded Route</name>
          <Placemark>
            <name>Main Track</name>
            <LineString><coordinates>10.420,59.830,100 10.435,59.840,280</coordinates></LineString>
          </Placemark>
        </Folder>
      </Document>
    </kml>"""
    parsed = parse_kml_bytes(kml, "poi_first.kml")
    assert len(parsed["tracks"]) == 1
    assert parsed["tracks"][0]["track_name"] == "Main Track"
    wpt_names = {w["name"] for w in parsed["tracks"][0]["waypoints"]}
    assert {"Parking", "Summit"} <= wpt_names
