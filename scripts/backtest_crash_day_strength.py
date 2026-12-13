# -*- coding: utf-8 -*-
"""回測票 #49 BT-crash-day-strength:大盤急跌之後,哪一種股票贏過同日流動池?(唯讀研究)

登記文件:docs/RESEARCH_crash_day_strength_20261213.md(判準寫死,文件未提交時拒絕算報酬)。
用法:python -X utf8 scripts/backtest_crash_day_strength.py selftest|run|cases
"""
from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from ml.corporate_actions import backward_adjustment_multiplier, load_action_calendar  # noqa: E402

DOC = "docs/RESEARCH_crash_day_strength_20261213.md"
OUT = REPO / "ml" / "reports" / "bt_crash_day_strength.json"
CRASH, WAVE_GAP, LIQ, HOLD = -0.03, 10, 500_000, 10
HOLDS = (5, 10, 20, 60)
MIN_BASKET, MIN_WAVES, LIMIT_UP = 3, 8, 0.095
NEED_MEAN, NEED_POS, NEED_LOO, TAIL, TAIL_EXTRA, NEED_P = 1.5, 0.60, 0.75, -15.0, 2.0, 0.10
GROUPS = {"S1": "抗跌強勢", "S2": "跌深的前領頭股", "S3": "籌碼集中"}
# B 部分:進場日與價位來自 docs/rere_strategy.md 的截圖紀錄;exit=None 代表出場不明
CASES = [("8096", "擎亞", "2026-06-30", 155.5, None), ("3227", "原相", "2026-07-02", 236.7, None),
         ("8150", "南茂", "2026-07-02", 103.8, None), ("1815", "富喬(試單)", "2026-07-03", 100.0, None),
         ("8150", "南茂(跌停撿)", "2026-07-14", 104.0, "2026-07-16"), ("1303", "南亞", "2026-08-26", 190.0, None),
         ("6278", "台表科(第一次)", "2026-09-23", 203.0, "2026-10-13"), ("6532", "瑞耘(存股加碼)", "2026-10-16", 121.2, None),
         ("6456", "業成", "2026-10-27", 94.3, "2026-11-13"), ("6278", "台表科(第二次)", "2026-11-23", 156.5, "2026-12-10")]
# 部位金額(萬元)=張數×成本,張數出自 docs/rere_strategy.md;7/14 南茂張數不明,不列入加權
AMOUNTS = {"擎亞": 358, "原相": 2840, "南茂": 830, "富喬(試單)": 50, "南亞": 920, "台表科(第一次)": 7440, "瑞耘(存股加碼)": 423,
           "業成": 4904, "台表科(第二次)": 5790}


def market() -> pd.DataFrame:
    tw = pd.read_csv(REPO / "大盤指數" / "index_TWII.csv")
    tw.columns = [c.lower() for c in tw.columns]
    tw["date"] = tw["date"].astype(str).str[:10]
    tw = tw[["date", "close"]].dropna().reset_index(drop=True)
    tw["ret"] = tw["close"].pct_change()
    return tw


def waves(tw: pd.DataFrame, threshold: float) -> dict[str, int]:
    idx = tw.index[tw["ret"] <= threshold].to_series()
    return dict(zip(tw["date"][idx.index], (idx.diff() > WAVE_GAP).cumsum()))


def load_retail() -> dict[str, pd.DataFrame]:
    t = pd.read_csv(REPO / "集保分散" / "tdcc_summary.csv", dtype={"Ticker": str, "Date": str}, encoding="utf-8-sig")
    t["week"] = pd.to_datetime(t["Date"], format="%Y%m%d", errors="coerce")
    t = t.dropna(subset=["week"]).sort_values(["Ticker", "week"])
    t["retail4w"] = pd.to_numeric(t["Retail_Pct"], errors="coerce").groupby(t["Ticker"]).diff(4)
    t["avail"] = t["week"] + pd.Timedelta(days=3)
    return {k: g[["avail", "retail4w"]] for k, g in t.groupby("Ticker")}


