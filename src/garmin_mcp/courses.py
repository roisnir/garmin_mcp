"""
Course management functions for Garmin Connect MCP Server.

Adds support for uploading GPX files as Garmin Connect Courses, listing courses,
getting detailed course waypoints/metadata, downloading course GPX files, and deleting courses.
"""

import datetime
from decimal import Decimal
import io
import json
import math
import sys
from typing import Any, Dict, Optional
from xml.sax.saxutils import escape

from garmin_mcp import user_files

# The garmin_client will be set by the main file
garmin_client = None


def configure(client):
    """Configure the module with the Garmin client instance"""
    global garmin_client
    garmin_client = client


def _gpx_decimal(value: Any) -> str:
    """GPX uses xsd:decimal; expand exponent notation without rounding."""
    return format(Decimal(str(value)), "f")


def _first_present(data: Dict[str, Any], primary: str, fallback: str) -> Any:
    """Use the primary API field when present, including an explicit zero."""
    value = data.get(primary)
    return data.get(fallback) if value is None else value


_EARTH_RADIUS_M = 6371000.0


def _haversine(p1: Dict[str, float], p2: Dict[str, float]) -> float:
    lat1, lon1 = math.radians(p1["latitude"]), math.radians(p1["longitude"])
    lat2, lon2 = math.radians(p2["latitude"]), math.radians(p2["longitude"])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * _EARTH_RADIUS_M * math.asin(math.sqrt(a))


def _initial_bearing(p1: Dict[str, float], p2: Dict[str, float]) -> float:
    lat1, lat2 = math.radians(p1["latitude"]), math.radians(p2["latitude"])
    dlon = math.radians(p2["longitude"] - p1["longitude"])
    x = math.sin(dlon) * math.cos(lat2)
    y = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    initial_bearing = math.atan2(x, y)
    initial_bearing = math.degrees(initial_bearing)
    return (initial_bearing + 360) % 360


# Garmin Connect activity typeIds (see get_activity_types).
_ACTIVITY_TYPE_IDS = {
    "running": 1,
    "cycling": 2,
    "hiking": 3,
    "walking": 9,
    "trail_running": 6,
    "mountain_biking": 5,
    "road_biking": 10,
    "gravel_cycling": 143,
}

# Largest GPX a client may send in one call, in bytes.
_MAX_GPX_CONTENT = 5 * 1024 * 1024


def _build_course_payload(
    parsed_skeleton: Dict[str, Any],
    course_name: str,
    activity_type_id: int,
    description: Optional[str] = None,
) -> Dict[str, Any]:
    geo_points = parsed_skeleton.get("geoPoints", [])
    if not geo_points:
        raise ValueError("GPX parsed skeleton contains no geoPoints")

    total_distance = 0.0
    for i in range(1, len(geo_points)):
        total_distance += _haversine(geo_points[i - 1], geo_points[i])

    for p in geo_points:
        if p.get("elevation") is None:
            p["elevation"] = 0.0

    lats = [p["latitude"] for p in geo_points]
    lons = [p["longitude"] for p in geo_points]

    bbox = {
        "center": {
            "latitude": (min(lats) + max(lats)) / 2,
            "longitude": (min(lons) + max(lons)) / 2,
        },
        "lowerLeft": {"latitude": min(lats), "longitude": min(lons)},
        "upperRight": {"latitude": max(lats), "longitude": max(lons)},
        "lowerLeftLatIsSet": True,
        "lowerLeftLongIsSet": True,
        "upperRightLatIsSet": True,
        "upperRightLongIsSet": True,
    }

    start_point = {
        "latitude": geo_points[0]["latitude"],
        "longitude": geo_points[0]["longitude"],
        "elevation": geo_points[0].get("elevation") or 0.0,
        "distance": None,
        "timestamp": None,
    }

    bearing = _initial_bearing(geo_points[0], geo_points[-1])

    return {
        "courseName": course_name,
        "description": description,
        "openStreetMap": False,
        "matchedToSegments": False,
        "userProfilePk": None,
        "userGroupPk": None,
        "rulePK": 2,  # private
        "geoRoutePk": None,
        "sourceTypeId": 3,  # GPX
        "sourcePk": None,
        "distanceMeter": total_distance,
        "elevationGainMeter": 0.0,
        "elevationLossMeter": 0.0,
        "startPoint": start_point,
        "coursePoints": [],
        "boundingBox": bbox,
        "hasShareableEvent": False,
        "hasTurnDetectionDisabled": False,
        "activityTypePk": activity_type_id,
        "virtualPartnerId": None,
        "includeLaps": False,
        "elapsedSeconds": None,
        "startBearing": bearing,
        "endBearing": None,
        "geoPoints": geo_points,
    }


