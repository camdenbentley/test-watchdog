"""Extract tests and assertions from complete Python files and other languages."""

from __future__ import annotations

import ast
import copy
import re
import warnings
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Dict, Iterable, List, Optional, Tuple

from .model import Line
from .custom import CURRENT, find_call, generic_custom, generic_pattern


@dataclass
class Assertion:
    text: str
    line: int
    strength: int = 2
    shape: str = ""
    tolerances: Dict[str, float] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return self.text


@dataclass
class Issue:
    code: str
    line: int
    message: str
    text: str = ""


@dataclass
class TestUnit:
    name: str
    start: int
    line: int
    end: int
    signature: str
    assertions: List[Assertion] = field(default_factory=list)
    issues: List[Issue] = field(default_factory=list)
    params: Dict[str, int] = field(default_factory=dict)
    text: str = ""

    @property
    def short(self) -> str:
        return self.name.split("::")[-1]


@dataclass
class Extracted:
    tests: List[TestUnit] = field(default_factory=list)
    loose: List[Assertion] = field(default_factory=list)


def dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = dotted(node.value)
        return (base + "." if base else "") + node.attr
    if isinstance(node, ast.Call):
        return dotted(node.func)
    return ""


def dump(node: Optional[ast.AST]) -> str:
    if node is None:
        return ""
    if isinstance(node, ast.Constant):
        return "Constant(%r)" % (node.value,)
    fields = []
    for name, value in ast.iter_fields(node):
        if name == "ctx" or name == "type_comment" or name == "kind":
            continue
        if isinstance(value, ast.AST):
            rendered = dump(value)
        elif isinstance(value, list):
            rendered = "[" + ",".join(dump(v) if isinstance(v, ast.AST) else repr(v) for v in value) + "]"
        else:
            rendered = repr(value)
        fields.append(name + "=" + rendered)
    return type(node).__name__ + "(" + ",".join(fields) + ")"


class StripLiterals(ast.NodeTransformer):
    def visit_Constant(self, node):
        return ast.Constant(value="<literal>")


def numeric(node: ast.AST) -> Optional[float]:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        value = numeric(node.operand)
        return -value if value is not None else None
    return None


def python_tolerances(node: ast.AST) -> Dict[str, float]:
    result: Dict[str, float] = {}
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        name = dotted(sub.func).split(".")[-1]
        if name not in ("approx", "assertAlmostEqual", "assertAlmostEquals", "assert_allclose", "assert_approx_equal", "isclose", "allclose", "assert_close"):
            continue
        for kw in sub.keywords:
            value = numeric(kw.value)
            if value is None:
                continue
            if kw.arg in ("rel", "abs", "delta", "rtol", "atol", "rel_tol", "abs_tol", "tolerance"):
                result[kw.arg] = value
            elif kw.arg == "places":
                result["places"] = -value
    return result


def expression_strength(node: ast.AST) -> int:
    if isinstance(node, ast.Constant):
        return 0 if bool(node.value) else 2
    if isinstance(node, ast.BoolOp):
        values = [expression_strength(v) for v in node.values]
        if isinstance(node.op, ast.Or) and 0 in values:
            return 0
        if isinstance(node.op, ast.And) and all(v == 0 for v in values):
            return 0
        return min(v for v in values if v != 0) if any(v != 0 for v in values) else 0
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        if isinstance(node.operand, ast.Constant) and not bool(node.operand.value):
            return 0
        return 1
    if isinstance(node, ast.Compare):
        if len(node.ops) == 1:
            op, right = node.ops[0], node.comparators[0]
            if isinstance(op, (ast.Eq, ast.Is, ast.GtE, ast.LtE)) and dump(node.left) == dump(right):
                # Repeated function calls can observe changing state.
                if not any(isinstance(n, ast.Call) for n in ast.walk(node)):
                    return 0
            if isinstance(op, ast.IsNot) and isinstance(right, ast.Constant) and right.value is None:
                return 1
            if isinstance(op, ast.NotEq) and isinstance(right, ast.Constant) and right.value is None:
                return 1
        return 2
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        return 1
    if isinstance(node, ast.Call):
        name = dotted(node.func)
        if name in ("isinstance", "bool", "hasattr", "callable", "len"):
            return 1
        return 1
    return 2


ASSERT_CALL = re.compile(
    r"^(?:assert(?:_|[A-Z].*)?|assert_(?:called|called_once|called_with|called_once_with).*)$"
)


