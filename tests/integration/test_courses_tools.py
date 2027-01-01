"""
Integration tests for the courses module MCP tools.

Covers get_courses, get_course_details, download_course_gpx, upload_course, and delete_course
using FastMCP integration with a mocked Garmin client. No real Garmin account or network access is used.
"""
import json
import xml.etree.ElementTree as ET

import pytest
from mcp.server.fastmcp import FastMCP

from garmin_mcp import courses
from garmin_mcp.courses import _build_course_payload, _haversine


@pytest.fixture
def downloads(monkeypatch, tmp_path):
    """The folder the course tools use in single-user mode."""
    monkeypatch.setenv("GARMIN_MCP_DATA_DIR", str(tmp_path / "data"))
    return tmp_path / "data" / "files" / "local"


@pytest.fixture
def app_with_courses(mock_garmin_client):
    """Create a FastMCP app with the courses tools registered."""
    courses.configure(mock_garmin_client)
    app = FastMCP("Test Courses")
    app = courses.register_tools(app)
    return app


def _result_text(result):
    """Extract the text payload from a FastMCP call_tool result."""
    return result[0][0].text


# --- get_courses ----------------------------------------------------------

@pytest.mark.asyncio
async def test_get_courses_curates_fields(app_with_courses, mock_garmin_client):
    """get_courses curates the raw Garmin list into a compact shape."""
    mock_garmin_client.client.connectapi.return_value = [
        {
            "courseId": 111,
            "courseName": "River Loop",
            "distanceInMeters": 10250.5,
            "elevationGainInMeters": 120.0,
            "elevationLossInMeters": 118.0,
            "activityType": {"typeKey": "running"},
            "hasPaceBand": False,
            "createdDateFormatted": "2024-03-01",
        }
    ]

    result = await app_with_courses.call_tool("get_courses", {})

    data = json.loads(_result_text(result))
    assert data["count"] == 1
    course = data["courses"][0]
    assert course["course_id"] == 111
    assert course["name"] == "River Loop"
    assert course["distance_m"] == 10250.5
    assert course["activity"] == "running"
    mock_garmin_client.client.connectapi.assert_called_once_with("/course-service/course")


@pytest.mark.asyncio
async def test_get_courses_empty(app_with_courses, mock_garmin_client):
    """An empty course list returns count 0 and an empty list."""
    mock_garmin_client.client.connectapi.return_value = []

    result = await app_with_courses.call_tool("get_courses", {})

    data = json.loads(_result_text(result))
    assert data["count"] == 0
    assert data["courses"] == []


@pytest.mark.asyncio
async def test_get_courses_error_is_caught(app_with_courses, mock_garmin_client):
    """A client error is surfaced as a clean message, not a traceback."""
    mock_garmin_client.client.connectapi.side_effect = Exception("boom")

    result = await app_with_courses.call_tool("get_courses", {})

    assert "Error listing courses" in _result_text(result)


# --- get_course_details ---------------------------------------------------

@pytest.mark.asyncio
async def test_get_course_details_success(app_with_courses, mock_garmin_client):
    """get_course_details returns full course structure with custom waypoints."""
    mock_garmin_client.client.connectapi.return_value = {
        "courseId": 777,
        "courseName": "Bikepack Day 1",
        "distanceInMeters": 45000.0,
        "elevationGainInMeters": 350.0,
        "elevationLossInMeters": 300.0,
        "activityType": {"typeKey": "gravel_cycling"},
        "coursePoints": [
            {
                "name": "Water Fountain",
                "pointType": "WATER",
                "lat": 52.2,
                "lon": 21.0,
                "distance": 12000.0,
            }
        ],
        "geoPoints": [
            {"latitude": 52.1, "longitude": 20.9},
            {"latitude": 52.2, "longitude": 21.0},
        ],
    }

    result = await app_with_courses.call_tool("get_course_details", {"course_id": 777})

    data = json.loads(_result_text(result))
    assert data["course_id"] == 777
    assert data["name"] == "Bikepack Day 1"
    assert data["distance_m"] == 45000.0
    assert data["waypoints_count"] == 1
    assert data["waypoints"][0]["type"] == "WATER"
    assert data["geo_points_count"] == 2
    mock_garmin_client.client.connectapi.assert_called_once_with("/course-service/course/777")


