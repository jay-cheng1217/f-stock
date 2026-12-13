# -*- coding: utf-8 -*-
"""BT-liquidity-median-floor(回測票 #48):流動性閘除了「20 日均量 >= 500 張」,再加「20 日成交量中位數 >= 250 張」。

由來:#47 發現鉅額會把冷門股灌過流動性閘;只看量的探索顯示,中位數下限不需要任何新資料就能擋掉同一批卡,
還能擋掉一般單日爆量造成的假流動性。問題、判準與結合 #47 的決策表:**docs/RESEARCH_liquidity_median_floor_20261213.md**。

唯一變因:流動性閘多一個條件(20 日成交量中位數 >= 250 張;250 張=既有常數 ml.config.MIN_AVG_VOLUME,不調參數)。
面板、報酬、市場基準、事件去重、名單重放全部沿用 scripts/backtest_block_trade_volume.py。

用法(先跑過 #47 的 panel 階段):python -X utf8 scripts/backtest_liquidity_median_floor.py
輸出:ml/reports/bt_liquidity_median_floor.json + stdout;登記文件或程式沒提交時拒絕計算。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from ml.config import MIN_AVG_VOLUME  # noqa: E402
from scripts import backtest_block_trade_volume as bt  # noqa: E402

DOC = REPO / "docs" / "RESEARCH_liquidity_median_floor_20261213.md"
OUT = REPO / "ml" / "reports" / "bt_liquidity_median_floor.json"

# ---- 登記常數(與登記文件一致,看到結果後不得改)----
FLOOR = MIN_AVG_VOLUME                              # 250,000 股 = 250 張
REMOVED_MAX_PP = {"main": 1.0, "rere": 2.0}         # 被剔除事件相對同日保留組的平均,上限
LIST_DIFF_MIN_PP = {"main": -0.10, "rere": -0.20}   # 整份名單每張卡的平均超額變化,下限
TAIL_DIFF_MAX_PP = 0.5                              # 整份名單左尾比例變化,上限
YEAR_DIFF_MIN_PP = {"main": -0.30, "rere": -0.60}   # 逐年名單變化下限
YEARS_OK_MIN = 5                                    # 2021~2026 六年至少五年不低於上面那條


def apply_policy(d: pd.DataFrame, ok: pd.Series, seen: pd.Series) -> pd.DataFrame:
    """把 #47 面板的「扣除後」欄位改成「現行 + 條件 ok」,量比與排序維持現行口徑。

    被剔除的列分成 OUT_seen(報酬已在 #47 的 OUT_liq 看過)與 OUT_new(沒看過)。
    """
    d = d.copy()
    d["rx"] = d["r"]
    d["main_x"] = d["main_c"] & ok
    d["rtype_x"] = np.where(ok, d["rtype_c"], "")
    d["rere_x"] = d["rtype_x"] != ""
    for lane in ("main", "rere"):
        c, x = d[f"{lane}_c"], d[f"{lane}_x"]
        d[f"{lane}_grp"] = np.select([c & x, c & ~x & seen, c & ~x], ["KEEP", "OUT_seen", "OUT_new"], default="")
    return d


def list_returns(d: pd.DataFrame, side: str, prices: dict, curve: pd.Series) -> dict[str, pd.DataFrame]:
    cards = bt.replay_lists(d, side)
    cards = cards[cards["as_of"] >= bt.MAIN_START]
    out = {}
    for lane in ("main", "rere"):
        rows = cards[cards["lane"] == lane].merge(d[["as_of", "tk", "i", "advx", "next_vx"]], on=["as_of", "tk"], how="left")
        out[lane] = bt.trade_outcomes(rows, prices, curve, lane)
    return out


def main() -> None:
    bt.DOC = DOC
    reg = bt.require_registration()
    me = Path(__file__).resolve().relative_to(REPO).as_posix()
    if bt.subprocess.run(["git", "status", "--porcelain", "--", me], cwd=REPO, capture_output=True, text=True).stdout.strip():
        raise SystemExit(f"{me} 尚未提交或有未提交修改,不得計算報酬")
    raw = bt.load_stage()
    seen = raw["advx"] < bt.LIQ                        # 現行過關但扣鉅額後不足 = #47 的 OUT_liq,報酬已看過
    d = apply_policy(raw, raw["med"] >= FLOOR, seen)
    ex_block = apply_policy(raw, ~seen, seen)          # #47 丙案:只在流動性閘扣除鉅額
    prices = pd.read_pickle(bt.CACHE / "prices.pkl")
    curve = bt.market_curve(prices)
    cur, new, ref = (list_returns(t, side, prices, curve) for t, side in ((d, "c"), (d, "x"), (ex_block, "x")))
    out: dict = {"registration": reg, "floor_shares": FLOOR}
    print(f"=== BT-liquidity-median-floor(登記提交 {reg});下限 {FLOOR / 1000:.0f} 張 ===")
    for lane in ("main", "rere"):
        done = bt.trade_outcomes(d[d[f"{lane}_grp"].ne("") & (d["as_of"] >= bt.MAIN_START)], prices, curve, lane)
        res = bt.compare_groups(done, lane, {"OUT_med": ("OUT_seen", "OUT_new"), "OUT_new": ("OUT_new",)}, np.random.default_rng(bt.SEED))
        res.pop("_events")
        s, n, a, b = res["OUT_med"], res["OUT_new"], cur[lane], new[lane]
        level = bt.TAIL_LEVEL[lane]
        ka, kb = set(zip(a.as_of, a.tk)), set(zip(b.as_of, b.tk))
        diff = b["ex"].mean() - a["ex"].mean()
        diff_ref = b["ex"].mean() - ref[lane]["ex"].mean()
        tail = ((b["ret"] <= level).mean() - (a["ret"] <= level).mean()) * 100
        by_year = (b.groupby(b.as_of.str[:4])["ex"].mean() - a.groupby(a.as_of.str[:4])["ex"].mean())
        years_ok = int((by_year >= YEAR_DIFF_MIN_PP[lane]).sum())
        gone = a[[k not in kb for k in zip(a.as_of, a.tk)]]
        come = b[[k not in ka for k in zip(b.as_of, b.tk)]]
        checks = {
            f"剔除安全:被剔除事件相對同日保留組 <= +{REMOVED_MAX_PP[lane]}pp 且事件 >= {bt.MIN_EVENTS}":
                s["events"] >= bt.MIN_EVENTS and s["rel_mean"] <= REMOVED_MAX_PP[lane],
            "剔除安全:只看報酬沒看過的部分,同一標準":
                n["events"] >= bt.MIN_EVENTS and n["rel_mean"] <= REMOVED_MAX_PP[lane],
            f"名單平均超額變化(相對現行)>= {LIST_DIFF_MIN_PP[lane]}pp": diff >= LIST_DIFF_MIN_PP[lane],
            f"名單平均超額變化(相對 #47 丙案名單)>= {LIST_DIFF_MIN_PP[lane]}pp": diff_ref >= LIST_DIFF_MIN_PP[lane],
            f"名單左尾變化 <= +{TAIL_DIFF_MAX_PP}pp": tail <= TAIL_DIFF_MAX_PP,
            f"逐年變化 >= {YEAR_DIFF_MIN_PP[lane]}pp 的年份 >= {YEARS_OK_MIN}/6": years_ok >= YEARS_OK_MIN}
        verdict = "PASS" if all(checks.values()) else "FAIL"
        out[lane] = {"removed_events": s, "removed_events_unseen": n, "keep": res["KEEP"], "list_cards": len(a), "cards_removed": len(gone), "cards_added": len(come),
                     "list_ex_current": a["ex"].mean(), "list_ex_new": b["ex"].mean(), "list_diff": diff, "list_ex_block_policy": ref[lane]["ex"].mean(),
                     "list_diff_vs_block_policy": diff_ref, "tail_diff": tail,
                     "by_year_diff": by_year.round(3).to_dict(), "years_ok": years_ok,
                     "removed_cards_ex": gone["ex"].mean(), "added_cards_ex": come["ex"].mean(),
                     "checks": {k: bool(v) for k, v in checks.items()}, "verdict": verdict}
        print(f"\n[{lane}] 被剔除事件 {s['events']}(股×日 {s['rows_before_dedupe']}、{s['stocks']} 檔)相對同日保留組 {s['rel_mean']:+.2f}pp ± "
              f"{s['rel_se']:.2f}(中位 {s['rel_median']:+.2f};可偵測差 {s['mde_80']:.2f});左尾 {s['tail']:.1f}% vs {s['keep_tail_same_days']:.1f}%")
        print(f"  其中報酬沒看過的 {n['events']} 事件:{n['rel_mean']:+.2f}pp ± {n['rel_se']:.2f};左尾 {n['tail']:.1f}% vs {n['keep_tail_same_days']:.1f}%")
        print(f"  逐年 {s['by_year']}")
        print(f"  名單 {len(a)} 張,換掉 {len(gone)}(平均超額 {gone['ex'].mean():+.2f}pp)、補上 {len(come)}({come['ex'].mean():+.2f}pp);"
              f"每張卡平均超額 {a['ex'].mean():+.3f} → {b['ex'].mean():+.3f}(相對現行 {diff:+.3f}pp、相對丙案 {diff_ref:+.3f}pp);左尾變化 {tail:+.2f}pp")
        print(f"  逐年名單變化 {by_year.round(2).to_dict()}")
        for k, v in checks.items():
            print(f"  [{'PASS' if v else 'FAIL'}] {k}")
        print(f"  判決 {lane}:{verdict}")
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
    print("\n彙總:", OUT)


if __name__ == "__main__":
    main()
