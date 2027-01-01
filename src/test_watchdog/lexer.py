"""Lightweight, line-preserving removal of comments and string contents."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import List, Tuple

from .model import FileChange, Line

HASH_EXTENSIONS = {
    ".py", ".pyi", ".rb", ".sh", ".bash", ".zsh", ".yml", ".yaml",
    ".toml", ".ini", ".cfg", ".pl", ".r", ".ex", ".exs",
}
HASH_NAMES = {
    "Makefile", "makefile", "GNUmakefile", "justfile", "Justfile",
    ".coveragerc", ".gitlab-ci.yml",
}
BACKTICK = chr(96)


def strip_source(text: str, path: str) -> Tuple[str, str, str]:
    """Return uncommented code, code with masked strings, and comments only."""
    suffix = PurePosixPath(path).suffix.lower()
    name = PurePosixPath(path).name
    code = list(text)
    masked = list(text)
    comments = ["\n" if c == "\n" else " " for c in text]

    def blank(arr: List[str], start: int, end: int) -> None:
        for k in range(start, end):
            if arr[k] != "\n":
                arr[k] = " "

    def comment(start: int, end: int) -> None:
        blank(code, start, end)
        blank(masked, start, end)
        for k in range(start, end):
            comments[k] = text[k]

    hash_comments = suffix in HASH_EXTENSIONS or name in HASH_NAMES
    slash_comments = not hash_comments and suffix != ".json"
    if suffix == ".php":
        hash_comments = True

    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if hash_comments and c == "#":
            if suffix == ".py" or i == 0 or text[i - 1].isspace() or suffix in (".rb", ".toml", ".ini", ".cfg"):
                end = text.find("\n", i)
                if end < 0:
                    end = n
                comment(i, end)
                i = end
                continue
        if slash_comments and text.startswith("//", i):
            end = text.find("\n", i)
            if end < 0:
                end = n
            comment(i, end)
            i = end
            continue
        if slash_comments and text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
            comment(i, end)
            i = end
            continue
        if c in ("'", '"', BACKTICK):
            if suffix == ".rs" and c == "'":
                char = False
                if i + 2 < n and text[i + 1] != "\\" and text[i + 2] == "'":
                    char = True
                elif i + 1 < n and text[i + 1] == "\\":
                    close = text.find("'", i + 2, min(n, i + 12))
                    char = close >= 0
                if not char:
                    i += 1
                    continue
            triple = suffix == ".py" and text.startswith(c * 3, i)
            delim = c * 3 if triple else c
            i += len(delim)
            content_start = i
            multiline = triple or c == BACKTICK
            while i < n:
                if text[i] == "\\":
                    i = min(n, i + 2)
                    continue
                if text.startswith(delim, i):
                    break
                if not multiline and text[i] == "\n":
                    break
                i += 1
            blank(masked, content_start, i)
            if text.startswith(delim, i):
                i += len(delim)
            continue
        i += 1
    return "".join(code), "".join(masked), "".join(comments)


View = Tuple[List[Line], List[Line], List[Line]]


def clean(lines: List[Line], path: str) -> View:
    output = []
    for part in strip_source("\n".join(line.text for line in lines), path):
        split = part.split("\n") if lines else []
        output.append([Line(original.number, value) for original, value in zip(lines, split)])
    return output[0], output[1], output[2]


def views(change: FileChange) -> Tuple[View, View]:
    old_path = change.old_path or change.path
    new_path = change.new_path or change.path
    if change.complete or not change.hunks:
        return clean(change.old, old_path), clean(change.new, new_path)
    acc_old: Tuple[List[Line], List[Line], List[Line]] = ([], [], [])
    acc_new: Tuple[List[Line], List[Line], List[Line]] = ([], [], [])
    for h_old, h_new in change.hunks:
        a = clean(h_old, old_path)
        b = clean(h_new, new_path)
        for k in range(3):
            acc_old[k].extend(a[k])
            acc_new[k].extend(b[k])
    return acc_old, acc_new
