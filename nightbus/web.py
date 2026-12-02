"""Flask routes for the night-bus connection review desk."""

from __future__ import annotations

import secrets
import sqlite3
from pathlib import Path

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)

from . import service
from .db import connect
from .parsing import (
    MAX_SERVICE_MINUTE,
    DataError,
    format_time,
    parse_agreements,
    parse_departures,
    parse_minute,
)

bp = Blueprint("main", __name__)

SAMPLE_FILES = (
    "agreements.csv",
    "departures_b_central_1.csv",
    "departures_b_central_2.csv",
    "departures_c_eastgate.csv",
    "departures_empty.csv",
)


# ---------------------------------------------------------------------------
# database lifecycle
# ---------------------------------------------------------------------------


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


@bp.teardown_app_request
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


@bp.before_request
def csrf_protect():
    if request.method != "POST" or not current_app.config.get("CSRF_ENABLED", True):
        return None
    token = session.get("csrf_token")
    supplied = request.form.get("csrf_token", "")
    if not token or not secrets.compare_digest(token, supplied):
        abort(400, description="表单已过期，请刷新页面后重试。")
    return None


@bp.app_context_processor
def csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return {"csrf_token": token}


@bp.app_template_filter("clock")
def clock(value) -> str:
    if value is None:
        return "—"
    return format_time(int(value))


@bp.app_context_processor
def inject_constants():
    return {"MAX_SERVICE_MINUTE": MAX_SERVICE_MINUTE}


@bp.app_errorhandler(413)
def too_large(_err):
    flash("上传文件过大（上限 16 MB），请拆分后再试。", "error")
    return redirect(url_for("main.forms"))


@bp.app_errorhandler(400)
def bad_request(err):
    return render_template("error.html", code=400, message=getattr(err, "description", "请求无效。")), 400


@bp.app_errorhandler(404)
def not_found(err):
    return render_template("error.html", code=404, message=getattr(err, "description", "页面或对象不存在。")), 404


@bp.get("/healthz")
def healthz():
    conn = get_db()
    conn.execute("SELECT 1").fetchone()
    return {"ok": True}


# ---------------------------------------------------------------------------
# dashboard
# ---------------------------------------------------------------------------


@bp.get("/")
def index():
    conn = get_db()
    counts = service.stop_counts(conn)
    totals = {
        "agreements": conn.execute("SELECT COUNT(*) AS n FROM agreements").fetchone()["n"],
        "arrivals": conn.execute("SELECT COUNT(*) AS n FROM actual_arrivals").fetchone()["n"],
        "forms": conn.execute("SELECT COUNT(*) AS n FROM handover_forms").fetchone()["n"],
        "departures": conn.execute("SELECT COUNT(*) AS n FROM departure_rows").fetchone()["n"],
    }
    recent_forms = service.list_forms(conn)[:8]
    return render_template(
        "index.html",
        counts=counts,
        totals=totals,
        recent_forms=recent_forms,
    )


# ---------------------------------------------------------------------------
# agreement import (first-time setup)
# ---------------------------------------------------------------------------


@bp.route("/agreements/import", methods=["GET", "POST"])
def agreements_import():
    conn = get_db()
    if conn.execute("SELECT 1 FROM agreements LIMIT 1").fetchone():
        flash("接驳约定已导入，无需重复导入。", "warn")
        return redirect(url_for("main.index"))
    if request.method == "POST":
        upload = request.files.get("agreements")
        try:
            if not upload or not upload.filename:
                raise DataError("请上传接驳约定 CSV。")
            rows = parse_agreements(upload.read(), upload.filename)
            count = service.import_agreements(conn, rows)
        except (DataError, service.ServiceError) as exc:
            flash(str(exc), "error")
            return render_template("agreements_import.html"), 400
        flash(f"已导入 {count} 条接驳约定。", "ok")
        return redirect(url_for("main.index"))
    return render_template("agreements_import.html")


