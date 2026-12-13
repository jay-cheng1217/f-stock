# -*- coding: utf-8 -*-
"""BT-block-trade-volume(回測票 #47):上市日K 的成交量含鉅額交易,名單門檻與模型要不要把它扣掉?

背景(PM 2026-12-07「鉅額交易做事前登記回測,再看看有沒有更好的方法解決」):上市官方行情的成交股數含鉅額、上櫃不含
(docs/SYSTEM_reference.md「日K 成交量口徑」)。一筆鉅額會讓當日量比暴衝,之後 20 天又把均量墊高。
問題、分組、方案、判準與封存條件全部寫在 **docs/RESEARCH_block_trade_volume_20261213.md**;本檔常數與它一致,先提交再執行。

記號:V=日K 成交量;B=當日該股鉅額股數(證交所 BFIAUU,配對+逐筆);Vx=V−B。均量=20 日平均,量比=當日量÷20 日均量。
  現行 C=用 V 過關;扣除後 X=用 Vx 過關;KEEP=C∩X;OUT=C−X(靠鉅額才過關);IN=X−C(被鉅額擋掉)。
  OUT 再分 OUT_liq(扣除後均量 < 500 張)與 OUT_ratio(均量仍夠,量比門檻翻轉)。

階段(flips、robust、model 不碰報酬;returns 才算報酬,而且登記文件沒進 git 就拒絕執行):
  selftest  合成資料驗翻轉邏輯;隨機抽樣與產生器 _technical/_pattern_ok/_rere_lane_ok 逐筆核對;用隨機標籤試跑報酬程式
  panel     逐檔建候選面板(只有量與型態,不含報酬)→ ml/reports/cache/block_trade_volume/
  flips     A 段:現行名單上有幾張卡是靠鉅額過關的、扣除後會多出幾張;流動性漏洞是不是真的
  robust    C 段:不靠官方鉅額資料的替代算法(中位數、單日上限)修得回多少、附帶改掉多少
  returns   B 段:OUT / IN 相對同日 KEEP 的報酬
  model     D 段:正式模型同一快照只換成交量,看預測與 Top30 變多少
  verdict   套用登記文件的判準表,輸出結論

用法:python -X utf8 scripts/backtest_block_trade_volume.py {selftest|panel|flips|robust|returns|model|verdict}
輸出:ml/reports/bt_block_trade_volume.json(彙總)、ml/reports/bt_block_trade_volume_events.csv(翻轉事件明細)
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import time
import warnings
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from ml.corporate_actions import backward_adjustment_multiplier, load_action_calendar  # noqa: E402
from scripts import fetch_twse_block_trades as block  # noqa: E402
from scripts import generate_entry_candidates as gen  # noqa: E402
from scripts.momentum_continuation_backtest import annotate_momentum_continuation, prepare_stock_frame  # noqa: E402

DAILY = REPO / "日K資料"
REPORTS = REPO / "ml" / "reports"
CACHE = REPORTS / "cache" / "block_trade_volume"
TAPE = REPO / "logs" / "official_daily_history_cache"
DOC = REPO / "docs" / "RESEARCH_block_trade_volume_20261213.md"
SUMMARY = REPORTS / "bt_block_trade_volume.json"
EVENTS = REPORTS / "bt_block_trade_volume_events.csv"

# ---- 登記常數(與登記文件一致,看到結果後不得改)----
PANEL_START = "2020-07-01"                 # 面板起點;2020 下半年只描述
MAIN_START = "2021-01-01"                  # 主期起點(同 #43/#44)
LIQ = gen.MIN_LIQUIDITY_LOTS * 1000        # 500 張
CARDS_PER_YEAR_MIN = 12                    # A 段:年均 >= 12 張(全期與近 24 個月都要)才算有實質影響
LEAK_SHARE_MIN = 0.50                      # A 段:靠鉅額過流動性閘的事件,之後 20 日真實均量仍 < 500 張的比例
HOLD = {"main": 20, "rere": 60}
MARGIN_PP = {"main": 1.0, "rere": 2.0}     # B 段容許差(同 #46)
TAIL_LEVEL = {"main": -10.0, "rere": -20.0}
TAIL_MARGIN_PP = 3.0
MIN_EVENTS = 30
COOLDOWN = 20                              # 同檔同方向 20 個交易日內只算一個事件
ROBUST_REPAIR_MIN, ROBUST_COLLATERAL_MAX = 0.70, 0.02
CAP_MULT = 5                               # 「單日上限」=前 20 日中位數的 5 倍
MODEL_DATES = ("2026-07-31", "2026-08-31", "2026-09-30", "2026-10-30", "2026-11-30", "2026-12-11")
MODEL_TOP30_CHANGE_MIN = 1.0               # D 段:平均每日換掉 >= 1 檔才列為重訓候選實驗
TRADING_DAYS_PER_YEAR = 242
SEED = 20261213

RERE_ORDER = ("shallow5_v2", "shallow_v2", "shakeout_v2", "shallow", "ignition", "shakeout")   # 後者優先=產生器的判定順序


# ---------------------------------------------------------------- 資料
def is_common(ticker: str) -> bool:
    return ticker.isdigit() and len(ticker) == 4 and ticker[0] != "0"


def load_blocks() -> dict[str, dict[str, float]]:
    """{代號: {日期: 當日鉅額股數}}(配對+逐筆加總,只取普通股)。"""
    b = block.load_block_trades()
    b = b[b["ticker"].map(is_common)]
    g = b.groupby(["ticker", "date"])["shares"].sum()
    return {tk: s.droplevel(0).to_dict() for tk, s in g.groupby(level=0)}


def load_first_twse_date() -> dict[str, str]:
    """每檔第一次出現在上市官方行情表的日期(轉板股在此日之前屬上櫃)。"""
    first: dict[str, str] = {}
    for p in sorted((TAPE / "twse").glob("*.json.gz")):
        day = f"{p.name[:4]}-{p.name[4:6]}-{p.name[6:8]}"
        payload = json.load(gzip.open(p, "rt", encoding="utf-8"))
        tables = payload.get("tables") or ([{"data": payload.get("data9")}] if payload.get("data9") else [])
        for t in tables:
            for r in t.get("data") or []:
                tk = str(r[0]).strip()
                if len(r) >= 9 and is_common(tk):
                    first.setdefault(tk, day)
    return first


def load_universe_om() -> dict[str, tuple[dict[str, float], bool]]:
    """{訊號日: ({代號: 營益率}, 該檔有無營益率欄)};與 #43 相同。"""
    out = {}
    for p in sorted((REPO / "ml" / "models").glob("predictions_2026-*.csv")):
        try:
            pr = pd.read_csv(p, dtype={"ticker": str})
        except Exception:
            continue
        has = "operating_margin_latest" in pr.columns
        om = pd.to_numeric(pr["operating_margin_latest"], errors="coerce") if has else pd.Series(np.nan, index=pr.index)
        out[p.stem.replace("predictions_", "")] = (dict(zip(pr["ticker"].str.zfill(4), om)), has)
    return out


