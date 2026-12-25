"""Integration tests for the update_workout tool, with a mocked Garmin client."""
import copy
import datetime
import json
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from garminconnect import GarminConnectConnectionError
from mcp.server.fastmcp import FastMCP

from garmin_mcp import workouts

WORKOUT_ID = 123456


def _step(order, seconds, step_type_id=3, step_type="interval"):
    return {
        "type": "ExecutableStepDTO",
        "stepOrder": order,
        "stepType": {"stepTypeId": step_type_id, "stepTypeKey": step_type},
        "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"},
        "endConditionValue": seconds,
        "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"},
    }


def _workout(steps, name="Tempo", **extra):
    sport = {"sportTypeId": 1, "sportTypeKey": "running"}
    return {
        "workoutName": name,
        "sportType": sport,
        "workoutSegments": [
            {"segmentOrder": 1, "sportType": sport, "workoutSteps": steps}
        ],
        **extra,
    }


def _stored(steps, name="Tempo"):
    """A workout as Garmin returns it, with server-side fields."""
    stored_steps = [
        {**step, "stepId": 900 + i, "endConditionValue": float(step["endConditionValue"])}
        for i, step in enumerate(copy.deepcopy(steps))
    ]
    return _workout(
        stored_steps,
        name,
        workoutId=WORKOUT_ID,
        ownerId=80653452,
        author={"userProfilePk": 80653452},
    )


def _calendar(*entries):
    return {
        "data": {
            "workoutScheduleSummariesScalar": [
                {"workoutId": workout_id, "scheduleDate": date}
                for workout_id, date in entries
            ]
        }
    }


@pytest.fixture
def client():
    mock = Mock()
    mock.get_workout_by_id.return_value = _stored([_step(1, 300)])
    mock.query_garmin_graphql.return_value = _calendar()
    mock.update_workout.return_value = {}
    return mock


async def _update(client, workout_data, **arguments):
    workouts.configure(client)
    app = workouts.register_tools(FastMCP("Test Workouts"))
    result = await app.call_tool(
        "update_workout",
        {"workout_id": WORKOUT_ID, "workout_data": workout_data, **arguments},
    )
    return json.loads(result[0][0].text)


def _assert_nothing_written(client):
    client.update_workout.assert_not_called()
    client.upload_workout.assert_not_called()
    client.client.put.assert_not_called()
    client.client.post.assert_not_called()


@pytest.mark.asyncio
async def test_without_confirm_nothing_is_written(client):
    result = await _update(client, _workout([_step(1, 240)]))

    assert result["status"] == "needs_confirmation"
    _assert_nothing_written(client)


@pytest.mark.asyncio
async def test_confirm_writes_once_keeping_id_and_ownership(client):
    new = _workout(
        [_step(1, 240)], "Faster", workoutId=999, ownerId=1, author={"userProfilePk": 1}
    )

    result = await _update(client, new, confirm=True)

    assert result["status"] == "success"
    assert result["workout_id"] == WORKOUT_ID
    client.update_workout.assert_called_once()
    workout_id, body = client.update_workout.call_args.args
    assert workout_id == WORKOUT_ID
    assert body["workoutId"] == WORKOUT_ID
    assert body["ownerId"] == 80653452
    assert body["author"] == {"userProfilePk": 80653452}
    assert body["workoutName"] == "Faster"
    assert body["workoutSegments"] == new["workoutSegments"]
    # Calendar entries are left alone: no upload, schedule or unschedule call.
    client.upload_workout.assert_not_called()
    client.client.post.assert_not_called()
    client.client.delete.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [False, True])
@pytest.mark.parametrize(
    "current", [None, {}, Exception("API Error 404")], ids=["none", "empty", "error"]
)
async def test_missing_or_unreadable_workout_is_not_written(client, current, confirm):
    client.get_workout_by_id.side_effect = [current]

    result = await _update(client, _workout([_step(1, 240)]), confirm=confirm)

    assert result["status"] == "error"
    assert result["write_committed"] is False
    _assert_nothing_written(client)


@pytest.mark.asyncio
async def test_invalid_data_is_rejected_before_any_garmin_call(client):
    step = _step(1, 240)
    step["endCondition"] = {"conditionTypeId": 4, "conditionTypeKey": "heart.rate"}

    result = await _update(client, _workout([step]), confirm=True)

    assert result["status"] == "error"
    assert "conditionTypeId" in result["message"]
    client.get_workout_by_id.assert_not_called()
    _assert_nothing_written(client)