@pytest.mark.asyncio
async def test_get_course_details_preserves_explicit_zero_metrics(
    app_with_courses, mock_garmin_client
):
    """Explicit zero metrics must not fall through to stale legacy fields."""
    mock_garmin_client.client.connectapi.return_value = {
        "courseId": 780,
        "courseName": "Single Point",
        "distanceInMeters": 0.0,
        "distanceMeter": 123.0,
        "elevationGainInMeters": 0.0,
        "elevationGainMeter": 4.0,
        "elevationLossInMeters": 0.0,
        "elevationLossMeter": 5.0,
        "coursePoints": [],
        "geoPoints": [{"latitude": 52.1, "longitude": 20.9}],
    }

    result = await app_with_courses.call_tool("get_course_details", {"course_id": 780})

    data = json.loads(_result_text(result))
    assert data["distance_m"] == 0.0
    assert data["elevation_gain_m"] == 0.0
    assert data["elevation_loss_m"] == 0.0


@pytest.mark.asyncio
async def test_get_course_details_treats_null_course_points_as_empty(
    app_with_courses, mock_garmin_client
):
    """A course with no waypoints still returns its valid geo-point count."""
    mock_garmin_client.client.connectapi.return_value = {
        "courseId": 778,
        "courseName": "Track Only",
        "coursePoints": None,
        "geoPoints": [
            {"latitude": 52.1, "longitude": 20.9},
            {"latitude": 52.2, "longitude": 21.0},
        ],
    }

    result = await app_with_courses.call_tool("get_course_details", {"course_id": 778})

    data = json.loads(_result_text(result))
    assert data["waypoints_count"] == 0
    assert data["waypoints"] == []
    assert data["geo_points_count"] == 2


@pytest.mark.asyncio
async def test_get_course_details_treats_null_geo_points_as_empty(
    app_with_courses, mock_garmin_client
):
    """A course with no route points reports zero geo points cleanly."""
    mock_garmin_client.client.connectapi.return_value = {
        "courseId": 779,
        "courseName": "Metadata Only",
        "coursePoints": None,
        "geoPoints": None,
    }

    result = await app_with_courses.call_tool("get_course_details", {"course_id": 779})

    data = json.loads(_result_text(result))
    assert data["waypoints_count"] == 0
    assert data["geo_points_count"] == 0


@pytest.mark.asyncio
async def test_get_course_details_error_is_caught(app_with_courses, mock_garmin_client):
    """Client error in get_course_details is caught cleanly."""
    mock_garmin_client.client.connectapi.side_effect = Exception("Not found")

    result = await app_with_courses.call_tool("get_course_details", {"course_id": 999})

    assert "Error fetching course details" in _result_text(result)


# --- download_course_gpx ---------------------------------------------------

@pytest.mark.asyncio
async def test_download_course_gpx_expands_small_numbers_to_decimal(
    app_with_courses, mock_garmin_client, downloads
):
    """GPX 1.1 lat/lon/elevation are xsd:decimal, which excludes exponents."""
    mock_garmin_client.client.connectapi.return_value = {
        "courseName": "Near the equator and prime meridian",
        "geoPoints": [{"latitude": 0.00005, "longitude": -0.00005, "elevation": 0.000001}],
        "coursePoints": [{"lat": -0.00000001, "lon": 0.00000001}],
    }
    path = downloads / "course-888.gpx"
    result = await app_with_courses.call_tool(
        "download_course_gpx", {"course_id": 888}
    )
    assert json.loads(_result_text(result))["status"] == "success"
    ns = {"gpx": "http://www.topografix.com/GPX/1/1"}
    root = ET.parse(path).getroot()
    waypoint = root.find("gpx:wpt", ns)
    point = root.find("gpx:trk/gpx:trkseg/gpx:trkpt", ns)
    assert waypoint.attrib == {"lat": "-0.00000001", "lon": "0.00000001"}
    assert point.attrib == {"lat": "0.00005", "lon": "-0.00005"}
    assert point.find("gpx:ele", ns).text == "0.000001"