def revenue_growing(tk: str) -> pd.DataFrame | None:
    p = REPO / "月營收" / f"revenue_{tk}.csv"
    if not p.exists():
        return None
    r = pd.read_csv(p, encoding="utf-8-sig")
    y = pd.to_numeric(r["YoY_pct_change"], errors="coerce")
    known = pd.to_datetime(r["Date"].astype(str) + "-01", errors="coerce") + pd.DateOffset(months=1, days=10)
    return pd.DataFrame({"avail": known, "grow3": (y > 0).rolling(3).sum().eq(3)}).dropna(subset=["avail"]).sort_values("avail")


def build(days: set[str], next_day: dict[str, str]) -> pd.DataFrame:
    """每個 (D, 股票) 一列:條件只用 D 日以前的資料;報酬從次一市場交易日起算。"""
    actions = load_action_calendar(str(REPO / "ml" / "data" / "ex_dividend_calendar.csv"),
                                   str(REPO / "ml" / "data" / "corporate_action_price_factors.csv"))
    has_action, retail, rows = set(actions["stock_id"].astype(str)), load_retail(), []
    for p in sorted((REPO / "日K資料").glob("*.csv")):
        tk = p.stem
        if not (len(tk) == 4 and tk.isdigit() and tk[0] != "0"):
            continue
        k = pd.read_csv(p, usecols=["Date", "Open", "Close", "Volume"])
        k["Date"] = k["Date"].astype(str).str[:10]
        if len(k) < 62:
            continue
        mult = backward_adjustment_multiplier(k["Date"], tk, actions).to_numpy(float) if tk in has_action else 1.0
        c = pd.Series(pd.to_numeric(k["Close"], errors="coerce").to_numpy(float) * mult)
        o = pd.Series(pd.to_numeric(k["Open"], errors="coerce").to_numpy(float) * mult)
        hi60, hi250 = c.rolling(60).max(), c.rolling(250).max()
        f = pd.DataFrame({"d": k["Date"], "tk": tk, "liq": pd.to_numeric(k["Volume"], errors="coerce").rolling(20).mean() >= LIQ,
                          "has60": c.rolling(60).count().eq(60), "S1": (c >= 0.90 * hi60) & (c > c.rolling(60).mean()),
                          "S2": hi250.notna() & (hi60 >= hi250) & (c <= 0.60 * hi250),
                          "entry_d": k["Date"].shift(-1), "entry_ret": c.shift(-1) / c - 1, "lag1": c / c.shift(1) - 1})
        for h in HOLDS:
            f[f"r{h}"] = (c.shift(-(1 + h)) / c.shift(-1) - 1) * 100
        f["ro10"] = (c.shift(-(1 + HOLD)) / o.shift(-1) - 1) * 100
        f = f[f["d"].isin(days) & f["liq"] & f["has60"]]
        f = f[f["entry_d"].eq(f["d"].map(next_day)) & (f["entry_ret"] < LIMIT_UP)].copy()
        if f.empty:
            continue
        f["dt"] = pd.to_datetime(f["d"])
        for col, src in (("retail4w", retail.get(tk)), ("grow3", revenue_growing(tk))):
            if src is None or src.empty:
                f[col] = np.nan
                continue
            kw = {"tolerance": pd.Timedelta(days=21)} if col == "retail4w" else {"tolerance": pd.Timedelta(days=62)}
            f = pd.merge_asof(f.sort_values("dt"), src, left_on="dt", right_on="avail", direction="backward", **kw).drop(columns="avail")
        rows.append(f)
    d = pd.concat(rows, ignore_index=True)
    d["S3"] = d["retail4w"] <= -1.0
    d["grow3"] = d["grow3"].fillna(False).astype(bool)
    d["S1&S3"], d["S2&S3"], d["S1&營收"] = d["S1"] & d["S3"], d["S2"] & d["S3"], d["S1"] & d["grow3"]
    return d


