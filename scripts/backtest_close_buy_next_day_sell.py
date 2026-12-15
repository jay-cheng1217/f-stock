# -*- coding: utf-8 -*-
"""回測票 #53 BT-close-buy-next-day-sell:收盤買、隔天賣(隔日沖)扣成本後有沒有保守版優勢(唯讀研究)

登記文件:docs/RESEARCH_close_buy_next_day_sell_20261215.md(判準寫死;文件未提交或有未提交修改時,run 拒絕算報酬)。
用法:python -X utf8 scripts/backtest_close_buy_next_day_sell.py selftest|count|run [--data-root F:/stock]
  selftest  合成資料檢查,不讀任何真實資料
  count     只數樣本、資料覆蓋與排除筆數,不輸出任何隔夜報酬
  run       需登記文件已提交;算 H1、H2 判決與描述項,寫 ml/reports/bt_close_buy_next_day_sell.json
"""
from __future__ import annotations

import argparse
import io
import json
import os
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

DOC = "docs/RESEARCH_close_buy_next_day_sell_20261215.md"
OUT = REPO / "ml" / "reports" / "bt_close_buy_next_day_sell.json"

# ---- 定義(與登記文件第 2、3 節一致)----
START, LAST_BUY = "2020-04-01", "2026-12-14"      # 買進日 t 的範圍
LIQ, LIMIT_UP, BAD_MOVE = 500_000, 0.095, 10.5    # t−1 為止 20 日均量(股)、t 收盤漲停、資料錯誤門檻(%)
FOREIGN_MIN, TRUST_MIN = 5e7, 2e7                 # t−1 外資買超金額 ≥、投信賣超金額 ≥(元)
MA_WIN = 60
# ---- 判準(與登記文件第 4 節一致)----
COST, COST_LOW, BIG = 0.585, 0.38, 5.0            # 來回成本(%)、手續費 2.8 折(只描述)、大賠/大賺門檻(%)
T_MIN, YEAR_MIN_DAYS, NEED_YEARS = 2.0, 50, 5
H2_MIN_DAYS, H2_MIN_TRADES = 300, 1000
EXIT_A, EXIT_B = "r_open", "r_close"              # A=隔天開盤(判決)、B=隔天收盤(只描述)
RECENT = ("2026-07-17", "2026-11-01", "2026-12-01")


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
    tw["ma60"] = tw["close"].rolling(MA_WIN).mean()
    tw["below"] = tw["close"] < tw["ma60"]
    return tw


def load_flows(root: Path) -> pd.DataFrame:
    """法人買賣超(股)。日期取檔名;同一天同一檔若上市、上櫃都有,留第一筆。"""
    parts = []
    for p in sorted((root / "法人快取").glob("fund_*.csv")):
        x = pd.read_csv(p, dtype={"Ticker": str}, usecols=["Ticker", "Foreign_BuySell", "Trust_BuySell"], encoding="utf-8-sig")
        ymd = p.stem.split("_")[-1]
        x["d"], x["src"] = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}", "tpex" if "tpex" in p.stem else "twse"
        parts.append(x)
    f = pd.concat(parts, ignore_index=True).rename(columns={"Ticker": "tk", "Foreign_BuySell": "F", "Trust_BuySell": "T"})
    f = f[f["tk"].str.len().eq(4)]
    return f.drop_duplicates(["d", "tk"]).reset_index(drop=True)


def read_k(path: Path) -> pd.DataFrame:
    k = pd.read_csv(path, usecols=["Date", "Open", "High", "Close", "Volume"], encoding="utf-8-sig")
    k["Date"] = k["Date"].astype(str).str[:10]
    for c in ("Open", "High", "Close", "Volume"):
        k[c] = pd.to_numeric(k[c], errors="coerce")
    return k.sort_values("Date").reset_index(drop=True)