@bp.post("/agreements/import-sample")
def agreements_import_sample():
    conn = get_db()
    if conn.execute("SELECT 1 FROM agreements LIMIT 1").fetchone():
        flash("接驳约定已导入，不能重复执行。", "warn")
        return redirect(url_for("main.index"))
    path = Path(current_app.config["SAMPLES_DIR"]) / "agreements.csv"
    try:
        rows = parse_agreements(path.read_bytes(), "agreements.csv")
        count = service.import_agreements(conn, rows)
    except (OSError, DataError, service.ServiceError) as exc:
        flash(f"载入样例失败：{exc}", "error")
        return redirect(url_for("main.agreements_import"))
    flash(f"内置样例已导入：{count} 条接驳约定。", "ok")
    return redirect(url_for("main.index"))


@bp.get("/samples/<name>")
def download_sample(name):
    if name not in SAMPLE_FILES:
        abort(404)
    directory = Path(current_app.config["SAMPLES_DIR"]).resolve()
    if not (directory / name).is_file():
        abort(404)
    return send_from_directory(directory, name, as_attachment=True)


# ---------------------------------------------------------------------------
# actual arrivals
# ---------------------------------------------------------------------------


@bp.route("/arrivals", methods=["GET", "POST"])
def arrivals():
    conn = get_db()
    if request.method == "POST":
        stop = (request.form.get("stop") or "").strip()
        arr_route = (request.form.get("arr_route") or "").strip()
        arr_trip = (request.form.get("arr_trip") or "").strip()
        minute_text = (request.form.get("arrival_min") or "").strip()
        try:
            if not stop or not arr_route or not arr_trip:
                raise DataError("站点、到达线路、班次均不能为空。")
            arrival_min = parse_minute(minute_text, line=0, source="表单", field="实到分钟")
            service.upsert_arrival(conn, stop, arr_route, arr_trip, arrival_min)
        except (DataError, service.ServiceError) as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.arrivals"))
        flash(
            f"已保存实到：{stop} / {arr_route} / {arr_trip} = {format_time(arrival_min)}"
            f"（第 {arrival_min} 分钟）。",
            "ok",
        )
        return redirect(url_for("main.arrivals"))

    f_stop = (request.args.get("stop") or "").strip()
    f_route = (request.args.get("arr_route") or "").strip()
    rows = service.list_arrivals(conn, f_stop, f_route)
    return render_template(
        "arrivals.html",
        rows=rows,
        stops=service.list_stops(conn),
        arr_routes=service.list_arr_routes(conn),
        f_stop=f_stop,
        f_route=f_route,
    )


# ---------------------------------------------------------------------------
# handover forms
# ---------------------------------------------------------------------------


def _parse_form_fields():
    form_no = (request.form.get("form_no") or "").strip()
    stop = (request.form.get("stop") or "").strip()
    conn_route = (request.form.get("conn_route") or "").strip()
    start_text = (request.form.get("range_start") or "").strip()
    end_text = (request.form.get("range_end") or "").strip()
    if not stop or not conn_route:
        raise DataError("站点和接驳线路均不能为空。")
    range_start = parse_minute(start_text, line=0, source="表单", field="区间首分钟")
    range_end = parse_minute(end_text, line=0, source="表单", field="区间末分钟")
    note = (request.form.get("note") or "").strip()
    upload = request.files.get("departures")
    if not upload or not upload.filename:
        raise DataError("请上传该区间的实发 CSV（零班次可上传仅含表头的文件）。")
    departures = parse_departures(upload.read(), upload.filename)
    return form_no, stop, conn_route, range_start, range_end, departures, note


@bp.route("/forms", methods=["GET", "POST"])
def forms():
    conn = get_db()
    if request.method == "POST":
        try:
            form_no, stop, conn_route, range_start, range_end, departures, note = _parse_form_fields()
            if not form_no:
                raise DataError("请填写交班单单号。")
            form_id = service.create_form(
                conn, form_no, stop, conn_route, range_start, range_end, departures, note
            )
        except (DataError, service.ServiceError) as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.forms"))
        flash(
            f"交班单 {form_no} 已保存（{len(departures)} 条实发，零班次也允许）。",
            "ok",
        )
        return redirect(url_for("main.form_detail", form_id=form_id))

    rows = service.list_forms(conn)
    return render_template(
        "forms.html",
        forms=rows,
        stops=service.list_stops(conn),
        conn_routes=service.list_conn_routes(conn),
    )


