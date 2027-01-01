"""Path glob matching."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import List, Optional


@lru_cache(maxsize=512)
def compile_glob(pattern: str) -> re.Pattern:
    p = pattern
    if p.startswith("./"):
        p = p[2:]
    if p.endswith("/"):
        p += "**"
    out = []
    i = 0
    while i < len(p):
        c = p[i]
        if p.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif p.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[" and p.find("]", i + 2) != -1:
            end = p.find("]", i + 2)
            chars = p[i + 1:end]
            negate = chars.startswith(("!", "^"))
            if negate:
                chars = chars[1:]
            escaped = "".join(
                ch if ch == "-" else "\\" + ch if ch in "\\]^[" else ch
                for ch in chars
            )
            out.append("[" + ("^/" if negate else "") + escaped + "]")
            i = end + 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("".join(out))


def glob_match(path: Optional[str], patterns: List[str]) -> bool:
    if path is None:
        return False
    for pattern in patterns:
        try:
            if compile_glob(pattern).fullmatch(path):
                return True
        except re.error:
            if path == pattern:
                return True
    return False
