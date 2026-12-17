from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

import bootstrap
from bootstrap import link_workbuddy_skills


SKILL_NAMES = (
    "jobflow-m0-grill",
    "jobflow-m1-onboard",
    "jobflow-m2-search",
    "jobflow-m3-prepare",
    "jobflow-m3-review",
    "jobflow-m4-apply",
)


@pytest.fixture
def skill_root(tmp_path):
    for name in SKILL_NAMES:
        (tmp_path / "skills" / name).mkdir(parents=True)
    return tmp_path


def test_creates_all_relative_skill_links(skill_root):
    assert link_workbuddy_skills(skill_root) == {
        "linked": list(SKILL_NAMES),
        "skipped": [],
    }

    for name in SKILL_NAMES:
        link = skill_root / ".workbuddy" / "skills" / name
        assert link.is_symlink()
        assert link.readlink() == Path("..", "..", "skills", name)
        assert link.resolve(strict=True) == (skill_root / "skills" / name).resolve()


def test_repeated_run_skips_existing_links(skill_root):
    link_workbuddy_skills(skill_root)

    assert link_workbuddy_skills(skill_root) == {
        "linked": [],
        "skipped": list(SKILL_NAMES),
    }


def test_preserves_existing_skill_directory(skill_root):
    name = SKILL_NAMES[0]
    existing = skill_root / ".workbuddy" / "skills" / name
    existing.mkdir(parents=True)
    custom = existing / "SKILL.md"
    custom.write_text("Local skill", encoding="utf-8")

    result = link_workbuddy_skills(skill_root)

    assert result == {"linked": list(SKILL_NAMES[1:]), "skipped": [name]}
    assert existing.is_dir()
    assert not existing.is_symlink()
    assert custom.read_text(encoding="utf-8") == "Local skill"


def test_unsupported_symlinks_are_skipped(skill_root, monkeypatch, capsys):
    def unsupported(*args, **kwargs):
        raise OSError("Symlinks unavailable")

    monkeypatch.setattr(Path, "symlink_to", unsupported)

    assert link_workbuddy_skills(skill_root) == {
        "linked": [],
        "skipped": list(SKILL_NAMES),
    }
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_project_host_skills_all_three_roots(skill_root):
    expected = [f"{host}/{name}" for host in bootstrap.HOST_SKILL_TARGETS for name in SKILL_NAMES]

    result = bootstrap.project_host_skills(skill_root)
    assert result["linked"] == expected
    assert result["errors"] == []
    for entry in expected:
        link = skill_root / entry
        assert link.readlink() == Path("..", "..", "skills", link.name)
        assert link.resolve(strict=True) == skill_root / "skills" / link.name
    assert bootstrap.project_host_skills(skill_root)["unchanged"] == expected


def test_project_host_skills_repairs_broken_symlink(skill_root):
    destination = skill_root / ".agents/skills"
    destination.mkdir(parents=True)
    broken = destination / SKILL_NAMES[0]
    broken.symlink_to(destination / "missing-project-skill")
    custom_root = skill_root / "custom-skill"
    custom_root.mkdir()
    existing = destination / SKILL_NAMES[1]
    existing.symlink_to(custom_root, target_is_directory=True)

    result = bootstrap.project_host_skills(skill_root)
    assert broken.resolve(strict=True) == skill_root / "skills" / broken.name
    assert existing.resolve(strict=True) == custom_root
    assert existing.relative_to(skill_root).as_posix() in result["preserved"]


def test_project_host_skills_preserves_symlink_projection_parents(skill_root):
    user_skills = skill_root / "user-skills"
    user_skills.mkdir()
    (skill_root / ".agents").mkdir()
    (skill_root / ".agents/skills").symlink_to(user_skills, target_is_directory=True)
    (skill_root / ".claude").symlink_to(user_skills, target_is_directory=True)

    result = bootstrap.project_host_skills(skill_root)
    assert len(result["preserved"]) == 2 * len(SKILL_NAMES)
    assert sorted(user_skills.iterdir()) == []