def excess(d: pd.DataFrame, g: str, col: str) -> pd.DataFrame:
    """每個事件日一列:籃子平均 − 流動池平均、檔數、左尾。"""
    x = d[d[col].notna()]
    pool, b = x.groupby("d")[col], x[x[g]].groupby("d")[col]
    out = pd.DataFrame({"basket": b.mean(), "n": b.size(), "pool": pool.mean(),
                        "tail": b.apply(lambda s: (s <= TAIL).mean() * 100), "pool_tail": pool.apply(lambda s: (s <= TAIL).mean() * 100)})
    out = out[out["n"] >= MIN_BASKET]
    out["ex"] = out["basket"] - out["pool"]
    return out


def by_wave(e: pd.DataFrame, w: dict[str, int]) -> pd.DataFrame:
    e = e.assign(wave=e.index.map(w), first=e.index)
    return e.groupby("wave").agg(ex=("ex", "mean"), pool=("pool", "mean"), basket=("basket", "mean"), tail=("tail", "mean"),
                                 pool_tail=("pool_tail", "mean"), days=("ex", "size"), n=("n", "mean"), first=("first", "min"))


def flip_p(x: np.ndarray, rng: np.random.Generator, n: int = 20000) -> float:
    s = rng.choice([-1.0, 1.0], size=(n, len(x)))
    return float(((s * np.abs(x)).mean(axis=1) >= x.mean() - 1e-12).mean())


def judge(v: pd.DataFrame, p_holm: float) -> dict:
    x, yr = v["ex"].to_numpy(), v["first"].str[:4].astype(int)
    seg = {"2020-2023": v["ex"][yr <= 2023], "2024-2025": v["ex"][yr.between(2024, 2025)], "2026": v["ex"][yr >= 2026]}
    loo = min((x.sum() - i) / (len(x) - 1) for i in x) if len(x) > 1 else float("nan")
    checks = {"1 平均": x.mean() >= NEED_MEAN, "2 正波比例": (x > 0).mean() >= NEED_POS,
              "3 三段皆正": all(len(s) and s.mean() > 0 for s in seg.values()), "4 去一波": loo >= NEED_LOO,
              "5 左尾": v["tail"].mean() <= v["pool_tail"].mean() + TAIL_EXTRA, "6 檢定": p_holm <= NEED_P}
    return {"waves": len(x), "mean": x.mean(), "median": float(np.median(x)), "pos": (x > 0).mean(), "loo_min": loo,
            "segments": {k: (float(s.mean()) if len(s) else None) for k, s in seg.items()}, "tail": v["tail"].mean(),
            "pool_tail": v["pool_tail"].mean(), "p_holm": p_holm, "checks": {k: bool(c) for k, c in checks.items()},
            "verdict": "樣本不足" if len(x) < MIN_WAVES else ("PASS" if all(checks.values()) else "FAIL")}


def require_registration() -> str:
    git = lambda *a: subprocess.run(["git", *a], cwd=REPO, capture_output=True, text=True, encoding="utf-8").stdout.strip()  # noqa: E731
    head = git("log", "-1", "--format=%h %cI", "--", DOC)
    if not head:
        raise SystemExit("登記文件尚未提交,拒絕計算報酬")
    return head


