#!/usr/bin/env python3
"""六项修复的独立行为自检（不依赖 pytest）。

运行：``python verify_behaviors.py``（仓库根目录或任意目录均可）。
它逐条调用 15 个公开入口的 ``f(1)`` 确定性演示，对六条修复不变量的关键
证据做断言，并额外做一次真实工作区重启/落盘信封检查；全部通过退出码 0，
否则 1。仓库自带的 ``tests/test_autosave.py`` 只是契约冒烟，
``tests/test_autosave_behavior.py`` 是更完整的 pytest 回归。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import desktop.autosave as m  # noqa: E402

ok = True


def check(name: str, cond: bool, detail: str = "") -> None:
    global ok
    status = "PASS" if cond else "FAIL"
    if not cond:
        ok = False
    print(f"[{status}] {name} {detail}")


ENTRIES = [
    "asv_diff_merge", "asv_version_compare", "asv_external_watch",
    "asv_failure_notice", "asv_journal_append", "asv_restore_timeline",
    "load_autosave", "build_autosave", "render_autosave", "validate_autosave",
    "metrics_autosave", "audit_autosave", "fallback_autosave",
    "determinism_autosave", "replay_autosave",
]

print("== 0. 15 个入口 f(1) 返回 ok=True 报告 ==")
reports = {}
for name in ENTRIES:
    r = getattr(m, name)(1)
    reports[name] = r
    check(f"{name}(1) dict ok", isinstance(r, dict) and r.get("ok") is True,
          str(r.get("error", "")))

print("\n== 1. 保存按差异合并（第二次保存不再吞掉第一次的中间修改） ==")
dm = reports["asv_diff_merge"]
check("链式两次保存的 A/B 中段修改都在",
      dm["checks"]["chained_saves_no_overwrite"]
      and "修改 A" in dm["final_document"] and "修改 B" in dm["final_document"])
check("日志重放与最终落盘一致", dm["checks"]["journal_replay_matches_final"])
check("不相交三方合并零冲突且保留 A/C",
      dm["checks"]["three_way_disjoint_keeps_both"] and dm["merge_conflict_count"] == 0)
check("旧的过期整文覆盖确实会丢 A（对照）",
      dm["naive_legacy_contrast"]["a_lost"] is True
      and dm["naive_legacy_contrast"]["lost_segments"])

print("\n== 2. 冲突按版本比对（双机后保存方不再静默覆盖） ==")
vc = reports["asv_version_compare"]
check("版本序列 v0->v1(A)->v2(合并)", vc["history_seqs"] == [0, 1, 2],
      str(vc["history_seqs"]))
check("B 的过期基线被识别并走三方合并", vc["checks"]["b_stale_base_detected"])
check("双机不相交修改合并后同时保留",
      vc["checks"]["disjoint_edits_both_preserved"]
      and "机器 A" in vc["merged_preview"] and "机器 B" in vc["merged_preview"])
check("同一行分叉被阻止且 A 版本未被覆盖",
      vc["checks"]["same_region_conflict_blocked"]
      and vc["checks"]["conflict_does_not_overwrite"]
      and vc["conflict_count"] == 1)
check("版本向量偏序判定正确",
      vc["checks"]["vector_ancestor_relation"]
      and vc["checks"]["vector_divergent_relation"])
check("旧的整文覆盖对照会丢 A", vc["naive_legacy_contrast"]["a_lost"] is True)

print("\n== 3. 外部改动按监听提示 ==")
ew = reports["asv_external_watch"]
check("轮询捕获外部 modified 事件",
      ew["checks"]["external_event_detected"] and len(ew["events"]) == 1
      and ew["events"][0]["kind"] == "modified")
check("产生用户可见的外部修改通知",
      ew["checks"]["notice_raised"] and ew["checks"]["notice_user_visible"])
check("合并后本地与外部修改都在",
      ew["checks"]["merged_preserves_local"]
      and ew["checks"]["merged_preserves_external"])
check("后台线程监听器回调触发", ew["checks"]["thread_watcher_callback"])
check("无监听的朴素保存会丢外部改动（对照）",
      ew["checks"]["naive_save_loses_external"]
      and ew["naive_legacy_contrast"]["lost_segments"])

print("\n== 4. 失败按显式提示 ==")
fn = reports["asv_failure_notice"]
check("真实 OS 故障与 ENOSPC 注入都返回 failed + 结构化 SAVE_FAILED 通知",
      fn["checks"]["save_reports_failure"]
      and fn["checks"]["failure_notice_structured"]
      and fn["checks"]["fault_injection_notice"])
check("中文横幅渲染包含“保存失败”", "保存失败" in fn["rendered_notice"],
      fn["rendered_notice"][:80])
check("失败通知持久化到 notices.jsonl", fn["checks"]["notice_persisted"])
check("增量草稿日志在失败时仍完整", fn["checks"]["draft_journal_durable"])
check("排除故障后重试成功并有恢复通知",
      fn["checks"]["retry_succeeds"] and fn["checks"]["retry_notice_shown"])

print("\n== 5. 草稿按增量落盘 ==")
ja = reports["asv_journal_append"]
check("4 条增量 JSONL、校验链完整、重放等于最终稿",
      ja["checks"]["four_deltas_appended"] and ja["checks"]["chain_verifies"]
      and ja["checks"]["replay_reconstructs_final"]
      and ja["journal_entries"] == 4)
check("重开工作区能看到全部 4 条编辑", ja["checks"]["reopen_sees_all_edits"])
check("旧的十分钟快照漏掉全部最近编辑（对照）",
      ja["checks"]["legacy_snapshot_misses_all_recent"]
      and len(ja["legacy_contrast"]["missing_segments"]) == 4)

print("\n== 6. 恢复按时间线选择 ==")
rt = reports["asv_restore_timeline"]
check("时间线含 1 快照 + 2 增量且时间有序",
      rt["checks"]["timeline_has_three_points"]
      and rt["checks"]["timeline_timestamps_ordered"]
      and len(rt["timeline"]) == 3)
check("最新点恢复包含最近两次编辑", rt["checks"]["latest_contains_both_recent_edits"])
check("按时间点 t0+300 只恢复到编辑一", rt["checks"]["timepoint_mid_restores_first_edit_only"])
check("按 seq=1 / jseq=1 选择恢复正确",
      rt["checks"]["seq_select_returns_snapshot"]
      and rt["checks"]["jseq_select_replays_delta"]
      and rt["checks"]["early_timepoint_returns_base"])
check("旧恢复只拿到十分钟前基线（对照）",
      rt["checks"]["legacy_recovery_is_ten_minutes_old"])

print("\n== 7. 生命周期流水线 ==")
lb = reports["load_autosave"]
check("load 引导工作区可加载且时间线非空", lb["ok"] and lb["loaded"] and lb["timeline"])
bd = reports["build_autosave"]
check("build 配置间隔为 30 秒、九组件就绪",
      bd["ok"] and bd["config"]["autosave_interval_s"] == 30
      and len(bd["components"]) == 9)
rd = reports["render_autosave"]
check("render 产出中文状态/时间线文本",
      rd["ok"] and "自动保存状态" in rd["text"] and "时间线" in rd["text"])
vd = reports["validate_autosave"]
check("validate 全不变量通过且坏配置被拒绝",
      vd["ok"] and vd["bad_config_rejected"] and not vd["errors"],
      str(vd.get("errors"))[:200])
mt = reports["metrics_autosave"]
check("metrics 六项需求全部达成", mt["ok"] and mt["all_requirements_met"]
      and mt["requirements_met"] == mt["requirements_total"])
au = reports["audit_autosave"]
check("audit 六阶段覆盖且 audit_seq 单调",
      au["ok"] and au["all_stages_ran"] and au["audit_seq_monotonic"]
      and au["event_count"] > 10)
fb = reports["fallback_autosave"]
check("fallback 六场景矩阵全部安全 + 主文档重建成功",
      fb["all_safe"] and fb["scenario_count"] == 6
      and fb["document_recovery"]["ok"] is True)
dt = reports["determinism_autosave"]
check("determinism 两次运行规范化状态零差异",
      dt["deterministic"] is True and dt["diff"] == []
      and dt["snapshot_digest_a"] == dt["snapshot_digest_b"])
rp = reports["replay_autosave"]
check("replay 内置脚本 4 步全部成功且跨运行一致",
      rp["ok"] and rp["replay_matches"] and rp["run_ok"]
      and rp["replayed"] == 4)

print("\n== 8. 额外端到端：真实工作区重启 + 信封校验 ==")
with tempfile.TemporaryDirectory(prefix="asv-verify-e2e-") as td:
    root = Path(td) / "ws"
    ws = m.AutosaveWorkspace(root, device="device-A",
                             clock=m.FakeClock(2_000_000_000.0, step=1.0))
    ws.save("端到端基线\n", source="init")
    ws.append_edit("端到端基线\n", "端到端基线\n中间新增内容\n")
    ws.save("端到端基线\n中间新增内容\n", source="autosave")
    reopened = m.AutosaveWorkspace(root, device="device-A")
    check("重开后 head seq=2 且文档一致",
          reopened.index["head"]["seq"] == 2
          and reopened.current_text() == "端到端基线\n中间新增内容\n")
    envelope = json.loads((root / "versions" / "v000002.json").read_text("utf-8"))
    seal_ok, seal_errors = m.verify_sealed(envelope)
    check("快照是带 SHA-256 校验和与内容哈希的信封且校验通过",
          seal_ok and envelope.get("content_sha") == m.sha256_text(envelope["content"])
          and not seal_errors, str(seal_errors))
    chain = reopened.journal.verify_chain()
    check("重启后增量日志校验链完整、重放等于文档",
          chain["ok"] and reopened.journal.replay(reopened.initial_base_text())
          == reopened.current_text())
    # 直接调用差异合并入口的规格驱动路径（两处不相邻的行修改）。
    spec_merge = m.asv_diff_merge({"base": "a\nb\nc\nd\n",
                                    "ours": "a\nA\nc\nd\n",
                                    "theirs": "a\nb\nc\nD\n"})
    check("asv_diff_merge 规格驱动三方合并可用",
          spec_merge["ok"] and "A" in spec_merge["text"] and "D" in spec_merge["text"],
          str(spec_merge.get("conflicts")))
    spec_ver = m.asv_version_compare({"a": {"seq": 1}, "b": {"seq": 3}})
    check("asv_version_compare 规格驱动比对可用",
          spec_ver["ok"] and spec_ver["relation"] == "older",
          str(spec_ver.get("error", "")))

print()
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