@pytest.mark.asyncio
async def test_data_is_normalized_like_upload(client):
    step = _step(1, 240)
    step["targetType"] = {
        "workoutTargetTypeId": 4,
        "workoutTargetTypeKey": "heart.rate.zone",
    }
    step["targetValueOne"] = 2

    await _update(client, _workout([step]), confirm=True)

    body = client.update_workout.call_args.args[1]
    sent = body["workoutSegments"][0]["workoutSteps"][0]
    assert sent["zoneNumber"] == 2
    assert "targetValueOne" not in sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure, committed",
    [("API Error 400 - bad step", False), ("API Error 504 - timeout", "unknown")],
)
async def test_failed_write_says_whether_it_may_have_landed(client, failure, committed):
    client.update_workout.side_effect = GarminConnectConnectionError(failure)

    result = await _update(client, _workout([_step(1, 240)]), confirm=True)

    assert result["status"] == "error"
    assert result["write_committed"] == committed
    client.update_workout.assert_called_once()


def _warmup(order=1):
    return _step(order, 600, step_type_id=1, step_type="warmup")


@pytest.mark.asyncio
async def test_preview_shows_name_and_changed_steps(client):
    client.get_workout_by_id.return_value = _stored([_warmup(), _step(2, 300)])

    result = await _update(client, _workout([_warmup(), _step(2, 240)], "Faster"))

    changes = result["changes"]
    assert changes["name"] == {"before": "Tempo", "after": "Faster"}
    assert changes["added_steps"] == []
    assert changes["removed_steps"] == []
    [changed] = changes["changed_steps"]
    assert changed["before"]["end_condition_value"] == 300
    assert changed["after"]["end_condition_value"] == 240


@pytest.mark.asyncio
async def test_preview_of_inserted_step_does_not_mark_later_steps_changed(client):
    client.get_workout_by_id.return_value = _stored([_step(1, 300)])

    result = await _update(client, _workout([_warmup(), _step(2, 300)]))

    changes = result["changes"]
    assert [s["type"] for s in changes["added_steps"]] == ["warmup"]
    assert changes["changed_steps"] == []
    assert changes["removed_steps"] == []
    assert "name" not in changes


@pytest.mark.asyncio
async def test_preview_shows_removed_steps(client):
    client.get_workout_by_id.return_value = _stored([_warmup(), _step(2, 300)])

    result = await _update(client, _workout([_step(1, 300)]))

    changes = result["changes"]
    assert [s["type"] for s in changes["removed_steps"]] == ["warmup"]
    assert changes["added_steps"] == []
    assert changes["changed_steps"] == []


@pytest.mark.asyncio
async def test_preview_lists_upcoming_dates_of_this_workout(client, monkeypatch):
    monkeypatch.setenv("GARMIN_TZ", "Pacific/Kiritimati")
    today = datetime.datetime.now(ZoneInfo("Pacific/Kiritimati")).date()
    client.query_garmin_graphql.return_value = _calendar(
        (WORKOUT_ID, "2030-01-09"),
        (555, "2030-01-03"),
        (WORKOUT_ID, "2030-01-02"),
        (WORKOUT_ID, "2030-01-02"),
    )

    result = await _update(client, _workout([_step(1, 240)]))

    assert result["upcoming_dates"] == ["2030-01-02", "2030-01-09"]
    assert result["upcoming_dates_affected"] == 2
    query = client.query_garmin_graphql.call_args.args[0]["query"]
    assert f'startDate:"{today.isoformat()}"' in query
    assert f'endDate:"{(today + datetime.timedelta(days=365)).isoformat()}"' in query


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        Exception("API Error 500"),
        None,
        {"data": None},
        {"data": {"workoutScheduleSummariesScalar": None}},
        {"errors": [{"message": "boom"}], "data": {"workoutScheduleSummariesScalar": []}},
    ],
    ids=["error", "none", "null-data", "null-list", "graphql-errors"],
)
async def test_preview_says_date_count_is_unknown_when_lookup_fails(client, response):
    client.query_garmin_graphql.side_effect = [response]

    result = await _update(client, _workout([_step(1, 240)]))

    assert result["status"] == "needs_confirmation"
    assert result["upcoming_dates_affected"] == "unknown"
    assert "upcoming_dates" not in result
    _assert_nothing_written(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "workout_data",
    [
        {"workoutName": "Faster"},
        # the shape of the default get_workout_by_id summary
        {"id": WORKOUT_ID, "name": "Faster", "segments": [{"steps": []}]},
        {k: v for k, v in _workout([_step(1, 240)]).items() if k != "workoutName"},
        {k: v for k, v in _workout([_step(1, 240)]).items() if k != "sportType"},
        {**_workout([]), "workoutSegments": []},
        _workout([]),
    ],
    ids=["name-only", "summary", "no-name", "no-sport", "no-segments", "no-steps"],
)
async def test_incomplete_definition_is_rejected(client, workout_data):
    result = await _update(client, workout_data, confirm=True)

    assert result["status"] == "error"
    assert "complete workout" in result["message"]
    _assert_nothing_written(client)


