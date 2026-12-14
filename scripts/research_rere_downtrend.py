# -*- coding: utf-8 -*-
"""回測票 #52 BT-rere-downtrend:rere 在趨勢下坡時做了什麼、系統擋掉什麼、有沒有保守版(唯讀研究)

登記文件:docs/RESEARCH_rere_downtrend_20261214.md(判準寫死;文件未提交時 run 拒絕算報酬)。
用法:python -X utf8 scripts/research_rere_downtrend.py selftest|state|count|run|extra [--data-root F:/stock]
  selftest  合成資料檢查,不讀任何真實資料
  state     只列狀態:大盤季線下期間、對方各筆進場日的大盤/個股狀態、正式產生器的子型態判定(不算前瞻報酬)
  count     只數 H1 訊號數與 H2 事件數(不算前瞻報酬)
  run       需登記文件已提交;算 H1、H2、描述項,以及對方各筆部位與同日流動池的比較
  extra     登記後才追加的描述(基準率、流動池依大盤狀態、兩段反彈);不影響判決
分支工作目錄沒有日K:加 --data-root 指向主工作目錄(只讀取,不寫入)。輸出寫在本工作目錄的 ml/reports/。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from ml.corporate_actions import backward_adjustment_multiplier, load_action_calendar, load_price_continuity_calendar  # noqa: E402

DOC = "docs/RESEARCH_rere_downtrend_20261214.md"
OUT = REPO / "ml" / "reports" / "bt_rere_downtrend.json"

# ---- 定義(與登記文件第 2 節一致)----
MA_WIN, SLOPE_WIN = 60, 5              # 下坡=收盤在 60 日均線之下;強下坡=再加 60 日均線低於 5 個交易日前
# ---- H1:季線下的洗盤型(與登記文件第 4 節一致)----
START, LIQ, LIMIT_UP = "2020-04-01", 500_000, 0.095
WASH_MIN, V20_BAND, VR_MAX = 0.05, 0.05, 1.2
HOLD, HOLDS, COOLDOWN = 60, (10, 20, 60), 20
COST, BIG_LOSS, STOP = 0.585, -20.0, 0.40      # 來回成本(%)、大賠門檻(%)、並列用的災難停損
H1_MIN_YEAR_N, H1_NEED_YEARS = 100, 4
# ---- H2:結算前恐慌(與登記文件第 5 節一致)----
SETTLE_DROP, ETF_COST, H2_MIN_EVENTS = -0.01, 0.385, 8
H2_NEED_WIN, H2_WORST = 0.60, -3.0

# 對方有日期可查的進場(來源=docs/rere_strategy.md 各日條目;basis 說明日期的可靠程度)
# (代號, 名稱, 進場日, 價位, 金額萬元, 類型, 出場日, 出場價, basis)
TRADES = [
    ("8096", "擎亞", "2026-06-30", 155.5, 358, "事件前埋伏", None, None, "自述六月底;代表日"),
    ("3227", "原相", "2026-07-02", 236.7, 2840, "洗盤蹲點+催化劑", None, None, "7/1~7/2 建倉;代表日"),
    ("8150", "南茂", "2026-07-02", 103.8, 830, "發動後回踩", None, None, "成交截圖"),
    ("1815", "富喬(試單)", "2026-07-03", 100.0, 50, "轉機試單", None, None, "自述+價格反查"),
    ("00663L", "正2", "2026-07-14", 98.5, 394, "結算前恐慌", "2026-07-15", 103.0, "成交明細"),
    ("8150", "南茂(跌停撿)", "2026-07-14", 104.0, None, "結算前恐慌", "2026-07-16", None, "自述+對帳"),
    ("1303", "南亞", "2026-08-26", 190.0, 920, "洗盤蹲點", None, None, "自述"),
    ("8150", "南茂(80幾蹲)", "2026-09-11", 87.0, None, "季線下打底", None, None, "自述80幾;9/8~9/17 的中間日〔推論〕"),
    ("6278", "台表科(第一次)", "2026-09-23", 203.0, 7440, "洗盤蹲點", "2026-10-13", None, "自述9/21~25;代表日"),
    ("8150", "南茂(加碼)", "2026-10-01", 113.0, None, "發動後回踩", None, None, "群組對話截圖"),
    ("6532", "瑞耘(存股加碼)", "2026-10-16", 121.2, 423, "存股加碼", None, None, "成交回報"),
    ("6456", "業成", "2026-10-27", 94.3, 4904, "強勢股回檔重押", "2026-11-13", 101.5, "對帳單成本;建倉日不明,代表日"),
    ("6278", "台表科(第二次)", "2026-11-23", 156.5, 5790, "急跌隔日撿熟悉股", "2026-12-10", None, "損益圖反推〔推論〕"),
]
# 只當行為紀錄、不算持有部位的事件(加碼、當沖、存股掛單)
EVENTS = [
    ("6488", "環球晶(當沖)", "2026-09-30"), ("6532", "瑞耘(盤中撿)", "2026-10-19"), ("6532", "瑞耘(盤中撿)", "2026-10-30"),
    ("6456", "業成(急跌日加碼)", "2026-11-04"), ("3105", "穩懋(當沖)", "2026-12-14"), ("6278", "台表科(當沖)", "2026-12-14"),
]
# 看得到的減碼/去槓桿(日期, 說明)
EXITS = [("2026-07-06", "合晶 170 全出"), ("2026-07-16", "兩日收回約 990 萬現金(台虹、南茂資賣)"),
         ("2026-10-13", "台表科融資全出「既然大盤不好」"), ("2026-10-20", "減碼 40 筆、實現 −157 萬換現金"),
         ("2026-11-13", "業成出 510 張"), ("2026-12-10", "台表科資賣 55 張(12/11 再現賣 20 張)")]
# 交易帳戶累計損益錨點(萬元;9/30 起算),出自 12/13 條損益圖反推〔推論〕
ANCHORS = [("2026-09-30", 0), ("2026-10-14", 1801), ("2026-11-09", -357), ("2026-12-03", 2144), ("2026-12-10", 1645)]


def data_root(arg: str | None) -> Path:
    root = Path(arg or os.environ.get("STOCK_DATA_ROOT") or REPO)
    if not (root / "日K資料").is_dir():
        raise SystemExit(f"{root} 沒有 日K資料;請加 --data-root 指向主工作目錄")
    return root


def market(root: Path) -> pd.DataFrame:
    tw = pd.read_csv(root / "大盤指數" / "index_TWII.csv", encoding="utf-8-sig")
    tw.columns = [c.lower() for c in tw.columns]
    tw["date"] = tw["date"].astype(str).str[:10]
    tw = tw[["date", "close"]].dropna().reset_index(drop=True)
    return classify(tw)


def classify(tw: pd.DataFrame) -> pd.DataFrame:
    """大盤狀態只用當日收盤以前的資料。"""
    tw = tw.copy()
    tw["ret"] = tw["close"].pct_change()
    tw["ma60"] = tw["close"].rolling(MA_WIN).mean()
    tw["v60"] = tw["close"] / tw["ma60"] - 1
    tw["below"] = tw["close"] < tw["ma60"]
    tw["slope_dn"] = tw["ma60"] < tw["ma60"].shift(SLOPE_WIN)
    tw["state"] = np.select([tw["below"] & tw["slope_dn"], tw["below"], tw["slope_dn"]], ["強下坡", "季線下", "季線上但下彎"], "上坡")
    tw.loc[tw["ma60"].isna(), "state"] = "未知"
    return tw


def third_wednesday(y: int, m: int) -> date:
    d = date(y, m, 1)
    return d + timedelta(days=(2 - d.weekday()) % 7 + 14)


def settlements(days: list[str]) -> list[str]:
    """月結算日=每月第三個星期三;休市順延到下一個交易日。只回傳資料範圍內的日子。"""
    have, out = set(days), []
    for y in range(int(days[0][:4]), int(days[-1][:4]) + 1):
        for m in range(1, 13):
            d = third_wednesday(y, m)
            for _ in range(15):                     # 春節連假可長達 12 天
                if d.isoformat() in have:
                    out.append(d.isoformat())
                    break
                d += timedelta(days=1)
    return [d for d in out if days[0] < d <= days[-1]]


def cooldown(idx: np.ndarray, gap: int) -> np.ndarray:
    """同一檔的訊號列位置(遞增)→ 保留與上一個保留者相隔超過 gap 根的。"""
    keep, last = [], -10**9
    for i in idx:
        if i - last > gap:
            keep.append(i)
            last = i
    return np.array(keep, dtype=int)


def action_tables(root: Path) -> tuple[dict, dict]:
    full = load_action_calendar(str(root / "ml" / "data" / "ex_dividend_calendar.csv"),
                                str(root / "ml" / "data" / "corporate_action_price_factors.csv"))
    cont = load_price_continuity_calendar(str(root / "ml" / "data" / "corporate_action_price_factors.csv"))
    split = lambda t: {k: g for k, g in t.assign(stock_id=t["stock_id"].astype(str)).groupby("stock_id")}  # noqa: E731
    return split(full), split(cont)


def read_k(path: Path) -> pd.DataFrame:
    k = pd.read_csv(path, usecols=["Date", "Close", "Volume", "MA_20", "MA_60"], encoding="utf-8-sig")
    k["Date"] = k["Date"].astype(str).str[:10]
    for c in ("Close", "Volume", "MA_20", "MA_60"):
        k[c] = pd.to_numeric(k[c], errors="coerce")
    return k


def adjusted(k: pd.DataFrame, tk: str, table: dict) -> np.ndarray:
    c = k["Close"].to_numpy(float)
    return c * backward_adjustment_multiplier(k["Date"], tk, table[tk]).to_numpy(float) if tk in table else c


def panel(root: Path, tw: pd.DataFrame, with_returns: bool) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """每個(日, 股票)一列,只留流動且隔天買得到的。條件只用當日以前的資料;with_returns=False 時不算任何前瞻報酬。
    v20、v60 用日K 檔的原始收盤與均線欄(與正式產生器同口徑);洗盤幅度用價格連續基準;報酬用含息還原價。"""
    full, cont = action_tables(root)
    nxt = dict(zip(tw["date"], tw["date"].shift(-1)))
    rows, px, lq = [], {}, {}
    for p in sorted((root / "日K資料").glob("*.csv")):
        tk = p.stem
        if not (len(tk) == 4 and tk.isdigit() and tk[0] != "0"):
            continue
        k = read_k(p)
        if len(k) < 62:
            continue
        c, v = k["Close"], k["Volume"]
        adj, cc = pd.Series(adjusted(k, tk, full)), pd.Series(adjusted(k, tk, cont))
        vma = v.rolling(20).mean()
        liq = v.rolling(20).count().eq(20) & (vma >= LIQ)
        v20, v60 = c / k["MA_20"] - 1, c / k["MA_60"] - 1
        wash, vr = cc.rolling(10).max() / cc - 1, v / vma
        ok = liq & (np.arange(len(k)) >= 59) & v60.notna() & k["Date"].shift(-1).eq(k["Date"].map(nxt)) & ((adj.shift(-1) / adj - 1) < LIMIT_UP)
        w = ok & (wash >= WASH_MIN) & v20.between(-V20_BAND, V20_BAND) & (vr < VR_MAX)
        f = pd.DataFrame({"d": k["Date"], "tk": tk, "v60": v60, "ma60_dn": k["MA_60"] < k["MA_60"].shift(SLOPE_WIN), "W": w, "down": False, "up": False})
        for col, mask in (("down", w & (v60 <= 0)), ("up", w & (v60 > 0))):
            f.loc[cooldown(np.flatnonzero(mask.to_numpy()), COOLDOWN), col] = True
        if with_returns:
            a = adj.to_numpy()
            for h in HOLDS:
                f[f"r{h}"] = (adj.shift(-(1 + h)) / adj.shift(-1) - 1) * 100
            f["r60s"] = np.nan                      # 並列:訊號日收盤 −40% 的收盤停損
            for i in np.flatnonzero((f["down"] | f["up"]).to_numpy()):
                path = a[i + 2:i + 2 + HOLD]
                if len(path) == HOLD and np.isfinite(a[i + 1]):
                    hit = np.flatnonzero(path <= a[i] * (1 - STOP))
                    f.iat[i, f.columns.get_loc("r60s")] = (path[hit[0] if len(hit) else -1] / a[i + 1] - 1) * 100
            recent = k["Date"] >= "2026-06-01"
            rc = recent.to_numpy()
            px[tk], lq[tk] = pd.Series(a[rc], index=k["Date"][rc]), pd.Series((vma >= LIQ).to_numpy()[rc], index=k["Date"][rc])
        rows.append(f[ok & (f["d"] >= START)])
    d = pd.concat(rows, ignore_index=True)
    d["mkt_below"] = d["d"].map(tw.set_index("date")["below"])
    d = d[d["d"].map(tw.set_index("date")["ma60"]).notna()]
    return d, pd.DataFrame(px), pd.DataFrame(lq)


def stats(x: pd.DataFrame, col: str, pool_mean: pd.Series, pool_med: pd.Series) -> dict:
    x = x[x[col].notna()]
    if x.empty:
        return {"n": 0}
    r, ex = x[col], x[col] - x["d"].map(pool_mean)
    return {"n": len(x), "mean": r.mean(), "median": r.median(), "win": (r > 0).mean() * 100, "big_loss": (r <= BIG_LOSS).mean() * 100,
            "ex_mean": ex.mean(), "ex_median": ex.median(), "beat_pool_median": (r > x["d"].map(pool_med)).mean() * 100,
            "net_mean": r.mean() - COST, "days": x["d"].nunique()}


def yearly_excess(x: pd.DataFrame, col: str, pool_mean: pd.Series) -> dict:
    x = x[x[col].notna()].assign(ex=lambda t: t[col] - t["d"].map(pool_mean), y=lambda t: t["d"].str[:4])
    g = x.groupby("y")["ex"].agg(["mean", "size"])
    return {y: {"ex_mean": float(r["mean"]), "n": int(r["size"])} for y, r in g.iterrows()}


def judge_h1(down: dict, up: dict, yearly: dict) -> dict:
    ys = [v["ex_mean"] for v in yearly.values() if v["n"] >= H1_MIN_YEAR_N]
    checks = {"1 勝率>=50%": down["win"] >= 50, "2 中位數>0": down["median"] > 0, "3 大賠比例<=季線上": down["big_loss"] <= up["big_loss"],
              "4 對同日流動池超額>=0": down["ex_mean"] >= 0, f"5 超額為正的年度>={H1_NEED_YEARS}": sum(v > 0 for v in ys) >= H1_NEED_YEARS,
              "6 中位數>=季線上": down["median"] >= up["median"]}
    return {"checks": {k: bool(v) for k, v in checks.items()}, "years_counted": len(ys), "years_positive": int(sum(v > 0 for v in ys)),
            "verdict": "PASS" if all(checks.values()) else "FAIL"}


def h2_events(tw: pd.DataFrame, threshold: float = SETTLE_DROP) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """回傳(事件、全部結算日、非結算日前的同幅度下跌日);欄位 p=進場日、e=出場日。不含報酬。"""
    days = list(tw["date"])
    pos, ret = {d: i for i, d in enumerate(days)}, tw["ret"].to_numpy()
    sett = [d for d in settlements(days) if pos[d] >= 1]
    all_s = pd.DataFrame({"p": [days[pos[e] - 1] for e in sett], "e": sett})
    all_s["p_ret"] = [ret[pos[p]] * 100 for p in all_s["p"]]
    all_s["p_below"] = [bool(tw["below"].iloc[pos[p]]) for p in all_s["p"]]
    ev = all_s[all_s["p_ret"] <= threshold * 100].reset_index(drop=True)
    sset = set(sett)
    other = [(days[i], days[i + 1], ret[i] * 100) for i in range(1, len(days) - 1) if ret[i] <= threshold and days[i + 1] not in sset]
    return ev, all_s, pd.DataFrame(other, columns=["p", "e", "p_ret"])


def judge_h2(ev: pd.Series, all_s: pd.Series, other: pd.Series) -> dict:
    if len(ev) < H2_MIN_EVENTS:
        return {"events": len(ev), "verdict": "樣本不足"}
    net = ev - ETF_COST
    checks = {"1 勝率>=60%": (net > 0).mean() >= H2_NEED_WIN, "2 中位數>0": net.median() > 0,
              "3 平均>0且高於全部結算日": net.mean() > 0 and ev.mean() > all_s.mean(), f"4 最差>={H2_WORST}%": net.min() >= H2_WORST,
              "5 高於非結算日的同幅度下跌隔日": ev.mean() > other.mean(), "6 去掉最好一次仍>0": net.sort_values().iloc[:-1].mean() > 0}
    return {"events": len(ev), "win": float((net > 0).mean() * 100), "mean_net": float(net.mean()), "median_net": float(net.median()),
            "worst_net": float(net.min()), "mean_gross": float(ev.mean()), "all_settle_mean": float(all_s.mean()), "all_settle_n": len(all_s),
            "other_drop_mean": float(other.mean()), "other_drop_n": len(other), "checks": {k: bool(v) for k, v in checks.items()},
            "verdict": "PASS" if all(checks.values()) else "FAIL"}


def rounded(o):
    if isinstance(o, dict):
        return {str(k): rounded(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [rounded(v) for v in o]
    if isinstance(o, (bool, np.bool_)):
        return bool(o)
    if isinstance(o, (float, np.floating)):
        return None if not np.isfinite(o) else round(float(o), 2)
    return o.item() if hasattr(o, "item") else o


def ledger_by_regime(root: Path, tw: pd.DataFrame) -> dict:
    """系統自己的 rere 帳本(唯讀):依「產生名單當下的大盤狀態」分組。未滿 60 根的照帳本最後一日計價。"""
    led = pd.read_csv(root / "ml" / "reports" / "rere_lane_ledger.csv", dtype={"ticker": str}, encoding="utf-8-sig")
    led = led[led["status"].isin(["holding", "stopped_out", "matured"]) & led["ret_pct"].notna() & led["duplicate_of"].isna()].copy()
    days, T = list(tw["date"]), tw.set_index("date")
    pos = {d: i for i, d in enumerate(days)}
    led["below"] = [bool(T["below"].iloc[pos[d] - 1]) for d in led["entry_date"]]          # 進場前一交易日=名單的資料日
    led["twii"] = (led["last_date"].map(T["close"]) / led["entry_date"].map(T["close"]) - 1) * 100
    out = {"帳本最後一日": led["last_date"].max()}
    for era, g in (("2026-10-08起", led[led["entry_date"] >= "2026-10-08"]), ("2026-10-07以前", led[led["entry_date"] < "2026-10-08"])):
        for b, x in g.groupby("below"):
            out[f"{era}|{'大盤季線下' if b else '大盤季線上'}"] = {
                "n": len(x), "mean": x["ret_pct"].mean(), "median": x["ret_pct"].median(), "win": (x["ret_pct"] > 0).mean() * 100,
                "big_loss": (x["ret_pct"] <= BIG_LOSS).mean() * 100, "平均持有根數": x["days_held"].mean(), "同期加權平均": x["twii"].mean()}
    return out


def require_registration() -> str:
    git = lambda *a: subprocess.run(["git", *a], cwd=REPO, capture_output=True, text=True, encoding="utf-8").stdout.strip()  # noqa: E731
    head = git("log", "-1", "--format=%h %cI", "--", DOC)
    if not head:
        raise SystemExit("登記文件尚未提交,拒絕計算報酬")
    if git("status", "--porcelain", "--", DOC):
        raise SystemExit("登記文件有未提交的修改,拒絕計算報酬(先提交結果前的版本)")
    return head


# ---------------- 階段 ----------------

def lane_verdict(root: Path, tk: str, day: str) -> dict:
    """用正式產生器的 _technical 與 _rere_lane_ok 判定當日會不會進 rere 名單,以及是不是只卡季線條件。"""
    if not (len(tk) == 4 and tk.isdigit() and tk[0] != "0"):
        return {"lane": None, "note": "ETF,不在名單母體"}
    import scripts.generate_entry_candidates as gen
    gen.DAILY_DIR = root / "日K資料"
    t = gen._technical(tk, date.fromisoformat(day))
    if t is None:
        return {"lane": None, "note": "不在可判定範圍(均量<500張、資料不足或非普通股)"}
    if t["signal_date"] != day:
        return {"lane": None, "note": f"當日無K棒(最近 {t['signal_date']})"}
    label, without = gen._rere_lane_ok(t), gen._rere_lane_ok({**t, "v60": max(t["v60"], 1e-9)})
    gates = {"洗盤>=5%": t["wash_from_hi10"] >= gen.RERE_WASH_SHALLOW5, "貼月線±5%": gen.RERE_MA20_LOW <= t["v20"] <= gen.RERE_MA20_HIGH,
             "量比<1.2": bool(t["vr_today"] < gen.RERE_VOL_MAX), "收在季線上": t["v60"] > 0}
    return {"lane": label, "lane_without_ma60": without, "only_ma60": label is None and without is not None,
            "v60": t["v60"] * 100, "v20": t["v20"] * 100, "wash": t["wash_from_hi10"] * 100, "vr": t["vr_today"],
            "failed": [k for k, ok in gates.items() if not ok]}


def lane_window(root: Path, tk: str, day: str, days: list[str], back: int = 10) -> dict:
    """名單用前一日收盤產生,所以往回看 back 個交易日(含進場日):哪幾天有型態、哪幾天只卡季線。"""
    i = days.index(day)
    got = [(d, lane_verdict(root, tk, d)) for d in days[i - back:i + 1]]
    hit = [f"{d[5:]} {v['lane']}" for d, v in got if v.get("lane")]
    only = [f"{d[5:]} {v['lane_without_ma60']}" for d, v in got if v.get("only_ma60")]
    return {"有型態的日子": hit, "只卡季線的日子": only}


def stage_state(root: Path) -> dict:
    tw = market(root)
    T = tw.set_index("date")
    seg = tw[tw["date"] >= "2026-06-01"].assign(g=lambda x: (x["below"] != x["below"].shift()).cumsum())
    spans = []
    for _, g in seg.groupby("g"):
        prev = tw["close"].iloc[g.index[0] - 1]
        spans.append({"狀態": "季線下" if g["below"].iloc[0] else "季線上", "起": g["date"].iloc[0], "迄": g["date"].iloc[-1], "日數": len(g),
                      "加權漲跌%": round((g["close"].iloc[-1] / prev - 1) * 100, 1), "季線下彎日數": int(g["slope_dn"].sum())})
    print("== 2026-06 起加權指數相對 60 日均線 ==")
    print(pd.DataFrame(spans).to_string(index=False))
    yr = tw[tw["date"] >= START].assign(y=lambda x: x["date"].str[:4]).groupby("y").agg(季線下=("below", "sum"), 強下坡=("state", lambda s: (s == "強下坡").sum()), 交易日=("below", "size"))
    print("\n== 逐年季線下日數 ==")
    print(yr.T.to_string())
    rows = []
    for kind, items in (("部位", [(t[0], t[1], t[2]) for t in TRADES]), ("事件", EVENTS)):
        for tk, name, day in items:
            m, v, win = T.loc[day], lane_verdict(root, tk, day), lane_window(root, tk, day, list(tw["date"]))
            k = read_k(root / "日K資料" / f"{tk}.csv").set_index("Date")
            rows.append({"類": kind, "名稱": name, "日": day, "大盤": m["state"], "大盤距季線%": round(m["v60"] * 100, 1), "大盤當日%": round(m["ret"] * 100, 2),
                         "個股距季線%": round((k.at[day, "Close"] / k.at[day, "MA_60"] - 1) * 100, 1),
                         "個股季線": "下彎" if k["MA_60"].loc[day] < k["MA_60"].shift(SLOPE_WIN).loc[day] else "上彎",
                         "距月線%": None if "v20" not in v else round(v["v20"], 1), "洗盤%": None if "wash" not in v else round(v["wash"], 1),
                         "量比": None if "vr" not in v else round(v["vr"], 2), "系統型態": v.get("lane") or "—", "不看季線": v.get("lane_without_ma60") or "—",
                         "只卡季線": v.get("only_ma60", False), "沒過的條件": "、".join(v.get("failed", [])) or v.get("note", ""),
                         "前10日有型態": win["有型態的日子"], "前10日只卡季線": win["只卡季線的日子"]})
    st = pd.DataFrame(rows)
    print("\n== 對方各筆進場日的狀態與正式產生器判定 ==")
    print(st.drop(columns=["前10日有型態", "前10日只卡季線"]).to_string(index=False))
    print("\n== 進場前 10 個交易日(含當日)逐日重放正式產生器 ==")
    for r in rows:
        print(f"{r['類']} {r['名稱']} {r['日']}|有型態:{'、'.join(r['前10日有型態']) or '無'}|只卡季線:{'、'.join(r['前10日只卡季線']) or '無'}")
    ex = pd.DataFrame([{"日": d, "動作": what, "大盤": T.at[d, "state"], "大盤距季線%": round(T.at[d, "v60"] * 100, 1)} for d, what in EXITS])
    print("\n== 看得到的減碼/去槓桿 ==")
    print(ex.to_string(index=False))
    return {"spans": spans, "yearly": yr.reset_index().to_dict("records"), "trades": rows, "exits": ex.to_dict("records")}


def stage_count(root: Path) -> None:
    tw = market(root)
    d, _, _ = panel(root, tw, with_returns=False)
    last_full = tw["date"].iloc[-(HOLD + 2)]
    d["full60"] = d["d"] <= last_full
    print(f"流動池列數 {len(d):,};訊號日 {d['d'].min()} ~ {d['d'].max()};可走滿 {HOLD} 根的最後訊號日 {last_full}")
    t = d[d["down"] | d["up"]].assign(組=lambda x: np.where(x["down"], "季線下", "季線上"), 大盤=lambda x: np.where(x["mkt_below"], "大盤季線下", "大盤季線上"))
    print("\n== H1 訊號數(同檔 20 根冷卻後;全部/可走滿 60 根)==")
    print(t.groupby(["組", "大盤"]).agg(全部=("d", "size"), 可走滿60根=("full60", "sum"), 訊號日數=("d", "nunique")).to_string())
    print("\n逐年(可走滿 60 根)")
    print(t[t["full60"]].assign(y=lambda x: x["d"].str[:4]).pivot_table(index="y", columns="組", values="d", aggfunc="size", fill_value=0).T.to_string())
    rng, bad = np.random.default_rng(52), 0
    for col, want in (("up", False), ("down", True)):          # 正向對照:本檔的訊號定義須與正式產生器一致
        pick = t[t[col]].sample(25, random_state=int(rng.integers(1 << 30)))
        for tk, day in zip(pick["tk"], pick["d"]):
            v = lane_verdict(root, tk, day)
            bad += not (v.get("only_ma60") is True if want else v.get("lane") is not None)
    print(f"\n與正式產生器抽查 50 筆(季線上 25:應有型態;季線下 25:應只卡季線):不一致 {bad} 筆")
    assert bad == 0
    for th in (-0.01, -0.015, -0.02):
        ev, all_s, other = h2_events(tw, th)
        print(f"\n== H2 門檻 {th:.1%}:事件 {len(ev)} / 結算日 {len(all_s)};對照(非結算日前的同幅度下跌日){len(other)} ==")
        if th == SETTLE_DROP:
            print(ev.assign(p_ret=ev["p_ret"].round(2)).to_string(index=False))


def stage_run(root: Path) -> None:
    reg = require_registration()
    tw = market(root)
    T = tw.set_index("date")
    res: dict = {"registered": reg, "data_last_day": tw["date"].iloc[-1], "state": stage_state(root)}
    d, P, L = panel(root, tw, with_returns=True)

    # ---- H1 ----
    pm = {h: d[d[f"r{h}"].notna()].groupby("d")[f"r{h}"].mean() for h in HOLDS}
    pmd = {h: d[d[f"r{h}"].notna()].groupby("d")[f"r{h}"].median() for h in HOLDS}
    dn, up = d[d["down"]], d[d["up"]]
    col = f"r{HOLD}"
    h1 = {"down": stats(dn, col, pm[HOLD], pmd[HOLD]), "up": stats(up, col, pm[HOLD], pmd[HOLD]), "pool": {"mean": float(d[col].mean()), "median": float(d[col].median()),
          "win": float((d[col] > 0).mean() * 100), "big_loss": float((d[col] <= BIG_LOSS).mean() * 100)}, "yearly_down": yearly_excess(dn, col, pm[HOLD]),
          "yearly_up": yearly_excess(up, col, pm[HOLD])}
    h1["judge"] = judge_h1(h1["down"], h1["up"], h1["yearly_down"])
    desc: dict = {}
    for name, g in (("季線下", dn), ("季線上", up)):
        for mk, gg in (("大盤季線下", g[g["mkt_below"]]), ("大盤季線上", g[~g["mkt_below"]])):
            desc[f"{name}×{mk}"] = {f"{h}根": stats(gg, f"r{h}", pm[h], pmd[h]) for h in HOLDS}
        desc[f"{name}(含−40%停損)"] = stats(g.assign(r60=g["r60s"]), "r60", pm[HOLD], pmd[HOLD])
        desc[f"{name}×個股季線下彎"] = stats(g[g["ma60_dn"]], col, pm[HOLD], pmd[HOLD])
        desc[f"{name}×個股季線上彎"] = stats(g[~g["ma60_dn"]], col, pm[HOLD], pmd[HOLD])
        desc[f"{name}(2026-07-17 以後)"] = {f"{h}根": stats(g[g["d"] >= "2026-07-17"], f"r{h}", pm[h], pmd[h]) for h in (10, 20)}
    for lo, hi, tag in ((-0.05, 0.0, "0~−5%"), (-0.10, -0.05, "−5~−10%"), (-9.0, -0.10, "<−10%")):
        desc[f"季線下 距季線 {tag}"] = stats(dn[(dn["v60"] > lo) & (dn["v60"] <= hi)], col, pm[HOLD], pmd[HOLD])
    allw = d[d["W"]]
    desc["大盤季線下的全部洗盤訊號(不冷卻)"] = {f"{h}根": stats(allw[allw["mkt_below"]], f"r{h}", pm[h], pmd[h]) for h in HOLDS}
    desc["流動池(大盤季線下/上)60根平均"] = {"下": float(d.loc[d["mkt_below"], col].mean()), "上": float(d.loc[~d["mkt_below"], col].mean())}
    h1["descriptive"] = desc
    res["H1"] = h1

    # ---- H2 ----
    idx = T["close"]
    ev, all_s, other = h2_events(tw)
    r = lambda t: (t["e"].map(idx) / t["p"].map(idx) - 1) * 100  # noqa: E731
    ev["r"], all_s["r"], other["r"] = r(ev), r(all_s), r(other)
    h2 = {"judge": judge_h2(ev["r"], all_s["r"], other["r"]), "events": ev.round(3).to_dict("records")}
    days = list(tw["date"])
    ev["r_plus1"] = [(idx[days[days.index(e) + 1]] / idx[p] - 1) * 100 if days.index(e) + 1 < len(days) else np.nan for p, e in zip(ev["p"], ev["e"])]
    extra = {"多抱一天(平均/勝率)": [float(ev["r_plus1"].mean()), float((ev["r_plus1"] > 0).mean() * 100)],
             "進場日大盤季線下(n/平均)": [int(ev["p_below"].sum()), float(ev.loc[ev["p_below"], "r"].mean())],
             "進場日大盤季線上(n/平均)": [int((~ev["p_below"]).sum()), float(ev.loc[~ev["p_below"], "r"].mean())]}
    for th in (-0.015, -0.02):
        e2, _, o2 = h2_events(tw, th)
        extra[f"門檻{th:.1%}"] = {"n": len(e2), "平均": float(r(e2).mean()) if len(e2) else None, "勝率": float((r(e2) > 0).mean() * 100) if len(e2) else None,
                                 "對照平均": float(r(o2).mean()), "對照n": len(o2)}
    full, _ = action_tables(root)
    for etf in ("0050", "00663L"):
        k = read_k(root / "日K資料" / f"{etf}.csv")
        s = pd.Series(adjusted(k, etf, full), index=k["Date"])
        x = ((ev["e"].map(s) / ev["p"].map(s) - 1) * 100).dropna()
        extra[etf] = {"n": len(x), "平均": float(x.mean()), "中位": float(x.median()), "勝率": float((x > 0).mean() * 100), "最差": float(x.min())}
    h2["descriptive"] = extra
    res["H2"] = h2

    # ---- 對方各筆部位 vs 同日流動池 ----
    cases = []
    for tk, name, start, cost, amt, kind, end, exit_px, basis in TRADES:
        i = days.index(start)
        if tk not in P.columns:                                   # 槓桿 ETF 不在普通股流動池
            k = read_k(root / "日K資料" / f"{tk}.csv")
            P[tk] = pd.Series(adjusted(k, tk, full), index=k["Date"]).reindex(P.index)
        row = {"部位": name, "進場": start, "成本": cost, "金額萬": amt, "類型": kind, "出場": end or "不明", "basis": basis,
               "大盤": T.at[start, "state"], "個股季線下": bool(next(x for x in res["state"]["trades"] if x["名稱"] == name)["個股距季線%"] <= 0)}
        for label, stop in [(f"{h}根", days[i + h] if i + h < len(days) else None) for h in (10, 20)] + [("實際", end), ("至最後一日", days[-1])]:
            if stop is None:
                continue
            rr = (P.loc[stop] / P.loc[start] - 1) * 100
            rr = rr[L.loc[start].reindex(rr.index).fillna(False).astype(bool) | (rr.index == tk)].dropna()
            pool = rr.drop(index=tk) if len(tk) != 4 else rr
            row[label] = {"該股": round(float(rr[tk]), 1), "池中位": round(float(pool.median()), 1), "百分位": round(float((pool < rr[tk]).mean() * 100)),
                          "加權": round(float((idx[stop] / idx[start] - 1) * 100), 1)}
        cases.append(row)
    res["cases"] = cases
    q = pd.DataFrame([{"n": c["部位"], "amt": c["金額萬"], "r": c["10根"]["該股"], "pool": c["10根"]["池中位"], "mkt_below": c["大盤"] in ("季線下", "強下坡"),
                       "stk_below": c["個股季線下"]} for c in cases if "10根" in c])
    grp = {}
    for label, m in (("大盤季線下進場", q["mkt_below"]), ("大盤季線上進場", ~q["mkt_below"]), ("個股季線下進場", q["stk_below"]), ("個股季線上進場", ~q["stk_below"])):
        g, ga = q[m], q[m & q["amt"].notna()]
        grp[label] = {"筆數": len(g), "10根等權": float(g["r"].mean()) if len(g) else None, "池中位平均": float(g["pool"].mean()) if len(g) else None,
                      "贏過池中位": int((g["r"] > g["pool"]).sum()), "金額加權": float(np.average(ga["r"], weights=ga["amt"])) if len(ga) else None,
                      "金額合計萬": float(ga["amt"].sum()) if len(ga) else 0.0}
    res["cases_grouped"] = grp

    # ---- 帳戶錨點 × 指數;減碼之後的大盤;急跌波依大盤狀態 ----
    res["anchors"] = [{"日": a, "帳戶累計萬": v, "加權": round(float(idx[a])), "大盤": T.at[a, "state"],
                       "帳戶變化萬": None if j == 0 else v - ANCHORS[j - 1][1], "加權漲跌%": None if j == 0 else round(float((idx[a] / idx[ANCHORS[j - 1][0]] - 1) * 100), 1)}
                      for j, (a, v) in enumerate(ANCHORS)]
    below_days = tw.loc[tw["below"], "date"].tolist()
    fwd = lambda dd, h: round(float((idx[days[days.index(dd) + h]] / idx[dd] - 1) * 100), 1) if days.index(dd) + h < len(days) else None  # noqa: E731
    res["exits_after"] = [{"日": dd, "動作": what, "大盤": T.at[dd, "state"], "之後5根%": fwd(dd, 5), "之後10根%": fwd(dd, 10),
                           "幾根後首次收在季線下": next((days.index(b) - days.index(dd) for b in below_days if b > dd), None)} for dd, what in EXITS]
    res["ledger_by_regime"] = ledger_by_regime(root, tw)
    crash = REPO / "ml" / "reports" / "bt_crash_day_strength.json"
    if crash.exists():
        wt = json.loads(crash.read_text(encoding="utf-8"))["primary"]["S1"]["waves_table"]
        w = pd.DataFrame(wt).assign(below=lambda x: x["first"].map(T["below"]))
        res["crash_waves_by_regime"] = {("大盤季線下" if b else "大盤季線上"): {"波數": len(g), "流動池10根平均": float(g["pool"].mean()), "上漲波": int((g["pool"] > 0).sum()),
                                        "最差": float(g["pool"].min())} for b, g in w.groupby("below")}
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
    show = lambda o: json.dumps(rounded(o), ensure_ascii=False, indent=0, default=str)  # noqa: E731
    print("\n===== H1 =====")
    print(show({k: h1[k] for k in ("judge", "down", "up", "pool", "yearly_down", "yearly_up")}))
    print(show(desc))
    print("\n===== H2 =====")
    print(show(h2))
    print("\n===== 對方部位 =====")
    for c in cases:
        print(show(c))
    print(show({"分組": grp, "帳戶錨點": res["anchors"], "減碼之後": res["exits_after"], "急跌波": res.get("crash_waves_by_regime"),
                "系統帳本": res["ledger_by_regime"]}))
    print(f"\n寫入 {OUT}")


def stage_extra(root: Path) -> None:
    """登記後追加的描述(2026-12-14,看過主結果之後才加;不影響 H1、H2 判決,報告第 7.6 節)。"""
    reg = require_registration()
    tw = market(root)
    T, days = tw.set_index("date"), list(tw["date"])
    idx, c, below = T["close"], tw["close"].to_numpy(), tw["below"].to_numpy()
    d, P, L = panel(root, tw, with_returns=True)
    out: dict = {"registered": reg}
    # 1. 流動池本身依大盤狀態(判斷「大盤季線下比較差」是選股問題還是整個市場的問題)
    out["流動池依大盤狀態"] = {("大盤季線下" if b else "大盤季線上"): {f"{h}根": {
        "n": int(g[f"r{h}"].notna().sum()), "mean": g[f"r{h}"].mean(), "median": g[f"r{h}"].median(), "win": (g[f"r{h}"].dropna() > 0).mean() * 100,
        "big_loss": (g[f"r{h}"].dropna() <= BIG_LOSS).mean() * 100} for h in HOLDS} for b, g in d.groupby("mkt_below")}

    # 2. 減碼的基準率:隨便挑一天,之後大盤跌、8 根內跌破季線的機率
    def base(lo: str, hi: str, only_above: bool) -> dict:
        rows = [i for i, x in enumerate(days) if lo <= x <= hi and i + 10 < len(days) and np.isfinite(tw["ma60"].iloc[i]) and not (only_above and below[i])]
        f5, f10 = (np.array([c[i + h] / c[i] - 1 for i in rows]) * 100 for h in (5, 10))
        return {"日數": len(rows), "之後5根平均": f5.mean(), "之後5根下跌比例": (f5 < 0).mean() * 100, "之後10根平均": f10.mean(),
                "之後10根下跌比例": (f10 < 0).mean() * 100, "8根內收在季線下的比例": np.mean([below[i + 1:i + 9].any() for i in rows]) * 100}
    out["減碼基準率"] = {"2026-07-01~2026-11-27 全部交易日": base("2026-07-01", "2026-11-27", False),
                     "同期間大盤在季線上的日子": base("2026-07-01", "2026-11-27", True), "2020-04 起大盤在季線上的日子": base(START, "2026-11-27", True)}

    # 3. 下坡期兩段反彈:該股、同日流動池、加權
    wins = []
    for tk, name, a, b in (("6456", "業成(三根漲停)", "2026-11-09", "2026-11-12"), ("6278", "台表科(急跌日→漲停)", "2026-11-20", "2026-11-24"),
                           ("6278", "台表科(第二次持有)", "2026-11-23", "2026-12-10"), ("6456", "業成(10/27→谷底)", "2026-10-27", "2026-11-09")):
        rr = ((P.loc[b] / P.loc[a] - 1) * 100)[L.loc[a].fillna(False).astype(bool)].dropna()
        wins.append({"段": name, "起": a, "迄": b, "該股%": rr[tk], "池中位%": rr.median(), "池平均%": rr.mean(), "百分位": (rr < rr[tk]).mean() * 100,
                     "加權%": (idx[b] / idx[a] - 1) * 100, "池內上漲比例": (rr > 0).mean() * 100})
    out["反彈段"] = wins

    # 4. 下坡期看得到的動作,當天與前一天的大盤
    acts = [("2026-10-13", "台表科融資全出"), ("2026-10-15", "存股戶撿"), ("2026-10-16", "瑞耘加碼35張"), ("2026-10-19", "瑞耘盤中撿"), ("2026-10-20", "減碼40筆"),
            ("2026-10-30", "瑞耘盤中撿"), ("2026-11-04", "業成加到超過500張"), ("2026-11-13", "業成出510張"), ("2026-11-23", "台表科約370張〔推論〕"),
            ("2026-12-10", "台表科資賣55張"), ("2026-12-14", "開盤當沖")]
    out["動作日的大盤"] = [{"日": a, "動作": w, "當日%": T.at[a, "ret"] * 100, "前一日%": tw["ret"].iloc[days.index(a) - 1] * 100,
                         "距季線%": T.at[a, "v60"] * 100, "大盤": T.at[a, "state"]} for a, w in acts]
    w = tw[(tw["date"] >= "2026-10-13")].copy()                      # 「大跌當天或隔天才買」的基準率
    w["near_drop"] = (w["ret"] <= -0.02) | (tw["ret"].shift(1).loc[w.index] <= -0.02)
    out["大跌當日或隔日的基準率"] = {"期間": f"2026-10-13~{days[-1]}", "交易日數": len(w), "單日跌逾2%的天數": int((w["ret"] <= -0.02).sum()),
                            "當日或前一日跌逾2%的天數": int(w["near_drop"].sum()), "比例%": float(w["near_drop"].mean() * 100)}
    seg = tw[(tw["date"] >= "2026-10-06")]
    out["大盤路徑"] = {"10/06收盤高": float(idx["2026-10-06"]), "最低收盤": [seg.loc[seg["close"].idxmin(), "date"], float(seg["close"].min())],
                    "最後一日": [days[-1], float(c[-1])], "高點到最後一日%": (c[-1] / idx["2026-10-06"] - 1) * 100,
                    "10/29起單日跌逾2%的天數": int((tw.loc[tw["date"] >= "2026-10-29", "ret"] <= -0.02).sum()),
                    "10/29起單日漲逾2%的天數": int((tw.loc[tw["date"] >= "2026-10-29", "ret"] >= 0.02).sum()), "10/29起交易日數": int((tw["date"] >= "2026-10-29").sum())}

    # 5. 系統帳本:不分期間,只依名單資料日的大盤狀態
    led = pd.read_csv(root / "ml" / "reports" / "rere_lane_ledger.csv", dtype={"ticker": str}, encoding="utf-8-sig")
    led = led[led["status"].isin(["holding", "stopped_out", "matured"]) & led["ret_pct"].notna() & led["duplicate_of"].isna()].copy()
    pos = {x: i for i, x in enumerate(days)}
    led["below"] = [bool(below[pos[x] - 1]) for x in led["entry_date"]]
    led["twii"] = (led["last_date"].map(idx) / led["entry_date"].map(idx) - 1) * 100
    out["系統帳本依大盤狀態"] = {("大盤季線下" if b else "大盤季線上"): {
        "n": len(x), "mean": x["ret_pct"].mean(), "median": x["ret_pct"].median(), "win": (x["ret_pct"] > 0).mean() * 100, "big_loss": (x["ret_pct"] <= BIG_LOSS).mean() * 100,
        "平均持有根數": x["days_held"].mean(), "同期加權平均": x["twii"].mean(), "扣掉同期加權": (x["ret_pct"] - x["twii"]).mean()} for b, x in led.groupby("below")}
    post = OUT.with_name("bt_rere_downtrend_posthoc.json")
    post.write_text(json.dumps(rounded(out), ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    for k, v in rounded(out).items():
        print(f"\n== {k} ==")
        for row in (v if isinstance(v, list) else v.items() if isinstance(v, dict) else [v]):
            print(" ", row)
    print(f"\n寫入 {post}")


def selftest() -> None:
    assert third_wednesday(2026, 7) == date(2026, 7, 15) and third_wednesday(2026, 12) == date(2026, 12, 16) and third_wednesday(2020, 1) == date(2020, 1, 15)
    days = ["2026-07-13", "2026-07-14", "2026-07-16", "2026-07-17"]                  # 第三個週三休市 → 順延
    assert settlements(days) == ["2026-07-16"]
    assert list(cooldown(np.array([0, 5, 21, 22, 60]), 20)) == [0, 21, 60]
    up = pd.DataFrame({"date": [f"d{i:03d}" for i in range(80)], "close": np.linspace(100, 180, 80)})
    c = classify(up)
    assert c["state"].iloc[:59].eq("未知").all() and c["state"].iloc[-1] == "上坡"
    dn = classify(pd.DataFrame({"date": up["date"], "close": np.linspace(180, 100, 80)}))
    assert dn["state"].iloc[-1] == "強下坡" and bool(dn["below"].iloc[-1])
    toy = pd.DataFrame({"d": ["a"] * 4, "r60": [10.0, -30.0, 5.0, 1.0]})
    s = stats(toy, "r60", pd.Series({"a": 2.0}), pd.Series({"a": 0.0}))
    assert s["n"] == 4 and abs(s["win"] - 75) < 1e-9 and abs(s["big_loss"] - 25) < 1e-9 and abs(s["ex_mean"] - (-5.5)) < 1e-9
    good, base = {"win": 55, "median": 1.0, "big_loss": 5, "ex_mean": 0.5}, {"big_loss": 8, "median": 0.5}
    yrs = {str(y): {"ex_mean": 1.0, "n": 200} for y in range(2020, 2025)}
    assert judge_h1(good, base, yrs)["verdict"] == "PASS" and judge_h1({**good, "ex_mean": -0.1}, base, yrs)["verdict"] == "FAIL"
    assert judge_h1(good, base, {**yrs, "2020": {"ex_mean": -1, "n": 200}, "2021": {"ex_mean": -1, "n": 200}})["verdict"] == "FAIL"
    few = pd.Series([1.0] * 5)
    assert judge_h2(few, few, few)["verdict"] == "樣本不足"
    win = pd.Series([1.5] * 10)
    assert judge_h2(win, pd.Series([0.2] * 30), pd.Series([0.3] * 30))["verdict"] == "PASS"
    assert judge_h2(pd.Series([1.5] * 9 + [-5.0]), pd.Series([0.2] * 30), pd.Series([0.3] * 30))["verdict"] == "FAIL"
    tw = classify(pd.DataFrame({"date": ["2026-07-13", "2026-07-14", "2026-07-15", "2026-07-16"], "close": [100.0, 98.0, 99.0, 97.0]}))
    ev, all_s, other = h2_events(tw)
    assert list(ev["p"]) == ["2026-07-14"] and list(ev["e"]) == ["2026-07-15"] and len(all_s) == 1 and len(other) == 0
    print("selftest 通過(未讀取任何真實資料)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["selftest", "state", "count", "run", "extra"])
    ap.add_argument("--data-root", default=None, help="含 日K資料/大盤指數 的目錄(預設本工作目錄;分支工作目錄請指向主工作目錄)")
    a = ap.parse_args()
    if a.stage == "selftest":
        selftest()
    else:
        {"state": stage_state, "count": stage_count, "run": stage_run, "extra": stage_extra}[a.stage](data_root(a.data_root))
