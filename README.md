# pairwise-autosave-conflict

## 领域

应用开发

## 主题

自动保存与外部修改冲突

## 说明

保存按差异合并、冲突按版本、草稿按增量。

## 目录

- `desktop/__init__.py`
- `desktop/autosave.py`：15 个入口的完整实现（6 个 `asv_*` 修复入口 +
  `load/build/render/validate/metrics/audit/fallback/determinism/replay`
  九个生命周期入口），全部仅用 Python 标准库
- `tests/test_autosave.py`：题目自带的 15 个契约冒烟用例（`fn(1) is not None`）
- `tests/test_autosave_behavior.py`：46 个对抗性行为回归用例（真实
  `tmp_path` 落盘、线程监听/并发写、真实 OS 故障与篡改检测）
- `verify_behaviors.py`：不依赖 pytest 的独立行为自检（57 项证据断言，
  退出码 0/1）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q          # 61 passed（15 契约 + 46 行为）
python verify_behaviors.py   # ALL PASS，退出码 0
```

所有 15 个公开入口在 `fn(1)` 时运行确定性演示并返回
`{"ok": True, ...}` 报告字典；传入 dict 规格或位置参数时驱动同一套真实
引擎。入口边界统一捕获异常并结构化为 `{"ok": False, "error": ...}`，
契约调用永不抛异常。

## 事故与修复对照

| 题目中的事故 | 修复原则 | 实现机制（`desktop/autosave.py`） |
| --- | --- | --- |
| 每 30 秒自动保存，第二次保存把第一次的中间修改覆盖，中段内容消失 | 保存按差异合并 | 行级 diff hunk（`diff_hunks`）+ 三方合并（`merge_three_way`，base/ours/theirs 区间聚合，不相交行修改同时保留、同区分叉输出冲突标记）；连续保存的增量进入校验日志并重放，`demo_diff_merge` 复现 A/B 两段都在与旧整文覆盖丢 A 的对照 |
| 同一文件两台机器打开，后保存方静默覆盖先保存版本 | 冲突按版本比对 | 单调 `seq` + 版本向量 + 内容 SHA-256 的乐观 CAS（`compare_versions` / `VersionedFileStore.push`）：过期基线自动三方合并为 v2（向量 `{A:1,B:1}`），同一行分叉返回 `status="conflict"` 且不写入，先保存版本保留 |
| 文件被外部程序改过，应用无提示，继续保存后外部改动全丢 | 外部改动按监听提示 | 纯标准库轮询监听器 `FileWatcher`（mtime/size/SHA-256，支持后台线程与回调，自己写后 `baseline` 不误报）；`AutosaveWorkspace.save_aware` 发现外部变化即通知（`EXTERNAL_CHANGE_MERGED` / `EXTERNAL_CHANGE_CONFLICT`）并把外部内容纳入三方合并 |
| 自动保存失败界面无任何提示，用户以为已存上 | 失败按显式提示 | 保存异常在入口边界转为 `SAVE_FAILED` 通知（级别/中文标题正文/可重试，`NoticeBoard` 持久化 `notices.jsonl` 并推订阅者，`render_notice` 渲染横幅）；真实 `EISDIR` 故障与 ENOSPC 注入均验证；草稿日志先落盘，`retry_failed_save` 成功后有 `SAVE_RECOVERED` 反馈 |
| 关窗口重开只恢复十分钟前草稿，最近两次编辑缺失 | 草稿按增量落盘 | append-only `Journal`：每个编辑批次把 diff hunk 作为一条带 `jseq`、`prev_sha` 链与 SHA-256 校验和的 JSONL 记录立即 fsync；重开 `Journal` 校验链并 `replay` 重建最新稿；篡改可被 `verify_chain` 检出 |
| 恢复时无法选择恢复到哪个时刻 | 恢复按时间线选择 | `timeline()` 把增量编辑点与快照检查点统一排序；`restore_timeline(seq=/at=/jseq=)` 支持按快照序号、时间点（取 `ts<=at` 的最后一点）、日志序号选择，基线快照 + 增量重放重建；恢复非破坏式，损坏快照信封被拒绝 |

## 工作区落盘布局

```
<root>/
  document.md          # 主文档，同目录临时文件 + fsync + os.replace + 目录 fsync 原子替换
  journal.jsonl        # 增量编辑日志（每条 diff hunk + 前后校验链）
  index.json           # head：seq / content_sha / 版本向量
  notices.jsonl        # 显式通知历史（界面提示数据源）
  audit.jsonl          # 审计事件（audit_seq 单调）
  versions/v000001.json ...  # 带 checksum + content_sha 的快照信封
```

九个生命周期入口把上述原语编排成流水线：`load_autosave` 重开引导、
`build_autosave` 给出 30s 间隔配置与九组件就绪状态、`render_autosave`
渲染中文状态/时间线、`validate_autosave` 校验日志链/信封/索引一致性并拒绝
坏配置、`metrics_autosave` 汇总六项需求达成、`audit_autosave` 输出单调
审计序列、`fallback_autosave` 跑六场景降级矩阵 + 主文档删除重建、
`determinism_autosave` 双跑规范化状态零差异、`replay_autosave` 重放
确定性操作脚本。

## 初始状态

初始提交 `e8f57d2 初始失败环境` 中 15 个入口全部抛出
`NotImplementedError`，15 个契约用例全部失败；本实现后
`python -m pytest -q` 为 61 passed，`python verify_behaviors.py`
输出 `ALL PASS`（退出码 0）。
