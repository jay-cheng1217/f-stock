# -*- coding: utf-8 -*-
"""回測票 #50 BT-conservative-rere:淺洗盤+散戶退場+分批停利+集保轉弱出場,合起來能不能保守地賺錢?(唯讀研究)

登記文件:docs/RESEARCH_conservative_rere_20261214.md(判準寫死,文件未提交時拒絕算報酬)。
用法:python -X utf8 scripts/backtest_conservative_rere.py selftest|run|posthoc(posthoc=看到結果後才做的說明,不影響判決)
"""
from __future__ import annotations

import argparse
import ast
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

DOC = "docs/RESEARCH_conservative_rere_20261214.md"
OUT = REPO / "ml" / "reports" / "bt_conservative_rere.json"
CACHE = REPO / "ml" / "reports" / "cache" / "bt_conservative_rere.pkl"
COLS = ["Date", "Close", "Volume", "VOL_MA_20", "MA_20", "MA_60"]
HOLD, STOP, SLEEVES, TOP_N = 60, 0.40, 15, 3
LADDER, TRAIL, TRAIL_FROM = ((1.23, 0.25), (1.32, 0.30)), 0.15, 1.23
WASH_LO, WASH_HI, LIMIT_UP = 0.05, 0.08, 0.095
TDCC_PP, TDCC_GAP, RETAIL_TOL = 1.0, 14, 21
BUY_FEE, SELL_FEE = 0.001425, 0.001425 + 0.003
START, UNSEEN = "2020-05-01", "2026-07-17"
# 名稱: (洗盤上限, 每週檔數 None=全部, 分批停利, 集保出場)
ARMS = {"A 現行代表": (None, None, False, False), "S1 淺洗盤": (WASH_HI, None, False, False),
        "S2 +散戶退場": (WASH_HI, TOP_N, False, False), "S3 +分批停利": (WASH_HI, TOP_N, True, False),
        "C 保守版": (WASH_HI, TOP_N, True, True), "C 拿掉淺洗盤": (None, TOP_N, True, True),
        "C 拿掉散戶排序": (WASH_HI, None, True, True), "C 拿掉分批停利": (WASH_HI, TOP_N, False, True)}


def simulate(px: np.ndarray, stop_level: float, weak: np.ndarray, ladder: bool, tdcc: bool, full: bool) -> tuple[np.ndarray, int, str]:
    """px[0]=進場收盤、之後每日收盤;weak[i]=第 i 日得知集保轉弱。回傳(每 1 元投入的淨值路徑, 出場日索引, 原因)。"""
    entry, unit = px[0], 1 / (1 + BUY_FEE)
    remaining, cash, peak, armed, done = 1.0, 0.0, entry, False, set()
    value, end, why = np.empty(len(px)), len(px) - 1, "未平倉"
    value[0] = unit
    for i in range(1, len(px)):
        p, rel = px[i], px[i] / entry
        if remaining > 0:
            peak = max(peak, p)
            sell, reason = 0.0, ""
            if p < stop_level:
                sell, reason = remaining, "停損"
            else:
                if ladder:
                    for k, (mult, frac) in enumerate(LADDER):
                        if k not in done and rel >= mult:
                            sell += frac
                            done.add(k)
                    armed = armed or rel >= TRAIL_FROM
                    if armed and p < peak * (1 - TRAIL):
                        sell, reason = remaining, "移動停利"
                if not reason and tdcc and weak[i]:
                    sell, reason = remaining, "集保轉弱"
            if not reason and full and i == len(px) - 1:
                sell, reason = remaining, "到期"
            cash += sell * unit * rel * (1 - SELL_FEE)
            remaining = 0.0 if reason else remaining - sell
            if reason:
                end, why = i, reason
        value[i] = cash + remaining * unit * rel
    return value, end, why


