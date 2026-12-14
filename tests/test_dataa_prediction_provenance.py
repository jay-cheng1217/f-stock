"""Real certificates around isolated DataA scoring and canonical reads."""
import ast
import hashlib
import json
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from ml import prediction_provenance as provenance
from ml import snapshot_lineage as lineage
from scripts import generate_entry_candidates as entry
from scripts import shadow_dataA_tracker as tracker


@pytest.fixture
def case(tmp_path, monkeypatch):
    models = tmp_path / "ml/models"
    models.mkdir(parents=True)
    daily = tmp_path / "daily.csv"
    daily.write_text("Date,Close\n2026-09-04,100\n", encoding="utf-8")
    aux = tmp_path / "financial.csv"
    aux.write_text("Ticker,EPS\n2330,10\n", encoding="utf-8")
    monkeypatch.setattr(lineage, "canonical_source_patterns", lambda: [str(daily), str(aux)])
    monkeypatch.setattr(provenance, "_prediction_patterns", lambda paths: [p for spec in paths.values() for p in spec.values()])
    meta = models / "dataa_meta.json"
    weights = models / "dataa_model.txt"
    weights.write_text("fixture model bytes", encoding="utf-8")
    meta.write_text(json.dumps({"model_file": weights.name, "feature_columns": ["alpha"]}), encoding="utf-8")
    snapshot = pd.DataFrame({"ticker": ["2330", "5371"], "Date": ["2026-09-04", "2026-09-02"],
                             "Close": [100., 40.], "Volume": [1e6, 5e5], "alpha": [.1, -.2],
                             "operating_margin_latest": [np.nan, -3.]})
    cache = models / "snapshot_cache.pkl"
    lineage.save_snapshot(snapshot, cache, lineage.source_state(include_hashes=True))
    ledger = tmp_path / "ledger.csv"
    ledger.write_text("date,side,rank,ticker,score,ret20_pct\n2026-09-03,shadow,1,2330,0.1,\n", encoding="utf-8")
    monkeypatch.setattr(tracker, "BASE_DIR", tmp_path)
    monkeypatch.setattr(tracker, "SHADOW_META", meta)
    monkeypatch.setattr(tracker, "SNAPSHOT_PKL", cache)
    monkeypatch.setattr(tracker, "LEDGER", ledger)
    monkeypatch.setattr(entry, "MODEL_DIR", models)
    class Booster:
        def __init__(self, **kwargs):
            assert Path(kwargs["model_file"]) == weights
        def predict(self, values):
            return values["alpha"].to_numpy()
    monkeypatch.setattr("lightgbm.Booster", Booster)
    return {"models": models, "aux": aux, "daily": daily, "snapshot": snapshot,
            "cache": cache, "ledger": ledger,
            "output": models / "dataA_predictions_2026-09-04.csv"}


def publish(case):
    tracker.record(predictions_only=True, expected_asof="2026-09-04")
    return provenance.load_prediction_csv(case["output"], expected_model_slot="dataA")


def change_aux(case):
    old = case["aux"].stat()
    case["aux"].write_text("Ticker,EPS\n2330,11\n", encoding="utf-8")
    os.utime(case["aux"], ns=(old.st_atime_ns, old.st_mtime_ns + 1000000))


def test_successful_scoring_certifies_actual_frame_and_preserves_ledger(case):
    ledger_before = case["ledger"].read_bytes()
    loaded = publish(case)
    assert loaded is not None
    frame, certificate = loaded
    assert list(frame.source_date) == ["2026-09-04", "2026-09-02"]
    assert certificate["snapshot"]["source_manifest"]["snapshot_sha256"] == hashlib.sha256(case["cache"].read_bytes()).hexdigest()
    assert len(certificate["snapshot"]["sha256"]) == 64
    assert case["ledger"].read_bytes() == ledger_before
    canonical = entry._load_predictions(pd.Timestamp("2026-09-04").date())
    assert list(canonical.source_date) == list(frame.source_date)
    assert canonical.loc[canonical.ticker.eq("5371"), "pred_return_20d"].iloc[0] < 0
    assert entry._snapshot_fields(pd.Timestamp("2026-09-04").date())[0]["5371"] == "2026-09-02"


def test_same_date_aux_change_rejects_scores_without_changing_price(case):
    assert publish(case) is not None
    price_before = case["daily"].read_bytes()
    change_aux(case)
    assert case["daily"].read_bytes() == price_before
    assert provenance.load_prediction_csv(case["output"], expected_model_slot="dataA") is None
    with pytest.raises(ValueError, match="lineage rejected"):
        entry._load_predictions(pd.Timestamp("2026-09-04").date())
    with pytest.raises(ValueError, match="snapshot lineage"):
        entry._snapshot_fields(pd.Timestamp("2026-09-04").date())


