"""CSV parsing and validation for night-bus review data.

Minutes are counted from the service day's midnight and keep accumulating past
midnight (25:10 -> 1510).  Minute cells accept either a plain integer (``65``)
or a clock string (``01:05`` / ``25:10``).
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass

TIME_RE = re.compile(r"^(\d{1,2}):([0-5]\d)$")
INT_RE = re.compile(r"^\d+$")
MAX_SERVICE_MINUTE = 47 * 60 + 59


class DataError(ValueError):
    """User-correctable input problem."""


@dataclass(frozen=True)
class AgreementRow:
    stop: str
    arr_route: str
    arr_trip: str
    conn_route: str
    min_minutes: int
    max_minutes: int


@dataclass(frozen=True)
class DepartureRow:
    conn_trip: str
    departure_min: int


AGREEMENT_HEADERS: dict[str, tuple[str, ...]] = {
    "stop": ("stop", "站点", "站名", "车站"),
    "arr_route": ("arr_route", "到达线路"),
    "arr_trip": ("arr_trip", "到达班次", "到达车次", "班次"),
    "conn_route": ("conn_route", "接驳线路", "换乘线路", "发车线路"),
    "min_minutes": ("min_minutes", "min", "最小等待", "等待下限", "最小等待分钟", "下限"),
    "max_minutes": ("max_minutes", "max", "最大等待", "等待上限", "最大等待分钟", "上限"),
}

DEPARTURE_HEADERS: dict[str, tuple[str, ...]] = {
    "conn_trip": ("conn_trip", "trip", "班次", "车次", "班次号"),
    "departure_min": (
        "departure_min",
        "departure",
        "实发分钟",
        "实发",
        "发车分钟",
        "发车时刻",
        "发车",
    ),
}


def parse_minute(value: str, *, line: int, source: str, field: str) -> int:
    text = (value or "").strip()
    if not text:
        raise DataError(f"{source} 第 {line} 行：{field}不能为空。")
    if INT_RE.fullmatch(text):
        total = int(text)
    else:
        m = TIME_RE.fullmatch(text)
        if not m:
            raise DataError(
                f"{source} 第 {line} 行：{field} {value!r} 格式无效，"
                "应为非负整数分钟或 HH:MM；过午夜请继续累加（如 24:55、25:10）。"
            )
        total = int(m.group(1)) * 60 + int(m.group(2))
    if total > MAX_SERVICE_MINUTE:
        raise DataError(f"{source} 第 {line} 行：{field} {value!r} 超出服务日范围（最大 47:59）。")
    return total


def format_time(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _decode(data: bytes, source: str) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DataError(f"{source} 不是 UTF-8 编码的 CSV 文件。") from exc


def _resolve_headers(fieldnames, spec, source: str) -> dict[str, str]:
    if not fieldnames:
        raise DataError(f"{source} 缺少表头。")
    lookup: dict[str, str] = {}
    for raw in fieldnames:
        if raw is None:
            continue
        key = raw.strip().lower()
        if key and key not in lookup:
            lookup[key] = raw
    resolved: dict[str, str] = {}
    for canonical, aliases in spec.items():
        found: str | None = None
        for alias in aliases:
            if alias.lower() in lookup:
                if found is not None:
                    raise DataError(
                        f"{source} 中列 {found!r} 与 {lookup[alias.lower()]!r} 都映射到同一字段，"
                        "请只保留一列。"
                    )
                found = lookup[alias.lower()]
        if found is None:
            raise DataError(f"{source} 缺少必需列：{canonical}（可用表头别名：{'、'.join(aliases)}）。")
        resolved[canonical] = found
    return resolved


def _cell(row: dict, headers: dict[str, str], key: str) -> str:
    return (row.get(headers[key]) or "").strip()


def _read_rows(data: bytes, source: str, spec: dict[str, tuple[str, ...]]):
    text = _decode(data, source)
    reader = csv.DictReader(io.StringIO(text, newline=""))
    headers = _resolve_headers(reader.fieldnames, spec, source)
    return reader, headers


def parse_agreements(data: bytes, source: str = "agreements.csv") -> list[AgreementRow]:
    reader, headers = _read_rows(data, source, AGREEMENT_HEADERS)
    rows: list[AgreementRow] = []
    seen: dict[tuple[str, str, str, str], int] = {}
    for raw in reader:
        line = reader.line_num
        if all(not (value or "").strip() for value in raw.values() if value is not None):
            continue
        stop = _cell(raw, headers, "stop")
        arr_route = _cell(raw, headers, "arr_route")
        arr_trip = _cell(raw, headers, "arr_trip")
        conn_route = _cell(raw, headers, "conn_route")
        if not stop or not arr_route or not arr_trip or not conn_route:
            raise DataError(f"{source} 第 {line} 行：站点、到达线路、到达班次、接驳线路均不能为空。")
        min_text = _cell(raw, headers, "min_minutes")
        max_text = _cell(raw, headers, "max_minutes")
        if not INT_RE.fullmatch(min_text) or not INT_RE.fullmatch(max_text):
            raise DataError(f"{source} 第 {line} 行：等待上下限必须是非负整数分钟。")
        min_minutes, max_minutes = int(min_text), int(max_text)
        if min_minutes > max_minutes:
            raise DataError(f"{source} 第 {line} 行：等待下限不能大于上限。")
        if max_minutes > MAX_SERVICE_MINUTE:
            raise DataError(f"{source} 第 {line} 行：等待上限过大。")
        key = (stop, arr_route, arr_trip, conn_route)
        if key in seen:
            raise DataError(
                f"{source} 第 {line} 行：同一站点/到达班次/接驳线路的约定重复"
                f"（首次见第 {seen[key]} 行）。"
            )
        seen[key] = line
        rows.append(AgreementRow(stop, arr_route, arr_trip, conn_route, min_minutes, max_minutes))
    return rows


def parse_departures(data: bytes, source: str = "departures.csv") -> list[DepartureRow]:
    reader, headers = _read_rows(data, source, DEPARTURE_HEADERS)
    rows: list[DepartureRow] = []
    seen: dict[str, int] = {}
    for raw in reader:
        line = reader.line_num
        if all(not (value or "").strip() for value in raw.values() if value is not None):
            continue
        conn_trip = _cell(raw, headers, "conn_trip")
        if not conn_trip:
            raise DataError(f"{source} 第 {line} 行：班次号不能为空。")
        departure_min = parse_minute(
            _cell(raw, headers, "departure_min"),
            line=line,
            source=source,
            field="实发分钟",
        )
        if conn_trip in seen:
            raise DataError(
                f"{source} 第 {line} 行：班次 {conn_trip} 重复出现"
                f"（首次见第 {seen[conn_trip]} 行），同一交班单内每班仅一条实发。"
            )
        seen[conn_trip] = line
        rows.append(DepartureRow(conn_trip, departure_min))
    rows.sort(key=lambda r: (r.departure_min, r.conn_trip))
    return rows
