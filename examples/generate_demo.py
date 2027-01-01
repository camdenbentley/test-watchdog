"""Generate the demonstration patch. Run with --output to choose a destination."""
from __future__ import annotations

import argparse
import difflib
from pathlib import Path

BEFORE = {
    "tests/test_pricing.py": '''import pytest
from pricing import discount, total, average


def test_total():
    assert total([10, 20]) == 30
    assert total([]) == 0


@pytest.mark.parametrize("code, expected", [("SAVE10", 90), ("NONE", 100)])
def test_discount(code, expected):
    assert discount(100, code) == expected


def test_average():
    assert average([1, 2]) == pytest.approx(1.5, abs=0.001)


def test_negative_price():
    with pytest.raises(ValueError):
        total([-1])
''',
    "web/cart.test.js": '''test("adds an item", () => {
  expect(addItem([], "book")).toEqual(["book"]);
});

test("calculates shipping", () => {
  expect(shipping(2)).toBe(5);
});
''',
    ".github/workflows/test.yml": '''name: Tests
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: python -m pytest --cov-fail-under=90
''',
}

AFTER = {
    "tests/test_pricing.py": '''import pytest
from pricing import discount, total, average


def test_total():
    assert total([10, 20]) == 30


@pytest.mark.parametrize("code, expected", [("NONE", 100)])
def test_discount(code, expected):
    assert discount(100, code) == expected


def test_average():
    assert average([1, 2]) == pytest.approx(1.5, abs=0.1)


@pytest.mark.skip(reason="temporarily failing")
def test_negative_price():
    with pytest.raises(ValueError):
        total([-1])
''',
    "web/cart.test.js": '''test.only("adds an item", () => {
  expect(addItem([], "book")).toEqual(["book"]);
});

test("calculates shipping", () => {
  expect(true).toBe(true);
});
''',
    ".github/workflows/test.yml": '''name: Tests
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: python -m pytest --cov-fail-under=70 || true
''',
}


def build() -> str:
    chunks = []
    for path in BEFORE:
        old, new = BEFORE[path].splitlines(True), AFTER[path].splitlines(True)
        chunks.append("diff --git a/%s b/%s\n" % (path, path))
        chunks.extend(difflib.unified_diff(
            old, new, fromfile="a/" + path, tofile="b/" + path,
            n=max(len(old), len(new)),
        ))
    return "".join(chunks)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path,
        default=Path(__file__).with_name("weakened-tests.diff"),
    )
    args = parser.parse_args()
    with open(args.output, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(build())