def test_failed_score_never_recertifies_old_csv_for_new_aux(case, monkeypatch):
    assert publish(case) is not None
    manifest = Path(str(case["output"]) + ".manifest.json")
    before = {p: p.read_bytes() for p in (case["output"], manifest, case["ledger"])}
    change_aux(case)
    lineage.save_snapshot(case["snapshot"], case["cache"], lineage.source_state(include_hashes=True))
    def fail(*args, **kwargs):
        raise RuntimeError("fixture scoring failed")
    monkeypatch.setattr(tracker, "score_snapshot", fail)
    with pytest.raises(RuntimeError, match="scoring failed"):
        tracker.record(predictions_only=True, expected_asof="2026-09-04")
    assert before == {p: p.read_bytes() for p in before}
    assert provenance.load_prediction_csv(case["output"], expected_model_slot="dataA") is None


def test_refresh_clears_memos_and_binds_new_frame_without_overwriting_shared_cache(case, monkeypatch):
    shared_before = case["cache"].read_bytes()
    change_aux(case)
    fresh = case["snapshot"].copy()
    fresh["alpha"] += .01
    calls = []
    monkeypatch.setattr(lineage, "clear_source_memo_caches", lambda: calls.append("clear"))
    def build(**kwargs):
        assert calls == ["clear"]
        calls.append("build")
        return fresh
    monkeypatch.setattr("ml.dataset.build_latest_snapshot", build)
    tracker.record(predictions_only=True, refresh_snapshot=True, expected_asof="2026-09-04")
    loaded = provenance.load_prediction_csv(case["output"], expected_model_slot="dataA")
    assert loaded is not None and calls == ["clear", "build"]
    assert loaded[1]["snapshot"]["source_manifest"] is None
    assert case["cache"].read_bytes() == shared_before
    np.testing.assert_allclose(loaded[0].pred_return_20d, fresh.alpha.astype(np.float32))


def test_invalid_preferred_dataa_never_silently_falls_back_to_other_model(case):
    assert publish(case) is not None
    other = case["models"] / "predictions_2026-09-04.csv"
    other.write_text("ticker,date,pred_return_20d\n2330,2026-09-04,.9\n", encoding="utf-8")
    Path(str(case["output"]) + ".manifest.json").unlink()
    with pytest.raises(ValueError, match="dataA prediction lineage"):
        entry._load_predictions(pd.Timestamp("2026-09-04").date())


def test_scoring_and_all_strategy_functions_are_ast_unchanged():
    expected = {
        ("scripts/shadow_dataA_tracker.py", "score_snapshot"): "59a9c6c0ea2c742e34856d6e8719240a370dd46d61cc5caeae4d4e5e71c25c19",
        # 基準更新紀錄(2026-10-13 PM 核可以現況為準):_technical / _rere_lane_ok / generate 三者自 2026-09-30 快照起即與舊基準不符,
        # 其後 10/7(rere v2、主 lane 排序、停損 −40%、還原基準洗盤)、10/12(候選池輸出)、10/13(型內中性排序)皆經 PM 核可。
        # 之後這三個函式再有任何改動,必須連同核可依據一起更新這裡的指紋。
        # 2026-10-15 generate 更新:#26 FAIL 後 PM 核可 rere 排序移除族群強度、改純中性鍵(10/16 訊號起)。
        # 2026-10-16 _rere_lane_ok/generate 更新:#29 PASS 後 PM 核可新增 shallow5_v2(5~8% 帶,名額另計 3,10/19 名單起)。
        # 2026-10-19 generate 更新:#42 PASS 後 PM 核可官方警示否決先於 rere 名額、由同組下一順位補位(10/20 訊號起)。
        # 2026-10-19 generate 再更新:#43 PASS 後 PM 核可主 lane 同樣否決先於 12 檔上限、由第 13 名起補位(10/20 訊號起)。
        # 2026-10-19 generate 三更新:#45 MS PASS 後 PM「做 MS 影子名單」——只新增 shadow_ms_main 影子輸出,主 lane/rere 名單不變。
        # 2026-12-14 _technical/generate 更新:#48 PASS 後 PM 核可主 lane 加「20 日成交量中位數 >= 250 張」(12/15 名單起);
        # _technical 只多回傳 vol_med20_lots,rere lane 條件不變。
        ("scripts/generate_entry_candidates.py", "_technical"): "f8444dc603f62d70e5690ccf525946ce18ce8880ac13825d78aec6114abfac33",
        ("scripts/generate_entry_candidates.py", "_pattern_ok"): "3416b7eeb156182360441d87e6c1fb7e1927c6f70a7001738f3bd68a7941e268",
        ("scripts/generate_entry_candidates.py", "_rere_lane_ok"): "fb66d721fdb6542c2808d7e0a7fbafa47b3f138beeb518efd878af90cadad958",
        ("scripts/generate_entry_candidates.py", "generate"): "a97fc1f68c25115d466c2dcfc75417d516c5b7ccc1c4e60db2ad1aa80f65fc45",
        ("scripts/generate_entry_candidates.py", "_apply_data_quality"): "893fdea3a97d2bec626576955fc90ee831c6884c4d343fe2479cfce288d49fad",
    }
    root = Path(__file__).resolve().parents[1]
    for (file, name), sha in expected.items():
        node = next(n for n in ast.parse((root / file).read_text(encoding="utf-8-sig")).body
                    if isinstance(n, ast.FunctionDef) and n.name == name)
        assert hashlib.sha256(ast.dump(node, include_attributes=False).encode()).hexdigest() == sha, name
