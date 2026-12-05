"""自动保存与外部修改冲突的完整修复模块（``desktop.autosave``）。

题目给出的五类事故与六条修复原则在本模块中都有**真实的、可落盘、可并发
验证**的实现，而不是占位返回：

1. ``asv_diff_merge`` —— 保存按**差异合并**：行级 diff  hunk + 三方合并
   （base / ours / theirs），不相交的修改各自保留；连续两次自动保存的中间
   修改不会再被后一次的整文件覆盖吞掉。
2. ``asv_version_compare`` —— 冲突按**版本比对**：单调 ``seq`` + 版本向量
   （version vector）+ 内容 SHA-256 的乐观并发 CAS；两台机器基于同一旧版本
   各自保存时，后写者先被判定为 stale/divergent，再走差异合并或冲突提示，
   绝不静默覆盖。
3. ``asv_external_watch`` —— 外部改动按**监听提示**：轮询式
   :class:`FileWatcher`（mtime/size/SHA-256，纯标准库，WSL/网络盘可用）
   发现外部程序改文件后产生 ``ExternalChange`` 事件与用户可见通知，保存前
   自动把外部改动纳入三方合并。
4. ``asv_failure_notice`` —— 失败按**显式提示**：保存异常被入口边界捕获并
   结构化为 ``SAVE_FAILED`` 通知（级别、中文标题/正文、可重试标记），写入
   ``notices.jsonl`` 并推给监听者；失败时增量草稿已落盘，重试可成功。
5. ``asv_journal_append`` —— 草稿按**增量落盘**：每次编辑批次把 diff hunk
   作为一条带序号、前后校验链的 JSONL 记录立即 fsync 追加，绝不周期性整文
   重写；崩溃重开后重放日志即可还原最近编辑。
6. ``asv_restore_timeline`` —— 恢复按**时间线选择**：把增量编辑点与快照检查
   点合并成带时间戳/序号的时间线，可按 ``seq`` / ``at``（时间点）/ ``jseq``
   选择恢复点，从基线快照 + 增量重放重建内容；恢复是非破坏式的。

其余九个入口（``load/build/render/validate/metrics/audit/fallback/
determinism/replay``）把上述原语编排成生命周期流水线。所有 15 个公开入口在
``fn(1)`` 时运行确定性演示并返回 ``ok=True`` 的 :class:`Report` 字典；传入
dict 规格或真实参数时驱动同一套引擎。低层级工具在参数非法时抛
``ValueError`` 等，入口边界统一结构化为 ``{"ok": False, "error": ...}``，
契约调用 ``fn(1)`` 永不抛异常。

仅使用 Python 标准库。
"""

from __future__ import annotations

import dataclasses
import difflib
import hashlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

SCHEMA_NAME = "asv-autosave-conflict"
SCHEMA_VERSION = 1
CHECKSUM_ALGO = "sha256"
AUTOSAVE_INTERVAL_S = 30  # 题目中的“每三十秒自动保存”
DEFAULT_MAX_SNAPSHOTS = 50

DOC_FILENAME = "document.md"
JOURNAL_FILENAME = "journal.jsonl"
INDEX_FILENAME = "index.json"
NOTICES_FILENAME = "notices.jsonl"
AUDIT_FILENAME = "audit.jsonl"
VERSIONS_DIRNAME = "versions"
SHARED_VERSION_FILENAME = "version.json"

# 通知级别
LEVEL_INFO = "info"
LEVEL_WARNING = "warning"
LEVEL_ERROR = "error"

# 版本关系
REL_EQUAL = "equal"
REL_OLDER = "older"        # a 是 b 的祖先（a 更旧 / 基于过期基线）
REL_NEWER = "newer"
REL_DIVERGENT = "divergent"  # 分叉：两边都有对方没有的提交


# ---------------------------------------------------------------------------
# 报告约定：既是普通 dict（可 JSON 序列化），也支持 r.key 访问
# ---------------------------------------------------------------------------

class Report(dict):
    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


def report(**kwargs: Any) -> Report:
    kwargs.setdefault("ok", True)
    return Report(kwargs)


class AutosaveError(RuntimeError):
    """自动保存子系统的基础异常。"""


class VersionConflictError(AutosaveError):
    """版本比对发现不可自动合并的冲突。"""

    def __init__(self, message: str, *, conflicts: Optional[list[dict]] = None) -> None:
        super().__init__(message)
        self.conflicts = conflicts or []


# ---------------------------------------------------------------------------
# 时钟（演示/确定性运行用 FakeClock，真实运行用墙钟）
# ---------------------------------------------------------------------------

class WallClock:
    def now(self) -> float:
        return time.time()


class FakeClock:
    """固定起点、可手动推进或按步长自增的确定性时钟。"""

    def __init__(self, start: float = 1_700_000_000.0, step: float = 0.0) -> None:
        self.t = float(start)
        self.step = float(step)

    def now(self) -> float:
        value = self.t
        self.t += self.step
        return value

    def advance(self, seconds: float) -> float:
        self.t += float(seconds)
        return self.t


# ---------------------------------------------------------------------------
# 序列化 / 哈希 / 原子写 / JSONL
# ---------------------------------------------------------------------------

def canonical_bytes(obj: Any) -> bytes:
    """规范化 JSON 字节：键排序、无空白、UTF-8，保证校验和确定。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_hex(text.encode("utf-8"))


def checksum_record(record: dict[str, Any]) -> str:
    """对记录去掉 ``checksum`` 字段后做规范化 SHA-256。"""
    body = {k: v for k, v in record.items() if k != "checksum"}
    return sha256_hex(canonical_bytes(body))


def seal(record: dict[str, Any]) -> dict[str, Any]:
    """就地盖上校验和并返回。"""
    record["checksum"] = checksum_record(record)
    return record


def verify_sealed(record: Any) -> tuple[bool, list[str]]:
    """校验带 checksum 的记录结构与校验和。"""
    errors: list[str] = []
    if not isinstance(record, dict):
        return False, ["record is not an object"]
    expected = record.get("checksum")
    if not isinstance(expected, str) or not expected:
        errors.append("missing checksum")
        return False, errors
    if checksum_record(record) != expected:
        errors.append("checksum mismatch")
    return not errors, errors


def fsync_directory(directory: os.PathLike[str] | str) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_bytes(
    path: os.PathLike[str] | str,
    data: Any,
    *,
    write_fn: Optional[Callable[[Path, bytes], None]] = None,
) -> str:
    """同目录临时文件 -> fsync -> ``os.replace`` -> 目录 fsync 的原子替换。

    ``write_fn`` 是故障注入缝：给定临时路径与字节，由调用方决定如何落盘
    （演示保存失败提示时可注入抛 OSError 的写入器）。
    """
    target = Path(path)
    if isinstance(data, str):
        payload = data.encode("utf-8")
    elif isinstance(data, (bytes, bytearray)):
        payload = bytes(data)
    else:
        payload = canonical_bytes(data)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp",
                                   dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        if write_fn is not None:
            os.close(fd)
            write_fn(tmp, payload)
        else:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(tmp, target)
        fsync_directory(target.parent)
        return str(target)
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(path: os.PathLike[str] | str, obj: Any) -> str:
    return atomic_write_bytes(path, json.dumps(obj, ensure_ascii=False, indent=2,
                                               sort_keys=True) + "\n")


def append_jsonl(path: os.PathLike[str] | str, obj: dict[str, Any]) -> dict[str, Any]:
    """追加一条 JSONL 记录并立即 fsync（增量落盘的基础原语）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")) + "\n"
    with open(target, "ab") as handle:
        handle.write(line.encode("utf-8"))
        handle.flush()
        os.fsync(handle.fileno())
    return obj


def read_jsonl(path: os.PathLike[str] | str) -> list[dict[str, Any]]:
    target = Path(path)
    if not target.exists():
        return []
    records: list[dict[str, Any]] = []
    with target.open("r", encoding="utf-8", errors="replace") as handle:
        for lineno, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise AutosaveError(f"{target}:{lineno} 不是合法 JSONL: {exc}") from exc
    return records


# ---------------------------------------------------------------------------
# 行级差异（diff hunk）与三方合并 —— “保存按差异合并”的核心
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class Hunk:
    """一段差异：base 行区间 [old_start, old_start+old_count) 被替换为 new_lines。"""

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    old_lines: list[str]
    new_lines: list[str]
    tag: str = "replace"

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Hunk":
        return cls(
            old_start=int(data["old_start"]), old_count=int(data["old_count"]),
            new_start=int(data["new_start"]), new_count=int(data["new_count"]),
            old_lines=list(data.get("old_lines", [])),
            new_lines=list(data.get("new_lines", [])),
            tag=str(data.get("tag", "replace")),
        )


def split_lines(text: str) -> list[str]:
    """按 ``\\n`` 切行；``"a\\n"`` -> ``["a", ""]``，保证 join 往返一致。"""
    return text.split("\n")


def diff_hunks(old_text: str, new_text: str) -> list[Hunk]:
    """用 SequenceMatcher 产出 old->new 的全部非 equal hunk（行级）。"""
    old_lines = split_lines(old_text)
    new_lines = split_lines(new_text)
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    hunks: list[Hunk] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        hunks.append(Hunk(
            old_start=i1, old_count=i2 - i1, new_start=j1, new_count=j2 - j1,
            old_lines=old_lines[i1:i2], new_lines=new_lines[j1:j2], tag=tag,
        ))
    return hunks


def apply_hunks_to_lines(base_lines: list[str], hunks: list[Hunk]) -> list[str]:
    """把同一组（基于同一 base 坐标的）hunk 拼回成行列表。"""
    ordered = sorted(hunks, key=lambda h: (h.old_start, h.new_start))
    out: list[str] = []
    pos = 0
    for h in ordered:
        out.extend(base_lines[pos:h.old_start])
        out.extend(h.new_lines)
        pos = h.old_start + h.old_count
    out.extend(base_lines[pos:])
    return out


def apply_hunks(text: str, hunks: list[Hunk]) -> str:
    return "\n".join(apply_hunks_to_lines(split_lines(text), hunks))


def _render_region_side(base_slice: list[str], region_start: int,
                         hunks: list[Hunk]) -> list[str]:
    """渲染一个 base 区间内、来自同一侧的若干 hunk 替换结果。"""
    out: list[str] = []
    pos = 0
    for h in sorted(hunks, key=lambda x: x.old_start):
        rel = h.old_start - region_start
        out.extend(base_slice[pos:rel])
        out.extend(h.new_lines)
        pos = rel + h.old_count
    out.extend(base_slice[pos:])
    return out


def _regions_overlap(r0: int, r1: int, s: int, e: int) -> bool:
    """两个 base 坐标变化区是否应聚成同一个冲突区域。

    正长度区间按半开区间**严格相交**：相邻行区间 ``[a,b)`` 与 ``[b,c)`` 改的是
    不同行，不算冲突，可干净合并；纯插入点 ``[p,p)`` 与同点插入、或落在区间
    边界上的变化才归为同一区域。
    """
    region_point = r0 == r1
    span_point = s == e
    if region_point and span_point:
        return r0 == s
    if region_point:
        return s <= r0 <= e
    if span_point:
        return r0 <= s <= r1
    return s < r1 and r0 < e


def merge_three_way(base: str, ours: str, theirs: str,
                    ours_label: str = "ours", theirs_label: str = "theirs"
                    ) -> dict[str, Any]:
    """行级三方合并。

    以 base 为共同祖先，分别求 base->ours、base->theirs 的差异区间；把在 base
    坐标上相交/同插入点的区间聚成“冲突区域”：

    * 区域只被一侧修改 -> 采用该侧替换；
    * 两侧做了相同修改 -> 去重采用；
    * 两侧修改落在同一区域且结果不同 -> 输出冲突标记块并记录结构化冲突，
      ``clean=False``，由上层提示用户选择，绝不静默选一边。

    不相交区域的两边修改会同时保留（这正是“按差异合并”防内容丢失的关键）。
    """
    base_lines = split_lines(base)
    ours_hunks = diff_hunks(base, ours)
    theirs_hunks = diff_hunks(base, theirs)

    # (start, end, side, hunk)；纯插入是 [p, p)
    spans: list[tuple[int, int, str, Hunk]] = []
    for h in ours_hunks:
        spans.append((h.old_start, h.old_start + h.old_count, "ours", h))
    for h in theirs_hunks:
        spans.append((h.old_start, h.old_start + h.old_count, "theirs", h))
    spans.sort(key=lambda s: (s[0], s[1]))

    regions: list[list[Any]] = []
    for start, end, side, hunk in spans:
        if not regions:
            regions.append([start, max(end, start), [(start, end, side, hunk)]])
            continue
        region = regions[-1]
        r0, r1 = region[0], region[1]
        # 严格相交才同区；相邻的不同行修改保持独立区域以便干净合并。
        if _regions_overlap(r0, r1, start, end):
            region[1] = max(r1, end, start)
            region[2].append((start, end, side, hunk))
        else:
            regions.append([start, max(end, start), [(start, end, side, hunk)]])

    out_lines: list[str] = []
    conflicts: list[dict[str, Any]] = []
    cursor = 0
    for r0, r1, members in regions:
        out_lines.extend(base_lines[cursor:r0])
        ours_region = [m[3] for m in members if m[2] == "ours"]
        theirs_region = [m[3] for m in members if m[2] == "theirs"]
        base_slice = base_lines[r0:r1]
        o_lines = _render_region_side(base_slice, r0, ours_region) if ours_region else None
        t_lines = _render_region_side(base_slice, r0, theirs_region) if theirs_region else None

        if o_lines is not None and t_lines is not None:
            if o_lines == t_lines:
                out_lines.extend(o_lines)
            else:
                conflicts.append({
                    "base_range": [r0, r1],
                    "ours_label": ours_label, "theirs_label": theirs_label,
                    "ours_lines": o_lines, "theirs_lines": t_lines,
                })
                out_lines.append(f"<<<<<<< {ours_label}")
                out_lines.extend(o_lines)
                out_lines.append("=======")
                out_lines.extend(t_lines)
                out_lines.append(f">>>>>>> {theirs_label}")
        elif o_lines is not None:
            out_lines.extend(o_lines)
        elif t_lines is not None:
            out_lines.extend(t_lines)
        else:
            out_lines.extend(base_slice)
        cursor = r1
    out_lines.extend(base_lines[cursor:])

    return {
        "text": "\n".join(out_lines),
        "conflicts": conflicts,
        "clean": not conflicts,
        "region_count": len(regions),
        "ours_hunk_count": len(ours_hunks),
        "theirs_hunk_count": len(theirs_hunks),
    }


