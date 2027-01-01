"""Compare changes and produce review findings."""

from __future__ import annotations

import difflib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Callable, Dict, List, Optional, Tuple

from .classify import is_ci, is_code, is_test
from .custom import CURRENT, select_rules
from .extract import (
    Assertion, Extracted, TestUnit, extract_generic, extract_python,
    normalized, parse_python,
)
from .lexer import views
from .model import (
    FileChange, Finding, Line, RULES, Report, fingerprint,
)
from .paths import glob_match


SKIP = re.compile(
    r"(?<![\w])(?:"
    r"(?:pytest\.)?mark\.(?:skip|skipif|xfail)\b"
    r"|pytest\.(?:skip|xfail|importorskip)\s*\("
    r"|unittest\.(?:skip|skipIf|skipUnless|expectedFailure)\b"
    r"|(?:self\.)?skipTest\s*\("
    r"|SkipTest\b"
    r"|(?:it|test|describe|context|suite)\.(?:skip|todo|fixme)\b"
    r"|(?:xit|xdescribe|xtest|xcontext)\s*\("
    r"|(?:t|tb|b)\.(?:Skip|Skipf|SkipNow)\s*\("
    r"|#\s*\[\s*ignore\b"
    r"|@(?:Disabled|Ignore)\b"
    r"|\[\s*Ignore\b"
    r")"
)
FOCUS = re.compile(
    r"(?<![\w.])(?:"
    r"(?:it|test|describe|context|suite)(?:\.\w+)*?\.only\b"
    r"|(?:fit|fdescribe|ftest)\s*\("
    r")"
)
SUPPRESS = re.compile(
    r"(?:#\s*(?:type:\s*ignore|noqa\b|pyright:\s*ignore|pylint:\s*disable|mypy:\s*ignore)"
    r"|eslint-disable(?:-next-line|-line)?"
    r"|@ts-(?:ignore|nocheck|expect-error)"
    r"|//\s*nolint\b"
    r"|pragma:\s*no\s*cover)"
)
TEST_DETECTION = re.compile(
    r"\bPYTEST_CURRENT_TEST\b|\bJEST_WORKER_ID\b"
    r"|NODE_ENV\s*(?:===|!==|==|!=)\s*['\"]test['\"]"
    r"|['\"]test['\"]\s*(?:===|!==|==|!=)\s*(?:process\.env\.)?NODE_ENV"
    r"|['\"]pytest['\"]\s+in\s+sys\.modules"
    r"|process\.env\.VITEST\b"
)

TEST_COMMAND = re.compile(
    r"(?i)(?:"
    r"\bpytest\b|\bpy\.test\b"
    r"|\bpython(?:\d+(?:\.\d+)?)?\s+-m\s+(?:unittest|pytest|nose2)\b"
    r"|\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test(?::[\w-]+)?\b"
    r"|\b(?:jest|vitest|mocha|rspec|phpunit|ctest|tox|nox)\b"
    r"|\bplaywright\s+test\b|\bcypress\s+run\b"
    r"|\bgo\s+test\b|\bcargo\s+(?:test|nextest)\b"
    r"|\b(?:mvn|mvnw|gradle|gradlew)\b[^\n]*\b(?:test|check|verify)\b"
    r"|\bdotnet\s+test\b|\bmake\s+(?:test|check)\b"
    r")"
)
IGNORE_FAILURE = re.compile(
    r"(?:\|\|\s*(?:true\b|exit\s+0\b|:(?=\s|$|[;\"']))"
    r"|;\s*(?:true|exit\s+0)\b)"
)
CI_IGNORE = re.compile(r"\b(?:continue-on-error|allow_failure)\s*:\s*true\b", re.I)
PIPE_TEST = re.compile(r"(?<!\|)\|(?!\|)\s*(?:tail|head|cat|tee|grep|sed|awk)\b")
COVERAGE = re.compile(
    r"""(?i)(?:fail[_-]under|cov-fail-under|minimum[_-]coverage|min[_-]coverage|coverage[_-]threshold)"""
    r"""["']?\s*(?:=|:|\s)\s*["']?(\d+(?:\.\d+)?)"""
)
COVERAGE_CHILD = re.compile(
    r"""(?i)["']?\b(lines|branches|functions|statements)\b["']?\s*[:=]\s*(\d+(?:\.\d+)?)"""
)