@pytest.mark.asyncio
async def test_download_course_gpx_success(app_with_courses, mock_garmin_client, downloads):
    """download_course_gpx formats a valid GPX 1.1 file and writes to disk."""
    mock_garmin_client.client.connectapi.return_value = {
        "courseId": 888,
        "courseName": "Mountain Pass",
        "geoPoints": [
            {"latitude": 46.1, "longitude": 8.1, "elevation": 1200.0},
            {"latitude": 46.2, "longitude": 8.2, "elevation": 1400.0},
        ],
        "coursePoints": [
            {"name": "Summit Rest", "pointType": "SUMMIT", "lat": 46.2, "lon": 8.2}
        ],
    }

    out_file = downloads / "course-888.gpx"
    result = await app_with_courses.call_tool(
        "download_course_gpx", {"course_id": 888}
    )

    data = json.loads(_result_text(result))
    assert data["status"] == "success"
    assert data["course_id"] == 888
    assert data["waypoints_count"] == 1
    assert data["track_points_count"] == 2
    assert data["file_name"] == "course-888.gpx"
    assert str(downloads) not in _result_text(result)
    assert out_file.is_file()

    with open(out_file, "r", encoding="utf-8") as f:
        content = f.read()

    assert "<gpx version='1.1'" in content
    assert "<name>Mountain Pass</name>" in content
    assert "<wpt lat='46.2' lon='8.2'>" in content
    assert "<name>Summit Rest</name>" in content
    assert "<trkpt lat='46.1' lon='8.1'><ele>1200.0</ele></trkpt>" in content


@pytest.mark.asyncio
async def test_download_course_gpx_escapes_xml_special_characters(
    app_with_courses, mock_garmin_client, downloads
):
    """Names containing &, < or > still produce well-formed GPX."""
    mock_garmin_client.client.connectapi.return_value = {
        "courseId": 891,
        "courseName": "Rock & Roll <Loop>",
        "geoPoints": [
            {"latitude": 46.1, "longitude": 8.1, "elevation": 1200.0},
            {"latitude": 46.2, "longitude": 8.2, "elevation": 1400.0},
        ],
        "coursePoints": [
            {"name": "Café & Water", "pointType": "WATER", "lat": 46.2, "lon": 8.2}
        ],
    }
    out_file = downloads / "course-891.gpx"

    result = await app_with_courses.call_tool(
        "download_course_gpx", {"course_id": 891}
    )

    data = json.loads(_result_text(result))
    assert data["status"] == "success"
    assert data["name"] == "Rock & Roll <Loop>"

    ns = {"gpx": "http://www.topografix.com/GPX/1/1"}
    root = ET.parse(out_file).getroot()
    assert root.find("gpx:metadata/gpx:name", ns).text == "Rock & Roll <Loop>"
    assert root.find("gpx:trk/gpx:name", ns).text == "Rock & Roll <Loop>"
    assert root.find("gpx:wpt/gpx:name", ns).text == "Café & Water"
    assert root.find("gpx:wpt/gpx:type", ns).text == "WATER"
    assert len(root.findall("gpx:trk/gpx:trkseg/gpx:trkpt", ns)) == 2


@pytest.mark.asyncio
async def test_download_course_gpx_null_course_name_uses_default(
    app_with_courses, mock_garmin_client, downloads
):
    """A null courseName falls back to a default instead of writing 'None'."""
    mock_garmin_client.client.connectapi.return_value = {
        "courseId": 892,
        "courseName": None,
        "geoPoints": [{"latitude": 46.1, "longitude": 8.1, "elevation": None}],
        "coursePoints": [{"name": None, "pointType": None, "lat": 46.1, "lon": 8.1}],
    }
    out_file = downloads / "course-892.gpx"

    result = await app_with_courses.call_tool(
        "download_course_gpx", {"course_id": 892}
    )

    data = json.loads(_result_text(result))
    assert data["name"] == "Garmin Course 892"
    content = out_file.read_text(encoding="utf-8")
    assert "None" not in content

    ns = {"gpx": "http://www.topografix.com/GPX/1/1"}
    root = ET.fromstring(content)
    assert root.find("gpx:metadata/gpx:name", ns).text == "Garmin Course 892"
    assert root.find("gpx:wpt/gpx:name", ns).text == "Waypoint"
    assert root.find("gpx:wpt/gpx:type", ns).text == "GENERIC"