def volume_metrics(v: pd.Series) -> tuple[pd.Series, pd.Series]:
    """20 日均量與量比。滾動平均先四捨五入到小數 3 位,免得浮點殘差在剛好 500 張時造成假翻轉。"""
    adv = v.rolling(20).mean().round(3)
    return adv, v / adv.where(adv > 0)


# ---------------------------------------------------------------- 門檻(與產生器同式)
def main_pass(d: pd.DataFrame, adv: str, ratio: str) -> pd.Series:
    r = d[ratio]
    return d["main_base"] & (d[adv] >= LIQ) & (r.isna() | (r <= gen.MAX_VOL_RATIO))


def rere_type(d: pd.DataFrame, adv: str, ratio: str, quiet_max: float | None = None,
              ignite_min: float | None = None) -> pd.Series:
    """rere 子型態;空字串=不成立。quiet_max / ignite_min 只有 C 段的中位數替代會改。"""
    r, liq = d[ratio], d[adv] >= LIQ
    quiet = r < (gen.RERE_VOL_MAX if quiet_max is None else quiet_max)
    burst = r >= (gen.RERE_IGNITE_VOL if ignite_min is None else ignite_min)
    squat = d["near_up60"] & quiet & liq
    masks = {"shallow5_v2": squat & d["band5"], "shallow_v2": squat & d["band"], "shakeout_v2": squat & d["deep"],
             "shallow": squat & d["band"] & d["turn"], "ignition": d["ign_nv"] & burst & liq,
             "shakeout": squat & d["deep"] & d["turn"]}
    out = pd.Series("", index=d.index, dtype=object)
    for name in RERE_ORDER:
        out[masks[name]] = name
    return out


# ---------------------------------------------------------------- 面板
def stock_frame(path: Path, blocks: dict[str, float], first_twse: str | None) -> tuple[pd.DataFrame, int] | None:
    """單檔每日的型態條件與兩種口徑的量(不含任何報酬)。回傳 (frame, 鉅額量大於行情量的列數)。"""
    f = annotate_momentum_continuation(prepare_stock_frame(path)).reset_index(drop=True)
    if len(f) < 80:
        return None
    tk = path.stem
    day = pd.to_datetime(f["Date"]).dt.strftime("%Y-%m-%d")
    cl = pd.to_numeric(f["Close"], errors="coerce")
    v = pd.to_numeric(f["Volume"], errors="coerce")
    b = day.map(blocks).fillna(0.0).astype(float) if blocks else pd.Series(0.0, index=f.index)
    vx = v - b
    bad = int((vx < 0).sum())
    full20 = v.rolling(20).count().eq(20)
    adv, r = volume_metrics(v)
    advx, rx = volume_metrics(vx)
    v20, v60, rsi = f["price_vs_ma20"], f["price_vs_ma60"], f["RSI_14"]
    mrel = f["macd_hist_delta_3d"] / cl.where(cl > 0)
    main_base = (v20.between(gen.MA20_LOW, gen.MA20_HIGH) & (v60 > 0) & (rsi.isna() | rsi.between(gen.RSI_LOW, gen.RSI_HIGH))
                 & (mrel >= gen.MACD_DELTA_FLOOR_REL) & full20).fillna(False)
    adj = gen._action_adjusted_close(f["Date"], cl, tk)
    wash = adj.rolling(10).max() / adj - 1
    fb = pd.to_numeric(f.get("Foreign_BuySell"), errors="coerce").fillna(0) / 1000
    tb = pd.to_numeric(f.get("Trust_BuySell"), errors="coerce").fillna(0) / 1000
    turn = (fb.shift(1).rolling(5).sum() < 0) & (fb > 0)
    up60, near = v60 > 0, v20.between(gen.RERE_MA20_LOW, gen.RERE_MA20_HIGH)
    deep = wash >= gen.RERE_WASH_MIN
    ma20, day_ret = cl / (1 + v20), cl / cl.shift(1) - 1
    ign_nv = deep & up60 & (cl > ma20) & ((v20.shift(1) < 0) | (day_ret > 0.02)) & turn & (tb > 0)
    med = v.rolling(20).median()
    prev_med = v.shift(1).rolling(20).median()
    vw = pd.Series(np.where(prev_med > 0, np.minimum(v, CAP_MULT * prev_med), v), index=f.index)
    advw, rw = volume_metrics(vw)
    out = pd.DataFrame({
        "as_of": day, "tk": tk, "i": np.arange(len(f)), "v20": v20, "main_base": main_base,
        "tech_nan": rsi.isna() | r.isna(),
        "deep": (deep & full20).fillna(False),
        "band": ((wash >= gen.RERE_WASH_SHALLOW) & (wash < gen.RERE_WASH_MIN) & full20).fillna(False),
        "band5": ((wash >= gen.RERE_WASH_SHALLOW5) & (wash < gen.RERE_WASH_SHALLOW) & full20).fillna(False),
        "near_up60": (near & up60).fillna(False), "turn": turn.fillna(False), "ign_nv": (ign_nv & full20).fillna(False),
        "v": v, "b": b, "adv": adv, "r": r, "advx": advx, "rx": rx, "med": med,
        "rmed": v / med.where(med > 0), "advw": advw, "rw": rw,
        "blk20": b.rolling(20, min_periods=1).sum() > 0,
        "next_vx": vx.shift(-1), "fwd_advx": vx.rolling(20).mean().shift(-20),
        "adv5": v.rolling(5).mean().round(3), "adv5x": vx.rolling(5).mean().round(3),
        "adv60": v.rolling(60).mean().round(3), "adv60x": vx.rolling(60).mean().round(3),
        "twse": (day >= first_twse) if first_twse else False,
        "close": cl,
    })
    return out, bad


def build_panel(tickers: list[str] | None = None, verbose: bool = True) -> dict:
    blocks, first = load_blocks(), load_first_twse_date()
    actions = load_action_calendar(str(REPO / "ml" / "data" / "ex_dividend_calendar.csv"),
                                   str(REPO / "ml" / "data" / "corporate_action_price_factors.csv"))
    action_tickers = set(actions["stock_id"].astype(str))
    cand, vols, prices, bad_rows, t0 = [], [], {}, 0, time.time()
    paths = [p for p in sorted(DAILY.glob("*.csv")) if is_common(p.stem) and (tickers is None or p.stem in tickers)]
    for k, p in enumerate(paths):
        res = stock_frame(p, blocks.get(p.stem, {}), first.get(p.stem))
        if res is None:
            continue
        f, bad = res
        bad_rows += bad
        liq = (f["adv"] >= LIQ).to_numpy(bool)
        mult = (backward_adjustment_multiplier(pd.to_datetime(f["as_of"]), p.stem, actions).to_numpy(float)
                if p.stem in action_tickers else np.ones(len(f)))
        prices[p.stem] = {"d": f["as_of"].to_numpy(), "cl": f["close"].to_numpy(float), "mult": mult,
                          "v20": f["v20"].to_numpy(float), "liq": liq}
        rere_base = (f["near_up60"] & (f["deep"] | f["band"] | f["band5"])) | f["ign_nv"]
        keep = (f["main_base"] | rere_base) & (f["as_of"] >= PANEL_START)
        cand.append(f[keep].drop(columns=["adv5", "adv5x", "adv60", "adv60x", "close"]))
        vols.append(f.loc[f["as_of"] >= "2026-01-01", ["as_of", "tk", "v", "b", "adv", "advx", "r", "rx", "adv5", "adv5x",
                                                       "adv60", "adv60x", "twse"]])
        if verbose and (k + 1) % 400 == 0:
            print(f"  {k + 1}/{len(paths)} {time.time() - t0:.0f}s", flush=True)
    return {"cand": pd.concat(cand, ignore_index=True), "vols": pd.concat(vols, ignore_index=True), "prices": prices,
            "block_gt_volume_rows": bad_rows, "stocks": len(prices)}


