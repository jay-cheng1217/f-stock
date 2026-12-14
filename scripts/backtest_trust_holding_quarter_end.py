# -*- coding: utf-8 -*-
"""回測票 #51 BT-trust-holding-quarter-end:季末前買「投信持股占股本最高」的股票,有沒有作帳行情?(唯讀研究)

登記文件:docs/RESEARCH_trust_holding_quarter_end_20261214.md(判準寫死,文件或本檔未提交時拒絕算報酬)。
用法:python -X utf8 scripts/backtest_trust_holding_quarter_end.py selftest|pool|run
  pool = 只看名單與檔數、凍結 2026Q4 名單,不計算任何報酬。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from ml.corporate_actions import backward_adjustment_multiplier, load_action_calendar  # noqa: E402
from scripts.taiwan_trading_calendar import is_taiwan_trading_day  # noqa: E402

DOC = "docs/RESEARCH_trust_holding_quarter_end_20261214.md"
SELF = "scripts/backtest_trust_holding_quarter_end.py"
OUT = REPO / "ml" / "reports" / "bt_trust_holding_quarter_end.json"
FORWARD = REPO / "ml" / "reports" / "bt_trust_holding_quarter_end_2026Q4_picks.csv"
CACHE = REPO / "ml" / "reports" / "cache" / "trust_holding_panel.pkl"
ENTRY, ROBUST = 12, (15, 9)             # 進場=季末最後交易日往前第 12 個交易日收盤;訊號=再前一日
CONTROLS = (18, 34)                     # 季中對照窗的出場日=季末往前第 18、34 日,窗長相同
TOP, MIN_VOL, MIN_BARS, MAX_PCT, LIMIT_UP = 0.10, 500_000, 250, 40.0, 0.095
FIRST_Q, LAST_Q = "2021Q1", "2026Q3"
TAIL = -10.0


def holding(net: pd.DataFrame) -> pd.DataFrame:
    """累計買超 − 到當日為止的最低累計(持股不可能為負 → 下限估計);只用當日以前的資料。"""
    cum = net.fillna(0).cumsum()
    return cum - cum.cummin().clip(upper=0)


def rescale_shares(net: pd.DataFrame, factors: pd.DataFrame) -> pd.DataFrame:
    """面額變更與減資前的股數換成最新股數口徑(價格乘 f → 股數除 f)。"""
    net = net.copy()
    for r in factors.itertuples():
        if r.stock_id in net.columns:
            net.loc[net.index < r.date, r.stock_id] /= r.price_factor
    return net


def build(use_cache: bool = True) -> dict:
    if use_cache and CACHE.exists():
        return pd.read_pickle(CACHE)
    tr = pd.read_csv(REPO / "大盤指數" / "index_TWII_total_return.csv", encoding="utf-8-sig")
    days = pd.Index(sorted(tr["Date"].astype(str).str[:10].unique()))
    days = days[days >= "2020-01-01"]
    actions = load_action_calendar(str(REPO / "ml" / "data" / "ex_dividend_calendar.csv"),
                                   str(REPO / "ml" / "data" / "corporate_action_price_factors.csv"))
    has_action = set(actions["stock_id"].astype(str))
    px, net, vol, bars = {}, {}, {}, {}
    for p in sorted((REPO / "日K資料").glob("*.csv")):
        tk = p.stem
        if not (len(tk) == 4 and tk.isdigit() and tk[0] != "0"):
            continue
        k = pd.read_csv(p, encoding="utf-8-sig", usecols=lambda c: c in ("Date", "Close", "Volume", "Trust_BuySell"))
        if len(k) < MIN_BARS or "Trust_BuySell" not in k:
            continue
        k["Date"] = k["Date"].astype(str).str[:10]
        k = k.drop_duplicates("Date", keep="last").reset_index(drop=True)
        close = pd.to_numeric(k["Close"], errors="coerce")
        mult = backward_adjustment_multiplier(k["Date"], tk, actions).to_numpy(float) if tk in has_action else 1.0
        idx = k["Date"].to_numpy()
        px[tk] = pd.Series(close.to_numpy(float) * mult, idx)
        net[tk] = pd.Series(pd.to_numeric(k["Trust_BuySell"], errors="coerce").to_numpy(float), idx)
        vol[tk] = pd.Series(pd.to_numeric(k["Volume"], errors="coerce").rolling(20).mean().to_numpy(float), idx)
        bars[tk] = pd.Series(np.arange(1, len(k) + 1, dtype=float), idx)
    frames = {n: pd.DataFrame(v).reindex(days) for n, v in (("px", px), ("net", net), ("vol", vol), ("bars", bars))}
    frames["px"] = frames["px"].ffill()          # 停牌日沿用前價
    factors = pd.read_csv(REPO / "ml" / "data" / "corporate_action_price_factors.csv", dtype={"stock_id": str}, encoding="utf-8-sig")
    factors = factors[factors["event_type"].isin(["par_value_change", "capital_reduction"]) & (factors["date"] >= "2020-01-01")]
    shares = {}
    for f in sorted((REPO / "外資持股").glob("2*.csv")):
        d = pd.read_csv(f, dtype={"Ticker": str}, usecols=["Ticker", "Issued_Shares"], encoding="utf-8-sig").drop_duplicates("Ticker")
        shares[f"{f.stem[:4]}-{f.stem[4:6]}-{f.stem[6:8]}"] = d.set_index("Ticker")["Issued_Shares"]
    issued = pd.DataFrame(shares).T.reindex(index=days, columns=frames["px"].columns).ffill(limit=10)
    # 發行股數也換到最新口徑,才能和換算後的持股相除
    frames["pct"] = holding(rescale_shares(frames["net"], factors)) / rescale_shares(issued, factors) * 100
    frames["days"] = days
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    pd.to_pickle(frames, CACHE)
    return frames


def quarter_ends(days: pd.Index) -> dict[str, int]:
    """{季: 季末最後交易日的位置};只收已完整結束的季。"""
    q = pd.PeriodIndex(pd.to_datetime(days), freq="Q").astype(str)
    last = {x: int(np.flatnonzero(q == x)[-1]) for x in sorted(set(q))}
    return {x: i for x, i in last.items() if FIRST_Q <= x <= LAST_Q}


def pick(f: dict, sig: int) -> pd.DataFrame:
    """訊號日的流動池與分組;top=投信持股占股本比最高的 10%。"""
    d = pd.DataFrame({"pct": f["pct"].iloc[sig], "vol": f["vol"].iloc[sig], "bars": f["bars"].iloc[sig],
                      "net20": f["net"].iloc[max(0, sig - 19):sig + 1].sum()})
    d = d[(d["vol"] >= MIN_VOL) & (d["bars"] >= MIN_BARS) & d["pct"].notna() & (d["pct"] <= MAX_PCT)].copy()
    n = int(round(len(d) * TOP))
    d["tk"] = d.index
    d = d.sort_values(["pct", "tk"], ascending=[False, True])
    d["top"] = np.arange(len(d)) < n
    return d


def window(f: dict, entry: int, exit_: int) -> pd.DataFrame:
    """訊號=entry−1、entry 收盤買、exit_ 收盤賣;進場日漲停鎖死者兩邊都剔除。"""
    d = pick(f, entry - 1)
    px = f["px"][d.index]
    up = px.iloc[entry] / px.iloc[entry - 1] - 1
    d["ret"] = (px.iloc[exit_] / px.iloc[entry] - 1) * 100
    return d[(up < LIMIT_UP) & d["ret"].notna()]


def excess(d: pd.DataFrame, mask: pd.Series | None = None) -> float:
    g = d["ret"][d["top"] if mask is None else mask]
    return float(g.mean() - d["ret"].mean()) if len(g) else float("nan")


def tstat(x: np.ndarray) -> float:
    x = np.asarray(x, float)
    return float(x.mean() / (x.std(ddof=1) / np.sqrt(len(x))))


def judge(qe: np.ndarray, mid: np.ndarray, robust: list[float], tail_top: float, tail_pool: float) -> dict[str, tuple[float, bool]]:
    n, diff = len(qe), qe - mid
    return {
        "1 平均超額≥+0.60pp": (float(qe.mean()), bool(qe.mean() >= 0.60)),
        "2 t≥1.70": (tstat(qe), bool(tstat(qe) >= 1.70)),
        f"3 為正的季數≥{int(np.ceil(n * 0.65))}/{n}": (int((qe > 0).sum()), bool((qe > 0).sum() >= np.ceil(n * 0.65))),
        "4 季末−季中≥+0.30pp 且過半季為正": (float(diff.mean()), bool(diff.mean() >= 0.30 and (diff > 0).mean() > 0.5)),
        "5 提早與延後 3 天進場都為正": (float(min(robust)), bool(min(robust) > 0)),
        "6 跌≥10%比例−同池≤+1.0pp": (tail_top - tail_pool, bool(tail_top - tail_pool <= 1.0)),
    }


def require_registration() -> str:
    for path in (DOC, SELF):
        if subprocess.run(["git", "status", "--porcelain", "--", path], cwd=REPO, capture_output=True, text=True).stdout.strip():
            raise SystemExit(f"{path} 尚未提交或有未提交修改,拒絕計算報酬")
    sha = subprocess.run(["git", "log", "-1", "--format=%h %cI", "--", DOC], cwd=REPO, capture_output=True, text=True).stdout.strip()
    if not sha:
        raise SystemExit("登記文件沒有提交紀錄")
    return sha


def stage_pool() -> None:
    f = build(use_cache=False)
    for q, d in quarter_ends(f["days"]).items():
        p = pick(f, d - ENTRY - 1)
        t = p[p["top"]]
        print(q, "季末", f["days"][d], "訊號", f["days"][d - ENTRY - 1], "池", len(p), "入選", len(t),
              f"持股門檻 {t['pct'].min():.2f}% 中位 {t['pct'].median():.2f}% 投信近20日仍買超 {(t['net20'] > 0).mean():.0%}")
    end = pd.Timestamp("2026-12-31")
    later = [x for x in pd.date_range("2026-12-12", end) if is_taiwan_trading_day(x.date())]
    print("2026Q4:12/11 之後到年底的交易日", len(later), later[0].date(), later[-1].date())
    if len(later) != ENTRY + 1:
        raise SystemExit("2026Q4 的窗口和登記不一致")
    sig = int(np.flatnonzero(f["days"] == "2026-12-11")[0])
    p = pick(f, sig)
    p.assign(signal_date="2026-12-11", entry_date="2026-12-14", exit_date="2026-12-31")[
        ["signal_date", "entry_date", "exit_date", "tk", "pct", "net20", "vol", "top"]].round(4).to_csv(FORWARD, index=False, encoding="utf-8-sig")
    print("2026Q4 池", len(p), "入選", int(p["top"].sum()), "門檻", round(float(p.loc[p["top"], "pct"].min()), 2),
          {t: round(float(p.loc[t, "pct"]), 2) for t in ("3105", "6278") if t in p.index}, "→", FORWARD.name)


def stage_run() -> None:
    sha = require_registration()
    f = build(use_cache=False)
    rows, pooled = [], []
    for q, d in quarter_ends(f["days"]).items():
        w = window(f, d - ENTRY, d)
        pooled.append(w.assign(q=q))
        after = f["px"].iloc[min(d + 10, len(f["days"]) - 1)] / f["px"].iloc[d] * 100 - 100
        full_after = d + 10 < len(f["days"])
        top = w.index[w["top"]]
        rows.append({
            "q": q, "pool": len(w), "n": int(w["top"].sum()), "top_ret": float(w["ret"][w["top"]].mean()), "pool_ret": float(w["ret"].mean()),
            "qe": excess(w), "mid": float(np.mean([excess(window(f, d - c - ENTRY, d - c)) for c in CONTROLS])),
            **{f"entry{e}": excess(window(f, d - e, d)) for e in ROBUST},
            "buying": excess(w, w["top"] & (w["net20"] > 0)), "selling": excess(w, w["top"] & (w["net20"] <= 0)),
            "top20": excess(w, pd.Series(np.arange(len(w)) < 20, w.index)),
            "after10": float(after[top].mean() - after[w.index].mean()) if full_after else None,
        })
    t, a = pd.DataFrame(rows), pd.concat(pooled)
    tail = lambda x: float((x <= TAIL).mean() * 100)  # noqa: E731
    g = a[a["top"]]
    verdict = judge(t["qe"].to_numpy(), t["mid"].to_numpy(), [float(t[f"entry{e}"].mean()) for e in ROBUST], tail(g["ret"]), tail(a["ret"]))
    med = a.groupby("q")["ret"].transform("median")
    desc = {"贏同池中位的比例": float((g["ret"] > med[a["top"]].to_numpy()).mean() * 100) if len(g) else None,
            "入選股中位報酬": float(g["ret"].median()), "同池中位報酬": float(a["ret"].median()),
            "跌≥10%": [tail(g["ret"]), tail(a["ret"])], "只看年底(Q4)": t[t["q"].str.endswith("Q4")]["qe"].round(2).tolist(),
            "季末後10日超額": float(pd.to_numeric(t["after10"]).mean()), "投信仍在買": float(t["buying"].mean()), "投信已在賣": float(t["selling"].mean()),
            "持股最高20檔": float(t["top20"].mean()), "季末超額標準誤": float(t["qe"].std(ddof=1) / np.sqrt(len(t)))}
    result = {"registration": sha, "verdict": "PASS" if all(v[1] for v in verdict.values()) else "FAIL",
              "criteria": {k: {"value": v[0], "pass": v[1]} for k, v in verdict.items()}, "descriptive": desc, "quarters": rows}
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(t.round(2).to_string())
    print(json.dumps({k: result[k] for k in ("registration", "verdict", "criteria", "descriptive")}, ensure_ascii=False, indent=1))


def stage_selftest() -> None:
    n = pd.DataFrame({"A": [5.0, -8.0, 3.0, 4.0], "B": [1.0, 1.0, np.nan, -1.0]}, index=["d1", "d2", "d3", "d4"])
    h = holding(n)
    assert h["A"].tolist() == [5, 0, 3, 7] and h["B"].tolist() == [1, 2, 2, 1]
    assert holding(n.iloc[:2])["A"].tolist() == h["A"].tolist()[:2], "加入未來資料不可改變過去的估計"
    r = rescale_shares(n, pd.DataFrame({"stock_id": ["A"], "date": ["d3"], "price_factor": [0.5]}))
    assert r["A"].tolist() == [10, -16, 3, 4]
    days = pd.Index(pd.bdate_range("2020-12-01", "2026-12-14").strftime("%Y-%m-%d"))
    qe = quarter_ends(days)
    assert len(qe) == 23 and days[qe["2021Q1"]] == "2021-03-31" and days[qe["2026Q3"]] == "2026-09-30"
    rng, cols = np.random.default_rng(0), [f"{1000 + i}" for i in range(100)]
    d = pd.Index(pd.bdate_range("2020-01-01", periods=400).strftime("%Y-%m-%d"))
    base = pd.DataFrame(100.0, d, cols)
    f = {"px": base.copy(), "net": base * 0 + 1, "vol": base * 0 + 1e6, "bars": pd.DataFrame(np.arange(1, 401)[:, None].repeat(100, 1), d, cols).astype(float),
         "pct": pd.DataFrame(np.tile(np.arange(100) / 10, (400, 1)), d, cols), "days": d}
    f["px"].iloc[350:, 90:] = 110.0             # 前 10 名在窗內漲 10%
    w = window(f, 340, 360)
    assert w["top"].sum() == 10 and abs(excess(w) - 9.0) < 1e-9
    f["px"].iloc[340:, 99] = 112.0              # 進場日漲 12% → 剔除
    assert "1099" not in window(f, 340, 360).index
    f["pct"].iloc[:, 95] = 55.0                 # 超過上限視為資料錯誤
    assert "1095" not in pick(f, 339).index
    good = judge(np.full(23, 1.0) + rng.normal(0, .1, 23), np.zeros(23), [.5, .5], 5.0, 5.0)
    bad = judge(rng.normal(0, 1, 23) - 1, np.zeros(23), [.5, -.1], 9.0, 5.0)
    assert all(v[1] for v in good.values()) and not any(v[1] for v in bad.values())
    print("selftest 通過(未計算任何真實報酬)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("stage", choices=["selftest", "pool", "run"])
    {"selftest": stage_selftest, "pool": stage_pool, "run": stage_run}[ap.parse_args().stage]()
