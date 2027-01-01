import io
import json
import os
import subprocess
import sys
import unittest

from helpers import GitCase, ORIGINAL, ROOT, make_patch
from test_watchdog import WatchdogError, analyze, parse_diff
from test_watchdog.paths import glob_match

WEAK = ORIGINAL.replace("    assert total([]) == 0\n", "")


class ParserTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(parse_diff(""), ([], []))

    def test_invalid(self):
        with self.assertRaises(WatchdogError):
            parse_diff("this is not a diff\n")

    def test_truncated(self):
        with self.assertRaisesRegex(WatchdogError, "Truncated"):
            parse_diff("--- a/tests/test_a.py\n+++ b/tests/test_a.py\n@@ -1,2 +1,2 @@\n-a\n+b\n")

    def test_content_resembling_headers(self):
        patch = "--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n--- old\n+++ new\n same\n"
        changes, _ = parse_diff(patch)
        self.assertEqual(changes[0].old[0].text, "-- old")
        self.assertEqual(changes[0].new[0].text, "++ new")

    def test_added_and_deleted(self):
        added, _ = parse_diff(make_patch("tests/test_a.py", None, ORIGINAL))
        deleted, _ = parse_diff(make_patch("tests/test_a.py", ORIGINAL, None))
        self.assertEqual(added[0].status, "A")
        self.assertEqual(deleted[0].status, "D")
        self.assertEqual([f.code for f in analyze(deleted).findings], ["TW101", "TW101"])

    def test_no_newline_marker(self):
        patch = "--- a/tests/test_a.py\n+++ b/tests/test_a.py\n@@ -1 +1 @@\n-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file\n"
        changes, _ = parse_diff(patch)
        self.assertEqual(changes[0].new[0].text, "new")

    def test_partial_assertion_change(self):
        before = "import os\n\n\n" + "\n".join("X%d = %d" % (i, i) for i in range(8)) + "\n\n"
        before += "def test_a():\n" + "".join("    value%d = %d\n" % (i, i) for i in range(10))
        before += "    assert run() == 3\n    assert other() == 4\n    assert last() == 5\n    finish()\n    finish()\n    finish()\n    finish()\n"
        after = before.replace("    assert other() == 4\n", "")
        changes, _ = parse_diff(make_patch("tests/test_a.py", before, after, context=1))
        self.assertFalse(changes[0].complete)
        self.assertEqual([f.code for f in analyze(changes).findings], ["TW104"])

    def test_multiple_hunks(self):
        before = "".join(
            "def test_%d():\n    assert run(%d) == %d\n\n\n\n\n\n\n" % (i, i, i)
            for i in range(3)
        )
        after = before.replace("    assert run(0) == 0\n", "    pass\n").replace("    assert run(2) == 2\n", "    pass\n")
        changes, _ = parse_diff(make_patch("tests/test_a.py", before, after, context=0))
        self.assertEqual(len(changes[0].hunks), 2)
        findings = analyze(changes).findings
        self.assertEqual([f.code for f in findings], ["TW104"])
        self.assertIn("from 2 to 0", findings[0].message)

    def test_full_context_validation(self):
        patch = "--- a/a.py\n+++ b/a.py\n@@ -4 +4 @@\n-a\n+b\n"
        with self.assertRaises(WatchdogError):
            parse_diff(patch, full_context=True)

    def test_combined_diff_rejected(self):
        with self.assertRaises(WatchdogError):
            parse_diff("diff --cc a.py\n")

    def test_glob(self):
        self.assertTrue(glob_match("test_a.py", ["**/test_*.py"]))
        self.assertTrue(glob_match("a/b/test_a.py", ["**/test_*.py"]))
        self.assertFalse(glob_match("a/b/test_a.py", ["a/*.py"]))
        self.assertTrue(glob_match("vendor/a/b.py", ["vendor/"]))
        self.assertTrue(glob_match("test1.py", ["test[0-9].py"]))
        self.assertFalse(glob_match("testx.py", ["test[0-9].py"]))
        self.assertTrue(glob_match("testx.py", ["test[!0-9].py"]))


