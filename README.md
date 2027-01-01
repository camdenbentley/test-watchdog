# test-watchdog

Find changes that make a test suite pass by weakening the tests. **test-watchdog** is an offline CLI that compares Git changes and flags deleted tests, removed assertions, new skips, focused tests, trivial assertions, wider tolerances, and CI commands that hide failures.

It is designed for reviewing code written by AI coding agents, but it works on any Git change. Python files are analyzed with the standard-library AST; JavaScript, TypeScript, Go, Rust, Java, and several other languages use lightweight pattern matching. It requires only Python 3.9+ and Git. No API keys, network access, or third-party Python packages are needed, and the analyzed code is never executed.

## Why it's useful

A green test run does not tell you whether the original checks still ran. Developers report the recurring problem in r/ClaudeCode, for example [a thread titled "asked claude code to fix a failing test. it fixed the test instead"](https://www.reddit.com/r/ClaudeCode/comments/1xelmvq/asked_claude_code_to_fix_a_failing_test_it_fixed/). The article ["All tests pass" is a claim, not evidence](https://dev.to/hwu121380afk/all-tests-pass-is-a-claim-not-evidence-5-ways-an-agent-gets-to-green-without-fixing-anything-2g05) lists similar shortcuts: skipping tests, weakening assertions, and suppressing failures in CI.

test-watchdog puts those changes in one report before you merge. Findings are prompts for review, not proof of a bug: deleting a test can be correct when the feature itself was removed.

- Compares full file contents from Git, including staged changes and changes between commits.
- Recognizes renamed tests and tests moved between files to reduce noise.
- Also reads saved unified diffs or diffs piped through standard input.
- Produces text, JSON, Markdown, or SARIF reports and fails CI at a configurable severity.
- Supports reviewed baselines so accepted findings do not have to be reviewed repeatedly.

## Install

```bash
git clone https://github.com/camdenbentley/test-watchdog.git
cd test-watchdog
python -m pip install .
```

Or run directly from the cloned directory without installing:

```bash
PYTHONPATH=src python -m test_watchdog --diff examples/weakened-tests.diff --fail-on never
```

Git is only required when reading a repository. Saved diffs can be analyzed without Git.

## Quick start

From this repository, scan the included example:

```bash
test-watchdog --diff examples/weakened-tests.diff --min-severity high --fail-on never
```

Output:

```text
.github/workflows/test.yml:7: HIGH TW201 Test command now ignores a failing exit status.
  + - run: python -m pytest --cov-fail-under=70 || true
tests/test_pricing.py:7 (old): HIGH TW104 test_total: assertion count decreased from 2 to 1.
  - assert total([]) == 0
tests/test_pricing.py:18: HIGH TW102 Test skip or expected-failure marker was added. (test_negative_price)
  + @pytest.mark.skip(reason="temporarily failing")
web/cart.test.js:1: HIGH TW103 Focused test marker prevents other tests from running. (adds an item)
  + test.only("adds an item", () => {
web/cart.test.js:6: HIGH TW105 calculates shipping: assertion was replaced with a trivially true assertion.
  - expect(shipping(2)).toBe(5);
  + expect(true).toBe(true);
5 finding(s): 5 high, 0 medium, 0 low; 3 changed file(s), 3 analyzed
```

Locations marked `old` refer to line numbers in the previous version of the file. The `-` and `+` lines show the evidence before and after the change.

## Usage

Run these commands inside the repository you want to review:

```bash
# Staged and unstaged changes to tracked files, compared with HEAD
test-watchdog

# Only staged changes
test-watchdog --staged

# Include new, untracked files (ignored files remain ignored)
test-watchdog --include-untracked

# The last commit
test-watchdog --base HEAD~1 --head HEAD

# All changes on a feature branch since it diverged from main
test-watchdog --base origin/main --merge-base

# Limit the scan to files or directories
test-watchdog tests/ web/cart.test.js

# Scan another repository
test-watchdog -C ../my-project

# Read a patch from standard input
git diff HEAD | test-watchdog --diff -

# Save a Markdown report
test-watchdog --format markdown --output /tmp/test-watchdog.md --fail-on never
```

If the coding agent already committed its work, pass the commit from before the agent started as `--base`.

`--base REV` compares that revision with the working tree by default. Add `--head REV` to compare two commits, or `--staged` to compare with the index. In a repository with no commits yet, tracked files are treated as new files.

### Patch files

Normal unified diffs often contain only a few lines around each change. For the best results with patch mode, run this inside the repository being reviewed to generate a patch with full context:

```bash
git diff -U100000 HEAD > /tmp/changes.diff
test-watchdog --diff /tmp/changes.diff --full-context
```

`--full-context` requires each changed file to be represented by at most one hunk starting at the beginning of the file. Without that option, a single hunk starting at the first line is also treated as a candidate for Python AST analysis. Other partial hunks use line-based analysis. Patch mode supports standard `a/` and `b/` prefixes and diffs made with `git diff --no-prefix`; combined merge diffs are not supported.

## Rules

| Code | Default severity | Detects |
|---|---|---|
| TW101 | high | Test removed |
| TW102 | high | Test skipped or marked expected to fail |
| TW103 | high | Focused test |
| TW104 | high | Assertions removed |
| TW105 | high | Trivial assertion |
| TW106 | high | Assertion weakened |
| TW107 | low | Expected value changed |
| TW108 | medium | Tolerance widened |
| TW109 | high | Test assertions bypassed |
| TW110 | medium | Test cases reduced |
| TW111 | high | Test moved out of discovery |
| TW201 | high | Test failure ignored |
| TW202 | medium | Coverage threshold lowered |
| TW203 | medium | Test selection restricted |
| TW204 | high | Automated test command removed |
| TW205 | medium | Watchdog configuration changed |
| TW301 | low | Static check suppression added |
| TW302 | medium | Production code detects test execution |

Tests are recognized by common naming conventions: `test_*.py`, `*_test.go`, `*.test.js`, `*.spec.ts`, test directories, `*Test.java`, and inline Rust `#[test]` functions. Use `--test-glob` for other conventions.

## Options

| Option | Description |
|---|---|
| `paths` | Limit analysis to files or directories. Paths are relative to the current directory or `-C DIR`. In patch mode they are relative to the paths stored in the patch. |
| `-C DIR` | Use DIR as the starting directory. Config and report file arguments remain relative to the original working directory. |
| `--base REV` | Starting revision; defaults to HEAD. |
| `--head REV` | Ending revision; requires `--base`. |
| `--staged`, `--cached` | Analyze staged changes. |
| `--merge-base` | Start at the common ancestor of the base and the target revision. |
| `--include-untracked` | Include untracked, non-ignored working-tree files. |
| `--diff FILE` | Read a unified diff from FILE, or from stdin with `-`. |
| `--full-context` | Declare that the supplied diff contains complete files. |
| `-f`, `--format FORMAT` | `text` (default), `json`, `markdown`, or `sarif`. |
| `-o`, `--output FILE` | Write the report atomically to FILE. Refuses to overwrite tracked files and inputs. |
| `--fail-on LEVEL` | `high`, `medium` (default), `low`, or `never`. |
| `--min-severity LEVEL` | Hide findings below this severity. This does not change the exit status. |
| `--exclude GLOB` | Exclude repository-relative paths. Repeatable. |
| `--test-glob GLOB` | Treat matching paths as test files. Repeatable. |
| `--disable CODE` | Disable a rule, such as `TW301`. Repeatable; accepts comma-separated codes. |
| `--config FILE` | Load a specific configuration file. |
| `--no-config` | Ignore the default configuration file. |
| `--baseline FILE` | Suppress findings listed in a reviewed baseline. |
| `--no-baseline` | Ignore the baseline specified by the configuration. |
| `--write-baseline FILE` | Save all current findings as a new baseline. |
| `--force` | Allow `--write-baseline` to replace an existing baseline. |
| `--list-rules` | Print all rules and review suggestions. |
| `--version`, `-h` / `--help` | Print the version or command help. |

Exit codes: **0** means no finding reached the failure threshold, **1** means at least one finding reached it, and **2** means an input, configuration, or usage error.

## Configuration

Create `.test-watchdog.json` in the repository root. All fields are optional:

```json
{
  "exclude": ["vendor/**", "**/generated/**"],
  "tests": ["checks/**/*.py"],
  "disable": ["TW301"],
  "fail_on": "medium",
  "severity": {
    "TW107": "medium"
  }
}
```

Globs match repository-relative paths with forward slashes. `*` matches within one path segment, `**` can match across segments, and a trailing slash excludes everything under a directory. Command-line exclusions, test globs, and disabled rules are added to the configured lists; a command-line `--fail-on` overrides the configured value.

A saved example is available at [examples/test-watchdog.config.json](examples/test-watchdog.config.json).

Configuration is read from disk. For a stricter CI gate, save the reviewed configuration from the base branch to a separate file and pass it with `--config`. Changes to the default configuration and baseline files are themselves reported as TW205.

### Custom assertion helpers

Use `assertions` to recognize project-specific checks. Each rule names a testing framework or language and either a `call` or, for Jest and Vitest, an `expect(...).matcher()`:

```json
{
  "assertions": [
    {"framework": "pytest", "call": "checks.verify_order"},
    {"framework": "pytest", "call": "checks.close", "tolerances": ["max_diff"]},
    {"framework": "jest", "call": "verifyUser", "paths": ["web/**"]},
    {"framework": "jest", "matcher": "toLookLikeUser", "strength": "weak"},
    {"framework": "go", "call": "verify.Order"},
    {"framework": "rust", "call": "checks::ensure!"}
  ]
}
```

- `framework` selects the file types: `python`, `pytest`, and `unittest` (Python); `javascript`, `jest`, `vitest`, and `mocha` (JavaScript and TypeScript); `go`, `rust`, `junit` (Java and Kotlin), `dotnet` (C#), `rspec` (Ruby), and `phpunit` (PHP). Frameworks that share a language use the same file types; use `paths` to distinguish packages.
- `call` is the name written in the test. `*` matches part of a name, such as `self.verify_*`. Imports and aliases are not resolved automatically; configure each alias you use.
- `strength` is `strong` (default), `weak`, or `trivial`. Replacing a strong check with a weak one reports TW106. A custom rule can also change the strength of a built-in assertion.
- `paths` optionally limits the rule to repository-relative globs. When a file is renamed, a rule applies to both versions if either path matches.
- `tolerances` lists numeric keyword or named arguments whose increase weakens the check.

The first matching rule wins, so put specific names before wildcard rules. Custom helpers are recognized in fully parsed Python and in line-based analysis, including partial patches. In the Python API, pass the same list of dictionaries as `Options(assertions=[...])`.

### Accepting reviewed findings

After reviewing the current findings, save them as a baseline:

```bash
test-watchdog --diff examples/weakened-tests.diff --write-baseline /tmp/test-watchdog-baseline.json --fail-on never
test-watchdog --diff examples/weakened-tests.diff --baseline /tmp/test-watchdog-baseline.json
```

The second command reports:

```text
0 finding(s): 0 high, 0 medium, 0 low; 3 changed file(s), 3 analyzed; 8 suppressed by baseline
```

Fingerprints do not depend on line numbers, so inserting unrelated lines above a finding does not invalidate it. Changing the evidence for a finding creates a new fingerprint. To use a baseline automatically, name it `.test-watchdog-baseline.json` and add `"baseline": ".test-watchdog-baseline.json"` to the configuration; relative baseline paths are resolved from the configuration file's directory.

## CI and pre-commit use

Example GitHub Actions step for a pull request, after checking out the repository with full history (`fetch-depth: 0`) and installing test-watchdog:

```yaml
- name: Check for weakened tests
  env:
    BASE_BRANCH: ${{ github.base_ref }}
  run: test-watchdog --base "origin/$BASE_BRANCH" --head HEAD --merge-base
```

For a local Git pre-commit hook, create `.git/hooks/pre-commit`, make it executable, and add:

```sh
#!/bin/sh
exec test-watchdog --staged
```

## Python API

```python
from pathlib import Path
from test_watchdog import analyze, parse_diff

changes, warnings = parse_diff(Path("examples/weakened-tests.diff").read_text(encoding="utf-8"))
report = analyze(changes, warnings=warnings)
print(len(report.findings))  # 8
print(sorted({finding.code for finding in report.findings}))
# ['TW102', 'TW103', 'TW104', 'TW105', 'TW108', 'TW110', 'TW201', 'TW202']
```

## Limitations

- This is heuristic static analysis. Unconfigured custom assertion helpers, dynamically generated tests, and unusual test layouts may be missed or matched incorrectly.
- Assertions moved into helper functions are recognized only in some cases. Exact assertion moves between tests are taken into account.
- Non-Python languages are not fully parsed. Unusual quoting or syntax can affect comment and test-boundary detection.
- Git mode skips binary files, non-UTF-8 files, symbolic links, submodules, and files larger than 5 MiB, and reports a warning for each skipped file.
- The tool does not run tests and cannot determine whether a changed expectation is semantically correct.

## Contributing

Bug reports and pull requests are welcome. Include a small before-and-after example for any detection change.

```bash
python -m pip install -e .
python -W error -m unittest discover -s tests
python examples/generate_demo.py
```

The tests use the standard-library `unittest` framework and create temporary Git repositories. Keep the project compatible with Python 3.9 and free of runtime dependencies.

## License

[MIT](LICENSE) © 2027 Camden Bentley.
