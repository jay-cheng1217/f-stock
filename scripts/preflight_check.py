# -*- coding: utf-8 -*-
"""動手前預檢(唯讀)——任何有副作用的操作(pipeline 重跑、git 切換/合併、DB 修改、
刪檔)之前必跑。2026-09-30 三連事故(日期誤判→盤中啟動 Phase-1→假棒連鎖污染;
git 合併擊落憑證)的機械化防線:把「先看時鐘、先看現況」變成一個指令。

用法:python -X utf8 scripts/preflight_check.py
輸出每項 OK / WARN / STOP;有 STOP 時退出碼 1,代表「不要做有副作用的操作,先回報」。
本腳本不寫任何檔案、不改任何狀態。
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

from scripts.task_lock import _pid_exists, _read_lock  # noqa: E402

results: list[tuple[str, str, str]] = []
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def add(level: str, item: str, detail: str) -> None:
    results.append((level, item, detail))


def check_clock() -> None:
    from scripts.taiwan_trading_calendar import (is_taiwan_trading_day,
                                                 previous_taiwan_trading_day)
    now = datetime.now()
    trading = is_taiwan_trading_day(now.date())
    prev = previous_taiwan_trading_day(now.date())
    add("OK", "系統時鐘", f"{now:%Y-%m-%d %H:%M} ({'交易日' if trading else '非交易日'});"
        f"前一交易日 {prev}")
    if trading and (8, 30) <= (now.hour, now.minute) < (14, 30):
        add("STOP", "盤中時段", "08:30-14:30 禁止 Phase-1/twstock/任何抓取 run(會寫入未收盤假棒)")


def check_git() -> None:
    def g(*a):
        return subprocess.run(["git", *a], cwd=BASE, capture_output=True, text=True,
                              encoding="utf-8", errors="replace").stdout.strip()
    branch = g("rev-parse", "--abbrev-ref", "HEAD")
    dirty = [ln for ln in g("status", "--porcelain").splitlines() if ln.strip()]
    add("OK" if branch == "main" else "STOP", "git 分支",
        f"{branch}" + ("" if branch == "main" else " — 線上以 main 為準,先回報"))
    add("OK" if not dirty else "WARN", "工作區", "乾淨" if not dirty else f"{len(dirty)} 個未提交異動")
    add("WARN", "git 操作提醒",
        "checkout/merge/reset/rebase 會重寫追蹤檔 mtime → 擊落當日名單憑證(API 503);做了就必須立即重跑 Phase-2")


PIPELINE_KEYS = ("smart_update_auto", "twstock", "daily_pipeline", "shadow_dataA", "ingest_all", "run_weekly_retrain")
PIPELINE_LOCKS = ("smart_update_auto.lock", "daily_pipeline.lock")   # 由 scripts/task_lock.acquire_lock 寫入
LOCK_CLOCK_SLACK = timedelta(seconds=60)    # 容許系統校時造成的誤差;誤差內寧可當成仍在執行

# 指令列放最後一欄:中文路徑會被主控台編碼弄亂,前面幾欄必須不受影響。
PROCESS_QUERY = (
    "$web = @(Get-NetTCPConnection -LocalPort 8001 -State Listen -ErrorAction SilentlyContinue | "
    "ForEach-Object { $_.OwningProcess }); "
    "Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object { $_.Name -like 'python*' } | ForEach-Object { "
    "$created = ''; if ($_.CreationDate) { $created = $_.CreationDate.ToString('s') }; "
    "@($_.ProcessId, $_.Name, $created, [int]($web -contains $_.ProcessId), ($_.CommandLine -replace '\\s+', ' ')) "
    "-join [char]9 }")


class PyProc(NamedTuple):
    pid: int
    name: str
    created: datetime | None
    owns_web_port: bool
    cmdline: str                # 排程以「不論使用者是否登入」執行(Session 0)時,一般程序讀到的是空字串


def query_python_processes() -> dict[int, PyProc]:
    run = subprocess.run(["powershell", "-NoProfile", "-Command", PROCESS_QUERY],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    procs = {}
    for line in run.stdout.split("\n"):
        fields = line.rstrip("\r").split("\t", 4)
        if len(fields) == 5 and fields[0].isdigit():
            pid, name, created, web, cmdline = fields
            procs[int(pid)] = PyProc(int(pid), name, datetime.fromisoformat(created) if created else None,
                                     web == "1", cmdline.strip())
    if os.getpid() not in procs:    # 正向對照:本程序就是 python,清單裡沒有自己代表查詢失敗,不是「沒有程序」
        raise RuntimeError(f"程序清單不完整(rc={run.returncode}) {run.stderr.strip()[:80]}")
    return procs


def live_logs_dir() -> Path:
    """排程的鎖檔在主工作目錄;從分支 worktree 執行時 BASE/logs 裡沒有。"""
    common = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=BASE, capture_output=True, text=True,
                            encoding="utf-8", errors="replace").stdout.strip()    # 主工作目錄回 ".git",分支回絕對路徑
    return ((BASE / common).resolve().parent if common else BASE) / "logs"


def judge_lock(lock: dict, procs: dict[int, PyProc] | None) -> tuple[str, str]:
    """鎖檔內容 + 程序清單(None=查詢失敗)→ (RUNNING / STALE / UNKNOWN, 說明)。"""
    try:
        pid = int(lock["pid"])
    except (KeyError, TypeError, ValueError):
        return "UNKNOWN", "內容壞掉,讀不到 PID"
    who = f"PID {pid},started_at {lock.get('started_at')}"
    if procs is None:
        if _pid_exists(pid):
            return "RUNNING", f"{who}(程序清單查詢失敗,只確認 PID 存活)"
        return "STALE", f"{who},PID 已不存在"
    proc = procs.get(pid)
    blocks_next = ";排程取鎖只看 PID 是否存活,下一次會被它擋下而跳過,先回報"
    if proc is None:
        if _pid_exists(pid):
            return "STALE", f"{who},PID 已被非 python 程序重用{blocks_next}"
        return "STALE", f"{who},PID 已不存在"
    try:
        started = datetime.strptime(str(lock.get("started_at")), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        started = None
    # 寫鎖檔時 PID 屬於鎖檔主人,所以比 started_at 晚啟動的必定是別的程序;無法比對時當成仍在執行。
    if started and proc.created and proc.created > started + LOCK_CLOCK_SLACK:
        return "STALE", f"{who},PID 已被 {proc.created:%Y-%m-%d %H:%M:%S} 才啟動的 {proc.name} 重用{blocks_next}"
    return "RUNNING", who


def check_processes() -> None:
    item = "pipeline 程序"
    logs = live_logs_dir()
    # 先讀鎖檔再查程序:順序相反時,剛啟動的 pipeline 會有鎖檔卻不在清單內,被誤判成殘留。
    locks = {name: _read_lock(logs / name) for name in PIPELINE_LOCKS if (logs / name).exists()}
    try:
        procs = query_python_processes()
    except Exception as exc:  # noqa: BLE001
        procs = None
        add("WARN", item, f"無法查詢程序清單,不能當成沒有在執行: {exc}")
    found = list((procs or {}).values())
    running = sorted({k for p in found for k in PIPELINE_KEYS if k in p.cmdline})
    warnings, owners = [], set()
    for name, lock in locks.items():
        state, detail = judge_lock(lock, procs)
        if state == "RUNNING":
            running.append(f"{name}({detail})")
            owners.add(int(lock["pid"]))
        elif state == "STALE":
            warnings.append(f"殘留鎖檔 {name}: {detail}")
        else:
            warnings.append(f"無法判斷: 鎖檔 {name} {detail}")
    # 網頁伺服器由夜間排程啟動,同樣讀不到指令列;占用 8001 埠就能確認身分,只註記、不每天 WARN。
    web = [p for p in found if not p.cmdline and p.owns_web_port]
    unreadable = [p for p in found if not p.cmdline and p.pid not in owners and not p.owns_web_port]
    if unreadable:
        warnings.append("無法判斷: python 程序讀不到指令列,可能是排程: " + ", ".join(
            f"PID {p.pid}" + (f"({p.created:%m-%d %H:%M:%S} 啟動)" if p.created else "") for p in unreadable))
    if running:
        add("STOP", item, "執行中: " + ", ".join(running) + " — 不要並行操作")
    for detail in warnings:
        add("WARN", item, detail)
    if not running and not warnings and procs is not None:
        add("OK", item, "無" + "".join(f"(PID {p.pid} 讀不到指令列,占用 8001 埠=網頁伺服器)" for p in web))


def check_api() -> None:
    try:
        r = urllib.request.urlopen("http://127.0.0.1:8001/api/entry/canonical", timeout=15)
        d = json.loads(r.read())
        add("OK", "名單 API", f"200, {len(d.get('rows', []))} 檔, trade_date={d.get('trade_date')}")
    except Exception as exc:  # noqa: BLE001
        add("WARN", "名單 API", f"不可用: {str(exc)[:80]}(憑證失效時正確修法=重跑 Phase-2,不可碰 mtime)")


def check_residue() -> None:
    today = date.today().isoformat()
    now = datetime.now()
    from scripts.taiwan_trading_calendar import is_taiwan_trading_day
    before_close = is_taiwan_trading_day(now.date()) and (now.hour, now.minute) < (14, 30)
    bad, unparsed = [], []
    for f in glob.glob(str(BASE / "日K資料" / "*.csv")):
        try:
            # 日K 每列含大量指標欄(>300 bytes),只讀檔尾會切到半行;讀 16KB 取最後完整一行
            with open(f, "rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - 16384))
                lines = fh.read().decode("utf-8", "replace").strip().splitlines()
            last = lines[-1] if lines else ""
        except Exception:  # noqa: BLE001
            continue
        d = last[:10]
        if not DATE_RE.fullmatch(d):
            unparsed.append(Path(f).stem)
            continue
        if d > today or (before_close and d == today):
            bad.append(Path(f).stem)
    if unparsed:
        add("WARN", "日K 末行無法解析", f"{len(unparsed)} 檔(如 {', '.join(unparsed[:3])}),未納入判定")
    add("STOP" if bad else "OK", "日K 未收盤假棒",
        (f"{len(bad)} 檔含未收盤/未來日期列(如 {', '.join(bad[:5])}),ingest 前必須隔離清除") if bad else "無")
    models = [Path(p).name for p in glob.glob(str(BASE / "ml" / "models" / f"*{today}*"))]
    if before_close and models:
        add("STOP", "當日模型產物", f"盤中出現 {len(models)} 個當日檔(如 {models[0]}),疑似污染")


INGEST_SOURCES = (("日K資料", "*.csv"), ("月營收", "revenue_*.csv"), ("季報財務", "financial_*.csv"),
                  ("集保分散", "tdcc_summary.csv"), ("大盤指數", "index_*.csv"))


def newest_source_mtimes(base: Path = BASE) -> dict[str, float]:
    out = {}
    for folder, pattern in INGEST_SOURCES:
        times = [p.stat().st_mtime for p in (base / folder).glob(pattern) if p.is_file()]
        if times:
            out[folder] = max(times)
    return out


def pending_ingest(newest: dict[str, float], db_mtime: float | None, dry_run: dict | None,
                   slack_s: float = 60) -> list[str]:
    """資料目錄晚於「上次匯入(stock.duckdb 修改時間)」與「上次 PASS 的匯入預演」者 = 下次排程匯入才會第一次碰到的變動。"""
    marks = [db_mtime or 0.0]
    if dry_run and dry_run.get("verdict") == "PASS":
        marks.append(float(dry_run.get("finished_ts") or 0.0))
    last_ok = max(marks)
    return sorted(folder for folder, t in newest.items() if t > last_ok + slack_s)


def check_ingest_pending() -> None:
    from backend.config import DUCKDB_PATH

    report = BASE / "logs" / "ingest_dry_run_latest.json"
    dry = json.loads(report.read_text(encoding="utf-8")) if report.exists() else None
    db = Path(DUCKDB_PATH)
    newer = pending_ingest(newest_source_mtimes(), db.stat().st_mtime if db.exists() else None, dry)
    if dry and dry.get("verdict") == "FAIL" and newer:
        add("WARN", "匯入預演", f"上次預演 FAIL({dry.get('finished_at')}),且 {', '.join(newer)} 之後又有變動")
    elif newer:
        add("WARN", "匯入預演", f"{', '.join(newer)} 在上次匯入與上次預演之後被改過;下次排程匯入前先跑 "
            "python -X utf8 scripts/ingest_dry_run.py")
    else:
        add("OK", "匯入預演", "資料目錄沒有晚於上次匯入或上次預演的變動")


def main() -> int:
    for fn in (check_clock, check_git, check_processes, check_api, check_residue, check_ingest_pending):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            add("WARN", fn.__name__, f"檢查失敗: {exc}")
    width = max(len(i) for _, i, _ in results)
    for level, item, detail in results:
        print(f"[{level:4}] {item:<{width}}  {detail}")
    stops = [r for r in results if r[0] == "STOP"]
    print("\n結論:", "有 STOP — 不要做有副作用的操作,先回報用戶" if stops else "可進行(仍須逐步驗證)")
    return 1 if stops else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