class GitTests(GitCase):
    def initial(self, path="tests/test_sample.py", content=ORIGINAL):
        self.write(path, content)
        return self.commit()

    def test_clean_repository(self):
        self.initial()
        code, out, err = self.cli()
        self.assertEqual(code, 0, err)
        self.assertIn("0 finding(s)", out)

    def test_working_and_staged(self):
        self.initial()
        self.write("tests/test_sample.py", WEAK)
        self.assertEqual(self.codes(), ["TW104"])
        self.assertEqual(self.codes("--staged"), [])
        self.git("add", "tests/test_sample.py")
        self.assertEqual(self.codes("--staged"), ["TW104"])
        # A working-tree restoration hides the change from the default comparison,
        # but the staged version remains visible to --staged.
        self.write("tests/test_sample.py", ORIGINAL)
        self.assertEqual(self.codes(), [])
        self.assertEqual(self.codes("--staged"), ["TW104"])

    def test_committed_comparison(self):
        first = self.initial()
        self.write("tests/test_sample.py", WEAK)
        second = self.commit()
        self.assertEqual(self.codes(), [])
        self.assertEqual(self.codes("--base", first), ["TW104"])
        self.write("tests/test_sample.py", ORIGINAL)
        self.assertEqual(self.codes("--base", first, "--head", second), ["TW104"])

    def test_merge_base(self):
        first = self.initial()
        self.git("branch", "topic")
        self.write("other.txt", "main change\n")
        main = self.commit()
        self.git("checkout", "-q", "topic")
        self.write("tests/test_sample.py", WEAK)
        self.commit()
        data = self.data("--base", main, "--merge-base")
        self.assertTrue(data["source"].startswith(first[:12]))
        self.assertEqual([f["code"] for f in data["findings"]], ["TW104"])

    def test_deleted_file(self):
        self.initial()
        (self.root / "tests/test_sample.py").unlink()
        self.assertEqual(self.codes(), ["TW101", "TW101"])

    def test_rename(self):
        self.initial()
        self.git("mv", "tests/test_sample.py", "tests/test_renamed.py")
        self.assertEqual(self.codes(), [])
        self.write("tests/test_renamed.py", WEAK)
        self.assertEqual(self.codes(), ["TW104"])

    def test_special_filenames_and_patch_roundtrip(self):
        names = ["tests/test space.py", 'tests/test_quote".py', "tests/test_日本語.py"]
        # Windows disallows some of these names.
        if os.name == "nt":
            self.skipTest("POSIX filenames required")
        for name in names:
            self.write(name, ORIGINAL)
        self.commit()
        for name in names:
            self.write(name, WEAK)
        report = self.data()
        self.assertCountEqual([f["path"] for f in report["findings"]], names)
        patch = self.git("diff", "--no-ext-diff", "-U10000", "HEAD")
        changes, warnings = parse_diff(patch)
        self.assertEqual(warnings, [])
        self.assertCountEqual([f.path for f in analyze(changes).findings], names)

    def test_no_prefix_patch(self):
        self.initial()
        self.write("tests/test_sample.py", WEAK)
        patch = self.git("diff", "--no-prefix", "-U10000")
        changes, _ = parse_diff(patch)
        self.assertEqual(changes[0].path, "tests/test_sample.py")
        self.assertEqual([f.code for f in analyze(changes).findings], ["TW104"])

    def test_deleted_and_renamed_patch(self):
        self.initial()
        self.write("tests/test_delete.py", "def test_deleted():\n    assert 2 + 3 == 5\n")
        self.commit()
        self.git("mv", "tests/test_sample.py", "tests/test_moved.py")
        self.git("rm", "-q", "tests/test_delete.py")
        changes, _ = parse_diff(self.git("diff", "--cached", "-M"))
        by_path = {c.path: c for c in changes}
        self.assertEqual(by_path["tests/test_moved.py"].status, "R")
        self.assertEqual(by_path["tests/test_delete.py"].status, "D")
        self.assertEqual([f.code for f in analyze(changes).findings], ["TW101"])

    def test_untracked(self):
        self.initial()
        self.write("new.test.js", 'test.only("x", () => {\n expect(run()).toBe(1);\n});\n')
        self.assertEqual(self.codes(), [])
        self.assertEqual(self.codes("--include-untracked"), ["TW103"])

    def test_unborn_repository(self):
        self.write("new.test.js", 'test.skip("x", () => {\n expect(run()).toBe(1);\n});\n')
        self.git("add", ".")
        self.assertEqual(self.codes(), ["TW102"])
        self.assertEqual(self.codes("--staged"), ["TW102"])

    def test_path_filter_and_subdirectory(self):
        self.write("tests/test_a.py", ORIGINAL)
        self.write("tests/test_b.py", ORIGINAL)
        self.write("test_root.py", ORIGINAL)
        self.commit()
        self.write("tests/test_a.py", WEAK)
        self.write("tests/test_b.py", WEAK)
        self.write("test_root.py", WEAK)
        self.assertEqual([f["path"] for f in self.data("tests/test_a.py")["findings"]], ["tests/test_a.py"])
        code, out, err = self.cli("-C", str(self.root / "tests"), "--format", "json", "test_b.py")
        self.assertEqual(code, 1, err)
        self.assertEqual([f["path"] for f in json.loads(out)["findings"]], ["tests/test_b.py"])

    def test_binary_warning(self):
        self.write("data.bin", b"\x00\x01")
        self.commit()
        self.write("data.bin", b"\x00\x02")
        data = self.data()
        self.assertEqual(data["findings"], [])
        self.assertEqual(len(data["warnings"]), 1)
        changes, warnings = parse_diff(self.git("diff", "--binary"))
        self.assertEqual(changes, [])
        self.assertEqual(len(warnings), 1)

    @unittest.skipIf(os.name == "nt", "POSIX symlinks required")
    def test_symlink_not_followed(self):
        self.initial()
        outside = self.base / "outside.py"
        outside.write_text(ORIGINAL, encoding="utf-8")
        target = self.root / "tests/test_sample.py"
        target.unlink()
        target.symlink_to(outside)
        data = self.data()
        self.assertTrue(data["warnings"])

    def test_errors(self):
        self.initial()
        cases = [
            ("--base", "missing"),
            ("--base=--help",),
            ("--head", "HEAD"),
            ("--staged", "--base", "HEAD", "--head", "HEAD"),
            ("--merge-base",),
            ("../outside",),
            ("--disable", "TW999"),
            ("--full-context",),
            ("--staged", "--include-untracked"),
        ]
        for args in cases:
            with self.subTest(args=args):
                code, _, err = self.cli(*args)
                self.assertEqual(code, 2, err)
                self.assertIn("error:", err)

    def test_not_repository(self):
        code, _, err = self.cli("-C", str(self.base))
        self.assertEqual(code, 2)
        self.assertIn("error:", err)

    def test_read_only(self):
        self.initial()
        self.write("tests/test_sample.py", WEAK)
        index = (self.root / ".git/index").read_bytes()
        before = self.git("status", "--porcelain")
        self.cli()
        self.assertEqual(index, (self.root / ".git/index").read_bytes())
        self.assertEqual(before, self.git("status", "--porcelain"))


