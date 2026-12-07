# -*- coding: utf-8 -*-
"""T2 KOL 貼文標的擷取 + 多空分類(docs/PLAN_kol_opinion_tracker.md)。

用本機 Ollama(預設 gemma4:26b-a4b;2026-10-15 PM 指示,ANTHROPIC_API_KEY 額度用罄後改走本地模型,
不再呼叫 Claude CLI / API)批次分類 kol_tracker.db 中未分類貼文:
每則擷取 {symbol, market, stance, confidence, reason},寫入 mentions。
無標的貼文也標記 classified_at,避免重複送。

解析失敗的單位是「一則貼文」不是「一批」(2026-12-07):模型把 15 則裡最後一個物件寫壞
(`"mentions[]}`),舊寫法整批丟棄、隔天原樣再送,temperature=0 下每天壞在同一處,
11/04~11/05 的 15 則因此卡了一個月。見 `_classify_batch`。

stance 定義(dashboard 語意):
  bullish  = 明確看多該股(論點/加碼/目標)
  bearish  = 明確看空(風險警告/出脫/毒性融資)
  neutral  = 提及但無方向(新聞轉述/中性比較)

用法:
  python scripts/kol_classify.py                # 分類所有未分類
  python scripts/kol_classify.py --limit 20     # 只跑一批(測試)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "kol_tracker.db"
LOG_PATH = BASE_DIR / "logs" / "kol_tracker.log"
BATCH = 15
# 本地模型(Ollama)。換模型:設環境變數或直接改預設;伺服器沒開或逾時 → 該批記 FAIL 跳過,貼文留待下次。
OLLAMA_URL = os.environ.get("KOL_CLASSIFY_OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("KOL_CLASSIFY_OLLAMA_MODEL", "gemma4:26b-a4b")

PROMPT_HEAD = """You are a financial post classifier for an opinion tracker.
For EACH post below, extract every stock the author expresses something about
(explicit $TICKER or company names you can confidently map to a ticker).
Classify the author's stance PER STOCK in THAT post:
- "bullish": clearly positive thesis / accumulating / praising fundamentals
- "bearish": clearly negative / warning / toxic financing / selling
- "neutral": mentioned without direction (news relay, neutral comparison, question)
Skip: indices, ETFs-as-market-proxy, crypto coins, macro-only posts (return empty mentions).
market: "US" unless clearly another exchange (e.g. Swedish SIVE -> "SE", Taiwan -> "TW").
Output ONLY a JSON array, one object per post, same order, no markdown fences:
[{"post_id":"...","mentions":[{"symbol":"NBIS","market":"US","stance":"bullish","confidence":0.9,"reason":"<=12 words"}]}]
Posts:
"""


def _log(msg: str) -> None:
    LOG_PATH.parent.mkdir(exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} [classify] {msg}\n")


def _llm(prompt: str) -> str | None:
    """呼叫本地 Ollama,回原始文字(JSON 由 _parse 擷取,容忍圍欄與前後雜訊)。

    歷史:原為 `claude -p --model haiku`(帶 ANTHROPIC_API_KEY);2026-10-15 key 額度用罄,PM 指示改本地模型。
    不設 Claude 後援——CLI 無 key 會退回互動登入態,登出即整批 FAIL(2026-07 停擺 3 週的教訓)。
    temperature=0 求可重現;keep_alive 30m 讓同一輪多批不必重載模型;首批含冷載入,逾時放寬到 600s。
    think=False 必帶:gemma4 是思考型模型,長批次會把生成預算花在 thinking 欄、content 空字串
    (2026-10-16 首晨兩批全 FAIL 的根因;關閉後 15 貼文批 14s 全解析)。
    """
    payload = json.dumps({"model": MODEL, "stream": False, "keep_alive": "30m", "think": False,
                          "options": {"temperature": 0},
                          "messages": [{"role": "user", "content": prompt}]}).encode("utf-8")
    req = urllib.request.Request(f"{OLLAMA_URL}/api/chat", data=payload,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            return (json.loads(resp.read()).get("message") or {}).get("content")
    except Exception as e:  # noqa: BLE001
        _log(f"ollama call FAIL ({MODEL}): {e}")
        return None


_claude = _llm  # 舊名字保留給既有呼叫點/測試


def _parse(out: str) -> list[dict] | None:
    m = re.search(r"\[.*\]", out, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def _salvage(out: str) -> dict[str, list]:
    """整個陣列解析失敗時,逐一撈出格式完整的貼文物件:post_id → mentions。

    只收「有 post_id 且 mentions 是 list」的物件;寫壞的那一則不在結果裡,呼叫端視同模型漏答、留待下次。
    """
    decoder = json.JSONDecoder()
    found: dict[str, list] = {}
    pos = 0
    while (start := out.find("{", pos)) != -1:
        try:
            obj, end = decoder.raw_decode(out, start)
        except ValueError:
            pos = start + 1
            continue
        if isinstance(obj, dict) and "post_id" in obj and isinstance(obj.get("mentions"), list):
            found[str(obj["post_id"])] = obj["mentions"]
        pos = end
    return found


def _classify_batch(batch: list[tuple]) -> dict[str, list]:
    """分類一批貼文,回 post_id → mentions;沒出現在結果裡的貼文維持未分類。

    模型設 temperature=0,同一份輸入重送只會得到同一份輸出,所以失敗時不原樣重試:
    先撈格式完整的物件,一個都撈不到才把批次對半拆開重送(輸入不同,輸出才會不同)。
    伺服器沒回應(out is None)不拆批——那是連線問題,拆了只會把逾時乘上好幾倍。
    """
    body = "\n".join(f'--- post_id: {pid}\n{txt[:800]}' for pid, txt in batch)
    out = _claude(PROMPT_HEAD + body)
    if not out:
        return {}
    parsed = _parse(out)
    if parsed is not None:
        return {str(p.get("post_id")): p.get("mentions") or [] for p in parsed if isinstance(p, dict)}
    salvaged = _salvage(out)
    if salvaged:
        _log(f"batch of {len(batch)} parse FAIL, salvaged {len(salvaged)} well-formed posts")
        return salvaged
    if len(batch) == 1:
        _log(f"post {batch[0][0]} parse FAIL, left unclassified")
        return {}
    _log(f"batch of {len(batch)} parse FAIL, nothing salvageable, splitting in half")
    mid = len(batch) // 2
    return {**_classify_batch(batch[:mid]), **_classify_batch(batch[mid:])}


def enrich_meta(con: sqlite3.Connection) -> None:
    """v2:為新 symbol 補公司名+供應鏈定位標籤(一次性,快取於 symbol_meta)。"""
    con.execute("create table if not exists symbol_meta("
                "symbol text primary key, name text, industry text, enriched_at text)")
    new = [r[0] for r in con.execute(
        "select distinct m.symbol from mentions m left join symbol_meta s on s.symbol=m.symbol "
        "where s.symbol is null")]
    if not new:
        return
    print(f"補標注 {len(new)} 個 symbol 的公司名/產業層")
    for i in range(0, len(new), 25):
        batch = new[i:i + 25]
        prompt = ("For each stock ticker, give company name and its AI-supply-chain layer label "
                  "(style: 'AI Photonics/CPO Lasers', 'InP Substrates', 'Optical Modules', 'AI Chips', "
                  "'Neocloud', 'Foundry', or a fitting short label; unknown -> null). "
                  "Output ONLY JSON array, no fences: "
                  '[{"symbol":"SIVE","name":"Sivers Semiconductor","industry":"AI Photonics/CPO Lasers"}]\n'
                  "Tickers: " + ", ".join(batch))
        out = _claude(prompt)
        parsed = _parse(out) if out else None
        if not parsed:
            continue
        now = datetime.now(timezone.utc).isoformat()
        for row in parsed:
            sym = str(row.get("symbol") or "").upper()
            if sym in batch:
                con.execute("insert or replace into symbol_meta values(?,?,?,?)",
                            (sym, row.get("name"), row.get("industry"), now))
        con.commit()


def run(limit: int | None) -> None:
    con = sqlite3.connect(DB_PATH)
    try:
        con.execute("alter table posts add column classified_at text")
    except sqlite3.OperationalError:
        pass
    rows = con.execute(
        "select id, text from posts where classified_at is null order by posted_at").fetchall()
    if limit:
        rows = rows[:limit]
    if not rows:
        print("無未分類貼文"); return
    print(f"待分類 {len(rows)} 則")
    done = 0
    for i in range(0, len(rows), BATCH):
        batch = rows[i:i + BATCH]
        by_id = _classify_batch(batch)
        if not by_id:
            _log(f"batch {i//BATCH} got no usable answer, {len(batch)} posts left unclassified")
            continue
        now = datetime.now(timezone.utc).isoformat()
        for pid, _ in batch:
            mts = by_id.get(str(pid))
            if mts is None:
                continue  # 模型漏答,留待下次
            for mt in mts:
                sym = str(mt.get("symbol") or "").strip().upper()
                if not sym or len(sym) > 8:
                    continue
                con.execute(
                    "insert or ignore into mentions(post_id, symbol, market, stance, stance_source,"
                    " confidence, reason_summary, classified_at) values(?,?,?,?,'ai',?,?,?)",
                    (str(pid), sym, mt.get("market") or "US",
                     mt.get("stance") if mt.get("stance") in ("bullish", "bearish", "neutral") else "unclear",
                     mt.get("confidence"), mt.get("reason"), now))
            con.execute("update posts set classified_at=? where id=?", (now, str(pid)))
            done += 1
        con.commit()
        print(f"  批次 {i//BATCH + 1}: 累計完成 {done}/{len(rows)}")
    n = con.execute("select count(*) from mentions").fetchone()[0]
    enrich_meta(con)
    con.close()
    _log(f"classified {done} posts, mentions total {n}")
    print(f"完成 {done} 則;mentions 總數 {n}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int)
    run(ap.parse_args().limit)
