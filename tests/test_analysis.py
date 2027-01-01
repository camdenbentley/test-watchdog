import unittest

from helpers import AnalysisCase, ORIGINAL, change
from test_watchdog import Options, analyze


def py(body):
    return "def test_a():\n" + "".join("    " + line + "\n" for line in body.splitlines())


def js(body, declaration='test("a", () => {'):
    return declaration + "\n" + "".join("  " + line + "\n" for line in body.splitlines()) + "});\n"


class TableTests(AnalysisCase):
    pass


# Each row describes a change and the exact findings expected from it.
CASES = [
    ("unchanged", None, ORIGINAL, ORIGINAL, []),
    ("new_file", None, None, ORIGINAL, []),
    ("formatting", None, ORIGINAL, ORIGINAL.replace("assert total([]) == 0", "assert total( [] )==0  # empty"), []),
    ("removed_assertion", None, ORIGINAL, ORIGINAL.replace("    assert total([]) == 0\n", ""), ["TW104"]),
    ("removed_test", None, ORIGINAL, ORIGINAL.split("def test_other")[0], ["TW101"]),
    ("removed_file", None, ORIGINAL, None, ["TW101", "TW101"]),
    ("renamed_test", None, ORIGINAL, ORIGINAL.replace("def test_other", "def test_renamed"), []),
    ("commented_test", None, ORIGINAL, ORIGINAL.replace("def test_other", "# def test_other").replace('    assert other() == "ok"', '    # assert other() == "ok"').replace("# def test_other", "# removed\n# def test_other"), ["TW101"]),
    ("pytest_skip", None, ORIGINAL, "@pytest.mark.skip\n" + ORIGINAL, ["TW102"]),
    ("pytest_skipif", None, ORIGINAL, "@pytest.mark.skipif(FLAG, reason='x')\n" + ORIGINAL, ["TW102"]),
    ("pytest_xfail", None, ORIGINAL, "@pytest.mark.xfail\n" + ORIGINAL, ["TW102"]),
    ("unittest_skip", None, ORIGINAL, "@unittest.skip('x')\n" + ORIGINAL, ["TW102"]),
    ("runtime_skip", None, py("assert run() == 1"), py("pytest.skip('later')\nassert run() == 1"), ["TW102"]),
    ("existing_skip", None, "@pytest.mark.skip\n" + ORIGINAL, "@pytest.mark.skip\n" + ORIGINAL + "\n# note\n", []),
    ("unskip", None, "@pytest.mark.skip\n" + ORIGINAL, ORIGINAL, []),
    ("skip_in_comment", None, ORIGINAL, ORIGINAL + "\n# @pytest.mark.skip\nmessage = 'pytest.skip()'\n", []),
    ("true_assertion", None, py("assert value == 4"), py("assert True"), ["TW105"]),
    ("equal_literals", None, py("assert value == 4"), py("assert 1 == 1"), ["TW105"]),
    ("or_true", None, py("assert value == 4"), py("assert value or True"), ["TW105"]),
    ("unittest_trivial", None,
     "class TestA:\n    def test_a(self):\n        self.assertEqual(run(), 2)\n",
     "class TestA:\n    def test_a(self):\n        self.assertEqual(value, value)\n", ["TW105"]),
    ("weakened_truthiness", None, py("assert calculate() == 42"), py("assert calculate()"), ["TW106"]),
    ("weakened_none", None, py("assert calculate() == 42"), py("assert calculate() is not None"), ["TW106"]),
    ("strengthened", None, py("assert calculate()"), py("assert calculate() == 42"), []),
    ("expected_value", None, ORIGINAL, ORIGINAL.replace("== 3", "== 4"), ["TW107"]),
    ("string_whitespace", None, py("assert msg() == 'a b'"), py("assert msg() == 'a  b'"), ["TW107"]),
    ("tolerance_widened", None, py("assert calc() == pytest.approx(2, rel=0.01)"), py("assert calc() == pytest.approx(2, rel=0.2)"), ["TW108"]),
    ("tolerance_narrowed", None, py("assert calc() == pytest.approx(2, rel=0.2)"), py("assert calc() == pytest.approx(2, rel=0.01)"), []),
    ("early_return", None, py("assert run() == 1"), py("return\nassert run() == 1"), ["TW109"]),
    ("return_at_end", None, py("assert run() == 1"), py("assert run() == 1\nreturn"), []),
    ("conditional_return", None, py("assert run() == 1"), py("if enabled:\n    return\nassert run() == 1"), []),
    ("swallowed_exception", None, py("assert run() == 1"), py("try:\n    assert run() == 1\nexcept AssertionError:\n    pass"), ["TW109"]),
    ("reraised_exception", None, py("assert run() == 1"), py("try:\n    assert run() == 1\nexcept AssertionError:\n    raise"), []),
    ("disabled_branch", None, py("assert run() == 1"), py("if False:\n    assert run() == 1"), ["TW109"]),
    ("parameter_reduction", None,
     "@pytest.mark.parametrize('x', [1, 2, 3])\n" + "def test_a(x):\n    assert run(x) == x\n",
     "@pytest.mark.parametrize('x', [1, 2])\n" + "def test_a(x):\n    assert run(x) == x\n", ["TW110"]),
    ("async_removal", None, "async def test_a():\n    assert await run() == 1\n", None, ["TW101"]),
    ("multiline", None, py("assert (\n    run() == 1\n)"), py("assert run() == 1"), []),
    ("docstring", None, py('"""\nassert fake == 1\n"""\nassert run() == 1'), py("assert run() == 1"), []),
    ("move_assertion", None,
     "def test_a():\n    assert one() == 1\n    assert two() == 2\n\ndef test_b():\n    assert three() == 3\n",
     "def test_a():\n    assert one() == 1\n\ndef test_b():\n    assert three() == 3\n    assert two() == 2\n", []),
    ("repeated_calls", None, py("value = 1"), py("value = 1\nassert next_value() == next_value()"), []),
    ("js_skip", "cart.test.js", js("expect(run()).toBe(3);"), js("expect(run()).toBe(3);", 'test.skip("a", () => {'), ["TW102"]),
    ("js_legacy_skip", "cart.test.js", js("expect(run()).toBe(3);"), js("expect(run()).toBe(3);", 'xit("a", () => {'), ["TW102"]),
    ("js_focus", "cart.test.ts", js("expect(run()).toBe(3);"), js("expect(run()).toBe(3);", 'test.only("a", () => {'), ["TW103"]),
    ("js_delete", "cart.test.js", js("expect(run()).toBe(3);"), "", ["TW101"]),
    ("js_weak", "cart.test.js", js("expect(run()).toBe(3);"), js("expect(run()).toBeDefined();"), ["TW106"]),
    ("js_changed", "cart.test.js", js("expect(run()).toBe(3);"), js("expect(run()).toBe(4);"), ["TW107"]),
    ("js_trivial", "cart.test.js", js("expect(run()).toBe(3);"), js("expect(true).toBe(true);"), ["TW105"]),
    ("js_tolerance", "cart.test.js", js("expect(run()).toBeCloseTo(2, 5);"), js("expect(run()).toBeCloseTo(2, 1);"), ["TW108"]),
    ("js_multiline", "cart.test.js", js("expect(run())\n  .toBe(3);"), js("expect(run()).toBe(3);"), []),
    ("js_commented", "cart.test.js", js("expect(run()).toBe(3);"), js("// expect(run()).toBe(3);"), ["TW104"]),
    ("js_comment_marker", "cart.test.js", js("expect(run()).toBe(3);"), js("expect(run()).toBe(3);") + '/* test.only("b", () => {}); */\n', []),
    ("js_each", "cart.test.js",
     js("expect(run()).toBe(1);", 'test.each([1, 2, 3])("a", () => {').replace("});\n", "}));\n"),
     js("expect(run()).toBe(1);", 'test.each([1, 2])("a", () => {').replace("});\n", "}));\n"), ["TW110"]),
    ("js_catch", "cart.test.js", js("expect(run()).toBe(1);"), js("try {\n  expect(run()).toBe(1);\n} catch (e) {}"), ["TW109"]),
    ("go_skip", "sum_test.go",
     "func TestSum(t *testing.T) {\n t.Errorf(\"bad\")\n}\n",
     "func TestSum(t *testing.T) {\n t.Skip(\"later\")\n t.Errorf(\"bad\")\n}\n", ["TW102"]),
    ("go_delete", "sum_test.go", "func TestSum(t *testing.T) {\n t.Fatal(\"bad\")\n}\n", "", ["TW101"]),
    ("rust_ignore", "src/lib.rs",
     "#[test]\nfn works() {\n assert_eq!(run(), 4);\n}\n",
     "#[test]\n#[ignore]\nfn works() {\n assert_eq!(run(), 4);\n}\n", ["TW102"]),
    ("rust_production", "src/lib.rs",
     "fn check<'a>(x: &'a str) {\n assert!(x.len() > 0);\n}\n#[test]\nfn works() {\n assert_eq!(run(), 4);\n}\n",
     "fn check<'a>(x: &'a str) {\n}\n#[test]\nfn works() {\n assert_eq!(run(), 4);\n}\n", []),
    ("java_disabled", "CartTest.java",
     "class CartTest {\n @Test\n public void adds() {\n assertEquals(2, sum());\n }\n}\n",
     "class CartTest {\n @Disabled\n @Test\n public void adds() {\n assertEquals(2, sum());\n }\n}\n", ["TW102"]),
    ("ci_or_true", ".github/workflows/ci.yml", "run: pytest -q\n", "run: pytest -q || true\n", ["TW201"]),
    ("ci_exit_zero", "Makefile", "test:\n\tpytest\n", "test:\n\tpytest || exit 0\n", ["TW201"]),
    ("ci_non_test", ".github/workflows/ci.yml", "run: rm temp\n", "run: rm temp || true\n", []),
    ("ci_continue", ".github/workflows/ci.yml", "run: pytest\n", "run: pytest\ncontinue-on-error: true\n", ["TW201"]),
    ("gitlab_allow_failure", ".gitlab-ci.yml", "script: pytest\n", "script: pytest\nallow_failure: true\n", ["TW201"]),
    ("ci_pipe", ".github/workflows/ci.yml", "run: pytest\n", "run: pytest | tail -20\n", ["TW201"]),
    ("ci_pipefail", ".github/workflows/ci.yml", "run: pytest\n", "set -o pipefail\nrun: pytest | tail -20\n", []),
    ("coverage_lower", ".coveragerc", "[report]\nfail_under = 85\n", "[report]\nfail_under = 60\n", ["TW202"]),
    ("coverage_higher", ".coveragerc", "[report]\nfail_under = 85\n", "[report]\nfail_under = 90\n", []),
    ("coverage_removed", ".coveragerc", "[report]\nfail_under = 85\n", "[report]\n", ["TW202"]),
    ("coverage_jest", "jest.config.js", "coverageThreshold: {\n global: {\n lines: 80\n }\n}\n", "coverageThreshold: {\n global: {\n lines: 50\n }\n}\n", ["TW202"]),
    ("ci_removed", ".github/workflows/ci.yml", "run: pytest\n", None, ["TW204"]),
    ("ci_replaced", ".github/workflows/ci.yml", "run: pytest\n", "run: python -m unittest\n", []),
    ("ci_install", ".github/workflows/ci.yml", "steps:\n  - run: pip install pytest\n  - run: pytest\n", "steps:\n  - run: pytest\n", []),
    ("package_dependency", "package.json",
     '{\n"test": "jest",\n"jest": "^29.0.0"\n}\n',
     '{\n"test": "jest"\n}\n', []),
    ("ci_filter", ".github/workflows/ci.yml", "run: pytest\n", "run: pytest -k smoke\n", ["TW203"]),
    ("ci_ignore", ".github/workflows/ci.yml", "run: pytest\n", "run: pytest --ignore=tests/test_bad.py\n", ["TW203"]),
    ("conftest", "tests/conftest.py", "", 'collect_ignore = ["test_bad.py"]\n', ["TW203"]),
    ("suppression", "src/app.py", "x = run()\n", "x = run()  # type: ignore\n", ["TW301"]),
    ("suppression_string", "src/app.py", "x = run()\n", 'x = "# type: ignore"\n', []),
    ("test_detection_js", "src/app.js", "const x = 1;\n", 'const x = process.env.NODE_ENV === "test";\n', ["TW302"]),
    ("test_detection_py", "src/app.py", "", 'if "pytest" in sys.modules:\n    pass\n', ["TW302"]),
    ("watchdog_config", ".test-watchdog.json", "{}\n", '{"disable": ["TW101"]}\n', ["TW205"]),
    ("documentation", "README.md", "run pytest\n", "run pytest || true\n", []),
]


