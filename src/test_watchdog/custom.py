"""User-defined assertion helpers and framework-specific matchers."""
from __future__ import annotations

import ast
import re
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

from .model import WatchdogError
from .paths import compile_glob, glob_match

JS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")
FRAMEWORKS = {
    "python": (".py",),
    "pytest": (".py",),
    "unittest": (".py",),
    "javascript": JS,
    "jest": JS,
    "vitest": JS,
    "mocha": JS,
    "go": (".go",),
    "rust": (".rs",),
    "junit": (".java", ".kt", ".kts"),
    "dotnet": (".cs",),
    "rspec": (".rb",),
    "phpunit": (".php",),
}
STRENGTHS = {"trivial": 0, "weak": 1, "strong": 2}


@dataclass(frozen=True)
class Rule:
    framework: str
    name: str
    kind: str
    strength: int
    paths: Tuple[str, ...] = ()
    tolerances: Tuple[str, ...] = ()

    def matches(self, name: str) -> bool:
        return bool(pattern(self.name).fullmatch(name))


CURRENT: ContextVar[Tuple[Rule, ...]] = ContextVar("test_watchdog_custom_assertions", default=())


@lru_cache(maxsize=512)
def pattern(name: str):
    return re.compile("".join(".*" if c == "*" else re.escape(c) for c in name))


def expression(name: str) -> str:
    parts = []
    i = 0
    while i < len(name):
        c = name[i]
        if name.startswith("->", i) or name.startswith("::", i):
            parts.append(r"\s*" + re.escape(name[i:i + 2]) + r"\s*")
            i += 2
            continue
        if c == "*":
            parts.append(r"[\w$:.>-]*")
        elif c == ".":
            parts.append(r"\s*\.\s*")
        else:
            parts.append(re.escape(c))
        i += 1
    return "".join(parts)


def parse_rules(data: Any) -> List[Rule]:
    if not isinstance(data, list):
        raise WatchdogError("Configuration 'assertions' must be a list of objects.")
    if len(data) > 200:
        raise WatchdogError("Configuration 'assertions' supports at most 200 rules.")
    rules = []
    for i, item in enumerate(data):
        where = "assertions[%d]" % i
        if not isinstance(item, dict):
            raise WatchdogError(where + " must be an object.")
        unknown = set(item) - {"framework", "call", "matcher", "strength", "paths", "tolerances"}
        if unknown:
            raise WatchdogError(where + ": unknown keys: " + ", ".join(sorted(unknown)))
        framework = item.get("framework")
        if not isinstance(framework, str) or framework not in FRAMEWORKS:
            raise WatchdogError(where + ": framework must be one of " + ", ".join(FRAMEWORKS) + ".")
        kinds = [k for k in ("call", "matcher") if k in item]
        if len(kinds) != 1:
            raise WatchdogError(where + ": specify exactly one of 'call' or 'matcher'.")
        kind = kinds[0]
        name = item[kind]
        if not isinstance(name, str) or not name or len(name) > 200:
            raise WatchdogError(where + ": " + kind + " must be a nonempty name of at most 200 characters.")
        if kind == "matcher":
            if framework not in ("jest", "vitest"):
                raise WatchdogError(where + ": matchers are supported for jest and vitest.")
            if not re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$*]*", name):
                raise WatchdogError(where + ": invalid matcher name.")
        else:
            segments = re.split(r"\.|::|->", name)
            for n, segment in enumerate(segments):
                check = segment
                if framework == "rust" and n == len(segments) - 1 and check.endswith("!"):
                    check = check[:-1]
                if framework == "phpunit" and check.startswith("$"):
                    check = check[1:]
                if not check or not re.fullmatch(r"(?:[A-Za-z_*$][A-Za-z0-9_*$]*)", check):
                    raise WatchdogError(where + ": invalid call name %r." % name)
            if not re.search(r"[A-Za-z_]", name):
                raise WatchdogError(where + ": call name must contain a letter or underscore.")
        strength = item.get("strength", "strong")
        if not isinstance(strength, str) or strength not in STRENGTHS:
            raise WatchdogError(where + ": strength must be strong, weak, or trivial.")
        lists = {}
        for key in ("paths", "tolerances"):
            value = item.get(key, [])
            if not isinstance(value, list) or any(not isinstance(v, str) or not v for v in value):
                raise WatchdogError(where + ": " + key + " must be a list of nonempty strings.")
            lists[key] = tuple(value)
        if "paths" in item and not lists["paths"]:
            raise WatchdogError(where + ": paths cannot be empty; omit it to apply to all files.")
        for p in lists["paths"]:
            try:
                compile_glob(p)
            except Exception as exc:
                raise WatchdogError(where + ": invalid glob %r: %s" % (p, exc)) from exc
        for t in lists["tolerances"]:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", t):
                raise WatchdogError(where + ": invalid tolerance name %r." % t)
        if kind == "matcher" and lists["tolerances"]:
            raise WatchdogError(where + ": tolerances are supported only for call rules.")
        rules.append(Rule(framework, name, kind, STRENGTHS[strength], lists["paths"], lists["tolerances"]))
    return rules


