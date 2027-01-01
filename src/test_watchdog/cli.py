"""Command-line interface."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Optional

from .analyze import analyze
from .config import (
    CONFIG_NAME, apply_baseline, atomic_write, baseline_text,
    load_config, validate_codes,
)
from .gitrepo import GitRepo
from .model import RULES, SEVERITIES, WatchdogError
from .parse import parse_diff
from .report import VERSION, render, safe


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="test-watchdog",
        description="Find deleted, skipped, or weakened tests and silenced test commands in Git changes.",
        epilog="Exit status: 0 = pass, 1 = findings at or above --fail-on, 2 = input or usage error.",
    )
    p.add_argument("paths", nargs="*", help="Limit analysis to these files or directories (relative to the current directory or -C).")
    p.add_argument("-C", dest="directory", default=".", metavar="DIR", help="Run as if started in DIR.")
    p.add_argument("--base", metavar="REV", help="Compare from this revision (default: HEAD).")
    p.add_argument("--head", metavar="REV", help="Compare to this revision instead of the working tree; requires --base.")
    p.add_argument("--staged", "--cached", action="store_true", help="Analyze only staged changes.")
    p.add_argument("--merge-base", action="store_true", help="Start from the merge base of --base and --head (or current HEAD).")
    p.add_argument("--include-untracked", action="store_true", help="Also analyze untracked files not ignored by Git.")
    p.add_argument("--diff", metavar="FILE", help="Analyze a unified diff file, or '-' for standard input.")
    p.add_argument("--full-context", action="store_true", help="Treat each file in --diff as a complete single-hunk diff.")
    p.add_argument("-f", "--format", choices=("text", "json", "markdown", "sarif"), default="text", help="Report format (default: text).")
    p.add_argument("-o", "--output", metavar="FILE", help="Write the report to FILE instead of standard output.")
    p.add_argument("--fail-on", choices=("high", "medium", "low", "never"), help="Fail on findings at or above this severity (default: medium).")
    p.add_argument("--min-severity", choices=("high", "medium", "low"), default="low", help="Only display findings at or above this severity (default: low).")
    p.add_argument("--exclude", action="append", default=[], metavar="GLOB", help="Exclude repository-relative paths; repeatable.")
    p.add_argument("--test-glob", action="append", default=[], metavar="GLOB", help="Recognize additional test files; repeatable.")
    p.add_argument("--disable", action="append", default=[], metavar="CODE", help="Disable a rule; repeatable or comma-separated.")
    config = p.add_mutually_exclusive_group()
    config.add_argument("--config", metavar="FILE", help="Read configuration from FILE.")
    config.add_argument("--no-config", action="store_true", help="Do not load the default .test-watchdog.json.")
    p.add_argument("--baseline", metavar="FILE", help="Suppress findings recorded in a reviewed baseline.")
    p.add_argument("--no-baseline", action="store_true", help="Do not apply a baseline from the configuration.")
    p.add_argument("--write-baseline", metavar="FILE", help="Save current findings as a baseline after analysis.")
    p.add_argument("--force", action="store_true", help="Allow --write-baseline to overwrite an existing file.")
    p.add_argument("--list-rules", action="store_true", help="List detection rules and exit.")
    p.add_argument("--version", action="version", version="%(prog)s " + VERSION)
    return p


def same_file(a: Path, b: Path) -> bool:
    try:
        if a.resolve() == b.resolve():
            return True
        return a.exists() and b.exists() and os.path.samefile(str(a), str(b))
    except OSError:
        return False


def run(args: argparse.Namespace) -> int:
    if args.list_rules:
        for code, (severity, title, help_text) in RULES.items():
            print("%s  %-6s  %s. %s" % (code, severity, title, help_text))
        return 0

    directory = Path(args.directory)
    if not directory.is_dir():
        raise WatchdogError("Directory does not exist: " + str(directory))

    if args.baseline and args.no_baseline:
        raise WatchdogError("--baseline and --no-baseline cannot be combined.")
    if args.write_baseline and (args.baseline or args.no_baseline):
        # Writing a fresh baseline is allowed with --no-baseline, but not while reading one.
        if args.baseline:
            raise WatchdogError("--write-baseline and --baseline cannot be combined.")
    if args.force and not args.write_baseline:
        raise WatchdogError("--force is only used with --write-baseline.")

    repo = None
    if args.diff is not None:
        if args.base or args.head or args.staged or args.merge_base or args.include_untracked:
            raise WatchdogError("--diff cannot be combined with Git comparison options.")
        root = directory.resolve()
        if args.diff == "-":
            data = sys.stdin.buffer.read()
        else:
            try:
                data = Path(args.diff).read_bytes()
            except OSError as exc:
                raise WatchdogError("Cannot read diff %s: %s" % (args.diff, exc)) from exc
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise WatchdogError("Diff is not valid UTF-8.") from exc
        changes, warnings = parse_diff(text, full_context=args.full_context)
        if args.paths:
            filters = [p[2:] if p.startswith("./") else p for p in args.paths]
            filters = [p.rstrip("/") for p in filters]

            def matches(path: Optional[str]) -> bool:
                return path is not None and any(
                    f in (".", "") or path == f or path.startswith(f + "/")
                    for f in filters
                )
            changes = [c for c in changes if matches(c.old_path) or matches(c.new_path)]
        source = "stdin diff" if args.diff == "-" else args.diff
    else:
        if args.full_context:
            raise WatchdogError("--full-context requires --diff.")
        repo = GitRepo(str(directory))
        root = repo.root
        changes, warnings, source = repo.changes(
            base=args.base,
            head=args.head,
            staged=args.staged,
            merge_base=args.merge_base,
            include_untracked=args.include_untracked,
            paths=args.paths,
        )

    config_path = None
    if args.config:
        config_path = Path(args.config)
    elif not args.no_config and (root / CONFIG_NAME).exists():
        config_path = root / CONFIG_NAME
    options, settings = load_config(config_path)
    options.exclude.extend(args.exclude)
    options.tests.extend(args.test_glob)
    for value in args.disable:
        codes = [c.strip().upper() for c in value.split(",") if c.strip()]
        if not codes:
            raise WatchdogError("--disable requires a rule code.")
        validate_codes(codes)
        options.disable.extend(codes)

    report = analyze(changes, options=options, warnings=warnings, source=source)

    baseline_path = None
    if not args.no_baseline and not args.write_baseline:
        if args.baseline:
            baseline_path = Path(args.baseline)
        elif settings.get("baseline"):
            baseline_path = Path(settings["baseline"])
    if baseline_path is not None:
        apply_baseline(report, baseline_path)

    protected: List[Path] = []
    if config_path:
        protected.append(config_path)
    if args.diff and args.diff != "-":
        protected.append(Path(args.diff))
    for ch in changes:
        if repo:
            for name in (ch.old_path, ch.new_path):
                if name:
                    protected.append(root / name)

    # Protect every tracked file in Git mode, including unchanged source files.
    if repo and (args.output or args.write_baseline):
        tracked = repo.run("ls-files", "-z").split(b"\0")
        for raw in tracked:
            if raw:
                protected.append(root / os.fsdecode(raw))

    def check_destination(destination: Path, baseline: bool = False) -> None:
        if baseline_path and same_file(destination, baseline_path):
            raise WatchdogError("Refusing to overwrite the active baseline: " + str(destination))
        for item in protected:
            if same_file(destination, item):
                # An existing tracked baseline may be intentionally regenerated.
                if baseline and args.force:
                    if config_path and same_file(destination, config_path):
                        break
                    try:
                        existing = json.loads(destination.read_text(encoding="utf-8"))
                    except (OSError, UnicodeError, ValueError):
                        break
                    if isinstance(existing, dict) and existing.get("version") == 1 and isinstance(existing.get("findings"), list):
                        return
                raise WatchdogError("Refusing to overwrite an input or tracked file: " + str(destination))
        if destination.exists() and destination.is_dir():
            raise WatchdogError("Output path is a directory: " + str(destination))
        if destination.is_symlink():
            raise WatchdogError("Refusing to write through a symbolic link: " + str(destination))
        if repo:
            try:
                destination.resolve().relative_to((root / ".git").resolve())
            except ValueError:
                pass
            else:
                raise WatchdogError("Refusing to write inside the Git directory.")

    output_path = Path(args.output) if args.output else None
    new_baseline = Path(args.write_baseline) if args.write_baseline else None
    if output_path:
        check_destination(output_path)
    if new_baseline:
        check_destination(new_baseline, baseline=True)
        if new_baseline.exists() and not args.force:
            raise WatchdogError("File already exists: %s (use --force to overwrite)" % new_baseline)
    if output_path and new_baseline and same_file(output_path, new_baseline):
        raise WatchdogError("Report and baseline must be written to different files.")

    fail_on = args.fail_on or settings.get("fail_on", "medium")
    failed = fail_on != "never" and any(
        SEVERITIES[f.severity] >= SEVERITIES[fail_on] for f in report.findings
    )

    if new_baseline:
        atomic_write(new_baseline, baseline_text(report), overwrite=args.force)

    # Filtering affects presentation only; it cannot silently turn a failing check into a pass.
    report.findings = [
        f for f in report.findings
        if SEVERITIES[f.severity] >= SEVERITIES[args.min_severity]
    ]
    output = render(report, args.format)
    if output_path:
        atomic_write(output_path, output)
    else:
        sys.stdout.write(output)
    return 1 if failed else 0


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    try:
        return run(args)
    except (WatchdogError, OSError) as exc:
        sys.stderr.write("test-watchdog: error: " + safe(str(exc)) + "\n")
        return 2
    except BrokenPipeError:
        return 0
