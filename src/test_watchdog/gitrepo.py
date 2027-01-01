"""Read-only extraction of changes from a Git repository."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .model import FileChange, MAX_BYTES, WatchdogError, numbered


class GitRepo:
    def __init__(self, directory: str = "."):
        self.cwd = Path(directory).resolve()
        if not self.cwd.is_dir():
            raise WatchdogError("Directory does not exist: " + str(self.cwd))
        top = self.run_at(self.cwd, ["rev-parse", "--show-toplevel"])
        self.root = Path(os.fsdecode(top).rstrip("\n")).resolve()

    @staticmethod
    def run_at(cwd: Path, args: List[str], check: bool = True, data: Optional[bytes] = None) -> bytes:
        env = os.environ.copy()
        env["GIT_OPTIONAL_LOCKS"] = "0"
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["LC_ALL"] = "C"
        try:
            p = subprocess.run(
                ["git", "--literal-pathspecs", "-c", "core.fsmonitor=false", "-C", str(cwd)] + args,
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
        except FileNotFoundError as exc:
            raise WatchdogError("Git is required unless --diff is used.") from exc
        if check and p.returncode:
            message = p.stderr.decode("utf-8", errors="replace").strip()
            raise WatchdogError("Git command failed: " + (message or " ".join(args)))
        if not check and p.returncode:
            return b""
        return p.stdout

    def run(self, *args: str, check: bool = True, data: Optional[bytes] = None) -> bytes:
        return self.run_at(self.root, list(args), check=check, data=data)

    def resolve(self, revision: str) -> str:
        if not revision or revision.startswith("-"):
            raise WatchdogError("Invalid revision: " + repr(revision))
        if ".." in revision:
            raise WatchdogError("Use --base and --head instead of a revision range: " + revision)
        out = self.run("rev-parse", "--verify", "--quiet", revision + "^{commit}", check=False)
        value = out.decode("ascii", errors="replace").strip()
        if not value:
            raise WatchdogError("Unknown revision: " + revision)
        return value

    def head_or_none(self) -> Optional[str]:
        out = self.run("rev-parse", "--verify", "--quiet", "HEAD", check=False)
        value = out.decode("ascii", errors="replace").strip()
        if value:
            return value
        # Only an unborn symbolic HEAD is acceptable. Corrupt repositories should fail.
        branch = self.run("symbolic-ref", "-q", "HEAD", check=False).decode().strip()
        if branch:
            refs = self.run("for-each-ref", "--format=%(refname)", branch).decode().splitlines()
            if branch not in refs:
                return None
        raise WatchdogError("Cannot resolve HEAD.")

    def normalize_path(self, value: str) -> str:
        p = Path(value)
        absolute = p if p.is_absolute() else self.cwd / p
        # Do not resolve symlinks: the link itself may be tracked by Git.
        normalized = Path(os.path.abspath(str(absolute)))
        try:
            rel = normalized.relative_to(self.root)
        except ValueError:
            # Allow alternate spellings of the root, such as /tmp on macOS.
            try:
                rel = (normalized.parent.resolve() / normalized.name).relative_to(self.root)
            except ValueError:
                raise WatchdogError("Path is outside the repository: " + value)
        return rel.as_posix()

    def tree(self, revision: Optional[str]) -> Dict[str, Tuple[str, str]]:
        entries: Dict[str, Tuple[str, str]] = {}
        if revision is None:
            return entries
        raw = self.run("ls-tree", "-r", "-z", "--full-tree", revision)
        for item in raw.split(b"\0"):
            if not item:
                continue
            meta, path = item.split(b"\t", 1)
            mode, _, oid = meta.decode("ascii").split()
            entries[os.fsdecode(path)] = (mode, oid)
        return entries

    def index(self) -> Dict[str, Tuple[str, str]]:
        entries: Dict[str, Tuple[str, str]] = {}
        for item in self.run("ls-files", "--stage", "-z").split(b"\0"):
            if not item:
                continue
            meta, path = item.split(b"\t", 1)
            mode, oid, stage = meta.decode("ascii").split()
            if stage != "0":
                raise WatchdogError("Repository has unresolved merge conflicts: " + os.fsdecode(path))
            entries[os.fsdecode(path)] = (mode, oid)
        return entries

    def blobs(self, ids: List[str]) -> Dict[str, bytes]:
        unique = list(dict.fromkeys(ids))
        if not unique:
            return {}
        sizes = self.run(
            "cat-file", "--batch-check",
            data=("\n".join(unique) + "\n").encode("ascii"),
        ).decode("ascii").splitlines()
        allowed = []
        result: Dict[str, bytes] = {}
        for oid, info in zip(unique, sizes):
            parts = info.split()
            if len(parts) != 3:
                raise WatchdogError("Cannot read Git object: " + oid)
            if int(parts[2]) <= MAX_BYTES:
                allowed.append(oid)
        if not allowed:
            return result
        raw = self.run(
            "cat-file", "--batch",
            data=("\n".join(allowed) + "\n").encode("ascii"),
        )
        pos = 0
        for oid in allowed:
            end = raw.index(b"\n", pos)
            header = raw[pos:end].decode("ascii").split()
            size = int(header[2])
            pos = end + 1
            result[oid] = raw[pos:pos + size]
            pos += size + 1
        return result

    def working_file(self, path: str) -> Tuple[Optional[str], Optional[bytes]]:
        full = self.root / path
        # A parent directory may have been replaced by a symlink.
        parent = full.parent
        while parent != self.root and parent != parent.parent:
            if parent.is_symlink():
                return None, None
            parent = parent.parent
        try:
            info = full.lstat()
        except FileNotFoundError:
            return None, None
        except NotADirectoryError:
            return None, None
        if stat.S_ISLNK(info.st_mode):
            return "120000", None
        if stat.S_ISDIR(info.st_mode):
            return "160000", None
        if not stat.S_ISREG(info.st_mode):
            return "special", None
        if info.st_size > MAX_BYTES:
            return "large", None
        try:
            return "100644", full.read_bytes()
        except OSError as exc:
            raise WatchdogError("Cannot read %s: %s" % (path, exc)) from exc

    def changes(
        self,
        base: Optional[str] = None,
        head: Optional[str] = None,
        staged: bool = False,
        merge_base: bool = False,
        include_untracked: bool = False,
        paths: Optional[List[str]] = None,
    ) -> Tuple[List[FileChange], List[str], str]:
        if staged and head:
            raise WatchdogError("--staged and --head cannot be combined.")
        if head and not base:
            raise WatchdogError("--head requires --base.")
        if merge_base and not base:
            raise WatchdogError("--merge-base requires --base.")

        before = self.resolve(base) if base else self.head_or_none()
        after = self.resolve(head) if head else None
        if merge_base and before:
            target = after or self.resolve("HEAD")
            common = self.run("merge-base", before, target, check=False).decode().strip()
            if not common:
                raise WatchdogError("The selected revisions have no merge base.")
            before = common

        selected = [self.normalize_path(p) for p in (paths or [])]
        target_name = after[:12] if after else ("index" if staged else "working tree")
        source = "%s -> %s" % (before[:12] if before else "empty tree", target_name)

        records: List[Tuple[str, str, str, Optional[str], Optional[str]]] = []
        if before is None:
            if staged:
                names = list(self.index())
            else:
                # Compare the working tree, including only tracked files by default.
                self.index()  # fail on unmerged entries
                names = [
                    os.fsdecode(x)
                    for x in self.run("ls-files", "-z").split(b"\0")
                    if x
                ]
            for name in dict.fromkeys(names):
                records.append(("A", "000000", "100644", None, name))
        else:
            args = [
                "diff", "--raw", "-z", "--no-abbrev", "--find-renames",
                "--no-ext-diff", "--no-textconv", "--no-color",
            ]
            if staged:
                args += ["--cached", before]
            elif after:
                args += [before, after]
            else:
                args += [before]
            args += ["--"]
            raw = self.run(*args).split(b"\0")
            i = 0
            while i < len(raw):
                item = raw[i]
                i += 1
                if not item:
                    continue
                meta = item.decode("ascii").split()
                if len(meta) != 5 or not meta[0].startswith(":"):
                    raise WatchdogError("Unexpected output from git diff.")
                old_mode, new_mode = meta[0][1:], meta[1]
                status = meta[4][0]
                first = os.fsdecode(raw[i])
                i += 1
                if status in ("R", "C"):
                    second = os.fsdecode(raw[i])
                    i += 1
                    records.append((status, old_mode, new_mode, first, second))
                elif status == "A":
                    records.append((status, old_mode, new_mode, None, first))
                elif status == "D":
                    records.append((status, old_mode, new_mode, first, None))
                elif status == "U":
                    raise WatchdogError("Repository has unresolved merge conflicts: " + first)
                else:
                    records.append(("M", old_mode, new_mode, first, first))

        old_tree = self.tree(before) if records else {}
        if after:
            new_tree = self.tree(after) if records else {}
        elif staged:
            new_tree = self.index()
        else:
            new_tree = {}

        if include_untracked:
            if staged or after:
                raise WatchdogError("--include-untracked cannot be combined with --staged or --head.")
            untracked = self.run("ls-files", "--others", "--exclude-standard", "-z").split(b"\0")
            existing = {r[4] for r in records}
            for raw_path in untracked:
                if raw_path:
                    name = os.fsdecode(raw_path)
                    if name not in existing:
                        records.append(("A", "000000", "100644", None, name))

        def selected_path(path: Optional[str]) -> bool:
            if not selected:
                return True
            if path is None:
                return False
            return any(s == "." or path == s or path.startswith(s + "/") for s in selected)

        records = [r for r in records if selected_path(r[3]) or selected_path(r[4])]
        blob_ids: List[str] = []
        for _, _, _, old_path, new_path in records:
            if old_path and old_path in old_tree:
                mode, oid = old_tree[old_path]
                if mode in ("100644", "100755"):
                    blob_ids.append(oid)
            if new_path and new_path in new_tree:
                mode, oid = new_tree[new_path]
                if mode in ("100644", "100755"):
                    blob_ids.append(oid)
        blobs = self.blobs(blob_ids)

        changes: List[FileChange] = []
        warnings: List[str] = []

        def git_content(tree: Dict[str, Tuple[str, str]], path: str) -> Tuple[bool, bytes]:
            entry = tree.get(path)
            if entry is None:
                return False, b""
            mode, oid = entry
            if mode not in ("100644", "100755") or oid not in blobs:
                return False, b""
            return True, blobs[oid]

        for status, _, _, old_path, new_path in records:
            display = new_path or old_path or ""
            ok = True
            old_data = b""
            new_data = b""
            if old_path is not None:
                ok, old_data = git_content(old_tree, old_path)
            if new_path is not None:
                if after or staged:
                    new_ok, new_data = git_content(new_tree, new_path)
                else:
                    mode, content = self.working_file(new_path)
                    if mode is None and before is None:
                        continue  # tracked in index but removed from an unborn working tree
                    new_ok = content is not None
                    new_data = content or b""
                ok = ok and new_ok
            if not ok or b"\0" in old_data or b"\0" in new_data:
                warnings.append("Skipped binary, non-regular, or oversized file: " + display)
                continue
            try:
                old_text = old_data.decode("utf-8-sig")
                new_text = new_data.decode("utf-8-sig")
            except UnicodeDecodeError:
                warnings.append("Skipped non-UTF-8 file: " + display)
                continue
            if status == "C":
                # A copied file is an addition; its original remains in place.
                changes.append(FileChange(None, new_path, [], numbered(new_text), status="A"))
            else:
                changes.append(
                    FileChange(old_path, new_path, numbered(old_text), numbered(new_text), status=status)
                )
        return changes, warnings, source