def attach_universe(d: pd.DataFrame) -> pd.DataFrame:
    """有預測檔的日子只留預測檔母體,並標記營益率(主 lane 用);沒有預測檔的日子只用型態池(同 #43)。"""
    univ = load_universe_om()
    has = d["as_of"].isin(set(univ)).to_numpy()
    inside = np.array([(not h) or (t in univ[a][0]) for a, t, h in zip(d["as_of"], d["tk"], has)])
    d, has = d[inside].copy(), has[inside]
    om = np.array([univ[a][0].get(t, np.nan) if h else np.nan for a, t, h in zip(d["as_of"], d["tk"], has)], dtype=float)
    has_om = np.array([h and univ[a][1] for a, h in zip(d["as_of"], has)], dtype=bool)
    d["om_neg"] = om < 0
    d["watch"] = has & ((has_om & np.isnan(om)) | d["tech_nan"].to_numpy(bool))
    return d.reset_index(drop=True)


def classify(d: pd.DataFrame) -> pd.DataFrame:
    """每列標兩條 lane 的 C/X 與翻轉方向。"""
    d = d.copy()
    ok_main = ~d["om_neg"]
    d["main_c"], d["main_x"] = main_pass(d, "adv", "r") & ok_main, main_pass(d, "advx", "rx") & ok_main
    d["rtype_c"], d["rtype_x"] = rere_type(d, "adv", "r"), rere_type(d, "advx", "rx")
    d["rere_c"], d["rere_x"] = d["rtype_c"].ne(""), d["rtype_x"].ne("")
    illiquid = d["advx"] < LIQ
    for lane in ("main", "rere"):
        c, x = d[f"{lane}_c"], d[f"{lane}_x"]
        d[f"{lane}_grp"] = np.select([c & x, c & ~x & illiquid, c & ~x, x & ~c],
                                     ["KEEP", "OUT_liq", "OUT_ratio", "IN"], default="")
    flipped = d["main_grp"].isin(["OUT_liq", "OUT_ratio", "IN"]) | d["rere_grp"].isin(["OUT_liq", "OUT_ratio", "IN"])
    stray = int((flipped & ~d["blk20"]).sum())
    if stray:
        raise SystemExit(f"有 {stray} 列在 20 日內沒有鉅額卻翻轉,計算有誤,停止")
    return d


# ---------------------------------------------------------------- 名單重放
def replay_lists(d: pd.DataFrame, side: str) -> pd.DataFrame:
    """side='c' 用 V、'x' 用 Vx;回傳當日主 lane 12 張與 rere 15 張(不含官方警示、處置股與籌碼否決)。"""
    ratio = {"c": "r", "x": "rx"}[side]
    need = d[d[f"main_{side}"] | d[f"rere_{side}"]].copy()
    need["clean"] = -(need["v20"] - 0.04).abs() - 0.1 * need[ratio].fillna(1.5)
    out = []
    for as_of, day in need.groupby("as_of", sort=True):
        m = day[day[f"main_{side}"]].sort_values(["watch", "clean"], ascending=[True, False], kind="stable").head(gen.MAIN_MAX)
        seen = set(m.loc[~m["watch"], "tk"])
        q = day[day[f"rere_{side}"] & ~day["tk"].isin(seen)].copy()
        rows = [(as_of, t, "main", g) for t, g in zip(m["tk"], m["main_grp"])]
        if len(q):
            y = date.fromisoformat(as_of)
            q["score"] = [gen._neutral_order_key(y, t) for t in q["tk"]]
            q["ptype"] = q[f"rtype_{side}"]
            q["ticker"] = q["tk"]
            recs = q.sort_values("score", ascending=False)[["ticker", "ptype", "score", "rere_grp"]].to_dict("records")
            rows += [(as_of, r["ticker"], "rere", r["rere_grp"]) for r in gen._choose_rere(recs, set())]
        out += rows
    return pd.DataFrame(out, columns=["as_of", "tk", "lane", "grp"])


def years_of(days: pd.Series) -> float:
    return days.nunique() / TRADING_DAYS_PER_YEAR


def cards_per_year(cards: pd.DataFrame, all_days: pd.Series, groups: tuple[str, ...]) -> dict:
    """全期與近 24 個月的年均張數;判準取兩者較小者。"""
    days = pd.Series(sorted(all_days.unique()))
    recent = set(days.tail(2 * TRADING_DAYS_PER_YEAR))
    hit = cards[cards["grp"].isin(groups)]
    full = len(hit) / (len(days) / TRADING_DAYS_PER_YEAR)
    last = hit["as_of"].isin(recent).sum() / (len(recent) / TRADING_DAYS_PER_YEAR)
    return {"cards": int(len(hit)), "per_year": full, "per_year_24m": float(last), "gate": float(min(full, last)),
            "by_year": hit.groupby(hit["as_of"].str[:4]).size().to_dict(), "stocks": int(hit["tk"].nunique())}


# ---------------------------------------------------------------- 事件
def day_index() -> dict[str, int]:
    return {f"{s[:4]}-{s[4:6]}-{s[6:8]}": i for i, s in enumerate(block.tape_trading_days())}


def dedupe_events(d: pd.DataFrame) -> pd.DataFrame:
    """同一檔 20 個交易日內只留第一筆(呼叫端已先依 lane 與方向分好)。"""
    idx = day_index()
    d = d.sort_values(["tk", "as_of"])
    last, keep = {}, []
    for t, a in zip(d["tk"], d["as_of"]):
        k = idx[a]
        ok = t not in last or k - last[t] >= COOLDOWN
        if ok:
            last[t] = k
        keep.append(ok)
    return d[np.array(keep, dtype=bool)]          # 空分組時也要保留欄位


# ---------------------------------------------------------------- 階段
def load_stage() -> pd.DataFrame:
    return classify(attach_universe(pd.read_pickle(CACHE / "cand.pkl")))


def save(section: str, payload: dict) -> None:
    doc = json.loads(SUMMARY.read_text(encoding="utf-8")) if SUMMARY.exists() else {}
    doc[section] = payload
    SUMMARY.write_text(json.dumps(doc, ensure_ascii=False, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)),
                       encoding="utf-8")


