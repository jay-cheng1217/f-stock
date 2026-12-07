# -*- coding: utf-8 -*-
"""kol_classify:一則寫壞的物件不可拖垮整批(2026-12-07 卡住一個月的 15 則貼文)。"""
import json
import sqlite3

import pytest

import scripts.kol_classify as k


def _good(pid, symbol="NBIS"):
    return {"post_id": pid, "mentions": [{"symbol": symbol, "market": "US", "stance": "bullish",
                                          "confidence": 0.9, "reason": "r"}]}


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "kol.db"
    con = sqlite3.connect(path)
    con.execute("create table posts(id text primary key, source_id integer, text text not null, url text,"
                " posted_at text, collected_at text, raw_json text, classified_at text)")
    con.execute("create table mentions(id integer primary key autoincrement, post_id text not null,"
                " symbol text not null, market text, stance text, stance_source text default 'ai',"
                " confidence real, reason_summary text, classified_at text, unique(post_id, symbol))")
    con.commit()
    monkeypatch.setattr(k, "DB_PATH", path)
    monkeypatch.setattr(k, "LOG_PATH", tmp_path / "kol_tracker.log")
    return con


def _add_posts(con, ids):
    for n, pid in enumerate(ids):
        con.execute("insert into posts(id, source_id, text, posted_at, collected_at) values(?,1,?,?,?)",
                    (pid, f"post {pid}", f"2026-11-04T00:00:{n:02d}", "x"))
    con.commit()


def _fake_llm(monkeypatch, answer):
    """answer(post_ids) → 模型回的文字;回傳每次分類呼叫收到的 post_id 清單。"""
    calls = []

    def llm(prompt):
        if not prompt.startswith(k.PROMPT_HEAD):
            return None                      # enrich_meta 的補標注,本測試不關心
        ids = [line.split(": ", 1)[1] for line in prompt.splitlines() if line.startswith("--- post_id: ")]
        calls.append(ids)
        return answer(ids)

    monkeypatch.setattr(k, "_claude", llm)
    return calls


def _classified(con):
    return {r[0] for r in con.execute("select id from posts where classified_at is not null")}


def test_salvage_keeps_well_formed_objects_and_drops_the_broken_one():
    # 結尾取自 2026-12-07 對本地模型重現到的實際輸出
    out = ('[{"post_id":"1","mentions":[]},' + json.dumps(_good("2")) +
           ',{"post_id":"2118203265049633194","mentions[]}]')
    assert k._parse(out) is None
    assert k._salvage(out) == {"1": [], "2": _good("2")["mentions"]}


def test_salvage_ignores_nested_mentions_and_objects_without_a_mentions_list():
    out = '[{"post_id":"1","mentions":[{"symbol":"AXTI","post_id":"x"}],,{"post_id":"2"},{"post_id":"3","mentions":null}'
    assert k._salvage(out) == {}


def test_one_broken_object_no_longer_blocks_the_rest_of_the_batch(db, monkeypatch):
    ids = [str(n) for n in range(1, 16)]
    _add_posts(db, ids)

    def answer(batch_ids):
        body = ",".join(json.dumps(_good(pid)) for pid in batch_ids if pid != "15")
        return "[" + body + (',{"post_id":"15","mentions[]}]' if "15" in batch_ids else "]")

    calls = _fake_llm(monkeypatch, answer)
    k.run(None)
    assert _classified(db) == set(ids) - {"15"}
    assert db.execute("select count(*) from mentions").fetchone()[0] == 14
    assert calls == [ids]                    # 撈得回來就不重送


def test_unsalvageable_batch_is_split_instead_of_resent_unchanged(db, monkeypatch):
    ids = ["1", "2", "3", "4"]
    _add_posts(db, ids)
    calls = _fake_llm(monkeypatch, lambda b: "sorry, no json" if len(b) == 4
                      else json.dumps([_good(pid) for pid in b]))
    k.run(None)
    assert _classified(db) == set(ids)
    assert calls == [ids, ["1", "2"], ["3", "4"]]


def test_post_that_fails_alone_stays_unclassified_without_blocking_others(db, monkeypatch):
    ids = ["1", "2"]
    _add_posts(db, ids)
    calls = _fake_llm(monkeypatch, lambda b: "garbage" if "1" in b else json.dumps([_good(pid) for pid in b]))
    k.run(None)
    assert _classified(db) == {"2"}
    assert calls == [ids, ["1"], ["2"]]
    assert "post 1 parse FAIL, left unclassified" in k.LOG_PATH.read_text(encoding="utf-8")


def test_server_not_answering_does_not_trigger_splitting(db, monkeypatch):
    _add_posts(db, [str(n) for n in range(1, 16)])
    calls = _fake_llm(monkeypatch, lambda b: None)
    k.run(None)
    assert _classified(db) == set()
    assert len(calls) == 1