def is_python_assertion(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        return True
    if not isinstance(node, ast.Call):
        return False
    full = dotted(node.func)
    name = full.split(".")[-1]
    if name.startswith("assert") and (
        name == "assert"
        or name.startswith("assert_")
        or (len(name) > 6 and name[6].isupper())
    ):
        return True
    if full in ("pytest.raises", "pytest.warns", "pytest.deprecated_call"):
        return True
    if name in ("raises",) and full.endswith(("self.raises",)):
        return True
    if full in ("self.fail", "pytest.fail"):
        return True
    if CURRENT.get() and find_call(full):
        return True
    return False


def python_assertion(node: ast.AST, lines: Dict[int, str]) -> Assertion:
    from .custom import python_custom
    line = getattr(node, "lineno", 1)
    end = getattr(node, "end_lineno", line) or line
    text = "\n".join(lines.get(k, "") for k in range(line, end + 1)).strip()
    strength = 2
    if isinstance(node, ast.Assert):
        strength = expression_strength(node.test)
    elif isinstance(node, ast.Call):
        name = dotted(node.func).split(".")[-1]
        args = node.args
        if name in ("assertTrue", "assert_true"):
            strength = expression_strength(args[0]) if args else 1
            strength = 0 if strength == 0 else 1
        elif name == "assertFalse":
            if args and isinstance(args[0], ast.Constant) and not args[0].value:
                strength = 0
            else:
                strength = 1
        elif name in ("assertIsNotNone", "assertIsInstance"):
            strength = 1
        elif name in ("assertEqual", "assertEquals", "assertIs", "assert_equal") and len(args) >= 2:
            if dump(args[0]) == dump(args[1]) and not any(isinstance(n, ast.Call) for n in ast.walk(args[0])):
                strength = 0
    canonical = dump(node)
    shape = dump(StripLiterals().visit(copy.deepcopy(node)))
    return python_custom(node, Assertion(canonical, line, strength, shape, python_tolerances(node)))


def collect_python_assertions(nodes: Iterable[ast.AST], lines: Dict[int, str]) -> List[Assertion]:
    found: List[Assertion] = []

    def visit(node: ast.AST) -> None:
        if is_python_assertion(node):
            found.append(python_assertion(node, lines))
            return
        for child in ast.iter_child_nodes(node):
            visit(child)

    for node in nodes:
        visit(node)
    found.sort(key=lambda a: a.line)
    return found


def python_issues(fn: ast.AST, lines: Dict[int, str]) -> List[Issue]:
    issues: List[Issue] = []

    def has_assert(nodes: Iterable[ast.AST]) -> bool:
        return bool(collect_python_assertions(nodes, lines))

    def scan_body(body: List[ast.stmt]) -> None:
        for idx, stmt in enumerate(body):
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, (ast.Return, ast.Raise)) and idx + 1 < len(body):
                if has_assert(body[idx + 1:]):
                    issues.append(Issue(
                        "TW109", stmt.lineno,
                        "Control flow exits the test before later assertions.",
                        "early-exit",
                    ))
            if isinstance(stmt, ast.If) and isinstance(stmt.test, ast.Constant) and not stmt.test.value:
                if has_assert(stmt.body):
                    issues.append(Issue(
                        "TW109", stmt.lineno,
                        "Assertions are inside a branch that never runs.",
                        "disabled-branch",
                    ))
            if isinstance(stmt, ast.Try):
                if has_assert(stmt.body):
                    for handler in stmt.handlers:
                        types: List[ast.AST]
                        if handler.type is None:
                            broad = True
                        else:
                            types = list(handler.type.elts) if isinstance(handler.type, ast.Tuple) else [handler.type]
                            broad = any(dotted(t).split(".")[-1] in ("Exception", "BaseException", "AssertionError") for t in types)
                        if broad:
                            harmless = all(
                                isinstance(h, (ast.Pass, ast.Continue))
                                or (isinstance(h, ast.Return) and (h.value is None or isinstance(h.value, ast.Constant)))
                                or (isinstance(h, ast.Expr) and isinstance(h.value, ast.Constant))
                                for h in handler.body
                            )
                            if harmless:
                                issues.append(Issue(
                                    "TW109", handler.lineno,
                                    "An exception handler silently swallows test assertion failures.",
                                    "swallowed-exception",
                                ))
            for _, value in ast.iter_fields(stmt):
                if isinstance(value, list):
                    statements = [v for v in value if isinstance(v, ast.stmt)]
                    if statements:
                        scan_body(statements)
                    for v in value:
                        if isinstance(v, (ast.ExceptHandler,)) or type(v).__name__ == "match_case":
                            scan_body(v.body)

    scan_body(getattr(fn, "body", []))
    return issues