def stage_panel() -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    st = block.status()
    if st["missing"]:
        raise SystemExit(f"鉅額快取缺 {st['missing']} 天,停止:{st}")
    res = build_panel()
    res["cand"].to_pickle(CACHE / "cand.pkl")
    res["vols"].to_pickle(CACHE / "vols.pkl")
    pd.to_pickle(res["prices"], CACHE / "prices.pkl")
    h = hashlib.sha256()
    for p in sorted(block.CACHE.glob("*.json.gz")):
        h.update(gzip.open(p, "rb").read())
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True).stdout.strip()
    info = {"block_cache": st, "block_cache_sha256": h.hexdigest(), "stocks": res["stocks"], "panel_rows": len(res["cand"]),
            "first": res["cand"]["as_of"].min(), "last": res["cand"]["as_of"].max(),
            "block_gt_volume_rows": res["block_gt_volume_rows"], "code_commit": head}
    if res["block_gt_volume_rows"]:
        raise SystemExit(f"鉅額量大於行情量 {res['block_gt_volume_rows']} 列,口徑假設不成立,停止")
    save("data", info)
    print(json.dumps(info, ensure_ascii=False, indent=1, default=str))


def stage_flips() -> None:
    d = load_stage()
    main_period = d["as_of"] >= MAIN_START
    out: dict = {}
    print("=== A 段:量能門檻翻轉(不含報酬)===")
    for lane in ("main", "rere"):
        s = d[main_period & d[f"{lane}_grp"].ne("")]
        t = pd.crosstab(s["as_of"].str[:4], s[f"{lane}_grp"])
        print(f"\n[{lane}] 候選池 股×日(主期 {s.as_of.min()}~{s.as_of.max()})\n{t.to_string()}")
        out[f"pool_{lane}"] = {k: int(v) for k, v in s[f"{lane}_grp"].value_counts().items()}
    cur, new = replay_lists(d, "c"), replay_lists(d, "x")
    cur.to_pickle(CACHE / "list_c.pkl")
    new.to_pickle(CACHE / "list_x.pkl")
    cur, new = cur[cur["as_of"] >= MAIN_START], new[new["as_of"] >= MAIN_START]
    days = d.loc[main_period, "as_of"]
    print(f"\n名單重放 {cur.as_of.min()}~{cur.as_of.max()} {days.nunique()} 個訊號日 = {years_of(days):.2f} 年;"
          f"現行 {len(cur)} 張(主 {int((cur.lane == 'main').sum())}、rere {int((cur.lane == 'rere').sum())})")
    q = {"liq_both": cards_per_year(cur, days, ("OUT_liq",))}
    for lane in ("main", "rere"):
        c, x = cur[cur["lane"] == lane], new[new["lane"] == lane]
        q[f"liq_{lane}"] = cards_per_year(c, days, ("OUT_liq",))
        q[f"ratio_out_{lane}"] = cards_per_year(c, days, ("OUT_ratio",))
        q[f"ratio_in_{lane}"] = cards_per_year(x, days, ("IN",))
        both = cards_per_year(pd.concat([c[c.grp == "OUT_ratio"], x[x.grp == "IN"]]), days, ("OUT_ratio", "IN"))
        q[f"ratio_{lane}"] = both
        a, b = set(zip(c.as_of, c.tk)), set(zip(x.as_of, x.tk))
        gate_out = set(zip(c.as_of[c.grp.isin(["OUT_liq", "OUT_ratio"])], c.tk[c.grp.isin(["OUT_liq", "OUT_ratio"])]))
        q[f"displaced_{lane}"] = {"cards": len(a), "changed": len(a - b), "by_gate": len(gate_out),
                                  "by_order_only": len((a - b) - gate_out)}
    for k, v in q.items():
        print(f"  {k:18} {v}")
    out["cards"] = q
    ev = dedupe_events(pd.concat([d[main_period & d["main_grp"].eq("OUT_liq")], d[main_period & d["rere_grp"].eq("OUT_liq")]])
                       .drop_duplicates(["as_of", "tk"]))
    ev = ev[ev["fwd_advx"].notna()]
    leak = {"events": len(ev), "share_still_illiquid_20d": float((ev["fwd_advx"] < LIQ).mean()) if len(ev) else None,
            "median_true_adv_lots": float(ev["advx"].median() / 1000) if len(ev) else None,
            "median_next_day_lots": float(ev["next_vx"].median() / 1000) if len(ev) else None,
            "share_next_day_lt_100_lots": float((ev["next_vx"] < 100_000).mean()) if len(ev) else None}
    print("\n靠鉅額過流動性閘的事件(20 日去重):", leak)
    out["liquidity_leak"] = leak
    out["production"] = production_cards()
    out["prediction_guard"] = prediction_guard()
    save("A_flips", out)


def _prev_day_map() -> dict[str, str]:
    days = [f"{s[:4]}-{s[4:6]}-{s[6:8]}" for s in block.tape_trading_days()]
    return {b: a for a, b in zip(days, days[1:])}


def production_cards() -> dict:
    """正式帳本(唯讀)裡,訊號日的均量或量比靠鉅額才過關的卡。只看量。"""
    vols = pd.read_pickle(CACHE / "vols.pkl").set_index(["as_of", "tk"])
    prev = _prev_day_map()
    main = pd.read_csv(REPORTS / "entry_filter_ledger.csv", dtype=str, encoding="utf-8-sig")
    main = main[(main["lane"] == "main") & (main["state"] != "veto")][["trade_date", "ticker", "name"]].assign(lane="main")
    rere = pd.read_csv(REPORTS / "rere_lane_ledger.csv", dtype=str, encoding="utf-8-sig")
    rere = rere.rename(columns={"signal_date": "trade_date"})[["trade_date", "ticker", "name", "subtype"]].assign(lane="rere")
    cards = pd.concat([main, rere], ignore_index=True)
    cards["as_of"] = cards["trade_date"].map(prev)
    cards["tk"] = cards["ticker"].str.zfill(4)
    j = cards.join(vols, on=["as_of", "tk"], how="left")
    matched = j["v"].notna()
    liq = matched & (j["adv"] >= LIQ) & (j["advx"] < LIQ)
    ratio_main = matched & (j["lane"] == "main") & (j["r"] <= gen.MAX_VOL_RATIO) & (j["rx"] > gen.MAX_VOL_RATIO)
    ign = j["subtype"].eq("ignition")
    ratio_rere = matched & (j["lane"] == "rere") & ((~ign & (j["r"] < gen.RERE_VOL_MAX) & (j["rx"] >= gen.RERE_VOL_MAX))
                                                   | (ign & (j["r"] >= gen.RERE_IGNITE_VOL) & (j["rx"] < gen.RERE_IGNITE_VOL)))
    show = j[liq | ratio_main | ratio_rere].assign(
        reason=lambda x: np.where(liq[x.index], "流動性", "量比"),
        true_adv_lots=lambda x: (x["advx"] / 1000).round(0), adv_lots=lambda x: (x["adv"] / 1000).round(0))
    cols = ["trade_date", "lane", "ticker", "name", "reason", "adv_lots", "true_adv_lots", "r", "rx"]
    print(f"\n正式帳本卡片 {len(cards)} 張(對得到量 {int(matched.sum())});靠鉅額過關 {len(show)} 張")
    print(show[cols].round(2).to_string(index=False) if len(show) else "  (無)")
    return {"cards": len(cards), "matched": int(matched.sum()), "flagged": show[cols].round(3).to_dict("records")}


