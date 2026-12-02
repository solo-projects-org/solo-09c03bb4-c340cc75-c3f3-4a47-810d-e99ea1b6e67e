import pytest

from nightbus import service
from nightbus.db import connect, init_db
from nightbus.parsing import DepartureRow


@pytest.fixture()
def conn(tmp_path):
    path = str(tmp_path / "test.sqlite3")
    init_db(path)
    connection = connect(path)
    yield connection
    connection.close()


def add_agreement(conn, stop, arr_route, arr_trip, conn_route, lo, hi):
    conn.execute(
        "INSERT INTO agreements(stop, arr_route, arr_trip, conn_route, min_minutes, max_minutes) "
        "VALUES(?, ?, ?, ?, ?, ?)",
        (stop, arr_route, arr_trip, conn_route, lo, hi),
    )


def make_form(conn, form_no, stop, route, start, end, trips):
    service.create_form(
        conn, form_no, stop, route, start, end,
        [
            item if isinstance(item, DepartureRow) else DepartureRow(item[0], item[1])
            for item in trips
        ],
    )


# ---------------------------------------------------------------------------
# window evaluation basics
# ---------------------------------------------------------------------------


def test_pending_when_arrival_missing(conn):
    add_agreement(conn, "中央站", "A", "A1", "B", 3, 15)
    results = service.evaluate_all(conn)
    assert results[0]["status"] == service.STATUS_PENDING
    assert "缺实到" in results[0]["reasons"][0]


def test_ok_with_inclusive_bounds_and_cross_midnight(conn):
    # arrival 23:58 = 1438; window [1441, 1453]
    add_agreement(conn, "中央站", "A", "A1", "B", 3, 15)
    service.upsert_arrival(conn, "中央站", "A", "A1", 1438)
    make_form(conn, "F1", "中央站", "B", 1441, 1453, [("B1", 1441), ("B2", 1453)])
    res = service.evaluate_one(conn, 1)
    assert res["status"] == service.STATUS_OK
    assert [o["conn_trip"] for o in res["options"]] == ["B1", "B2"]
    # both endpoints count (wait 3 and 15 minutes, inclusive)
    assert res["options"][0]["departure_min"] - 1438 == 3
    assert res["options"][-1]["departure_min"] - 1438 == 15


def test_outside_window_not_listed(conn):
    add_agreement(conn, "中央站", "A", "A1", "B", 3, 15)
    service.upsert_arrival(conn, "中央站", "A", "A1", 1438)
    # form covers the whole window; only B2@1450 is inside [1441,1453],
    # B1@1440 (wait 2 < min 3) must not be listed
    make_form(conn, "F1", "中央站", "B", 1430, 1460, [("B1", 1440), ("B2", 1450)])
    res = service.evaluate_one(conn, 1)
    assert res["status"] == service.STATUS_OK
    assert [o["conn_trip"] for o in res["options"]] == ["B2"]
    # shift the arrival later: window [1503,1515], the existing form no longer
    # covers it and no departure falls inside -> pending with a named gap
    service.upsert_arrival(conn, "中央站", "A", "A1", 1500)
    res = service.evaluate_one(conn, 1)
    assert res["status"] == service.STATUS_PENDING
    assert res["options"] == []
    assert "缺口" in res["reasons"][0]


def test_broken_when_forms_cover_whole_window_with_no_bus(conn):
    add_agreement(conn, "中央站", "A", "A1", "B", 3, 15)
    service.upsert_arrival(conn, "中央站", "A", "A1", 1438)
    # zero-trip form covering exactly the window
    make_form(conn, "F1", "中央站", "B", 1441, 1453, [])
    res = service.evaluate_one(conn, 1)
    assert res["status"] == service.STATUS_BROKEN
    assert res["options"] == []


def test_broken_with_adjacent_forms_merging_coverage(conn):
    add_agreement(conn, "中央站", "A", "A1", "B", 3, 15)
    service.upsert_arrival(conn, "中央站", "A", "A1", 1438)
    # two adjacent (non-overlapping) forms jointly cover [1441, 1453]
    make_form(conn, "F1", "中央站", "B", 1441, 1447, [])
    make_form(conn, "F2", "中央站", "B", 1448, 1453, [])
    res = service.evaluate_one(conn, 1)
    assert res["status"] == service.STATUS_BROKEN


