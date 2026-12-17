"""Bounded backup and cache maintenance for the local workspace."""

from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
import os
import re
import sqlite3
import stat
from tempfile import TemporaryDirectory
import time
from zipfile import ZIP_DEFLATED, ZipFile

from .web.profile_overview import open_confined_file

MAX_BYTES = 256 * 1024**2
MAX_ENTRIES = 10_000
EXCLUDED = {"mail.env", "sensitive-profile.yaml", "discovery"}
CACHE_PATTERNS = {
    "xhs_posters": re.compile(r"[\w.-]+\.(?:png|jpg|jpeg|webp|tmp|part)", re.I),
    "tmp": re.compile(r"[\w.-]+\.(?:tmp|part)", re.I),
}


def _info(path):
    entry = path.lstat()
    if stat.S_ISLNK(entry.st_mode) or getattr(entry, "st_file_attributes", 0) & 0x400:
        raise PermissionError(f"拒绝链接或重解析路径 {path}")
    return entry


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _profile_entries(root, m0_path):
    result = {}

    def visit(path, archive_name, depth=0):
        if path.name.lower() in EXCLUDED:
            return
        try:
            info = _info(path)
        except FileNotFoundError:
            return
        if len(result) >= MAX_ENTRIES or depth > 24:
            raise ValueError("资料目录超过归档范围")
        if stat.S_ISDIR(info.st_mode) and archive_name.parts[1] == "m1":
            result[archive_name] = (path, info)
            for child in path.iterdir():
                visit(child, archive_name / child.name, depth + 1)
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            result[archive_name] = (path, info)
        else:
            raise ValueError(f"备份仅支持普通文件和资料目录 {path}")

    if any(part.lower() in EXCLUDED for part in m0_path.parts):
        raise ValueError("M0 路径指向排除文件")
    visit(m0_path, Path(".local/m0-intent.yaml"))
    visit(root / "profile.md", Path(".local/profile.md"))
    visit(root / "m1", Path(".local/m1"))
    return result


def _verify_parents(path):
    for parent in path.parents:
        _info(parent)


def _profile_stream(path):
    if os.name != "nt":
        return open_confined_file(path.parent, Path(path.name))
    return _windows_stream(path)


@contextmanager
def _windows_stream(path):
    _verify_parents(path)
    _info(path)
    with path.open("rb") as source:
        yield source, os.fstat(source.fileno())