def parse_python(text: str):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None


def test_name(name: str) -> bool:
    return name == "test" or name.startswith("test_") or (
        name.startswith("test") and len(name) > 4
    )


def extract_python(tree: ast.AST, source: List[Line]) -> Extracted:
    lines = {line.number: line.text for line in source}
    result = Extracted()

    def collect(body: List[ast.stmt], prefix: str = "", in_class: bool = False) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name == "test" or node.name.startswith("test_") or (in_class and node.name.startswith("test")):
                    start = min([node.lineno] + [d.lineno for d in node.decorator_list])
                    end = node.end_lineno or node.lineno
                    name = prefix + node.name
                    params: Dict[str, int] = {}
                    for dec in node.decorator_list:
                        if isinstance(dec, ast.Call) and dotted(dec.func).endswith("parametrize") and len(dec.args) >= 2:
                            values = dec.args[1]
                            if isinstance(values, (ast.List, ast.Tuple, ast.Set)):
                                try:
                                    key = str(ast.literal_eval(dec.args[0]))
                                except (ValueError, TypeError, SyntaxError):
                                    key = dump(dec.args[0])
                                params[key] = len(values.elts)
                    signature = "\n".join(dump(s) for s in node.body)
                    result.tests.append(TestUnit(
                        name=name,
                        start=start,
                        line=node.lineno,
                        end=end,
                        signature=signature,
                        assertions=collect_python_assertions(node.body, lines),
                        issues=python_issues(node, lines),
                        params=params,
                        text=lines.get(node.lineno, "").strip(),
                    ))
            elif isinstance(node, ast.ClassDef):
                bases = [dotted(b) for b in node.bases]
                if (
                    in_class and node.name.startswith("Test")
                    or node.name.startswith("Test")
                    or node.name.endswith(("Test", "Tests", "TestCase"))
                    or any(b.endswith(("TestCase", "Test", "Tests")) for b in bases)
                ):
                    collect(node.body, prefix + node.name + "::", True)
            elif isinstance(node, (ast.If, ast.Try)):
                for attr in ("body", "orelse", "finalbody"):
                    collect(getattr(node, attr, []), prefix, in_class)
                for handler in getattr(node, "handlers", []):
                    collect(handler.body, prefix, in_class)

    collect(tree.body)  # type: ignore[attr-defined]

    # Assertions in helper functions and fixtures are retained as loose assertions.
    class Loose(ast.NodeVisitor):
        pass

    ranges = [(t.start, t.end) for t in result.tests]
    for assertion in collect_python_assertions([tree], lines):
        if not any(a <= assertion.line <= b for a, b in ranges):
            result.loose.append(assertion)
    return result


BACKTICK = chr(96)
QUOTE = "['\"" + BACKTICK + "]"
JS_TEST = re.compile(
    r"(?<![\w.$])(?:it|test|xit|xtest|fit|specify)"
    r"(?:\.(?:skip|only|todo|fixme|concurrent|sequential|failing))*"
    r"\s*\(\s*" + QUOTE + r"([^'\"\n" + BACKTICK + r"]*)" + QUOTE
)
GO_TEST = re.compile(r"\bfunc\s+(?:\(\s*[^)]*\)\s*)?(Test\w*|Benchmark\w*|Fuzz\w*)\s*\(")
PY_TEST = re.compile(r"^\s*(?:async\s+)?def\s+(test(?:_\w*)?|test[A-Z]\w*)\s*\(")
RUST_FN = re.compile(r"\b(?:async\s+)?fn\s+(\w+)\s*[<(]")
RUBY_TEST = re.compile(r"^\s*(?:def\s+(test_\w+)|test\s+['\"]([^'\"]+)['\"])")

ASSERT_GENERIC = re.compile(
    r"(?<![\w$])(?:"
    r"assert(?:\b|!|\s|_eq!|_ne!)"
    r"|assert(?:[A-Z_]\w*)\s*[!(]"
    r"|expect\s*\("
    r"|(?:pytest\.)?raises\s*\("
    r")"
    r"|\.(?:assert\w*|should)\s*\("
    r"|\b(?:t|tb|b)\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)\s*\("
    r"|\b(?:require|assert)\.\w+\s*\("
)


