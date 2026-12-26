#!/usr/bin/env python3
r"""事务日志与一键撤销。

原地处理（重命名 / 改分辨率 / 转格式）会直接改磁盘上的文件，一旦误操作
就没有回头路。本模块给每次执行留一份**事务日志**：

- 内容会被改写的文件，先把原字节备份到应用数据目录；
- 记录每一步的「原路径 → 新路径」；
- 需要时按日志**逆序**还原。

设计取舍：

- 备份放在 %LOCALAPPDATA%\ImgToolbox\undo\<时间戳>\ ，不往用户相册目录里
  塞隐藏文件夹；还原时是「复制回去」而不是改名，所以跨磁盘也能用。
- 纯改名不需要备份，还原时把名字改回去即可；只有内容被改写才占额外空间。
- 用户可以关掉备份（只记清单），此时内容改写不可撤销，界面会明确说明。
- 还原前会核对文件是否在操作后又被改动过；改过就不动它，只报告。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

APP_DIR_NAME = "ImgToolbox"
JOURNAL_FILE = "journal.json"
BACKUP_DIR = "files"

KIND_RENAME = "rename"        # 只改了名字，内容没动
KIND_REWRITE = "rewrite"      # 内容被改写（可能同时改名）


def _key(path: str | os.PathLike[str]) -> str:
    """比较路径用的稳定键（Windows 下不区分大小写）。"""
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def default_store_dir() -> Path:
    """撤销数据的存放目录。

    可以用 IMGBOX_UNDO_DIR 覆盖（测试与便携使用都靠它）。
    """
    override = os.environ.get("IMGBOX_UNDO_DIR")
    if override:
        return Path(override)
    base = (
        os.environ.get("LOCALAPPDATA")
        or os.environ.get("XDG_STATE_HOME")
        or tempfile.gettempdir()
    )
    return Path(base) / APP_DIR_NAME / "undo"


def format_size(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size} B"


@dataclass
class JournalEntry:
    """一次文件改动。"""

    kind: str = KIND_REWRITE
    source: str = ""            # 操作前的绝对路径
    target: str = ""            # 操作后的绝对路径
    backup: str = ""            # 备份文件（仅 rewrite 需要）
    width: int = 0              # 操作前的显示尺寸
    height: int = 0
    image_format: str = ""
    written_at: float = 0.0     # 写盘完成的时间
    fingerprint: str = ""       # 写盘后的内容指纹，用于判断用户是否又改过

    @property
    def renamed(self) -> bool:
        return _key(self.source) != _key(self.target)

    @property
    def name(self) -> str:
        return Path(self.source).name

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "source": self.source,
            "target": self.target,
            "backup": self.backup,
            "width": self.width,
            "height": self.height,
            "image_format": self.image_format,
            "written_at": self.written_at,
            "fingerprint": self.fingerprint,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "JournalEntry":
        return cls(
            kind=str(data.get("kind", KIND_REWRITE)),
            source=str(data.get("source", "")),
            target=str(data.get("target", "")),
            backup=str(data.get("backup", "")),
            width=int(data.get("width", 0) or 0),
            height=int(data.get("height", 0) or 0),
            image_format=str(data.get("image_format", "")),
            written_at=float(data.get("written_at", 0.0) or 0.0),
            fingerprint=str(data.get("fingerprint", "")),
        )


@dataclass
class UndoResult:
    """一次还原的结果。"""

    restored: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def touched(self) -> int:
        return len(self.restored)

    def summary(self) -> str:
        if self.errors:
            return (
                f"还原 {len(self.restored)} 个，"
                f"跳过 {len(self.skipped)} 个，出错 {len(self.errors)} 个"
            )
        if self.skipped:
            return f"还原 {len(self.restored)} 个，跳过 {len(self.skipped)} 个"
        return f"已还原 {len(self.restored)} 个文件"


@dataclass
class Journal:
    """一次执行的事务日志。"""

    ts: str
    directory: Path
    entries: list[JournalEntry] = field(default_factory=list)
    label: str = ""
    undone: bool = False

    @property
    def path(self) -> Path:
        return self.directory / JOURNAL_FILE

    @property
    def backup_dir(self) -> Path:
        return self.directory / BACKUP_DIR

    # 记录

    def add_rename(
        self,
        source: Path,
        target: Path,
        width: int = 0,
        height: int = 0,
        image_format: str = "",
    ) -> JournalEntry:
        entry = JournalEntry(
            kind=KIND_RENAME,
            source=str(source),
            target=str(target),
            width=width,
            height=height,
            image_format=image_format,
        )
        self.entries.append(entry)
        return entry

    def add_rewrite(
        self,
        source: Path,
        target: Path,
        backup: Path | None,
        width: int = 0,
        height: int = 0,
        image_format: str = "",
    ) -> JournalEntry:
        entry = JournalEntry(
            kind=KIND_REWRITE,
            source=str(source),
            target=str(target),
            backup=str(backup) if backup else "",
            width=width,
            height=height,
            image_format=image_format,
        )
        self.entries.append(entry)
        return entry

    # 备份

    def backup_source(self, source: Path) -> Path | None:
        """把源文件内容复制到备份目录，返回备份路径。"""
        try:
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            target = self.backup_dir / f"{len(self.entries):04d}-{source.name}"
            shutil.copy2(source, target)
        except OSError:
            return None
        return target

    def capture_state(self, entry: JournalEntry, path: Path) -> None:
        """记录写盘后的内容状态，撤销时据此判断文件是否又被改过。"""
        entry.fingerprint = _fingerprint(path)

    # 存盘

    def save(self) -> None:
        data = {
            "version": 1,
            "ts": self.ts,
            "label": self.label,
            "undone": self.undone,
            "entries": [entry.to_dict() for entry in self.entries],
        }
        self.directory.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self.path)

    @classmethod
    def load(cls, directory: Path) -> "Journal":
        data = json.loads(
            (directory / JOURNAL_FILE).read_text(encoding="utf-8"))
        return cls(
            ts=str(data.get("ts", directory.name)),
            directory=directory,
            entries=[
                JournalEntry.from_dict(item)
                for item in data.get("entries", [])
            ],
            label=str(data.get("label", "")),
            undone=bool(data.get("undone", False)),
        )

    # 展示

    def summary(self) -> str:
        if not self.entries:
            return "没有可撤销的操作"
        rewrites = sum(
            1 for e in self.entries if e.kind == KIND_REWRITE)
        renames = len(self.entries) - rewrites
        parts = []
        if renames:
            parts.append(f"改名 {renames} 个")
        if rewrites:
            parts.append(f"改写 {rewrites} 个")
        label = self.label or "上次操作"
        return f"{label}（{'、'.join(parts)}）"

    def backup_size(self) -> int:
        total = 0
        for entry in self.entries:
            if entry.backup:
                try:
                    total += Path(entry.backup).stat().st_size
                except OSError:
                    pass
        return total


class UndoStore:
    """撤销数据的存放处：每次执行一个子目录。"""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else default_store_dir()
        self.root.mkdir(parents=True, exist_ok=True)

    def create(self, label: str = "") -> Journal:
        """开一笔新账；先不落盘，等真有内容才写文件。

        目录名必须唯一且能按名字排出先后：Windows 的 datetime.now()
        只有约 15 ms 精度，连续两次调用可能拿到同一个时间戳，那样后
        一次就会把前一次的日志覆盖掉，撤销会还原错对象。所以同一时间
        戳下用递增序号区分，序号也保证字典序与时间序一致。
        """
        base = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        seq = 0
        while True:
            stamp = f"{base}-{seq:03d}"
            directory = self.root / stamp
            if not directory.exists():
                break
            seq += 1
        journal = Journal(
            ts=stamp, directory=directory, label=label)
        return journal

    def list_all(self) -> list[Journal]:
        if not self.root.is_dir():
            return []
        journals: list[Journal] = []
        for directory in sorted(self.root.iterdir(), reverse=True):
            if not (directory / JOURNAL_FILE).is_file():
                continue
            try:
                journals.append(Journal.load(directory))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
        return journals

    def latest(self) -> Journal | None:
        """最近一次还没撤销过的操作。"""
        for journal in self.list_all():
            if not journal.undone and journal.entries:
                return journal
        return None

    def prune(self, keep: int = 3) -> int:
        """只保留最近 keep 份日志，返回删除的数量。

        每份日志都带着一份原文件备份，占用与批次大小成正比的磁盘空间，
        所以要定期清。界面只会用到最近一次，留太多没有意义。
        """
        journals = self.list_all()
        removed = 0
        for journal in journals[keep:]:
            shutil.rmtree(journal.directory, ignore_errors=True)
            removed += 1
        return removed


def _fingerprint(path: Path) -> str:
    """文件指纹：大小 + 首尾各 64KB 的哈希。

    整文件哈希在大批量下太慢（几千张图要几十秒），取首尾样本既能发现
    绝大多数改动，又几乎不花时间。
    """
    try:
        size = path.stat().st_size
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            digest.update(handle.read(65536))
            if size > 131072:
                handle.seek(-65536, os.SEEK_END)
                digest.update(handle.read(65536))
        return f"{size}:{digest.hexdigest()}"
    except OSError:
        return ""


def _copy_atomic(source: Path, target: Path) -> None:
    """把 source 复制到 target：先写同目录临时文件再替换。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.parent / f".imgtoolbox-undo-{os.getpid()}-{time.time_ns()}.tmp"
    try:
        shutil.copy2(source, temp)
        os.replace(temp, target)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def _restore_entry(entry: JournalEntry, result: UndoResult) -> None:
    source = Path(entry.source)
    target = Path(entry.target)

    if entry.kind == KIND_RENAME:
        if not target.exists():
            result.skipped.append(f"{target.name}：文件已经不在原处")
            return
        if source.exists() and _key(source) != _key(target):
            result.skipped.append(f"{source.name}：原名已被占用，没有改名回去")
            return
        os.replace(target, source)
        result.restored.append(str(source))
        return

    backup = Path(entry.backup) if entry.backup else None
    if backup is None or not backup.is_file():
        result.skipped.append(f"{source.name}：没有备份文件，无法还原内容")
        return

    if entry.renamed:
        # 转格式改了后缀：新名字是这次生成的，把旧文件还原回来并删掉新文件
        _copy_atomic(backup, source)
        if target.exists() and _key(target) != _key(source):
            try:
                target.unlink()
            except OSError as exc:
                result.errors.append(f"{target.name}：无法删除 {exc}")
        result.restored.append(str(source))
        return

    # 同名覆盖：把备份内容写回去
    if entry.fingerprint and target.exists():
        current = _fingerprint(target)
        if current and current != entry.fingerprint:
            result.skipped.append(
                f"{target.name}：执行之后又被改动过，没有覆盖回去")
            return
    _copy_atomic(backup, target)
    result.restored.append(str(target))


def undo_journal(journal: Journal) -> UndoResult:
    """按日志逆序还原，返回结果。"""
    result = UndoResult()
    for entry in reversed(journal.entries):
        try:
            _restore_entry(entry, result)
        except OSError as exc:
            result.errors.append(f"{Path(entry.target).name}：{exc}")
    if not result.errors:
        journal.undone = True
        try:
            journal.save()
        except OSError:
            pass
    return result


def estimate_backup_size(paths: list[Path]) -> int:
    """估算备份这些文件需要的额外磁盘空间。"""
    total = 0
    for path in paths:
        try:
            total += path.stat().st_size
        except OSError:
            pass
    return total
