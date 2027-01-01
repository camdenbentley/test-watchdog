"""Classify test files and test automation files."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import List, Optional

from .paths import glob_match

CODE_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts",
    ".go", ".rs", ".java", ".kt", ".kts", ".cs", ".rb", ".php", ".swift",
    ".ex", ".exs", ".scala", ".c", ".cc", ".cpp", ".h", ".hpp", ".dart",
}

CI_PATTERNS = [
    "**/.github/workflows/**", ".github/workflows/**",
    "**/.gitlab-ci.yml", ".gitlab-ci.yml",
    "**/.circleci/**", ".circleci/**",
    "**/.buildkite/**", ".buildkite/**",
    "Jenkinsfile", "**/Jenkinsfile",
    "azure-pipelines.yml", "**/azure-pipelines.yml",
    ".travis.yml", "bitbucket-pipelines.yml",
    "**/package.json", "package.json",
    "**/Makefile", "Makefile", "**/makefile", "makefile", "GNUmakefile",
    "justfile", "Justfile",
    "**/pytest.ini", "pytest.ini",
    "**/tox.ini", "tox.ini",
    "**/setup.cfg", "setup.cfg",
    "**/pyproject.toml", "pyproject.toml",
    "**/jest.config.*", "jest.config.*",
    "**/vitest.config.*", "vitest.config.*",
    "**/vitest.workspace.*", "vitest.workspace.*",
    "**/playwright.config.*", "playwright.config.*",
    "**/karma.conf.*", "karma.conf.*",
    "**/.mocharc*", ".mocharc*",
    "**/.coveragerc", ".coveragerc",
    "**/codecov.yml", "codecov.yml", ".codecov.yml",
    "**/noxfile.py", "noxfile.py",
    "**/*.sh", "*.sh",
    "**/.pre-commit-config.yaml", ".pre-commit-config.yaml",
]


def is_code(path: Optional[str]) -> bool:
    return bool(path and PurePosixPath(path).suffix.lower() in CODE_EXTENSIONS)


def is_ci(path: Optional[str]) -> bool:
    return bool(path and glob_match(path, CI_PATTERNS))


def is_test(path: Optional[str], extra: Optional[List[str]] = None, text: str = "") -> bool:
    if not path:
        return False
    if extra and glob_match(path, extra):
        return True
    p = PurePosixPath(path)
    if not is_code(path):
        return False
    name = p.name
    lower = name.lower()
    stem = p.stem
    if is_ci(path) and lower not in ("conftest.py",):
        return False
    if any(part.lower() in ("fixtures", "__fixtures__", "testdata", "__snapshots__") for part in p.parts[:-1]):
        return False
    if lower == "conftest.py":
        return True
    if re.search(r"\.(test|spec)\.[^.]+$", lower):
        return True
    if stem.lower() in ("test", "tests"):
        return True
    if lower.startswith("test_") or lower.endswith(("_test.py", "_tests.py", "_test.go", "_spec.rb", "_test.rb", "_test.exs", "_test.rs", "_test.dart")):
        return True
    if re.search(r"(Test|Tests|Spec|Specs)$", stem) and p.suffix in (".java", ".kt", ".cs", ".swift", ".scala", ".php"):
        return True
    if any(part.lower() in ("test", "tests", "__tests__", "__test__", "spec", "specs", "e2e") for part in p.parts[:-1]):
        return True
    if p.suffix == ".rs" and re.search(r"#\[(?:test|tokio::test|async_std::test)", text):
        return True
    return False
