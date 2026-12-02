"""Read-only review summary for the night-bus connection desk.

Prints every agreement verdict (ok / broken / pending) and the three per-stop
counters from one saved snapshot.  Never writes to the database.

Usage:
    python check_dry_run.py --db data/nightbus.sqlite3
    python check_dry_run.py --db data/nightbus.sqlite3 --stop 中央站 --json

Exit codes: 0 = no broken agreements, 1 = at least one broken agreement,
2 = input / database error.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from nightbus import service  # noqa: E402
from nightbus.db import connect  # noqa: E402
from nightbus.parsing import format_time  # noqa: E402


def _result_to_dict(res: dict) -> dict:
    return {
        "id": res["id"],
        "stop": res["stop"],
        "arr_route": res["arr_route"],
        "arr_trip": res["arr_trip"],
        "conn_route": res["conn_route"],
        "min_minutes": res["min_minutes"],
        "max_minutes": res["max_minutes"],
        "arrival_min": res["arrival_min"],
        "window": [res["window_start"], res["window_end"]],
        "status": res["status"],
        "options": [
            {
                "conn_trip": o["conn_trip"],
                "departure_min": o["departure_min"],
                "form_no": o["form_no"],
                "wait_minutes": o["departure_min"] - res["arrival_min"]
                if res["arrival_min"] is not None
                else None,
            }
            for o in res["options"]
        ],
        "reasons": res["reasons"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读接驳复盘汇总")
    parser.add_argument("--db", required=True, help="SQLite 数据库路径")
    parser.add_argument("--stop", default="", help="只看指定站点")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON")
    args = parser.parse_args(argv)

    if not Path(args.db).is_file():
        print(f"数据库不存在：{args.db}", file=sys.stderr)
        return 2

    conn: sqlite3.Connection | None = None
    try:
        conn = connect(args.db)
        results = service.evaluate_all(conn)
        if args.stop:
            results = [r for r in results if r["stop"] == args.stop]
        counts = service.stop_counts(conn)
        if args.stop:
            counts = {args.stop: counts.get(args.stop, {"ok": 0, "broken": 0, "pending": 0, "total": 0})}
        broken = [r for r in results if r["status"] == service.STATUS_BROKEN]

        if args.as_json:
            payload = {
                "stop_counts": counts,
                "agreements": [_result_to_dict(r) for r in results],
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for stop, c in counts.items():
                print(
                    f"[{stop}] 可接 {c['ok']} / 断接 {c['broken']} / 待补 {c['pending']} "
                    f"/ 合计 {c['total']}"
                )
            print("-" * 72)
            for r in results:
                window = (
                    f"{format_time(r['window_start'])}-{format_time(r['window_end'])}"
                    if r["window_start"] is not None
                    else "—"
                )
                arrival = format_time(r["arrival_min"]) if r["arrival_min"] is not None else "缺实到"
                print(
                    f"#{r['id']} {r['stop']} {r['arr_route']}/{r['arr_trip']} -> {r['conn_route']} "
                    f"实到 {arrival} 窗口 {window} => {r['status']}"
                )
                if r["status"] == "ok":
                    detail = ", ".join(
                        f"{o['conn_trip']}@{format_time(o['departure_min'])}" for o in r["options"]
                    )
                    print(f"    可接班次: {detail}")
                for reason in r["reasons"]:
                    print(f"    {reason}")
        return 1 if broken else 0
    except (sqlite3.Error, service.ServiceError) as exc:
        print(f"出错：{exc}", file=sys.stderr)
        return 2
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
