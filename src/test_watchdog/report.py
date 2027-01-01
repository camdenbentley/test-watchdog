"""Render analysis results."""

from __future__ import annotations

import json
from urllib.parse import quote

from .model import RULES, Report

VERSION = "0.1.0"


def safe(text: str) -> str:
    """Escape terminal control characters originating in filenames or source."""
    return "".join(
        c if (c == "\t" or (ord(c) >= 32 and ord(c) != 127)) else "\\x%02x" % ord(c)
        for c in text
    )


def location(f) -> str:
    return "%s:%d%s" % (f.path, f.line, " (old)" if f.side == "old" else "")


def render(report: Report, fmt: str = "text") -> str:
    if fmt == "json":
        return json.dumps(report.to_dict(), indent=2, ensure_ascii=False) + "\n"
    if fmt == "sarif":
        codes = list(RULES)
        levels = {"high": "error", "medium": "warning", "low": "note"}
        results = []
        for f in report.findings:
            # SARIF locations refer to the current artifact. Old-side findings
            # retain their original location in properties.
            item = {
                "ruleId": f.code,
                "ruleIndex": codes.index(f.code),
                "level": levels[f.severity],
                "message": {"text": f.message + " " + RULES[f.code][2]},
                "locations": [{
                    "physicalLocation": {
                        "artifactLocation": {"uri": quote(f.path, safe="/")},
                        "region": {"startLine": f.line},
                    }
                }],
                "partialFingerprints": {"testWatchdog/v1": f.fingerprint},
                "properties": {"side": f.side, "severity": f.severity, "scope": f.scope},
            }
            results.append(item)
        data = {
            "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
            "version": "2.1.0",
            "runs": [{
                "tool": {"driver": {
                    "name": "test-watchdog",
                    "version": VERSION,
                    "informationUri": "https://github.com/camdenbentley/test-watchdog",
                    "rules": [
                        {
                            "id": code,
                            "name": RULES[code][1],
                            "shortDescription": {"text": RULES[code][1]},
                            "help": {"text": RULES[code][2]},
                            "defaultConfiguration": {"level": levels[RULES[code][0]]},
                        }
                        for code in codes
                    ],
                }},
                "results": results,
            }],
        }
        return json.dumps(data, indent=2, ensure_ascii=False) + "\n"

    counts = report.to_dict()["summary"]
    summary = "%d finding(s): %d high, %d medium, %d low; %d changed file(s), %d analyzed" % (
        len(report.findings), counts["high"], counts["medium"], counts["low"],
        report.files_changed, report.files_analyzed,
    )
    if report.suppressed:
        summary += "; %d suppressed by baseline" % report.suppressed

    if fmt == "markdown":
        def md(value: str) -> str:
            value = safe(value).replace("\n", " ")
            for c in ("\\", "|", "<", ">", chr(96), "*", "_", "[", "]"):
                value = value.replace(c, "&#%d;" % ord(c))
            return value

        lines = ["# Test watchdog", "", md(report.source), "", summary, ""]
        if report.findings:
            lines += [
                "| Severity | Rule | Location | Finding |",
                "|---|---|---|---|",
            ]
            for f in report.findings:
                lines.append("| %s | %s | %s | %s |" % (
                    f.severity, f.code, md(location(f)), md(f.message)
                ))
        else:
            lines.append("No test-weakening changes detected.")
        if report.warnings:
            lines += ["", "Warnings:", ""]
            lines += ["- " + md(w) for w in report.warnings]
        return "\n".join(lines) + "\n"

    if fmt != "text":
        raise ValueError("Unknown output format: " + fmt)
    lines = []
    for f in report.findings:
        lines.append(safe("%s: %s %s %s" % (location(f), f.severity.upper(), f.code, f.message)))
        if f.before:
            lines.append("  - " + safe(f.before).replace("\n", "\n    "))
        if f.after:
            lines.append("  + " + safe(f.after).replace("\n", "\n    "))
    for warning in report.warnings:
        lines.append("warning: " + safe(warning))
    lines.append(summary)
    return "\n".join(lines) + "\n"