class CliTests(GitCase):
    def setUp(self):
        super().setUp()
        self.write("tests/test_sample.py", ORIGINAL)
        self.commit()
        self.write("tests/test_sample.py", WEAK)

    def test_exit_thresholds(self):
        self.assertEqual(self.cli()[0], 1)
        self.assertEqual(self.cli("--fail-on", "never")[0], 0)
        self.write("tests/test_sample.py", ORIGINAL.replace("== 3", "== 4"))
        self.assertEqual(self.cli()[0], 0)
        self.assertEqual(self.cli("--fail-on", "low")[0], 1)

    def test_display_filter_preserves_exit_code(self):
        self.write("tests/test_sample.py", WEAK.replace("== 3", "== 4"))
        data = self.data("--min-severity", "high")
        self.assertTrue(all(f["severity"] == "high" for f in data["findings"]))
        self.write("tests/test_sample.py", ORIGINAL.replace("== 3", "== 4"))
        code, out, _ = self.cli("--min-severity", "high", "--fail-on", "low", "--format", "json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["findings"], [])

    def test_formats(self):
        code, out, err = self.cli("--format", "markdown")
        self.assertEqual(code, 1, err)
        self.assertIn("| high | TW104 |", out)
        code, out, err = self.cli("--format", "sarif")
        self.assertEqual(code, 1, err)
        sarif = json.loads(out)
        self.assertEqual(sarif["version"], "2.1.0")
        run = sarif["runs"][0]
        self.assertEqual(run["results"][0]["ruleId"], "TW104")
        self.assertEqual(run["tool"]["driver"]["rules"][run["results"][0]["ruleIndex"]]["id"], "TW104")

    def test_baseline(self):
        baseline = self.base / "baseline.json"
        code, _, err = self.cli("--write-baseline", str(baseline), "--fail-on", "never")
        self.assertEqual(code, 0, err)
        data = self.data("--baseline", str(baseline))
        self.assertEqual(data["suppressed"], 1)
        self.assertEqual(data["findings"], [])
        self.assertEqual(self.cli("--write-baseline", str(baseline))[0], 2)
        self.assertEqual(self.cli("--write-baseline", str(baseline), "--force")[0], 1)

    def test_config(self):
        self.write(".test-watchdog.json", json.dumps({"exclude": ["tests/**"], "fail_on": "never"}))
        self.git("add", ".test-watchdog.json")
        self.assertEqual(self.codes(), ["TW205"])
        self.assertEqual(self.codes("--no-config"), ["TW205", "TW104"])
        self.assertEqual(self.cli()[0], 0)

    def test_config_baseline(self):
        baseline = self.base / "baseline.json"
        self.cli("--write-baseline", str(baseline))
        config = self.base / "config.json"
        config.write_text(json.dumps({"baseline": "baseline.json"}), encoding="utf-8")
        self.assertEqual(self.codes("--config", str(config)), [])
        self.assertEqual(self.codes("--config", str(config), "--no-baseline"), ["TW104"])

    def test_invalid_configs(self):
        for value in ['[]', '{', '{"unknown": 1}', '{"exclude": "tests"}', '{"disable": ["TW999"]}', '{"severity": {"TW101": "urgent"}}', '{"fail_on": []}']:
            with self.subTest(value=value):
                self.write(".test-watchdog.json", value)
                self.assertEqual(self.cli()[0], 2)

    def test_invalid_baseline(self):
        path = self.base / "bad.json"
        path.write_text('{"version": 2}', encoding="utf-8")
        self.assertEqual(self.cli("--baseline", str(path))[0], 2)

    def test_output_and_protection(self):
        output = self.base / "result.json"
        code, out, err = self.cli("--output", str(output), "--format", "json")
        self.assertEqual(code, 1, err)
        self.assertEqual(out, "")
        self.assertEqual(len(json.loads(output.read_text())["findings"]), 1)
        target = self.root / "tests/test_sample.py"
        self.assertEqual(self.cli("--output", str(target))[0], 2)
        self.assertEqual(target.read_text(), WEAK)
        self.assertEqual(self.cli("--output", str(self.root / ".git/config"))[0], 2)

    def test_stdin(self):
        patch = make_patch("tests/test_sample.py", ORIGINAL, WEAK)
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        p = subprocess.run(
            [sys.executable, "-m", "test_watchdog", "--diff", "-", "--no-config", "--format", "json"],
            input=patch.encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        self.assertEqual(p.returncode, 1, p.stderr.decode())
        self.assertEqual(json.loads(p.stdout)["findings"][0]["code"], "TW104")

    def test_diff_conflicts(self):
        self.assertEqual(self.cli("--diff", "-", "--staged")[0], 2)

    def test_list_rules(self):
        code, out, _ = self.cli("--list-rules")
        self.assertEqual(code, 0)
        self.assertIn("TW101", out)
        self.assertIn("TW302", out)

    def test_terminal_control_characters(self):
        from test_watchdog.report import safe
        self.assertNotIn("\x1b", safe("hello\x1b[31m"))

    def test_demo_is_reproducible(self):
        sys.path.insert(0, str(ROOT / "examples"))
        try:
            import generate_demo
        finally:
            sys.path.pop(0)
        self.assertEqual(generate_demo.build(), (ROOT / "examples/weakened-tests.diff").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
