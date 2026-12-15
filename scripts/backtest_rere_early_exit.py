# -*- coding: utf-8 -*-
"""回測票 #54 BT-rere-early-exit:大盤季線下進場的 rere 部位「苗頭不對就跑、不抱回原點、不蹲不抱」,能不能保守地賺錢?(唯讀研究)

登記文件:docs/RESEARCH_rere_early_exit_20261216.md(判準寫死;文件或本腳本沒提交、或有未提交修改時,run 拒絕算報酬)。
進場母體、還原價、−40% 災難停損、手續費與 15 份資金輪流投入,全部沿用 #50 的 scripts/backtest_conservative_rere.py(A 現行代表)。
用法:python -X utf8 scripts/backtest_rere_early_exit.py selftest|count|run
  selftest  合成資料檢查,不讀任何真實資料
  count     只數進場筆數(全部/大盤季線下、逐年、完整 60 根),不算任何報酬
  run       需登記文件與腳本已提交;算判決與描述項,寫 ml/reports/bt_rere_early_exit.json
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import scripts.backtest_conservative_rere as b50  # noqa: E402  (匯入時已把 stdout 設成 UTF-8)

DOC = "docs/RESEARCH_rere_early_exit_20261216.md"
OUT = REPO / "ml" / "reports" / "bt_rere_early_exit.json"

# ---- 定義(與登記文件第 2、3 節一致)----
HOLD, SLEEVES = b50.HOLD, b50.SLEEVES                 # 60 根、15 份
BUY_FEE, SELL_FEE = b50.BUY_FEE, b50.SELL_FEE         # 0.1425%;0.1425%+0.3%
MA_WIN = 60
STOP_LOSS, BE_ARM, BE_LEVEL, CAP = 0.90, 1.10, 1.00, 20   # 收盤≤進場×0.90 出;曾收≥×1.10 後收≤×1.00 出;最久 20 根
RULES = {                                             # 名稱: (−10% 停損, 不抱回原點, 最久持有根數)
    "P0 現行(抱60根)": (False, False, HOLD),
    "M rere全套": (True, True, CAP),
    "X1 只有-10%停損": (True, False, HOLD),
    "X2 只有不抱回原點": (False, True, HOLD),
    "X3 只有最久20根": (False, False, CAP),
    "X3b 只有最久10根": (False, False, 10),
}
# ---- 判準(與登記文件第 4 節一致)----
NEED_N, PERMS, SEED, PCTL = 500, 1000, 20261216, 95
UNSEEN = "2026-07-17"


def regime(cal: pd.DataFrame) -> np.ndarray:
    """訊號日加權(價格指數)收盤 < 自己的 60 日均線 → True。對齊 #50 的日曆。"""
    tw = pd.read_csv(REPO / "大盤指數" / "index_TWII.csv", encoding="utf-8-sig")
    tw = pd.DataFrame({"date": tw["Date"].astype(str).str[:10], "c": pd.to_numeric(tw["Close"], errors="coerce")}).dropna()
    ma = tw["c"].rolling(MA_WIN).mean()
    tw["below"] = np.where(ma.isna(), np.nan, (tw["c"] < ma).astype(float))
    return cal["date"].map(tw.set_index("date")["below"]).to_numpy()