def select_rules(data: Any, change, side: str) -> Tuple[Rule, ...]:
    rules = [r if isinstance(r, Rule) else None for r in data]
    if any(r is None for r in rules):
        rules = parse_rules(data)
    path = (change.old_path if side == "old" else change.new_path) or change.path
    suffix = PurePosixPath(path).suffix.lower()
    selected = []
    for r in rules:
        if suffix not in FRAMEWORKS[r.framework]:
            continue
        if r.paths and not any(
            p and glob_match(p, list(r.paths))
            for p in (change.old_path, change.new_path)
        ):
            continue
        selected.append(r)
    return tuple(selected)


def find_call(name: str) -> Optional[Rule]:
    for rule in CURRENT.get():
        if rule.kind == "call" and rule.matches(name):
            return rule
    return None


def generic_pattern(masked: str):
    """Return the earliest custom call on a masked line."""
    best = None
    best_rule = None
    for rule in CURRENT.get():
        if rule.kind != "call":
            continue
        regex = re.compile(
            r"(?<![\w$.>:$-])" + expression(rule.name) + r"\s*\("
        )
        m = regex.search(masked)
        if m and (best is None or m.start() < best.start()):
            best, best_rule = m, rule
    return best, best_rule


def python_custom(node: ast.AST, assertion):
    if not isinstance(node, ast.Call):
        return assertion
    from .extract import dotted, numeric
    rule = find_call(dotted(node.func))
    if rule:
        assertion.strength = rule.strength
        for kw in node.keywords:
            if kw.arg in rule.tolerances:
                value = numeric(kw.value)
                if value is not None:
                    assertion.tolerances[kw.arg] = value
    return assertion


def generic_custom(text: str, assertion):
    rules = CURRENT.get()
    if not rules:
        return assertion
    # The source may begin with await, return, or another prefix.
    for rule in rules:
        if rule.kind == "call":
            m = re.search(r"(?<![\w$.>:$-])" + expression(rule.name) + r"\s*\(", masked_prefix(text))
            if not m:
                continue
            # Only apply when this helper is the actual assertion at the start,
            # or when it follows an allowed prefix.
            prefix = text[:m.start()].strip()
            if prefix and not re.fullmatch(r"(?:await|return|yield|[A-Za-z_\w$. ]*=)", prefix):
                continue
            assertion.strength = rule.strength
            for key in rule.tolerances:
                number = r"(-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
                tm = re.search(r"(?<![\w])" + re.escape(key) + "[" + chr(39) + chr(34) + r"]?\s*[:=]\s*" + number, text)
                if tm:
                    assertion.tolerances[key] = float(tm.group(1))
            return assertion
        elif rule.kind == "matcher":
            if re.search(r"\bexpect\s*\(", text):
                m = re.search(r"\.\s*(not\s*\.\s*)?(" + expression(rule.name) + r")\s*\(", text)
                if m:
                    assertion.strength = rule.strength
                    if m.group(1) and rule.strength == 1:
                        assertion.strength = 2
                    return assertion
    return assertion


def masked_prefix(text: str) -> str:
    # Hide quoted strings while preserving offsets.
    return re.sub(
        r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|""" + chr(96) + r"(?:[^" + chr(96) + r"])*" + chr(96),
        lambda m: " " * len(m.group(0)),
        text,
    )