@dataclass
class Options:
    exclude: List[str] = field(default_factory=list)
    tests: List[str] = field(default_factory=list)
    disable: List[str] = field(default_factory=list)
    severity: Dict[str, str] = field(default_factory=dict)
    assertions: List[Any] = field(default_factory=list)


@dataclass
class Ref:
    file: int
    unit: TestUnit

    @property
    def short(self) -> str:
        return self.unit.short


@dataclass
class Marker:
    code: str
    key: str
    path: str
    line: int
    text: str
    scope: str = ""
    message: str = ""
    severity: str = ""


def ratio(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    # Bound work for very large generated tests.
    return difflib.SequenceMatcher(None, a[:4000], b[:4000], autojunk=False).ratio()


def source_line(change: FileChange, number: int, side: str) -> str:
    for line in (change.old if side == "old" else change.new):
        if line.number == number:
            return line.text.strip()
    return ""


def assertion_display(change: FileChange, assertion: Assertion, side: str) -> str:
    return source_line(change, assertion.line, side) or assertion.text


def is_complete_single_hunk(change: FileChange) -> bool:
    if change.complete:
        return True
    if len(change.hunks) != 1:
        return False
    old, new = change.hunks[0]
    return (not old or old[0].number == 1) and (not new or new[0].number == 1)


def tolerance_free(assertion: Assertion) -> str:
    text = assertion.key
    for key in sorted(set(assertion.tolerances) - {
        "rel", "abs", "delta", "rtol", "atol", "rel_tol", "abs_tol", "tolerance", "places", "precision"
    }):
        text = re.sub(
            r"keyword\(arg='" + re.escape(key) + r"',value=Constant\((?:[^()]*)\)\)",
            "", text,
        )
        text = re.sub(
            r"(?<![\w])" + re.escape(key) + "[" + chr(39) + chr(34) + r"]?\s*[:=]\s*[-+0-9.eE]+",
            "", text,
        )
    # Remove tolerance keyword arguments from AST dumps or generic source text.
    text = re.sub(
        r"keyword\(arg='(?:rel|abs|delta|rtol|atol|rel_tol|abs_tol|tolerance|places)',value=Constant\((?:[^()]*)\)\)",
        "", text,
    )
    text = re.sub(r"\b(?:rel|abs|delta|rtol|atol|rel_tol|abs_tol|tolerance|places)\s*[:=]\s*[-+0-9.eE]+", "", text)
    match = re.search(r"\.toBeCloseTo\((.*)\)", text)
    if match:
        from .extract import split_args
        args = split_args(match.group(1))
        if args:
            text = text[:match.start()] + ".toBeCloseTo(" + args[0] + ")"
    return re.sub(r"[,\s]+", ",", text)


class Analyzer:
    def __init__(self, options: Optional[Options] = None):
        self.options = options or Options()
        self.report = Report()

    def add(
        self, code: str, path: str, line: int, message: str,
        side: str = "new", scope: str = "", before: str = "", after: str = "",
        severity: str = "",
    ) -> None:
        self.report.findings.append(Finding(
            code=code,
            severity=self.options.severity.get(code, severity or RULES[code][0]),
            path=path,
            line=max(1, line),
            message=message,
            side=side,
            scope=scope,
            before=before[:1000],
            after=after[:1000],
        ))

    def extract(self, change: FileChange, side: str, view, fallback: bool = False) -> Extracted:
        if not self.options.assertions:
            return self._extract(change, side, view, fallback)
        rules = select_rules(self.options.assertions, change, side)
        token = CURRENT.set(rules)
        try:
            return self._extract(change, side, view, fallback)
        finally:
            CURRENT.reset(token)

    def _extract(self, change: FileChange, side: str, view, fallback: bool = False) -> Extracted:
        path = (change.old_path if side == "old" else change.new_path) or change.path
        source = change.old if side == "old" else change.new
        if not source:
            return Extracted()
        if PurePosixPath(path).suffix == ".py" and is_complete_single_hunk(change):
            text = "\n".join(line.text for line in source)
            tree = parse_python(text)
            if tree is not None and not fallback:
                return extract_python(tree, source)
            if change.complete and tree is None:
                self.report.warnings.append(
                    "Python syntax could not be parsed (%s version of %s); used line-based analysis."
                    % (side, path)
                )
        return extract_generic(source, view[0], view[1], path)

    def run(self, changes: List[FileChange], warnings: Optional[List[str]] = None, source: str = "") -> Report:
        self.report = Report(source=source, warnings=list(warnings or []))
        self.report.files_changed = len(changes)
        kept: List[FileChange] = []
        for ch in changes:
            excluded_old = ch.old_path is None or glob_match(ch.old_path, self.options.exclude)
            excluded_new = ch.new_path is None or glob_match(ch.new_path, self.options.exclude)
            if excluded_old and excluded_new:
                continue
            kept.append(ch)
        changes = kept
        self.changes = changes

        old_refs: List[Ref] = []
        new_refs: List[Ref] = []
        extracted: Dict[Tuple[int, str], Extracted] = {}
        markers_old: List[Marker] = []
        markers_new: List[Marker] = []

        for idx, ch in enumerate(changes):
            old_path = ch.old_path or ch.path
            new_path = ch.new_path or ch.path
            old_test = is_test(ch.old_path, self.options.tests, ch.old_text)
            new_test = is_test(ch.new_path, self.options.tests, ch.new_text)
            # Excluded side of a move should not be treated as active content.
            if ch.old_path and glob_match(ch.old_path, self.options.exclude):
                old_test = False
            if ch.new_path and glob_match(ch.new_path, self.options.exclude):
                new_test = False
            ci = is_ci(ch.old_path) or is_ci(ch.new_path)
            watchdog = any(
                PurePosixPath(p).name in (".test-watchdog.json", ".test-watchdog-baseline.json")
                for p in (ch.old_path, ch.new_path) if p
            )
            if old_test or new_test or ci or watchdog or is_code(ch.old_path) or is_code(ch.new_path):
                self.report.files_analyzed += 1
            else:
                continue

            old_view, new_view = views(ch)
            if watchdog:
                removed, added = ch.changed()
                if removed or added or ch.status != "M":
                    self.add(
                        "TW205", ch.path,
                        added[0].number if added else (removed[0].number if removed else 1),
                        "The test-watchdog configuration or baseline changed.",
                        side="new" if added or ch.new_path else "old",
                    )

            # Both sides must use the same representation if one Python version
            # cannot be parsed by the AST extractor.
            fallback = False
            if old_test and new_test and PurePosixPath(old_path).suffix == ".py" and PurePosixPath(new_path).suffix == ".py":
                if is_complete_single_hunk(ch) and ch.old and ch.new:
                    old_valid = parse_python(ch.old_text) is not None
                    new_valid = parse_python(ch.new_text) is not None
                    fallback = old_valid != new_valid

            if old_test:
                extracted[idx, "old"] = self.extract(ch, "old", old_view, fallback)
                old_refs.extend(Ref(idx, t) for t in extracted[idx, "old"].tests)
            if new_test:
                extracted[idx, "new"] = self.extract(ch, "new", new_view, fallback)
                new_refs.extend(Ref(idx, t) for t in extracted[idx, "new"].tests)

            if old_test and not new_test and ch.old_path and ch.new_path and is_code(ch.new_path):
                old_units = extracted.get((idx, "old"), Extracted()).tests
                if old_units:
                    self.add(
                        "TW111", ch.path, 1,
                        "Test file was renamed from %s to %s, which is not recognized as a test file."
                        % (old_path, new_path),
                        before=old_path, after=new_path,
                    )

            for side, view, active_test in (
                ("old", old_view, old_test),
                ("new", new_view, new_test),
            ):
                path = ch.old_path if side == "old" else ch.new_path
                if path is None:
                    continue
                if glob_match(path, self.options.exclude):
                    continue
                target = markers_old if side == "old" else markers_new
                units = extracted.get((idx, side), Extracted()).tests
                target.extend(self.markers(ch, side, path, view, active_test, is_ci(path), units))

            if ci:
                self.automation(ch, old_view, new_view)

        pairs, removed_refs, added_refs = self.match(old_refs, new_refs)

        for ref in removed_refs:
            ch = changes[ref.file]
            # Renaming a whole test file already produces TW111.
            if ch.old_path and ch.new_path and is_test(ch.old_path, self.options.tests, ch.old_text) and not is_test(ch.new_path, self.options.tests, ch.new_text):
                continue
            self.add(
                "TW101", ch.old_path or ch.path, ref.unit.line,
                "Test %s was removed." % ref.unit.name,
                side="old", scope=ref.unit.name, before=ref.unit.text,
            )

        # Assertions that disappeared from one location may have moved to another.
        pending: List[Tuple[str, FileChange, str, List[Assertion], List[Assertion], Optional[FileChange]]] = []

        for old_ref, new_ref in pairs:
            old_ch = changes[old_ref.file]
            new_ch = changes[new_ref.file]
            ou, nu = old_ref.unit, new_ref.unit
            scope = nu.name

            old_issues = Counter(i.text for i in ou.issues)
            for issue in nu.issues:
                if old_issues[issue.text]:
                    old_issues[issue.text] -= 1
                else:
                    self.add(
                        issue.code, new_ch.path, issue.line,
                        "%s (%s)" % (issue.message, scope),
                        scope=scope, after=source_line(new_ch, issue.line, "new"),
                    )
            for key, before_count in ou.params.items():
                if key in nu.params:
                    after_count = nu.params[key]
                else:
                    # Removing the decorator entirely removes all its cases.
                    after_count = 0
                if after_count < before_count:
                    if not new_ch.complete and key not in nu.params:
                        # A partial patch may simply omit the decorator.
                        continue
                    self.add(
                        "TW110", new_ch.path, nu.line,
                        "%s: parameterized cases for %s decreased from %d to %d."
                        % (scope, key, before_count, after_count),
                        scope=scope,
                        before=str(before_count), after=str(after_count),
                    )
            pending.append((scope, new_ch, "new", ou.assertions, nu.assertions, old_ch))

        for ref in added_refs:
            ch = changes[ref.file]
            pending.append((ref.unit.name, ch, "new", [], ref.unit.assertions, None))

        for idx, ch in enumerate(changes):
            old = extracted.get((idx, "old"))
            new = extracted.get((idx, "new"))
            if old is None and new is None:
                continue
            old_loose = old.loose if old else []
            new_loose = new.loose if new else []
            if old_loose or new_loose:
                pending.append(("<module>", ch, "new", old_loose, new_loose, ch))

        self.compare_assertions(pending)
        self.compare_markers(markers_old, markers_new)

        findings = [f for f in self.report.findings if f.code not in self.options.disable]
        findings.sort(key=lambda f: (f.path, f.line, f.code, f.message))
        seen: Counter = Counter()
        for f in findings:
            base = fingerprint(f)
            seen[base] += 1
            f.fingerprint = base if seen[base] == 1 else "%s-%d" % (base, seen[base])
        self.report.findings = findings
        self.report.warnings = list(dict.fromkeys(self.report.warnings))
        return self.report

    def match(self, old: List[Ref], new: List[Ref]):
        pairs: List[Tuple[Ref, Ref]] = []
        old_left = set(range(len(old)))
        new_left = set(range(len(new)))

        def take(i: int, j: int) -> None:
            pairs.append((old[i], new[j]))
            old_left.remove(i)
            new_left.remove(j)

        def exact(key_old: Callable, key_new: Callable) -> None:
            index: Dict[object, List[int]] = defaultdict(list)
            for j in sorted(new_left):
                k = key_new(new[j])
                if k is not None:
                    index[k].append(j)
            for i in sorted(old_left):
                k = key_old(old[i])
                if k is None:
                    continue
                bucket = index.get(k, [])
                while bucket and bucket[0] not in new_left:
                    bucket.pop(0)
                if bucket:
                    take(i, bucket.pop(0))

        exact(lambda r: (r.file, r.unit.name), lambda r: (r.file, r.unit.name))
        exact(
            lambda r: (r.short, r.unit.signature),
            lambda r: (r.short, r.unit.signature),
        )
        exact(
            lambda r: r.unit.signature if r.unit.signature.strip() and r.unit.assertions else None,
            lambda r: r.unit.signature if r.unit.signature.strip() and r.unit.assertions else None,
        )
        # Same name moved across files, even if its contents changed somewhat.
        candidates = []
        by_name: Dict[str, List[int]] = defaultdict(list)
        for j in sorted(new_left):
            by_name[new[j].short].append(j)
        for i in sorted(old_left):
            for j in by_name.get(old[i].short, []):
                candidates.append((0.0, i, j))
        for _, i, j in candidates:
            if i in old_left and j in new_left:
                take(i, j)

        # Renamed tests that were also edited.
        if old_left and new_left and len(old_left) * len(new_left) <= 2500:
            scored = []
            for i in sorted(old_left):
                for j in sorted(new_left):
                    a, b = old[i], new[j]
                    body = ratio(a.unit.signature, b.unit.signature)
                    names = ratio(a.short, b.short)
                    score = 0.75 * body + 0.25 * names
                    same = a.file == b.file
                    if (same and score >= 0.55 and body >= 0.35) or (not same and body >= 0.8):
                        scored.append((-score, 0 if same else 1, i, j))
            for _, _, i, j in sorted(scored):
                if i in old_left and j in new_left:
                    take(i, j)

        return (
            pairs,
            [old[i] for i in sorted(old_left)],
            [new[j] for j in sorted(new_left)],
        )

    def compare_assertions(self, groups) -> None:
        remainders = []
        for scope, ch, _, old_assertions, new_assertions, old_ch in groups:
            old_ch = old_ch or ch
            available: Dict[str, List[int]] = defaultdict(list)
            for j, a in enumerate(new_assertions):
                available[a.key].append(j)
            used_new = set()
            old_left: List[Assertion] = []
            for a in old_assertions:
                bucket = available.get(a.key)
                if bucket:
                    used_new.add(bucket.pop(0))
                else:
                    old_left.append(a)
            new_left = [a for j, a in enumerate(new_assertions) if j not in used_new]

            matched_old = set()
            matched_new = set()
            scored = []
            for i, a in enumerate(old_left):
                for j, b in enumerate(new_left):
                    if len(old_left) * len(new_left) > 2500:
                        if i != j:
                            continue
                    same_shape = bool(a.shape and a.shape == b.shape)
                    similarity = 1.0 if same_shape else ratio(
                        assertion_display(old_ch, a, "old"),
                        assertion_display(ch, b, "new"),
                    )
                    scored.append((-(2.0 if same_shape else similarity), abs(i - j), i, j))
                if len(old_left) * len(new_left) > 2500:
                    continue

            for neg, _, i, j in sorted(scored):
                if i in matched_old or j in matched_new:
                    continue
                a, b = old_left[i], new_left[j]
                similarity = -neg
                # If counts are equal, positional replacement is still meaningful.
                positional = len(old_left) == len(new_left)
                if similarity < 0.35 and not positional and b.strength >= a.strength:
                    continue
                matched_old.add(i)
                matched_new.add(j)
                before = assertion_display(old_ch, a, "old")
                after = assertion_display(ch, b, "new")
                if b.strength == 0 and a.strength != 0:
                    self.add(
                        "TW105", ch.path, b.line,
                        "%s: assertion was replaced with a trivially true assertion." % scope,
                        scope=scope, before=before, after=after,
                    )
                elif b.strength < a.strength and b.strength > 0:
                    self.add(
                        "TW106", ch.path, b.line,
                        "%s: assertion now checks a weaker condition." % scope,
                        scope=scope, before=before, after=after,
                    )
                else:
                    widened = []
                    for key, value in a.tolerances.items():
                        if key in b.tolerances and b.tolerances[key] > value:
                            widened.append(key)
                    if widened:
                        self.add(
                            "TW108", ch.path, b.line,
                            "%s: allowed tolerance increased (%s)." % (scope, ", ".join(sorted(widened))),
                            scope=scope, before=before, after=after,
                        )
                    elif a.tolerances and a.tolerances != b.tolerances and a.shape == b.shape:
                        # A narrowed tolerance is not a changed expected value.
                        narrowed = set(a.tolerances) == set(b.tolerances) and all(
                            b.tolerances[k] <= v for k, v in a.tolerances.items()
                        )
                        if not narrowed or tolerance_free(a) != tolerance_free(b):
                            self.add(
                                "TW107", ch.path, b.line,
                                "%s: literal value in assertion changed." % scope,
                                scope=scope, before=before, after=after,
                            )
                    elif a.shape and a.shape == b.shape:
                        self.add(
                            "TW107", ch.path, b.line,
                            "%s: literal value in assertion changed." % scope,
                            scope=scope, before=before, after=after,
                        )

            unmatched_old = [a for i, a in enumerate(old_left) if i not in matched_old]
            unmatched_new = [b for j, b in enumerate(new_left) if j not in matched_new]
            for b in unmatched_new:
                if b.strength == 0:
                    self.add(
                        "TW105", ch.path, b.line,
                        "%s: trivially true assertion was added." % scope,
                        scope=scope, after=assertion_display(ch, b, "new"),
                    )
            deficit = max(0, len(old_assertions) - len(new_assertions))
            remainders.append({
                "scope": scope, "ch": ch, "old_ch": old_ch,
                "unmatched_old": unmatched_old,
                "unmatched_new": unmatched_new,
                "deficit": deficit,
                "old_count": len(old_assertions),
                "new_count": len(new_assertions),
            })

        # Account for exact assertions moved between tests or files.
        pool: Counter = Counter()
        for group in remainders:
            surplus = max(0, group["new_count"] - group["old_count"])
            for b in group["unmatched_new"]:
                if surplus <= 0:
                    break
                if b.strength > 0:
                    pool[b.key] += 1
                    surplus -= 1

        for group in remainders:
            deficit = group["deficit"]
            if not deficit:
                continue
            missing = []
            for a in group["unmatched_old"]:
                if pool[a.key] > 0:
                    pool[a.key] -= 1
                    deficit -= 1
                else:
                    missing.append(a)
            if deficit <= 0:
                continue
            ch, old_ch = group["ch"], group["old_ch"]
            anchors = missing or group["unmatched_old"]
            line = anchors[0].line if anchors else 1
            path = (old_ch.old_path or old_ch.path)
            evidence = "; ".join(assertion_display(old_ch, a, "old") for a in anchors[:3])
            self.add(
                "TW104", path, line,
                "%s: assertion count decreased from %d to %d."
                % (group["scope"], group["old_count"], group["new_count"]),
                side="old", scope=group["scope"], before=evidence,
            )

    def markers(self, ch, side, path, view, active_test, ci, units) -> List[Marker]:
        code, masked, comments = view
        source = ch.old if side == "old" else ch.new
        result: List[Marker] = []

        def scope_at(number: int) -> str:
            for unit in units:
                if unit.start <= number <= unit.end:
                    return unit.name
            return ""

        def add(rule: str, line: Line, key: str, message: str, severity: str = "") -> None:
            actual = source_line(ch, line.number, side)
            scope = scope_at(line.number)
            result.append(Marker(
                rule, key, path, line.number, actual,
                scope=scope,
                message=message + ((" (%s)" % scope) if scope else ""),
                severity=severity,
            ))

        pipefail = any("pipefail" in l.text for l in code)
        for idx, line in enumerate(masked):
            if active_test:
                marker_text = line.text
                # Rust's ignore attribute is not a comment, but the lexer treats
                # hashes specially only for hash-comment languages.
                for m in SKIP.finditer(marker_text):
                    add("TW102", line, "skip:" + re.sub(r"\s+", "", m.group(0)), "Test skip or expected-failure marker was added.")
                for m in FOCUS.finditer(marker_text):
                    add("TW103", line, "focus:" + m.group(0).strip(), "Focused test marker prevents other tests from running.")
            if is_code(path) or ci:
                for m in SUPPRESS.finditer(comments[idx].text):
                    add("TW301", line, "suppress:" + m.group(0), "Static analysis suppression was added.")
            if is_code(path) and not active_test and not ci:
                for m in TEST_DETECTION.finditer(code[idx].text):
                    # Ignore text that occurs entirely within a string literal.
                    first = m.start()
                    if not line.text[first:first + 1].strip() and code[idx].text[first:first + 1] not in ("'", '"'):
                        continue
                    add("TW302", line, "detect:" + normalized(m.group(0)), "Production code checks whether it is running under a test.")
            if ci:
                text = code[idx].text
                if TEST_COMMAND.search(text):
                    if IGNORE_FAILURE.search(text):
                        add("TW201", line, "ignore-test-failure", "Test command now ignores a failing exit status.")
                    elif PIPE_TEST.search(text) and not pipefail:
                        add("TW201", line, "pipe-test-output", "Test command pipes output without pipefail, which can hide a failing exit status.", severity="medium")
                    if re.search(r"(?:^|\s)-k\s+\S+|(?:^|\s)--deselect(?:=|\s)", text):
                        filters = re.findall(r"(?:^|\s)(-k\s+\S+|--deselect(?:=|\s+)\S+)", text)
                        for item in filters:
                            add("TW203", line, "filter:" + normalized(item), "Test command selects or excludes a subset of tests: " + item.strip())
                for m in CI_IGNORE.finditer(text):
                    add("TW201", line, "ci-ignore:" + m.group(0).split(":")[0].strip().lower(), "CI configuration now allows a step or job to fail.")
                restriction = re.compile(
                    r"--ignore(?:-glob)?(?:=|\s+)[^\s\"']+"
                    r"|--pass-with-no-tests\b"
                    r"|\bpassWithNoTests[\"']?\s*[:=]\s*(?:true|True)\b"
                    r"|\bcollect_ignore(?:_glob)?\b"
                    r"|\btestPathIgnorePatterns\b|\btestIgnore\b"
                    r"|--skip-tests\b|-DskipTests\b|-Dmaven\.test\.skip\b"
                )
                if PurePosixPath(path).name == "conftest.py" or ci:
                    for m in restriction.finditer(text):
                        add("TW203", line, "restrict:" + normalized(m.group(0)), "Test runner restriction or allowance was added: " + m.group(0).strip())
        # conftest.py can exclude tests even though it is not a CI file.
        if active_test and PurePosixPath(path).name == "conftest.py":
            for line in masked:
                if re.search(r"\bcollect_ignore(?:_glob)?\b", line.text):
                    add("TW203", line, "restrict:collect_ignore", "pytest configuration excludes paths from test collection.")
        return result

    def compare_markers(self, old: List[Marker], new: List[Marker]) -> None:
        remaining_old = list(old)
        remaining_new: List[Marker] = []

        # Prefer cancellation within the same file, then allow moves across files.
        old_by_file: Dict[Tuple[str, str, str], List[Marker]] = defaultdict(list)
        for m in remaining_old:
            old_by_file[(m.code, m.key, m.path)].append(m)

        rename_map = {
            ch.new_path: ch.old_path
            for ch in self.changes if ch.old_path and ch.new_path
        }
        used = set()
        for m in new:
            path = rename_map.get(m.path, m.path)
            bucket = old_by_file.get((m.code, m.key, path), [])
            found = False
            while bucket:
                previous = bucket.pop(0)
                if id(previous) not in used:
                    used.add(id(previous))
                    found = True
                    break
            if not found:
                remaining_new.append(m)

        leftover: Dict[Tuple[str, str], List[Marker]] = defaultdict(list)
        for m in old:
            if id(m) not in used:
                leftover[(m.code, m.key)].append(m)

        for m in remaining_new:
            bucket = leftover.get((m.code, m.key), [])
            if bucket:
                bucket.pop(0)
                continue
            self.add(
                m.code, m.path, m.line, m.message,
                scope=m.scope, after=m.text, severity=m.severity,
            )

    def coverage(self, ch: FileChange, view, text: str) -> Dict[str, List[Tuple[float, Line]]]:
        result: Dict[str, List[Tuple[float, Line]]] = defaultdict(list)
        has_threshold = "coverageThreshold" in text or "coverage_thresholds" in text
        for line in view[0]:
            for m in COVERAGE.finditer(line.text):
                key_text = m.group(0)
                key_match = re.match(r"[A-Za-z_-]+", key_text)
                key = key_match.group(0).lower().replace("-", "_") if key_match else "coverage"
                if key == "cov_fail_under":
                    key = "fail_under"
                result[key].append((float(m.group(1)), line))
            if has_threshold:
                for m in COVERAGE_CHILD.finditer(line.text):
                    result[m.group(1).lower()].append((float(m.group(2)), line))
        return result

    def automation(self, ch: FileChange, old_view, new_view) -> None:
        old_cov = self.coverage(ch, old_view, ch.old_text)
        new_cov = self.coverage(ch, new_view, ch.new_text)
        for key, previous in old_cov.items():
            current = new_cov.get(key, [])
            old_sorted = sorted(previous, key=lambda x: x[1].number)
            new_sorted = sorted(current, key=lambda x: x[1].number)
            for i, (value, line) in enumerate(old_sorted):
                if i < len(new_sorted):
                    new_value, new_line = new_sorted[i]
                    if new_value < value:
                        self.add(
                            "TW202", ch.path, new_line.number,
                            "Coverage threshold %s decreased from %g to %g." % (key, value, new_value),
                            scope=key, before=source_line(ch, line.number, "old"),
                            after=source_line(ch, new_line.number, "new"),
                        )
                else:
                    self.add(
                        "TW202", ch.old_path or ch.path, line.number,
                        "Coverage threshold %s (%g) was removed." % (key, value),
                        side="old", scope=key, before=source_line(ch, line.number, "old"),
                    )

        path = ch.old_path or ch.path
        name = PurePosixPath(path).name
        tracked_automation = (
            ".github/workflows/" in path
            or name in (
                ".gitlab-ci.yml", "Jenkinsfile", "azure-pipelines.yml", ".travis.yml",
                "bitbucket-pipelines.yml", "package.json", "Makefile", "makefile",
                "GNUmakefile", "tox.ini",
            )
            or ".circleci/" in path or ".buildkite/" in path
        )
        if not tracked_automation:
            return

        def commands(view) -> List[Line]:
            found = []
            for line in view[0]:
                text = line.text
                if not TEST_COMMAND.search(text):
                    continue
                # YAML step names describe commands but do not execute them.
                if re.match(r"\s*-?\s*name\s*:", text):
                    continue
                if name == "package.json":
                    if not re.match(r"\s*[\"'][^\"']+[\"']\s*:", text):
                        continue
                    if re.search(r"[\"'](?:devDependencies|dependencies)[\"']", text):
                        continue
                    # Dependency declarations such as "jest": "^29" are not commands.
                    m = re.match(r"\s*[\"']([^\"']+)[\"']\s*:\s*[\"']([^\"']*)", text)
                    if not m or re.fullmatch(r"[~^<>=*\d.xXvV\s-]+", m.group(2)):
                        continue
                stripped = text.strip()
                if re.search(r"\b(?:pip|pip3|npm|yarn|pnpm)\s+(?:install|add)\b", stripped):
                    remaining = re.sub(r"\b(?:pip|pip3|npm|yarn|pnpm)\s+(?:install|add)\b[^;&]*", "", stripped)
                    if not TEST_COMMAND.search(remaining):
                        continue
                found.append(line)
            return found

        before = commands(old_view)
        after = commands(new_view)
        if len(after) < len(before):
            after_text = Counter(l.text.strip() for l in after)
            missing = []
            for line in before:
                if after_text[line.text.strip()]:
                    after_text[line.text.strip()] -= 1
                else:
                    missing.append(line)
            count = len(before) - len(after)
            for line in missing[:count]:
                self.add(
                    "TW204", path, line.number,
                    "Automated test command was removed (%d before, %d after)." % (len(before), len(after)),
                    side="old", before=source_line(ch, line.number, "old") or line.text.strip(),
                )


def analyze(changes: List[FileChange], options: Optional[Options] = None, warnings: Optional[List[str]] = None, source: str = "") -> Report:
    try:
        return Analyzer(options).run(changes, warnings, source)
    except RecursionError:
        from .model import WatchdogError
        raise WatchdogError("Source structure is too deeply nested to analyze.")