def _course_preview(client: Any, course_id: int) -> Dict[str, Any]:
    """Build a compact preview of a course before deleting it."""
    preview: Dict[str, Any] = {"course_id": course_id}

    course = None
    try:
        course = client.client.connectapi(f"/course-service/course/{course_id}")
    except Exception:
        course = None

    if not (isinstance(course, dict) and course):
        # Fall back to the course list if the details call fails.
        try:
            items = client.client.connectapi("/course-service/course")
        except Exception:
            items = None
        if not isinstance(items, list):
            return preview
        course = next(
            (
                item
                for item in items
                if isinstance(item, dict) and str(item.get("courseId")) == str(course_id)
            ),
            None,
        )
        if course is None:
            return preview

    activity_type = course.get("activityType")
    activity_type = activity_type if isinstance(activity_type, dict) else {}
    preview.update(
        {
            "name": course.get("courseName"),
            "activity": activity_type.get("typeKey"),
            "distance_m": course.get("distanceInMeters") or course.get("distanceMeter"),
            "created": course.get("createdDateFormatted"),
        }
    )
    return {key: value for key, value in preview.items() if value is not None}


def register_tools(app):
    """Register course management tools"""

    @app.tool()
    async def get_courses() -> str:
        """List all courses saved on Garmin Connect.

        Returns a curated list of courses with id, name, distance, activity type
        and creation date.
        """
        try:
            data = garmin_client.client.connectapi("/course-service/course")

            if not isinstance(data, list):
                return json.dumps(data, indent=2)

            curated = [
                {
                    "course_id": c.get("courseId"),
                    "name": c.get("courseName"),
                    "distance_m": c.get("distanceInMeters"),
                    "elevation_gain_m": c.get("elevationGainInMeters"),
                    "elevation_loss_m": c.get("elevationLossInMeters"),
                    "activity": (c.get("activityType") or {}).get("typeKey"),
                    "has_pace_band": c.get("hasPaceBand"),
                    "created": c.get("createdDateFormatted"),
                }
                for c in data
            ]
            return json.dumps({"count": len(curated), "courses": curated}, indent=2)
        except Exception as e:
            return f"Error listing courses: {str(e)}"

    @app.tool()
    async def get_course_details(course_id: int) -> str:
        """Get full details of a Garmin Connect course by ID.

        Returns course metadata, elevation gain/loss, total distance,
        and all custom course waypoints (shops, water, food, campgrounds, hazards).

        Args:
            course_id: ID of the course (from get_courses).
        """
        try:
            data = garmin_client.client.connectapi(f"/course-service/course/{course_id}")
            if not isinstance(data, dict):
                return json.dumps(data, indent=2)

            course_points = [
                {
                    "name": cp.get("name"),
                    "type": cp.get("pointType"),
                    "lat": cp.get("lat"),
                    "lon": cp.get("lon"),
                    "distance_m": cp.get("distance"),
                }
                for cp in (data.get("coursePoints") or [])
            ]
            geo_points = data.get("geoPoints") or []

            result = {
                "course_id": data.get("courseId"),
                "name": data.get("courseName"),
                "distance_m": _first_present(data, "distanceInMeters", "distanceMeter"),
                "elevation_gain_m": _first_present(
                    data, "elevationGainInMeters", "elevationGainMeter"
                ),
                "elevation_loss_m": _first_present(
                    data, "elevationLossInMeters", "elevationLossMeter"
                ),
                "activity": (data.get("activityType") or {}).get("typeKey"),
                "waypoints_count": len(course_points),
                "waypoints": course_points,
                "geo_points_count": len(geo_points),
                "url": f"https://connect.{garmin_client.client.domain}/modern/course/{course_id}",
            }
            return json.dumps(result, indent=2)
        except Exception as e:
            return f"Error fetching course details: {str(e)}"

    @app.tool()
    async def download_course_gpx(course_id: int) -> str:
        """Download a Garmin Connect course as a GPX file kept on the server.

        The GPX is rebuilt from the course's track points (lat/lon/elevation)
        and course points (as waypoints); it is not the originally uploaded file.

        The file goes into your own folder on the server, named
        "course-{course_id}.gpx", replacing an earlier download of it. The reply
        gives that file_name, which upload_course accepts as saved_file.

        Args:
            course_id: ID of the course to download.
        """
        try:
            user_files.require_id(course_id)

            data = garmin_client.client.connectapi(f"/course-service/course/{course_id}")
            if not isinstance(data, dict) or not data.get("geoPoints"):
                return f"Error: course {course_id} not found or missing geoPoints."

            name = data.get("courseName") or f"Garmin Course {course_id}"
            geo_points = data.get("geoPoints") or []
            course_points = data.get("coursePoints") or []

            lines = [
                "<?xml version='1.0' encoding='UTF-8'?>",
                "<gpx version='1.1' creator='GarminConnectMCP' xmlns='http://www.topografix.com/GPX/1/1'>",
                "  <metadata>",
                f"    <name>{escape(name)}</name>",
                "  </metadata>",
            ]
            for cp in course_points:
                lat, lon = cp.get("lat"), cp.get("lon")
                if lat is not None and lon is not None:
                    cp_name = cp.get("name") or cp.get("pointType") or "Waypoint"
                    cp_type = cp.get("pointType") or "GENERIC"
                    lines.append(f"  <wpt lat='{_gpx_decimal(lat)}' lon='{_gpx_decimal(lon)}'>")
                    lines.append(f"    <name>{escape(cp_name)}</name>")
                    lines.append(f"    <type>{escape(cp_type)}</type>")
                    lines.append("  </wpt>")

            lines.append("  <trk>")
            lines.append(f"    <name>{escape(name)}</name>")
            lines.append("    <trkseg>")
            for p in geo_points:
                lat = p.get("latitude")
                lon = p.get("longitude")
                ele = p.get("elevation")
                if lat is not None and lon is not None:
                    ele_tag = f"<ele>{_gpx_decimal(ele)}</ele>" if ele is not None else ""
                    lines.append(f"      <trkpt lat='{_gpx_decimal(lat)}' lon='{_gpx_decimal(lon)}'>{ele_tag}</trkpt>")
            lines.append("    </trkseg>")
            lines.append("  </trk>")
            lines.append("</gpx>")

            file_name = user_files.save(
                "course", course_id, "gpx", "\n".join(lines).encode("utf-8")
            )

            return json.dumps(
                {
                    "status": "success",
                    "course_id": course_id,
                    "name": name,
                    "file_name": file_name,
                    "waypoints_count": len(course_points),
                    "track_points_count": len(geo_points),
                },
                indent=2,
            )
        except Exception as e:
            return f"Error downloading course GPX: {str(e)}"

    @app.tool()
    async def upload_course(
        gpx_content: Optional[str] = None,
        saved_file: Optional[str] = None,
        course_name: Optional[str] = None,
        activity_type: str = "running",
        description: Optional[str] = None,
    ) -> str:
        """Upload a GPX route as a Garmin Connect Course.

        The course can then be loaded onto the watch (sync or "Send to Device")
        and used as a navigation course or to build a PacePro strategy.

        Give exactly one of gpx_content or saved_file.

        Args:
            gpx_content: The text of the GPX file itself, up to 5 MB.
            saved_file: The file_name of a GPX you downloaded earlier, such as
                "course-123.gpx" or "activity-456.gpx". Not a path.
            course_name: Override the course name. Defaults to the name parsed
                from the GPX file. Max 128 characters; Garmin rejects longer.
            activity_type: One of running, cycling, hiking, walking, trail_running,
                mountain_biking, road_biking, gravel_cycling. Defaults to running.
            description: Optional description shown on the course detail page.
                Max 512 characters; Garmin rejects longer.
        """
        try:
            if (gpx_content is None) == (saved_file is None):
                return "Error: give exactly one of gpx_content or saved_file."

            activity_type_id = _ACTIVITY_TYPE_IDS.get(activity_type.lower())
            if activity_type_id is None:
                return (
                    f"Error: unknown activity_type '{activity_type}'. "
                    f"Supported: {', '.join(sorted(_ACTIVITY_TYPE_IDS))}."
                )

            if saved_file is not None:
                gpx_bytes = user_files.read_gpx(saved_file)
                upload_name = saved_file
            else:
                gpx_bytes = gpx_content.encode("utf-8")
                upload_name = "course.gpx"
                if len(gpx_bytes) > _MAX_GPX_CONTENT:
                    return "Error: gpx_content is larger than 5 MB."

            # Step 1: parse the GPX server-side
            parsed = garmin_client.client.post(
                "connectapi",
                "/course-service/course/import",
                files={
                    "file": (
                        upload_name,
                        io.BytesIO(gpx_bytes),
                        "application/gpx+xml",
                    )
                },
                api=True,
            )

            effective_name = (
                course_name
                or parsed.get("courseName")
                or (saved_file.removesuffix(".gpx") if saved_file else "Imported course")
            )

            # Step 2: build the create payload and save
            payload = _build_course_payload(
                parsed,
                course_name=effective_name,
                activity_type_id=activity_type_id,
                description=description,
            )

            saved = garmin_client.client.post(
                "connectapi", "/course-service/course", json=payload, api=True,
            )
            return json.dumps(
                {
                    "status": "success",
                    "course_id": saved.get("courseId"),
                    "name": saved.get("courseName"),
                    "distance_m": saved.get("distanceMeter"),
                    "elevation_gain_m": saved.get("elevationGainMeter"),
                    "elevation_loss_m": saved.get("elevationLossMeter"),
                    "activity_type_id": saved.get("activityTypePk"),
                    "url": f"https://connect.{garmin_client.client.domain}/modern/course/{saved.get('courseId')}",
                },
                indent=2,
            )

        except Exception as e:
            return f"Error uploading course: {str(e)}"

    @app.tool()
    async def delete_course(course_id: int, confirm: bool = False) -> str:
        """Delete a course from Garmin Connect.

        This cannot be undone. Call once with confirm=false (the default) to
        preview the course, then call again with confirm=true to delete it.

        Args:
            course_id: ID of the course to delete (get IDs from get_courses).
            confirm: Must be true to actually delete. Default false returns a preview.
        """
        try:
            preview = _course_preview(garmin_client, course_id)
            if not confirm:
                return json.dumps(
                    {
                        "status": "needs_confirmation",
                        "course": preview,
                        "message": (
                            "This permanently deletes the course from Garmin Connect "
                            "and cannot be undone. Call again with confirm=true to proceed."
                        ),
                    },
                    indent=2,
                )

            garmin_client.client.delete(
                "connectapi", f"/course-service/course/{course_id}"
            )
            print(
                "delete_course: deleted course "
                f"{course_id} name={preview.get('name')!r} "
                f"at {datetime.datetime.now(datetime.timezone.utc).isoformat()}",
                file=sys.stderr,
            )
            return json.dumps(
                {
                    "status": "success",
                    "course_id": course_id,
                    "course": preview,
                    "message": f"Course {course_id} deleted",
                },
                indent=2,
            )
        except Exception as e:
            return f"Error deleting course: {str(e)}"

    return app