def test_project_host_skills_windows_copy_fallback_and_preserves_custom_dir(skill_root, monkeypatch):
    def unsupported(*args, **kwargs):
        raise OSError("Symlinks unavailable")

    monkeypatch.setattr(Path, "symlink_to", unsupported)
    existing = skill_root / ".workbuddy/skills" / SKILL_NAMES[0]
    existing.mkdir(parents=True)
    (existing / "SKILL.md").write_text("Custom")
    original = skill_root / "skills" / SKILL_NAMES[1] / "SKILL.md"
    original.write_text("Original")

    result = bootstrap.project_host_skills(skill_root)
    assert len(result["copied"]) == 3 * len(SKILL_NAMES) - 1
    assert result["preserved"] == [existing.relative_to(skill_root).as_posix()]
    for entry in result["copied"]:
        projected = skill_root / entry
        assert (projected / ".jobflow-managed-skill").is_file()
        assert not projected.is_symlink()
    projected = existing.with_name(original.parent.name)
    assert (projected / "SKILL.md").read_text() == "Original"
    (original.parent / "reference.md").write_text("New reference")
    assert len(bootstrap.project_host_skills(skill_root)["copied"]) == 3
    assert (projected / "reference.md").read_text() == "New reference"
    assert (existing / "SKILL.md").read_text() == "Custom"
    assert not (existing / ".jobflow-managed-skill").exists()


@pytest.fixture
def bootstrap_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(bootstrap, "VENV_DIR", tmp_path / ".venv")
    return tmp_path


def test_bootstrap_cli_accepts_port_and_check(bootstrap_workspace, capsys):
    assert bootstrap.main(["--check", "--port", "8790", "--init", "--start"]) == 1
    assert "8790" in capsys.readouterr().out
    assert list(bootstrap_workspace.iterdir()) == []


def test_bootstrap_pip_failure_prints_chinese_mirror_hint(bootstrap_workspace, monkeypatch, capsys):
    py = bootstrap.venv_python()
    py.parent.mkdir(parents=True)
    py.touch()
    monkeypatch.setattr(bootstrap, "can_import", lambda *args: False)

    def fail_install(cmd):
        assert cmd[1:4] == ["-m", "pip", "install"]
        assert "--disable-pip-version-check" in cmd
        assert cmd[cmd.index("--retries") + 1] == "2"
        assert cmd[cmd.index("--timeout") + 1] == "30"
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(bootstrap, "run", fail_install)
    assert bootstrap.main(["--init"]) == 1
    err = capsys.readouterr().err
    assert "依赖安装失败" in err and "https://pypi.tuna.tsinghua.edu.cn/simple" in err
    assert "Traceback" not in err


def test_bootstrap_demo_passes_port_without_projecting_skills(bootstrap_workspace, monkeypatch):
    py = bootstrap.venv_python()
    py.parent.mkdir(parents=True)
    py.touch()
    monkeypatch.setattr(bootstrap, "can_import", lambda *args: True)
    child = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(bootstrap.subprocess, "run", child)

    assert bootstrap.main(["--demo", "--port", "8790", "--init"]) == 0
    assert child.call_args.args[0][-2:] == ["demo", "8790"]
    assert list(bootstrap_workspace.iterdir()) == [bootstrap.VENV_DIR]


def test_demo_workbench_uses_shared_database_path(bootstrap_workspace, monkeypatch):
    from jobflow.web import daemon

    launch = Mock(return_value={"status": "started", "url": "http://127.0.0.1:8790"})
    monkeypatch.setattr(daemon, "ensure_daemon", launch)

    assert bootstrap.start_workbench(True, 8790) == 0
    launch.assert_called_once_with(
        "127.0.0.1", 8790, bootstrap_workspace / ".venv/jobflow-demo/jobflow-demo.db", demo_mode=True,
    )