def ticker_rows(tk: str, k: pd.DataFrame, m: np.ndarray, prev_day: dict, next_day: dict) -> pd.DataFrame:
    """每個買進日 t 一列(流動、前後都是相鄰交易日、兩天都有成交)。
    流動性只用 t−1 以前;漲停檢查用 t 收盤(13:25 看得到鎖漲停);隔夜報酬用原始價格,有價格調整的夜晚另外標記。"""
    K = pd.DataFrame({"d": k["Date"], "o": k["Open"], "h": k["High"], "c": k["Close"], "v": k["Volume"], "m": m})
    K["a"] = K["c"] * K["m"]
    nx, pv = K.shift(-1), K.shift(1)
    vol = K["v"]
    liq = vol.rolling(20).count().shift(1).eq(20) & (vol.rolling(20).mean().shift(1) >= LIQ)
    seq = nx["d"].eq(K["d"].map(next_day)) & pv["d"].eq(K["d"].map(prev_day))
    tradable = (K["v"] > 0) & (K["c"] > 0) & (nx["v"] > 0) & (nx["o"] > 0) & (nx["c"] > 0)
    out = pd.DataFrame({
        "d": K["d"], "dp": pv["d"], "tk": tk, "cp": pv["c"], "c": K["c"],
        "r_open": (nx["o"] / K["c"] - 1) * 100, "r_close": (nx["c"] / K["c"] - 1) * 100, "r_high": (nx["h"] / K["c"] - 1) * 100,
        "limit": (K["a"] / pv["a"] - 1) >= LIMIT_UP,
        "event": ~np.isclose(K["m"].to_numpy(float), nx["m"].to_numpy(float), rtol=1e-9, atol=0.0),
    })
    out["bad"] = (out["r_open"].abs() > BAD_MOVE) | (out["r_close"].abs() > BAD_MOVE)
    return out[K["d"].between(START, LAST_BUY) & liq & seq & tradable]


def panel(root: Path, tw: pd.DataFrame, with_returns: bool) -> tuple[pd.DataFrame, dict, pd.DataFrame]:
    cal = load_action_calendar(str(root / "ml" / "data" / "ex_dividend_calendar.csv"),
                               str(root / "ml" / "data" / "corporate_action_price_factors.csv"))
    table = {k: g for k, g in cal.assign(stock_id=cal["stock_id"].astype(str)).groupby("stock_id")}
    prev_day = dict(zip(tw["date"], tw["date"].shift(1)))
    next_day = dict(zip(tw["date"], tw["date"].shift(-1)))
    rows = []
    for p in sorted((root / "日K資料").glob("*.csv")):
        tk = p.stem
        if not (len(tk) == 4 and tk.isdigit() and tk[0] != "0"):
            continue
        k = read_k(p)
        if len(k) < 22:
            continue
        m = (backward_adjustment_multiplier(k["Date"], tk, table[tk]).to_numpy(float) if tk in table else np.ones(len(k)))
        rows.append(ticker_rows(tk, k, m, prev_day, next_day))
    P = pd.concat(rows, ignore_index=True)
    excl = {"買進日收盤漲停(買不到)": int(P["limit"].sum()),
            "隔天除權息或價格調整": int((P["event"] & ~P["limit"]).sum()),
            f"隔夜或隔天收盤漲跌超過±{BAD_MOVE}%(資料錯誤)": int((P["bad"] & ~P["limit"] & ~P["event"]).sum())}
    P = P[~P["limit"] & ~P["event"] & ~P["bad"]].drop(columns=["limit", "event", "bad"])
    flows = load_flows(root)
    fdays = set(flows["d"])
    fl = flows.drop(columns="src")
    P = P.merge(fl.rename(columns={"d": "dp", "F": "F1", "T": "T1"}), on=["dp", "tk"], how="left")
    P = P.merge(fl.rename(columns={"F": "F0", "T": "T0"}), on=["d", "tk"], how="left")
    P["flow_missing"] = ~P["dp"].isin(fdays)
    for c in ("F1", "T1", "F0", "T0"):
        P[c] = P[c].fillna(0.0)
    fa, ta = P["F1"] * P["cp"], P["T1"] * P["cp"]
    P["G1"] = (fa >= FOREIGN_MIN) & (ta <= -TRUST_MIN) & ~P["flow_missing"]
    P["F_only"] = (fa >= FOREIGN_MIN) & ~P["flow_missing"]
    P["T_only"] = (ta <= -TRUST_MIN) & ~P["flow_missing"]
    P["same_day"] = (P["F0"] * P["c"] >= FOREIGN_MIN) & (P["T0"] * P["c"] <= -TRUST_MIN) & P["d"].isin(fdays)
    T = tw.set_index("date")
    P = P[P["dp"].map(T["ma60"]).notna()].copy()
    P["below"] = P["dp"].map(T["below"]).astype(bool)
    if not with_returns:
        P = P.drop(columns=["r_open", "r_close", "r_high"])
    return P.reset_index(drop=True), excl, flows