def paths(d: pd.DataFrame, series: dict, n_days: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """回傳(R:每筆自進場收盤起 61 根的還原價 ÷ 進場價,超出資料為 NaN;災難停損水位 ÷ 進場價;可用根數)。"""
    R = np.full((len(d), HOLD + 1), np.nan)
    for j, r in enumerate(d.itertuples()):
        px = series[r.tk][0]
        seg = px[r.e:min(r.e + HOLD + 1, n_days)]
        R[j, :len(seg)] = seg / seg[0]
    entry = np.array([series[r.tk][0][r.e] for r in d.itertuples()])
    disaster = d["signal_px"].to_numpy(float) * (1 - b50.STOP) / entry
    avail = np.minimum(HOLD, n_days - 1 - d["e"].to_numpy())
    return R, disaster, avail


def exits(R: np.ndarray, disaster: np.ndarray, avail: np.ndarray, stop: bool, be: bool, cap: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """收盤判定;同一天先看災難停損、−10% 停損、不抱回原點,最後看持有上限。
    回傳(出場根數 1..60,沒出場=可用根數;是否已出場;原因碼 0未平倉 1災難 2停損 3回原點 4到期)。"""
    n = len(R)
    idx = np.arange(HOLD + 1)
    valid = idx[None, :] <= avail[:, None]
    with np.errstate(invalid="ignore"):
        c_dis = R < disaster[:, None]
        c_stop = (R <= STOP_LOSS) if stop else np.zeros_like(c_dis)
        prior_max = np.fmax.accumulate(np.where(np.isnan(R), -np.inf, R), axis=1)
        armed = np.concatenate([np.zeros((n, 1), bool), prior_max[:, :-1] >= BE_ARM], axis=1)
        c_be = (armed & (R <= BE_LEVEL)) if be else np.zeros_like(c_dis)
    c_cap = np.zeros_like(c_dis)
    c_cap[:, cap] = True
    any_c = (c_dis | c_stop | c_be | c_cap) & valid
    any_c[:, 0] = False
    hit = any_c.any(axis=1)
    first = np.where(hit, any_c.argmax(axis=1), avail)
    rows = np.arange(n)
    why = np.select([~hit, c_dis[rows, first], c_stop[rows, first], c_be[rows, first]], [0, 1, 2, 3], 4)
    return first, hit, why


def net_ret(R: np.ndarray, at: np.ndarray) -> np.ndarray:
    return (R[np.arange(len(R)), at] * (1 - SELL_FEE) / (1 + BUY_FEE) - 1) * 100


def value_paths(R: np.ndarray, first: np.ndarray, hit: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """每 1 元投入的價值路徑與仍在場內的部分(出場當天起為現金,不再計入)。"""
    idx = np.arange(HOLD + 1)[None, :]
    live = R / (1 + BUY_FEE)
    cash = (R[np.arange(len(R)), first] * (1 - SELL_FEE) / (1 + BUY_FEE))[:, None]
    after = hit[:, None] & (idx >= first[:, None])
    V = np.where(after, cash, live)
    inv = np.where(after, 0.0, live)
    return V, inv


def equity(d: pd.DataFrame, V: np.ndarray, inv: np.ndarray, cal: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, int]:
    """五個選股日(每週第 1~5 個交易日)各自一套 15 份輪流投入(#50 的 A 規則:該週候選平分該份資金),五套等額平均。
    回傳(資金曲線, 每日在場比例, 起點)。"""
    n = len(cal)
    rows_by_i = d.reset_index(drop=True).groupby("i").indices
    curves, invested, starts = [], [], []
    for k in range(5):
        weeks = [int(i) for i in cal.index[(cal["nth"] == k) & (cal["date"] >= b50.START)] if i + 1 < n]
        curve, live, base = np.ones((SLEEVES, n)), np.zeros((SLEEVES, n)), np.ones(SLEEVES)
        for w, i in enumerate(weeks):
            rows = rows_by_i.get(i)
            if rows is None:
                continue
            s, e = w % SLEEVES, i + 1
            L = min(HOLD + 1, n - e)
            path, ip = np.nanmean(V[rows, :L], axis=0), np.nanmean(inv[rows, :L], axis=0)
            curve[s, e:e + L], live[s, e:e + L] = base[s] * path, base[s] * ip
            base[s] *= path[-1]
            curve[s, e + L:] = base[s]
        curves.append(curve.sum(axis=0) / SLEEVES)
        invested.append(live.sum(axis=0) / SLEEVES)
        starts.append(weeks[0] + 1)
    c, v = np.mean(curves, axis=0), np.mean(invested, axis=0)
    return c, v / c, min(starts)


def calmar_of(v: np.ndarray, dates: pd.Series) -> dict:
    return b50.curve_stats(v / v[0], dates)


def scaled_market(tr: np.ndarray, w: float) -> np.ndarray:
    r = np.diff(tr) / tr[:-1]
    return np.concatenate([[1.0], np.cumprod(1 + w * r)])


def tstats(x: np.ndarray) -> dict:
    x = x[np.isfinite(x)]
    if len(x) == 0:
        return {"n": 0}
    return {"n": int(len(x)), "mean": float(x.mean()), "median": float(np.median(x)), "win": float((x > 0).mean() * 100),
            "loss20": float((x <= -20).mean() * 100), "loss10": float((x <= -10).mean() * 100), "gain30": float((x >= 30).mean() * 100)}


def permutation_control(R: np.ndarray, disaster: np.ndarray, first: np.ndarray) -> np.ndarray:
    """把 M 的持有根數隨機重新分給同一批進場(仍套災難停損),回傳每次的平均報酬。"""
    rng = np.random.default_rng(SEED)
    dis_first = np.where((R[:, 1:] < disaster[:, None]).any(axis=1), (R[:, 1:] < disaster[:, None]).argmax(axis=1) + 1, HOLD + 1)
    out = np.empty(PERMS)
    for p in range(PERMS):
        h = np.minimum(rng.permutation(first), dis_first)
        out[p] = net_ret(R, h).mean()
    return out


def judge(m_t: dict, p0_t: dict, m_mean: float, perm: np.ndarray, mix: dict, p0c: dict, bench: dict) -> dict:
    if m_t["n"] < NEED_N:
        return {"verdict": "樣本不足", "checks": {}}
    thr = float(np.percentile(perm, PCTL))
    checks = {"1 勝率>=50%": m_t["win"] >= 50, "2 中位數>0": m_t["median"] > 0,
              "3 虧>=20%的比例<=P0的2/3": m_t["loss20"] <= p0_t["loss20"] * 2 / 3,
              f"4 平均>=隨機出場對照第{PCTL}百分位": m_mean >= thr,
              "5 資金曲線報酬風險比>=全部抱60根": mix["calmar"] >= p0c["calmar"],
              "6 資金曲線報酬風險比>=同資金使用率的大盤+現金": mix["calmar"] >= bench["calmar"]}
    return {"checks": {k: bool(v) for k, v in checks.items()}, "perm_p95": thr, "perm_mean": float(perm.mean()),
            "passed": int(sum(checks.values())), "verdict": "PASS" if all(checks.values()) else "FAIL"}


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
    if git("status", "--porcelain", "--", DOC, "scripts/backtest_rere_early_exit.py"):
        raise SystemExit("登記文件或本腳本有未提交的修改,拒絕計算報酬(先提交結果前的版本)")
    return head


def load() -> tuple[pd.DataFrame, dict, pd.DataFrame]:
    d, series, cal = b50.build()
    d = d.sort_values(["i", "tk"]).reset_index(drop=True)
    d["below"] = d["i"].map(pd.Series(regime(cal)))
    d = d[d["below"].notna()].copy()
    d["below"] = d["below"].astype(bool)
    d["full"] = d["e"] + HOLD <= len(cal) - 1
    return d.reset_index(drop=True), series, cal


# ---------------- 階段 ----------------

def selftest() -> None:
    R = np.array([
        [1, 0.95, 0.89, 1.2] + [1.2] * 57,          # 第 2 根收 0.89 → −10% 停損
        [1, 1.05, 1.12, 1.03, 0.99] + [1.3] * 56,   # 曾到 1.12,第 4 根收 0.99 → 回原點
        [1, 1.01] + [1.02] * 59,                    # 都沒觸發 → 到期(最久 20 根)
        [1, 0.5] + [0.5] * 59,                      # 第 1 根跌破災難水位 0.6 → 災難停損
    ], float)
    dis, avail = np.array([0.6, 0.6, 0.6, 0.6]), np.array([60, 60, 60, 60])
    f, h, why = exits(R, dis, avail, True, True, CAP)
    assert list(f) == [2, 4, CAP, 1] and list(why) == [2, 3, 4, 1], (f, why)
    f0, _, w0 = exits(R, dis, avail, False, False, HOLD)
    assert list(f0) == [60, 60, 60, 1] and list(w0) == [4, 4, 4, 1], (f0, w0)
    short = np.array([10, 10, 10, 10])                   # 資料只到第 10 根 → 未平倉
    f1, h1, w1 = exits(R, dis, short, False, False, HOLD)
    assert list(f1[:3]) == [10, 10, 10] and not h1[:3].any() and list(w1[:3]) == [0, 0, 0]
    V, inv = value_paths(R, f, h)
    assert abs(V[0, 30] - 0.89 * (1 - SELL_FEE) / (1 + BUY_FEE)) < 1e-12 and inv[0, 2] == 0 and inv[0, 1] > 0
    assert abs(net_ret(R, np.array([2, 4, 20, 1]))[2] - (1.02 * (1 - SELL_FEE) / (1 + BUY_FEE) - 1) * 100) < 1e-9
    good = {"n": 600, "win": 55, "median": 1, "loss20": 2}
    p0 = {"n": 600, "win": 45, "median": -1, "loss20": 9}
    j = judge(good, p0, 1.0, np.zeros(100), {"calmar": 1.0}, {"calmar": 0.5}, {"calmar": 0.8})
    assert j["verdict"] == "PASS", j
    assert judge({**good, "n": 10}, p0, 1.0, np.zeros(100), {"calmar": 1}, {"calmar": 0}, {"calmar": 0})["verdict"] == "樣本不足"
    assert judge(good, p0, -1.0, np.zeros(100), {"calmar": 1}, {"calmar": 0}, {"calmar": 0})["verdict"] == "FAIL"
    print("selftest OK")


def count() -> None:
    d, _, cal = load()
    d["y"] = d["date"].str[:4]
    f = d[d["full"]]
    t = pd.DataFrame({"全部進場": d.groupby("y").size(), "季線下進場": d[d["below"]].groupby("y").size(),
                      "完整60根": f.groupby("y").size(), "完整60根且季線下": f[f["below"]].groupby("y").size()}).fillna(0).astype(int)
    print(t.to_string())
    print("合計:", len(d), "筆;季線下", int(d["below"].sum()), ";完整 60 根且季線下", int(f["below"].sum()),
          ";其中 2026-07-17 以後", int((f["below"] & (f["date"] >= UNSEEN)).sum()))
    print("訊號日範圍:", d["date"].min(), "~", d["date"].max(), ";日曆最後一天:", cal["date"].iloc[-1], ";股票數:", d["tk"].nunique())
    bl = pd.Series(regime(cal), index=cal["date"])
    print("大盤季線下的交易日(訊號日曆,2020-05 起):", int((bl[bl.index >= b50.START] == 1).sum()))


def run() -> None:
    reg = require_registration()
    d, series, cal = load()
    n = len(cal)
    R, disaster, avail = paths(d, series, n)
    below, full = d["below"].to_numpy(), d["full"].to_numpy()
    res: dict = {"registration": reg, "entries": len(d), "below_entries": int(below.sum()), "last_day": cal["date"].iloc[-1],
                 "rules": {}, "mix": {}}
    store = {}
    for name, (stop, be, cap) in RULES.items():
        f, h, why = exits(R, disaster, avail, stop, be, cap)
        ret = net_ret(R, f)
        store[name] = (f, h, why, ret)
        res["rules"][name] = {
            "季線下進場(完整60根)": tstats(ret[below & full]), "季線上進場(完整60根)": tstats(ret[~below & full]),
            "全部(完整60根)": tstats(ret[full]),
            "季線下 平均持有根數": float(f[below & full].mean()),
            "季線下 出場原因": {lab: int(((why == c) & below & full).sum()) for c, lab in ((1, "災難停損"), (2, "-10%停損"), (3, "回到原點"), (4, "到期"))},
            f"季線下 {UNSEEN}以後": tstats(ret[below & full & (d['date'].to_numpy() >= UNSEEN)]),
        }
    # 主假設:季線下進場用 M,季線上進場照 P0
    f0, h0, _, r0 = store["P0 現行(抱60根)"]
    fm, hm, _, rm = store["M rere全套"]
    mix_f, mix_h = np.where(below, fm, f0), np.where(below, hm, h0)
    s_mix = equity(d, *value_paths(R, mix_f, mix_h), cal)
    s_p0 = equity(d, *value_paths(R, f0, h0), cal)
    s_all = equity(d, *value_paths(R, fm, hm), cal)
    s0 = min(s_mix[2], s_p0[2])
    dates, tr = cal["date"][s0:], cal["tr"].to_numpy(float)[s0:]
    mix_c, p0_c, all_c = (calmar_of(x[0][s0:], dates) for x in (s_mix, s_p0, s_all))
    w = float(np.mean(s_mix[1][s0:]))
    bench = calmar_of(scaled_market(tr, w), dates)
    res["mix"] = {"季線下用M、季線上抱60根": {**mix_c, "平均在場比例": w}, "全部抱60根(P0)": {**p0_c, "平均在場比例": float(np.mean(s_p0[1][s0:]))},
                  "全部用M(描述)": {**all_c, "平均在場比例": float(np.mean(s_all[1][s0:]))},
                  f"大盤含息×{w:.2f}+現金": bench, "大盤含息(全額)": calmar_of(tr, dates)}
    sel = below & full
    perm = permutation_control(R[sel], disaster[sel], fm[sel])
    res["verdict"] = judge(tstats(rm[sel]), tstats(r0[sel]), float(rm[sel].mean()), perm, mix_c, p0_c, bench)
    # 描述:被 M 提早賣掉的,原本抱到 60 根會怎樣
    early = sel & (fm < HOLD)
    res["after_exit"] = {"筆數": int(early.sum()), "M出場報酬": tstats(rm[early]), "同一批抱到60根": tstats(r0[early]),
                         "依原因": {lab: {"n": int((early & (store["M rere全套"][2] == c)).sum()),
                                         "M": tstats(rm[early & (store["M rere全套"][2] == c)]),
                                         "抱60根": tstats(r0[early & (store["M rere全套"][2] == c)])}
                                   for c, lab in ((2, "-10%停損"), (3, "回到原點"), (4, "到期20根"))}}
    yr = d["date"].str[:4].to_numpy()
    res["yearly_below"] = {y: {"n": int((sel & (yr == y)).sum()), "M": tstats(rm[sel & (yr == y)])["mean"] if (sel & (yr == y)).any() else None,
                               "P0": tstats(r0[sel & (yr == y)])["mean"] if (sel & (yr == y)).any() else None} for y in sorted(set(yr[sel]))}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rounded(res), ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, OUT)
    v = res["verdict"]
    print("== 判決:", v["verdict"], f"(過 {v.get('passed')} 項)")
    for k, ok in v.get("checks", {}).items():
        print("  ", "✓" if ok else "✗", k)
    print("寫入", OUT)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["selftest", "count", "run"])
    a = ap.parse_args()
    {"selftest": selftest, "count": count, "run": run}[a.mode]()


if __name__ == "__main__":
    main()