def run() -> None:
    reg, tw = require_registration(), market()
    nxt = dict(zip(tw["date"], tw["date"].shift(-1)))
    w3, w4 = waves(tw, CRASH), waves(tw, -0.04)
    pos = {x: i for i, x in enumerate(tw["date"])}
    crash_pos = np.array([pos[x] for x in w3])
    normal = [x for x, i in pos.items() if x >= "2020-06-01" and i % 5 == 0 and np.abs(crash_pos - i).min() > 10]
    d = build(set(w3) | set(normal), nxt)
    c, n, rng = d[d["d"].isin(w3)], d[d["d"].isin(normal)], np.random.default_rng(49)
    res: dict = {"registered": reg, "events": len(w3), "waves": len(set(w3.values())), "normal_days": len(normal)}
    vs = {g: by_wave(excess(c, g, f"r{HOLD}"), w3) for g in GROUPS}
    raw = {g: flip_p(v["ex"].to_numpy(), rng) for g, v in vs.items()}
    prev, holm = 0.0, {}
    for i, g in enumerate(sorted(raw, key=raw.get)):
        prev = holm[g] = max(prev, min(1.0, raw[g] * (len(raw) - i)))
    res["primary"] = {g: judge(v, holm[g]) | {"waves_table": v.round(2).reset_index(drop=True).to_dict("records")} for g, v in vs.items()}
    desc: dict = {}
    for g in [*GROUPS, "S1&S3", "S2&S3", "S1&營收"]:
        t = {}
        for h in HOLDS:
            v, e = by_wave(excess(c, g, f"r{h}"), w3), excess(n, g, f"r{h}")
            t[f"{h}根"] = {"急跌": v["ex"].mean(), "正波": (v["ex"] > 0).mean(), "波數": len(v), "平常日": e["ex"].mean(), "平常日數": len(e)}
        t["-4%門檻"] = by_wave(excess(c[c["d"].isin(w4)], g, "r10"), w4)["ex"].agg(["mean", "size"]).to_dict()
        t["開盤進場"] = by_wave(excess(c, g, "ro10"), w3)["ex"].mean()
        t["去掉2026-11波"] = by_wave(excess(c[c["d"] < "2026-11-01"], g, "r10"), w3)["ex"].mean()
        b = c[c[g] & c["r10"].notna()]
        px = b["r10"] - b["d"].map(c.groupby("d")["r10"].mean())
        wt = 1 / b.groupby("d")["r10"].transform("size")
        t["隨便挑一檔"] = {"贏過池平均": float((wt * (px > 0)).sum() / wt.sum()), "超額>=10pp": float((wt * (px >= 10)).sum() / wt.sum()),
                      "超額中位": float(px.median()), "超額<=-10pp": float((wt * (px <= -10)).sum() / wt.sum()), "股票日": len(b)}
        desc[g] = t
    res["descriptive"] = desc
    res["pool_absolute"] = {f"{h}根": {"急跌後(波平均)": by_wave(excess(c.assign(all=True), "all", f"r{h}"), w3)["pool"].agg(["mean", "median"]).to_dict(),
                                      "急跌後上漲波比例": float((by_wave(excess(c.assign(all=True), "all", f"r{h}"), w3)["pool"] > 0).mean()),
                                      "平常日": excess(n.assign(all=True), "all", f"r{h}")["pool"].agg(["mean", "median"]).to_dict()} for h in HOLDS}
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
    d.to_pickle(REPO / "ml" / "reports" / "cache" / "bt_crash_day_strength.pkl")
    for g, r in res["primary"].items():
        print(g, GROUPS[g], r["verdict"], {k: (round(v, 2) if isinstance(v, float) else v) for k, v in r.items() if k not in ("waves_table", "verdict")})
        print(pd.DataFrame(r["waves_table"]).to_string(index=False))
    print(json.dumps({"descriptive": desc, "pool": res["pool_absolute"]}, ensure_ascii=False, indent=0, default=lambda o: round(float(o), 3)))