def load_tdcc() -> dict[str, pd.DataFrame]:
    t = pd.read_csv(REPO / "集保分散" / "tdcc_summary.csv", dtype={"Ticker": str, "Date": str}, encoding="utf-8-sig")
    t["week"] = pd.to_datetime(t["Date"], format="%Y%m%d", errors="coerce")
    t = t.dropna(subset=["week"]).sort_values(["Ticker", "week"])
    g = t.groupby("Ticker")
    t["retail4w"], dr, dw = g["Retail_Pct"].diff(4), g["Retail_Pct"].diff(), g["Whale_Pct"].diff()
    t["weak"] = (dw <= -TDCC_PP) & (dr >= TDCC_PP) & (g["week"].diff().dt.days <= TDCC_GAP)
    t["avail"] = t["week"] + pd.Timedelta(days=3)
    return {k: x[["avail", "retail4w", "weak"]].reset_index(drop=True) for k, x in t.groupby("Ticker")}


def build() -> tuple[pd.DataFrame, dict, pd.DataFrame]:
    """回傳(候選:每個訊號日×股票, {股票: (還原收盤, 集保轉弱旗標)} 皆對齊大盤日曆, 大盤日曆)。"""
    tr = pd.read_csv(REPO / "大盤指數" / "index_TWII_total_return.csv", encoding="utf-8-sig")
    cal = pd.DataFrame({"date": tr["Date"].astype(str).str[:10], "tr": pd.to_numeric(tr["Close"], errors="coerce")}).dropna().reset_index(drop=True)
    cal["dt"] = pd.to_datetime(cal["date"])
    week = cal["dt"].dt.strftime("%G-%V")
    cal["nth"] = cal.groupby(week).cumcount()
    pos = dict(zip(cal["date"], cal.index))
    actions = load_action_calendar(str(REPO / "ml" / "data" / "ex_dividend_calendar.csv"), str(REPO / "ml" / "data" / "corporate_action_price_factors.csv"))
    has_action, tdcc, rows, series = set(actions["stock_id"].astype(str)), load_tdcc(), [], {}
    for p in sorted((REPO / "日K資料").glob("*.csv")):
        tk = p.stem
        if not (len(tk) == 4 and tk.isdigit() and tk[0] != "0") or tk not in tdcc:
            continue
        k = pd.read_csv(p, usecols=lambda c: c in COLS)
        if len(k) < 150 or not set(COLS) <= set(k.columns):
            continue
        k["Date"] = k["Date"].astype(str).str[:10]
        n = {c: pd.to_numeric(k[c], errors="coerce") for c in COLS[1:]}
        mult = backward_adjustment_multiplier(k["Date"], tk, actions).to_numpy(float) if tk in has_action else 1.0
        av = pd.Series(n["Close"].to_numpy(float) * mult)
        wash = av.rolling(10).max() / av - 1
        nxt, up = k["Date"].shift(-1), av.shift(-1) / av - 1
        mask = (((n["Close"] / n["MA_20"] - 1).abs() <= 0.05) & (n["Volume"] / n["VOL_MA_20"] < 1.2) & (n["Close"] > n["MA_60"])
                & (n["VOL_MA_20"] >= 500_000) & (wash >= WASH_LO) & (k["Date"] >= START) & (up < LIMIT_UP)).fillna(False)
        f = pd.DataFrame({"date": k["Date"][mask], "tk": tk, "wash": wash[mask], "signal_px": av[mask], "entry": nxt[mask]})
        f = f[f["date"].isin(pos) & f["entry"].isin(pos)]
        f["i"], f["e"] = f["date"].map(pos), f["entry"].map(pos)
        f = f[f["e"] == f["i"] + 1]
        if f.empty:
            continue
        f["dt"] = pd.to_datetime(f["date"])
        f = pd.merge_asof(f.sort_values("dt"), tdcc[tk][["avail", "retail4w"]], left_on="dt", right_on="avail", direction="backward",
                          tolerance=pd.Timedelta(days=RETAIL_TOL)).drop(columns=["dt", "avail", "entry"])
        rows.append(f)
        px = pd.Series(av.to_numpy(), index=k["Date"]).groupby(level=0).last().reindex(cal["date"]).ffill().to_numpy(float)
        weak = np.zeros(len(cal), bool)
        hit = np.searchsorted(cal["dt"].to_numpy(), tdcc[tk].loc[tdcc[tk]["weak"], "avail"].to_numpy(), side="left")
        weak[hit[hit < len(cal)]] = True
        series[tk] = (px, weak)
    d = pd.concat(rows, ignore_index=True)
    d["nth"] = d["i"].map(cal["nth"])
    return d, series, cal