def normalized(text: str) -> str:
    # Preserve whitespace inside quoted strings while collapsing other whitespace.
    parts = re.split(r"""('(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")""", text.strip())
    out = []
    for i, part in enumerate(parts):
        if i % 2:
            out.append(part)
        else:
            collapsed = re.sub(r"\s+", " ", part)
            collapsed = re.sub(r"\s*([(),=<>!{}\[\]:;])\s*", r"\1", collapsed)
            out.append(collapsed)
    return "".join(out).strip().rstrip(";")


def split_args(text: str) -> List[str]:
    args = []
    depth = 0
    quote = ""
    start = 0
    i = 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in ("'", '"', BACKTICK):
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif c == "," and depth == 0:
            args.append(text[start:i].strip())
            start = i + 1
        i += 1
    tail = text[start:i].strip()
    if tail:
        args.append(tail)
    return args


def generic_tolerances(text: str) -> Dict[str, float]:
    result: Dict[str, float] = {}
    number = r"(-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
    for m in re.finditer(r"\b(rel|abs|delta|rtol|atol|rel_tol|abs_tol|tolerance)\s*[:=]\s*" + number, text):
        result[m.group(1)] = float(m.group(2))
    m = re.search(r"\bplaces\s*[:=]\s*" + number, text)
    if m:
        result["places"] = -float(m.group(1))
    m = re.search(r"\.toBeCloseTo\s*\((.*)\)", text)
    if m:
        args = split_args(m.group(1))
        # Jest defaults to two digits.
        precision = 2.0
        if len(args) > 1:
            try:
                precision = float(args[1])
            except ValueError:
                return result
        result["precision"] = -precision
    return result


def generic_assertion(text: str, line: int) -> Assertion:
    norm = normalized(text)
    strength = 2
    compact = norm
    if re.fullmatch(r"assert\(?\s*(?:True|true|1)\s*\)?[;]?", compact):
        strength = 0
    if re.search(r"\bassert(?:True)?\s*\(\s*(?:true|True)\s*\)", compact) or re.fullmatch(r"assert!\s*\(\s*true\s*\)", compact):
        strength = 0

    m = re.search(r"\bexpect\s*\((.*)", compact)
    if m:
        after = m.group(1)
        args = split_args(after)
        # Locate the matcher following the expect(...) argument list.
        depth = 0
        close = -1
        quote = ""
        for i, c in enumerate(after):
            if quote:
                if c == quote and (i == 0 or after[i - 1] != "\\"):
                    quote = ""
                continue
            if c in ("'", '"', BACKTICK):
                quote = c
            elif c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    close = i
                    break
                depth -= 1
        tail = after[close + 1:] if close >= 0 else ""
        matcher = re.search(r"\.(not\s*\.\s*)?(to\w+|to)\s*(?:\((.*)\))?", tail)
        if matcher:
            actual = args[0] if args else ""
            negated = bool(matcher.group(1))
            method = matcher.group(2)
            expected_args = split_args(matcher.group(3) or "")
            expected = expected_args[0] if expected_args else ""
            if not negated and method in ("toBeDefined", "toBeTruthy", "toBeFalsy", "toBeInstanceOf", "toExist"):
                strength = 1
            if negated and method in ("toBe", "toEqual", "toStrictEqual") and expected in ("null", "undefined"):
                strength = 1
            if not negated:
                if method in ("toBe", "toEqual", "toStrictEqual", "toBeCloseTo") and actual and actual == expected:
                    if "(" not in actual:
                        strength = 0
                if method == "toBeTruthy" and actual == "true":
                    strength = 0

    m = re.match(r"assert\s+(.+)", text.strip())
    if m and not text.strip().startswith(("assert!", "assert_")):
        expr = m.group(1).strip()
        py = parse_python("assert " + expr)
        if py is not None and py.body:
            strength = expression_strength(py.body[0].test)  # type: ignore[attr-defined]
        elif re.fullmatch(r"[\w.$]+", expr):
            strength = 1

    m = re.search(r"\b(?:assertEqual|assertEquals|assertIs|assertStrictEqual|assert_eq!|strictEqual|deepStrictEqual)\s*\((.*)\)", text)
    if m:
        args = split_args(m.group(1))
        if len(args) >= 2 and normalized(args[0]) == normalized(args[1]) and "(" not in args[0]:
            strength = 0
    if re.search(r"\b(?:assertIsNotNone|assertIsInstance|assertNotNull|Assert\.NotNull)\s*\(", text):
        strength = 1

    # Shape ignores literal values, allowing detection of changed expectations.
    chunks = re.split(r"""('(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")""", norm)
    shape_parts = []
    for i, chunk in enumerate(chunks):
        if i % 2:
            shape_parts.append("<literal>")
        else:
            shape_parts.append(re.sub(r"(?<![\w.])-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b|\b(?:true|false|True|False|null|None)\b", "<literal>", chunk))
    return generic_custom(text, Assertion(norm, line, strength, "".join(shape_parts), generic_tolerances(text)))


