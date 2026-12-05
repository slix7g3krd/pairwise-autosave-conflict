# -*- coding: utf-8 -*-
"""六项修复的对抗性行为回归测试。

与 ``tests/test_autosave.py`` 的契约冒烟（``fn(1) is not None``）不同，这里
用 ``tmp_path`` 真实落盘、线程并发、真实 OS 故障路径逐条复现题目中的五类
事故，并断言修复后的不变量。运行：``python -m pytest -q``。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

import desktop.autosave as m

ENTRIES = [
    "asv_diff_merge", "asv_version_compare", "asv_external_watch",
    "asv_failure_notice", "asv_journal_append", "asv_restore_timeline",
    "load_autosave", "build_autosave", "render_autosave", "validate_autosave",
    "metrics_autosave", "audit_autosave", "fallback_autosave",
    "determinism_autosave", "replay_autosave",
]


# ---------------------------------------------------------------------------
# 0. 入口契约增强：f(1) 必须返回 ok=True 的报告，且永不抛异常
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_demo_reports_ok(name):
    result = getattr(m, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True, f"{name}(1) 报告未通过: {result.get('error')}"


def test_required_public_functions_present():
    for name in ENTRIES:
        assert callable(getattr(m, name))


# ---------------------------------------------------------------------------
# 1. 保存按差异合并
# ---------------------------------------------------------------------------

def test_three_way_disjoint_edits_both_preserved():
    base = "标题\n第一行共同。\n中段A：原始。\n中段B：原始。\n结尾。\n"
    ours = base.replace("中段A：原始。", "中段A：我方修改 A。")
    theirs = base.replace("中段B：原始。", "中段B：对方修改 B。")
    merged = m.merge_three_way(base, ours, theirs, "ours", "theirs")
    assert merged["clean"] is True
    assert merged["conflicts"] == []
    assert "我方修改 A" in merged["text"]
    assert "对方修改 B" in merged["text"]
    assert "标题" in merged["text"] and "结尾" in merged["text"]


def test_three_way_same_line_conflict_markers_and_structured_conflict():
    base = "第一行\n关键行：旧内容。\n第三行\n"
    ours = base.replace("关键行：旧内容。", "关键行：本地版本。")
    theirs = base.replace("关键行：旧内容。", "关键行：外部版本。")
    merged = m.merge_three_way(base, ours, theirs, "editor", "external")
    assert merged["clean"] is False
    assert len(merged["conflicts"]) == 1
    assert "<<<<<<< editor" in merged["text"]
    assert "=======" in merged["text"]
    assert ">>>>>>> external" in merged["text"]
    assert "本地版本" in merged["text"] and "外部版本" in merged["text"]


def test_three_way_identical_changes_dedup():
    base = "a\nb\nc\n"
    new = "a\nBOTH\nc\n"
    merged = m.merge_three_way(base, new, new)
    assert merged["clean"] is True
    assert merged["text"] == new


def test_diff_hunks_apply_roundtrip():
    old = "line1\nline2\nline3\nline4\n"
    new = "line1\nline2-changed\nline3\nline4\nline5-added\n"
    hunks = m.diff_hunks(old, new)
    assert hunks
    assert m.apply_hunks(old, hunks) == new
    stats = m.diff_stats(old, new)
    assert stats["hunks"] >= 1 and stats["added_lines"] >= 1


def test_chained_autosave_second_save_does_not_eat_first_middle_edit(tmp_path):
    ws = m.AutosaveWorkspace(tmp_path / "ws", device="A", clock=m.FakeClock(1000, 1))
    base = "文档\n开头。\n中间：原始中段。\n结尾。\n"
    assert ws.save(base, source="init").get("ok")
    edit1 = base.replace("中间：原始中段。", "中间：第一次保存的修改 A。")
    ws.append_edit(base, edit1, note="save-1")
    assert ws.save(edit1, source="autosave-1").get("ok")
    edit2 = edit1.replace("结尾。", "中间补充：第二次保存的修改 B。\n结尾。")
    ws.append_edit(edit1, edit2, note="save-2")
    r2 = ws.save(edit2, source="autosave-2")
    assert r2.get("ok") and r2["seq"] == 3
    final = ws.current_text()
    assert "第一次保存的修改 A" in final
    assert "第二次保存的修改 B" in final
    # 日志重放与最终落盘一致，中间过程可重建。
    assert ws.journal.replay(ws.initial_base_text()) == final
    chain = ws.journal.verify_chain()
    assert chain["ok"] and chain["count"] == 2


# ---------------------------------------------------------------------------
# 2. 冲突按版本比对（双机 CAS）
# ---------------------------------------------------------------------------

def test_compare_versions_vector_and_seq():
    assert m.compare_versions({"vector": {"A": 1}}, {"vector": {"A": 1, "B": 1}})[
        "relation"] == m.REL_OLDER
    assert m.compare_versions({"vector": {"A": 1, "B": 1}}, {"vector": {"A": 1}})[
        "relation"] == m.REL_NEWER
    assert m.compare_versions({"vector": {"A": 1}}, {"vector": {"B": 1}})[
        "relation"] == m.REL_DIVERGENT
    assert m.compare_versions({"seq": 1}, {"seq": 2})["relation"] == m.REL_OLDER
    same = m.compare_versions({"content_sha": "x"}, {"content_sha": "x"})
    assert same["relation"] == m.REL_EQUAL


def test_two_machines_disjoint_edits_merged_not_overwritten(tmp_path):
    store = m.VersionedFileStore(tmp_path / "shared", clock=m.FakeClock(1, 1))
    base = "文档\n行X：原始 X。\n行Y：原始 Y。\n"
    v0 = store.initialize(base)
    a = base.replace("行X：原始 X。", "行X：机器 A 修改。")
    ra = store.push(a, base=v0, device="A", base_text=base)
    assert ra["ok"] and ra["seq"] == 1
    b = base.replace("行Y：原始 Y。", "行Y：机器 B 修改。")
    rb = store.push(b, base=v0, device="B", base_text=base)
    assert rb["ok"] and rb["mode"] == "three_way" and rb["seq"] == 2
    text = store.current()["text"]
    assert "机器 A 修改" in text and "机器 B 修改" in text
    head = store.read_meta()
    assert head["vector"] == {"A": 1, "B": 1}


def test_two_machines_same_region_conflict_blocks_silent_overwrite(tmp_path):
    store = m.VersionedFileStore(tmp_path / "shared", clock=m.FakeClock(2, 1))
    base = "文档\n关键行：旧。\n"
    v0 = store.initialize(base)
    a = base.replace("关键行：旧。", "关键行：A 版本。")
    store.push(a, base=v0, device="A", base_text=base)
    b = base.replace("关键行：旧。", "关键行：B 版本。")
    rb = store.push(b, base=v0, device="B", base_text=base)
    assert rb["ok"] is False and rb["status"] == "conflict"
    assert rb["conflict_count"] == 1
    # 先保存的 A 版本仍在共享文件里，B 没有静默覆盖。
    assert "A 版本" in store.current()["text"]
    assert "B 版本" not in store.current()["text"]


# ---------------------------------------------------------------------------
# 3. 外部改动按监听提示
# ---------------------------------------------------------------------------

def test_file_watcher_poll_detects_external_modification(tmp_path):
    path = tmp_path / "doc.md"
    path.write_text("v0\n", encoding="utf-8")
    watcher = m.FileWatcher(path, interval=0.01)
    assert watcher.poll() == []
    path.write_text("v1-external\n", encoding="utf-8")
    events = watcher.poll()
    assert len(events) == 1 and events[0]["kind"] == "modified"
    assert events[0]["old_sha"] == m.sha256_text("v0\n")
    assert events[0]["new_sha"] == m.sha256_text("v1-external\n")
    # 再次轮询不重复告警。
    assert watcher.poll() == []


def test_file_watcher_baseline_suppresses_self_write(tmp_path):
    path = tmp_path / "doc.md"
    watcher = m.FileWatcher(path)
    m.atomic_write_bytes(path, "engine-written\n")
    watcher.baseline("engine-written\n")
    assert watcher.poll() == []


def test_file_watcher_thread_callback(tmp_path):
    path = tmp_path / "doc.md"
    path.write_text("start\n", encoding="utf-8")
    received: list[dict] = []
    watcher = m.FileWatcher(path, interval=0.02).start(on_event=received.append)
    try:
        time.sleep(0.1)
        path.write_text("changed-by-external-program\n", encoding="utf-8")
        deadline = time.time() + 3.0
        while not received and time.time() < deadline:
            time.sleep(0.02)
        assert received and received[0]["kind"] == "modified"
    finally:
        assert watcher.stop(timeout=2)


def test_save_aware_merges_external_change_and_notifies(tmp_path):
    ws = m.AutosaveWorkspace(tmp_path / "ws", clock=m.FakeClock(3, 1), watch=True)
    base = "文档\n中段：本地区域。\n末尾：原始末尾。\n"
    ws.save(base, source="init")
    local = base.replace("中段：本地区域。", "中段：【本地】用户编辑。")
    external = base.replace("末尾：原始末尾。", "末尾：【外部】程序改动。")
    ws.doc_path.write_text(external, encoding="utf-8")
    result = ws.save_aware(local)
    assert result["status"] == "merged_external" and result["saved"] is True
    text = ws.current_text()
    assert "【本地】用户编辑" in text and "【外部】程序改动" in text
    codes = [n["code"] for n in ws.board.notices]
    assert "EXTERNAL_CHANGE_MERGED" in codes
    rendered = m.render_notice(ws.board.by_code("EXTERNAL_CHANGE_MERGED")[0])
    assert "外部" in rendered


def test_save_aware_same_region_conflict_keeps_external_on_disk(tmp_path):
    ws = m.AutosaveWorkspace(tmp_path / "ws", clock=m.FakeClock(4, 1), watch=True)
    base = "文档\n同一行：旧内容。\n"
    ws.save(base, source="init")
    local = base.replace("同一行：旧内容。", "同一行：本地新内容。")
    external = base.replace("同一行：旧内容。", "同一行：外部新内容。")
    ws.doc_path.write_text(external, encoding="utf-8")
    result = ws.save_aware(local)
    assert result["status"] == "external_conflict" and result["saved"] is False
    assert result["merge"]["clean"] is False
    assert ws.current_text() == external  # 没有任何一方被静默覆盖
    assert any(n["code"] == "EXTERNAL_CHANGE_CONFLICT" for n in ws.board.notices)


# ---------------------------------------------------------------------------
# 4. 失败按显式提示
# ---------------------------------------------------------------------------

def test_save_failure_real_os_error_emits_structured_notice(tmp_path):
    ws = m.AutosaveWorkspace(tmp_path / "ws", clock=m.FakeClock(5, 1))
    ws.save("基线\n", source="init")
    ws.append_edit("基线\n", "基线\n未保存的草稿行\n")
    # document.md 是目录 -> os.replace 抛 IsADirectoryError。
    ws.doc_path.unlink()
    ws.doc_path.mkdir()
    result = ws.save("新内容\n", source="autosave")
    assert result["ok"] is False and result["status"] == "failed"
    notice = result["notice"]
    assert notice["code"] == "SAVE_FAILED" and notice["level"] == "error"
    assert notice["user_visible"] is True and notice["retryable"] is True
    assert "保存失败" in m.render_notice(notice)
    # 通知已持久化，草稿日志仍在。
    records = m.read_jsonl(ws.notices_path)
    assert any(r["code"] == "SAVE_FAILED" for r in records)
    assert ws.journal.verify_chain()["ok"] and len(ws.journal.entries) == 1
    # 排除故障后重试成功并有恢复通知。
    ws.doc_path.rmdir()
    retry = ws.retry_failed_save("恢复后的内容\n")
    assert retry["ok"] is True
    assert any(n["code"] == "SAVE_RECOVERED" for n in ws.board.notices)


def test_fault_injected_writer_failure_is_structured(tmp_path):
    ws = m.AutosaveWorkspace(tmp_path / "ws", clock=m.FakeClock(6, 1))
    ws.save("基线\n", source="init")

    def boom(_tmp: Path, _data: bytes) -> None:
        raise OSError(28, "No space left on device")

    result = ws.save("x\n", write_fn=boom)
    assert result["ok"] is False
    assert result["notice"]["code"] == "SAVE_FAILED"
    assert ws.metrics["saves_failed"] == 1
    # 失败不留临时文件、不动 head。
    assert list(ws.root.glob(".*.tmp")) == []
    assert ws.index["head"]["seq"] == 1


def test_notice_board_subscribers_receive_events(tmp_path):
    board = m.NoticeBoard(tmp_path / "notices.jsonl")
    seen = []
    board.subscribe(lambda n: seen.append(n["code"]))
    board.add(m.make_notice("X", "标题", "正文"))
    assert seen == ["X"]
    assert len(m.read_jsonl(tmp_path / "notices.jsonl")) == 1


# ---------------------------------------------------------------------------
# 5. 草稿按增量落盘
# ---------------------------------------------------------------------------

def test_journal_append_chain_replay_and_reopen(tmp_path):
    path = tmp_path / "journal.jsonl"
    clock = m.FakeClock(100, 0)
    journal = m.Journal(path, clock=clock, device="A")
    base = "草稿\n第一行。\n"
    n1 = base + "增量一\n"
    n2 = n1 + "增量二\n"
    e1 = journal.append_delta(base, n1, note="e1")
    clock.advance(5)
    e2 = journal.append_delta(n1, n2, note="e2")
    assert e1["jseq"] == 1 and e2["jseq"] == 2
    assert e2["prev_sha"] == e1["checksum"]
    assert journal.verify_chain()["ok"]
    assert journal.replay(base) == n2
    # 新进程重开。
    reopened = m.Journal(path)
    assert len(reopened.entries) == 2
    assert reopened.verify_chain()["ok"]
    assert reopened.replay(base, up_to_jseq=1) == n1
    # 文件是两行 JSONL，而不是整文重写。
    assert path.read_text("utf-8").count("\n") == 2


def test_journal_tamper_detected(tmp_path):
    path = tmp_path / "journal.jsonl"
    journal = m.Journal(path)
    journal.append_delta("a\n", "a\nb\n")
    journal.append_delta("a\nb\n", "a\nb\nc\n")
    lines = path.read_text("utf-8").splitlines()
    tampered = json.loads(lines[0])
    tampered["note"] = "被篡改"
    lines[0] = json.dumps(tampered, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    bad = m.Journal(path)
    check = bad.verify_chain()
    assert check["ok"] is False and check["errors"]


def test_workspace_validate_flags_tampered_journal(tmp_path):
    ws = m.AutosaveWorkspace(tmp_path / "ws", clock=m.FakeClock(7, 1))
    ws.save("文档\n", source="init")
    ws.append_edit("文档\n", "文档\n新行\n")
    # 直接篡改日志文件后用新工作区打开。
    jp = ws.journal_path
    lines = jp.read_text("utf-8").splitlines()
    rec = json.loads(lines[0])
    rec["hunks"] = []
    lines[0] = json.dumps(rec, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
    jp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    reopened = m.AutosaveWorkspace(ws.root, clock=m.FakeClock(8, 1))
    validation = reopened.validate()
    assert validation["ok"] is False
    assert validation["checks"]["journal_chain"] is False


# ---------------------------------------------------------------------------
# 6. 恢复按时间线选择
# ---------------------------------------------------------------------------

def test_timeline_select_by_time_seq_and_jseq(tmp_path):
    clock = m.FakeClock(1_000_000.0, 0)
    ws = m.AutosaveWorkspace(tmp_path / "ws", clock=clock)
    c0 = "文档\n【基线】十分钟前快照。\n"
    ws.save(c0, source="snapshot")
    clock.advance(300)
    c1 = c0 + "【编辑一】五分钟前。\n"
    ws.append_edit(c0, c1)
    clock.advance(300)
    c2 = c1 + "【编辑二】刚刚。\n"
    ws.append_edit(c1, c2)

    timeline = ws.timeline()
    kinds = [(i["kind"], i.get("seq"), i.get("jseq")) for i in timeline]
    assert ("checkpoint", 1, None) in kinds
    assert ("edit", None, 1) in kinds and ("edit", None, 2) in kinds

    latest = ws.restore_timeline()
    assert latest["text"] == c2 and latest["method"] == "journal_replay"
    mid = ws.restore_timeline(at=1_000_000.0 + 300)
    assert mid["text"] == c1 and mid["selected"]["jseq"] == 1
    early = ws.restore_timeline(at=1_000_000.0 + 10)
    assert early["text"] == c0
    by_seq = ws.restore_timeline(seq=1)
    assert by_seq["text"] == c0
    by_j = ws.restore_timeline(jseq=2)
    assert by_j["text"] == c2
    # 恢复是非破坏式：当前日志/时间线仍在。
    assert len(ws.journal.entries) == 2


def test_restore_corrupt_snapshot_rejected(tmp_path):
    ws = m.AutosaveWorkspace(tmp_path / "ws", clock=m.FakeClock(9, 1))
    ws.save("好内容\n", source="init")
    snap = ws.snapshot_path(1)
    record = json.loads(snap.read_text("utf-8"))
    record["content"] = "被篡改的内容\n"
    snap.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    result = ws.restore_timeline(seq=1)
    assert result["ok"] is False and result["status"] == "corrupt"


def test_rebuild_document_after_deletion(tmp_path):
    ws = m.AutosaveWorkspace(tmp_path / "ws", clock=m.FakeClock(10, 1))
    ws.save("第一版\n", source="init")
    ws.append_edit("第一版\n", "第一版\n第二版内容\n")
    ws.save("第一版\n第二版内容\n", source="autosave")
    head_text = ws.last_committed_text()
    ws.doc_path.unlink()
    rebuilt = ws.rebuild_document()
    assert rebuilt["ok"] and rebuilt["text"] == head_text
    assert ws.doc_path.exists()
    assert ws.current_text() == head_text


# ---------------------------------------------------------------------------
# 生命周期流水线
# ---------------------------------------------------------------------------

def test_build_config_uses_30s_interval_and_all_components():
    r = m.build_autosave(1)
    assert r["ok"] and r["config"]["autosave_interval_s"] == 30
    assert set(r["components"]) == {
        "diff_merge", "version_compare_cas", "external_watcher",
        "failure_notice_board", "incremental_journal", "restore_timeline",
        "atomic_writer", "audit_log", "deterministic_replay"}


def test_determinism_two_runs_bit_identical_state():
    a = m.run_deterministic_script(21)
    b = m.run_deterministic_script(21)
    assert m.diff_states(a["state"], b["state"]) == []
    assert a["digest"] == b["digest"]
    assert a["script"]["ok"] and a["script"]["replay_matches"]


def test_replay_entry_reports_match():
    r = m.replay_autosave(1)
    assert r["ok"] and r["replay_matches"] and r["run_ok"]
    assert r["replayed"] == 4 and len(r["step_results"]) == 4


def test_fallback_matrix_all_six_scenarios_safe():
    r = m.fallback_autosave(1)
    assert r["ok"] and r["all_safe"] and r["scenario_count"] == 6
    names = {s["scenario"] for s in r["scenarios"]}
    assert names == {"DIFF_MERGE", "VERSION_COMPARE", "EXTERNAL_WATCH",
                     "FAILURE_NOTICE", "JOURNAL_APPEND", "RESTORE_TIMELINE"}
    assert r["document_recovery"]["ok"] is True


def test_audit_seq_monotonic_and_stages_covered():
    r = m.audit_autosave(1)
    assert r["ok"] and r["event_count"] > 10
    assert r["audit_seq_monotonic"] is True
    assert all(r["stage_coverage"].values())


def test_render_contains_chinese_status_and_timeline():
    r = m.render_autosave(1)
    assert r["ok"] and isinstance(r["text"], str)
    assert "自动保存状态" in r["text"] and "时间线" in r["text"]


def test_concurrent_atomic_writers_never_zero_or_leftover(tmp_path):
    target = tmp_path / "doc.md"

    def worker(worker_id: int) -> None:
        for i in range(25):
            m.atomic_write_bytes(target, f"w{worker_id}-write{i}\n" * 4)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(not t.is_alive() for t in threads)
    assert target.stat().st_size > 0
    assert target.read_text("utf-8").startswith("w")
    assert list(tmp_path.glob(".*.tmp")) == []


def test_watch_demo_report_carries_all_incident_evidence():
    r = m.asv_external_watch(1)
    assert r["ok"]
    assert r["checks"]["thread_watcher_callback"] is True
    assert r["naive_legacy_contrast"]["lost_segments"]