# ---------------- 統計與判決 ----------------

def tval(s: pd.Series) -> float:
    s = s.dropna()
    sd = s.std(ddof=1) if len(s) > 2 else np.nan
    return float(s.mean() / (sd / np.sqrt(len(s)))) if sd and np.isfinite(sd) and sd > 0 else float("nan")


def trade_stats(x: pd.DataFrame, col: str, cost: float) -> dict:
    r = x[col].dropna() - cost
    if r.empty:
        return {"n": 0}
    return {"n": int(len(r)), "days": int(x.loc[r.index, "d"].nunique()), "win": (r > 0).mean() * 100, "median": r.median(),
            "mean": r.mean(), "loss5": (r <= -BIG).mean() * 100, "gain5": (r >= BIG).mean() * 100}


def daily(x: pd.DataFrame, col: str, cost: float) -> pd.Series:
    return (x[col] - cost).groupby(x["d"]).mean().dropna()


def yearly(s: pd.Series) -> dict:
    g = s.groupby(s.index.str[:4]).agg(["mean", "size"])
    return {y: {"mean": float(r["mean"]), "days": int(r["size"])} for y, r in g.iterrows()}


def judge(x: pd.DataFrame, base_daily: pd.Series | None = None, col: str = EXIT_A, cost: float = COST) -> dict:
    t = trade_stats(x, col, cost)
    if t["n"] == 0:
        return {"trades": t, "verdict": "樣本不足"}
    s, below = daily(x, col, cost), trade_stats(x[x["below"]], col, cost)
    yr = yearly(s)
    counted = [v["mean"] for v in yr.values() if v["days"] >= YEAR_MIN_DAYS]
    checks = {"1 每筆勝率>50%": t["win"] > 50, "2 每筆中位數>0": t["median"] > 0,
              f"3 每日組合平均>0且t>={T_MIN}": s.mean() > 0 and tval(s) >= T_MIN,
              f"4 每日組合平均>0的年度>={NEED_YEARS}": sum(v > 0 for v in counted) >= NEED_YEARS,
              "5 大盤季線下:勝率>50%且中位數>0": below["n"] > 0 and below["win"] > 50 and below["median"] > 0,
              "6 虧>=5%的比例<賺>=5%的比例": t["loss5"] < t["gain5"]}
    out = {"trades": t, "daily_mean": s.mean(), "daily_t": tval(s), "days": len(s), "yearly": yr,
           "years_counted": len(counted), "years_positive": int(sum(v > 0 for v in counted)), "below": below}
    if base_daily is not None:
        diff = (s - base_daily.reindex(s.index)).dropna()
        checks[f"7 每日 G1−G0 平均>0且t>={T_MIN}"] = diff.mean() > 0 and tval(diff) >= T_MIN
        out.update(diff_mean=diff.mean(), diff_t=tval(diff))
    out["checks"] = {k: bool(v) for k, v in checks.items()}
    out["passed"] = int(sum(out["checks"].values()))
    if base_daily is not None and (len(s) < H2_MIN_DAYS or t["n"] < H2_MIN_TRADES):
        out["verdict"] = "樣本不足"
    else:
        out["verdict"] = "PASS" if all(checks.values()) else "FAIL"
    return out