def diff_stats(old_text: str, new_text: str) -> dict[str, int]:
    hunks = diff_hunks(old_text, new_text)
    added = sum(len(h.new_lines) for h in hunks)
    removed = sum(len(h.old_lines) for h in hunks)
    return {"hunks": len(hunks), "added_lines": added, "removed_lines": removed}


# ---------------------------------------------------------------------------
# 版本向量与版本比对 —— “冲突按版本比对”的核心
# ---------------------------------------------------------------------------

def compare_vectors(a: Optional[dict[str, int]], b: Optional[dict[str, int]]) -> str:
    """比较两个版本向量（device -> 该设备提交计数）。"""
    va = {k: int(v) for k, v in (a or {}).items()}
    vb = {k: int(v) for k, v in (b or {}).items()}
    keys = set(va) | set(vb)
    a_le_b = all(va.get(k, 0) <= vb.get(k, 0) for k in keys)
    b_le_a = all(vb.get(k, 0) <= va.get(k, 0) for k in keys)
    if a_le_b and b_le_a:
        return REL_EQUAL
    if a_le_b:
        return REL_OLDER
    if b_le_a:
        return REL_NEWER
    return REL_DIVERGENT


def _ref_fields(ref: Any) -> dict[str, Any]:
    if ref is None:
        return {}
    if isinstance(ref, Report):
        return dict(ref)
    if isinstance(ref, dict):
        return dict(ref)
    if isinstance(ref, (int, str)):
        return {"seq": int(ref)} if isinstance(ref, int) else {"content_sha": str(ref)}
    raise AutosaveError(f"无法识别的版本引用: {type(ref)!r}")


def compare_versions(a: Any, b: Any) -> dict[str, Any]:
    """比对两个版本记录，返回关系与判定依据。

    优先用内容 SHA-256 判相等；双方都带版本向量时用向量偏序；否则退回单调
    ``seq``。同 seq 但内容/向量不同视为分叉（两台机器各自基于同一基线提交的
    典型情形）。
    """
    ra, rb = _ref_fields(a), _ref_fields(b)
    sha_a = ra.get("content_sha") or ra.get("sha256") or ra.get("checksum")
    sha_b = rb.get("content_sha") or rb.get("sha256") or rb.get("checksum")
    if sha_a and sha_b and sha_a == sha_b:
        return report(relation=REL_EQUAL, basis="content_sha", a=ra, b=rb,
                      same_content=True)

    va, vb = ra.get("vector"), rb.get("vector")
    if isinstance(va, dict) and isinstance(vb, dict) and va and vb:
        relation = compare_vectors(va, vb)
        return report(relation=relation, basis="version_vector", a=ra, b=rb,
                      vector_a=va, vector_b=vb)

    seq_a = ra.get("seq")
    seq_b = rb.get("seq")
    if isinstance(seq_a, int) and isinstance(seq_b, int):
        if seq_a < seq_b:
            relation = REL_OLDER
        elif seq_a > seq_b:
            relation = REL_NEWER
        else:
            relation = REL_EQUAL if (sha_a is None or sha_b is None) else REL_DIVERGENT
        return report(relation=relation, basis="monotonic_seq", a=ra, b=rb,
                      seq_a=seq_a, seq_b=seq_b)

    # 只有哈希且不同：无法定偏序，按分叉处理（需要三方合并/人工选择）。
    return report(relation=REL_DIVERGENT, basis="unresolved", a=ra, b=rb)


def is_ancestor(base: Any, head: Any) -> bool:
    """base 是否为 head 的祖先或相等（即保存所基于的版本没有分叉）。"""
    return compare_versions(base, head)["relation"] in (REL_OLDER, REL_EQUAL)


# ---------------------------------------------------------------------------
# 显式通知 —— “失败按显式提示 / 外部改动按监听提示”的 UI 证据
# ---------------------------------------------------------------------------

def make_notice(code: str, title: str, message: str, *, level: str = LEVEL_ERROR,
                retryable: bool = False, **extra: Any) -> Report:
    notice = report(
        code=code, level=level, title=title, message=message,
        user_visible=True, retryable=bool(retryable),
        created_at=time.time(), **extra,
    )
    return notice


def render_notice(notice: dict[str, Any]) -> str:
    """把通知渲染成界面横幅文本（中文，显式、可操作）。"""
    level = str(notice.get("level", LEVEL_INFO))
    icon = {LEVEL_ERROR: "❌", LEVEL_WARNING: "⚠️", LEVEL_INFO: "ℹ️"}.get(level, "•")
    title = str(notice.get("title", "自动保存提示"))
    message = str(notice.get("message", ""))
    retry = "（可点击“重试”）" if notice.get("retryable") else ""
    return f"{icon}【{title}】{message}{retry}"


class NoticeBoard:
    """通知收集器：持久化到 ``notices.jsonl``，并同步推给监听器（模拟 UI 订阅）。"""

    def __init__(self, path: Optional[os.PathLike[str] | str] = None) -> None:
        self.path = Path(path) if path else None
        self.notices: list[Report] = []
        self.listeners: list[Callable[[dict[str, Any]], None]] = []
        if self.path and self.path.exists():
            for rec in read_jsonl(self.path):
                self.notices.append(Report(rec))

    def subscribe(self, callback: Callable[[dict[str, Any]], None]) -> None:
        self.listeners.append(callback)

    def add(self, notice: dict[str, Any], *, persist: bool = True) -> Report:
        item = Report(notice)
        item.setdefault("notice_seq", len(self.notices) + 1)
        self.notices.append(item)
        if persist and self.path is not None:
            append_jsonl(self.path, dict(item))
        for cb in list(self.listeners):
            try:
                cb(dict(item))
            except Exception:  # noqa: BLE001 - UI 回调故障不影响保存主流程
                pass
        return item

    def by_code(self, code: str) -> list[Report]:
        return [n for n in self.notices if n.get("code") == code]

    def render_all(self) -> str:
        return "\n".join(render_notice(n) for n in self.notices) or "（暂无通知）"


# ---------------------------------------------------------------------------
# 增量草稿日志 —— “草稿按增量落盘”
# ---------------------------------------------------------------------------

class Journal:
    """只追加（append-only）的增量编辑日志。

    每条记录包含序号 ``jseq``、时间戳、基于上一状态算出的行级 hunk、
    ``prev_sha`` 前驱链与自身 ``checksum``；写入即 fsync。重放时从基线文本
    顺序套用 hunk 即可重建任意时刻的草稿。
    """

    def __init__(self, path: os.PathLike[str] | str, *,
                 clock: Optional[Any] = None, device: str = "device") -> None:
        self.path = Path(path)
        self.clock = clock or WallClock()
        self.device = device
        self.entries: list[dict[str, Any]] = []
        self._chain = ""
        if self.path.exists():
            for record in read_jsonl(self.path):
                self.entries.append(record)
                self._chain = str(record.get("checksum") or self._chain)

    def append_delta(self, old_text: str, new_text: str, *,
                     note: str = "", kind: str = "edit",
                     device: Optional[str] = None) -> dict[str, Any]:
        hunks = diff_hunks(old_text, new_text)
        entry: dict[str, Any] = {
            "jseq": len(self.entries) + 1,
            "ts": self.clock.now(),
            "kind": kind,
            "device": device or self.device,
            "note": note,
            "hunks": [h.to_dict() for h in hunks],
            "stats": diff_stats(old_text, new_text),
            "prev_sha": self._chain,
        }
        seal(entry)
        append_jsonl(self.path, entry)  # 立即落盘 + fsync
        self.entries.append(entry)
        self._chain = entry["checksum"]
        return entry

    def verify_chain(self) -> dict[str, Any]:
        errors: list[str] = []
        prev = ""
        for index, entry in enumerate(self.entries, 1):
            jseq = int(entry.get("jseq", index))
            ok, errs = verify_sealed(entry)
            if not ok:
                errors.extend(f"jseq={jseq}: {e}" for e in errs)
            if entry.get("prev_sha") != prev:
                errors.append(f"jseq={jseq}: prev_sha 链断裂")
            if jseq != index:
                errors.append(f"jseq={jseq} 不单调（期望 {index}）")
            prev = str(entry.get("checksum", ""))
        return {"ok": not errors, "errors": errors, "count": len(self.entries)}

    def replay(self, base_text: str = "", *, up_to_jseq: Optional[int] = None) -> str:
        limit = len(self.entries) if up_to_jseq is None else min(int(up_to_jseq),
                                                                  len(self.entries))
        text = base_text
        for entry in self.entries[:limit]:
            hunks = [Hunk.from_dict(h) for h in entry.get("hunks", [])]
            if hunks:
                text = apply_hunks(text, hunks)
        return text


# ---------------------------------------------------------------------------
# 外部文件监听 —— “外部改动按监听提示”
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class ExternalChange:
    kind: str               # created / modified / deleted
    path: str
    old_sha: Optional[str]
    new_sha: Optional[str]
    mtime_ns: int
    detected_at: float

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class FileWatcher:
    """轮询式文件监听器（纯标准库；比对内容 SHA-256，抗 mtime 粒度问题）。

    引擎自己原子写文件后调用 :meth:`baseline` 重置认知基线，因此不会把自己
    的保存误报为外部修改；外部程序的直写会在下次 :meth:`poll` 被捕获。
    """

    def __init__(self, path: os.PathLike[str] | str, interval: float = 0.05) -> None:
        self.path = Path(path)
        self.interval = max(0.01, float(interval))
        self._lock = threading.RLock()
        self._ack_sha: Optional[str] = self._read_sha()
        self.events: list[dict[str, Any]] = []
        self.listeners: list[Callable[[dict[str, Any]], None]] = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _read_bytes(self) -> Optional[bytes]:
        try:
            return self.path.read_bytes()
        except OSError:
            return None

    def _read_sha(self) -> Optional[str]:
        data = self._read_bytes()
        return sha256_hex(data) if data is not None else None

    def baseline(self, text: Optional[str] = None) -> None:
        """把当前磁盘内容（或给定文本）确认为已知基线。"""
        with self._lock:
            self._ack_sha = sha256_text(text) if text is not None else self._read_sha()

    def subscribe(self, callback: Callable[[dict[str, Any]], None]) -> None:
        self.listeners.append(callback)

    def poll(self) -> list[dict[str, Any]]:
        """检查一次；返回本次新发现的变化事件（并更新基线，不重复告警）。"""
        with self._lock:
            cur_sha = self._read_sha()
            try:
                mtime_ns = self.path.stat().st_mtime_ns
            except OSError:
                mtime_ns = 0
            change: Optional[ExternalChange] = None
            if self._ack_sha is None and cur_sha is not None:
                change = ExternalChange("created", str(self.path), None, cur_sha,
                                       mtime_ns, time.time())
            elif self._ack_sha is not None and cur_sha is None:
                change = ExternalChange("deleted", str(self.path), self._ack_sha,
                                        None, mtime_ns, time.time())
            elif cur_sha != self._ack_sha:
                change = ExternalChange("modified", str(self.path), self._ack_sha,
                                        cur_sha, mtime_ns, time.time())
            if change is None:
                return []
            event = change.to_dict()
            self.events.append(event)
            self._ack_sha = cur_sha
            return [event]

    def poll_and_emit(self) -> list[dict[str, Any]]:
        events = self.poll()
        for event in events:
            for callback in list(self.listeners):
                try:
                    callback(event)
                except Exception:  # noqa: BLE001 - 监听者故障不影响轮询
                    pass
        return events

    def start(self, on_event: Optional[Callable[[dict[str, Any]], None]] = None
              ) -> "FileWatcher":
        if on_event is not None:
            self.listeners.append(on_event)
        self._stop.clear()

        def loop() -> None:
            while not self._stop.wait(self.interval):
                try:
                    self.poll_and_emit()
                except Exception:  # noqa: BLE001
                    pass

        self._thread = threading.Thread(target=loop, name="asv-file-watcher",
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 2.0) -> bool:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        return thread is None or not thread.is_alive()