def make_trade(r, series: dict, n_days: int, ladder: bool, tdcc: bool) -> dict:
    px, weak = series[r.tk]
    stop, last = r.signal_px * (1 - STOP), min(r.e + HOLD, n_days - 1)
    full = r.e + HOLD <= n_days - 1
    value, end, why = simulate(px[r.e:last + 1], stop, weak[r.e:last + 1], ladder, tdcc, full)
    return {"tk": r.tk, "date": r.date, "i": r.i, "e": r.e, "value": value, "exit": r.e + end, "why": why, "full": full,
            "ret": (value[-1] - 1) * 100, "days": end}


def run_arm(d: pd.DataFrame, series: dict, n_days: int, spec: tuple, nth: int = 0) -> list[dict]:
    wash_hi, top, ladder, tdcc = spec
    x = d[d["nth"] == nth]
    if wash_hi is not None:
        x = x[x["wash"] < wash_hi]
    trades, open_until = [], {}
    for _, g in x.groupby("i", sort=True):
        if top is None:
            trades += [make_trade(r, series, n_days, ladder, tdcc) for r in g.itertuples()]
            continue
        picked = 0
        for r in g[g["retail4w"] < 0].sort_values(["retail4w", "tk"]).itertuples():
            if open_until.get(r.tk, -1) >= r.e:
                continue
            t = make_trade(r, series, n_days, ladder, tdcc)
            open_until[r.tk] = t["exit"] if t["why"] != "未平倉" else n_days
            trades.append(t)
            picked += 1
            if picked == top:
                break
    return trades


def equity(trades: list[dict], n_days: int, weeks: list[int], slots: int | None) -> tuple[np.ndarray, int]:
    """15 份輪流投入;slots=每份固定切幾格(不足留現金),None=該週全部候選平分。"""
    by_week: dict[int, list] = {}
    for t in trades:
        by_week.setdefault(t["i"], []).append(t)
    curve, base = np.ones((SLEEVES, n_days)), np.ones(SLEEVES)
    for w, i in enumerate(weeks):
        s, got = w % SLEEVES, by_week.get(i, [])
        if not got:
            continue
        e = i + 1
        nxt = weeks[w + SLEEVES] + 1 if w + SLEEVES < len(weeks) else n_days
        assert e + HOLD < nxt or nxt == n_days, "同一份資金在上一批結束前被重複使用"
        m = slots or len(got)
        path = np.full(min(HOLD + 1, n_days - e), (m - len(got)) / m)
        for t in got:
            path += t["value"] / m
        curve[s, e:e + len(path)] = base[s] * path
        base[s] *= path[-1]
        curve[s, e + len(path):] = base[s]
    return curve.mean(axis=0), weeks[0] + 1


def curve_stats(v: np.ndarray, dates: pd.Series) -> dict:
    s = pd.Series(v, index=pd.to_datetime(dates.to_numpy()))
    years = (s.index[-1] - s.index[0]).days / 365.25
    cagr, mdd = (s.iloc[-1] / s.iloc[0]) ** (1 / years) - 1, float((s / s.cummax() - 1).min())
    ye = s.groupby(s.index.year).last()
    yearly = (ye / ye.shift(1).fillna(s.iloc[0]) - 1) * 100
    tail = s[s.index >= "2026-08-01"]
    return {"cagr": cagr * 100, "mdd": mdd * 100, "calmar": cagr / abs(mdd) if mdd else float("nan"), "vol": float(s.pct_change().std() * np.sqrt(245) * 100),
            "yearly": {int(y): float(r) for y, r in yearly.items()}, "since_2026_08": float((tail.iloc[-1] / tail.iloc[0] - 1) * 100)}