def summary(x: pd.DataFrame, col: str = EXIT_A, cost: float = COST) -> dict:
    s = daily(x, col, cost)
    return {**trade_stats(x, col, cost), "daily_mean": s.mean() if len(s) else np.nan, "daily_t": tval(s)}


def describe(P: pd.DataFrame) -> dict:
    """只描述、不得拿來翻案(登記文件第 4 節末段)。"""
    out = {}
    for name, x in (("G0 全池", P), ("G1 外資買投信賣", P[P["G1"]])):
        out[name] = {
            "出場B 隔天收盤(成本0.585)": summary(x, EXIT_B, COST),
            "出場A 成本0.38": summary(x, EXIT_A, COST_LOW),
            "出場A 不扣成本(隔夜跳空本身)": summary(x, EXIT_A, 0.0),
            "隔天最高>=買價+0.585%的比例(有賺就賣的機會上限)": float((x["r_high"] >= COST).mean() * 100),
            "大盤季線上": summary(x[~x["below"]]), "大盤季線下": summary(x[x["below"]]),
            **{f"{d}起": summary(x[x["d"] >= d]) for d in RECENT},
        }
    for name, mask in (("只看外資買超>=5千萬", P["F_only"]), ("只看投信賣超>=2千萬", P["T_only"]),
                       ("用當天法人選(偷看答案,不可執行)", P["same_day"])):
        out[name] = summary(P[mask])
    chk = P[(P["tk"] == "6278") & P["d"].between("2026-12-08", "2026-12-14")]
    out["台表科12/08~12/14(核對側寫12/15條)"] = [
        {"d": r.d, "隔天開盤": r.r_open, "隔天最高": r.r_high, "隔天收盤": r.r_close, "G1": bool(r.G1)} for r in chk.itertuples()]
    return out


