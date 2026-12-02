import pytest

from nightbus.parsing import (
    DataError,
    parse_agreements,
    parse_departures,
    parse_minute,
)


def test_parse_minute_integer_and_clock():
    assert parse_minute("65", line=1, source="t", field="x") == 65
    assert parse_minute("01:05", line=1, source="t", field="x") == 65
    assert parse_minute("24:00", line=1, source="t", field="x") == 1440
    assert parse_minute("25:10", line=1, source="t", field="x") == 1510
    assert parse_minute("00:00", line=1, source="t", field="x") == 0


def test_parse_minute_rejects_bad_values():
    with pytest.raises(DataError):
        parse_minute("", line=2, source="t", field="x")
    with pytest.raises(DataError):
        parse_minute("abc", line=2, source="t", field="x")
    with pytest.raises(DataError):
        parse_minute("48:00", line=2, source="t", field="x")
    with pytest.raises(DataError):
        parse_minute("12:60", line=2, source="t", field="x")


AGREEMENT_CSV = (
    "stop,arr_route,arr_trip,conn_route,min_minutes,max_minutes\n"
    "中央站,A,A1,B,3,15\n"
    "东门,B,B1,C,5,12\n"
)


def test_parse_agreements_ok():
    rows = parse_agreements(AGREEMENT_CSV.encode(), "agreements.csv")
    assert len(rows) == 2
    assert rows[0].stop == "中央站"
    assert rows[0].min_minutes == 3 and rows[0].max_minutes == 15


def test_parse_agreements_chinese_headers():
    data = "站点,到达线路,到达班次,接驳线路,下限,上限\n南苑,C,C1,D,2,6\n".encode()
    rows = parse_agreements(data, "c.csv")
    assert rows[0].stop == "南苑" and rows[0].conn_route == "D"


def test_parse_agreements_duplicate_rejected():
    data = AGREEMENT_CSV + "中央站,A,A1,B,1,2\n"
    with pytest.raises(DataError):
        parse_agreements(data.encode(), "agreements.csv")


def test_parse_agreements_bad_bounds():
    data = (
        "stop,arr_route,arr_trip,conn_route,min_minutes,max_minutes\n"
        "中央站,A,A1,B,20,5\n"
    )
    with pytest.raises(DataError):
        parse_agreements(data.encode(), "agreements.csv")


def test_parse_agreements_missing_column():
    data = "stop,arr_route,arr_trip,conn_route\n中央站,A,A1,B\n".encode()
    with pytest.raises(DataError):
        parse_agreements(data, "agreements.csv")


def test_parse_departures_ok_and_sorted():
    data = b"conn_trip,departure_min\nB2,1494\nB1,1445\n"
    rows = parse_departures(data, "d.csv")
    assert [r.conn_trip for r in rows] == ["B1", "B2"]
    assert rows[0].departure_min == 1445


def test_parse_departures_clock_minutes():
    data = b"trip,\xe5\x8f\x91\xe8\xbd\xa6\nB1,24:05\n"
    rows = parse_departures(data, "d.csv")
    assert rows[0].conn_trip == "B1" and rows[0].departure_min == 1445


def test_parse_departures_zero_rows_allowed():
    rows = parse_departures(b"conn_trip,departure_min\n", "empty.csv")
    assert rows == []


def test_parse_departures_duplicate_trip_rejected():
    data = b"conn_trip,departure_min\nB1,1445\nB1,1460\n"
    with pytest.raises(DataError):
        parse_departures(data, "d.csv")


def test_parse_departures_missing_trip():
    with pytest.raises(DataError):
        parse_departures(b"conn_trip,departure_min\n,1445\n", "d.csv")