@pytest.mark.asyncio
async def test_preview_shows_dropped_pool_length(client):
    steps = [_step(1, 300)]
    client.get_workout_by_id.return_value = {
        **_stored(steps),
        "poolLength": 25.0,
        "poolLengthUnit": {"unitId": 1, "unitKey": "meter"},
    }

    result = await _update(client, _workout(steps))

    assert result["changes"]["poolLength"] == {"before": 25.0, "after": None}
    assert result["changes"]["poolLengthUnit"] == {"before": "meter", "after": None}


@pytest.mark.asyncio
async def test_preview_shows_step_moved_to_another_segment(client):
    first, second = _warmup(), _step(2, 300)
    stored = _stored([first])
    stored["workoutSegments"].append(
        {**_stored([second])["workoutSegments"][0], "segmentOrder": 2}
    )
    client.get_workout_by_id.return_value = stored
    new = _workout([first, second])
    new["workoutSegments"].append(
        {**new["workoutSegments"][0], "segmentOrder": 2, "workoutSteps": [_step(3, 60)]}
    )

    changes = (await _update(client, new))["changes"]

    [moved] = changes["changed_steps"]
    assert (moved["before"]["segment"], moved["after"]["segment"]) == (2, 1)
    assert [s["segment"] for s in changes["added_steps"]] == [2]


@pytest.mark.asyncio
async def test_preview_names_dropped_fields_the_step_view_does_not_show(client):
    stored = _stored([_step(1, 300)])
    stored["workoutSegments"][0]["workoutSteps"][0].update(
        preferredEndConditionUnit={"unitKey": "kilometer"},
        # Garmin's empty placeholders are not data
        strokeType={"strokeTypeId": 0, "strokeTypeKey": None, "displayOrder": 0},
        childStepId=None,
    )
    client.get_workout_by_id.return_value = stored

    changes = (await _update(client, _workout([_step(1, 300)])))["changes"]

    [changed] = changes["changed_steps"]
    assert changed["changed_fields"] == ["preferredEndConditionUnit"]


@pytest.mark.asyncio
async def test_preview_of_unchanged_workout_reports_no_changes(client):
    result = await _update(client, _workout([_step(1, 300)]))

    assert result["changes"] == {
        "changed_steps": [],
        "added_steps": [],
        "removed_steps": [],
    }
    assert "365 days" in result["message"]


def _repeat(steps, **counts):
    return {
        "type": "RepeatGroupDTO",
        "stepOrder": 1,
        "stepType": {"stepTypeId": 6, "stepTypeKey": "repeat"},
        "endCondition": {"conditionTypeId": 7, "conditionTypeKey": "iterations"},
        "workoutSteps": steps,
        **counts,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "group",
    [
        _repeat([], numberOfIterations=5),
        _repeat([_repeat([], numberOfIterations=2)], numberOfIterations=5),
    ],
    ids=["empty", "nested-empty"],
)
async def test_empty_repeat_group_is_rejected(client, group):
    result = await _update(client, _workout([group]), confirm=True)

    assert result["status"] == "error"
    assert "complete workout" in result["message"]
    _assert_nothing_written(client)


@pytest.mark.asyncio
async def test_contradicting_repeat_counts_are_rejected(client):
    group = _repeat([_step(2, 60)], numberOfIterations=6, endConditionValue=4.0)

    result = await _update(client, _workout([group]), confirm=True)

    assert result["status"] == "error"
    assert "numberOfIterations" in result["message"]
    _assert_nothing_written(client)


@pytest.mark.asyncio
async def test_agreeing_repeat_counts_are_accepted(client):
    group = _repeat([_step(2, 60)], numberOfIterations=6, endConditionValue=6.0)

    result = await _update(client, _workout([group]), confirm=True)

    assert result["status"] == "success"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "zone, days_back", [(None, 1), ("Pacific/Kiritimati", 0)], ids=["unset", "set"]
)
async def test_date_lookup_covers_today_when_time_zone_is_unknown(
    client, monkeypatch, zone, days_back
):
    if zone:
        monkeypatch.setenv("GARMIN_TZ", zone)
    else:
        monkeypatch.delenv("GARMIN_TZ", raising=False)
    tz = ZoneInfo(zone or "UTC")
    start = datetime.datetime.now(tz).date() - datetime.timedelta(days=days_back)

    await _update(client, _workout([_step(1, 240)]))

    query = client.query_garmin_graphql.call_args.args[0]["query"]
    assert f'startDate:"{start.isoformat()}"' in query


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [False, True])
@pytest.mark.parametrize(
    "counts", [{}, {"numberOfIterations": 0}], ids=["missing", "zero"]
)
async def test_repeat_group_without_positive_count_is_rejected(client, counts, confirm):
    group = _repeat([_step(2, 60)], **counts)

    result = await _update(client, _workout([group]), confirm=confirm)

    assert result["status"] == "error"
    assert "repeat count" in result["message"]
    _assert_nothing_written(client)