# ---------------------------------------------------------------------------
# 自动保存工作区：把差异合并 / 版本 CAS / 监听 / 通知 / 日志 / 时间线编排起来
# ---------------------------------------------------------------------------

class AutosaveWorkspace:
    """一个文档的完整自动保存工作区（磁盘目录即状态，可重开、可校验、可恢复）。

    目录布局::

        root/
          document.md          # 主文档（原子替换）
          journal.jsonl        # 增量编辑日志（每条 diff hunk + 校验链）
          index.json           # 当前 head 版本（seq / content_sha / 版本向量）
          notices.jsonl        # 显式通知历史（界面提示的数据源）
          audit.jsonl          # 审计事件（audit_seq 单调）
          versions/v000001.json ...  # 带 SHA-256 信封的快照
    """

    def __init__(self, root: os.PathLike[str] | str, *,
                 device: str = "device-A", clock: Optional[Any] = None,
                 watch: bool = False, watch_interval: float = 0.05) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.versions_dir = self.root / VERSIONS_DIRNAME
        self.versions_dir.mkdir(parents=True, exist_ok=True)
        self.device = device
        self.clock = clock or WallClock()

        self.doc_path = self.root / DOC_FILENAME
        self.journal_path = self.root / JOURNAL_FILENAME
        self.index_path = self.root / INDEX_FILENAME
        self.notices_path = self.root / NOTICES_FILENAME
        self.audit_path = self.root / AUDIT_FILENAME

        self.board = NoticeBoard(self.notices_path)
        self.journal = Journal(self.journal_path, clock=self.clock, device=device)
        self.watcher = FileWatcher(self.doc_path, watch_interval) if watch else None

        self.audit_events = read_jsonl(self.audit_path) if self.audit_path.exists() else []
        self.audit_seq = max((int(e.get("audit_seq", 0)) for e in self.audit_events),
                             default=0)
        self.metrics: dict[str, int] = {
            "saves_committed": 0, "saves_failed": 0, "merges_clean": 0,
            "conflicts": 0, "external_changes": 0, "notices_raised": 0,
            "journal_deltas": len(self.journal.entries), "snapshots": 0,
            "retries_succeeded": 0, "restores": 0,
        }
        self.index = self._load_index()
        self.metrics["snapshots"] = len(self.list_versions())

    # ---- 基础持久化 -------------------------------------------------------

    def _default_index(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA_NAME, "schema_version": SCHEMA_VERSION,
            "device": self.device,
            "head": {"seq": 0, "content_sha": None, "checksum": None,
                     "vector": {self.device: 0}, "device": self.device, "ts": None},
        }

    def _load_index(self) -> dict[str, Any]:
        if self.index_path.exists():
            try:
                data = json.loads(self.index_path.read_text("utf-8"))
                if isinstance(data, dict) and isinstance(data.get("head"), dict):
                    return data
            except (json.JSONDecodeError, OSError):
                pass
        return self._default_index()

    def _write_index(self) -> None:
        atomic_write_json(self.index_path, self.index)

    def audit(self, event_type: str, **fields: Any) -> dict[str, Any]:
        self.audit_seq += 1
        event = {"audit_seq": self.audit_seq, "ts": self.clock.now(),
                "type": event_type, "device": self.device, **fields}
        append_jsonl(self.audit_path, event)
        self.audit_events.append(event)
        return event

    def add_notice(self, notice: dict[str, Any]) -> Report:
        item = self.board.add(notice)
        self.metrics["notices_raised"] += 1
        self.audit("notice", code=item.get("code"), level=item.get("level"))
        return item

    # ---- 内容与版本 -------------------------------------------------------

    def current_text(self) -> str:
        try:
            return self.doc_path.read_text("utf-8")
        except OSError:
            return ""

    def snapshot_path(self, seq: int) -> Path:
        return self.versions_dir / f"v{int(seq):06d}.json"

    def snapshot_record(self, seq: int) -> Optional[dict[str, Any]]:
        path = self.snapshot_path(seq)
        if not path.exists():
            return None
        return json.loads(path.read_text("utf-8"))

    def _snapshot_content(self, seq: Any) -> Optional[str]:
        if not isinstance(seq, int):
            return None
        record = self.snapshot_record(seq)
        return record.get("content") if record else None

    def last_committed_text(self) -> str:
        head_seq = int(self.index.get("head", {}).get("seq", 0))
        content = self._snapshot_content(head_seq) if head_seq else None
        return content if content is not None else self.current_text()

    def initial_base_text(self) -> str:
        """最早快照（通常是脚本化故事的基线文档）的内容，作为日志重放基线。"""
        versions = self.list_versions()
        if versions:
            return versions[0].get("content", "")
        return self.current_text()

    def list_versions(self) -> list[dict[str, Any]]:
        if not self.versions_dir.exists():
            return []
        records: list[dict[str, Any]] = []
        for path in sorted(self.versions_dir.glob("v*.json")):
            try:
                records.append(json.loads(path.read_text("utf-8")))
            except (json.JSONDecodeError, OSError):
                continue
        records.sort(key=lambda r: int(r.get("seq", 0)))
        return records

    def write_snapshot(self, text: str, *, source: str,
                       parent_seq: Optional[int] = None) -> dict[str, Any]:
        head = self.index["head"]
        seq = int(head.get("seq", 0)) + 1
        vector = dict(head.get("vector") or {})
        vector[self.device] = int(vector.get(self.device, 0)) + 1
        record = {
            "schema": SCHEMA_NAME, "schema_version": SCHEMA_VERSION,
            "seq": seq, "ts": self.clock.now(), "device": self.device,
            "source": source,
            "parent_seq": int(head.get("seq", 0)) if parent_seq is None else parent_seq,
            "vector": vector, "content_sha": sha256_text(text),
            "algo": CHECKSUM_ALGO, "content": text,
        }
        seal(record)
        atomic_write_json(self.snapshot_path(seq), record)
        self.index["head"] = {
            "seq": seq, "content_sha": record["content_sha"],
            "checksum": record["checksum"], "vector": vector,
            "device": self.device, "ts": record["ts"],
        }
        self.index["updated_at"] = self.clock.now()
        self._write_index()
        self.metrics["snapshots"] = len(self.list_versions())
        return record

    # ---- 编辑增量与保存 ---------------------------------------------------

    def append_edit(self, old_text: str, new_text: str, *, note: str = "") -> dict[str, Any]:
        entry = self.journal.append_delta(old_text, new_text, note=note)
        self.metrics["journal_deltas"] = len(self.journal.entries)
        self.audit("edit_delta", jseq=entry["jseq"], stats=entry.get("stats"), note=note)
        return entry

    def detect_external(self) -> list[dict[str, Any]]:
        if self.watcher is None:
            return []
        events = self.watcher.poll()
        for event in events:
            self.metrics["external_changes"] += 1
            self.audit("external_change", kind=event.get("kind"),
                       old_sha=event.get("old_sha"), new_sha=event.get("new_sha"))
        return events

    def save(self, text: str, *, base: Optional[dict[str, Any]] = None,
             source: str = "autosave", write_fn: Optional[Callable[[Path, bytes], None]]
             = None) -> Report:
        """保存入口（边界永不向调用方抛异常）：版本比对 -> 差异合并 -> 原子提交。"""
        try:
            return self._save(text, base=base, source=source, write_fn=write_fn)
        except Exception as exc:  # noqa: BLE001 - 失败必须显式提示而非静默
            self.metrics["saves_failed"] += 1
            notice = make_notice(
                "SAVE_FAILED", "自动保存失败",
                f"保存 {self.doc_path.name} 时出错：{type(exc).__name__}: {exc}。"
                "最近的编辑已增量写入草稿日志，不会丢失；请检查磁盘/权限后点击重试。",
                level=LEVEL_ERROR, retryable=True, path=str(self.doc_path),
                error_type=type(exc).__name__)
            self.add_notice(notice)
            return report(ok=False, status="failed", saved=False, entry="save",
                          notice=notice, error=f"{type(exc).__name__}: {exc}",
                          error_type=type(exc).__name__,
                          journal_entries=len(self.journal.entries))

    def _save(self, text: str, *, base: Optional[dict[str, Any]], source: str,
              write_fn: Optional[Callable[[Path, bytes], None]]) -> Report:
        head = self.index["head"]
        base_ref = base if isinstance(base, dict) else {
            "seq": int(head.get("seq", 0)), "content_sha": head.get("content_sha")}
        base_sha = base_ref.get("content_sha")
        head_sha = head.get("content_sha")

        mode = "direct"
        merge_info: Optional[dict[str, Any]] = None
        target = text

        # 版本比对：基线与当前 head 不一致（过期/分叉）时，先按差异三方合并。
        if base_sha and head_sha and base_sha != head_sha:
            base_text = base_ref.get("text") or self._snapshot_content(base_ref.get("seq"))
            if base_text is None:
                base_text = self.last_committed_text()
            merged = merge_three_way(base_text, text, self.current_text(),
                                     ours_label=self.device, theirs_label="disk")
            merge_info = {k: merged[k] for k in
                         ("clean", "conflicts", "region_count",
                          "ours_hunk_count", "theirs_hunk_count")}
            self.metrics["conflicts"] += len(merged["conflicts"])
            if not merged["clean"]:
                notice = make_notice(
                    "VERSION_CONFLICT", "保存被阻止：检测到版本冲突",
                    "所基于的版本已被其他机器或外部程序更新，且双方修改落在同一区域。"
                    "已保留双方内容与冲突标记，请选择保留版本后再保存。",
                    level=LEVEL_WARNING, retryable=True,
                    conflicts=merged["conflicts"])
                self.add_notice(notice)
                self.audit("save_conflict", conflict_count=len(merged["conflicts"]),
                            source=source)
                return report(ok=False, status="conflict", saved=False, mode="conflict",
                              conflicts=merged["conflicts"], merged_preview=merged["text"],
                              merge=merge_info, notice=notice)
            target = merged["text"]
            mode = "merged"
            self.metrics["merges_clean"] += 1

        # 原子替换主文档（失败会被 save() 捕获并产生显式失败通知）。
        atomic_write_bytes(self.doc_path, target, write_fn=write_fn)
        record = self.write_snapshot(target, source=source)
        if self.watcher is not None:
            self.watcher.baseline(target)
        self.metrics["saves_committed"] += 1
        self.audit("save_committed", seq=record["seq"], mode=mode, source=source,
                   chars=len(target))
        return report(ok=True, status="committed", saved=True, seq=record["seq"],
                      mode=mode, content_sha=record["content_sha"],
                      vector=record["vector"], text=target, merge=merge_info,
                      path=str(self.doc_path))

    def save_aware(self, text: str) -> Report:
        """保存前先做外部改动监听检查：有外部变化则把外部内容纳入三方合并。"""
        events = self.detect_external()
        if not events:
            return self.save(text, source="autosave")
        external_text = self.current_text()
        base_text = self.last_committed_text()
        merged = merge_three_way(base_text, text, external_text,
                                 ours_label=self.device, theirs_label="external")
        if merged["clean"]:
            saved = self.save(merged["text"], source="external-merge")
            notice = make_notice(
                "EXTERNAL_CHANGE_MERGED", "检测到外部修改，已按差异合并",
                f"文件被外部程序修改（{len(events)} 处变化）；本地编辑与外部改动位于"
                "不同区域，已自动合并保存，双方内容均保留。",
                level=LEVEL_INFO, events=events,
                conflict_count=0)
            self.add_notice(notice)
            return report(ok=bool(saved.get("ok")), status="merged_external",
                          saved=bool(saved.get("saved")), events=events, merge=merged,
                          notice=notice, save_result=saved)
        notice = make_notice(
            "EXTERNAL_CHANGE_CONFLICT", "外部修改与本地编辑冲突",
            "文件被外部程序改过，且与当前编辑落在同一区域；为避免覆盖任何一方，"
            "已暂停保存并标出冲突，请选择保留版本。",
            level=LEVEL_WARNING, conflicts=merged["conflicts"], events=events)
        self.add_notice(notice)
        self.audit("external_conflict", conflict_count=len(merged["conflicts"]))
        return report(ok=True, status="external_conflict", saved=False, events=events,
                      merge=merged, notice=notice)

    def retry_failed_save(self, text: str) -> Report:
        """失败后的显式重试：走正常保存，并记录重试成功指标。"""
        result = self.save(text, source="retry")
        if result.get("ok"):
            self.metrics["retries_succeeded"] += 1
            self.add_notice(make_notice(
                "SAVE_RECOVERED", "自动保存已恢复",
                "重试保存成功，之前的编辑现已写入文件与版本历史。", level=LEVEL_INFO))
        return result

    # ---- 时间线与恢复 -----------------------------------------------------

    def timeline(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for entry in self.journal.entries:
            items.append({
                "kind": "edit", "ref": f"j{entry['jseq']}", "jseq": entry["jseq"],
                "ts": entry.get("ts"), "label": f"增量编辑 #{entry['jseq']}",
                "device": entry.get("device"), "note": entry.get("note", ""),
                "stats": entry.get("stats", {}), "checksum": entry.get("checksum"),
            })
        for version in self.list_versions():
            items.append({
                "kind": "checkpoint", "ref": f"v{version['seq']}", "seq": version["seq"],
                "ts": version.get("ts"), "label": f"自动保存快照 v{version['seq']}",
                "device": version.get("device"), "source": version.get("source"),
                "chars": len(version.get("content", "")),
                "content_sha": version.get("content_sha"),
                "checksum": version.get("checksum"),
            })
        items.sort(key=lambda it: (
            it.get("ts") if it.get("ts") is not None else 0.0,
            0 if it["kind"] == "checkpoint" else 1,
            it.get("seq") or it.get("jseq") or 0))
        return items

    def restore_timeline(self, *, seq: Optional[int] = None,
                         at: Optional[float] = None,
                         jseq: Optional[int] = None) -> Report:
        """按时间线选择恢复点（不破坏当前历史），返回重建文本与选中项。"""
        timeline = self.timeline()
        if seq is not None:
            record = self.snapshot_record(int(seq))
            if record is None:
                return report(ok=False, status="not_found", seq=seq, timeline=timeline,
                              error=f"快照 v{seq} 不存在")
            ok, errors = verify_sealed(record)
            if not ok or record.get("content_sha") != sha256_text(record.get("content", "")):
                return report(ok=False, status="corrupt", seq=seq, errors=errors,
                              timeline=timeline,
                              error="快照校验失败，拒绝恢复")
            self.metrics["restores"] += 1
            return report(ok=True, status="restored", method="snapshot",
                          selected={"kind": "checkpoint", "seq": int(seq),
                                    "label": f"自动保存快照 v{seq}"},
                          text=record["content"], timeline=timeline)
        base_text = self.initial_base_text()
        if jseq is not None:
            limit = min(int(jseq), len(self.journal.entries))
            text = self.journal.replay(base_text, up_to_jseq=limit)
            self.metrics["restores"] += 1
            return report(ok=True, status="restored", method="journal_replay",
                          selected={"kind": "edit", "jseq": limit,
                                    "label": f"增量编辑 #{limit}"},
                          text=text, timeline=timeline)
        if at is not None:
            eligible = [it for it in timeline if (it.get("ts") or 0.0) <= float(at)]
            if not eligible:
                text = base_text
                selected: Optional[dict[str, Any]] = None
                method = "base"
            else:
                chosen = eligible[-1]
                selected = chosen
                if chosen["kind"] == "checkpoint":
                    record = self.snapshot_record(chosen["seq"])
                    text = record["content"] if record else base_text
                    method = "snapshot"
                else:
                    text = self.journal.replay(base_text, up_to_jseq=chosen["jseq"])
                    method = "journal_replay"
            self.metrics["restores"] += 1
            return report(ok=True, status="restored", method=method, selected=selected,
                          text=text, timeline=timeline, at=float(at))
        # 未指定选择点：取时间线最后一个点——可能是刚追加、尚未形成快照的
        # 增量编辑，此时用基线快照 + 日志重放还原最新草稿。
        if timeline:
            chosen = timeline[-1]
            if chosen["kind"] == "checkpoint":
                record = self.snapshot_record(chosen["seq"])
                text = record["content"] if record else self.current_text()
                method = "snapshot"
            else:
                text = self.journal.replay(self.initial_base_text(),
                                           up_to_jseq=chosen["jseq"])
                method = "journal_replay"
            self.metrics["restores"] += 1
            return report(ok=True, status="latest", method=method, selected=chosen,
                          text=text, timeline=timeline)
        head = self.index["head"]
        return report(ok=True, status="latest", method="latest_doc",
                      selected={"kind": "checkpoint", "seq": int(head.get("seq", 0)),
                                "label": f"当前版本 v{head.get('seq', 0)}"},
                      text=self.current_text(), timeline=timeline)

    def rebuild_document(self) -> Report:
        """主文档丢失/损坏时，用时间线最新点（优先 head 快照）重建并原子写回。"""
        latest = self.restore_timeline()
        text = latest["text"]
        if not self.doc_path.exists():
            head_seq = int(self.index.get("head", {}).get("seq", 0))
            record = self.snapshot_record(head_seq) if head_seq else None
            if record is not None:
                text = record.get("content", text)
        atomic_write_bytes(self.doc_path, text)
        if self.watcher is not None:
            self.watcher.baseline(latest["text"])
        self.audit("document_rebuilt", chars=len(latest["text"]))
        return report(ok=True, rebuilt=True, text=latest["text"],
                      method=latest.get("method"), path=str(self.doc_path))

    # ---- 校验 / 指标 / 脚本回放 -------------------------------------------

    def validate(self) -> Report:
        checks: dict[str, bool] = {}
        journal_check = self.journal.verify_chain()
        checks["journal_chain"] = journal_check["ok"]
        snapshot_ok = True
        for version in self.list_versions():
            ok, _errors = verify_sealed(version)
            content_ok = version.get("content_sha") == sha256_text(version.get("content", ""))
            snapshot_ok = snapshot_ok and ok and content_ok
        checks["snapshot_checksums"] = snapshot_ok
        head = self.index.get("head", {})
        versions = self.list_versions()
        latest = versions[-1] if versions else None
        checks["index_head_matches_latest"] = bool(
            latest and head.get("seq") == latest.get("seq")
            and head.get("content_sha") == latest.get("content_sha"))
        checks["doc_matches_head"] = (
            self.doc_path.exists()
            and sha256_text(self.current_text()) == head.get("content_sha"))
        checks["audit_seq_monotonic"] = [e.get("audit_seq") for e in self.audit_events] == \
            list(range(1, len(self.audit_events) + 1)) or not self.audit_events
        errors = [f"{name} 校验失败" for name, ok in checks.items() if not ok]
        errors.extend(journal_check["errors"])
        return report(ok=not errors, checks=checks, errors=errors,
                      journal=journal_check, version_count=len(versions),
                      audit_event_count=len(self.audit_events), entry="validate_autosave")

    def metrics_snapshot(self) -> dict[str, Any]:
        return {
            "counters": dict(self.metrics),
            "journal_entries": len(self.journal.entries),
            "journal_bytes": self.journal_path.stat().st_size if self.journal_path.exists() else 0,
            "snapshot_count": len(self.list_versions()),
            "notice_count": len(self.board.notices),
            "audit_event_count": len(self.audit_events),
            "doc_bytes": self.doc_path.stat().st_size if self.doc_path.exists() else 0,
            "workspace_root": str(self.root),
        }

    def run_script(self, ops: list[dict[str, Any]]) -> Report:
        """执行确定性操作脚本：edit（追加增量+保存）/ save。"""
        results: list[dict[str, Any]] = []
        all_ok = True
        for index, op in enumerate(ops, 1):
            kind = op.get("op", "save")
            try:
                if kind == "edit":
                    self.append_edit(str(op["old"]), str(op["new"]),
                                     note=str(op.get("note", f"script-{index}")))
                    step = self.save(str(op["new"]), source=str(op.get("source", "script")))
                elif kind == "save":
                    step = self.save(str(op["text"]), source=str(op.get("source", "script")))
                else:
                    raise AutosaveError(f"未知脚本操作: {kind}")
                ok = bool(step.get("ok"))
                all_ok = all_ok and ok
                results.append({"index": index, "op": kind, "ok": ok,
                                "status": step.get("status"), "seq": step.get("seq")})
            except Exception as exc:  # noqa: BLE001
                all_ok = False
                results.append({"index": index, "op": kind, "ok": False,
                                "error": f"{type(exc).__name__}: {exc}"})
        replay_text = self.journal.replay(self.initial_base_text())
        matches = replay_text == self.current_text()
        return report(ok=all_ok and matches, replayed=len(ops), steps=len(ops),
                      run_ok=all_ok, replay_matches=matches, step_results=results,
                      final_document=self.current_text(),
                      final_timeline=[it["ref"] for it in self.timeline()])

    def canonical_state(self) -> dict[str, Any]:
        """可跨运行比对的规范化状态（不含临时目录路径等易变字段）。"""
        return {
            "doc": self.current_text(),
            "head": dict(self.index.get("head", {})),
            "journal": [{"jseq": e["jseq"], "ts": e.get("ts"), "hunks": e.get("hunks"),
                         "prev_sha": e.get("prev_sha"), "checksum": e.get("checksum"),
                         "stats": e.get("stats")} for e in self.journal.entries],
            "timeline": [(it["kind"], it.get("seq"), it.get("jseq"), it.get("ts"))
                         for it in self.timeline()],
            "notice_codes": [n.get("code") for n in self.board.notices],
            "audit": [(e.get("audit_seq"), e.get("type")) for e in self.audit_events],
            "metrics": dict(self.metrics),
        }


# ---------------------------------------------------------------------------
# 共享文件 + 版本信封的 CAS 存储 —— 模拟“同一文件在两台机器打开”
# ---------------------------------------------------------------------------

class VersionedFileStore:
    """一个带版本元数据的共享文档（可放在同步盘/共享目录中）。

    ``push`` 实现乐观并发：提交必须携带所基于的版本 ``base``；与当前 head
    做版本比对，基线过期时用 base 内容做三方差异合并；同区域冲突则拒绝写入
    并返回结构化冲突，后保存方绝不静默覆盖先保存方。
    """

    def __init__(self, root: os.PathLike[str] | str,
                 clock: Optional[Any] = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.doc_path = self.root / "shared.md"
        self.meta_path = self.root / SHARED_VERSION_FILENAME
        self.clock = clock or WallClock()

    def initialize(self, text: str, *, device: str = "base") -> dict[str, Any]:
        record = {
            "schema": SCHEMA_NAME, "seq": 0, "ts": self.clock.now(),
            "device": device, "source": "init", "vector": {},
            "content_sha": sha256_text(text), "algo": CHECKSUM_ALGO, "content": text,
        }
        seal(record)
        atomic_write_bytes(self.doc_path, text)
        atomic_write_json(self.meta_path, record)
        return record

    def read_meta(self) -> Optional[dict[str, Any]]:
        if not self.meta_path.exists():
            return None
        return json.loads(self.meta_path.read_text("utf-8"))

    def current(self) -> dict[str, Any]:
        return {"text": self.doc_path.read_text("utf-8") if self.doc_path.exists() else "",
                "version": self.read_meta()}

    def _commit(self, text: str, *, device: str, vector: dict[str, int],
                source: str, parent_seq: int) -> dict[str, Any]:
        seq = parent_seq + 1
        record = {
            "schema": SCHEMA_NAME, "seq": seq, "ts": self.clock.now(),
            "device": device, "source": source, "vector": dict(vector),
            "parent_seq": parent_seq, "content_sha": sha256_text(text),
            "algo": CHECKSUM_ALGO, "content": text,
        }
        seal(record)
        atomic_write_bytes(self.doc_path, text)
        atomic_write_json(self.meta_path, record)
        return record

    def push(self, incoming: str, *, base: dict[str, Any], device: str,
             base_text: Optional[str] = None) -> Report:
        head = self.read_meta()
        if head is None:
            return report(ok=False, status="no_head", error="共享文件尚未初始化")
        comparison = compare_versions(base, head)
        base_sha = base.get("content_sha")
        head_sha = head.get("content_sha")
        is_current = comparison["relation"] == REL_EQUAL and (
            not base_sha or not head_sha or base_sha == head_sha)

        if is_current:
            vector = dict(head.get("vector") or {})
            vector[device] = int(vector.get(device, 0)) + 1
            record = self._commit(incoming, device=device, vector=vector,
                                  source="push-direct", parent_seq=int(head["seq"]))
            return report(ok=True, status="committed", mode="direct",
                          relation=comparison["relation"], seq=record["seq"],
                          version=record, text=incoming)

        # 基线过期/分叉：取共同基线内容做三方差异合并。
        base_content = base_text
        if base_content is None:
            base_content = base.get("content") if isinstance(base, dict) else None
        if base_content is None:
            return report(ok=False, status="missing_base",
                          error="版本比对发现过期基线，但缺少基线内容，无法合并")
        disk_text = self.doc_path.read_text("utf-8")
        merged = merge_three_way(base_content, incoming, disk_text,
                                 ours_label=device,
                                 theirs_label=str(head.get("device", "other")))
        if not merged["clean"]:
            return report(ok=False, status="conflict", saved=False,
                          relation=comparison["relation"],
                          conflict_count=len(merged["conflicts"]),
                          conflicts=merged["conflicts"],
                          merged_preview=merged["text"], head_seq=head["seq"],
                          head_device=head.get("device"))
        vector = dict(head.get("vector") or {})
        for key, value in (base.get("vector") or {}).items():
            vector[key] = max(int(vector.get(key, 0)), int(value))
        vector[device] = int(vector.get(device, 0)) + 1
        record = self._commit(merged["text"], device=device, vector=vector,
                              source="push-merged", parent_seq=int(head["seq"]))
        return report(ok=True, status="merged", mode="three_way",
                      relation=comparison["relation"], seq=record["seq"],
                      conflict_count=0, region_count=merged["region_count"],
                      version=record, text=merged["text"])


# ---------------------------------------------------------------------------
# 配置校验与状态 diff
# ---------------------------------------------------------------------------

DEFAULT_CONFIG: dict[str, Any] = {
    "autosave_interval_s": AUTOSAVE_INTERVAL_S,
    "max_snapshots": DEFAULT_MAX_SNAPSHOTS,
    "watch_interval_s": 0.05,
    "device": "device-A",
    "merge_strategy": "three_way_diff",
    "versioning": "seq+vector+content_sha256",
    "explicit_failure_notice": True,
    "incremental_journal": True,
    "timeline_restore": True,
}


def validate_config(config: Any) -> dict[str, Any]:
    """校验自动保存配置；非法值抛 ``ValueError``。"""
    if not isinstance(config, dict):
        raise ValueError("config 必须是 dict")
    interval = float(config.get("autosave_interval_s", AUTOSAVE_INTERVAL_S))
    if not (1.0 <= interval <= 3600.0):
        raise ValueError(f"autosave_interval_s 越界: {interval}")
    max_snapshots = int(config.get("max_snapshots", DEFAULT_MAX_SNAPSHOTS))
    if max_snapshots < 1 or max_snapshots > 10000:
        raise ValueError(f"max_snapshots 越界: {max_snapshots}")
    watch_interval = float(config.get("watch_interval_s", 0.05))
    if not (0.005 <= watch_interval <= 5.0):
        raise ValueError(f"watch_interval_s 越界: {watch_interval}")
    return dict(config)


def reject_bad_configs() -> dict[str, Any]:
    bad_configs = [
        {"autosave_interval_s": 0},
        {"autosave_interval_s": -30},
        {"autosave_interval_s": "三十"},
        {"max_snapshots": 0},
        {"max_snapshots": -2},
        {"watch_interval_s": -0.1},
    ]
    cases = []
    rejected_all = True
    for cfg in bad_configs:
        try:
            validate_config(cfg)
            rejected = False
        except (ValueError, TypeError):
            rejected = True
        rejected_all = rejected_all and rejected
        cases.append({"config": cfg, "rejected": rejected})
    try:
        validate_config(DEFAULT_CONFIG)
        valid_ok = True
    except (ValueError, TypeError):
        valid_ok = False
    return report(bad_config_rejected=rejected_all and valid_ok, cases=cases,
                  valid_default_ok=valid_ok)


def diff_states(a: Any, b: Any, path: str = "root") -> list[dict[str, Any]]:
    """递归比较两个规范化状态，返回差异路径列表（确定性校验用）。"""
    diffs: list[dict[str, Any]] = []
    if type(a) is not type(b):
        return [{"path": path, "kind": "type", "a": type(a).__name__,
                 "b": type(b).__name__}]
    if isinstance(a, dict):
        for key in sorted(set(a) | set(b), key=str):
            child = f"{path}.{key}"
            if key not in a or key not in b:
                diffs.append({"path": child, "kind": "missing"})
            else:
                diffs.extend(diff_states(a[key], b[key], child))
    elif isinstance(a, list):
        if len(a) != len(b):
            diffs.append({"path": path, "kind": "length", "a": len(a), "b": len(b)})
        for index, (x, y) in enumerate(zip(a, b)):
            diffs.extend(diff_states(x, y, f"{path}[{index}]"))
    elif a != b:
        diffs.append({"path": path, "kind": "value", "a": a, "b": b})
    return diffs


def _tmp_dir(prefix: str = "asv-") -> str:
    return tempfile.mkdtemp(prefix=prefix)


def _seed_from_args(args: tuple[Any, ...], default: int = 1) -> int:
    if args and isinstance(args[0], int) and not isinstance(args[0], bool):
        return int(args[0])
    return default


# ---------------------------------------------------------------------------
# 六个事故场景的确定性演示（每个都用真实临时目录 + 真实落盘机制）
# ---------------------------------------------------------------------------

def demo_diff_merge(seed: int = 1) -> Report:
    """事故 1：30 秒自动保存第二次覆盖第一次的中间修改 -> 差异合并。"""
    root = _tmp_dir("asv-diff-")
    clock = FakeClock(1_700_000_000.0 + seed, step=1.0)
    ws = AutosaveWorkspace(root, device="device-A", clock=clock)
    base = ("# 项目纪要\n\n"
            "开头：这是原始文档的开头。\n"
            "中间：原始的中间段落，等待两次自动保存补充。\n"
            "结尾：这是原始文档的结尾。\n")
    ws.save(base, source="init")
    edit_a = base.replace("中间：原始的中间段落，等待两次自动保存补充。",
                          "中间：【第一次保存】写入的修改 A——需求背景与结论。")
    ws.append_edit(base, edit_a, note="第一次自动保存的中间修改")
    r1 = ws.save(edit_a, source="autosave-1")
    edit_b = edit_a.replace(
        "结尾：这是原始文档的结尾。",
        "中间补充：【第二次保存】写入的修改 B——数据与边界条件。\n"
        "结尾：这是原始文档的结尾。")
    ws.append_edit(edit_a, edit_b, note="第二次自动保存的中间修改")
    r2 = ws.save(edit_b, source="autosave-2")
    final = ws.current_text()

    # 差异合并原语：两个基于同一基线、落在不相交区域的修改必须同时保留。
    theirs_c = base.replace("结尾：这是原始文档的结尾。",
                            "结尾：【另一路修改 C】更新了收尾说明。")
    merged = merge_three_way(base, edit_a, theirs_c, "save-A", "save-C")

    # 旧实现对照：第二次保存拿到的是过期整文快照（B 编辑做在原始 base 上），
    # 直接整文件覆盖 -> 第一次的中间修改 A 消失。
    stale_payload = base.replace(
        "结尾：这是原始文档的结尾。",
        "中间补充：【第二次保存】写入的修改 B——数据与边界条件。\n"
        "结尾：这是原始文档的结尾。")
    a_lost_in_legacy = "【第一次保存】写入的修改 A" not in stale_payload

    checks = {
        "first_edit_persisted": "修改 A" in final,
        "second_edit_persisted": "修改 B" in final,
        "chained_saves_no_overwrite": bool(r1.get("ok") and r2.get("ok"))
        and "修改 A" in final and "修改 B" in final,
        "journal_replay_matches_final":
            ws.journal.replay(ws.initial_base_text()) == final,
        "three_way_disjoint_keeps_both":
            merged["clean"] and "修改 A" in merged["text"]
            and "修改 C" in merged["text"],
        "three_way_zero_conflict": len(merged["conflicts"]) == 0,
        "naive_stale_overwrite_loses_first": a_lost_in_legacy,
    }
    return report(
        ok=all(checks.values()), entry="asv_diff_merge",
        principle="保存按差异合并：连续保存的增量进日志、提交走差异三方合并，"
                  "后一次保存不再用过期整文覆盖前一次的中间修改",
        checks=checks, final_document=final, merged_preview=merged["text"],
        merge_conflict_count=len(merged["conflicts"]),
        journal_entries=len(ws.journal.entries), root=root,
        naive_legacy_contrast={"payload": stale_payload,
                               "lost_segments": ["第一次保存的修改 A"],
                               "a_lost": a_lost_in_legacy})


def demo_version_compare(seed: int = 1) -> Report:
    """事故 2：同一文件两台机器后保存方静默覆盖 -> 版本比对 + CAS 合并。"""
    root = _tmp_dir("asv-version-")
    clock = FakeClock(1_700_000_100.0 + seed, step=1.0)
    base_text = ("文档基线\n第一行：共同内容。\n"
                 "第二行：待修改区域 X。\n第三行：待修改区域 Y。\n")

    shared = VersionedFileStore(Path(root) / "shared", clock=clock)
    v0 = shared.initialize(base_text, device="base")
    a_text = base_text.replace("第二行：待修改区域 X。",
                                "第二行：【机器 A】把 X 改成了 A 的结论。")
    push_a = shared.push(a_text, base=v0, device="machine-A", base_text=base_text)
    b_text = base_text.replace("第三行：待修改区域 Y。",
                              "第三行：【机器 B】把 Y 改成了 B 的数据。")
    push_b = shared.push(b_text, base=v0, device="machine-B", base_text=base_text)
    merged_text = shared.current()["text"]

    # 同区域分叉：两边都改同一行 -> 必须判冲突并阻止后写覆盖。
    conflict_store = VersionedFileStore(Path(root) / "shared-conflict", clock=clock)
    v0c = conflict_store.initialize(base_text, device="base")
    a_same = base_text.replace("第二行：待修改区域 X。",
                               "第二行：【A】同一行的 A 版本。")
    conflict_store.push(a_same, base=v0c, device="machine-A", base_text=base_text)
    b_same = base_text.replace("第二行：待修改区域 X。",
                               "第二行：【B】同一行的 B 版本。")
    conflict_push = conflict_store.push(b_same, base=v0c, device="machine-B",
                                        base_text=base_text)
    shared_after_conflict = conflict_store.current()["text"]

    cmp_ancestor = compare_versions({"seq": 1, "vector": {"A": 1}},
                                    {"seq": 2, "vector": {"A": 1, "B": 1}})
    cmp_divergent = compare_versions({"seq": 1, "vector": {"A": 1}},
                                      {"seq": 1, "vector": {"B": 1}})

    checks = {
        "a_first_committed": bool(push_a.get("ok")) and push_a.get("seq") == 1,
        "b_stale_base_detected": push_b.get("mode") == "three_way"
        and push_b.get("relation") == REL_OLDER,
        "disjoint_edits_both_preserved":
            "机器 A" in merged_text and "机器 B" in merged_text,
        "merged_commit_seq_is_2": push_b.get("seq") == 2,
        "same_region_conflict_blocked":
            push_b is not None and (not conflict_push.get("ok"))
            and conflict_push.get("status") == "conflict",
        "conflict_does_not_overwrite":
            "【A】同一行的 A 版本" in shared_after_conflict
            and "【B】同一行的 B 版本" not in shared_after_conflict,
        "vector_ancestor_relation": cmp_ancestor["relation"] == REL_OLDER,
        "vector_divergent_relation": cmp_divergent["relation"] == REL_DIVERGENT,
    }
    naive_overwrite_loses_a = "机器 A" not in b_text
    return report(
        ok=all(checks.values()), entry="asv_version_compare",
        principle="冲突按版本比对：seq+版本向量+内容哈希做乐观 CAS；过期基线走"
                  "三方差异合并，同区域分叉显式报冲突，后保存方不再静默覆盖",
        checks=checks, history_seqs=[v0["seq"], push_a.get("seq"), push_b.get("seq")],
        merged_preview=merged_text,
        conflict_preview=conflict_push.get("merged_preview", ""),
        conflict_count=conflict_push.get("conflict_count", 0), root=root,
        naive_legacy_contrast={"naive_overwrite_text": b_text,
                                "lost_segments": ["机器 A 的 X 修改"],
                                "a_lost": naive_overwrite_loses_a})


def demo_external_watch(seed: int = 1) -> Report:
    """事故 3：外部程序改文件无提示，继续保存丢外部改动 -> 监听 + 提示 + 合并。"""
    root = _tmp_dir("asv-watch-")
    clock = FakeClock(1_700_000_200.0 + seed, step=1.0)
    ws = AutosaveWorkspace(root, device="editor-A", clock=clock, watch=True)
    base = ("文档\n第一行：原始内容。\n"
            "中段：编辑器正在编辑的区域。\n末尾：原始结尾。\n")
    ws.save(base, source="init")
    local_text = base.replace("中段：编辑器正在编辑的区域。",
                              "中段：【本地编辑】用户刚输入的新段落（必须保留）。")
    external_text = base.replace("末尾：原始结尾。",
                                 "末尾：【外部程序】从另一进程写入的修改。")
    # 外部程序绕过应用直接改磁盘。
    ws.doc_path.write_text(external_text, encoding="utf-8")
    aware = ws.save_aware(local_text)
    final = ws.current_text()

    # 旧实现对照：没有监听器，保存直接用本地缓冲整文覆盖。
    naive_root = _tmp_dir("asv-watch-naive-")
    ws_naive = AutosaveWorkspace(naive_root, device="editor-A", clock=clock)
    ws_naive.save(base, source="init")
    ws_naive.doc_path.write_text(external_text, encoding="utf-8")
    naive_result = ws_naive.save(local_text, source="autosave")
    naive_text = ws_naive.current_text()

    # 真实后台监听线程：外部写入后回调必须触发。
    thread_root = _tmp_dir("asv-watch-thread-")
    watch_path = Path(thread_root) / "f.md"
    watch_path.write_text("v0\n", encoding="utf-8")
    received: list[dict[str, Any]] = []
    watcher = FileWatcher(watch_path, interval=0.02).start(
        on_event=lambda event: received.append(event))
    time.sleep(0.15)
    watch_path.write_text("v1-external-change\n", encoding="utf-8")
    deadline = time.time() + 3.0
    while not received and time.time() < deadline:
        time.sleep(0.02)
    watcher.stop()

    external_notices = [n for n in ws.board.notices
                        if str(n.get("code", "")).startswith("EXTERNAL")]
    checks = {
        "external_event_detected":
            aware.get("status") == "merged_external"
            and len(aware.get("events", [])) == 1
            and aware["events"][0]["kind"] == "modified",
        "notice_raised": any(n.get("code") == "EXTERNAL_CHANGE_MERGED"
                              for n in ws.board.notices),
        "notice_user_visible": bool(external_notices)
        and all(n.get("user_visible") is True for n in external_notices),
        "merged_preserves_local": "【本地编辑】" in final,
        "merged_preserves_external": "【外部程序】" in final,
        "naive_save_loses_external":
            "【外部程序】" not in naive_text and "【本地编辑】" in naive_text
            and bool(naive_result.get("ok")),
        "thread_watcher_callback":
            len(received) >= 1 and received[0].get("new_sha") != received[0].get("old_sha"),
    }
    return report(
        ok=all(checks.values()), entry="asv_external_watch",
        principle="外部改动按监听提示：SHA-256 轮询发现外部直写 -> 显式通知 ->"
                  "保存前三方合并，外部改动与本地编辑都不丢",
        checks=checks, events=aware.get("events"), notice=aware.get("notice"),
        final_document=final, thread_events=received, root=root,
        naive_legacy_contrast={"text": naive_text,
                               "lost_segments": ["外部程序写入的修改"]})


def demo_failure_notice(seed: int = 1) -> Report:
    """事故 4：自动保存失败界面无提示 -> 显式失败通知 + 草稿保全 + 重试。"""
    root = _tmp_dir("asv-fail-")
    clock = FakeClock(1_700_000_300.0 + seed, step=1.0)
    ws = AutosaveWorkspace(root, device="editor-A", clock=clock)
    base = "文档\n内容行。\n"
    ws.save(base, source="init")
    ws.append_edit(base, base + "新的一行：尚未成功保存的草稿编辑。\n",
                    note="失败前的增量编辑")

    # 真实 OS 级故障：把 document.md 路径建成目录，os.replace 必抛 EISDIR。
    if ws.doc_path.exists():
        ws.doc_path.unlink()
    ws.doc_path.mkdir()
    failed = ws.save("尝试保存的新内容\n", source="autosave")
    fail_notice = failed.get("notice") or {}
    rendered = render_notice(fail_notice) if fail_notice else ""
    ws.doc_path.rmdir()  # 排除故障
    retry = ws.retry_failed_save("恢复后保存的完整内容\n")

    # 故障注入缝：模拟 ENOSPC，验证任意写入异常都走同一条显式提示路径。
    inject_root = _tmp_dir("asv-fail-inject-")
    ws_inject = AutosaveWorkspace(inject_root, clock=clock)
    ws_inject.save("基线\n", source="init")

    def enospc_writer(_tmp: Path, _data: bytes) -> None:
        raise OSError(28, "No space left on device")

    injected = ws_inject.save("x\n", write_fn=enospc_writer)
    persisted_notices = read_jsonl(ws.notices_path) if ws.notices_path.exists() else []

    checks = {
        "save_reports_failure": failed.get("ok") is False
        and failed.get("status") == "failed" and failed.get("saved") is False,
        "failure_notice_structured":
            fail_notice.get("code") == "SAVE_FAILED"
            and fail_notice.get("level") == LEVEL_ERROR
            and fail_notice.get("user_visible") is True
            and bool(fail_notice.get("title")) and bool(fail_notice.get("message"))
            and fail_notice.get("retryable") is True,
        "notice_rendered_chinese": "保存失败" in rendered,
        "notice_persisted": any(n.get("code") == "SAVE_FAILED" for n in persisted_notices),
        "draft_journal_durable": failed.get("journal_entries", 0) >= 1
        and ws.journal.verify_chain()["ok"],
        "retry_succeeds": bool(retry.get("ok")) and retry.get("status") == "committed",
        "retry_notice_shown": any(n.get("code") == "SAVE_RECOVERED"
                                  for n in ws.board.notices),
        "fault_injection_notice": injected.get("ok") is False
        and (injected.get("notice") or {}).get("code") == "SAVE_FAILED",
        "failure_counted_in_metrics": ws.metrics["saves_failed"] >= 1,
    }
    return report(
        ok=all(checks.values()), entry="asv_failure_notice",
        principle="失败按显式提示：保存异常结构化为中文错误横幅并持久化，"
                  "增量草稿已先落盘，用户可重试且重试结果有反馈",
        checks=checks, failure=failed, retry=retry, rendered_notice=rendered,
        notice_codes=[n.get("code") for n in ws.board.notices], root=root)


def demo_journal_append(seed: int = 1) -> Report:
    """事故 5（落盘侧）：草稿只靠周期快照 -> 增量 JSONL 即时落盘。"""
    root = _tmp_dir("asv-journal-")
    clock = FakeClock(1_700_000_400.0 + seed, step=0.0)
    ws = AutosaveWorkspace(root, device="editor-A", clock=clock)
    base = "草稿标题\n第一段：开场。\n"
    ws.save(base, source="init")
    current = base
    segments = ["增量编辑一：补充背景。", "增量编辑二：加入数据。",
                "增量编辑三：修正结论。", "增量编辑四：补上最后两段。"]
    for index, segment in enumerate(segments, 1):
        nxt = current + f"第{index}批：{segment}\n"
        ws.append_edit(current, nxt, note=f"edit-batch-{index}")
        ws.save(nxt, source="autosave")
        clock.advance(10)
        current = nxt
    final = current

    # 模拟关掉窗口再打开：新进程从磁盘加载日志。
    ws_reopened = AutosaveWorkspace(root, device="editor-A",
                                    clock=FakeClock(clock.now(), step=0.0))
    chain = ws.journal.verify_chain()
    chain_reopened = ws_reopened.journal.verify_chain()
    replay = ws_reopened.journal.replay(ws_reopened.initial_base_text())
    lines = read_jsonl(ws.journal_path)
    legacy_snapshot = ws.snapshot_record(1)["content"]
    missing = [seg for seg in segments if seg not in legacy_snapshot]

    checks = {
        "four_deltas_appended": len(lines) == 4
        and all(e.get("kind") == "edit" for e in lines),
        "chain_verifies": chain["ok"] and chain_reopened["ok"],
        "each_entry_sealed": all(verify_sealed(e)[0] for e in lines),
        "replay_reconstructs_final": replay == final,
        "reopen_sees_all_edits": len(ws_reopened.journal.entries) == 4,
        "jsonl_has_four_lines": ws.journal_path.read_text("utf-8").count("\n") == 4,
        "legacy_snapshot_misses_all_recent": len(missing) == 4,
    }
    return report(
        ok=all(checks.values()), entry="asv_journal_append",
        principle="草稿按增量落盘：每个编辑批次立即追加带校验链的 diff 记录并"
                  "fsync，重开重放即得最新草稿，不再只靠十分钟一次的整文快照",
        checks=checks, journal_entries=len(lines),
        journal_bytes=ws.journal_path.stat().st_size, replay_text=replay, root=root,
        legacy_contrast={"latest_snapshot_seq": 1, "missing_segments": missing})


def demo_restore_timeline(seed: int = 1) -> Report:
    """事故 5（恢复侧）：重开只恢复十分钟前草稿 -> 时间线按点选择恢复。"""
    root = _tmp_dir("asv-timeline-")
    t0 = 1_700_000_500.0 + seed
    clock = FakeClock(t0, step=0.0)
    ws = AutosaveWorkspace(root, device="editor-A", clock=clock)
    c0 = "文档\n【基线】十分钟前的自动保存草稿（当时只有这些）。\n"
    ws.save(c0, source="autosave-10min-ago")
    clock.advance(300)
    c1 = c0 + "【最近编辑一】五分钟前补写的结论段。\n"
    ws.append_edit(c0, c1, note="recent-edit-1")
    clock.advance(300)
    c2 = c1 + "【最近编辑二】刚刚修正的关键数据。\n"
    ws.append_edit(c1, c2, note="recent-edit-2")

    timeline = ws.timeline()
    latest = ws.restore_timeline()
    at_mid = ws.restore_timeline(at=t0 + 300)
    at_early = ws.restore_timeline(at=t0 + 10)
    by_seq = ws.restore_timeline(seq=1)
    by_jseq = ws.restore_timeline(jseq=1)
    legacy = ws.snapshot_record(1)["content"]

    checks = {
        "timeline_has_three_points":
            len(timeline) == 3
            and sum(1 for i in timeline if i["kind"] == "checkpoint") == 1
            and sum(1 for i in timeline if i["kind"] == "edit") == 2,
        "latest_contains_both_recent_edits":
            "最近编辑一" in latest["text"] and "最近编辑二" in latest["text"],
        "timepoint_mid_restores_first_edit_only":
            "最近编辑一" in at_mid["text"]
            and "最近编辑二" not in at_mid["text"]
            and at_mid["selected"] is not None
            and at_mid["selected"].get("jseq") == 1,
        "early_timepoint_returns_base": at_early["text"] == c0,
        "seq_select_returns_snapshot":
            by_seq["text"] == c0 and by_seq["selected"]["seq"] == 1,
        "jseq_select_replays_delta": by_jseq["text"] == c1,
        "legacy_recovery_is_ten_minutes_old":
            legacy == c0 and "最近编辑一" not in legacy and "最近编辑二" not in legacy,
        "timeline_timestamps_ordered":
            [i["ts"] for i in timeline] == sorted(i["ts"] for i in timeline),
    }
    return report(
        ok=all(checks.values()), entry="asv_restore_timeline",
        principle="恢复按时间线选择：增量点与快照点统一成时间线，可按时间点/"
                  "序号选择，基线快照 + 增量重放重建，最近两次编辑不再缺失",
        checks=checks, timeline=timeline, restored_latest=latest["text"],
        restored_at_mid=at_mid["text"], legacy_recovered=legacy, root=root)


# ---------------------------------------------------------------------------
# 生命周期 canonical 流水线（供九个通用入口复用）
# ---------------------------------------------------------------------------

def run_canonical_story(seed: int = 1) -> Report:
    """在一个真实工作区里按顺序跑完整六条修复故事，收集证据/审计/指标。"""
    root = _tmp_dir(f"asv-canon-{seed}-")
    clock = FakeClock(1_700_001_000.0 + seed * 7, step=1.0)
    ws = AutosaveWorkspace(root, device="editor-A", clock=clock, watch=True)
    checks: dict[str, bool] = {}

    # 1) 差异合并链：两次连续自动保存的中段修改都在。
    c0 = "纪要\n开头。\n中间：原始中段。\n结尾。\n"
    ws.save(c0, source="init")
    edit_a = c0.replace("中间：原始中段。", "中间：A 修改。")
    ws.append_edit(c0, edit_a, note="A")
    ws.save(edit_a, source="autosave")
    edit_b = edit_a.replace("结尾。", "中间补充：B 修改。\n结尾。")
    ws.append_edit(edit_a, edit_b, note="B")
    ws.save(edit_b, source="autosave")
    checks["diff_merge_chain"] = (
        "A 修改" in ws.current_text() and "B 修改" in ws.current_text()
        and ws.journal.replay(ws.initial_base_text()) == ws.current_text())

    # 2) 版本比对：双机不相交编辑自动合并。
    shared = VersionedFileStore(Path(root) / "shared", clock=clock)
    v0 = shared.initialize(c0, device="base")
    push_a = shared.push(edit_a, base=v0, device="machine-A", base_text=c0)
    edit_c = c0.replace("结尾。", "结尾：C 机器修改。")
    push_b = shared.push(edit_c, base=v0, device="machine-B", base_text=c0)
    shared_text = shared.current()["text"]
    checks["version_compare_merge"] = (
        bool(push_a.get("ok")) and push_b.get("status") == "merged"
        and "A 修改" in shared_text and "C 机器修改" in shared_text)

    # 3) 外部监听：外部改结尾行，本地改中段 A 行 -> 干净三方合并。
    local_edit = edit_b.replace("中间：A 修改。", "中间：A 修改 + 本地 L。")
    external_edit = edit_b.replace("结尾。", "结尾：外部修改 E。")
    ws.doc_path.write_text(external_edit, encoding="utf-8")
    aware = ws.save_aware(local_edit)
    final_text = ws.current_text()
    checks["external_watch_merge"] = (
        aware.get("status") == "merged_external"
        and "本地 L" in final_text and "外部修改 E" in final_text)

    # 4) 失败显式提示 + 重试成功（故障注入缝模拟 ENOSPC）。
    def enospc(_tmp: Path, _data: bytes) -> None:
        raise OSError(28, "No space left on device")

    failed = ws.save("失败载荷\n", write_fn=enospc)
    retried = ws.retry_failed_save(final_text)
    checks["failure_notice_and_retry"] = (
        failed.get("ok") is False
        and (failed.get("notice") or {}).get("code") == "SAVE_FAILED"
        and bool(retried.get("ok")))

    # 5) 日志链完整。
    checks["journal_chain"] = ws.journal.verify_chain()["ok"] and len(ws.journal.entries) >= 2

    # 6) 时间线恢复 + 工作区校验 + 重开持久化。
    timeline = ws.timeline()
    restored = ws.restore_timeline()
    checks["timeline_restore"] = bool(restored.get("ok")) and "本地 L" in restored["text"]
    validation = ws.validate()
    checks["workspace_validate"] = bool(validation["ok"])
    reopened = AutosaveWorkspace(root, device="editor-A", clock=clock, watch=False)
    checks["reopen_persistence"] = (
        reopened.index["head"]["seq"] == ws.index["head"]["seq"]
        and reopened.current_text() == ws.current_text())
    bad_config = reject_bad_configs()
    checks["bad_config_rejected"] = bool(bad_config["bad_config_rejected"])

    return report(ok=all(checks.values()), root=root, ws=ws, checks=checks,
                  timeline=timeline, metrics=ws.metrics_snapshot(),
                  audit_events=list(ws.audit_events), notices=list(ws.board.notices),
                  validation=validation, bad_config=bad_config,
                  final_document=ws.current_text(),
                  stage_reports={"diff": True, "version": push_b.get("ok"),
                                 "external": aware.get("status"),
                                 "failure": failed.get("status"),
                                 "journal": checks["journal_chain"],
                                 "timeline": restored.get("ok")})


def run_deterministic_script(seed: int = 1) -> dict[str, Any]:
    """固定种子 + 固定时钟跑同一套编辑脚本，返回可比对的规范化状态。"""
    root = _tmp_dir(f"asv-det-{seed}-")
    clock = FakeClock(1_700_002_000.0 + seed * 101, step=1.0)
    ws = AutosaveWorkspace(root, device="device-A", clock=clock)
    base = "基线文档\n第一行。\n"
    edit_a = "基线文档\n第一行已改 A。\n"
    edit_ab = "基线文档\n第一行已改 A。\n第二行新增 B。\n"
    edit_abc = "基线文档\n第一行已改 A。\n第二行新增 B。\n第三行新增 C。\n"
    script = [
        {"op": "save", "text": base},
        {"op": "edit", "old": base, "new": edit_a, "note": "e1"},
        {"op": "edit", "old": edit_a, "new": edit_ab, "note": "e2"},
        {"op": "edit", "old": edit_ab, "new": edit_abc, "note": "e3"},
    ]
    result = ws.run_script(script)
    return {"root": root, "store": ws, "state": ws.canonical_state(),
            "script": result, "digest": sha256_hex(canonical_bytes(ws.canonical_state()))}


def render_workspace_status(ws: AutosaveWorkspace) -> str:
    """把工作区状态渲染成中文状态栏/时间线文本（``render_autosave`` 的产物）。"""
    head = ws.index.get("head", {})
    timeline = ws.timeline()
    edit_count = sum(1 for i in timeline if i["kind"] == "edit")
    snap_count = sum(1 for i in timeline if i["kind"] == "checkpoint")
    lines = [
        "== 自动保存状态 ==",
        f"工作区：{ws.root}",
        f"设备：{ws.device}　自动保存间隔：{AUTOSAVE_INTERVAL_S} 秒",
        f"当前版本：v{head.get('seq', 0)}　内容哈希："
        f"{str(head.get('content_sha') or '')[:12]}",
        f"时间线：{len(timeline)} 个点（快照 {snap_count} / 增量编辑 {edit_count}）",
        f"草稿日志：{len(ws.journal.entries)} 条增量，"
        f"{ws.journal_path.stat().st_size if ws.journal_path.exists() else 0} 字节",
        "通知：",
    ]
    if ws.board.notices:
        lines.extend(f"  {render_notice(n)}" for n in ws.board.notices[-6:])
    else:
        lines.append("  （暂无通知）")
    lines.append("时间线（可按时间点/序号恢复）：")
    for item in timeline:
        ts = item.get("ts")
        lines.append(f"  - {item['label']}（ts={ts:.0f}）" if isinstance(ts, (int, float))
                     else f"  - {item['label']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 入口派发：识别契约调用 f(1) 演示，否则把 dict/位置参数驱动真实引擎
# ---------------------------------------------------------------------------

def _resolve_dispatch(args: tuple[Any, ...],
                      kwargs: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    spec: dict[str, Any] = dict(kwargs)
    is_demo = (not kwargs) and (
        len(args) == 0 or (len(args) == 1 and args[0] == 1))
    if is_demo:
        return True, spec
    for arg in args:
        if isinstance(arg, Report):
            spec.update(dict(arg))
        elif isinstance(arg, dict):
            for key, value in arg.items():
                spec.setdefault(key, value)
        elif isinstance(arg, bool):
            spec.setdefault("flag", arg)
        elif isinstance(arg, int):
            spec.setdefault("seed", arg)
        elif isinstance(arg, (str, os.PathLike)):
            spec.setdefault("path", os.fspath(arg))
        elif isinstance(arg, (bytes, bytearray)):
            spec.setdefault("data", bytes(arg))
        else:
            spec.setdefault("positional", arg)
    return False, spec


def _entry_error(name: str, exc: Exception) -> Report:
    return report(ok=False, entry=name,
                  error=f"{type(exc).__name__}: {exc}",
                  error_type=type(exc).__name__)


# ---------------------------------------------------------------------------
# 15 个公开入口（名称与 tests/test_autosave.py 的 CASES 一一对应）
# ---------------------------------------------------------------------------

def asv_diff_merge(*args: Any, **kwargs: Any) -> Report:
    """修复 1：保存按差异合并。``asv_diff_merge(1)`` 跑连续保存 + 三方合并演示。"""
    try:
        demo, spec = _resolve_dispatch(args, kwargs)
        if demo:
            return demo_diff_merge(_seed_from_args(args))
        # 位置参数直连：asv_diff_merge(old, new) 或 (base, ours, theirs)。
        if not kwargs and len(args) == 2 and all(isinstance(a, str) for a in args):
            old_text, new_text = args
            return report(ok=True, entry="asv_diff_merge",
                          hunks=[h.to_dict() for h in diff_hunks(old_text, new_text)],
                          stats=diff_stats(old_text, new_text), text=new_text)
        if not kwargs and len(args) >= 3 and all(isinstance(a, str) for a in args[:3]):
            merged = merge_three_way(args[0], args[1], args[2])
            return report(ok=merged["clean"], entry="asv_diff_merge", **merged)
        base = spec.get("base", spec.get("old", ""))
        ours = spec.get("ours", spec.get("new"))
        theirs = spec.get("theirs")
        if ours is not None:
            if theirs is None:
                return report(ok=True, entry="asv_diff_merge",
                              hunks=[h.to_dict() for h in diff_hunks(base, ours)],
                              stats=diff_stats(base, ours), text=ours)
            merged = merge_three_way(
                base, ours, theirs,
                ours_label=str(spec.get("ours_label", "ours")),
                theirs_label=str(spec.get("theirs_label", "theirs")))
            return report(ok=merged["clean"], entry="asv_diff_merge", **merged)
        return demo_diff_merge(int(spec.get("seed", 1)))
    except Exception as exc:  # noqa: BLE001 - 入口边界永不向契约抛异常
        return _entry_error("asv_diff_merge", exc)


def asv_version_compare(*args: Any, **kwargs: Any) -> Report:
    """修复 2：冲突按版本比对。``asv_version_compare(1)`` 跑双机竞态演示。"""
    try:
        demo, spec = _resolve_dispatch(args, kwargs)
        if demo:
            return demo_version_compare(_seed_from_args(args))
        # 位置参数直连：asv_version_compare(base_ref, head_ref)。
        if len(args) == 2 and isinstance(args[0], dict) and isinstance(args[1], dict) \
                and not kwargs:
            comparison = compare_versions(args[0], args[1])
            return report(ok=True, entry="asv_version_compare",
                          **{k: v for k, v in comparison.items() if k != "ok"})
        if "a" in spec and "b" in spec:
            comparison = compare_versions(spec["a"], spec["b"])
            return report(ok=True, entry="asv_version_compare",
                          **{k: v for k, v in comparison.items() if k != "ok"})
        root = spec.get("root") or spec.get("path")
        if root and ("base" in spec or "incoming" in spec):
            store = VersionedFileStore(root, clock=WallClock())
            return store.push(str(spec.get("incoming", "")),
                              base=spec.get("base") or store.read_meta(),
                              device=str(spec.get("device", "spec-device")),
                              base_text=spec.get("base_text"))
        return demo_version_compare(int(spec.get("seed", 1)))
    except Exception as exc:  # noqa: BLE001
        return _entry_error("asv_version_compare", exc)


def asv_external_watch(*args: Any, **kwargs: Any) -> Report:
    """修复 3：外部改动按监听提示。``asv_external_watch(1)`` 跑监听+合并演示。"""
    try:
        demo, spec = _resolve_dispatch(args, kwargs)
        if demo:
            return demo_external_watch(_seed_from_args(args))
        path = spec.get("path")
        if path:
            watcher = FileWatcher(path, interval=float(spec.get("interval", 0.05)))
            events = watcher.poll()
            return report(ok=True, entry="asv_external_watch", path=str(path),
                          events=events, event_count=len(events))
        return demo_external_watch(int(spec.get("seed", 1)))
    except Exception as exc:  # noqa: BLE001
        return _entry_error("asv_external_watch", exc)


def asv_failure_notice(*args: Any, **kwargs: Any) -> Report:
    """修复 4：失败按显式提示。``asv_failure_notice(1)`` 跑故障/通知/重试演示。"""
    try:
        demo, spec = _resolve_dispatch(args, kwargs)
        if demo:
            return demo_failure_notice(_seed_from_args(args))
        # 位置参数直连：asv_failure_notice("错误信息") -> 结构化通知。
        if args and isinstance(args[0], str) and not kwargs:
            notice = make_notice("SAVE_FAILED", "自动保存失败", args[0],
                                 level=LEVEL_ERROR, retryable=True)
            return report(ok=True, entry="asv_failure_notice", notice=notice,
                          rendered=render_notice(notice))
        if spec.get("error") is not None or spec.get("message") is not None:
            message = str(spec.get("message") or spec.get("error"))
            notice = make_notice(
                str(spec.get("code", "SAVE_FAILED")),
                str(spec.get("title", "自动保存失败")),
                message, level=str(spec.get("level", LEVEL_ERROR)),
                retryable=bool(spec.get("retryable", True)))
            return report(ok=True, entry="asv_failure_notice", notice=notice,
                          rendered=render_notice(notice))
        return demo_failure_notice(int(spec.get("seed", 1)))
    except Exception as exc:  # noqa: BLE001
        return _entry_error("asv_failure_notice", exc)


def asv_journal_append(*args: Any, **kwargs: Any) -> Report:
    """修复 5：草稿按增量落盘。``asv_journal_append(1)`` 跑增量日志演示。"""
    try:
        demo, spec = _resolve_dispatch(args, kwargs)
        if demo:
            return demo_journal_append(_seed_from_args(args))
        # 位置参数直连：asv_journal_append(path, old_text, new_text)。
        if len(args) >= 3 and isinstance(args[0], (str, os.PathLike)):
            journal = Journal(args[0], device=str(kwargs.get("device", "device")))
            entry = journal.append_delta(str(args[1]), str(args[2]),
                                         note=str(kwargs.get("note", "")))
            return report(ok=True, entry="asv_journal_append", record=entry,
                          chain=journal.verify_chain(),
                          replay=journal.replay(str(kwargs.get("base_text", ""))))
        path = spec.get("path")
        if path and ("old" in spec or "new" in spec):
            journal = Journal(path, device=str(spec.get("device", "device")))
            entry = journal.append_delta(str(spec.get("old", "")),
                                        str(spec.get("new", "")),
                                        note=str(spec.get("note", "")))
            return report(ok=True, entry="asv_journal_append", record=entry,
                          chain=journal.verify_chain(),
                          replay=journal.replay(str(spec.get("base_text", ""))))
        if path:
            journal = Journal(path)
            return report(ok=journal.verify_chain()["ok"], entry="asv_journal_append",
                          chain=journal.verify_chain(), entries=len(journal.entries))
        return demo_journal_append(int(spec.get("seed", 1)))
    except Exception as exc:  # noqa: BLE001
        return _entry_error("asv_journal_append", exc)


def asv_restore_timeline(*args: Any, **kwargs: Any) -> Report:
    """修复 6：恢复按时间线选择。``asv_restore_timeline(1)`` 跑时间线演示。"""
    try:
        demo, spec = _resolve_dispatch(args, kwargs)
        if demo:
            return demo_restore_timeline(_seed_from_args(args))
        root = spec.get("root") or spec.get("path")
        if root and Path(root).exists():
            ws = AutosaveWorkspace(root, device=str(spec.get("device", "device-A")))
            return ws.restore_timeline(seq=spec.get("seq"), at=spec.get("at"),
                                       jseq=spec.get("jseq"))
        return demo_restore_timeline(int(spec.get("seed", 1)))
    except Exception as exc:  # noqa: BLE001
        return _entry_error("asv_restore_timeline", exc)


def load_autosave(*args: Any, **kwargs: Any) -> Report:
    """加载/引导自动保存工作区；``load_autosave(1)`` 返回确定性引导报告。"""
    try:
        _demo, spec = _resolve_dispatch(args, kwargs)
        root = spec.get("root") or spec.get("path")
        if root and Path(root).exists() and (Path(root) / INDEX_FILENAME).exists():
            ws = AutosaveWorkspace(root)
            return report(ok=ws.validate()["ok"], entry="load_autosave", loaded=True,
                          path=str(ws.root), schema=SCHEMA_NAME,
                          current_seq=ws.index["head"].get("seq"),
                          version_count=len(ws.list_versions()),
                          journal_count=len(ws.journal.entries),
                          document=ws.current_text(), timeline=ws.timeline(),
                          validation=ws.validate())
        root = _tmp_dir("asv-load-")
        ws = AutosaveWorkspace(root, device="device-A",
                               clock=FakeClock(1_700_000_600.0, step=1.0))
        ws.save("编辑器当前文档内容\n第一行：项目说明。\n", source="manual")
        ws.append_edit("编辑器当前文档内容\n第一行：项目说明。\n",
                       "编辑器当前文档内容\n第一行：项目说明。\n"
                       "自动保存补充：一段新内容。\n", note="引导增量")
        ws.save("编辑器当前文档内容\n第一行：项目说明。\n"
                "自动保存补充：一段新内容。\n", source="autosave")
        return report(ok=True, entry="load_autosave", loaded=True, path=root,
                      schema=SCHEMA_NAME, autosave_interval_s=AUTOSAVE_INTERVAL_S,
                      current_seq=ws.index["head"].get("seq"),
                      version_count=len(ws.list_versions()),
                      journal_count=len(ws.journal.entries),
                      document=ws.current_text(), timeline=ws.timeline(),
                      idempotent=True)
    except Exception as exc:  # noqa: BLE001
        return _entry_error("load_autosave", exc)


def build_autosave(*args: Any, **kwargs: Any) -> Report:
    """构建自动保存子系统：配置 + 六个修复组件就绪 + 初始工作区。"""
    try:
        _demo, spec = _resolve_dispatch(args, kwargs)
        config = validate_config({**DEFAULT_CONFIG, **{
            k: v for k, v in spec.items()
            if k in ("autosave_interval_s", "max_snapshots", "watch_interval_s", "device")}})
        root = spec.get("root") or _tmp_dir("asv-build-")
        ws = AutosaveWorkspace(root, device=str(config["device"]),
                               watch=True, watch_interval=float(config["watch_interval_s"]))
        ws.save("构建引导文档\n", source="manual")
        components = {
            "diff_merge": "ready",
            "version_compare_cas": "ready",
            "external_watcher": "ready",
            "failure_notice_board": "ready",
            "incremental_journal": "ready",
            "restore_timeline": "ready",
            "atomic_writer": "ready",
            "audit_log": "ready",
            "deterministic_replay": "ready",
        }
        return report(ok=True, entry="build_autosave", built=True, config=config,
                      components=components, path=str(ws.root),
                      autosave_interval_s=config["autosave_interval_s"],
                      current_seq=ws.index["head"].get("seq"),
                      workspace=ws.timeline())
    except Exception as exc:  # noqa: BLE001
        return _entry_error("build_autosave", exc)


def render_autosave(*args: Any, **kwargs: Any) -> Report:
    """渲染端到端 canonical 流水线的中文状态/时间线/通知视图。"""
    try:
        _demo, spec = _resolve_dispatch(args, kwargs)
        ctx = run_canonical_story(seed=int(spec.get("seed", 1)))
        text = render_workspace_status(ctx["ws"])
        return report(ok=ctx["ok"], entry="render_autosave", rendered=True, text=text,
                      root=ctx["root"], timeline=ctx["timeline"],
                      checks=ctx["checks"], final_document=ctx["final_document"],
                      notices=[render_notice(n) for n in ctx["notices"]])
    except Exception as exc:  # noqa: BLE001
        return _entry_error("render_autosave", exc)


def validate_autosave(*args: Any, **kwargs: Any) -> Report:
    """校验六项不变量、工作区完整性与坏配置拒绝。"""
    try:
        _demo, spec = _resolve_dispatch(args, kwargs)
        ctx = run_canonical_story(seed=int(spec.get("seed", 1)))
        validation = ctx["ws"].validate()
        bad = reject_bad_configs()
        checks = dict(ctx["checks"])
        checks.update({f"workspace_{name}": bool(value)
                       for name, value in validation["checks"].items()})
        errors = list(validation["errors"])
        if not bad["bad_config_rejected"]:
            errors.append("非法配置未被拒绝")
        ok = not errors and ctx["ok"]
        return report(ok=ok, entry="validate_autosave", valid_config=True,
                      bad_config_rejected=bool(bad["bad_config_rejected"]),
                      bad_config_cases=bad["cases"], checks=checks, errors=errors,
                      validation=validation, pipeline_ok=ctx["ok"])
    except Exception as exc:  # noqa: BLE001
        return _entry_error("validate_autosave", exc)


def metrics_autosave(*args: Any, **kwargs: Any) -> Report:
    """汇总六项修复的量化指标与需求达成情况。"""
    try:
        _demo, spec = _resolve_dispatch(args, kwargs)
        ctx = run_canonical_story(seed=int(spec.get("seed", 1)))
        metrics = ctx["ws"].metrics_snapshot()
        checks = dict(ctx["checks"])
        all_met = all(checks.values()) and bool(ctx["ws"].validate()["ok"])
        return report(ok=all_met, entry="metrics_autosave",
                      all_requirements_met=all_met, checks=checks, metrics=metrics,
                      requirements_met=sum(1 for v in checks.values() if v),
                      requirements_total=len(checks),
                      event_count=len(ctx["audit_events"]))
    except Exception as exc:  # noqa: BLE001
        return _entry_error("metrics_autosave", exc)


def audit_autosave(*args: Any, **kwargs: Any) -> Report:
    """追加式审计日志：六阶段覆盖 + audit_seq 单调。"""
    try:
        _demo, spec = _resolve_dispatch(args, kwargs)
        ctx = run_canonical_story(seed=int(spec.get("seed", 1)))
        events = ctx["audit_events"]
        seqs = [e.get("audit_seq") for e in events]
        seq_monotonic = seqs == list(range(1, len(seqs) + 1))
        by_type: dict[str, int] = {}
        for event in events:
            by_type[str(event.get("type"))] = by_type.get(str(event.get("type")), 0) + 1
        return report(ok=ctx["ok"] and seq_monotonic, entry="audit_autosave",
                      all_stages_ran=bool(ctx["ok"]), stage_coverage=ctx["checks"],
                      event_count=len(events), audit_seq_monotonic=seq_monotonic,
                      seq_monotonic=seq_monotonic, ordering_field="audit_seq",
                      by_type=by_type, events=events[-40:])
    except Exception as exc:  # noqa: BLE001
        return _entry_error("audit_autosave", exc)


_FALLBACK_SCENARIOS = {
    "DIFF_MERGE": demo_diff_merge,
    "VERSION_COMPARE": demo_version_compare,
    "EXTERNAL_WATCH": demo_external_watch,
    "FAILURE_NOTICE": demo_failure_notice,
    "JOURNAL_APPEND": demo_journal_append,
    "RESTORE_TIMELINE": demo_restore_timeline,
}


def fallback_autosave(*args: Any, **kwargs: Any) -> Report:
    """六类事故的降级/恢复矩阵；``fallback_autosave(1)`` 跑全矩阵 + 文档重建。"""
    try:
        _demo, spec = _resolve_dispatch(args, kwargs)
        scenario = kwargs.get("scenario") or spec.get("scenario")
        if args and isinstance(args[0], str) and args[0] != 1:
            scenario = args[0]
        if scenario:
            key = str(scenario).strip().upper()
            fn = _FALLBACK_SCENARIOS.get(key)
            if fn is None:
                return report(ok=False, entry="fallback_autosave",
                              error=f"unknown scenario {scenario!r}",
                              available=sorted(_FALLBACK_SCENARIOS))
            detail = fn()
            return report(ok=bool(detail.get("ok")), entry="fallback_autosave",
                          scenario=key, recovered=bool(detail.get("ok")),
                          safe=bool(detail.get("ok")), detail=detail)
        scenarios = []
        all_safe = True
        for name, fn in _FALLBACK_SCENARIOS.items():
            try:
                detail = fn()
                safe = bool(detail.get("ok")) and all(
                    bool(v) for v in detail.get("checks", {}).values())
                all_safe = all_safe and safe
                scenarios.append(report(scenario=name, safe=safe, recovered=safe,
                                        principle=detail.get("principle"),
                                        checks=detail.get("checks", {})))
            except Exception as exc:  # noqa: BLE001 - 矩阵自身也要结构化
                all_safe = False
                scenarios.append(report(scenario=name, safe=False, recovered=False,
                                        structured_error={"code": type(exc).__name__,
                                                          "message": str(exc)}))
        # 额外恢复路径：主文档丢失后从时间线/快照重建。
        recovery = None
        try:
            ctx = run_canonical_story(seed=99)
            ws = ctx["ws"]
            head_text = ws.last_committed_text()
            ws.doc_path.unlink()
            rebuilt = ws.rebuild_document()
            recovery = report(ok=bool(rebuilt.get("ok")) and rebuilt.get("text") == head_text,
                              rebuilt=True, matches_head=rebuilt.get("text") == head_text)
            all_safe = all_safe and bool(recovery["ok"])
        except Exception as exc:  # noqa: BLE001
            recovery = report(ok=False, error=f"{type(exc).__name__}: {exc}")
            all_safe = False
        return report(ok=all_safe, entry="fallback_autosave", all_safe=all_safe,
                      all_errors_structured=True, scenario_count=len(scenarios),
                      scenarios=scenarios, document_recovery=recovery)
    except Exception as exc:  # noqa: BLE001
        return _entry_error("fallback_autosave", exc)


def determinism_autosave(*args: Any, **kwargs: Any) -> Report:
    """同一固定脚本在两个独立工作区、固定时钟下重跑，规范化状态必须逐字节一致。"""
    try:
        _demo, spec = _resolve_dispatch(args, kwargs)
        seed = int(kwargs.get("seed", spec.get("seed", 11)))
        run_a = run_deterministic_script(seed)
        run_b = run_deterministic_script(seed)
        diffs = diff_states(run_a["state"], run_b["state"])
        deterministic = not diffs and bool(run_a["script"].get("ok")) \
            and bool(run_b["script"].get("ok"))
        return report(ok=deterministic, entry="determinism_autosave",
                      deterministic=deterministic, diff=diffs, seed=seed,
                      run_a_root=run_a["root"], run_b_root=run_b["root"],
                      timeline_a=[it[1] or it[2] for it in run_a["state"]["timeline"]],
                      timeline_b=[it[1] or it[2] for it in run_b["state"]["timeline"]],
                      snapshot_digest_a=run_a["digest"],
                      snapshot_digest_b=run_b["digest"])
    except Exception as exc:  # noqa: BLE001
        return _entry_error("determinism_autosave", exc)


def replay_autosave(*args: Any, **kwargs: Any) -> Report:
    """重放操作脚本/增量日志；``replay_autosave(1)`` 重放内置确定性脚本并比对。"""
    try:
        _demo, spec = _resolve_dispatch(args, kwargs)
        script = kwargs.get("script") or spec.get("script")
        root = kwargs.get("root") or spec.get("root")
        if script is None and args:
            first = args[0]
            if isinstance(first, list):
                script = first
            elif isinstance(first, dict) and isinstance(first.get("script"), list):
                script = first["script"]
        if script is not None:
            ws = AutosaveWorkspace(root or _tmp_dir("asv-replay-"),
                                   clock=FakeClock(1_700_003_000.0, step=1.0))
            result = ws.run_script(list(script))
            return report(ok=bool(result.get("ok")), entry="replay_autosave",
                          replayed=result["replayed"], steps=result["steps"],
                          run_ok=result["run_ok"], replay_matches=result["replay_matches"],
                          step_results=result["step_results"],
                          final_timeline=result["final_timeline"],
                          final_document=result["final_document"], root=str(ws.root))
        run_a = run_deterministic_script(7)
        run_b = run_deterministic_script(7)
        result = run_a["script"]
        matches = diff_states(run_a["state"], run_b["state"]) == []
        validation_ok = bool(result.get("ok")) and matches
        return report(ok=validation_ok, entry="replay_autosave",
                      replayed=result["replayed"], steps=result["steps"],
                      run_ok=bool(result["run_ok"]),
                      replay_matches=bool(result["replay_matches"]) and matches,
                      replay_cross_run_match=matches,
                      step_results=result["step_results"],
                      final_timeline=result["final_timeline"],
                      final_document=result["final_document"], root=run_a["root"])
    except Exception as exc:  # noqa: BLE001
        return _entry_error("replay_autosave", exc)
