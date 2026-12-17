from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Optional


def find_repo_root(start: Optional[Path] = None) -> Path:
    current = Path(start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / "jobflow" / "__init__.py").is_file():
            return candidate
    return Path(__file__).resolve().parent.parent


REPO_ROOT = find_repo_root(Path(__file__))
M0_EXAMPLE_PATH = REPO_ROOT / "config" / "m0-intent.example.yaml"
OFFICIAL_REGISTRY_PATH = REPO_ROOT / "config" / "official_registry.yaml"
LOCAL_DIR = REPO_ROOT / ".local"
DB_PATH = LOCAL_DIR / "jobflow.db"
DEMO_ROOT_DIR = REPO_ROOT / ".venv" / "jobflow-demo"
DEMO_DB_PATH = DEMO_ROOT_DIR / "jobflow-demo.db"
RUNTIME_DIR = LOCAL_DIR / "runtime"
PROOF_DIR = LOCAL_DIR / "proofs"
SENSITIVE_PROFILE_PATH = LOCAL_DIR / "sensitive-profile.yaml"
PROFILE_PATH = LOCAL_DIR / "profile.md"
M1_DIR = LOCAL_DIR / "m1"
MAIL_ENV_PATH = LOCAL_DIR / "mail.env"
BACKUP_DIR = LOCAL_DIR / "backups"
XHS_POSTER_DIR = LOCAL_DIR / "xhs_posters"
RESUME_SCRIPT_PATH = REPO_ROOT / "resume" / "scripts" / "run.py"
RESUME_CONTENT_PATH = REPO_ROOT / "resume" / "content.tex"
RESUME_PHOTO_PATH = REPO_ROOT / "resume" / "证件照.jpg"
RESUME_OUTPUT_DIR = REPO_ROOT / "resume" / "outputs"
SCRIPTS_DIR = REPO_ROOT / "jobflow" / "scripts"


def resolve_repo_path(value: str | Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else REPO_ROOT / path


def atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False,
        ) as output:
            temp_path = Path(output.name)
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        if mode is not None and os.name == "posix":
            os.chmod(temp_path, mode)
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def safe_json_loads(raw: Any, default: Any = None) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if raw is None or raw == "" or raw == b"":
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def parse_iso_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00") if isinstance(raw, str) else raw)
    except (ValueError, TypeError):
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)


def default_db_path(repo_root: Optional[Path] = None) -> Path:
    return Path(os.environ.get("JOBFLOW_DB") or (repo_root or REPO_ROOT) / ".local" / "jobflow.db").expanduser().resolve()


def default_demo_db_path(root: Path = REPO_ROOT) -> Path:
    return root / ".venv" / "jobflow-demo" / "jobflow-demo.db"


def validate_demo_db_path(db_path: Path, *, real_db_path: Path = DB_PATH, local_dir: Path = LOCAL_DIR) -> Path:
    candidate = db_path.expanduser().absolute()
    private = local_dir.resolve()
    resolved = candidate.resolve()
    message = "演示数据库必须位于真实数据目录之外，且不能指向真实数据库"
    # Inspect each prefix before collapsing the path, including links followed by '..'.
    if any(prefix.resolve().is_relative_to(private) or prefix.is_relative_to(local_dir.absolute())
           for prefix in (candidate, *candidate.parents)):
        raise ValueError(message)
    if resolved == real_db_path.resolve():
        raise ValueError(message)
    try:
        same_file = resolved.samefile(real_db_path)
    except FileNotFoundError:
        same_file = False
    if same_file:
        raise ValueError(message)
    return resolved


def ensure_private_file_permissions(path: Path) -> None:
    if os.name == "posix":
        path.chmod(0o600)


def default_m0_path(repo_root: Optional[Path] = None) -> Path:
    return Path(os.environ.get("JOBFLOW_M0") or (repo_root or REPO_ROOT) / ".local" / "m0-intent.yaml").expanduser().resolve()


def legacy_profile_path(repo_root: Optional[Path] = None) -> Path:
    return (repo_root or REPO_ROOT) / ".local" / "m2" / "profile.yaml"