def prediction_guard() -> dict:
    """模型推薦的流動性防呆(5 日均量或當日量 < 500 張→觀望):買進類推薦中,扣除鉅額後會被擋的檔數。"""
    vols = pd.read_pickle(CACHE / "vols.pkl").set_index(["as_of", "tk"])
    n_days = flagged = buys = 0
    univ_drop = []
    for p in sorted((REPO / "ml" / "models").glob("predictions_2026-*.csv")):
        pr = pd.read_csv(p, dtype={"ticker": str})
        if "recommendation" not in pr.columns:
            continue
        a = p.stem.replace("predictions_", "")
        n_days += 1
        j = pr.assign(as_of=a, tk=pr["ticker"].str.zfill(4))[["as_of", "tk", "recommendation"]].join(vols, on=["as_of", "tk"])
        b = j["recommendation"].isin(["強力買進", "建議買進"])
        buys += int(b.sum())
        flagged += int((b & (j["adv5"] >= LIQ) & (j["v"] >= LIQ)
                        & ((j["adv5x"] < LIQ) | ((j["v"] - j["b"]) < LIQ))).sum())
        univ_drop.append(int((j["adv60"].ge(250_000) & j["adv60x"].lt(250_000)).sum()))
    res = {"prediction_days": n_days, "buy_rows": buys, "flagged_rows": flagged,
           "flagged_per_year": flagged / (n_days / TRADING_DAYS_PER_YEAR),
           "universe_rows_below_250_lots_per_day": float(np.mean(univ_drop))}
    print("\n模型推薦流動性防呆:", res)
    return res


def stage_robust() -> None:
    """C 段:不需要官方鉅額資料的替代算法。只看翻轉與附帶影響,不看報酬。"""
    d = load_stage()
    d = d[d["as_of"] >= MAIN_START].copy()
    clean = d[~d["blk20"]]
    share = (clean["adv"] >= LIQ).mean()
    k = LIQ / clean["med"].quantile(1 - share)
    mapped = {t: float(clean["rmed"].quantile((clean["r"] <= t).mean())) for t in (gen.MAX_VOL_RATIO, gen.RERE_VOL_MAX, gen.RERE_IGNITE_VOL)}
    d["med_adv"] = d["med"] * k
    print(f"=== C 段:中位數等比換算 k={k:.3f};量比門檻對應 {mapped}(用 20 日內無鉅額的列對齊過關率,沒有用到報酬)===")
    r = d["rmed"]
    cand = {"中位數": (d["main_base"] & ~d["om_neg"] & (d["med_adv"] >= LIQ) & (r.isna() | (r <= mapped[gen.MAX_VOL_RATIO])),
                     rere_type(d, "med_adv", "rmed", mapped[gen.RERE_VOL_MAX], mapped[gen.RERE_IGNITE_VOL]).ne("")),
            "單日上限": (main_pass(d, "advw", "rw") & ~d["om_neg"], rere_type(d, "advw", "rw").ne(""))}
    out = {"k": float(k), "mapped_thresholds": {str(a): b for a, b in mapped.items()}}
    for name, (m, q) in cand.items():
        for lane, alt in (("main", m), ("rere", q)):
            c, g = d[f"{lane}_c"], d[f"{lane}_grp"]
            ref_out, ref_in = g.isin(["OUT_liq", "OUT_ratio"]), g.eq("IN")
            n_ref = int(ref_out.sum() + ref_in.sum())
            fixed = int((ref_out & ~alt).sum() + (ref_in & alt).sum())
            base = c & ~d["blk20"]
            side = int((base & ~alt).sum() + (~c & alt & ~d["blk20"]).sum())
            out[f"{name}_{lane}"] = {"reference_flips": n_ref, "repair_rate": fixed / n_ref if n_ref else None,
                                     "collateral_rate": side / int(base.sum()), "collateral_rows": side}
            print(f"  {name} {lane:5} 該修的翻轉 {n_ref},修回 {fixed}({fixed / max(n_ref, 1):.1%});"
                  f"無鉅額的股×日被附帶改掉 {side} / {int(base.sum())} = {side / int(base.sum()):.2%}")
    ok = {n: all(out[f"{n}_{ln}"]["repair_rate"] is not None and out[f"{n}_{ln}"]["repair_rate"] >= ROBUST_REPAIR_MIN
                 and out[f"{n}_{ln}"]["collateral_rate"] <= ROBUST_COLLATERAL_MAX for ln in ("main", "rere")) for n in cand}
    out["pass"] = ok
    print("  判準(修回 >= 70% 且附帶 <= 2%,兩條 lane 都要):", ok)
    save("C_robust", out)


def market_curve(prices: dict) -> pd.Series:
    """同期市場:每日等權,當日母體=前一日 20 日均量 >= 500 張(現行口徑 V),股東報酬連續還原(同 #42/#43)。"""
    closes = pd.DataFrame({t: pd.Series(p["cl"] * p["mult"], index=p["d"]) for t, p in prices.items()}).sort_index()
    liq = pd.DataFrame({t: pd.Series(p["liq"], index=p["d"]) for t, p in prices.items()})
    liq = liq.reindex(index=closes.index, columns=closes.columns).fillna(False).astype(bool)
    m = closes.pct_change(fill_method=None).where(liq.shift(1).fillna(False).astype(bool)).mean(axis=1).fillna(0.0)
    return (1 + m).cumprod()


def trade_outcomes(rows: pd.DataFrame, prices: dict, curve: pd.Series, lane: str) -> pd.DataFrame:
    """訊號次日收盤進;主 lane 20 根、收盤跌破訊號日 MA20×0.96 出;rere 60 根、收盤跌破訊號收盤×0.60 出。未走滿者丟掉。"""
    h, lookup, recs = HOLD[lane], curve.to_dict(), []
    for tk, g in rows.groupby("tk"):
        p = prices[tk]
        av = p["cl"] * p["mult"]
        n = len(av)
        for pos, i in zip(g.index, g["i"]):
            e = i + 1
            if e + h >= n or not (np.isfinite(av[e]) and av[e] > 0):
                continue
            base = p["cl"][i] / (1 + p["v20"][i]) * 0.96 if lane == "main" else p["cl"][i] * (1 - gen.RERE_STOP_LOSS_PCT)
            hit = np.where(av[e + 1:e + h + 1] < base * p["mult"][i])[0]
            x = e + 1 + hit[0] if len(hit) else e + h
            ret = (av[x] / av[e] - 1) * 100
            mkt = (lookup[p["d"][x]] / lookup[p["d"][e]] - 1) * 100
            recs.append((pos, ret, ret - mkt))
    r = pd.DataFrame(recs, columns=["pos", "ret", "ex"]).set_index("pos")
    return rows.join(r, how="inner")


def cluster_mean(x: pd.Series, month: pd.Series) -> tuple[float, float]:
    """平均與以月份分群的標準誤。"""
    m, n = x.mean(), len(x)
    s = (x - m).groupby(month).sum()
    g = len(s)
    return float(m), float(np.sqrt((s ** 2).sum() * g / max(g - 1, 1)) / n) if n else float("nan")