def _orders(steps):
    """stepOrder values as sent, depth-first."""
    for step in steps:
        yield step["stepOrder"]
        yield from _orders(step.get("workoutSteps", []))


def _sent_orders(client):
    body = client.update_workout.call_args.args[1]
    return [
        order
        for segment in body["workoutSegments"]
        for order in _orders(segment["workoutSteps"])
    ]


@pytest.mark.asyncio
async def test_prepended_step_with_taken_order_is_renumbered(client):
    new = [_warmup(order=1), _step(1, 300)]

    preview = await _update(client, _workout(copy.deepcopy(new)))
    await _update(client, _workout(new), confirm=True)

    assert _sent_orders(client) == [1, 2]
    changes = preview["changes"]
    assert [(s["type"], s["order"]) for s in changes["added_steps"]] == [("warmup", 1)]
    assert changes["changed_steps"] == []
    assert changes["removed_steps"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("orders", [(2, 1), (7, 7)], ids=["out-of-order", "duplicate"])
async def test_wrong_step_order_is_renumbered_by_position(client, orders):
    first, second = orders

    await _update(client, _workout([_warmup(first), _step(second, 300)]), confirm=True)

    assert _sent_orders(client) == [1, 2]


@pytest.mark.asyncio
async def test_nested_repeat_groups_are_numbered_depth_first(client):
    inner = _repeat([_step(1, 60), _step(1, 30)], numberOfIterations=2)
    outer = _repeat([inner, _step(1, 90)], numberOfIterations=3)

    await _update(client, _workout([_warmup(), outer, _step(1, 120)]), confirm=True)

    assert _sent_orders(client) == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.asyncio
async def test_step_order_continues_across_segments(client):
    new = _workout([_warmup(), _step(1, 300)])
    new["workoutSegments"].append(
        {**new["workoutSegments"][0], "segmentOrder": 2, "workoutSteps": [_step(1, 60)]}
    )

    await _update(client, new, confirm=True)

    assert _sent_orders(client) == [1, 2, 3]


@pytest.mark.asyncio
async def test_preview_shows_sport_change_of_a_single_segment(client):
    new = _workout([_step(1, 300)])
    new["workoutSegments"][0]["sportType"] = {"sportTypeId": 2, "sportTypeKey": "cycling"}

    changes = (await _update(client, new))["changes"]

    assert changes["segmentSports"] == {"before": ["running"], "after": ["cycling"]}
    assert "sport" not in changes
    assert changes["changed_steps"] == []


def _with_estimates(workout, duration, distance=None):
    workout.update(estimatedDurationInSecs=duration, estimatedDistanceInMeters=distance)
    workout["workoutSegments"][0].update(
        estimatedDurationInSecs=duration, estimatedDistanceInMeters=distance
    )
    return workout


@pytest.mark.asyncio
async def test_old_estimates_are_not_sent_with_changed_steps(client):
    """Live Garmin keeps a sent estimate, and calculates it only when absent."""
    client.get_workout_by_id.return_value = _with_estimates(_stored([_step(1, 300)]), 300)
    new = _with_estimates(_workout([_step(1, 600)]), 300)

    preview = await _update(client, copy.deepcopy(new))
    await _update(client, new, confirm=True)

    body = client.update_workout.call_args.args[1]
    for part in (body, body["workoutSegments"][0]):
        assert "estimatedDurationInSecs" not in part
        assert "estimatedDistanceInMeters" not in part
    assert preview["changes"]["estimatedDurationInSecs"] == {
        "before": 300,
        "after": "recalculated by Garmin",
    }
    assert "estimatedDistanceInMeters" not in preview["changes"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "seconds, duration", [(300, 300), (600, 650)], ids=["steps-unchanged", "set-on-purpose"]
)
async def test_estimates_that_still_apply_are_kept(client, seconds, duration):
    client.get_workout_by_id.return_value = _with_estimates(_stored([_step(1, 300)]), 300)

    await _update(
        client,
        _with_estimates(_workout([_step(1, seconds)], name="Renamed"), duration),
        confirm=True,
    )

    body = client.update_workout.call_args.args[1]
    assert body["estimatedDurationInSecs"] == duration