def backup(db_path, m0_path, output):
    """Archive a hot SQLite snapshot and the enumerated M0/M1 files."""
    output = output.expanduser().absolute()
    if output.name == "-o" or output.suffix.lower() != ".zip":
        raise ValueError("备份输出须为 ZIP 文件")
    if output.exists() or output.is_symlink():
        raise FileExistsError("备份输出已存在")
    root = db_path.parent
    for path in (db_path, m0_path):
        if path.parent.exists():
            _verify_parents(path)
    if not stat.S_ISREG(_info(db_path).st_mode):
        raise ValueError("备份需要现有 SQLite 数据库")
    if output.resolve().is_relative_to(root / "m1"):
        raise ValueError("请将备份存到 M1 资料目录之外")
    _verify_parents(output)
    with TemporaryDirectory(prefix=".jobflow-backup-", dir=output.parent) as temp:
        snapshot = Path(temp) / "snapshot.db"
        archive = Path(temp) / "backup.zip"
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True, timeout=1)) as guard:
            guard.execute("BEGIN IMMEDIATE")
            entries = _profile_entries(root, m0_path)
            db_size = guard.execute("PRAGMA page_count").fetchone()[0] * guard.execute("PRAGMA page_size").fetchone()[0]
            if db_size + sum(info.st_size for _, info in entries.values()) > MAX_BYTES:
                raise ValueError("备份超过 256 MiB 上限")
            deadline = time.monotonic() + 30

            def check_deadline(*_):
                if time.monotonic() > deadline:
                    raise TimeoutError("备份超过 30 秒")

            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=1)) as source:
                with closing(sqlite3.connect(snapshot)) as target:
                    source.backup(target, pages=128, progress=check_deadline)
            with os.fdopen(os.open(archive, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as handle:
                with ZipFile(handle, "w", compression=ZIP_DEFLATED) as bundle:
                    bundle.write(snapshot, ".local/jobflow.db")
                    for name, (path, info) in entries.items():
                        check_deadline()
                        if stat.S_ISDIR(info.st_mode):
                            bundle.writestr(name.as_posix() + "/", b"")
                            continue
                        with _profile_stream(path) as (source, opened), bundle.open(name.as_posix(), "w") as target:
                            if _signature(opened) != _signature(info):
                                raise ValueError("备份期间资料发生变化，请重试")
                            remaining = opened.st_size
                            while remaining:
                                check_deadline()
                                data = source.read(min(remaining, 1024**2))
                                if not data:
                                    raise ValueError("备份期间资料发生变化，请重试")
                                target.write(data)
                                remaining -= len(data)
            final = _profile_entries(root, m0_path)
            if {name: _signature(info) for name, (_, info) in final.items()} != {
                name: _signature(info) for name, (_, info) in entries.items()
            }:
                raise ValueError("备份期间资料发生变化，请重试")
            os.link(archive, output)
    return {"archive": str(output), "files": [".local/jobflow.db", *map(str, sorted(entries))]}


def _cache_candidates(root, cutoff):
    candidates = {}
    scanned = 0
    for dirname, pattern in CACHE_PATTERNS.items():
        directory = root / dirname
        try:
            if not stat.S_ISDIR(_info(directory).st_mode):
                continue
        except FileNotFoundError:
            continue
        for path in directory.iterdir():
            scanned += 1
            if scanned > MAX_ENTRIES:
                raise ValueError("缓存条目超过单次清理上限")
            if pattern.fullmatch(path.name):
                info = _info(path)
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_mtime < cutoff:
                    candidates[path] = _signature(info)
    return candidates


def _unreferenced(db, candidates):
    if any(lock["state"] in ("sending", "outcome_unknown") for lock in db.list_delivery_locks()):
        return {}
    # Include all raw JSON, legacy columns and meta proofs. A basename match is
    # deliberately conservative and covers both absolute and repository-relative paths.
    remaining = dict(candidates)
    for table in ("materials", "applications", "sources", "meta", "crawl_runs"):
        for row in db._connection.execute(f"SELECT * FROM {table}"):
            values = [value.casefold() for value in row if isinstance(value, str)]
            remaining = {path: signature for path, signature in remaining.items()
                         if not any(path.name.casefold() in value for value in values)}
            if not remaining:
                return {}
    return remaining


def _unlink_cache(path, signature):
    if os.unlink not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError("当前系统不支持安全缓存清理")
    # Resolve the two opened directories by descriptor. A replaced candidate
    # or directory must never redirect deletion outside the cache.
    root = path.parent.parent
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(root, flags)
    try:
        cache_fd = os.open(path.parent.name, flags, dir_fd=root_fd)
        try:
            current = os.stat(path.name, dir_fd=cache_fd, follow_symlinks=False)
            if stat.S_ISREG(current.st_mode) and _signature(current) == signature:
                os.unlink(path.name, dir_fd=cache_fd)
                return True
        finally:
            os.close(cache_fd)
    finally:
        os.close(root_fd)
    return False


def prune(db, days, *, dry_run):
    from .lifecycle import m2_lock

    if not 1 <= days <= 36_500:
        raise ValueError("清理天数须在 1 至 36500 之间")
    root = db.db_path.parent
    cutoff = time.time() - days * 86400
    _verify_parents(root / "cache")
    if not dry_run:
        for path in (root / "runtime", root / "runtime/m2.lock"):
            try:
                _info(path)
            except FileNotFoundError:
                pass
    lock = nullcontext(True) if dry_run else m2_lock(db.db_path)
    with lock as acquired:
        if not acquired:
            raise ValueError("岗位采集正在运行，请在完成后清理缓存")
        candidates = _unreferenced(db, _cache_candidates(root, cutoff))
        removed = []
        if not dry_run:
            with db.write_transaction():
                live = _unreferenced(db, _cache_candidates(root, cutoff))
                for path, signature in sorted(candidates.items()):
                    try:
                        if live.get(path) == signature and _unlink_cache(path, signature):
                            removed.append(str(path))
                    except FileNotFoundError:
                        continue
    return {"dry_run": dry_run, "candidates": list(map(str, sorted(candidates))), "removed": removed}