def trade_stats(trades: list[dict]) -> dict:
    x = np.array([t["ret"] for t in trades if t["full"]])
    return {"n": len(x), "mean": x.mean(), "median": float(np.median(x)), "win": (x > 0).mean() * 100, "loss20": (x <= -20).mean() * 100,
            "gain30": (x >= 30).mean() * 100, "worst1": float(np.percentile(x, 1)), "days": float(np.mean([t["days"] for t in trades if t["full"]]))}


def judge(c: dict, a: dict, ce: dict, me: dict) -> dict:
    y = list(ce["yearly"].values())
    return {"1 勝率>=50%": bool(c["win"] >= 50), "2 中位數>0": bool(c["median"] > 0), "3 大賠比例<=A的2/3": bool(c["loss20"] <= a["loss20"] * 2 / 3),
            "4 年化>=5%且虧損年<=2且最差>=-15%": bool(ce["cagr"] >= 5 and sum(v < 0 for v in y) <= 2 and min(y) >= -15),
            "5 最大跌幅<=大盤2/3": bool(abs(ce["mdd"]) <= abs(me["mdd"]) * 2 / 3), "6 報酬風險比>=大盤": bool(ce["calmar"] >= me["calmar"])}


def require_registration() -> str:
    head = subprocess.run(["git", "log", "-1", "--format=%h %cI", "--", DOC], cwd=REPO, capture_output=True, text=True, encoding="utf-8").stdout.strip()
    if not head:
        raise SystemExit("登記文件尚未提交,拒絕計算報酬")
    return head


def run() -> None:
    reg = require_registration()
    d, series, cal = build()
    n = len(cal)
    weeks = {k: [int(i) for i in cal.index[(cal["nth"] == k) & (cal["date"] >= START)] if i + 1 < n] for k in range(5)}
    res: dict = {"registered": reg, "candidates": len(d), "stocks": len(series), "last": cal["date"].iloc[-1], "arms": {}}
    keep = {}
    for name, spec in ARMS.items():
        tr = run_arm(d, series, n, spec)
        v, s0 = equity(tr, n, weeks[0], spec[1])
        keep[name] = (tr, v)
        res["arms"][name] = {"trade": trade_stats(tr), "curve": curve_stats(v[s0:], cal["date"][s0:])}
    s0 = weeks[0][0] + 1
    m = cal["tr"].to_numpy()[s0:]
    res["market"] = curve_stats(m / m[0], cal["date"][s0:])
    A, C = res["arms"]["A 現行代表"], res["arms"]["C 保守版"]
    res["checks"] = judge(C["trade"], A["trade"], C["curve"], res["market"])
    res["verdict"] = "PASS" if all(res["checks"].values()) else "FAIL"
    ct = keep["C 保守版"][0]
    used = np.zeros(n)
    for t in ct:
        used[t["e"]:t["exit"] + 1] += 1 / (SLEEVES * TOP_N)
    res["exposure_mean"] = float(used[s0:].mean() * 100)
    f = pd.DataFrame([{k: t[k] for k in ("tk", "date", "ret", "why", "days", "full")} for t in ct])
    res["exits"] = {w: {"n": len(g), "mean": g["ret"].mean(), "median": g["ret"].median(), "days": g["days"].mean()} for w, g in f.groupby("why")}
    u = f[f["date"] >= UNSEEN]
    res["unseen_trades"] = {"n": len(u), "mean": u["ret"].mean(), "median": u["ret"].median(), "win": (u["ret"] > 0).mean() * 100, "loss20": (u["ret"] <= -20).mean() * 100}
    res["weekday"] = {}
    for k in range(1, 5):
        tr = run_arm(d, series, n, ARMS["C 保守版"], nth=k)
        v, s = equity(tr, n, weeks[k], TOP_N)
        res["weekday"][f"第{k + 1}個交易日"] = trade_stats(tr) | {q: w for q, w in curve_stats(v[s:], cal["date"][s:]).items() if q in ("cagr", "mdd", "calmar")}
    pool = [t for t in keep["C 拿掉散戶排序"][0] if t["full"]]
    groups = [np.array(list(g)) for g in pd.DataFrame({"i": [t["i"] for t in pool], "r": [t["ret"] for t in pool]}).groupby("i")["r"].apply(list)]
    rng, draws = np.random.default_rng(50), []
    for _ in range(500):
        x = np.concatenate([rng.choice(g, min(TOP_N, len(g)), replace=False) for g in groups])
        draws.append((x.mean(), np.median(x), (x > 0).mean() * 100, (x <= -20).mean() * 100))
    q, c = np.array(draws), C["trade"]
    res["random3"] = {lab: {"隨機中位": float(np.median(q[:, j])), "C": float(c[key]), "C 勝過隨機的比例": float((q[:, j] < c[key]).mean() * 100)}
                      for j, (lab, key) in enumerate((("平均", "mean"), ("中位數", "median"), ("勝率", "win"), ("大賠比例", "loss20")))}
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=float), encoding="utf-8")
    pd.to_pickle({"trades": {k: [{q: w for q, w in t.items() if q != "value"} for t in v[0]] for k, v in keep.items()}, "curves": {k: v[1] for k, v in keep.items()}, "cal": cal}, CACHE)
    print(json.dumps({k: v for k, v in res.items() if k != "arms"}, ensure_ascii=False, indent=0, default=lambda o: round(float(o), 2)))
    print(pd.DataFrame({k: v["trade"] for k, v in res["arms"].items()}).T.astype(float).round(2).to_string())
    print(pd.DataFrame({k: {q: w for q, w in v["curve"].items() if q != "yearly"} | v["curve"]["yearly"] for k, v in (res["arms"] | {"大盤含息": {"curve": res["market"]}}).items()}).T.astype(float).round(2).to_string())


