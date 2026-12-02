"""Business logic for the night-bus connection review desk.

All queries are computed from one consistent snapshot of the saved data:
actual-arrival registrations and the currently saved handover forms.  Nothing is
cached, so any page sees the same numbers at the same time.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Iterable

from .parsing import AgreementRow, DataError, DepartureRow, format_time


class ServiceError(ValueError):
    pass


# Statuses (the three counters per stop):
STATUS_OK = "ok"          # 可接：窗口内有实发班次
STATUS_BROKEN = "broken"  # 断接：无车且交班单覆盖整个窗口
STATUS_PENDING = "pending"  # 待补：缺实到或缺发车记录

# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def audit(conn: sqlite3.Connection, kind: str, detail: str = "") -> None:
    conn.execute("INSERT INTO audit_log(kind, detail) VALUES(?, ?)", (kind, detail))


def get_agreement(conn: sqlite3.Connection, agreement_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM agreements WHERE id=?", (agreement_id,)).fetchone()
    if row is None:
        raise ServiceError(f"约定 #{agreement_id} 不存在。")
    return row


def list_agreements(
    conn: sqlite3.Connection, stop: str = "", arr_route: str = "", conn_route: str = ""
) -> list[sqlite3.Row]:
    sql = "SELECT * FROM agreements WHERE 1=1"
    params: list = []
    if stop:
        sql += " AND stop=?"
        params.append(stop)
    if arr_route:
        sql += " AND arr_route=?"
        params.append(arr_route)
    if conn_route:
        sql += " AND conn_route=?"
        params.append(conn_route)
    sql += " ORDER BY stop, arr_route, arr_trip, conn_route"
    return conn.execute(sql, params).fetchall()


def list_stops(conn: sqlite3.Connection) -> list[str]:
    return [r["stop"] for r in conn.execute("SELECT DISTINCT stop FROM agreements ORDER BY stop")]


def list_arr_routes(conn: sqlite3.Connection) -> list[str]:
    return [r["c"] for r in conn.execute(
        "SELECT DISTINCT arr_route AS c FROM agreements ORDER BY arr_route"
    )]


def list_conn_routes(conn: sqlite3.Connection) -> list[str]:
    return [r["c"] for r in conn.execute(
        "SELECT DISTINCT conn_route AS c FROM agreements ORDER BY conn_route"
    )]


def import_agreements(conn: sqlite3.Connection, rows: list[AgreementRow]) -> int:
    if not rows:
        raise ServiceError("接驳约定为空，无法导入。")
    if conn.execute("SELECT 1 FROM agreements LIMIT 1").fetchone():
        raise ServiceError("接驳约定已导入，重复导入已取消；如需更换请清空数据库后重来。")
    conn.execute("BEGIN IMMEDIATE")
    try:
        for row in rows:
            conn.execute(
                "INSERT INTO agreements(stop, arr_route, arr_trip, conn_route, min_minutes, max_minutes) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (row.stop, row.arr_route, row.arr_trip, row.conn_route, row.min_minutes, row.max_minutes),
            )
        audit(conn, "agreements_import", f"count={len(rows)}")
        conn.execute("COMMIT")
        return len(rows)
    except Exception:
        conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------------------
# actual arrivals
# ---------------------------------------------------------------------------


def upsert_arrival(
    conn: sqlite3.Connection, stop: str, arr_route: str, arr_trip: str, arrival_min: int
) -> None:
    stop, arr_route, arr_trip = stop.strip(), arr_route.strip(), arr_trip.strip()
    if not stop or not arr_route or not arr_trip:
        raise ServiceError("站点、到达线路、班次均不能为空。")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO actual_arrivals(stop, arr_route, arr_trip, arrival_min, updated_at) "
            "VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(stop, arr_route, arr_trip) DO UPDATE SET "
            "arrival_min=excluded.arrival_min, updated_at=excluded.updated_at",
            (stop, arr_route, arr_trip, arrival_min, _now()),
        )
        audit(
            conn,
            "arrival_upsert",
            f"stop={stop} route={arr_route} trip={arr_trip} minute={arrival_min}",
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def list_arrivals(conn: sqlite3.Connection, stop: str = "", arr_route: str = "") -> list[sqlite3.Row]:
    sql = "SELECT * FROM actual_arrivals WHERE 1=1"
    params: list = []
    if stop:
        sql += " AND stop=?"
        params.append(stop)
    if arr_route:
        sql += " AND arr_route=?"
        params.append(arr_route)
    sql += " ORDER BY stop, arr_route, arr_trip"
    return conn.execute(sql, params).fetchall()


def _arrival_minute(conn: sqlite3.Connection, stop: str, arr_route: str, arr_trip: str) -> int | None:
    row = conn.execute(
        "SELECT arrival_min FROM actual_arrivals WHERE stop=? AND arr_route=? AND arr_trip=?",
        (stop, arr_route, arr_trip),
    ).fetchone()
    return None if row is None else row["arrival_min"]


# ---------------------------------------------------------------------------
# handover forms
# ---------------------------------------------------------------------------


def list_forms(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT f.*, (SELECT COUNT(*) FROM departure_rows d WHERE d.form_id=f.id) AS row_count "
        "FROM handover_forms f ORDER BY f.id DESC"
    ).fetchall()


def get_form(conn: sqlite3.Connection, form_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM handover_forms WHERE id=?", (form_id,)).fetchone()
    if row is None:
        raise ServiceError(f"交班单 #{form_id} 不存在。")
    return row


def get_form_by_no(conn: sqlite3.Connection, form_no: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM handover_forms WHERE form_no=?", (form_no.strip(),)
    ).fetchone()


def form_departures(conn: sqlite3.Connection, form_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM departure_rows WHERE form_id=? ORDER BY departure_min, conn_trip",
        (form_id,),
    ).fetchall()


def _forms_covering(
    conn: sqlite3.Connection, stop: str, conn_route: str, start: int, end: int,
    exclude_id: int | None = None,
) -> list[sqlite3.Row]:
    """Saved forms of the same stop/route whose closed interval overlaps.

    Two closed minute intervals overlap when they share at least one minute,
    i.e. ``existing_start <= end AND existing_end >= start``.  Merely adjacent
    ranges such as [60, 90] and [91, 120] do not share a minute and are allowed.
    """
    sql = (
        "SELECT * FROM handover_forms WHERE stop=? AND conn_route=? "
        "AND range_start <= ? AND range_end >= ?"
    )
    params: list = [stop, conn_route, end, start]
    if exclude_id is not None:
        sql += " AND id <> ?"
        params.append(exclude_id)
    return conn.execute(sql, params).fetchall()


def _validate_interval(start: int, end: int) -> None:
    if start > end:
        raise ServiceError("区间首分钟不能大于末分钟。")


def _validate_departures_in_range(
    rows: list[DepartureRow], start: int, end: int, source: str
) -> None:
    outside = [r for r in rows if not (start <= r.departure_min <= end)]
    if outside:
        detail = "、".join(
            f"{r.conn_trip}@{format_time(r.departure_min)}" for r in outside[:5]
        )
        raise DataError(
            f"{source} 中有实发分钟落在交班区间 [{format_time(start)}, {format_time(end)}]（含两端）之外：{detail}。"
        )


def create_form(
    conn: sqlite3.Connection,
    form_no: str,
    stop: str,
    conn_route: str,
    range_start: int,
    range_end: int,
    departures: list[DepartureRow],
    note: str = "",
) -> int:
    form_no, stop, conn_route = form_no.strip(), stop.strip(), conn_route.strip()
    if not form_no or not stop or not conn_route:
        raise ServiceError("单号、站点、接驳线路均不能为空。")
    _validate_interval(range_start, range_end)
    _validate_departures_in_range(departures, range_start, range_end, "实发 CSV")
    conn.execute("BEGIN IMMEDIATE")
    try:
        if get_form_by_no(conn, form_no) is not None:
            raise ServiceError(
                f"单号 {form_no} 已存在。更正交班单请在“交班单更正”里按原单号整份替换。"
            )
        overlaps = _forms_covering(conn, stop, conn_route, range_start, range_end)
        if overlaps:
            raise ServiceError(_overlap_message(overlaps, range_start, range_end))
        cur = conn.execute(
            "INSERT INTO handover_forms(form_no, stop, conn_route, range_start, range_end, "
            "updated_at, note) VALUES(?, ?, ?, ?, ?, ?, ?)",
            (form_no, stop, conn_route, range_start, range_end, _now(), note.strip()),
        )
        form_id = cur.lastrowid
        _insert_departures(conn, form_id, departures)
        audit(
            conn,
            "form_create",
            f"form={form_no} stop={stop} route={conn_route} "
            f"range={range_start}-{range_end} rows={len(departures)}",
        )
        conn.execute("COMMIT")
        return form_id
    except Exception:
        conn.execute("ROLLBACK")
        raise


def replace_form(
    conn: sqlite3.Connection,
    original_no: str,
    stop: str,
    conn_route: str,
    range_start: int,
    range_end: int,
    departures: list[DepartureRow],
    note: str = "",
) -> int:
    """Replace a handover form wholesale under its original form number.

    The whole correction is one transaction: any failure (overlap, bad data)
    leaves the original form untouched.  Arrivals saved while editing are taken
    into account by later queries automatically, because queries always read
    the saved arrival table.
    """
    original_no, stop, conn_route = original_no.strip(), stop.strip(), conn_route.strip()
    _validate_interval(range_start, range_end)
    _validate_departures_in_range(departures, range_start, range_end, "实发 CSV")
    conn.execute("BEGIN IMMEDIATE")
    try:
        original = get_form_by_no(conn, original_no)
        if original is None:
            raise ServiceError(
                f"原单号 {original_no} 不存在，无法整份替换；请直接提交新交班单。"
            )
        if stop != original["stop"] or conn_route != original["conn_route"]:
            raise ServiceError(
                "更正交班单不能改变站点或接驳线路（原单："
                f"{original['stop']} / {original['conn_route']}）。"
            )
        overlaps = _forms_covering(
            conn, stop, conn_route, range_start, range_end, exclude_id=original["id"]
        )
        if overlaps:
            raise ServiceError(_overlap_message(overlaps, range_start, range_end))
        conn.execute("DELETE FROM departure_rows WHERE form_id=?", (original["id"],))
        conn.execute(
            "UPDATE handover_forms SET range_start=?, range_end=?, updated_at=?, note=? WHERE id=?",
            (range_start, range_end, _now(), note.strip(), original["id"]),
        )
        _insert_departures(conn, original["id"], departures)
        audit(
            conn,
            "form_replace",
            f"form={original_no} id={original['id']} range={range_start}-{range_end} "
            f"rows={len(departures)}",
        )
        conn.execute("COMMIT")
        return original["id"]
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _insert_departures(
    conn: sqlite3.Connection, form_id: int, rows: Iterable[DepartureRow]
) -> None:
    conn.executemany(
        "INSERT INTO departure_rows(form_id, conn_trip, departure_min) VALUES(?, ?, ?)",
        [(form_id, r.conn_trip, r.departure_min) for r in rows],
    )


def _overlap_message(overlaps: list[sqlite3.Row], start: int, end: int) -> str:
    detail = "；".join(
        f"单号 {r['form_no']} 区间 {format_time(r['range_start'])}–{format_time(r['range_end'])}"
        for r in overlaps[:5]
    )
    return (
        f"同站同线区间重叠，交班单已退回。新区间 {format_time(start)}–{format_time(end)} 与现有交班单冲突："
        f"{detail}。同站同线只允许首尾相接的相邻区间。"
    )


# ---------------------------------------------------------------------------
# agreement evaluation (the heart of the review)
# ---------------------------------------------------------------------------


def _departure_index(
    conn: sqlite3.Connection,
) -> dict[tuple[str, str], list[sqlite3.Row]]:
    index: dict[tuple[str, str], list[sqlite3.Row]] = {}
    rows = conn.execute(
        "SELECT d.*, f.stop, f.conn_route, f.form_no, f.range_start, f.range_end "
        "FROM departure_rows d JOIN handover_forms f ON f.id=d.form_id "
        "ORDER BY d.departure_min, d.conn_trip"
    ).fetchall()
    for row in rows:
        index.setdefault((row["stop"], row["conn_route"]), []).append(row)
    return index


def _forms_index(
    conn: sqlite3.Connection,
) -> dict[tuple[str, str], list[sqlite3.Row]]:
    index: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for row in conn.execute(
        "SELECT * FROM handover_forms ORDER BY range_start, range_end"
    ).fetchall():
        index.setdefault((row["stop"], row["conn_route"]), []).append(row)
    return index


def evaluate_agreement(
    agreement: sqlite3.Row,
    departures_by_key: dict[tuple[str, str], list[sqlite3.Row]],
    forms_by_key: dict[tuple[str, str], list[sqlite3.Row]],
    arrival_minute: int | None,
) -> dict:
    """Compute the review verdict for one agreement from saved data only."""
    result: dict = {
        "id": agreement["id"],
        "stop": agreement["stop"],
        "arr_route": agreement["arr_route"],
        "arr_trip": agreement["arr_trip"],
        "conn_route": agreement["conn_route"],
        "min_minutes": agreement["min_minutes"],
        "max_minutes": agreement["max_minutes"],
        "arrival_min": arrival_minute,
        "window_start": None,
        "window_end": None,
        "options": [],
        "covering_forms": [],
        "status": STATUS_PENDING,
        "reasons": [],
    }
    key = (agreement["stop"], agreement["conn_route"])

    if arrival_minute is None:
        result["reasons"].append("缺实到：该到达线路班次尚未登记实到分钟。")
        return result

    window_start = arrival_minute + agreement["min_minutes"]
    window_end = arrival_minute + agreement["max_minutes"]
    result["window_start"] = window_start
    result["window_end"] = window_end

    # Saved departures inside the inclusive window.  A trip can never connect
    # to itself (same route code + same trip number).
    options = []
    for dep in departures_by_key.get(key, []):
        if window_start <= dep["departure_min"] <= window_end:
            if agreement["conn_route"] == agreement["arr_route"] and dep["conn_trip"] == agreement["arr_trip"]:
                continue
            options.append(dep)
    options.sort(key=lambda r: (r["departure_min"], r["conn_trip"]))
    result["options"] = options
    if options:
        result["status"] = STATUS_OK
        return result

    # No connectable departure: a break is only declared when saved handover
    # forms cover the whole inclusive window.  Forms of the same stop/route are
    # non-overlapping by construction, so we merge them and test coverage.
    forms = forms_by_key.get(key, [])
    covering = [f for f in forms if f["range_start"] <= window_end and f["range_end"] >= window_start]
    covering.sort(key=lambda f: f["range_start"])
    result["covering_forms"] = covering
    if _covers(covering, window_start, window_end):
        result["status"] = STATUS_BROKEN
        result["reasons"].append(
            f"无车可接且交班单覆盖整个窗口 {format_time(window_start)}–{format_time(window_end)}（含两端），记断接。"
        )
        return result

    # Pending: explain exactly which piece of evidence is missing.
    if not forms:
        result["reasons"].append(
            f"缺发车记录：站点 {agreement['stop']} 接驳线路 {agreement['conn_route']} 还没有交班单。"
        )
    else:
        gaps = _uncovered_gaps(covering, window_start, window_end)
        gap_text = "、".join(
            f"{format_time(lo)}–{format_time(hi)}" for lo, hi in gaps
        )
        result["reasons"].append(
            "缺发车记录：现有交班单未覆盖整个接驳窗口，缺口区间（含两端）" + gap_text + "。"
        )
    return result


def _covers(forms: list[sqlite3.Row], start: int, end: int) -> bool:
    """Whether the merged closed intervals of ``forms`` cover every minute."""
    if not forms:
        return False
    cursor = start
    for form in forms:
        lo, hi = form["range_start"], form["range_end"]
        if hi < cursor or lo > end:
            continue
        if lo > cursor:
            return False  # gap before this form
        cursor = max(cursor, hi + 1)  # closed intervals: next minute must be covered
        if cursor > end:
            return True
    return cursor > end


def _uncovered_gaps(
    forms: list[sqlite3.Row], start: int, end: int
) -> list[tuple[int, int]]:
    gaps: list[tuple[int, int]] = []
    cursor = start
    for form in sorted(forms, key=lambda f: f["range_start"]):
        lo, hi = form["range_start"], form["range_end"]
        if hi < cursor:
            continue
        if lo > end:
            break
        if lo > cursor:
            gaps.append((cursor, min(lo - 1, end)))
        cursor = max(cursor, hi + 1)
        if cursor > end:
            break
    if cursor <= end:
        gaps.append((cursor, end))
    return gaps


def evaluate_all(conn: sqlite3.Connection) -> list[dict]:
    """Evaluate every agreement from one consistent snapshot of saved data."""
    agreements = list_agreements(conn)
    departures_by_key = _departure_index(conn)
    forms_by_key = _forms_index(conn)
    results = []
    for ag in agreements:
        arrival = _arrival_minute(conn, ag["stop"], ag["arr_route"], ag["arr_trip"])
        results.append(evaluate_agreement(ag, departures_by_key, forms_by_key, arrival))
    return results


def counts_from_results(results: list[dict]) -> dict[str, dict[str, int]]:
    """Aggregate the three per-stop counters from already-evaluated results."""
    counts: dict[str, dict[str, int]] = {}
    for res in results:
        bucket = counts.setdefault(
            res["stop"], {STATUS_OK: 0, STATUS_BROKEN: 0, STATUS_PENDING: 0, "total": 0}
        )
        bucket[res["status"]] += 1
        bucket["total"] += 1
    return dict(sorted(counts.items()))


def stop_counts(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """Three counters per stop, all derived from the same saved snapshot."""
    results = evaluate_all(conn)
    counts = counts_from_results(results)
    for stop in list_stops(conn):
        counts.setdefault(stop, {STATUS_OK: 0, STATUS_BROKEN: 0, STATUS_PENDING: 0, "total": 0})
    return counts


def evaluate_one(conn: sqlite3.Connection, agreement_id: int) -> dict:
    ag = get_agreement(conn, agreement_id)
    arrival = _arrival_minute(conn, ag["stop"], ag["arr_route"], ag["arr_trip"])
    return evaluate_agreement(ag, _departure_index(conn), _forms_index(conn), arrival)