def cases() -> None:
    require_registration()
    tw = market()
    actions = load_action_calendar(str(REPO / "ml" / "data" / "ex_dividend_calendar.csv"), str(REPO / "ml" / "data" / "corporate_action_price_factors.csv"))
    px, liq = {}, {}
    for p in sorted((REPO / "日K資料").glob("*.csv")):
        if len(p.stem) == 4 and p.stem.isdigit() and p.stem[0] != "0":
            k = pd.read_csv(p, usecols=["Date", "Close", "Volume"])
            k["Date"] = k["Date"].astype(str).str[:10]
            m = backward_adjustment_multiplier(k["Date"], p.stem, actions).to_numpy(float)
            s = pd.Series(k["Close"].to_numpy(float) * m, index=k["Date"])
            v = pd.Series(k["Volume"].to_numpy(float), index=k["Date"]).rolling(20).mean()
            px[p.stem], liq[p.stem] = s[s.index >= "2026-06-01"], v[v.index >= "2026-06-01"]
    P, L, days, idx, rows = pd.DataFrame(px), pd.DataFrame(liq) >= LIQ, list(tw["date"]), tw.set_index("date")["close"], []
    for tk, name, start, cost, end in CASES:
        i = days.index(start)
        row = {"股票": name, "進場": start, "成本": cost, "出場": end or "不明"}
        for label, stop in [(f"{h}根", days[i + h] if i + h < len(days) else None) for h in (10, 20, 60)] + [("實際", end), ("至12/11", days[-1])]:
            if stop is None:
                continue
            r = (P.loc[stop] / P.loc[start] - 1) * 100
            r = r[L.loc[start].fillna(False) | (r.index == tk)].dropna()
            row[label] = {"該股": round(r[tk], 1), "池中位": round(r.median(), 1), "百分位": round((r < r[tk]).mean() * 100), "加權": round((idx[stop] / idx[start] - 1) * 100, 1)}
        rows.append(row)
        print(json.dumps(row, ensure_ascii=False, default=float))
    q = pd.DataFrame([{"n": r["股票"], "amt": AMOUNTS.get(r["股票"]), "r": r["10根"]["該股"], "pool": r["10根"]["池中位"]} for r in rows]).dropna()
    wavg = lambda x, c="r": float(np.average(x[c], weights=x["amt"]))  # noqa: E731
    summary = {"筆數": len(q), "10根等權": float(q["r"].mean()), "10根金額加權": wavg(q), "流動池金額加權": wavg(q, "pool"),
               "拿掉台表科第一次": wavg(q[q["n"] != "台表科(第一次)"]), "兩次台表科都拿掉": wavg(q[~q["n"].str.contains("台表科")])}
    print(json.dumps(summary, ensure_ascii=False))
    doc = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    OUT.write_text(json.dumps(doc | {"cases": rows, "cases_weighted": summary}, ensure_ascii=False, indent=1, default=float), encoding="utf-8")


def selftest() -> None:
    tw = market()
    w = waves(tw, CRASH)
    assert (len(w), len(set(w.values()))) == (42, 20), (len(w), len(set(w.values())))
    toy = pd.DataFrame({"d": ["a"] * 6 + ["b"] * 6, "G": [True] * 3 + [False] * 3 + [True] * 2 + [False] * 4, "r10": [3, 3, 3, 0, 0, 0] + [9] * 6})
    e = excess(toy, "G", "r10")
    assert list(e.index) == ["a"] and abs(e["ex"].iloc[0] - 1.5) < 1e-9
    rng = np.random.default_rng(1)
    assert flip_p(np.full(12, 2.0), rng) < 0.01 and flip_p(np.array([1.0, -1.0] * 6), rng) > 0.3
    good = pd.DataFrame({"ex": [2.0] * 12, "tail": 1.0, "pool_tail": 1.0, "first": ["2021-01-01"] * 4 + ["2024-01-01"] * 4 + ["2026-01-01"] * 4})
    assert judge(good, 0.01)["verdict"] == "PASS" and judge(good.assign(ex=1.0), 0.01)["verdict"] == "FAIL" and judge(good.head(7), 0.01)["verdict"] == "樣本不足"
    print("selftest 通過(未計算任何真實報酬)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["selftest", "run", "cases"])
    {"selftest": selftest, "run": run, "cases": cases}[ap.parse_args().stage]()