def posthoc() -> None:
    """登記後的說明性分析:五個選股日平均、同曝險大盤、集保出場安慰劑。"""
    require_registration()
    d, series, cal = build()
    n, out = len(cal), {}
    weeks = {k: [int(i) for i in cal.index[(cal["nth"] == k) & (cal["date"] >= START)] if i + 1 < n] for k in range(5)}
    s0 = weeks[0][0] + 1
    dates, runs = cal["date"][s0:], {}
    for name in ("S2 +散戶退場", "S3 +分批停利", "C 保守版"):
        curves, trades = [], []
        for k in range(5):
            tr = run_arm(d, series, n, ARMS[name], nth=k)
            runs[name, k] = tr
            curves.append(equity(tr, n, weeks[k], TOP_N)[0])
            trades += tr
        v = np.mean(curves, axis=0)[s0:]
        out[f"五個選股日平均 {name}"] = {"curve": curve_stats(v, dates), "trade": trade_stats(trades)}
    used = np.zeros(n)
    for t in runs["C 保守版", 0]:
        used[t["e"]:t["exit"] + 1] += 1 / (SLEEVES * TOP_N)
    daily = cal["tr"].pct_change().fillna(0).to_numpy()[s0:]
    daily[0] = 0.0
    for label, w in (("大盤55%+現金45%", used[s0:].mean()), ("大盤50%+現金50%", 0.5)):
        out[label] = {"weight": float(w), "curve": curve_stats(np.cumprod(1 + daily * w), dates)}
    done = [t for t in runs["C 保守版", 0] if t["full"]]
    held = np.array([t["days"] for t in done if t["why"] == "集保轉弱"])
    base, rng, sims = [t for t in runs["S3 +分批停利", 0] if t["full"]], np.random.default_rng(1), []
    sig = {(a.tk, a.i): a.signal_px for a in d.itertuples()}
    for _ in range(200):
        x = []
        for t in base:
            weak = np.zeros(HOLD + 1, bool)
            if rng.random() < len(held) / len(done) * 1.08:      # 1.08:部分會先被其他出場截走,補到相同出場比例
                weak[rng.choice(held)] = True
            x.append((simulate(series[t["tk"]][0][t["e"]:t["e"] + HOLD + 1], sig[t["tk"], t["i"]] * (1 - STOP), weak, True, True, True)[0][-1] - 1) * 100)
        x = np.array(x)
        sims.append((x.mean(), np.median(x), (x > 0).mean() * 100, (x <= -20).mean() * 100))
    out["隨機提早出場(安慰劑中位)"] = dict(zip(("mean", "median", "win", "loss20"), np.median(sims, axis=0).tolist()))
    doc = json.loads(OUT.read_text(encoding="utf-8"))
    OUT.write_text(json.dumps(doc | {"posthoc": out}, ensure_ascii=False, indent=1, default=float), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, default=lambda o: round(float(o), 2)))