@bp.get("/forms/<int:form_id>")
def form_detail(form_id: int):
    conn = get_db()
    try:
        form = service.get_form(conn, form_id)
    except service.ServiceError as exc:
        abort(404, description=str(exc))
    departures = service.form_departures(conn, form_id)
    return render_template("form_detail.html", form=form, departures=departures)


@bp.route("/forms/replace", methods=["GET", "POST"])
def form_replace():
    conn = get_db()
    original = None
    original_no = (request.values.get("form_no") or "").strip()
    if original_no:
        original = service.get_form_by_no(conn, original_no)
        if original is None:
            flash(f"原单号 {original_no} 不存在，无法整份替换。", "error")
            return redirect(url_for("main.forms"))

    if request.method == "POST":
        try:
            form_no, stop, conn_route, range_start, range_end, departures, note = _parse_form_fields()
            if not form_no:
                raise DataError("请填写要更正的原单号。")
            form_id = service.replace_form(
                conn, form_no, stop, conn_route, range_start, range_end, departures, note
            )
        except (DataError, service.ServiceError) as exc:
            flash("更正失败，原交班单保留不变：" + str(exc), "error")
            return redirect(url_for("main.form_replace", form_no=original_no))
        flash(
            f"交班单 {form_no} 已按原单号整份替换（{len(departures)} 条实发）；"
            "改单期间保存的实到已计入后续查询。",
            "ok",
        )
        return redirect(url_for("main.form_detail", form_id=form_id))

    departures = service.form_departures(conn, original["id"]) if original else []
    return render_template(
        "form_replace.html",
        original=original,
        departures=departures,
        stops=service.list_stops(conn),
        conn_routes=service.list_conn_routes(conn),
    )


# ---------------------------------------------------------------------------
# agreement review queries
# ---------------------------------------------------------------------------


@bp.get("/review")
def review():
    conn = get_db()
    f_stop = (request.args.get("stop") or "").strip()
    f_arr = (request.args.get("arr_route") or "").strip()
    f_conn = (request.args.get("conn_route") or "").strip()
    f_status = (request.args.get("status") or "").strip()

    agreements = service.list_agreements(conn, f_stop, f_arr, f_conn)
    # One snapshot for the whole request: detail rows and the stop counters
    # shown on the same page are aggregated from the same evaluation.
    all_results = service.evaluate_all(conn)
    by_id = {res["id"]: res for res in all_results}
    results = [by_id[a["id"]] for a in agreements]
    if f_status:
        results = [r for r in results if r["status"] == f_status]
    counts = service.counts_from_results(all_results)
    for stop in service.list_stops(conn):
        counts.setdefault(
            stop,
            {service.STATUS_OK: 0, service.STATUS_BROKEN: 0, service.STATUS_PENDING: 0, "total": 0},
        )
    return render_template(
        "review.html",
        results=results,
        counts=counts,
        stops=service.list_stops(conn),
        arr_routes=service.list_arr_routes(conn),
        conn_routes=service.list_conn_routes(conn),
        f_stop=f_stop,
        f_arr=f_arr,
        f_conn=f_conn,
        f_status=f_status,
    )


@bp.get("/review/<int:agreement_id>")
def review_detail(agreement_id: int):
    conn = get_db()
    try:
        result = service.evaluate_one(conn, agreement_id)
    except service.ServiceError as exc:
        abort(404, description=str(exc))
    return render_template("review_detail.html", r=result)


# ---------------------------------------------------------------------------
# audit log
# ---------------------------------------------------------------------------


@bp.get("/audit")
def audit_log():
    conn = get_db()
    rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 200").fetchall()
    return render_template("audit.html", entries=rows)
