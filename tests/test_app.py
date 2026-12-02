import io

import pytest

from nightbus import create_app, service
from nightbus.db import connect

SAMPLES_AGREEMENTS = """stop,arr_route,arr_trip,conn_route,min_minutes,max_minutes
中央站,A,A1,B,3,15
中央站,A,A3,B,0,10
东门,B,B1,C,5,12
""".encode()


@pytest.fixture()
def app(tmp_path):
    application = create_app(
        {
            "TESTING": True,
            "CSRF_ENABLED": False,
            "DATABASE": str(tmp_path / "test.sqlite3"),
        }
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def conn(app):
    connection = connect(app.config["DATABASE"])
    yield connection
    connection.close()


def csv_file(name, content: bytes):
    return io.BytesIO(content), name


def seed_agreements(client):
    data = {"agreements": csv_file("agreements.csv", SAMPLES_AGREEMENTS)}
    resp = client.post("/agreements/import", data=data, content_type="multipart/form-data")
    assert resp.status_code == 302


def post_form(client, path, fields):
    return client.post(path, data=fields)


# ---------------------------------------------------------------------------
# basic pages and import
# ---------------------------------------------------------------------------


def test_health_and_empty_dashboard(client):
    assert client.get("/healthz").status_code == 200
    resp = client.get("/")
    assert resp.status_code == 200
    assert "三类计数".encode() in resp.data


def test_import_agreements_then_lists_stops(client, conn):
    seed_agreements(client)
    resp = client.get("/review")
    assert resp.status_code == 200
    stops = service.list_stops(conn)
    assert stops == ["东门", "中央站"]
    # nothing recorded yet: every agreement pending
    counts = service.stop_counts(conn)
    assert counts["中央站"]["pending"] == 2


def test_bad_agreement_file_flashes_error(client):
    data = {"agreements": csv_file("bad.csv", b"stop,arr_route\nx,y\n")}
    resp = client.post("/agreements/import", data=data, content_type="multipart/form-data")
    assert resp.status_code == 400
    assert "缺少必需列".encode() in resp.data


# ---------------------------------------------------------------------------
# arrivals
# ---------------------------------------------------------------------------


def test_arrival_registration_and_correction(client, conn):
    seed_agreements(client)
    resp = post_form(
        client,
        "/arrivals",
        {"stop": "中央站", "arr_route": "A", "arr_trip": "A1", "arrival_min": "23:58"},
    )
    assert resp.status_code == 302
    row = conn.execute("SELECT * FROM actual_arrivals").fetchone()
    assert row["arrival_min"] == 1438

    # correct the same key: one row, new minute
    post_form(
        client,
        "/arrivals",
        {"stop": "中央站", "arr_route": "A", "arr_trip": "A1", "arrival_min": "1440"},
    )
    rows = conn.execute("SELECT * FROM actual_arrivals").fetchall()
    assert len(rows) == 1 and rows[0]["arrival_min"] == 1440


def test_arrival_bad_minute_rejected(client):
    seed_agreements(client)
    resp = post_form(
        client,
        "/arrivals",
        {"stop": "中央站", "arr_route": "A", "arr_trip": "A1", "arrival_min": "nope"},
    )
    assert resp.status_code == 302
    with client.session_transaction() as sess:
        flashes = sess.get("_flashes", [])
    assert any("格式无效" in msg for _cat, msg in flashes)


# ---------------------------------------------------------------------------
# handover forms via HTTP
# ---------------------------------------------------------------------------


def submit_form(client, form_no, stop, route, start, end, csv_bytes, path="/forms"):
    data = {
        "form_no": form_no,
        "stop": stop,
        "conn_route": route,
        "range_start": str(start),
        "range_end": str(end),
        "departures": csv_file("departures.csv", csv_bytes),
    }
    return client.post(path, data=data, content_type="multipart/form-data")


def test_form_submit_zero_trip_allowed(client, conn):
    seed_agreements(client)
    resp = submit_form(client, "F1", "中央站", "B", 1441, 1453, b"conn_trip,departure_min\n")
    assert resp.status_code == 302
    form = service.get_form_by_no(conn, "F1")
    assert form is not None
    assert service.form_departures(conn, form["id"]) == []


def test_form_overlap_rejected_via_http(client, conn):
    seed_agreements(client)
    submit_form(client, "F1", "中央站", "B", 1441, 1450, b"conn_trip,departure_min\n")
    resp = submit_form(client, "F2", "中央站", "B", 1450, 1460, b"conn_trip,departure_min\n")
    assert resp.status_code == 302
    with client.session_transaction() as sess:
        flashes = sess.get("_flashes", [])
    assert any("重叠" in msg for _cat, msg in flashes)
    assert len(service.list_forms(conn)) == 1


def test_form_adjacent_accepted(client, conn):
    seed_agreements(client)
    submit_form(client, "F1", "中央站", "B", 1441, 1450, b"conn_trip,departure_min\n")
    resp = submit_form(client, "F2", "中央站", "B", 1451, 1460, b"conn_trip,departure_min\n")
    assert resp.status_code == 302
    assert len(service.list_forms(conn)) == 2


def test_form_csv_row_outside_range_rejected(client, conn):
    seed_agreements(client)
    resp = submit_form(
        client, "F1", "中央站", "B", 1441, 1450,
        b"conn_trip,departure_min\nB1,1460\n",
    )
    assert resp.status_code == 302
    assert service.list_forms(conn) == []


# ---------------------------------------------------------------------------
# end-to-end review flow
# ---------------------------------------------------------------------------


def test_review_ok_broken_pending_flow(client):
    seed_agreements(client)
    # arrivals
    post_form(client, "/arrivals",
              {"stop": "中央站", "arr_route": "A", "arr_trip": "A1", "arrival_min": "1438"})
    post_form(client, "/arrivals",
              {"stop": "中央站", "arr_route": "A", "arr_trip": "A3", "arrival_min": "1520"})
    post_form(client, "/arrivals",
              {"stop": "东门", "arr_route": "B", "arr_trip": "B1", "arrival_min": "1444"})

    # forms: A1 ok; A3 covered with no bus -> broken; B1->C partial cover -> pending
    submit_form(client, "FB1", "中央站", "B", 1441, 1453,
                b"conn_trip,departure_min\nB1,1445\n")
    submit_form(client, "FB2", "中央站", "B", 1520, 1530,
                b"conn_trip,departure_min\n")
    submit_form(client, "FC1", "东门", "C", 1449, 1452,
                b"conn_trip,departure_min\n")

    resp = client.get("/review")
    text = resp.data.decode()
    assert "可接（1 班）" in text
    assert "断接" in text
    assert "待补" in text

    # detail page of the ok agreement lists the connecting trip
    detail = client.get("/review/1").data.decode()
    assert "B1" in detail and "1445" in detail


def test_self_connection_excluded_via_http(client):
    data = {
        "agreements": csv_file(
            "agreements.csv",
            "stop,arr_route,arr_trip,conn_route,min_minutes,max_minutes\n"
            "中央站,A,A1,A,0,20\n".encode(),
        )
    }
    client.post("/agreements/import", data=data, content_type="multipart/form-data")
    post_form(client, "/arrivals",
              {"stop": "中央站", "arr_route": "A", "arr_trip": "A1", "arrival_min": "1438"})
    submit_form(
        client, "F1", "中央站", "A", 1438, 1460,
        b"conn_trip,departure_min\nA1,1440\nA2,1450\n",
    )
    text = client.get("/review/1").data.decode()
    assert "A2" in text
    # A1 itself must not appear as a connectable option
    option_section = text.split("窗口内实发班次")[1]
    assert "A1" not in option_section


# ---------------------------------------------------------------------------
# required scenario: arrivals recorded WHILE a form correction is in progress
# ---------------------------------------------------------------------------


def test_arrival_saved_during_form_correction_is_counted_after_success(client, conn):
    seed_agreements(client)
    # original form covers A1's window [1441,1453] only partially, so initially pending
    post_form(client, "/arrivals",
              {"stop": "中央站", "arr_route": "A", "arr_trip": "A1", "arrival_min": "1438"})
    submit_form(client, "F1", "中央站", "B", 1446, 1450,
                b"conn_trip,departure_min\n")
    assert service.evaluate_one(conn, 1)["status"] == service.STATUS_PENDING

    # "during the correction" an arrival for another agreement is saved; queries
    # meanwhile still use the saved arrivals + the ORIGINAL form (F1 untouched).
    post_form(client, "/arrivals",
              {"stop": "中央站", "arr_route": "A", "arr_trip": "A3", "arrival_min": "1520"})
    client.get("/review")  # queries work mid-editing from saved data; no crash
    # original form still in place while editing
    original = service.get_form_by_no(conn, "F1")
    assert original["range_end"] == 1450

    # failed replacement (overlaps nothing here, so first demonstrate a failure):
    bad = submit_form(
        client, "F1", "中央站", "B", 1441, 1453,
        b"conn_trip,departure_min\nB9,1500\n",  # outside range -> rejected
        path="/forms/replace",
    )
    assert bad.status_code == 302
    still = service.get_form_by_no(conn, "F1")
    assert still["range_end"] == 1450  # original preserved
    assert service.form_departures(conn, still["id"]) == []  # zero-trip original kept

    # successful replacement now covers the full window with a connecting bus
    ok = submit_form(
        client, "F1", "中央站", "B", 1441, 1453,
        b"conn_trip,departure_min\nB1,1445\nB2,1450\n",
        path="/forms/replace",
    )
    assert ok.status_code == 302

    # A1 becomes ok; A3's arrival saved mid-editing is counted (pending: no B form near 1520)
    res1 = service.evaluate_one(conn, 1)
    res3 = service.evaluate_one(conn, 2)
    assert res1["status"] == service.STATUS_OK
    assert [o["conn_trip"] for o in res1["options"]] == ["B1", "B2"]
    assert res3["status"] == service.STATUS_PENDING  # arrival counted, departures missing

    counts = service.stop_counts(conn)
    assert counts["中央站"]["ok"] == 1 and counts["中央站"]["pending"] == 1

    # audit trail records both the failed attempt outcome and the replacement
    kinds = {r["kind"] for r in conn.execute("SELECT DISTINCT kind FROM audit_log")}
    assert "form_replace" in kinds and "arrival_upsert" in kinds


def test_replace_cannot_change_stop_via_http(client, conn):
    seed_agreements(client)
    submit_form(client, "F1", "中央站", "B", 1441, 1445, b"conn_trip,departure_min\n")
    resp = submit_form(
        client, "F1", "东门", "B", 1441, 1445, b"conn_trip,departure_min\n",
        path="/forms/replace",
    )
    assert resp.status_code == 302
    with client.session_transaction() as sess:
        flashes = sess.get("_flashes", [])
    assert any("原交班单保留不变" in msg for _cat, msg in flashes)
    form = service.get_form_by_no(conn, "F1")
    assert form["stop"] == "中央站"


def test_review_filters_by_status(client):
    seed_agreements(client)
    post_form(client, "/arrivals",
              {"stop": "中央站", "arr_route": "A", "arr_trip": "A1", "arrival_min": "1438"})
    submit_form(client, "F1", "中央站", "B", 1441, 1453,
                b"conn_trip,departure_min\nB1,1445\n")
    # three seeded agreements: one ok, two pending (no broken yet)
    ok_page = client.get("/review?status=ok").data.decode()
    pending_page = client.get("/review?status=pending").data.decode()
    broken_page = client.get("/review?status=broken").data.decode()
    assert ok_page.count('class="pill ok"') == 1
    assert pending_page.count('class="pill status-checked"') == 2
    assert 'class="pill bad"' not in pending_page
    assert "没有符合条件的约定" in broken_page