def selftest() -> None:
    # 分批停利引擎要和 #19 的 simulate 逐筆相同(扣回成本後)
    src = (REPO / "scripts" / "backtest_rere_scale_out.py").read_text(encoding="utf-8")
    fn = next(x for x in ast.parse(src).body if isinstance(x, ast.FunctionDef) and x.name == "simulate")
    ns: dict = {"np": np, "TRAIL": TRAIL, "TRAIL_FROM": TRAIL_FROM}
    exec("from __future__ import annotations\n" + ast.get_source_segment(src, fn), ns)
    rng, none = np.random.default_rng(0), np.zeros(61, bool)
    for _ in range(3000):
        px = np.concatenate([[100.0], 100 * np.exp(np.cumsum(rng.normal(0.002, 0.04, 60)))])
        for lad in (False, True):
            old, _ = ns["simulate"](px[1:], px[0], 60.0, ladder=LADDER if lad else (), trail=lad, target=None)
            v, _, _ = simulate(px, 60.0, none, lad, False, True)
            assert abs((v[-1] * (1 + BUY_FEE) / (1 - SELL_FEE) - 1) * 100 - old) < 1e-9
    w = none.copy()
    w[5] = True
    flat = np.linspace(100, 110, 61)
    v, end, why = simulate(flat, 60.0, w, True, True, True)
    assert (end, why) == (5, "集保轉弱") and abs(v[-1] - flat[5] / 100 / (1 + BUY_FEE) * (1 - SELL_FEE)) < 1e-12 and np.allclose(v[5:], v[5])
    assert simulate(flat[:30], 60.0, none[:30], True, True, False)[2] == "未平倉"
    # 資金曲線:每週 1 檔、每檔賺 10%、3 格 → 每份 +3.33%
    weeks = list(range(0, 5 * 40, 5))
    one = [{"i": i, "value": np.linspace(1, 1.1, 61)[: max(0, 400 - i - 1)]} for i in weeks[:SLEEVES]]
    eq, s0 = equity(one, 400, weeks[:SLEEVES], 3)
    assert s0 == 1 and abs(eq[-1] - (1 + 0.1 / 3)) < 1e-9
    dt = pd.to_datetime(pd.read_csv(REPO / "大盤指數" / "index_TWII_total_return.csv", encoding="utf-8-sig")["Date"])
    first = np.array([i for i in range(1, len(dt)) if dt[i].isocalendar()[:2] != dt[i - 1].isocalendar()[:2]])
    assert (first[SLEEVES:] - first[:-SLEEVES]).min() > HOLD, "輪替週數不足 60 個交易日"
    good = {"win": 55.0, "median": 1.0, "loss20": 5.0}
    ce = {"cagr": 10.0, "mdd": -10.0, "calmar": 1.0, "yearly": {2021: 5.0, 2022: -5.0}}
    assert all(judge(good, {"loss20": 9.0}, ce, {"mdd": -30.0, "calmar": 0.5}).values())
    assert not all(judge(good | {"win": 49.0}, {"loss20": 9.0}, ce, {"mdd": -30.0, "calmar": 0.5}).values())
    print("selftest 通過(未計算任何真實報酬)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["selftest", "run", "posthoc"])
    {"selftest": selftest, "run": run, "posthoc": posthoc}[ap.parse_args().stage]()