@pytest.mark.asyncio
async def test_download_course_gpx_preserves_track_when_course_points_are_null(
    app_with_courses, mock_garmin_client, downloads
):
    """Null waypoints do not prevent exporting the valid track."""
    mock_garmin_client.client.connectapi.return_value = {
        "courseId": 889,
        "courseName": "Track Only",
        "geoPoints": [
            {"latitude": 46.1, "longitude": 8.1, "elevation": 1200.0},
            {"latitude": 46.2, "longitude": 8.2, "elevation": 1400.0},
        ],
        "coursePoints": None,
    }
    out_file = downloads / "course-889.gpx"

    result = await app_with_courses.call_tool(
        "download_course_gpx", {"course_id": 889}
    )

    data = json.loads(_result_text(result))
    assert data["status"] == "success"
    assert data["waypoints_count"] == 0
    assert data["track_points_count"] == 2
    assert "<trkpt lat='46.1' lon='8.1'><ele>1200.0</ele></trkpt>" in (
        open(out_file, encoding="utf-8").read()
    )


@pytest.mark.asyncio
async def test_download_course_gpx_reports_null_geo_points_without_writing(
    app_with_courses, mock_garmin_client, downloads
):
    """Null geo points are reported as missing route data, not iterated."""
    mock_garmin_client.client.connectapi.return_value = {
        "courseId": 890,
        "courseName": "Metadata Only",
        "geoPoints": None,
        "coursePoints": None,
    }
    out_file = downloads / "course-890.gpx"

    result = await app_with_courses.call_tool(
        "download_course_gpx", {"course_id": 890}
    )

    assert "Error: course 890 not found or missing geoPoints" in _result_text(result)
    assert not out_file.exists()


@pytest.mark.asyncio
async def test_download_course_gpx_missing_course(app_with_courses, mock_garmin_client):
    """Missing course surfaces a clean error message."""
    mock_garmin_client.client.connectapi.return_value = {}

    result = await app_with_courses.call_tool("download_course_gpx", {"course_id": 404})

    assert "Error: course 404 not found" in _result_text(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("course_id", [0, -5])
async def test_download_course_gpx_refuses_non_positive_ids(
    app_with_courses, mock_garmin_client, downloads, course_id
):
    result = await app_with_courses.call_tool(
        "download_course_gpx", {"course_id": course_id}
    )

    assert "positive whole numbers" in _result_text(result)
    mock_garmin_client.client.connectapi.assert_not_called()
    assert not downloads.exists()


_TRACK_ONLY_COURSE = {
    "courseId": 893,
    "courseName": "Track Only",
    "geoPoints": [{"latitude": 46.1, "longitude": 8.1, "elevation": 1200.0}],
    "coursePoints": None,
}


# --- upload_course --------------------------------------------------------

_GPX = "<gpx><trk><trkseg></trkseg></trk></gpx>"
_PARSED = {
    "courseName": None,
    "geoPoints": [
        {"latitude": 40.0, "longitude": -105.0, "elevation": 1600.0},
        {"latitude": 40.01, "longitude": -105.01, "elevation": 1610.0},
    ],
}


def _uploaded_file(mock_garmin_client):
    """(name, contents) of the GPX sent to Garmin's import endpoint."""
    name, stream, _ = mock_garmin_client.client.post.call_args_list[0].kwargs["files"]["file"]
    return name, stream.getvalue()


@pytest.mark.asyncio
async def test_upload_course_from_content(app_with_courses, mock_garmin_client, downloads):
    mock_garmin_client.client.post.side_effect = [dict(_PARSED), {"courseId": 1}]

    result = await app_with_courses.call_tool("upload_course", {"gpx_content": _GPX})

    assert json.loads(_result_text(result))["status"] == "success"
    assert _uploaded_file(mock_garmin_client) == ("course.gpx", _GPX.encode())
    created = mock_garmin_client.client.post.call_args_list[1].kwargs["json"]
    assert created["courseName"] == "Imported course"


@pytest.mark.asyncio
async def test_upload_course_from_an_earlier_download(
    app_with_courses, mock_garmin_client, downloads
):
    mock_garmin_client.client.connectapi.return_value = dict(_TRACK_ONLY_COURSE)
    downloaded = await app_with_courses.call_tool("download_course_gpx", {"course_id": 893})
    file_name = json.loads(_result_text(downloaded))["file_name"]
    mock_garmin_client.client.post.side_effect = [dict(_PARSED), {"courseId": 1}]

    result = await app_with_courses.call_tool("upload_course", {"saved_file": file_name})

    assert json.loads(_result_text(result))["status"] == "success"
    assert _uploaded_file(mock_garmin_client) == (
        "course-893.gpx", (downloads / "course-893.gpx").read_bytes()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "saved_file",
    [
        "/etc/passwd",
        "{outside}",
        "../secret.gpx",
        "../../secret.gpx",
        "secret.gpx",
        "activity-1.fit",
        "course-404.gpx",
    ],
)
async def test_upload_course_reads_only_the_users_own_downloads(
    app_with_courses, mock_garmin_client, downloads, tmp_path, saved_file
):
    outside = tmp_path / "secret.gpx"
    outside.write_text(_GPX)

    result = await app_with_courses.call_tool(
        "upload_course", {"saved_file": saved_file.format(outside=outside)}
    )

    assert _result_text(result).startswith("Error uploading course:")
    assert str(downloads) not in _result_text(result)
    mock_garmin_client.client.post.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments", [{}, {"gpx_content": _GPX, "saved_file": "course-1.gpx"}]
)
async def test_upload_course_takes_exactly_one_input(
    app_with_courses, mock_garmin_client, downloads, arguments
):
    result = await app_with_courses.call_tool("upload_course", arguments)

    assert "exactly one of gpx_content or saved_file" in _result_text(result)
    mock_garmin_client.client.post.assert_not_called()