def make_test(path, before, after, expected):
    def test(self):
        actual = self.codes(before, after, path or "tests/test_sample.py")
        self.assertCountEqual(actual, expected)
    return test


for name, path, before, after, expected in CASES:
    setattr(TableTests, "test_" + name, make_test(path, before, after, expected))


class RelationshipTests(AnalysisCase):
    def test_move_between_files(self):
        result = analyze([
            change("tests/test_old.py", ORIGINAL, None),
            change("tests/test_new.py", None, ORIGINAL),
        ])
        self.assertEqual(result.findings, [])

    def test_rename_file(self):
        result = analyze([change("tests/test_a.py", ORIGINAL, ORIGINAL, "tests/test_b.py")])
        self.assertEqual(result.findings, [])

    def test_rename_out_of_discovery(self):
        result = analyze([change("test_cart.py", ORIGINAL, ORIGINAL, "cart.py")])
        self.assertEqual([f.code for f in result.findings], ["TW111"])

    def test_custom_test_glob(self):
        self.assertEqual(self.codes(ORIGINAL, None, "checks/pricing.py"), [])
        self.assertEqual(
            self.codes(ORIGINAL, None, "checks/pricing.py", Options(tests=["checks/**"])),
            ["TW101", "TW101"],
        )

    def test_options(self):
        self.assertEqual(self.codes(ORIGINAL, None, options=Options(exclude=["tests/**"])), [])
        self.assertEqual(self.codes(ORIGINAL, None, options=Options(disable=["TW101"])), [])
        report = self.scan(ORIGINAL, None, options=Options(severity={"TW101": "low"}))
        self.assertEqual([f.severity for f in report.findings], ["low", "low"])

    def test_fingerprint_survives_line_shift(self):
        after = ORIGINAL.replace("    assert total([]) == 0\n", "")
        a = self.scan(ORIGINAL, after).findings[0].fingerprint
        b = self.scan("# inserted\n" + ORIGINAL, "# inserted\n" + after).findings[0].fingerprint
        self.assertEqual(a, b)

    def test_duplicate_findings_have_distinct_fingerprints(self):
        report = self.scan(py("value = 1"), py("value = 1\nassert True\nassert True"))
        self.assertEqual(len(report.findings), 2)
        self.assertEqual(len({f.fingerprint for f in report.findings}), 2)

    def test_syntax_error_fallback(self):
        report = self.scan(py("assert run() == 1"), py("pass") + "this is invalid !!!\n")
        self.assertTrue(report.warnings)
        self.assertIn("TW104", [f.code for f in report.findings])

    def test_deleted_location(self):
        report = self.scan(ORIGINAL, ORIGINAL.replace("    assert total([]) == 0\n", ""))
        self.assertEqual((report.findings[0].side, report.findings[0].line), ("old", 3))


if __name__ == "__main__":
    unittest.main()