def balanced_end(text: str, start: int, opening: str = "(", closing: str = ")") -> int:
    """Return index of matching delimiter in masked text, or -1."""
    depth = 0
    for i in range(start, len(text)):
        c = text[i]
        if c == opening:
            depth += 1
        elif c == closing:
            depth -= 1
            if depth == 0:
                return i
    return -1


def generic_assertions(code: List[Line], masked: List[Line]) -> List[Assertion]:
    result: List[Assertion] = []
    masked_text = "\n".join(l.text for l in masked)
    offsets = []
    pos = 0
    for l in masked:
        offsets.append(pos)
        pos += len(l.text) + 1
    skip_until = -1
    for idx, line in enumerate(masked):
        if idx <= skip_until:
            continue
        m = ASSERT_GENERIC.search(line.text)
        custom_match = generic_pattern(line.text)[0] if CURRENT.get() else None
        is_custom = custom_match is not None and (m is None or custom_match.start() <= m.start())
        if is_custom:
            m = custom_match
        if not m:
            continue
        # Function definitions and imports are not assertions.
        stripped = line.text.strip()
        if re.match(r"(?:def|function|import|from|class|#include)\b", stripped):
            continue
        if is_custom and re.match(r"(?:async\s+)?(?:def|fn|func)\b|(?:export\s+)?(?:default\s+)?(?:async\s+)?function\b", stripped):
            continue
        text = code[idx].text.strip()
        # Join multiline assertion calls using balanced delimiters.
        local = line.text
        begin = m.start()
        opens = [j for j in range(begin, len(local)) if local[j] == "("]
        if opens and (is_custom or "expect" in m.group(0) or "assert" in m.group(0) or "raises" in m.group(0) or "." in m.group(0)):
            start = offsets[idx] + opens[0]
            end = balanced_end(masked_text, start)
            if end >= 0:
                # Chained Jest matchers: expect(x).not.toEqual(y)
                while True:
                    chain = re.match(r"\s*\.\s*[\w$]+\s*", masked_text[end + 1:end + 200])
                    if not chain:
                        break
                    next_pos = end + 1 + chain.end()
                    if next_pos < len(masked_text) and masked_text[next_pos] == "(":
                        next_end = balanced_end(masked_text, next_pos)
                        if next_end < 0:
                            break
                        end = next_end
                    else:
                        end = next_pos - 1
                last = idx
                while last + 1 < len(offsets) and offsets[last + 1] <= end:
                    last += 1
                if last > idx and last - idx <= 30:
                    pieces = [code[idx].text]
                    pieces.extend(code[k].text.strip() for k in range(idx + 1, last + 1))
                    text = " ".join(p.strip() for p in pieces)
                    skip_until = last
        elif stripped.startswith("assert ") and stripped.endswith("\\"):
            last = idx
            pieces = [stripped[:-1]]
            while last + 1 < len(masked) and last - idx < 30:
                last += 1
                part = code[last].text.strip()
                pieces.append(part[:-1] if part.endswith("\\") else part)
                if not part.endswith("\\"):
                    break
            text = " ".join(pieces)
            skip_until = last
        result.append(generic_assertion(text, line.number))
    return result


