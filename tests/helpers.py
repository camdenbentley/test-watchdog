import contextlib
import difflib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from test_watchdog import FileChange, analyze, numbered
from test_watchdog.cli import main


def change(path, before, after, new_path=None):
    old_path = None if before is None else path
    target = None if after is None else (new_path or path)
    status = 'A' if before is None else 'D' if after is None else 'R' if new_path else 'M'
    return FileChange(old_path, target, numbered(before or ''), numbered(after or ''), status=status)


def make_patch(path, before, after, context=3):
    old = (before or '').splitlines(True)
    new = (after or '').splitlines(True)
    return ''.join(difflib.unified_diff(
        old, new,
        fromfile='/dev/null' if before is None else 'a/' + path,
        tofile='/dev/null' if after is None else 'b/' + path,
        n=context,
    ))


class AnalysisCase(unittest.TestCase):
    def scan(self, before, after, path='tests/test_sample.py', options=None):
        return analyze([change(path, before, after)], options=options)

    def codes(self, before, after, path='tests/test_sample.py', options=None):
        return [f.code for f in self.scan(before, after, path, options).findings]


class GitCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'repo'
        self.root.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'Test User')
        self.git('config', 'user.email', 'test@example.com')
        self.git('config', 'commit.gpgsign', 'false')
        self.git('config', 'core.autocrlf', 'false')

    def git(self, *args):
        p = subprocess.run(['git', '-C', str(self.root)] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode:
            raise AssertionError(p.stderr.decode('utf-8', errors='replace'))
        return p.stdout.decode('utf-8', errors='replace')

    def write(self, path, content):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            with open(p, 'w', encoding='utf-8', newline='') as fh:
                fh.write(content)
        return p

    def commit(self):
        self.git('add', '-A')
        self.git('commit', '-q', '--allow-empty', '-m', 'snapshot')
        return self.git('rev-parse', 'HEAD').strip()

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(['-C', str(self.root)] + list(args))
        return code, out.getvalue(), err.getvalue()

    def data(self, *args):
        code, out, err = self.cli('--format', 'json', *args)
        self.assertIn(code, (0, 1), err)
        return json.loads(out)

    def codes(self, *args):
        return [f['code'] for f in self.data(*args)['findings']]


ORIGINAL = '''def test_total():
    assert total([1, 2]) == 3
    assert total([]) == 0


def test_other():
    assert other() == "ok"
'''
