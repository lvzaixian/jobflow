"""Copy a selected basic-material plan into the project's private originals."""
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import unicodedata
from datetime import datetime, timezone


FIELDS = ["source_id", "material_id", "source_path", "local_path", "sha256",
          "collected_at", "kind", "derived_from"]
INPUT = ["source_id", "source_path", "kind", "derived_from"]


def _filename(name):
    return (name.strip() not in {"", ".", ".."} and "/" not in name and "\\" not in name and
            not name.startswith(".import-") and
            not any(unicodedata.category(char) in {"Cc", "Cf"} for char in name))


def _regular(path, private=False):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or (private and info.st_nlink != 1):
        raise ValueError("Unsafe file type or link")


def _record(entry):
    if (not isinstance(entry, dict) or set(entry) not in (set(INPUT), set(INPUT) | {"filename"}) or
            not all(isinstance(value, str) for value in entry.values()) or
            not re.fullmatch(r"B\d{3,}", entry["source_id"], flags=re.ASCII) or
            not Path(entry["source_path"]).is_absolute() or
            entry["kind"] not in {"original", "derived", "narrative", "user_statement"} or
            (entry["derived_from"] and not re.fullmatch(r"B\d{3,}", entry["derived_from"], flags=re.ASCII)) or
            ("filename" in entry and not _filename(entry["filename"]))):
        raise ValueError("Invalid plan record")


def _context(plan, root, create=False):
    if not isinstance(plan, list):
        raise ValueError("Plan must be an array")
    for entry in plan:
        _record(entry)
        if not _filename(entry.get("filename", Path(entry["source_path"]).name)):
            raise ValueError("Unsafe original filename")
        _regular(Path(entry["source_path"]))
    root = Path(root) if root is not None else Path(__file__).resolve().parents[2]
    local = root / ".local"
    for folder in [root, local, local / "originals", local / "originals/basic"]:
        if create and not folder.exists() and not folder.is_symlink():
            folder.mkdir(mode=0o700)
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError("Unsafe originals directory")
        if create and folder != root:
            folder.chmod(0o700)
    return local


def _read_manifest(local):
    path = local / "originals/manifest.csv"
    if not path.exists() and not path.is_symlink():
        return []
    _regular(path, private=True)
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if reader.fieldnames != FIELDS:
            raise ValueError("Invalid manifest header")
        rows = list(reader)
    identities, materials = set(), {}
    for row in rows:
        if set(row) != set(FIELDS) or not all(isinstance(value, str) for value in row.values()):
            raise ValueError("Invalid manifest record")
        _record({key: row[key] for key in INPUT})
        digest = row["sha256"]
        stamp = datetime.fromisoformat(row["collected_at"])
        identity = tuple(row[key] for key in INPUT) + (digest,)
        if (not re.fullmatch(r"[0-9a-f]{64}", digest) or row["material_id"] != digest or
                not row["local_path"].startswith("originals/basic/") or
                not _filename(row["local_path"][len("originals/basic/"):]) or
                stamp.tzinfo is None or identity in identities or
                materials.get(digest, row["local_path"]) != row["local_path"]):
            raise ValueError("Invalid manifest identity or path")
        target = local / row["local_path"]
        _regular(target, private=True)
        if _hash(target) != digest:
            raise ValueError("Existing copy is damaged")
        identities.add(identity)
        materials[digest] = row["local_path"]
    return rows


def _hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_manifest(path, rows):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                         prefix=".import-", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def import_basic(plan, root=None):
    local = _context(plan, root, create=True)
    directory = local / "originals/basic"
    manifest = directory.parent / "manifest.csv"
    rows = _read_manifest(local)
    copied = added = 0
    materials = {row["sha256"]: local / row["local_path"] for row in rows}
    for entry in plan:
        source = Path(entry["source_path"])
        digest = _hash(source)
        target = materials.get(digest)
        if target is None:
            for candidate in directory.iterdir():
                if candidate in materials.values() or candidate.name.startswith(".import-"):
                    continue
                _regular(candidate, private=True)
                if not _filename(candidate.name):
                    raise ValueError("Unsafe original filename")
                if _hash(candidate) == digest:
                    target = candidate
                    break
        if target is None:
            name = Path(entry.get("filename", source.name))
            target = directory / name
            number = 2
            while target.exists() or target.is_symlink():
                _regular(target, private=True)
                target = directory / f"{name.stem}_{number}{name.suffix}"
                number += 1
        if target.exists() or target.is_symlink():
            _regular(target, private=True)
            if _hash(target) != digest:
                raise ValueError("Existing copy is damaged")
            if not source.samefile(target):
                target.chmod(0o600)
        if not target.exists():
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(prefix=".import-", dir=directory, delete=False) as stream:
                    temporary = Path(stream.name)
                    with source.open("rb") as original:
                        shutil.copyfileobj(original, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                if _hash(source) != digest or _hash(temporary) != digest:
                    raise ValueError("Source changed during copy")
                # shortcut: single-process imports; add a lock before concurrent imports.
                os.rename(temporary, target)
                copied += 1
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        if _hash(source) != digest:
            raise ValueError("Source changed during import")
        materials[digest] = target
        if not any(all(row[key] == entry[key] for key in INPUT) and
                   row["sha256"] == digest for row in rows):
            rows.append(dict({key: entry[key] for key in INPUT}, material_id=digest, sha256=digest,
                             local_path=target.relative_to(local).as_posix(),
                             collected_at=datetime.now(timezone.utc).isoformat()))
            added += 1
    if added:
        _write_manifest(manifest, rows)
    return {"copied": copied, "added": added}


def verify(plan, root=None):
    local = _context(plan, root)
    rows = _read_manifest(local)
    for entry in plan:
        digest = _hash(Path(entry["source_path"]))
        if not any(all(row[key] == entry[key] for key in INPUT) and
                   row["sha256"] == digest and _hash(local / row["local_path"]) == digest
                   for row in rows):
            raise ValueError("Selected source is not verified")
    return {"verified": len(plan)}


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate plan key")
    return result


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            raise ValueError("Expected one plan path")
        with open(sys.argv[1], encoding="utf-8") as stream:
            plan = json.load(stream, object_pairs_hook=_unique_keys)
        counts = import_basic(plan)
        counts.update(verify(plan))
    except (OSError, ValueError, csv.Error):
        print(json.dumps({"failed": 1}), file=sys.stderr)
        sys.exit(1)
    print(json.dumps(counts))