@pytest.mark.asyncio
# Short ids: pytest would otherwise put the whole payload in the test's name.
@pytest.mark.parametrize(
    "content",
    ["x" * (5 * 1024 * 1024 + 1), "é" * (3 * 1024 * 1024)],
    ids=["one-byte-over", "over-in-bytes-not-characters"],
)
async def test_upload_course_limits_content_to_5_mb(
    app_with_courses, mock_garmin_client, content
):
    result = await app_with_courses.call_tool("upload_course", {"gpx_content": content})

    assert "larger than 5 MB" in _result_text(result)
    mock_garmin_client.client.post.assert_not_called()


@pytest.mark.asyncio
async def test_upload_course_rejects_unknown_activity_type(
    app_with_courses, mock_garmin_client
):
    """Unknown activity_type strings are rejected with supported list."""
    result = await app_with_courses.call_tool(
        "upload_course",
        {"gpx_content": _GPX, "activity_type": "paragliding"},
    )

    assert "unknown activity_type 'paragliding'" in _result_text(result)
    mock_garmin_client.client.post.assert_not_called()


@pytest.mark.asyncio
async def test_upload_course_success(app_with_courses, mock_garmin_client):
    """Valid GPX file triggers step 1 import and step 2 save, returning metadata."""
    mock_garmin_client.client.post.side_effect = [
        # Step 1: /course-service/course/import response skeleton
        {
            "courseName": "River Loop",
            "geoPoints": [
                {"latitude": 40.0, "longitude": -105.0, "elevation": 1600.0},
                {"latitude": 40.01, "longitude": -105.01, "elevation": 1610.0},
            ],
        },
        # Step 2: /course-service/course save response
        {
            "courseId": 999,
            "courseName": "River Loop",
            "distanceMeter": 1250.0,
            "elevationGainMeter": 10.0,
            "elevationLossMeter": 0.0,
            "activityTypePk": 1,
        },
    ]

    result = await app_with_courses.call_tool(
        "upload_course",
        {
            "gpx_content": _GPX,
            "course_name": "River Loop",
            "activity_type": "running",
        },
    )

    data = json.loads(_result_text(result))
    assert data["status"] == "success"
    assert data["course_id"] == 999
    assert data["name"] == "River Loop"
    assert data["activity_type_id"] == 1
    assert "course/999" in data["url"]

    # Two-step flow: POST /import then POST /course.
    assert mock_garmin_client.client.post.call_count == 2
    import_call, create_call = mock_garmin_client.client.post.call_args_list
    assert import_call.args[1] == "/course-service/course/import"
    assert create_call.args[1] == "/course-service/course"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "activity_type,type_id",
    [
        ("running", 1),
        ("cycling", 2),
        ("hiking", 3),
        ("walking", 9),
        ("mountain_biking", 5),
        ("trail_running", 6),
        ("road_biking", 10),
        ("gravel_cycling", 143),
    ],
)
async def test_upload_course_posts_garmin_activity_type_id(
    app_with_courses, mock_garmin_client, activity_type, type_id
):
    """Each supported activity_type maps to Garmin's real activity typeId."""
    mock_garmin_client.client.post.side_effect = [
        {
            "courseName": "Route",
            "geoPoints": [
                {"latitude": 40.0, "longitude": -105.0, "elevation": 1600.0},
                {"latitude": 40.01, "longitude": -105.01, "elevation": 1610.0},
            ],
        },
        {"courseId": 1000, "courseName": "Route", "activityTypePk": type_id},
    ]

    result = await app_with_courses.call_tool(
        "upload_course",
        {"gpx_content": _GPX, "activity_type": activity_type},
    )

    assert json.loads(_result_text(result))["status"] == "success"
    create_call = mock_garmin_client.client.post.call_args_list[1]
    assert create_call.kwargs["json"]["activityTypePk"] == type_id


