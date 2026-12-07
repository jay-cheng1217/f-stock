# -*- coding: utf-8 -*-
"""證交所鉅額交易抓取器:payload 契約與離峰時段判斷(不連線)。"""
from datetime import datetime

import pytest

import scripts.fetch_twse_block_trades as b


def _payload(date8="20261120", rows=None, total="1,117,000", **overrides):
    rows = rows if rows is not None else [
        ["2303", "聯電", "配對交易", "88.20", "1,017,000", "89,699,400"],
        ["2317", "鴻海", "逐筆交易", "214.65", "100,000", "21,465,000"],
    ]
    data = rows + [[b.TOTAL_LABEL, "", "", "", total, "111,164,400"]] if rows else []
    return {"stat": "OK", "date": date8, "title": "x", "fields": b.FIELDS, "data": data, **overrides}


def test_parse_payload_returns_detail_rows_without_the_total_row():
    rows = b.parse_payload(_payload(), "20261120")
    assert [(r["ticker"], r["trade_type"], r["shares"]) for r in rows] == [
        ("2303", "paired", 1_017_000.0), ("2317", "auction", 100_000.0)]
    assert rows[0]["date"] == "2026-11-20" and rows[0]["price"] == 88.2


def test_day_without_block_trades_is_an_empty_list_not_an_error():
    # 證交所對「當日無鉅額」與「非交易日」都回 stat=OK + 空陣列(2026-12-06 週日實測)
    assert b.parse_payload(_payload(rows=[]), "20261120") == []


@pytest.mark.parametrize("payload, needle", [
    (_payload(stat="查詢日期大於今日，請重新查詢!"), "stat="),
    (_payload(date8="20261119"), "payload date='20261119'"),          # 問 A 日回 B 日
    (_payload(total="9,999,000"), "detail shares 1117000 != total row"),
    (_payload(fields=["證券代號"]), "fields="),
    (_payload(rows=[["2303", "聯電", "新交易別", "88.20", "1,117,000", "1"]]), "unexpected row"),
    ({"stat": "OK", "date": "20261120", "data": None}, "data is NoneType"),
])
def test_contract_violations_raise_with_the_raw_value(payload, needle):
    with pytest.raises(b.BlockTradePayloadError) as error:
        b.parse_payload(payload, "20261120")
    assert needle in str(error.value)


def test_foreign_currency_amount_mismatch_is_tolerated():
    # 外幣 ETF 的金額換匯後才進總計,逐列金額加總本來就對不上;只有股數是硬性檢查
    payload = _payload()
    payload["data"][-1][5] = "999"
    assert len(b.parse_payload(payload, "20261120")) == 2


@pytest.mark.parametrize("now, refused", [
    (datetime(2026, 12, 7, 5, 59), False),     # 週一清晨
    (datetime(2026, 12, 7, 6, 0), True),
    (datetime(2026, 12, 7, 14, 59), True),
    (datetime(2026, 12, 7, 15, 0), False),
    (datetime(2026, 12, 6, 10, 0), False),     # 週日白天不擋
])
def test_quiet_window_only_applies_on_trading_days(now, refused):
    assert (b.quiet_hours_reason(now) is not None) is refused


def test_failed_day_is_not_written_to_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "CACHE", tmp_path)
    monkeypatch.setattr(b, "LOG_PATH", tmp_path / "fetch.log")
    answers = iter([_payload(stat="系統忙線中")] * 4)
    monkeypatch.setattr(b, "_download", lambda d, s: (None, b.parse_payload(next(answers), d)))
    waits = []
    assert b.fetch_day("20261120", session=None, sleep=waits.append) is None
    assert waits == list(b.RETRY_WAITS) and not list(tmp_path.glob("*.gz"))
    assert "FAIL 20261120" in (tmp_path / "fetch.log").read_text(encoding="utf-8")


def test_good_day_round_trips_through_the_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(b, "CACHE", tmp_path)
    monkeypatch.setattr(b, "_download", lambda d, s: (_payload(), b.parse_payload(_payload(), d)))
    assert len(b.fetch_day("20261120", session=None)) == 2
    frame = b.load_block_trades(["20261120"])
    assert frame.shares.sum() == 1_117_000 and list(frame.ticker) == ["2303", "2317"]
