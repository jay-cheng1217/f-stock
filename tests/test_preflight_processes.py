# -*- coding: utf-8 -*-
"""preflight 的「pipeline 是否在跑」判斷(2026-12-14:夜間排程執行中卻顯示「無」)。

鎖檔一律放 tmp_path、程序清單一律用假資料;最後兩個測試才真的查一次本機程序清單(唯讀)。
"""
import json
import os
import subprocess
from datetime import datetime

import pytest

from scripts import preflight_check as pf

NIGHTLY = {"label": "smart_update_auto", "pid": 46928, "started_at": "2026-12-14 19:30:01"}


def proc(pid, cmdline="", created="2026-12-14T19:30:00", name="python.exe", web=False):
    return pf.PyProc(pid, name, datetime.fromisoformat(created) if created else None, web, cmdline)


@pytest.fixture
def run(tmp_path, monkeypatch):
    def _run(procs, lock=None, *, lock_name="smart_update_auto.lock", alive=()):
        if lock is not None:
            (tmp_path / lock_name).write_text(lock if isinstance(lock, str) else json.dumps(lock), encoding="utf-8")

        def query():
            if isinstance(procs, Exception):
                raise procs
            return {p.pid: p for p in procs}

        monkeypatch.setattr(pf, "results", [])
        monkeypatch.setattr(pf, "live_logs_dir", lambda: tmp_path)
        monkeypatch.setattr(pf, "query_python_processes", query)
        monkeypatch.setattr(pf, "_pid_exists", lambda pid: pid in alive)
        pf.check_processes()
        return [(level, detail) for level, _, detail in pf.results]
    return _run


def test_nightly_run_with_unreadable_command_line_is_stop(run):
    """2026-12-14 21:23 實際查到的狀態:指令列空字串、鎖檔 PID 仍在。"""
    out = run([proc(46928)], NIGHTLY, alive={46928})
    assert [level for level, _ in out] == ["STOP"]
    assert "46928" in out[0][1] and "2026-12-14 19:30:01" in out[0][1]


def test_child_of_the_running_pipeline_is_still_reported_as_unknown(run):
    out = run([proc(46928), proc(66892, created="2026-12-14T20:57:09")], NIGHTLY, alive={46928, 66892})
    assert [level for level, _ in out] == ["STOP", "WARN"]
    assert "66892" in out[1][1] and "46928" not in out[1][1]


def test_daily_pipeline_lock_is_checked_too(run):
    out = run([proc(500)], {**NIGHTLY, "label": "daily_pipeline", "pid": 500}, lock_name="daily_pipeline.lock")
    assert out[0][0] == "STOP" and "daily_pipeline.lock" in out[0][1]


def test_dead_lock_owner_is_a_leftover_lock_not_a_running_pipeline(run):
    out = run([proc(1, "python grab.py")], NIGHTLY)
    assert [level for level, _ in out] == ["WARN"]
    assert "殘留鎖檔" in out[0][1] and "46928" in out[0][1]


def test_pid_reused_by_a_later_python_process_is_a_leftover_lock(run):
    out = run([proc(46928, "python grab.py", created="2026-12-15T08:00:00")], NIGHTLY, alive={46928})
    assert [level for level, _ in out] == ["WARN"]
    assert "重用" in out[0][1] and "2026-12-15 08:00:00" in out[0][1]


def test_pid_reused_by_a_non_python_process_is_a_leftover_lock(run):
    out = run([proc(1, "python grab.py")], NIGHTLY, alive={46928})
    assert [level for level, _ in out] == ["WARN"]
    assert "非 python" in out[0][1]


def test_slow_start_before_the_lock_is_written_is_not_pid_reuse(run):
    out = run([proc(46928, created="2026-12-14T19:20:00")], NIGHTLY, alive={46928})
    assert out[0][0] == "STOP"


@pytest.mark.parametrize("created, started_at", [(None, "2026-12-14 19:30:01"), ("2026-12-15T08:00:00", "???")])
def test_reuse_cannot_be_ruled_in_without_both_times_so_it_stays_stop(run, created, started_at):
    out = run([proc(46928, created=created)], {**NIGHTLY, "started_at": started_at}, alive={46928})
    assert out[0][0] == "STOP"


@pytest.mark.parametrize("content", ["", "{壞掉", "[]", "{}", '{"pid": null}', '{"pid": "abc"}'])
def test_broken_lock_is_unknown_never_ok(run, content):
    out = run([proc(1, "python grab.py")], content)
    assert [level for level, _ in out] == ["WARN"]
    assert "無法判斷" in out[0][1]


def test_unreadable_command_line_without_lock_is_unknown_never_ok(run):
    out = run([proc(777), proc(1, "python grab.py")])
    assert [level for level, _ in out] == ["WARN"]
    assert "無法判斷" in out[0][1] and "777" in out[0][1]


def test_web_server_started_by_the_schedule_does_not_warn_every_day(run):
    """網頁伺服器由夜間排程啟動,同樣讀不到指令列;占用 8001 埠就能確認身分,但仍要印出來。"""
    out = run([proc(888, web=True), proc(1, "python grab.py")])
    assert [level for level, _ in out] == ["OK"]
    assert "888" in out[0][1] and "8001" in out[0][1]


def test_nothing_running_is_plain_ok(run):
    assert run([proc(1, "python grab.py")]) == [("OK", "無")]


def test_command_line_match_still_works(run):
    out = run([proc(9, r"python.exe F:\stock\twstock.py")])
    assert out[0][0] == "STOP" and "twstock" in out[0][1]


@pytest.mark.parametrize("alive, level", [({46928}, "STOP"), (set(), "WARN")])
def test_lock_is_still_judged_when_the_process_query_fails(run, alive, level):
    out = run(RuntimeError("boom"), NIGHTLY, alive=alive)
    assert ("WARN", "無法查詢程序清單,不能當成沒有在執行: boom") in out
    assert any(lv == level and "46928" in detail for lv, detail in out)


def test_failed_query_alone_is_never_ok(run):
    assert [level for level, _ in run(RuntimeError("boom"))] == ["WARN"]


def test_empty_powershell_output_is_a_failed_query_not_an_empty_list(monkeypatch):
    monkeypatch.setattr(pf.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "Access denied"))
    with pytest.raises(RuntimeError, match="不完整"):
        pf.query_python_processes()


@pytest.mark.skipif(os.name != "nt", reason="查詢的是 Windows 程序清單")
def test_real_query_reads_this_process():
    me = pf.query_python_processes()[os.getpid()]
    assert me.name.lower().startswith("python") and me.cmdline
    assert 0 <= (datetime.now() - me.created).total_seconds() < 3600
    assert not me.owns_web_port


@pytest.mark.skipif(not (pf.BASE / ".git").exists(), reason="不在 git 工作目錄內")
def test_lock_directory_is_the_main_worktree_even_from_a_branch_worktree():
    """排程的鎖檔在主工作目錄;分支 worktree 的 .git 是檔案,主工作目錄的 .git 是目錄。"""
    logs = pf.live_logs_dir()
    assert logs.name == "logs" and (logs.parent / ".git").is_dir()