def compare_groups(done: pd.DataFrame, lane: str, groups: dict[str, tuple[str, ...]], rng) -> dict:
    """每個翻轉事件減「同日 KEEP 平均」;附只用上市 KEEP 的對照與隨機對照區間。"""
    grp = f"{lane}_grp"
    keep = done[done[grp] == "KEEP"]
    daily, daily_tw = keep.groupby("as_of")["ex"].mean(), keep[keep["twse"]].groupby("as_of")["ex"].mean()
    tail = (keep["ret"] <= TAIL_LEVEL[lane]).groupby(keep["as_of"]).mean() * 100
    pool = {a: v.to_numpy() for a, v in keep[keep["twse"]].groupby("as_of")["ex"]}
    out, events = {}, []
    for name, members in groups.items():
        ev = dedupe_events(done[done[grp].isin(members)])
        ev = ev[ev["as_of"].isin(daily.index)].copy()
        if not len(ev):
            out[name] = {"events": 0}
            continue
        ev["rel"] = ev["ex"] - ev["as_of"].map(daily)
        ev["rel_twse"] = ev["ex"] - ev["as_of"].map(daily_tw)
        mean, se = cluster_mean(ev["rel"], ev["as_of"].str[:7])
        draws = np.array([np.mean([rng.choice(pool[a]) - daily[a] for a in ev["as_of"] if a in pool]) for _ in range(300)])
        out[name] = {"events": len(ev), "stocks": int(ev["tk"].nunique()), "rows_before_dedupe": int(done[grp].isin(members).sum()),
                     "rel_mean": mean, "rel_se": se, "rel_median": float(ev["rel"].median()), "mde_80": 2.8 * se,
                     "rel_mean_vs_twse_keep": float(ev["rel_twse"].mean()), "win_vs_keep": float((ev["rel"] > 0).mean() * 100),
                     "ex_mean": float(ev["ex"].mean()), "ret_mean": float(ev["ret"].mean()),
                     "tail": float((ev["ret"] <= TAIL_LEVEL[lane]).mean() * 100), "keep_tail_same_days": float(ev["as_of"].map(tail).mean()),
                     "random_keep_95": [float(np.quantile(draws, .025)), float(np.quantile(draws, .975))],
                     "by_year": {y: [int(len(v)), round(float(v.mean()), 2)] for y, v in ev.groupby(ev["as_of"].str[:4])["rel"]}}
        events.append(ev.assign(lane=lane, group=name))
    out["KEEP"] = {"rows": len(keep), "ex_mean": float(keep["ex"].mean()), "tail": float((keep["ret"] <= TAIL_LEVEL[lane]).mean() * 100)}
    out["_events"] = pd.concat(events) if events else pd.DataFrame()
    return out


def require_registration() -> str:
    """登記文件與本程式都已提交且沒有未提交修改,才准算報酬。"""
    for p in (DOC, Path(__file__).resolve()):
        rel = p.relative_to(REPO).as_posix()
        tracked = subprocess.run(["git", "ls-files", "--error-unmatch", rel], cwd=REPO, capture_output=True, text=True).returncode == 0
        dirty = subprocess.run(["git", "status", "--porcelain", "--", rel], cwd=REPO, capture_output=True, text=True).stdout.strip()
        if not tracked or dirty:
            raise SystemExit(f"{rel} 尚未提交或有未提交修改,不得計算報酬")
    return subprocess.run(["git", "log", "-1", "--format=%h %cI", "--", DOC.relative_to(REPO).as_posix()], cwd=REPO,
                          capture_output=True, text=True).stdout.strip()


GROUPS = {"OUT_liq": ("OUT_liq",), "OUT_ratio": ("OUT_ratio",), "OUT_all": ("OUT_liq", "OUT_ratio"), "IN": ("IN",)}


def stage_returns() -> None:
    reg = require_registration()
    print(f"=== B 段:報酬(登記提交 {reg})===")
    d, prices = load_stage(), pd.read_pickle(CACHE / "prices.pkl")
    curve = market_curve(prices)
    out, dump = {"registration": reg}, []
    for lane in ("main", "rere"):
        done = trade_outcomes(d[d[f"{lane}_grp"].ne("")], prices, curve, lane)
        for label, part in (("main_period", done[done["as_of"] >= MAIN_START]), ("2020H2", done[done["as_of"] < MAIN_START])):
            res = compare_groups(part, lane, GROUPS, np.random.default_rng(SEED))
            ev = res.pop("_events")
            if label == "main_period" and len(ev):
                dump.append(ev)
            out[f"{lane}_{label}"] = res
            print(f"\n[{lane} {label}] 訊號日 {part.as_of.min()}~{part.as_of.max()};KEEP {res['KEEP']}")
            for g in GROUPS:
                s = res[g]
                if not s["events"]:
                    print(f"  {g:9} 無事件")
                    continue
                print(f"  {g:9} 事件 {s['events']:4}(股×日 {s['rows_before_dedupe']})相對同日 KEEP {s['rel_mean']:+.2f}pp ± {s['rel_se']:.2f}"
                      f"(中位 {s['rel_median']:+.2f};只比上市 {s['rel_mean_vs_twse_keep']:+.2f};隨機對照 95% "
                      f"{s['random_keep_95'][0]:+.2f}~{s['random_keep_95'][1]:+.2f})左尾 {s['tail']:.1f}% vs {s['keep_tail_same_days']:.1f}%")
                print(f"            逐年 {s['by_year']}")
    cols = ["lane", "group", "as_of", "tk", "v", "b", "adv", "advx", "r", "rx", "ret", "ex", "rel", "rel_twse"]
    ev = pd.concat(dump)[cols]
    ev = ev[ev["group"] != "OUT_all"].sort_values(["lane", "group", "as_of", "tk"]).round(4)
    ev.to_csv(EVENTS, index=False, encoding="utf-8-sig")
    save("B_returns", out)
    print("\n事件明細:", EVENTS)