def rounded(o):
    if isinstance(o, dict):
        return {str(k): rounded(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [rounded(v) for v in o]
    if isinstance(o, (bool, np.bool_)):
        return bool(o)
    if isinstance(o, (float, np.floating)):
        return None if not np.isfinite(o) else round(float(o), 3)
    return o.item() if hasattr(o, "item") else o


def require_registration() -> str:
    git = lambda *a: subprocess.run(["git", *a], cwd=REPO, capture_output=True, text=True, encoding="utf-8").stdout.strip()  # noqa: E731
    head = git("log", "-1", "--format=%h %cI", "--", DOC)
    if not head:
        raise SystemExit("登記文件尚未提交,拒絕計算報酬")
    if git("status", "--porcelain", "--", DOC, "scripts/backtest_close_buy_next_day_sell.py"):
        raise SystemExit("登記文件或本腳本有未提交的修改,拒絕計算報酬(先提交結果前的版本)")
    return head


# ---------------- 階段 ----------------

def selftest() -> None:
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2021-03-01", periods=30)]
    prev_day, next_day = dict(zip(days[1:], days[:-1])), dict(zip(days[:-1], days[1:]))
    keep = [i for i in range(30) if i != 25]                       # 第 25 天停牌
    c = np.full(30, 100.0)
    c[22] = 110.0                                                  # 第 22 天收漲停
    k = pd.DataFrame({"Date": [days[i] for i in keep], "Open": 100.5, "High": 101.0, "Close": c[keep], "Volume": 1e6})
    m = np.array([0.98 if i < 28 else 1.0 for i in keep])         # 第 28 天除息
    r = ticker_rows("9999", k, m, prev_day, next_day)
    got = list(r["d"])
    assert got == [days[i] for i in (20, 21, 22, 23, 27, 28)], got  # 流動要前 20 天;24、26 因停牌不相鄰;29 沒有隔天
    assert list(r.loc[r["limit"], "d"]) == [days[22]] and list(r.loc[r["event"], "d"]) == [days[27]]
    assert abs(r.loc[r["d"] == days[20], "r_open"].iloc[0] - 0.5) < 1e-9

    def fake(sign: float) -> pd.DataFrame:
        ds = [d.strftime("%Y-%m-%d") for y in range(2020, 2026) for d in pd.bdate_range(f"{y}-04-01", periods=60)]
        vals = np.tile([1.0, 0.8, 7.0], len(ds) // 3 + 1)[:len(ds)] * sign
        return pd.DataFrame({"d": ds, "r_open": vals, "below": [i % 2 == 0 for i in range(len(ds))]})
    good, bad = judge(fake(1.0)), judge(fake(-1.0))
    assert good["verdict"] == "PASS", good["checks"]
    assert bad["verdict"] == "FAIL" and bad["passed"] == 0, bad["checks"]
    few = judge(fake(1.0).head(100), base_daily=pd.Series(0.0, index=fake(1.0)["d"]))
    assert few["verdict"] == "樣本不足"
    print("selftest OK")


def count(root: Path) -> None:
    tw = market(root)
    P, excl, flows = panel(root, tw, with_returns=False)
    P["y"] = P["d"].str[:4]
    g = P.groupby("y").agg(G0筆數=("tk", "size"), G0天數=("d", "nunique"), G1筆數=("G1", "sum"),
                           只外資=("F_only", "sum"), 只投信賣=("T_only", "sum"), 偷看版=("same_day", "sum"))
    g["G1天數"] = P[P["G1"]].groupby("y")["d"].nunique()
    print(g.to_string())
    print("G1 合計:", int(P["G1"].sum()), "筆", int(P.loc[P["G1"], "d"].nunique()), "天;大盤季線下的 G1 筆數:", int((P["G1"] & P["below"]).sum()))
    print("t−1 沒有法人檔的買進日:", int(P.loc[P["flow_missing"], "d"].nunique()))
    print("排除:", excl)
    tp = flows[flows["src"] == "tpex"].assign(y=lambda x: x["d"].str[:4])
    print("上櫃法人檔投信欄非 0 的比例(年):", tp.groupby("y")["T"].apply(lambda s: round((s != 0).mean() * 100, 1)).to_dict())
    print("最後一個買進日:", P["d"].max())


def run(root: Path) -> None:
    reg = require_registration()
    tw = market(root)
    P, excl, _ = panel(root, tw, with_returns=True)
    g0d = daily(P, EXIT_A, COST)
    res = {"registration": reg, "last_buy_day": P["d"].max(), "exclusions": excl,
           "H1 全池": judge(P), "H2 外資買投信賣": judge(P[P["G1"]], base_daily=g0d), "describe": describe(P)}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rounded(res), ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, OUT)
    for h in ("H1 全池", "H2 外資買投信賣"):
        x = res[h]
        print(f"== {h}: {x['verdict']}(過 {x.get('passed')} 項)")
        print("  ", rounded(x["trades"]), "| 每日平均", rounded(x.get("daily_mean")), "t", rounded(x.get("daily_t")),
              "| 年度", x.get("years_positive"), "/", x.get("years_counted"))
        print("   季線下:", rounded(x.get("below")))
        for k, v in x.get("checks", {}).items():
            print("  ", "✓" if v else "✗", k)
    print("寫入", OUT)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["selftest", "count", "run"])
    ap.add_argument("--data-root")
    a = ap.parse_args()
    if a.mode == "selftest":
        selftest()
    elif a.mode == "count":
        count(data_root(a.data_root))
    else:
        run(data_root(a.data_root))


if __name__ == "__main__":
    main()