def test_partial_coverage_stays_pending_with_named_gap(conn):
    add_agreement(conn, "中央站", "A", "A1", "B", 3, 15)
    service.upsert_arrival(conn, "中央站", "A", "A1", 1438)
    make_form(conn, "F1", "中央站", "B", 1441, 1445, [])
    res = service.evaluate_one(conn, 1)
    assert res["status"] == service.STATUS_PENDING
    assert any("缺口" in r for r in res["reasons"])


def test_no_form_at_all_is_pending(conn):
    add_agreement(conn, "中央站", "A", "A1", "B", 3, 15)
    service.upsert_arrival(conn, "中央站", "A", "A1", 1438)
    res = service.evaluate_one(conn, 1)
    assert res["status"] == service.STATUS_PENDING
    assert "还没有交班单" in res["reasons"][0]


def test_trip_cannot_connect_to_itself(conn):
    # same route code: the arr trip itself departs inside the window but must be skipped
    add_agreement(conn, "中央站", "A", "A1", "A", 0, 20)
    service.upsert_arrival(conn, "中央站", "A", "A1", 1438)
    make_form(conn, "F1", "中央站", "A", 1438, 1460, [("A1", 1440), ("A2", 1450)])
    res = service.evaluate_one(conn, 1)
    assert [o["conn_trip"] for o in res["options"]] == ["A2"]


def test_window_keeps_accumulating_past_midnight(conn):
    # arrival 25:20 = 1520, window up to 1530; values > 1440 keep counting
    add_agreement(conn, "中央站", "A", "A3", "B", 0, 10)
    service.upsert_arrival(conn, "中央站", "A", "A3", 1520)
    make_form(conn, "F1", "中央站", "B", 1520, 1530, [("B3", 1529)])
    res = service.evaluate_one(conn, 1)
    assert res["status"] == service.STATUS_OK
    assert res["options"][0]["departure_min"] - 1520 == 9


# ---------------------------------------------------------------------------
# handover form interval rules
# ---------------------------------------------------------------------------


def test_overlapping_form_rejected_and_first_form_kept(conn):
    make_form(conn, "F1", "中央站", "B", 1441, 1450, [])
    with pytest.raises(service.ServiceError, match="重叠"):
        make_form(conn, "F2", "中央站", "B", 1450, 1460, [])
    rows = service.list_forms(conn)
    assert [r["form_no"] for r in rows] == ["F1"]


def test_adjacent_forms_allowed(conn):
    make_form(conn, "F1", "中央站", "B", 1441, 1450, [])
    make_form(conn, "F2", "中央站", "B", 1451, 1460, [])
    assert len(service.list_forms(conn)) == 2


def test_overlap_check_is_scoped_to_same_stop_and_route(conn):
    make_form(conn, "F1", "中央站", "B", 1441, 1450, [])
    # same interval, different route: fine
    make_form(conn, "F2", "中央站", "C", 1441, 1450, [])
    # same interval, different stop: fine
    make_form(conn, "F3", "东门", "B", 1441, 1450, [])
    assert len(service.list_forms(conn)) == 3


def test_duplicate_form_no_rejected(conn):
    make_form(conn, "F1", "中央站", "B", 1441, 1450, [])
    with pytest.raises(service.ServiceError, match="单号"):
        make_form(conn, "F1", "东门", "C", 1400, 1410, [])


def test_departure_outside_form_range_rejected(conn):
    with pytest.raises(Exception):
        make_form(conn, "F1", "中央站", "B", 1441, 1450, [("B1", 1460)])
    assert service.list_forms(conn) == []


# ---------------------------------------------------------------------------
# replacement semantics
# ---------------------------------------------------------------------------


def test_replace_form_wholesale_keeps_original_no(conn):
    make_form(conn, "F1", "中央站", "B", 1441, 1450, [DepartureRow("B1", 1445)])
    service.replace_form(
        conn, "F1", "中央站", "B", 1441, 1455, [DepartureRow("B9", 1452)]
    )
    forms = service.list_forms(conn)
    assert len(forms) == 1 and forms[0]["form_no"] == "F1"
    deps = service.form_departures(conn, forms[0]["id"])
    assert [(d["conn_trip"], d["departure_min"]) for d in deps] == [("B9", 1452)]


