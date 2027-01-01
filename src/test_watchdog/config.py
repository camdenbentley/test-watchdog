"""Configuration and reviewed-finding baselines."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, List, Optional

from .analyze import Options
from .model import RULES, SEVERITIES, Report, WatchdogError
from .paths import compile_glob

CONFIG_NAME = ".test-watchdog.json"


def read_json(path: Path) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise WatchdogError("Cannot read JSON from %s: %s" % (path, exc)) from exc


def load_config(path: Optional[Path]) -> tuple:
    options = Options()
    settings: dict = {}
    if path is None:
        return options, settings
    data = read_json(path)
    if not isinstance(data, dict):
        raise WatchdogError("Configuration must be a JSON object: " + str(path))
    allowed = {"exclude", "tests", "disable", "severity", "fail_on", "baseline", "assertions"}
    unknown = set(data) - allowed
    if unknown:
        raise WatchdogError("Unknown configuration keys: " + ", ".join(sorted(unknown)))
    for key in ("exclude", "tests", "disable"):
        value = data.get(key, [])
        if not isinstance(value, list) or any(not isinstance(v, str) or not v for v in value):
            raise WatchdogError("Configuration '%s' must be a list of nonempty strings." % key)
        setattr(options, key, list(value))
    for pattern in options.exclude + options.tests:
        try:
            compile_glob(pattern)
        except Exception as exc:
            raise WatchdogError("Invalid glob %r: %s" % (pattern, exc)) from exc
    validate_codes(options.disable)
    severity = data.get("severity", {})
    if not isinstance(severity, dict):
        raise WatchdogError("Configuration 'severity' must be an object.")
    validate_codes(list(severity))
    for code, value in severity.items():
        if not isinstance(value, str) or value not in SEVERITIES:
            raise WatchdogError("Invalid severity for %s: %r" % (code, value))
    options.severity = dict(severity)
    if "fail_on" in data:
        if not isinstance(data["fail_on"], str) or data["fail_on"] not in tuple(SEVERITIES) + ("never",):
            raise WatchdogError("Invalid fail_on value in configuration.")
        settings["fail_on"] = data["fail_on"]
    if "assertions" in data:
        from .custom import parse_rules
        options.assertions = list(parse_rules(data["assertions"]))
    if "baseline" in data:
        if not isinstance(data["baseline"], str) or not data["baseline"]:
            raise WatchdogError("Configuration 'baseline' must be a nonempty path.")
        baseline = Path(data["baseline"])
        if not baseline.is_absolute():
            baseline = path.parent / baseline
        settings["baseline"] = str(baseline)
    return options, settings


def validate_codes(codes: List[str]) -> None:
    unknown = [c for c in codes if c not in RULES]
    if unknown:
        raise WatchdogError("Unknown rule code(s): " + ", ".join(unknown))


def apply_baseline(report: Report, path: Path) -> None:
    data = read_json(path)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("findings"), list):
        raise WatchdogError("Invalid baseline format: " + str(path))
    accepted = set()
    for item in data["findings"]:
        if not isinstance(item, dict) or not isinstance(item.get("fingerprint"), str):
            raise WatchdogError("Invalid baseline entry: " + str(path))
        accepted.add(item["fingerprint"])
    kept = []
    for finding in report.findings:
        if finding.fingerprint in accepted:
            report.suppressed += 1
        else:
            kept.append(finding)
    report.findings = kept


def atomic_write(path: Path, content: str, overwrite: bool = True) -> None:
    path = Path(path)
    if path.is_symlink():
        raise WatchdogError("Refusing to write through a symbolic link: " + str(path))
    if not path.parent.is_dir():
        raise WatchdogError("Output directory does not exist: " + str(path.parent))
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        if overwrite:
            if path.exists():
                os.chmod(temporary, path.stat().st_mode & 0o777)
            else:
                os.chmod(temporary, 0o644)
            os.replace(temporary, path)
        else:
            try:
                os.chmod(temporary, 0o644)
                os.link(temporary, path)
            except FileExistsError as exc:
                raise WatchdogError("File already exists: %s (use --force to overwrite)" % path) from exc
    except OSError as exc:
        raise WatchdogError("Cannot write %s: %s" % (path, exc)) from exc
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def baseline_text(report: Report) -> str:
    return json.dumps({
        "version": 1,
        "findings": [
            {
                "fingerprint": f.fingerprint,
                "code": f.code,
                "path": f.path,
                "message": f.message,
            }
            for f in report.findings
        ],
    }, indent=2, ensure_ascii=False) + "\n"
