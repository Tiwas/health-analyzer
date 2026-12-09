from __future__ import annotations

import gpxpy
import gpxpy.gpx

from ..config import settings


def export_route_to_gpx(
    name: str,
    coordinates: list[list[float]],
    anchors: list[dict] | None = None,
    description: str = "",
) -> str:
    """
    Generate a Garmin/Alpha-compatible GPX 1.1 document containing:
    - <trk> with full sampled coordinates + elevations (for Garmin watches / Alpha track import)
    - <wpt> for named anchor waypoints
    """
    gpx = gpxpy.gpx.GPX()
    gpx.name = name
    gpx.description = description or f"Planned route exported from {settings.app_name}"
    gpx.creator = settings.app_name

    if anchors:
        for idx, anchor in enumerate(anchors):
            wpt = gpxpy.gpx.GPXWaypoint(
                latitude=float(anchor["lat"]),
                longitude=float(anchor["lon"]),
                name=anchor.get("label") or f"WP{idx + 1:02d}",
            )
            gpx.waypoints.append(wpt)

    track = gpxpy.gpx.GPXTrack(name=name)
    segment = gpxpy.gpx.GPXTrackSegment()
    for pt in coordinates:
        if len(pt) < 2:
            continue
        lon, lat = float(pt[0]), float(pt[1])
        ele = float(pt[2]) if len(pt) > 2 and pt[2] is not None else None
        segment.points.append(gpxpy.gpx.GPXTrackPoint(latitude=lat, longitude=lon, elevation=ele))
    track.segments.append(segment)
    gpx.tracks.append(track)

    return gpx.to_xml()