# --- delete_course --------------------------------------------------------

@pytest.mark.asyncio
async def test_delete_course_requires_confirmation(app_with_courses, mock_garmin_client):
    """delete_course returns a preview and deletes nothing unless confirm=true."""
    mock_garmin_client.client.connectapi.return_value = {
        "courseId": 555,
        "courseName": "River Loop",
        "distanceMeter": 10250.5,
        "activityType": {"typeKey": "running"},
    }

    result = await app_with_courses.call_tool("delete_course", {"course_id": 555})

    data = json.loads(_result_text(result))
    assert data["status"] == "needs_confirmation"
    assert data["course"]["name"] == "River Loop"
    assert data["course"]["distance_m"] == 10250.5
    mock_garmin_client.client.connectapi.assert_called_once_with("/course-service/course/555")
    mock_garmin_client.client.delete.assert_not_called()


@pytest.mark.asyncio
async def test_delete_course_success(app_with_courses, mock_garmin_client):
    """delete_course with confirm=true hits the right endpoint and reports success."""
    mock_garmin_client.client.connectapi.return_value = {
        "courseId": 555,
        "courseName": "River Loop",
    }

    result = await app_with_courses.call_tool(
        "delete_course", {"course_id": 555, "confirm": True}
    )

    data = json.loads(_result_text(result))
    assert data["status"] == "success"
    assert data["course_id"] == 555
    assert data["course"]["name"] == "River Loop"
    mock_garmin_client.client.delete.assert_called_once_with(
        "connectapi", "/course-service/course/555"
    )


@pytest.mark.asyncio
async def test_delete_course_error_is_caught(app_with_courses, mock_garmin_client):
    """A client error is surfaced as a clean message, not a traceback."""
    mock_garmin_client.client.connectapi.return_value = {"courseId": 555}
    mock_garmin_client.client.delete.side_effect = Exception("nope")

    result = await app_with_courses.call_tool(
        "delete_course", {"course_id": 555, "confirm": True}
    )

    assert "Error deleting course" in _result_text(result)


# --- pure helpers ---------------------------------------------------------

def test_build_course_payload_computes_distance_and_defaults():
    """Distances accumulate, missing elevation defaults to 0, bbox is derived."""
    parsed = {
        "geoPoints": [
            {"latitude": 40.0, "longitude": -105.0, "elevation": 1600.0},
            {"latitude": 40.0, "longitude": -105.0, "elevation": None},
        ],
    }

    payload = _build_course_payload(parsed, "X", 1, None)

    assert payload["courseName"] == "X"
    assert payload["activityTypePk"] == 1
    # Identical points -> zero total distance.
    assert payload["distanceMeter"] == 0.0
    # Missing elevation is backfilled to 0.0.
    assert payload["geoPoints"][1]["elevation"] == 0.0
    assert payload["boundingBox"]["lowerLeft"]["latitude"] == 40.0


def test_build_course_payload_rejects_too_few_points():
    """A GPX skeleton without geoPoints raises ValueError."""
    with pytest.raises(ValueError, match="no geoPoints"):
        _build_course_payload({}, "X", 1, None)
