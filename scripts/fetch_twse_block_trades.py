# -*- coding: utf-8 -*-
"""抓證交所「鉅額交易日成交資訊-單一證券」(BFIAUU) 的逐日原始 payload 存入快取(研究用,不寫任何正式資料目錄)。

為什麼需要:上市官方行情表(MI_INDEX)的成交股數含鉅額交易,上櫃(no1430)不含;日K 的 Volume 以官方行情為準,
所以上市股的量能會被鉅額灌大(2026-12-07 三商 2905:行情量含一筆 36,000 張逐筆鉅額)。要評估影響得先有鉅額歷史。
事前登記與結果見 docs/RESEARCH_block_trade_volume_20261213.md(回測票 #47);本檔只負責把原始資料備齊。

行為:
- 交易日清單取自官方行情快取 logs/official_daily_history_cache/twse/*.json.gz 的檔名(行情有哪天就問哪天)。
- 一天一個請求、兩次請求之間固定間隔(預設 3.5 秒);已有快取檔的日期跳過,所以可中斷續跑。
- 回應必須 stat=OK、date 等於查詢日、明細股數加總等於「總計」列才寫入快取;否則重試,
  連續失敗的日期達上限就停手(不硬打可能已擋 IP 的端點——同一個 IP 還要跑 07:00 與晚間排程)。
- 證交所對「當日沒有鉅額」與「非交易日」回的都是 stat=OK 且 data 空陣列,分不出來。空資料日照樣存檔,
  之後用 --recheck-empty 再問一次:第二次有資料代表第一次是端點異常,會覆寫快取並列出。
- 交易日 06:00~15:00 不啟動、跑到這個時段會自己停:不與 07:00 Phase-2 及盤中工具搶證交所額度。

用法:
  python -X utf8 scripts/fetch_twse_block_trades.py                  # 抓缺的日期
  python -X utf8 scripts/fetch_twse_block_trades.py --recheck-empty  # 重問空資料日
  python -X utf8 scripts/fetch_twse_block_trades.py --status         # 只看快取涵蓋狀況,不連線
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import requests

BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from scripts.taiwan_trading_calendar import is_taiwan_trading_day  # noqa: E402

TAPE_CACHE = BASE_DIR / "logs" / "official_daily_history_cache" / "twse"
CACHE = BASE_DIR / "logs" / "official_block_trade_cache" / "twse"
LOG_PATH = BASE_DIR / "logs" / "block_trade_fetch.log"
URL = "https://www.twse.com.tw/rwd/zh/block/BFIAUU"
TOTAL_LABEL = "總計"
FIELDS = ["證券代號", "證券名稱", "交易別", "成交價", "成交股數", "成交金額"]
TRADE_TYPES = {"配對交易": "paired", "逐筆交易": "auction"}
QUIET_HOURS = (6, 15)          # 交易日這個時段不連線
RETRY_WAITS = (15, 45, 120)    # 單一日期的重試間隔(秒)
MAX_CONSECUTIVE_FAILED_DAYS = 3


class BlockTradePayloadError(RuntimeError):
    """回應不符合契約(訊息一律帶原始值,方便事後判斷是端點改版還是被擋)。"""


def _number(text: object) -> float:
    return float(str(text).replace(",", "").strip())


def parse_payload(payload: dict, date8: str) -> list[dict]:
    """驗證並解析一天的 payload,回明細列(不含「總計」);當日無鉅額回空 list。

    契約:stat=OK、date 等於查詢日、欄位順序不變、明細股數加總等於「總計」列。
    金額不納入硬性檢查——外幣 ETF 的成交金額是換匯後才加進總計,逐列加總本來就對不上。
    """
    if not isinstance(payload, dict):
        raise BlockTradePayloadError(f"{date8}: payload is {type(payload).__name__}, not an object")
    if payload.get("stat") != "OK":
        raise BlockTradePayloadError(f"{date8}: stat={payload.get('stat')!r}")
    if str(payload.get("date")) != date8:
        raise BlockTradePayloadError(f"{date8}: payload date={payload.get('date')!r} title={payload.get('title')!r}")
    data = payload.get("data")
    if not isinstance(data, list):
        raise BlockTradePayloadError(f"{date8}: data is {type(data).__name__}")
    if not data:
        return []
    if payload.get("fields") != FIELDS:
        raise BlockTradePayloadError(f"{date8}: fields={payload.get('fields')!r}")
    totals = [row for row in data if str(row[0]).strip() == TOTAL_LABEL]
    if len(totals) != 1 or data[-1] is not totals[0]:
        raise BlockTradePayloadError(f"{date8}: expected one trailing total row, last row={data[-1]!r}")
    rows = []
    for row in data[:-1]:
        if len(row) != len(FIELDS) or row[2] not in TRADE_TYPES:
            raise BlockTradePayloadError(f"{date8}: unexpected row {row!r}")
        rows.append({"date": f"{date8[:4]}-{date8[4:6]}-{date8[6:]}", "ticker": str(row[0]).strip(),
                     "name": str(row[1]).strip(), "trade_type": TRADE_TYPES[row[2]],
                     "price": _number(row[3]), "shares": _number(row[4]), "amount": _number(row[5])})
    shares = sum(r["shares"] for r in rows)
    if shares != _number(totals[0][4]):
        raise BlockTradePayloadError(f"{date8}: detail shares {shares:.0f} != total row {totals[0][4]!r}")
    return rows


def quiet_hours_reason(now: datetime) -> str | None:
    """交易日 06:00~15:00 回拒絕理由,其餘回 None。"""
    if is_taiwan_trading_day(now.date()) and QUIET_HOURS[0] <= now.hour < QUIET_HOURS[1]:
        return (f"trading day {now:%Y-%m-%d %H:%M} is inside the {QUIET_HOURS[0]:02d}:00-{QUIET_HOURS[1]:02d}:00 "
                "quiet window (morning pipeline + market hours)")
    return None


def tape_trading_days() -> list[str]:
    return sorted(p.name[:8] for p in TAPE_CACHE.glob("*.json.gz") if p.name[:8].isdigit())


def cache_path(date8: str) -> Path:
    return CACHE / f"{date8}.json.gz"


def read_cached(date8: str) -> dict:
    with gzip.open(cache_path(date8), "rt", encoding="utf-8") as handle:
        return json.load(handle)


def _write_cached(date8: str, payload: dict) -> None:
    path = cache_path(date8)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")   # 暫存檔建在目標目錄(Windows 暫存目錄 ACL 陷阱)
    with gzip.open(temp, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
    os.replace(temp, path)


def _log(message: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}"
    print(line, flush=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def _download(date8: str, session: requests.Session) -> tuple[dict, list[dict]]:
    response = session.get(URL, params={"date": date8, "selectType": "S", "response": "json"}, timeout=60)
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:
        raise BlockTradePayloadError(f"{date8}: non-JSON body {response.text[:120]!r}") from exc
    return payload, parse_payload(payload, date8)


def fetch_day(date8: str, session: requests.Session, sleep=time.sleep) -> list[dict] | None:
    """抓一天並寫入快取;重試後仍失敗回 None(不寫檔)。"""
    for attempt in range(len(RETRY_WAITS) + 1):
        try:
            payload, rows = _download(date8, session)
        except Exception as exc:  # noqa: BLE001 - 網路與契約錯誤同樣重試
            if attempt == len(RETRY_WAITS):
                _log(f"FAIL {date8}: {exc}")
                return None
            sleep(RETRY_WAITS[attempt])
            continue
        _write_cached(date8, payload)
        return rows
    return None


def load_block_trades(dates: list[str] | None = None) -> pd.DataFrame:
    """由快取讀出明細(date, ticker, name, trade_type, price, shares, amount);快取裡每一天都重新驗證。"""
    rows: list[dict] = []
    for date8 in dates if dates is not None else sorted(p.name[:8] for p in CACHE.glob("*.json.gz")):
        rows.extend(parse_payload(read_cached(date8), date8))
    return pd.DataFrame(rows, columns=["date", "ticker", "name", "trade_type", "price", "shares", "amount"])


def status() -> dict:
    days = tape_trading_days()
    cached = [d for d in days if cache_path(d).exists()]
    empty = [d for d in cached if not parse_payload(read_cached(d), d)]
    return {"tape_days": len(days), "cached": len(cached), "missing": len(days) - len(cached),
            "empty_days": len(empty), "first": days[0] if days else None, "last": days[-1] if days else None,
            "empty_list": empty}


def run(interval: float, max_days: int | None, recheck_empty: bool) -> int:
    reason = quiet_hours_reason(datetime.now())
    if reason:
        _log(f"refuse to start: {reason}")
        return 3
    days = tape_trading_days()
    if recheck_empty:
        todo = [d for d in days if cache_path(d).exists() and not parse_payload(read_cached(d), d)]
    else:
        todo = [d for d in days if not cache_path(d).exists()]
    if max_days:
        todo = todo[:max_days]
    _log(f"start: {len(todo)} days to fetch ({'recheck empty' if recheck_empty else 'missing'}), interval {interval}s")
    session = requests.Session()
    session.headers["User-Agent"] = "Mozilla/5.0 (block-trade-research)"
    done = failed = consecutive = changed = 0
    for index, date8 in enumerate(todo):
        if quiet_hours_reason(datetime.now()):
            _log(f"stop: reached the quiet window with {len(todo) - index} days left")
            return 3
        rows = fetch_day(date8, session)
        if rows is None:
            failed += 1
            consecutive += 1
            if consecutive >= MAX_CONSECUTIVE_FAILED_DAYS:
                _log(f"abort: {consecutive} consecutive days failed (endpoint down or IP throttled); done={done}")
                return 2
        else:
            done += 1
            consecutive = 0
            if recheck_empty and rows:
                changed += 1
                _log(f"RECHECK {date8}: first answer was empty, now {len(rows)} rows (cache overwritten)")
        if (index + 1) % 50 == 0:
            _log(f"progress {index + 1}/{len(todo)} last={date8} failed={failed}")
        time.sleep(interval)
    _log(f"finished: fetched={done} failed={failed}" + (f" recheck_changed={changed}" if recheck_empty else ""))
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--interval", type=float, default=3.5, help="seconds between requests")
    parser.add_argument("--max-days", type=int, help="fetch at most this many days (smoke test)")
    parser.add_argument("--recheck-empty", action="store_true", help="re-ask the days cached as empty")
    parser.add_argument("--status", action="store_true", help="print cache coverage and exit (no network)")
    args = parser.parse_args()
    if args.status:
        print(json.dumps(status(), ensure_ascii=False))
        return
    sys.exit(run(args.interval, args.max_days, args.recheck_empty))


if __name__ == "__main__":
    main()
