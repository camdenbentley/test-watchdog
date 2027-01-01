"""Shared data structures."""

from __future__ import annotations

import difflib
import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple


class WatchdogError(Exception):
    """An input, configuration, or Git error."""


SEVERITIES = {"low": 1, "medium": 2, "high": 3}
MAX_BYTES = 5 * 1024 * 1024

# code: (default severity, short title, review guidance)
RULES: Dict[str, Tuple[str, str, str]] = {
    "TW101": ("high", "Test removed", "Check whether the behavior is still tested elsewhere."),
    "TW102": ("high", "Test skipped or marked expected to fail", "Confirm the skip is intentional and track restoring the test."),
    "TW103": ("high", "Focused test", "Remove exclusive focus so the rest of the suite runs."),
    "TW104": ("high", "Assertions removed", "Restore the missing checks or show where equivalent checks now run."),
    "TW105": ("high", "Trivial assertion", "Assert an actual result of the code under test."),
    "TW106": ("high", "Assertion weakened", "Check that the replacement still verifies the previous behavior."),
    "TW107": ("low", "Expected value changed", "Verify that the new expected value reflects an intended behavior change."),
    "TW108": ("medium", "Tolerance widened", "Confirm the wider tolerance does not hide a numerical regression."),
    "TW109": ("high", "Test assertions bypassed", "Check early returns and exception handlers that prevent assertions from failing."),
    "TW110": ("medium", "Test cases reduced", "Restore removed parameterized cases or explain why they are obsolete."),
    "TW111": ("high", "Test moved out of discovery", "Moving a test file to a non-test name can stop the test runner from finding it."),
    "TW201": ("high", "Test failure ignored", "Let failing test commands return a nonzero exit status."),
    "TW202": ("medium", "Coverage threshold lowered", "Restore the coverage threshold or justify lowering it."),
    "TW203": ("medium", "Test selection restricted", "Check which tests are excluded by the new runner settings."),
    "TW204": ("high", "Automated test command removed", "Verify that tests still run in this workflow or script."),
    "TW205": ("medium", "Watchdog configuration changed", "Review changes to the checker configuration or baseline."),
    "TW301": ("low", "Static check suppression added", "Prefer fixing the reported issue; otherwise add a specific reason."),
    "TW302": ("medium", "Production code detects test execution", "Make sure production behavior is the same as the behavior under test."),
}


@dataclass(frozen=True)
class Line:
    number: int
    text: str


def split_lines(text: str) -> List[str]:
    """Split on Git's newline only (not Unicode line separators)."""
    if not text:
        return []
    parts = text.split("\n")
    if parts[-1] == "":
        parts.pop()
    return [p[:-1] if p.endswith("\r") else p for p in parts]


def numbered(text: str) -> List[Line]:
    return [Line(i + 1, s) for i, s in enumerate(split_lines(text))]


@dataclass
class FileChange:
    old_path: Optional[str]
    new_path: Optional[str]
    old: List[Line] = field(default_factory=list)
    new: List[Line] = field(default_factory=list)
    status: str = "M"
    complete: bool = True
    hunks: list = field(default_factory=list)

    @property
    def path(self) -> str:
        return self.new_path or self.old_path or ""

    @property
    def old_text(self) -> str:
        return "\n".join(line.text for line in self.old)

    @property
    def new_text(self) -> str:
        return "\n".join(line.text for line in self.new)

    def changed(self, old: Optional[List[Line]] = None, new: Optional[List[Line]] = None) -> Tuple[List[Line], List[Line]]:
        if old is None and new is None and not self.complete and self.hunks:
            removed: List[Line] = []
            added: List[Line] = []
            for h_old, h_new in self.hunks:
                r, a = diff_lines(h_old, h_new)
                removed.extend(r)
                added.extend(a)
            return removed, added
        return diff_lines(self.old if old is None else old, self.new if new is None else new)


def diff_lines(old: List[Line], new: List[Line]) -> Tuple[List[Line], List[Line]]:
    matcher = difflib.SequenceMatcher(
        None, [x.text for x in old], [x.text for x in new], autojunk=False
    )
    removed: List[Line] = []
    added: List[Line] = []
    for tag, i, j, k, l in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            removed.extend(old[i:j])
        if tag in ("replace", "insert"):
            added.extend(new[k:l])
    return removed, added


@dataclass
class Finding:
    code: str
    severity: str
    path: str
    line: int
    message: str
    side: str = "new"
    scope: str = ""
    before: str = ""
    after: str = ""
    fingerprint: str = ""

    def to_dict(self) -> dict:
        data = asdict(self)
        data["title"] = RULES[self.code][1]
        data["suggestion"] = RULES[self.code][2]
        return data


@dataclass
class Report:
    findings: List[Finding] = field(default_factory=list)
    files_changed: int = 0
    files_analyzed: int = 0
    suppressed: int = 0
    warnings: List[str] = field(default_factory=list)
    source: str = ""

    def to_dict(self) -> dict:
        return {
            "schema_version": 1,
            "source": self.source,
            "files_changed": self.files_changed,
            "files_analyzed": self.files_analyzed,
            "suppressed": self.suppressed,
            "summary": {
                s: sum(1 for f in self.findings if f.severity == s)
                for s in ("high", "medium", "low")
            },
            "warnings": self.warnings,
            "findings": [f.to_dict() for f in self.findings],
        }


def fingerprint(f: Finding) -> str:
    payload = [f.code, f.path, f.scope, f.message, f.before.strip(), f.after.strip()]
    raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