# ---------------------------------------------------------------- 模型
def _model_one(as_of: str) -> dict:
    """同一份截到 as-of 的日K、同一組正式模型(Champion pin),只把成交量(與它的 5/20 日均量欄)換成扣除鉅額後的值。"""
    import ml.dataset as ds
    import ml.predict as predict
    from scripts.ab_live_universe_exclusion import _postprocess, _score, use_champion_pins

    models = use_champion_pins()
    blocks = load_blocks()
    root, original = Path(ds.DAILY_K_DIR).resolve(), pd.read_csv

    def reader(subtract: bool):
        def read(path, *a, **k):
            df = original(path, *a, **k)
            if not isinstance(path, (str, Path)) or Path(path).resolve().parent != root or "Volume" not in df.columns:
                return df
            day = pd.to_datetime(df["Date"]).dt.strftime("%Y-%m-%d")
            df, day = df[day <= as_of].reset_index(drop=True), day[day <= as_of].reset_index(drop=True)
            own = blocks.get(Path(path).stem)
            if subtract and own:
                df["Volume"] = df["Volume"] - day.map(own).fillna(0.0)
                for w in (5, 20):
                    if f"VOL_MA_{w}" in df.columns:
                        df[f"VOL_MA_{w}"] = df["Volume"].rolling(w).mean()
            return df
        return read

    def differs(x: pd.Series, y: pd.Series) -> pd.Series:
        x, y = pd.to_numeric(x, errors="coerce"), pd.to_numeric(y, errors="coerce")
        return ~((x.isna() & y.isna()) | ((x - y).abs() <= 1e-6 * x.abs().clip(lower=1.0)))

    t0, cache = time.time(), CACHE / f"model_rows_{as_of}.pkl"
    if cache.exists():
        a_rows, b_rows = pd.read_pickle(cache)
    else:
        twii, tickers, a_rows, b_rows = ds._load_twii(), ds._list_daily_tickers(), {}, {}
        for subtract, rows, names in ((False, a_rows, tickers), (True, b_rows, [t for t in tickers if t in blocks])):
            pd.read_csv = reader(subtract)
            try:
                for tk in names:
                    df = ds.load_single_stock(tk, twii_df=twii, eligibility_mode="latest")
                    if df is not None and len(df) and pd.Timestamp(df["Date"].iloc[-1]).strftime("%Y-%m-%d") == as_of:
                        rows[tk] = df.iloc[[-1]].copy()
            finally:
                pd.read_csv = original
        pd.to_pickle((a_rows, b_rows), cache)
    merged = {tk: (b_rows.get(tk) if tk in blocks else r) for tk, r in a_rows.items()}
    dropped = sorted(tk for tk, r in merged.items() if r is None)
    merged = {tk: r for tk, r in merged.items() if r is not None}
    both = sorted(set(a_rows) & set(b_rows))
    ra, rb = (pd.concat([x[tk] for tk in both], ignore_index=True) for x in (a_rows, b_rows))
    raw_diff = {c: n for c in ra.columns if c != "ticker" and (n := int(differs(ra[c], rb[c]).sum()))}
    sa, sb = _postprocess(list(a_rows.values())), _postprocess(list(merged.values()))
    pa, pb = _score(sa), _score(sb)
    # 沒有鉅額的股票,只可能經由截面特徵(百分位、產業、體制、z-score)受影響
    clean = sa.merge(sb, on="ticker", suffixes=("_a", "_b"))
    clean = clean[~clean["ticker"].astype(str).isin(blocks)]
    spill = {c: n for c in sa.columns if c != "ticker" and f"{c}_b" in clean.columns and (n := int(differs(clean[f"{c}_a"], clean[f"{c}_b"]).sum()))}
    m = pa.merge(pb, on="ticker", suffixes=("_a", "_b"))
    dp = (m["pred_return_20d_b"] - m["pred_return_20d_a"]).abs() * 100
    de = (m["prob_edge_b"] - m["prob_edge_a"]).abs() * 100

    def top30(x: pd.DataFrame, entry_filter: bool) -> list[str]:
        """entry_filter=False:只套產業上限的前 30 名(判決用);True:再套籌碼動能進場過濾,正式資料常只剩 0~3 檔,只描述。"""
        os.environ[predict.VALIDATED_CHIP_MOMENTUM_GATE_ENV] = "1" if entry_filter else "0"
        try:
            return predict.apply_sector_cap(x, top_n=30)["ticker"].astype(str).tolist()
        finally:
            os.environ.pop(predict.VALIDATED_CHIP_MOMENTUM_GATE_ENV, None)

    ta, tb, ga, gb = top30(pa, False), top30(pb, False), top30(pa, True), top30(pb, True)
    rec = m[m["recommendation_a"] != m["recommendation_b"]]
    res = {"models": models, "rows_a": len(pa), "rows_b": len(pb), "dropped_from_universe": dropped,
           "stocks_with_changed_features": int(sum(differs(ra[c], rb[c]).astype(int) for c in raw_diff).gt(0).sum()) if raw_diff else 0,
           "pred20_max_abs_pp": float(dp.max()), "pred20_mean_abs_pp": float(dp.mean()), "pred20_rows_changed": int((dp > 1e-6).sum()),
           "pred20_rows_gt_0p5pp": int((dp > 0.5).sum()), "prob_edge_max_abs_pp": float(de.max()), "prob_edge_rows_changed": int((de > 1e-6).sum()),
           "top30_size": len(ta), "filtered_a": ga, "filtered_b": gb, "top30_out": [t for t in ta if t not in tb], "top30_in": [t for t in tb if t not in ta],
           "recommendation_changed_rows": len(rec), "recommendation_changed_without_block": int((~rec["ticker"].isin(blocks)).sum()),
           "recommendation_changes": rec[["ticker", "recommendation_a", "recommendation_b"]].values.tolist(),
           "changed_feature_columns": dict(sorted(raw_diff.items(), key=lambda kv: -kv[1])),
           "spillover_feature_columns": dict(sorted(spill.items(), key=lambda kv: -kv[1]))}
    prod = REPO / "ml" / "models" / f"predictions_{as_of}.csv"
    if prod.exists():
        q = original(prod, dtype={"ticker": str})
        j = pa.merge(q, on="ticker", suffixes=("", "_prod"))
        gap = (j["pred_return_20d"] - j["pred_return_20d_prod"]).abs() * 100
        tq = top30(q, False)
        res["baseline_vs_production"] = {"rows": len(j), "median_abs_pp": float(gap.median()), "max_abs_pp": float(gap.max()),
                                         "corr": float(j["pred_return_20d"].corr(j["pred_return_20d_prod"])),
                                         "up_prob_max_abs_pp": float((j["up_prob"] - j["up_prob_prod"]).abs().max() * 100),
                                         "top30_overlap": len(set(ta) & set(tq)), "top30_production": len(tq)}
    pd.to_pickle((pa, pb, sa, sb), CACHE / f"model_pred_{as_of}.pkl")
    print(f"[{as_of}] {time.time() - t0:.0f}s " + json.dumps({k: v for k, v in res.items() if k not in (
        "changed_feature_columns", "recommendation_changes")}, ensure_ascii=False, default=str), flush=True)
    return res


def stage_model() -> None:
    from concurrent.futures import ProcessPoolExecutor

    with ProcessPoolExecutor(max_workers=len(MODEL_DATES)) as pool:
        out = dict(zip(MODEL_DATES, pool.map(_model_one, MODEL_DATES)))
    last = out[MODEL_DATES[-1]]["baseline_vs_production"]
    if last["corr"] < 0.999 or last["median_abs_pp"] > 0.05:
        raise SystemExit(f"最近一天的基準與正式預測對不上,結果不可用:{last}")
    if min(v["top30_size"] for v in out.values()) < 25:
        raise SystemExit("Top30 名單不滿 25 檔,換掉幾檔沒有意義:" + str({k: v["top30_size"] for k, v in out.items()}))
    avg = float(np.mean([len(v["top30_out"]) for v in out.values()]))
    save("D_model", {"dates": out, "top30_replaced_per_day": avg, "candidate_for_retrain_experiment": avg >= MODEL_TOP30_CHANGE_MIN})
    print(f"平均每日 Top30 換掉 {avg:.2f} 檔(門檻 >= {MODEL_TOP30_CHANGE_MIN})")


