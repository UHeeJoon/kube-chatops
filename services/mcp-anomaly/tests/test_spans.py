from app.spans import STEP, fill_missing_requests, segments

BAD = {"is_anomaly": True, "top_feature": "error_ratio", "top_z": 5.0}
OK = {"is_anomaly": False, "top_feature": "rps", "top_z": 0.1}


def rows(*minutes):
    return [{"ts": m * STEP, "error_ratio": m / 100} for m in minutes]


def test_neighbouring_bad_minutes_are_one_span():
    got = segments(rows(1, 2, 3), [BAD, BAD, OK])
    assert [(s["minutes"], s["main_signal"], s["peak"]) for s in got] == [(2, "error_ratio", {"error_ratio": 0.02})]


def test_a_hole_in_the_record_splits_the_span():
    assert [s["minutes"] for s in segments(rows(1, 2, 30, 31, 32), [BAD] * 5)] == [2, 3]


def test_vanished_requests_count_as_zero_up_to_now():
    rps = {0: 3.0, STEP: 2.0}
    assert fill_missing_requests(rps, 4 * STEP) == 3
    assert rps == {0: 3.0, STEP: 2.0, 2 * STEP: 0.0, 3 * STEP: 0.0, 4 * STEP: 0.0}


def test_a_late_last_minute_and_no_record_are_left_alone():
    rps = {0: 3.0}
    assert fill_missing_requests(rps, STEP) == 0 and rps == {0: 3.0}
    assert fill_missing_requests({}, STEP) == 0
