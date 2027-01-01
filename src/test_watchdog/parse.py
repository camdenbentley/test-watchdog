"""Parse unified diffs and Git patches without executing repository code."""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

from .model import FileChange, Line, WatchdogError, split_lines


HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def unquote(value: str) -> str:
    if not value.startswith('"'):
        return value
    raw = bytearray()
    i = 1
    escapes = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
    while i < len(value):
        c = value[i]
        if c == '"':
            return raw.decode("utf-8", errors="replace")
        if c == "\\" and i + 1 < len(value):
            i += 1
            c = value[i]
            if c in "01234567":
                octal = c
                while len(octal) < 3 and i + 1 < len(value) and value[i + 1] in "01234567":
                    i += 1
                    octal += value[i]
                raw.append(int(octal, 8) & 255)
            elif c in escapes:
                raw.append(escapes[c])
            else:
                raw.extend(c.encode("utf-8"))
        else:
            raw.extend(c.encode("utf-8"))
        i += 1
    raise WatchdogError("Unterminated quoted path in diff: " + value)


def header_path(value: str, prefixes: bool) -> Optional[str]:
    # Git appends a tab after paths containing spaces.
    value = value.rstrip("\t") if value.startswith('"') else value.split("\t", 1)[0]
    if value.startswith('"'):
        value = unquote(value)
    if value == "/dev/null":
        return None
    if prefixes and (value.startswith("a/") or value.startswith("b/")):
        return value[2:]
    return value


def git_header_paths(rest: str, prefixes: bool) -> Tuple[str, str]:
    if rest.startswith('"'):
        end = 1
        while end < len(rest):
            if rest[end] == "\\":
                end += 2
                continue
            if rest[end] == '"':
                break
            end += 1
        left, right = rest[:end + 1], rest[end + 2:]
        return header_path(left, prefixes) or "", header_path(right, prefixes) or ""
    if rest.endswith('"'):
        # The second path is quoted; the first is unquoted.
        idx = rest.find(' "')
        if idx != -1:
            left, right = rest[:idx], rest[idx + 1:]
            return header_path(left, prefixes) or "", header_path(right, prefixes) or ""
    # Prefer a split where both sides name the same file.
    candidates = [m.start() for m in re.finditer(" ", rest)]
    for idx in candidates:
        left, right = rest[:idx], rest[idx + 1:]
        if prefixes:
            if left.startswith("a/") and right.startswith("b/") and left[2:] == right[2:]:
                return left[2:], right[2:]
        elif left == right:
            return left, right
    if prefixes:
        idx = rest.find(" b/")
        if idx != -1:
            return header_path(rest[:idx], True) or "", header_path(rest[idx + 1:], True) or ""
    if candidates:
        idx = candidates[0]
        return rest[:idx], rest[idx + 1:]
    raise WatchdogError("Cannot parse Git diff header: " + rest)


