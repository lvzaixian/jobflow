import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class ResumeBuildTest(unittest.TestCase):
    def test_build_preserves_content_and_last_successful_outputs(self):
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="简历 test ") as temporary:
            root = Path(temporary)
            module = root / "resume"
            module.mkdir()
            for name in (".gitignore", "Makefile", "template.tex", "example.tex"):
                shutil.copy2(source / name, module / name)
            (module / "scripts").mkdir()
            shutil.copy2(source / "scripts/run.py", module / "scripts/run.py")
            subprocess.run(["git", "init", "--quiet", str(root)], check=True, capture_output=True)

            def build():
                return subprocess.run(
                    ["make", "-C", str(module)],
                    cwd=root.parent,
                    capture_output=True,
                    text=True,
                )

            result = build()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            content = module / "content.tex"
            pdf = module / "resume.pdf"
            png = module / "resume.png"
            self.assertTrue(content.is_file(), "Resume content must stay inside the module")
            self.assertEqual(content.read_bytes(), (module / "example.tex").read_bytes())
            self.assertTrue(pdf.read_bytes().startswith(b"%PDF-"))
            png_bytes = png.read_bytes()
            self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(png_bytes[12:16], b"IHDR")
            self.assertGreater(int.from_bytes(png_bytes[16:20], "big"), 2400)
            self.assertGreater(int.from_bytes(png_bytes[20:24], "big"), 3400)
            info = subprocess.check_output(["pdfinfo", str(pdf)], text=True)
            self.assertRegex(info, r"Pages:\s+1\b")
            original_text = subprocess.check_output(["pdftotext", str(pdf), "-"], text=True)
            self.assertIn("教育经历", original_text)

            edited = content.read_bytes() + b"\n% Preserve this manual edit.\n"
            content.write_bytes(edited)
            result = build()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(content.read_bytes(), edited)
            successful_pdf = pdf.read_bytes()
            successful_png = png.read_bytes()

            invalid = edited + b"\n\\UndefinedResumeTestCommand\n"
            content.write_bytes(invalid)
            self.assertNotEqual(build().returncode, 0)
            self.assertEqual(content.read_bytes(), invalid)
            self.assertEqual(pdf.read_bytes(), successful_pdf)
            self.assertEqual(png.read_bytes(), successful_png)

            two_pages = edited + b"\n\\newpage\nSecond page.\n"
            content.write_bytes(two_pages)
            self.assertNotEqual(build().returncode, 0)
            self.assertRegex(
                subprocess.check_output(["pdfinfo", str(module / ".build/resume.pdf")], text=True),
                r"Pages:\s+2\b",
            )
            self.assertEqual(content.read_bytes(), two_pages)
            self.assertEqual(pdf.read_bytes(), successful_pdf)
            self.assertEqual(png.read_bytes(), successful_png)

            content.write_bytes(edited)
            result = build()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(content.read_bytes(), edited)
            self.assertEqual(
                subprocess.check_output(["pdftotext", str(pdf), "-"], text=True),
                original_text,
            )
            self.assertEqual(set(root.iterdir()), {module, root / ".git"})
            (module / "求职底稿.tex").write_text("% Private draft\n", encoding="utf-8")
            (module / "photo.jpg").write_bytes(b"private photo placeholder")
            subprocess.run(["git", "add", "--all"], cwd=root, check=True, capture_output=True)
            tracked = subprocess.check_output(["git", "ls-files"], cwd=root, text=True)
            self.assertEqual(
                set(tracked.splitlines()),
                {"resume/" + name for name in (".gitignore", "Makefile", "template.tex", "example.tex", "scripts/run.py")},
            )
            for name in ("scripts/import_basic.py", "tests/test_build.py"):
                self.assertEqual(
                    subprocess.run(["git", "check-ignore", "--quiet", str(module / name)], cwd=root).returncode,
                    1,
                )


if __name__ == "__main__":
    unittest.main()