# ---------------------------------------------------------------- 判決
def stage_verdict() -> None:
    s = json.loads(SUMMARY.read_text(encoding="utf-8"))
    cards, out = s["A_flips"]["cards"], {}

    def level(gate: float) -> str:
        return "有實質影響" if gate >= CARDS_PER_YEAR_MIN else ("只標記" if gate >= 1 else "不處理")

    liq = cards["liq_both"]
    leak = s["A_flips"]["liquidity_leak"]["share_still_illiquid_20d"]
    q1 = level(liq["gate"])
    out["Q1_liquidity_gate"] = {"cards_per_year_gate": liq["gate"], "leak_share": leak, "verdict":
                                "建議扣除" if q1 == "有實質影響" and leak is not None and leak >= LEAK_SHARE_MIN else
                                ("只標記" if q1 != "不處理" else "不處理")}
    for lane in ("main", "rere"):
        lv, b = level(cards[f"ratio_{lane}"]["gate"]), s["B_returns"][f"{lane}_main_period"]
        o, i, mg = b["OUT_ratio"], b["IN"], MARGIN_PP[lane]
        out_safe = o["events"] >= MIN_EVENTS and o["rel_mean"] <= mg
        in_safe = i["events"] >= MIN_EVENTS and i["rel_mean"] >= -mg and i["tail"] <= i["keep_tail_same_days"] + TAIL_MARGIN_PP
        v = lv if lv != "有實質影響" else ("建議扣除" if out_safe and in_safe else "只收緊" if out_safe else "只標記")
        out[f"Q2_ratio_gate_{lane}"] = {"cards_per_year_gate": cards[f"ratio_{lane}"]["gate"], "out_events": o["events"],
                                        "out_rel": o.get("rel_mean"), "in_events": i["events"], "in_rel": i.get("rel_mean"),
                                        "out_safe": out_safe, "in_safe": in_safe, "verdict": v}
    out["Q3_model"] = {"top30_replaced_per_day": s["D_model"]["top30_replaced_per_day"],
                       "verdict": "列為下次重訓的候選實驗" if s["D_model"]["candidate_for_retrain_experiment"] else "模型不處理"}
    out["Q3b_prediction_guard"] = {"rows_per_year": s["A_flips"]["prediction_guard"]["flagged_per_year"],
                                   "verdict": level(s["A_flips"]["prediction_guard"]["flagged_per_year"])}
    out["Q4_robust_alternative"] = {k: ("可取代官方鉅額資料(仍須另開報酬回測)" if v else "不能取代") for k, v in s["C_robust"]["pass"].items()}
    save("verdict", out)
    print(json.dumps(out, ensure_ascii=False, indent=1, default=str))


# ---------------------------------------------------------------- 自我檢查
def stage_selftest() -> None:
    """不印任何與鉅額相關的統計:只驗程式對不對。"""
    n = 60
    v = pd.Series([300_000.0] * n)
    spike = v.copy()
    spike.iloc[40] += 6_000_000
    adv, r = volume_metrics(spike)
    advx, rx = volume_metrics(v)
    assert adv.iloc[40] == 600_000 and advx.iloc[40] == 300_000, "單筆鉅額應把均量由 300 張墊到 600 張"
    assert r.iloc[40] > gen.MAX_VOL_RATIO and abs(rx.iloc[40] - 1) < 1e-9, "當日量比應暴衝,扣除後為 1"
    assert r.iloc[45] == 0.5 and adv.iloc[59] == 600_000 and volume_metrics(pd.concat([spike, v]))[0].iloc[60] == 300_000, "20 日後應恢復"
    d = pd.DataFrame({"tk": ["1101"] * 4, "as_of": ["2021-03-02", "2021-03-03", "2021-03-30", "2021-04-01"]})
    assert dedupe_events(d)["as_of"].tolist() == ["2021-03-02", "2021-03-30"], "20 個交易日內只留第一筆"
    print("合成資料:通過")

    rng = np.random.default_rng(SEED)
    files = [p.stem for p in DAILY.glob("*.csv") if is_common(p.stem)]
    pick = sorted(rng.choice(files, 120, replace=False).tolist())
    res = build_panel(pick, verbose=False)
    c = res["cand"].assign(om_neg=False, watch=False)
    c["main_c"], c["rtype_c"] = main_pass(c, "adv", "r"), rere_type(c, "adv", "r")
    known = {(a, t): (bool(m), str(y)) for a, t, m, y in zip(c["as_of"], c["tk"], c["main_c"], c["rtype_c"])}
    hits = c[c["main_c"] | c["rtype_c"].ne("")]
    sample = [(a, t) for a, t in hits.sample(220, random_state=1)[["as_of", "tk"]].itertuples(index=False)]
    near_miss = c[~(c["main_c"] | c["rtype_c"].ne(""))]
    sample += [(a, t) for a, t in near_miss.sample(120, random_state=2)[["as_of", "tk"]].itertuples(index=False)]
    for t in rng.choice(list(res["prices"]), 60).tolist():
        days = [x for x in res["prices"][t]["d"] if x >= PANEL_START]
        if days:
            sample.append((str(rng.choice(days)), t))
    wrong = []
    for a, t in sample:
        tech = gen._technical(t, date.fromisoformat(a))
        truth = (bool(tech is not None and gen._pattern_ok(tech)), (gen._rere_lane_ok(tech) or "") if tech is not None else "")
        if known.get((a, t), (False, "")) != truth:
            wrong.append((a, t, known.get((a, t)), truth))
    print(f"與產生器逐筆核對:{len(sample)} 筆,不一致 {len(wrong)} {wrong[:5]}")
    assert not wrong, "重放的判定與正式產生器不一致"

    c["twse"] = True
    curve = market_curve(res["prices"])
    for lane in ("main", "rere"):
        ok = c[c["main_c"] if lane == "main" else c["rtype_c"].ne("")].copy()
        ok[f"{lane}_grp"] = np.where(rng.random(len(ok)) < 0.1, "IN", "KEEP")          # 隨機標籤,與鉅額無關
        done = trade_outcomes(ok, res["prices"], curve, lane)
        got = compare_groups(done, lane, {"IN": ("IN",), "OUT_liq": ("OUT_liq",)}, rng)
        assert got["IN"]["events"] > 0 and np.isfinite(got["IN"]["rel_se"]) and got["OUT_liq"]["events"] == 0
        assert len(done) < len(ok), "未走滿持有期的列應被丟掉"
    print("報酬程式以隨機標籤試跑:通過(標籤與鉅額無關,不代表任何結果)")


def main() -> None:
    stages = {"selftest": stage_selftest, "panel": stage_panel, "flips": stage_flips, "robust": stage_robust,
              "returns": stage_returns, "model": stage_model, "verdict": stage_verdict}
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=list(stages))
    t0 = time.time()
    name = ap.parse_args().stage
    stages[name]()
    print(f"[{name}] 完成 {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