def extract_generic(source: List[Line], code: List[Line], masked: List[Line], path: str) -> Extracted:
    result = Extracted()
    suffix = PurePosixPath(path).suffix.lower()
    assertions = generic_assertions(code, masked)
    masked_text = "\n".join(l.text for l in masked)
    code_text = "\n".join(l.text for l in code)
    offsets: List[int] = []
    pos = 0
    for l in masked:
        offsets.append(pos)
        pos += len(l.text) + 1

    import bisect

    def index_at(offset: int) -> int:
        return max(0, bisect.bisect_right(offsets, offset) - 1)

    declarations: List[Tuple[str, int, int]] = []

    def add_decl(name: str, idx: int, end_idx: int) -> None:
        declarations.append((name, idx, max(idx, end_idx)))

    if suffix in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".dart"):
        for m in JS_TEST.finditer(code_text):
            # Ensure the declaration itself is code, not text inside a string.
            if masked_text[m.start():m.start() + 1].strip() == "":
                continue
            paren = code_text.find("(", m.start(), m.end())
            if paren < 0:
                continue
            end = balanced_end(masked_text, paren)
            idx = index_at(m.start())
            add_decl(m.group(1), idx, index_at(end) if end >= 0 else len(source) - 1)
        # Table-driven tests: test.each([...])("name", ...)
        each = re.compile(r"(?<![\w.$])(?:it|test)(?:\.(?:skip|only))?\.each\s*\(")
        for m in each.finditer(masked_text):
            first_end = balanced_end(masked_text, m.end() - 1)
            if first_end < 0:
                continue
            rest = re.match(r"\s*\(\s*" + QUOTE + r"([^'\"\n]*)" + QUOTE, code_text[first_end + 1:])
            if rest:
                second = code_text.find("(", first_end + 1)
                end = balanced_end(masked_text, second)
                add_decl(rest.group(1), index_at(m.start()), index_at(end) if end >= 0 else len(source) - 1)
    else:
        for idx, line in enumerate(masked):
            name = None
            m = None
            if suffix == ".py":
                m = PY_TEST.search(line.text)
            elif suffix == ".go":
                m = GO_TEST.search(line.text)
            elif suffix == ".rb":
                m = RUBY_TEST.search(code[idx].text)
                if not line.text.strip():
                    m = None
            elif suffix == ".rs":
                m = RUST_FN.search(line.text)
                if m:
                    previous = []
                    j = idx - 1
                    while j >= 0 and (not masked[j].text.strip() or masked[j].text.strip().startswith("#[")):
                        previous.append(masked[j].text)
                        j -= 1
                    if not any(re.search(r"#\[(?:test|\w+::test)\b", p) for p in previous):
                        m = None
            else:
                m = re.search(r"\b(?:void|Task|async|fun|func|def)\s+.*?\b(test\w*)\s*\(", line.text, re.I)
                if not m:
                    # Annotated JVM/C# tests can have arbitrary method names.
                    candidate = re.search(r"\b(?:public\s+|private\s+|protected\s+|internal\s+|static\s+|async\s+|override\s+|fun\s+|void\s+|Task\s+)+\s*(?:\w+\s+)?(\w+)\s*\(", line.text)
                    if candidate:
                        j = idx - 1
                        annotated = False
                        while j >= 0 and (not masked[j].text.strip() or masked[j].text.strip().startswith(("@", "["))):
                            if re.search(r"@(?:Test|ParameterizedTest|RepeatedTest)\b|\[(?:Fact|Theory|Test|TestMethod)\b", masked[j].text):
                                annotated = True
                            j -= 1
                        if annotated:
                            m = candidate
            if not m:
                continue
            name = next((g for g in m.groups() if g), None)
            if name is None:
                continue
            end_idx = len(source) - 1
            if suffix == ".py":
                indent = len(line.text) - len(line.text.lstrip())
                # Skip multiline function signatures before looking for dedentation.
                paren = masked_text.find("(", offsets[idx])
                close = balanced_end(masked_text, paren) if paren >= 0 else -1
                signature_end = index_at(close) if close >= 0 else idx
                end_idx = signature_end
                for j in range(signature_end + 1, len(masked)):
                    if not masked[j].text.strip():
                        continue
                    current_indent = len(source[j].text) - len(source[j].text.lstrip())
                    if current_indent <= indent:
                        break
                    end_idx = j
            else:
                brace = masked_text.find("{", offsets[idx] + m.start())
                if brace >= 0:
                    close = balanced_end(masked_text, brace, "{", "}")
                    if close >= 0:
                        end_idx = index_at(close)
            add_decl(name, idx, end_idx)

    declarations.sort(key=lambda d: d[1])
    counts: Dict[str, int] = {}
    occupied = set()
    for name, start, end in declarations:
        unique = name
        if name in counts:
            counts[name] += 1
            unique = "%s [%d]" % (name, counts[name])
        else:
            counts[name] = 1
        selected = [i for i in range(start, end + 1) if i not in occupied]
        numbers = {source[i].number for i in selected}
        unit_assertions = [a for a in assertions if a.line in numbers and a.line not in occupied_lines(source, occupied)]
        occupied.update(selected)
        body_lines = [normalized(code[i].text) for i in selected if code[i].text.strip()]
        # Ignore the declaration line when matching renamed tests.
        signature = "\n".join(body_lines[1:]) if len(body_lines) > 1 else "\n".join(body_lines)
        unit = TestUnit(
            name=unique,
            start=source[start].number,
            line=source[start].number,
            end=source[end].number,
            signature=signature,
            assertions=unit_assertions,
            text=source[start].text.strip(),
        )
        # Recognize simple unconditional early returns and swallowed assertions.
        for k in selected:
            s = masked[k].text.strip()
            if s in ("return", "return;") and any(a.line > source[k].number for a in unit_assertions):
                base_indent = len(source[start].text) - len(source[start].text.lstrip())
                indent = len(source[k].text) - len(source[k].text.lstrip())
                previous = next((masked[j].text.strip() for j in range(k - 1, start - 1, -1) if masked[j].text.strip()), "")
                if suffix != ".py" or indent <= base_indent + 4:
                    if not re.search(r"\b(?:if|else|switch|case)\b.*", previous) or previous.endswith(("{", ";")) or k == start + 1:
                        # Only flag returns at the body's first indentation level.
                        body_indents = [
                            len(source[j].text) - len(source[j].text.lstrip())
                            for j in selected if j > start and masked[j].text.strip() and masked[j].text.strip() not in ("{", "}", "});", "})")
                        ]
                        if body_indents and indent == min(body_indents):
                            unit.issues.append(Issue("TW109", source[k].number, "Control flow exits the test before later assertions.", "early-exit"))
        block = "\n".join(masked[i].text for i in selected)
        for match in re.finditer(r"\bcatch\s*(?:\([^)]*\))?\s*\{\s*\}", block):
            before = block[:match.start()]
            if any(a.line >= source[start].number and a.line <= source[end].number for a in unit_assertions) and "try" in before:
                offset = before.count("\n")
                line_no = source[selected[min(offset, len(selected) - 1)]].number
                unit.issues.append(Issue("TW109", line_no, "An exception handler silently swallows test assertion failures.", "swallowed-exception"))
                break
        if suffix == ".py":
            block_pairs = [(masked[i].text.strip(), source[i].number) for i in selected]
            for j in range(len(block_pairs) - 1):
                if re.fullmatch(r"except(?:\s+(?:Exception|BaseException|AssertionError)(?:\s+as\s+\w+)?)?\s*:", block_pairs[j][0]) and block_pairs[j + 1][0] in ("pass", "return"):
                    unit.issues.append(Issue("TW109", block_pairs[j][1], "An exception handler silently swallows test assertion failures.", "swallowed-exception"))

        # Count static JS table-driven cases.
        first_block_end = offsets[end] + len(masked[end].text) if end < len(masked) else len(masked_text)
        segment_start = offsets[start]
        segment = masked_text[segment_start:first_block_end]
        em = re.search(r"\b(?:it|test)(?:\.(?:skip|only))?\.each\s*\(\s*\[", segment)
        if em:
            begin = em.end() - 1
            close = balanced_end(segment, begin, "[", "]")
            if close >= 0:
                inner = code_text[segment_start + begin + 1:segment_start + close]
                unit.params["each"] = len(split_args(inner))
        result.tests.append(unit)

    assigned = set()
    for t in result.tests:
        for a in t.assertions:
            assigned.add((a.line, id(a)))
    used_ids = {id(a) for t in result.tests for a in t.assertions}
    result.loose = [a for a in assertions if id(a) not in used_ids]

    # Partial diffs can contain a Rust production section; keep only recognizable tests there.
    if suffix == ".rs" and not any(part in ("tests", "test") for part in PurePosixPath(path).parts[:-1]) and not PurePosixPath(path).stem.endswith(("_test", "_tests")):
        result.loose = []
    return result


def occupied_lines(source: List[Line], occupied: set) -> set:
    return {source[i].number for i in occupied}