def parse_diff(text: str, full_context: bool = False) -> Tuple[List[FileChange], List[str]]:
    lines = split_lines(text)
    result: List[FileChange] = []
    warnings: List[str] = []
    current: Optional[FileChange] = None
    git = False
    prefixes = True
    binary = False
    seen_headers = set()
    i = 0

    def finish() -> None:
        nonlocal current
        if current is not None:
            if binary:
                warnings.append("Skipped binary or unsupported file: " + current.path)
            elif current.status == "A":
                current.old_path = None
                current.complete = True
            elif current.status == "D":
                current.new_path = None
                current.complete = True
            if not binary:
                if full_context and (len(current.hunks) <= 1):
                    for h_old, h_new in current.hunks:
                        if (h_old and h_old[0].number != 1) or (h_new and h_new[0].number != 1):
                            if not (current.status in ("A", "D")):
                                raise WatchdogError(
                                    "--full-context requires one hunk beginning at line 1: " + current.path
                                )
                    current.complete = True
                elif full_context and len(current.hunks) > 1:
                    raise WatchdogError("--full-context requires one hunk per file: " + current.path)
                result.append(current)
        current = None

    while i < len(lines):
        line = lines[i]
        if line.startswith("diff --git "):
            finish()
            rest = line[len("diff --git "):]
            prefixes = not (rest.startswith("--")) 
            # Standard Git diffs use a/ and b/. Handle --no-prefix output too.
            first = rest
            if first.startswith('"'):
                prefixes = first.startswith('"a/')
            else:
                prefixes = first.startswith("a/") and (" b/" in first or ' "b/' in first)
            a, b = git_header_paths(rest, prefixes)
            current = FileChange(a, b, complete=False)
            git = True
            binary = False
            seen_headers = set()
            i += 1
            continue
        if line.startswith("diff --cc ") or line.startswith("diff --combined "):
            raise WatchdogError("Combined merge diffs are not supported; use git diff --no-ext-diff.")
        if line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            if current is None or not git or "---" in seen_headers or current.hunks:
                finish()
                git = False
                binary = False
                left, right = line[4:], lines[i + 1][4:]
                lraw = header_path(left, False)
                rraw = header_path(right, False)
                prefixes = (
                    (lraw is not None and lraw.startswith("a/"))
                    or (rraw is not None and rraw.startswith("b/"))
                ) and (
                    (lraw is None or lraw.startswith("a/"))
                    and (rraw is None or rraw.startswith("b/"))
                )
                current = FileChange(None, None, complete=False)
            current.old_path = header_path(line[4:], prefixes)
            current.new_path = header_path(lines[i + 1][4:], prefixes)
            seen_headers.add("---")
            if current.old_path is None and current.new_path is None:
                raise WatchdogError("Diff has /dev/null on both sides.")
            if current.old_path is None:
                current.status = "A"
            elif current.new_path is None:
                current.status = "D"
            i += 2
            continue

        m = HUNK.match(line)
        if m:
            if current is None:
                raise WatchdogError("Diff hunk without a file header at line %d." % (i + 1))
            old_start, new_start = int(m.group(1)), int(m.group(3))
            old_count = int(m.group(2)) if m.group(2) is not None else 1
            new_count = int(m.group(4)) if m.group(4) is not None else 1
            old: List[Line] = []
            new: List[Line] = []
            i += 1
            while len(old) < old_count or len(new) < new_count:
                if i >= len(lines):
                    raise WatchdogError("Truncated diff hunk for " + current.path)
                h = lines[i]
                if h.startswith("\\"):
                    i += 1
                    continue
                if h == "":
                    # Some mail tools strip the leading space from empty context lines.
                    h = " "
                tag, content = h[0], h[1:]
                if tag not in (" ", "+", "-"):
                    raise WatchdogError("Malformed diff hunk for %s at line %d." % (current.path, i + 1))
                if tag in (" ", "-"):
                    old.append(Line(old_start + len(old), content))
                if tag in (" ", "+"):
                    new.append(Line(new_start + len(new), content))
                if len(old) > old_count or len(new) > new_count:
                    raise WatchdogError("Diff hunk count mismatch for " + current.path)
                i += 1
            while i < len(lines) and lines[i].startswith("\\"):
                i += 1
            current.old.extend(old)
            current.new.extend(new)
            current.hunks.append((old, new))
            continue

        if current is not None and git and not current.hunks:
            if line.startswith("new file mode "):
                current.status = "A"
            elif line.startswith("deleted file mode "):
                current.status = "D"
            elif line.startswith("rename from ") or line.startswith("copy from "):
                current.old_path = unquote(line.split(" from ", 1)[1])
                current.status = "R" if line.startswith("rename") else "C"
            elif line.startswith("rename to ") or line.startswith("copy to "):
                current.new_path = unquote(line.split(" to ", 1)[1])
            elif line == "GIT binary patch":
                binary = True
            elif line.startswith("Binary files ") and line.endswith(" differ"):
                binary = True
            elif line.startswith("new file mode 120000"):
                binary = True
        if current is not None and git and (
            line.startswith("new file mode 120000")
            or line.startswith("deleted file mode 120000")
            or line.startswith("new file mode 160000")
        ):
            binary = True
        if line.startswith("-- ") and current is not None:
            # End of a git format-patch email.
            finish()
            git = False
        i += 1

    finish()
    if not result and not warnings and text.strip():
        raise WatchdogError("Input is not a supported unified diff.")
    return result, warnings
