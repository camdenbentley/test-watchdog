import json
import unittest

from helpers import AnalysisCase, GitCase, change, make_patch
from test_watchdog import Options, WatchdogError, analyze, parse_diff
from test_watchdog.custom import CURRENT, parse_rules


def opts(*rules):
    return Options(assertions=list(rules))


def py(*body):
    return "def test_sample():\n" + "".join("    " + line + "\n" for line in body)


class CustomAssertionTests(AnalysisCase):
    def test_python_helper_removal(self):
        before = py("verify_order(order)", "assert order.id == 1")
        after = py("assert order.id == 1")
        self.assertNotIn("TW104", self.codes(before, after))
        o = opts({"framework": "pytest", "call": "verify_order"})
        self.assertIn("TW104", self.codes(before, after, options=o))

    def test_weakening_and_rule_precedence(self):
        o = opts(
            {"framework": "unittest", "call": "self.check_order"},
            {"framework": "unittest", "call": "self.check_*", "strength": "weak"},
        )
        before = "class OrderTests(TestCase):\n    def test_order(self):\n        self.check_order(order)\n"
        after = before.replace("self.check_order(order)", "self.check_exists(order)")
        self.assertIn("TW106", self.codes(before, after, options=o))

    def test_override_builtin_strength(self):
        o = opts({"framework": "python", "call": "assert_present", "strength": "weak"})
        before = py("assert response == expected")
        after = py("assert_present(response)")
        self.assertIn("TW106", self.codes(before, after, options=o))

    def test_trivial_helper(self):
        o = opts({"framework": "pytest", "call": "skip_check", "strength": "trivial"},
                 {"framework": "pytest", "call": "verify"})
        self.assertIn("TW105", self.codes(py("verify(result)"), py("skip_check(result)"), options=o))

    def test_python_tolerance(self):
        o = opts({"framework": "pytest", "call": "checks.close", "tolerances": ["max_diff"]})
        before = py("checks.close(actual, 2.0, max_diff=0.1)")
        self.assertEqual(self.codes(before, before.replace("0.1", "0.5"), options=o), ["TW108"])
        self.assertEqual(self.codes(before, before.replace("0.1", "0.01"), options=o), [])

    def test_framework_and_exact_name_scope(self):
        o = opts({"framework": "jest", "call": "verify"})
        before = py("verify(result)", "assert result.id == 1")
        after = py("assert result.id == 1")
        self.assertNotIn("TW104", self.codes(before, after, options=o))
        o = opts({"framework": "pytest", "call": "checks.verify"})
        before = py("other.verify(result)", "assert result.id == 1")
        self.assertNotIn("TW104", self.codes(before, after, options=o))

    def test_comments_and_strings_are_ignored(self):
        o = opts({"framework": "vitest", "call": "verifyUser"})
        before = "test('user', () => {\n  // verifyUser(user)\n  log('verifyUser(user)');\n});\n"
        after = "test('user', () => {\n});\n"
        self.assertNotIn("TW104", self.codes(before, after, "web/user.test.ts", o))

    def test_javascript_multiline_and_tolerance(self):
        o = opts({"framework": "jest", "call": "helpers.close", "tolerances": ["maxDiff"]})
        before = 'test("user", () => {\n  helpers.close(\n    actual, { maxDiff: 0.2 }\n  );\n  keep();\n});\n'
        after = before.replace("0.2", "0.8")
        path = "web/user.test.js"
        self.assertEqual(self.codes(before, after, path, o), ["TW108"])
        self.assertEqual(self.codes(before, before.replace("0.2", "0.1"), path, o), [])
        removed = 'test("user", () => {\n  keep();\n});\n'
        self.assertIn("TW104", self.codes(before, removed, path, o))

    def test_custom_jest_matcher(self):
        o = opts({"framework": "jest", "matcher": "toLookLikeUser", "strength": "weak"})
        before = 'test("user", () => { expect(user).toEqual(expected); });\n'
        after = 'test("user", () => { expect(user).toLookLikeUser(expected); });\n'
        self.assertEqual(self.codes(before, after, "user.test.ts", o), ["TW106"])

    def test_other_languages(self):
        cases = [
            ("go", "verify.Order", "order_test.go",
             "func TestOrder(t *testing.T) {\n\tverify.Order(t, order)\n\tkeep()\n}\n",
             "\tverify.Order(t, order)\n"),
            ("rust", "checks::ensure!", "tests/order.rs",
             "#[test]\nfn order() {\n    checks::ensure!(order);\n    keep();\n}\n",
             "    checks::ensure!(order);\n"),
            ("junit", "Checks.verify", "src/test/OrderTest.java",
             "class OrderTest {\n @Test\n public void testOrder() {\n  Checks.verify(order);\n  keep();\n }\n}\n",
             "  Checks.verify(order);\n"),
            ("dotnet", "Checks.Verify", "tests/OrderTests.cs",
             'class OrderTests {\n [Fact]\n public void Order() {\n  Checks.Verify(order);\n  keep();\n }\n}\n',
             "  Checks.Verify(order);\n"),
        ]
        for framework, call, path, before, removed in cases:
            with self.subTest(framework=framework):
                o = opts({"framework": framework, "call": call})
                self.assertIn("TW104", self.codes(before, before.replace(removed, ""), path, o))

    def test_path_scope_and_rename(self):
        o = opts({"framework": "pytest", "call": "verify", "paths": ["tests/orders/**"]})
        before = py("verify(result)", "assert result.id == 1")
        after = py("assert result.id == 1")
        self.assertIn("TW104", self.codes(before, after, "tests/orders/test_a.py", o))
        self.assertNotIn("TW104", self.codes(before, after, "tests/users/test_a.py", o))
        r = analyze([change("tests/orders/test_a.py", before, after, "tests/moved/test_a.py")], options=o)
        self.assertIn("TW104", [f.code for f in r.findings])

    def test_unreachable_custom_assertion(self):
        o = opts({"framework": "pytest", "call": "verify"})
        before = py("verify(result)")
        after = py("return", "verify(result)")
        self.assertIn("TW109", self.codes(before, after, options=o))

    def test_partial_patch(self):
        before = "def test_sample():\n" + "".join("    value_%d = %d\n" % (i, i) for i in range(12))
        before += "    verify(result)\n    keep()\n"
        after = before.replace("    verify(result)\n", "")
        changes, warnings = parse_diff(make_patch("tests/test_sample.py", before, after, context=1))
        r = analyze(changes, Options(assertions=[{"framework": "python", "call": "verify"}]), warnings)
        self.assertIn("TW104", [f.code for f in r.findings])

    def test_context_does_not_leak(self):
        o = opts({"framework": "pytest", "call": "verify"})
        before, after = py("verify(result)"), py("pass")
        self.assertIn("TW104", self.codes(before, after, options=o))
        self.assertEqual(CURRENT.get(), ())
        self.assertNotIn("TW104", self.codes(before, after))

    def test_invalid_rules(self):
        invalid = [
            {}, [1], [{"framework": "unknown", "call": "verify"}],
            [{"framework": "pytest"}], [{"framework": "pytest", "call": "a", "matcher": "b"}],
            [{"framework": "pytest", "call": "*"}],
            [{"framework": "pytest", "call": "verify("}],
            [{"framework": "pytest", "call": "verify", "strength": 2}],
            [{"framework": "pytest", "call": "verify", "paths": []}],
            [{"framework": "pytest", "call": "verify", "tolerances": ["bad-name"]}],
            [{"framework": "pytest", "matcher": "toBeUser"}],
            [{"framework": "jest", "matcher": "toBeUser", "typo": True}],
            [{"framework": [], "call": "verify"}],
        ]
        for data in invalid:
            with self.subTest(data=data), self.assertRaises(WatchdogError):
                parse_rules(data)


class CustomAssertionCLITests(GitCase):
    def test_config_file(self):
        self.write("tests/test_order.py", py("verify(order)", "assert order.id == 1"))
        self.commit()
        self.write("tests/test_order.py", py("assert order.id == 1"))
        self.assertNotIn("TW104", self.codes())
        self.write(".test-watchdog.json", json.dumps({
            "assertions": [{"framework": "pytest", "call": "verify"}]
        }))
        self.assertIn("TW104", self.codes("--disable", "TW205"))
        self.write(".test-watchdog.json", json.dumps({"assertions": [{"framework": "pytest"}]}))
        code, _, err = self.cli()
        self.assertEqual(code, 2)
        self.assertIn("assertions[0]", err)