def test_replace_failure_keeps_original(conn):
    make_form(conn, "F1", "中央站", "B", 1441, 1450, [("B1", 1445)])
    make_form(conn, "F2", "中央站", "B", 1451, 1460, [])
    with pytest.raises(service.ServiceError, match="重叠"):
        service.replace_form(conn, "F1", "中央站", "B", 1441, 1452, [])
    original = service.get_form_by_no(conn, "F1")
    deps = service.form_departures(conn, original["id"])
    assert original["range_end"] == 1450
    assert [d["conn_trip"] for d in deps] == ["B1"]


def test_replace_cannot_change_stop_or_route(conn):
    make_form(conn, "F1", "中央站", "B", 1441, 1450, [])
    with pytest.raises(service.ServiceError, match="站点"):
        service.replace_form(conn, "F1", "东门", "B", 1441, 1450, [])


def test_replace_unknown_no_fails(conn):
    with pytest.raises(service.ServiceError, match="不存在"):
        service.replace_form(conn, "NOPE", "中央站", "B", 1, 2, [])


# ---------------------------------------------------------------------------
# full cross-midnight scenario and per-stop counters from one snapshot
# ---------------------------------------------------------------------------


def test_cross_midnight_review_and_stop_counts(conn):
    add_agreement(conn, "中央站", "A", "A1", "B", 3, 15)   # 1438 -> [1441,1453]
    add_agreement(conn, "中央站", "A", "A3", "B", 0, 10)   # 1520 -> [1520,1530]
    add_agreement(conn, "东门", "B", "B1", "C", 5, 12)     # 1444 -> [1449,1456]

    service.upsert_arrival(conn, "中央站", "A", "A1", 1438)  # 23:58
    service.upsert_arrival(conn, "中央站", "A", "A3", 1520)  # 25:20
    service.upsert_arrival(conn, "东门", "B", "B1", 1444)    # 24:04

    make_form(conn, "FB1", "中央站", "B", 1441, 1453, [("B1", 1445)])       # ok for A1
    make_form(conn, "FB2", "中央站", "B", 1520, 1530, [])                   # broken for A3 (covered, no bus)
    make_form(conn, "FC1", "东门", "C", 1449, 1456, [])                     # full cover, no bus -> broken

    results = {r["id"]: r for r in service.evaluate_all(conn)}
    assert results[1]["status"] == service.STATUS_OK
    assert results[2]["status"] == service.STATUS_BROKEN
    assert results[3]["status"] == service.STATUS_BROKEN

    counts = service.stop_counts(conn)
    assert counts["中央站"] == {"ok": 1, "broken": 1, "pending": 0, "total": 2}
    assert counts["东门"] == {"ok": 0, "broken": 1, "pending": 0, "total": 1}


def test_arrival_correction_changes_verdict_without_touching_forms(conn):
    add_agreement(conn, "中央站", "A", "A1", "B", 3, 15)
    service.upsert_arrival(conn, "中央站", "A", "A1", 1438)
    make_form(conn, "F1", "中央站", "B", 1441, 1453, [("B1", 1445)])
    assert service.evaluate_one(conn, 1)["status"] == service.STATUS_OK
    # correct arrival later so the window shifts away from the only bus
    service.upsert_arrival(conn, "中央站", "A", "A1", 1400)
    res = service.evaluate_one(conn, 1)
    assert res["status"] == service.STATUS_PENDING
    assert res["options"] == []


def test_all_queries_use_same_saved_snapshot(conn):
    add_agreement(conn, "中央站", "A", "A1", "B", 3, 15)
    service.upsert_arrival(conn, "中央站", "A", "A1", 1438)
    make_form(conn, "F1", "中央站", "B", 1441, 1453, [("B1", 1445)])
    # counters must match the detailed verdicts exactly
    results = service.evaluate_all(conn)
    counts = service.stop_counts(conn)
    summed = {"ok": 0, "broken": 0, "pending": 0}
    for r in results:
        summed[r["status"]] += 1
    assert summed["ok"] == counts["中央站"]["ok"]
    assert summed["broken"] == counts["中央站"]["broken"]
    assert summed["pending"] == counts["中央站"]["pending"]
