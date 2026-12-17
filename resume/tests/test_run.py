import json
import importlib.util
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import struct
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/run.py"
SOURCE = SCRIPT.parents[1]
spec = importlib.util.spec_from_file_location("resume_run", SCRIPT)
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


def write_test_png(path):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00\xff\xff\xff")) + chunk(b"IEND", b"")
    )


class ResumeRunTest(unittest.TestCase):
    def prepare_sample(self, root, name="虚构岗位", photo=False):
        module = root / "resume"
        module.mkdir(exist_ok=True)
        shutil.copy2(SOURCE / "template.tex", module / "template.tex")
        inputs = root / "inputs"
        inputs.mkdir(exist_ok=True)
        content = inputs / "正文.tex"
        content.write_text("\\section*{教育经历}\n虚构大学，示例课程。\n", encoding="utf-8")
        jd = inputs / "岗位.md"
        jd.write_text("虚构产品实习", encoding="utf-8")
        sources = inputs / "来源.md"
        sources.write_text("隔离测试虚构数据", encoding="utf-8")
        assets = []
        if photo:
            image = inputs / "photo.png"
            write_test_png(image)
            assets.append(image)
            with content.open("a", encoding="utf-8") as handle:
                handle.write("\\includegraphics[height=5mm]{photo.png}\n")
        result = runtime.prepare(argparse.Namespace(
            module=module, name=name, jd=[jd], content=content, sources=sources, asset=assets,
        ))
        return Path(result["run"]), module, content

    def test_state_write_does_not_follow_a_preexisting_temporary_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            run, _, source = self.prepare_sample(Path(temporary))
            original = source.read_bytes()
            (run / ".state.json.tmp").symlink_to(source)
            runtime.pause(run, "只更新本次停点")
            self.assertEqual(source.read_bytes(), original)
            self.assertFalse((run / "state.json").is_symlink())
            self.assertEqual(runtime.status(run)["phase"], "paused")

    def test_build_rejects_outputs_replaced_by_an_external_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run, module, _ = self.prepare_sample(root)
            external = root / "external"
            external.mkdir()
            (module / "outputs").symlink_to(external, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "成品目录"):
                runtime.build(run)
            self.assertEqual(list(external.iterdir()), [])
            self.assertEqual(runtime.status(run)["phase"], "failed")
            self.assertTrue((run / "work/content.tex").is_file())

    def test_build_rejects_changed_inputs_but_allows_parallel_notes(self):
        for name in ("content.tex", "template.tex", "photo.png", "JD/岗位.md", "来源记录.md", "notes/研究.md"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                run, module, _ = self.prepare_sample(Path(temporary), photo=True)
                original_run = runtime.subprocess.run

                def mutate_after_render(command, *args, **kwargs):
                    result = original_run(command, *args, **kwargs)
                    if command[0] == "pdftoppm":
                        target = run / "work" / name
                        target.parent.mkdir(exist_ok=True)
                        with target.open("ab") as handle:
                            handle.write(b"\n% concurrent edit\n")
                    return result

                with patch.object(runtime.subprocess, "run", mutate_after_render):
                    if name.startswith("notes/"):
                        result = runtime.build(run)
                        self.assertEqual(result["phase"], "awaiting_review")
                    else:
                        with self.assertRaisesRegex(ValueError, "输入.*变化"):
                            runtime.build(run)
                        self.assertFalse((module / "outputs" / run.name).exists())
                        self.assertEqual(runtime.status(run)["phase"], "failed")
                        self.assertTrue((run / "work/content.tex").is_file())

    def test_build_rejects_inputs_changed_while_packaging(self):
        with tempfile.TemporaryDirectory() as temporary:
            run, module, _ = self.prepare_sample(Path(temporary))
            working = run / "work/content.tex"
            original_copy = runtime.shutil.copyfile

            def mutate_after_copy(source, target, *args, **kwargs):
                result = original_copy(source, target, *args, **kwargs)
                if Path(source) == working:
                    with working.open("a", encoding="utf-8") as handle:
                        handle.write("\n% concurrent packaging edit\n")
                return result

            with patch.object(runtime.shutil, "copyfile", mutate_after_copy):
                with self.assertRaisesRegex(ValueError, "保存期间输入发生变化"):
                    runtime.build(run)
            self.assertFalse((module / "outputs" / run.name).exists())
            self.assertEqual(list((module / "outputs").glob(".saving-*")), [])
            self.assertEqual(runtime.status(run)["phase"], "failed")
            self.assertIn("concurrent packaging edit", working.read_text(encoding="utf-8"))

    def test_failed_build_can_resume_without_touching_source_or_old_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run, module, source = self.prepare_sample(root)
            another, _, _ = self.prepare_sample(root)
            self.assertNotEqual(run, another)
            (module / "resume.pdf").write_bytes(b"previous pdf")
            (module / "resume.png").write_bytes(b"previous png")
            unknown = run / "work/用户原有文件.md"
            unknown.write_text("不能被构建或清理接管", encoding="utf-8")
            runtime.pause(run, "待核对关键事实")
            self.assertEqual(runtime.load_state(run)[1]["phase"], "paused")
            working = run / "work/content.tex"
            working.write_text("\\UnknownResumeCommand", encoding="utf-8")
            runtime.track(run, ["work/content.tex"])
            with self.assertRaises(subprocess.CalledProcessError):
                runtime.build(run)
            self.assertEqual(runtime.load_state(run)[1]["phase"], "failed")
            self.assertFalse((module / "outputs" / run.name).exists())
            self.assertEqual((module / "resume.png").read_bytes(), b"previous png")
            self.assertEqual((module / "resume.pdf").read_bytes(), b"previous pdf")
            self.assertIn("虚构大学", source.read_text(encoding="utf-8"))
            working.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
            runtime.track(run, ["work/content.tex"])
            saved = runtime.build(run)
            original_package = (Path(saved["package"]) / "resume.pdf").read_bytes()
            with self.assertRaises(ValueError):
                runtime.build(run)
            self.assertEqual((Path(saved["package"]) / "resume.pdf").read_bytes(), original_package)
            runtime.publish(run)
            with self.assertRaises(ValueError):
                runtime.cleanup(run, False)
            link = run / "work/source-link"
            link.symlink_to(source)
            with self.assertRaisesRegex(ValueError, "符号链接"):
                runtime.cleanup(run, True)
            self.assertTrue(working.exists())
            self.assertTrue(source.exists())
            link.unlink()
            cleaned = runtime.cleanup(run, True)
            self.assertEqual(cleaned["preserved"], ["work/用户原有文件.md"])
            self.assertTrue(unknown.exists())
            self.assertTrue((another / "work/content.tex").exists())
            self.assertTrue((module / "resume.png").is_file())
            self.assertEqual((module / "resume.pdf").read_bytes(), original_package)

    def test_render_and_save_failures_leave_no_false_success_and_can_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run, module, _ = self.prepare_sample(root)
            tools = root / "tools"
            tools.mkdir()
            converter = tools / "pdftoppm"
            converter.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
            converter.chmod(0o700)
            with patch.dict(os.environ, {"PATH": str(tools) + os.pathsep + os.environ["PATH"]}):
                with self.assertRaises(subprocess.CalledProcessError):
                    runtime.build(run)
            self.assertEqual(runtime.load_state(run)[1]["phase"], "failed")
            self.assertFalse((module / "outputs" / run.name).exists())
            original_rename = runtime.os.rename

            def fail_save(source, target):
                if Path(target).name == run.name:
                    raise OSError("simulated archive storage failure")
                return original_rename(source, target)

            with patch.object(runtime.os, "rename", fail_save):
                with self.assertRaisesRegex(OSError, "archive storage"):
                    runtime.build(run)
            self.assertEqual(runtime.load_state(run)[1]["phase"], "failed")
            self.assertFalse((module / "outputs" / run.name).exists())
            self.assertEqual(list((module / "outputs").glob(".saving-*")), [])
            self.assertTrue((run / "work/content.tex").is_file())
            with patch.object(runtime.os, "rename", fail_save), patch.object(
                runtime.shutil, "rmtree", side_effect=OSError("cleanup storage failure")
            ):
                with self.assertRaisesRegex(OSError, "archive storage"):
                    runtime.build(run)
            self.assertIn("cleanup storage failure", runtime.status(run)["cleanup_error"])
            for leftover in (module / "outputs").glob(".saving-*"):
                shutil.rmtree(leftover)
            result = runtime.build(run)
            self.assertEqual(result["phase"], "awaiting_review")
            result = runtime.cleanup(run, True)
            self.assertEqual(result["phase"], "cleaned")
            self.assertFalse((run / "work").exists())
            self.assertTrue(Path(result["package"]).is_dir())

    def test_saved_package_recovers_after_state_write_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            run, module, _ = self.prepare_sample(Path(temporary))
            original_write = runtime.write_state

            def fail_after_save(path, state):
                if state["phase"] == "awaiting_review":
                    raise OSError("simulated state storage failure")
                return original_write(path, state)

            with patch.object(runtime, "write_state", fail_after_save):
                with self.assertRaisesRegex(OSError, "state storage"):
                    runtime.build(run)
            package = module / "outputs" / run.name
            pdf = (package / "resume.pdf").read_bytes()
            foreign = package / "用户文件.md"
            foreign.write_text("不能猜测为本次拥有", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "不一致"):
                runtime.status(run)
            self.assertTrue(foreign.exists())
            foreign.unlink()
            recovered = runtime.build(run)
            self.assertEqual(recovered["phase"], "awaiting_review")
            self.assertEqual((package / "resume.pdf").read_bytes(), pdf)
            self.assertEqual(runtime.status(run)["phase"], "awaiting_review")
            template = package / "LaTeX/template.tex"
            template.unlink()
            with self.assertRaisesRegex(ValueError, "不一致"):
                runtime.cleanup(run, True)
            self.assertTrue((run / "work/template.tex").exists())

    def test_publish_failure_preserves_old_pair_and_recovers(self):
        for failed_name in ("resume.pdf", "resume.png", ".current"):
            with self.subTest(failed_name=failed_name), tempfile.TemporaryDirectory() as temporary:
                module = Path(temporary)
                (module / "resume.pdf").write_bytes(b"old pdf")
                (module / "resume.png").write_bytes(b"old png")
                candidate = module / "outputs/version"
                candidate.mkdir(parents=True)
                candidate = candidate.resolve()
                (candidate / "resume.pdf").write_bytes(b"new pdf")
                (candidate / "resume.png").write_bytes(b"new png")
                original_replace = runtime.os.replace

                def replace(source, target):
                    target = Path(target)
                    is_switch = target.name != ".current" or Path(source).resolve() == candidate
                    if target.name == failed_name and is_switch:
                        raise OSError("simulated storage failure")
                    return original_replace(source, target)

                with patch.object(runtime.os, "replace", replace):
                    with self.assertRaises(OSError):
                        runtime.publish_pair(module, candidate)
                self.assertEqual((module / "resume.pdf").read_bytes(), b"old pdf")
                self.assertEqual((module / "resume.png").read_bytes(), b"old png")
                runtime.publish_pair(module, candidate)
                self.assertEqual((module / "resume.pdf").read_bytes(), b"new pdf")
                self.assertEqual((module / "resume.png").read_bytes(), b"new png")

    def test_isolated_version_can_be_rebuilt_without_original_inputs(self):
        with tempfile.TemporaryDirectory(prefix="岗位输出 test ") as temporary:
            root = Path(temporary)
            module = root / "resume"
            module.mkdir()
            shutil.copy2(SOURCE / "template.tex", module / "template.tex")
            inputs = root / "inputs"
            inputs.mkdir()
            (inputs / "正文.tex").write_text(
                "\\ResumeHeader{虚构候选人}{性别：男\\\\电话：00000000000}{\\includegraphics[height=23mm]{头像.png}}\n"
                "\\section*{教育经历}\n虚构大学，示例课程。\n", encoding="utf-8"
            )
            write_test_png(inputs / "头像.png")
            (inputs / "岗位.md").write_text("虚构产品实习：需求分析。\n", encoding="utf-8")
            (inputs / "来源.md").write_text("以上仅为隔离测试虚构数据。\n", encoding="utf-8")

            def command(*args):
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), *map(str, args)],
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return json.loads(result.stdout)

            run = Path(command(
                "prepare", "--module", module, "--name", "虚构岗位",
                "--jd", inputs / "岗位.md", "--content", inputs / "正文.tex",
                "--sources", inputs / "来源.md", "--asset", inputs / "头像.png",
            )["run"])
            result = command("build", run)
            package = Path(result["package"])
            self.assertEqual(result["phase"], "awaiting_review")
            self.assertFalse((module / "resume.png").exists())
            self.assertEqual(
                {p.name for p in package.iterdir()},
                {"JD", "LaTeX", "resume.png", "resume.pdf", "来源记录.md"},
            )
            shutil.rmtree(inputs)
            rebuilt = root / "rebuilt"
            shutil.copytree(package / "LaTeX", rebuilt)
            subprocess.run(["make", "-C", str(rebuilt)], check=True, capture_output=True)
            text = subprocess.check_output(["pdftotext", str(rebuilt / "resume.pdf"), "-"], text=True)
            self.assertIn("虚构候选人", text)
            info = subprocess.check_output(["pdfinfo", str(rebuilt / "resume.pdf")], text=True)
            self.assertRegex(info, r"Pages:\s+1\b")
            png = (package / "resume.png").read_bytes()
            self.assertGreater(int.from_bytes(png[16:20], "big"), 2400)
            self.assertGreater(int.from_bytes(png[20:24], "big"), 3400)
            notes = run / "work/notes"
            notes.mkdir()
            (notes / "研究.md").write_text("本次Agent的临时研究。", encoding="utf-8")
            command("track", run, "work/notes")
            unknown = run / "work/用户文件.md"
            unknown.write_text("未登记的个人文件", encoding="utf-8")
            changed = run / "work/content.tex"
            changed.write_text("用户在保存之后作出的修改。", encoding="utf-8")
            refused = subprocess.run(
                [sys.executable, str(SCRIPT), "cleanup", str(run)],
                capture_output=True, text=True,
            )
            self.assertNotEqual(refused.returncode, 0)
            self.assertTrue((notes / "研究.md").exists())
            cleaned = command("cleanup", run, "--confirm-usable")
            self.assertEqual(cleaned["phase"], "confirmed")
            self.assertEqual(set(cleaned["preserved"]), {"work/content.tex", "work/用户文件.md"})
            self.assertTrue(unknown.exists())
            self.assertTrue(changed.exists())
            self.assertFalse(notes.exists())
            self.assertTrue((package / "resume.pdf").exists())
            self.assertTrue((module / "template.tex").exists())


if __name__ == "__main__":
    unittest.main()
