"""Bounded, local ripgrep diagnostics for a case-sensitive literal search."""

import math
import os
import re
import stat
import string
import subprocess
import sys
import time
from contextlib import ExitStack
from contextvars import ContextVar
from functools import partial
from heapq import nsmallest
from itertools import chain, groupby, islice
from pathlib import Path
from queue import Empty, SimpleQueue
from tempfile import TemporaryDirectory
from threading import Event, Thread
from typing import Literal, TypedDict

_cancel_search = ContextVar[Event | None]("cancel_search", default=None)
_OUTPUT_LIMIT = 4 * 1024 * 1024
_PROCESS_LIMIT = 64
# Starting a process takes several times longer on Windows.
_PROBE_SECONDS = 0.5 if os.name == "nt" else 0.25
_CANDIDATE_LIMIT = 8
_ARG_LIMIT = 24_000
_GLOB_LIMIT = 1024 * 1024
_METADATA = ("--iglob" if os.name == "nt" else "--glob", "!**/.git")
_IGNORE_MARKERS = (".rgignore", ".ignore", ".gitignore", ".git")
_CONTROL_NAMES = set(map(Path, _IGNORE_MARKERS))
_IS_RESERVED = getattr(os.path, "isreserved", lambda name: Path(name).is_reserved())
_LIST = ("--files", "--null")
_SCAN = ("--no-mmap", "--null", "--max-depth", "0")
_EXAMPLE_LIMIT = 3
_NESTED_LIMIT = 256
# Amortize temporary config files and a local inventory over many paths.
_LARGE_TREE = 512
_INVALID_UTF8 = "Some searched text is invalid UTF-8. Check the encoding and retry with a UTF-8 copy."

SkipKind = Literal["ignored", "hidden", "binary", "excluded"]


class IgnoreRule(TypedDict):
    source: str
    line: int
    pattern: str


class SkippedPath(TypedDict):
    path: str
    kind: SkipKind
    is_dir: bool
    rule: IgnoreRule | None


class ExplainReport(TypedDict):
    status: Literal["matched", "no_match", "no_files", "missing_path", "partial", "error"]
    detail: str
    files_searched: int | None
    skipped_paths: list[SkippedPath]
    coverage_complete: bool


class _Matches:
    def __init__(self):
        self.case_hit = False
        self.glob_hit = False
        self.glob_incomplete = False
        self.probe_path = None
        self.variant = None
        self.ignore_parse_error = False
        self.ripgrep_error = None
        self.encoding_note = None
        self.limit = None
        self.skipped_counts = {}
        self.count = 0
        self.paths = []

    def add(self, base, hits):
        # Each batch has distinct paths. Hidden candidates are deferred to a separate pass.
        self.count += len(hits)
        self.paths = nsmallest(_EXAMPLE_LIMIT, chain(self.paths, (base / p for p in hits)))


class _Incomplete(Exception):
    pass


class _UnsupportedRipgrep(_Incomplete):
    """An incompatible listing cannot invalidate a previously verified hit."""


class _Limit(_Incomplete):
    """Fixed, path-free budget messages safe for the agent reply."""


class _TimeLimit(_Limit):
    pass


class _ConfigUnavailable(Exception):
    pass


class _OutputLimit(_Limit):
    def __init__(self, out, budget):
        super().__init__("Search exceeded its ripgrep output limit.")
        self.records = out[:out.rfind(b"\0", 0, budget) + 1]


class _FilterLimit(_Limit):
    pass


class _IgnoreParseError(_Incomplete):
    pass


def _record_incomplete(matches, exc):
    # Keep confirmed rule failures even if a later search phase hits a limit.
    if matches is not None and isinstance(exc, _IgnoreParseError):
        matches.ignore_parse_error = True
    if matches is not None and isinstance(exc, _Limit):
        matches.limit = str(exc)


# rg reports malformed rules as warnings on an otherwise successful listing.
# Require whole records, including the control filename and line number. Reject
# ambiguous paths (embedded colons/newlines), mixed errors and unknown formats.
_IGNORE_WARNING = re.compile(
    rb"(?:rg: )?\.[\\/](?:[^:/\\\r\n]+[\\/])*(?:\.(?:gitignore|ignore|rgignore)|\.git[\\/]info[\\/]exclude)"
    rb": line [1-9][0-9]*: error parsing glob '[^\r\n]*': [^\r\n]+"
)


def _rg_path():
    name = "rg.exe" if os.name == "nt" else "rg"
    for directory in map(Path, os.get_exec_path()):
        path = directory / name
        if directory.is_absolute() and path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def _git_head(path):
    # Don't follow a replacement link or block if a FIFO replaces the file.
    def opener(name, flags):
        return os.open(name, flags | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))

    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        with open(path, "rb", buffering=0, opener=opener) as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return False
            head = file.read(80)
    except OSError:
        return False
    return head.startswith(b"ref: refs/") or re.fullmatch(
        rb"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})(?:\r?\n)?", head
    ) is not None


class _Ripgrep:
    def __init__(self, deadline, executable):
        self.stop = _cancel_search.get()
        self.metadata = {}
        self.deadline = deadline
        self.left = _OUTPUT_LIMIT
        self.runs = _PROCESS_LIMIT
        self.scan_incomplete = False
        if not executable:
            raise ValueError("ripgrep (rg) must be available on PATH.")
        self.command = (os.path.abspath(executable), "--no-config", "--no-follow", "--threads=1")

    def in_metadata(self, directory):
        # Cache each directory across listings. A checkout inside a bare
        # repository starts a new source tree, even below a metadata folder.
        pending = []
        while directory not in self.metadata:
            self.remaining()
            pending.append(directory)
            parent = os.path.dirname(directory)
            if directory == parent:
                break
            directory = parent
        inside = self.metadata.get(directory, False)
        for path in reversed(pending):
            if inside:
                inside = not os.path.exists(os.path.join(path, ".git"))
            elif (os.path.lexists(os.path.join(path, "HEAD"))
                  and not os.path.exists(os.path.join(path, ".git"))):
                root = Path(path)
                inside = ((root / "objects").is_dir() and (root / "refs").is_dir()
                          and (root / "config").is_file() and _git_head(root / "HEAD"))
            self.metadata[path] = inside
        return inside

    def remaining(self):
        if self.stop is not None and self.stop.is_set():
            raise _Limit("Search cancelled.")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _TimeLimit("Search exceeded its time limit.")
        return remaining

    def _long_listing(self, cwd, args):
        # Keep glob precedence. Each line is one --glob= argument, including
        # any leading # or whitespace in the pattern. Never load user config.
        flags, it = [], iter(args)
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "globs"
            with config.open("w", encoding="utf-8", newline="\n") as out:
                for arg in it:
                    if arg != "--glob":
                        flags.append(arg)
                        continue
                    glob = next(it)
                    if not glob.isprintable() or glob.rstrip() != glob:
                        raise _FilterLimit("Cannot encode directory filters as single-line globs.")
                    out.write(f"--glob={glob}\n")
            return self.run(cwd, *flags, config=config)

    def run(self, cwd, *args, config=None, candidate=None):
        self.remaining()
        if not self.runs:
            raise _Limit("Search exceeded its ripgrep process limit.")
        size = _arg_size((*self.command, *args))
        if size > _ARG_LIMIT:
            if config is None and args[:2] == _LIST and "--glob" in args:
                if size > _GLOB_LIMIT:
                    raise _FilterLimit("Search scope exceeded the command-line size limit.")
                return self._long_listing(cwd, args)
            raise _Limit("Search scope exceeded the command-line size limit.")
        command = self.command[:1] if args == ("--version",) else self.command
        env = None
        if config is not None:
            command = tuple(arg for arg in command if arg != "--no-config")
            env = dict(os.environ, RIPGREP_CONFIG_PATH=str(config))
        self.runs -= 1
        # Reserve output for verification while the candidate reader is live.
        budget = self.left if candidate is None else self.left // 2
        out, err = bytearray(), bytearray()
        with subprocess.Popen((*command, *args), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            finished = SimpleQueue()

            def wait(operation):
                # Both queue and OS waits have platform-specific upper bounds.
                # Poll only cancellable searches while waiting on a silent child.
                interval = 0.05 if self.stop is not None else 86400
                while True:
                    try:
                        return operation(timeout=min(self.remaining(), interval))
                    except (Empty, subprocess.TimeoutExpired):
                        continue

            def read(pipe, dst, limit):
                try:
                    with pipe:
                        if candidate is None or dst is err:
                            dst.extend(pipe.read(limit + 1))
                        else:
                            for _ in range(_CANDIDATE_LIMIT):
                                line = pipe.readline(limit + 1 - len(dst))
                                dst.extend(line)
                                if not line.endswith(b"\n"):
                                    break
                                finished.put(line[:-1])
                except BaseException as exc:
                    finished.put(exc)
                else:
                    finished.put(None)

            readers = []
            self.left -= budget
            try:
                # Readers own their pipes. If tree cleanup fails, closing a
                # busy buffered stream in Popen.__exit__ would block again.
                stdout, stderr = proc.stdout, proc.stderr
                proc.stdout = proc.stderr = None
                for args in ((stdout, out, budget), (stderr, err, min(8192, budget))):
                    reader = Thread(target=read, args=args, daemon=True)
                    reader.start()
                    readers.append(reader)
                # React to either pipe without waiting for the other to close.
                pending = 2
                seen = 0
                while pending:
                    item = wait(finished.get)
                    if isinstance(item, bytes):
                        seen += 1
                        if candidate(item) or seen == _CANDIDATE_LIMIT:
                            break
                        continue
                    if item is not None:
                        raise item
                    pending -= 1
                    if len(out) + len(err) > budget or len(err) > 8192:
                        break
                else:
                    wait(proc.wait)
            finally:
                try:
                    if proc.poll() is None:
                        if os.name == "nt":
                            from .runner import _kill_windows_tree
                            _kill_windows_tree(proc)
                        proc.kill()
                finally:
                    # Early stops can leave both readers draining. A wrapper's
                    # child may hold a pipe open, so never wait indefinitely.
                    for reader in readers:
                        reader.join(timeout=0.05)
                    if not any(reader.is_alive() for reader in readers):
                        self.left = max(0, self.left + budget - len(out) - len(err))
            if len(out) + len(err) > budget or len(err) > 8192:
                raise _OutputLimit(out, budget)
            return proc.returncode, out, err


def _arg_size(args):
    return len(os.fsencode(subprocess.list2cmdline(args))) + 2 * len(args)


def _path(path):
    path = Path(path).absolute()
    current = Path(path.anchor)
    for part in path.parts[1:]:
        if os.name == "nt" and (":" in part or _IS_RESERVED(part)):
            raise ValueError("Search paths must refer to regular filesystem entries.")
        current /= part
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("Search paths cannot traverse symbolic links or reparse points.")
    return path.resolve(strict=True)


def _walk_root(directory, workspace=None):
    # Start above applicable ignore rules so an explicit path cannot bypass an ignored parent.
    root = directory
    for parent in (directory, *directory.parents):
        if (parent / ".git").exists():
            return parent
        if any((parent / name).exists() for name in _IGNORE_MARKERS):
            root = parent
        if parent == workspace:
            break
    return root


def _literal_glob(name):
    return "".join(f"[{char}]" if char in "[]{}*?," else r"\\" if char == "\\" else char
                   for char in name)


def _prune(parts):
    # Only exclusions here. A positive glob would override ripgrep's ignore rules.
    prefix = "/"
    for part in parts:
        alt = []
        for i, char in enumerate(part):
            head = _literal_glob(part[:i])
            alt.append(head + "[!" + (r"\\" if char == "\\" else char) + "]*")
            if head:
                alt.append(head)
        literal = _literal_glob(part)
        yield "--glob"
        yield "!" + prefix + "{" + ",".join((*alt, literal + "?*")) + "}"
        prefix += literal + "/"


def _names(output):
    return {Path(name) for name in os.fsdecode(bytes(output)).split("\0") if name}


# Exact stderr from rg 0.7.1 and 0.10.0. Versions 11.0.1 and 11.0.2
# append one more newline. Extra diagnostics must keep the original failure.
_REJECT_CONFIG = (
    b"error: Found argument '--no-config' which wasn't expected, or isn't valid in this context\n"
    b"\n"
    b"USAGE:\n"
    b"    \n"
    b"    rg [options] PATTERN [path ...]\n"
    b"    rg [options] [-e PATTERN ...] [-f FILE ...] [path ...]\n"
    b"    rg [options] --files [path ...]\n"
    b"    rg [options] --type-list\n"
    b"\n"
    b"For more information try --help\n"
)
_REJECT_REQUIRE_GIT = (
    b"error: Found argument '--no-require-git' which wasn't expected, or isn't valid in this context\n"
    b"\tDid you mean --no-ignore-parent?\n"
    b"\n"
    b"USAGE:\n"
    b"    \n"
    b"    rg [OPTIONS] PATTERN [PATH ...]\n"
    b"    rg [OPTIONS] [-e PATTERN ...] [-f PATTERNFILE ...] [PATH ...]\n"
    b"    rg [OPTIONS] --files [PATH ...]\n"
    b"    rg [OPTIONS] --type-list\n"
    b"    command | rg [OPTIONS] PATTERN\n"
    b"\n"
    b"For more information try --help\n"
)
_REJECTIONS = (_REJECT_CONFIG, _REJECT_REQUIRE_GIT, _REJECT_REQUIRE_GIT + b"\n")
_MISSING_COMMONDIR = re.compile(rb"(?:.*[\\/])?commondir: .* \(os error 2\)")


def _check_ripgrep_version(rg, cwd, err):
    lines = err.splitlines()
    if err not in _REJECTIONS and not (lines and all(map(_MISSING_COMMONDIR.fullmatch, lines))):
        return
    try:
        code, out, _ = rg.run(cwd, "--version")
    except (OSError, _Incomplete):
        return
    version = re.match(rb"ripgrep ([0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5})(?=\s|$)", out)
    if code == 0 and version and tuple(map(int, version[1].split(b"."))) < (12, 0, 1):
        raise _UnsupportedRipgrep(f"Found ripgrep {version[1].decode()}. Install ripgrep 12.0.1 or later.")


def _files(rg, cwd, *args, paths=(".",)):
    code, out, err = rg.run(cwd, *_LIST, *args, *_METADATA, "--", *paths)
    if err.startswith((b"error parsing glob", b"rg: error parsing glob")):
        raise ValueError("Invalid ripgrep glob.")
    if code not in (0, 1) or err:
        message = "Ripgrep could not enumerate the scope or read its ignore rules."
        if code in (0, 1) and "--no-ignore" not in args and all(
            _IGNORE_WARNING.fullmatch(line) for line in err.splitlines()
        ):
            raise _IgnoreParseError(message)
        _check_ripgrep_version(rg, cwd, err)
        raise _Incomplete(message)
    files = (cwd / name for name in os.fsdecode(bytes(out)).split("\0") if name)
    return {p for p in files if not rg.in_metadata(os.path.dirname(p))}


def _selected(rg, target, directory, glob, workspace=None):
    glob_args = ("--glob", glob) if glob is not None else ()
    if directory:
        return _files(rg, target, "--no-ignore", *glob_args)
    if glob is None:
        return {target}
    cwd = workspace or Path.cwd().resolve()
    base = cwd if target.is_relative_to(cwd) else target.parent
    return _files(rg, base, "--no-ignore", "--hidden", *glob_args,
                  *_prune(target.relative_to(base).parts)) & {target}


def _hidden(path):
    return path.name.startswith(".") or (os.name == "nt" and path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN)


def _workspace_walk(rg, root, target, hidden, glob=None, candidates=None):
    """Read parent rules within the workspace, including explicit re-inclusions."""
    parts = target.relative_to(root).parts
    opts = ("--no-require-git",)
    if hidden:
        # A positive glob overrides ignore rules. Keep this eligibility check independent.
        return _files(rg, root, "--hidden", *opts, *_prune(parts))
    # Exclusions apply below the target, never to the target or its ancestors.
    if parts and glob and not glob.startswith("#"):
        prefix = "/" + "/".join(map(_literal_glob, parts)) + "/"
        if glob.startswith("!"):
            glob = "!" + prefix + ("" if "/" in glob.removesuffix("/") else "**/") + glob[1:]
        elif "/" in glob:
            glob = prefix + glob
    if glob:
        opts = ("--glob", glob, *opts)

    def walk(*extra):
        if candidates is not None:
            return _restricted(rg, root, target, candidates, *opts, *extra)
        return _files(rg, root, *opts, *extra, *_prune(parts))

    # Naming a hidden directory makes its ancestors visible, not its hidden children.
    # These low-priority rules contain only depths, never workspace names or contents.
    depths = [i for i in range(1, len(parts) + 1) if _hidden(root.joinpath(*parts[:i]))]
    if not depths:
        return walk()
    with TemporaryDirectory() as tmp:
        rules = Path(tmp) / "parents"
        rules.write_text("".join("!" + "/*" * i + "/\n" for i in depths), encoding="ascii")
        return walk("--ignore-file", str(rules))


def _nested_inclusions(rg, outer, root, target, hidden, eligible, glob, possible):
    """Replay ambiguous names when the outer Git walk prunes the entire nested repo."""
    from .evidence_rules import _read_small, _regular, _stat

    # Inventory names without interpreting rules yet. An inner .gitignore may
    # unhide a file, or prune a whole directory before its rules should be read.
    if possible is None:
        glob_args = ("--glob", glob) if glob else ()
        possible = _files(rg, target, "--no-ignore", "--hidden", *glob_args) if target.is_dir() else {target}
    elif glob:
        possible = _restricted(rg, target, target, possible, "--no-ignore", "--hidden", "--glob", glob)
    missing = possible - eligible
    if not missing:
        return set()
    if len(missing) > _NESTED_LIMIT:
        raise _Limit("Too many ambiguous nested paths.")
    # Ripgrep must combine ancestor .ignore rules with *only* the inner Git rules.
    # Recreate just that hierarchy using empty files and bounded, regular rule files.
    with TemporaryDirectory() as tmp:
        tree, seen = Path(tmp), set()
        for p in missing:
            rg.remaining()
            stub = tree / p.relative_to(outer)
            stub.parent.mkdir(parents=True, exist_ok=True)
            stub.touch()
            for parent in p.parents:
                if parent in seen or not parent.is_relative_to(outer):
                    break
                rg.remaining()
                seen.add(parent)
                dst = tree / parent.relative_to(outer)
                rules = [".ignore", ".rgignore"]
                if parent.is_relative_to(root):
                    rules.append(".gitignore")
                    git = parent / ".git"
                    if meta := _stat(git):
                        if not _regular(meta, stat.S_ISDIR):
                            raise _Incomplete("Unsupported nested Git metadata.")
                        (dst / ".git").mkdir(exist_ok=True)
                        if info := _stat(git / "info"):
                            if not _regular(info, stat.S_ISDIR):
                                raise _Incomplete("Unsupported Git exclude directory.")
                            rules.append(".git/info/exclude")
                for name in rules:
                    path = parent / name
                    info = _stat(path)
                    if info is None:
                        continue
                    data = _read_small(path, info)
                    if data is None or len(data) > rg.left:
                        raise _Limit("Cannot verify nested ignore rules within the search budget.")
                    rg.left -= len(data)
                    (dst / name).parent.mkdir(exist_ok=True)
                    (dst / name).write_bytes(data)
        found = _workspace_walk(rg, tree, tree / target.relative_to(outer), hidden, glob)
        return missing & {outer / p.relative_to(tree) for p in found}


def _workspace_paths(rg, root, outer, target, hidden, glob=None, candidates=None, *, matches=None):
    # A child-only walk loses parent negations. A parent-only walk may prune
    # a nested repository via Git rules that stop at its boundary.
    eligible = _workspace_walk(rg, root, target, hidden, glob, candidates)
    incomplete = False
    if outer is not None:
        inherited = _workspace_walk(rg, outer, target, hidden, glob, candidates)
        try:
            eligible |= inherited or _nested_inclusions(rg, outer, root, target, hidden, eligible, glob, candidates)
        except (OSError, _Incomplete) as exc:
            _record_incomplete(matches, exc)
            # Still search verified files. A miss cannot be conclusive.
            incomplete = True
    if root == target and outer is None:
        return eligible, incomplete
    return {p for p in eligible if p.is_relative_to(target)}, incomplete


def _parents(target, files):
    parents = set()
    for path in files:
        parent = path.parent
        while parent not in parents and parent.is_relative_to(target):
            parents.add(parent)
            parent = parent.parent
    return parents


def _suffix(glob):
    return glob[1:] if glob and re.fullmatch(r"\*\.[a-zA-Z0-9_]+", glob) else None


def _has_extension_file(target, glob):
    # One regular child proves the unfiltered glob nonempty. Leave recursive
    # walks, errors and other glob syntax to the normal quiet probe.
    suffix = _suffix(glob)
    if suffix:
        try:
            with os.scandir(target) as entries:
                for entry in islice(entries, 32):
                    if not entry.name.endswith(suffix) or os.path.normcase(entry.name) == ".git":
                        continue
                    if entry.is_file(follow_symlinks=False):
                        return True
        except OSError:
            pass
    return False


def _positive_files(rg, target, eligible, glob):
    # A literal extension needs no second listing of each visible parent.
    suffix = _suffix(glob)
    if suffix:
        eligible = {p for p in eligible if p.name.endswith(suffix)}
        if os.name != "nt":
            depth = len(target.parts)
            pending = {p for p in eligible if any(part.startswith(".") for part in p.parts[depth:-1])}
            return eligible - pending, pending
    # Naming a directory explicitly bypasses hidden filtering. Defer those
    # candidates to the workspace walk, which can verify parent negations.
    hidden = {p for p in _parents(target, eligible) - {target} if _hidden(p)}
    pending = {p for p in eligible if not hidden.isdisjoint(p.parents)} if hidden else set()
    if suffix:
        return eligible - pending, pending
    parents = {p.parent for p in eligible - pending}
    # List direct children of approved parents in batches. No ignored sibling
    # tree can fill the output buffer before content search.
    flags = ("--no-ignore", "--max-depth", "1", "--glob", glob)
    limit = _ARG_LIMIT - _arg_size((*rg.command, *_LIST, *flags, *_METADATA, "--"))
    named = set()
    for batch in _batches(parents, target, limit):
        named.update(_files(rg, target, *flags, paths=batch))
    return eligible & named, pending


def _restricted(rg, root, target, eligible, *flags):
    """Walk only directories leading to already eligible files."""
    if not eligible:
        return set()
    opts = list(_prune(target.relative_to(root).parts))
    if target.is_dir():
        # Keep the paths to eligible files. Prune all sibling directories before
        # ripgrep loads their ignore files, even when VCS filtering is disabled.
        parents = _parents(target, eligible)
        size = _arg_size((*rg.command, *_LIST, *flags, *opts, *_METADATA, "--", "."))
        for parent in parents:
            with os.scandir(parent) as entries:
                for entry in entries:
                    rg.remaining()
                    path = parent / entry.name
                    if path in parents or entry.name == ".git" or not entry.is_dir(follow_symlinks=False):
                        continue
                    # The directory suffix also keeps ripgrep from trimming literal trailing spaces.
                    rule = "!/" + "/".join(map(_literal_glob, path.relative_to(root).parts)) + "/"
                    size += _arg_size(("--glob", rule)) + 2
                    if size > _GLOB_LIMIT:
                        raise _FilterLimit("Too many directory filters.")
                    opts.extend(("--glob", rule))
    return eligible & _files(rg, root, *flags, *opts)


def _outer_group(rg, outer, parent, candidates, flags):
    # Stay rooted above the ignore rules. A positive glob or an explicit
    # path would override exclusions. Prune child directories before rg
    # reads their rules, then exclude non-candidates at this depth.
    # Avoid paying for a failed scan when permissions already require singles.
    if not all(os.access(path, os.R_OK) for path in candidates):
        raise _Incomplete("Group contains an unreadable file.")
    parts = parent.relative_to(outer).parts
    prefix = "!" + "/*" * len(parts) + "/"
    opts = [*_prune(parts), "--glob", prefix + "*/"]
    size = _arg_size((*rg.command, *_LIST, *flags, *opts, *_METADATA, "--", "."))
    # Bound compilation work as well as scan size, even for very short names.
    siblings = 0
    with os.scandir(parent) as entries:
        for entry in entries:
            rg.remaining()
            if entry.is_dir(follow_symlinks=False) or parent / entry.name in candidates:
                continue
            siblings += 1
            if siblings > 256:
                raise _FilterLimit("Too many sibling filters.")
            rule = prefix + _literal_glob(entry.name)
            size += _arg_size(("--glob", rule)) + 2
            if size > _GLOB_LIMIT or rule.rstrip() != rule or re.search(r"[\ud800-\udfff]", rule):
                raise _FilterLimit("Too many sibling filters.")
            opts.extend(("--glob", rule))
    return _files(rg, outer, *flags, *opts)


def _batches(files, base, limit, *, config=False):
    # Prefix even a path named '-' so ripgrep always opens a file instead of stdin.
    if config:
        names = (os.sep.join((".", *p.parts[len(base.parts):])) for p in sorted(files, key=str))
    else:
        names = ("." + os.sep + os.fspath(p.relative_to(base)) for p in sorted(files))
    yield from _name_batches(names, limit, config)


def _name_batches(names, limit, config):
    batch, used = [], 0
    for name in names:
        size = len(name.encode("utf-8")) + 1 if config else _arg_size((name,)) + 1
        if size > limit:
            raise _Limit("A search path exceeded the command-line size limit.")
        if used + size > limit:
            yield batch
            batch, used = [], 0
        batch.append(name)
        used += size
    if batch:
        yield batch


def _run_scan(rg, base, flags, paths, use_config):
    # Stats prevent --quiet from stopping at the first match.
    stats = () if flags[0] == "--quiet" else ("--stats",)
    with ExitStack() as stack:
        config = None
        if use_config:
            # Keep any stats marker with the paths to detect ignored configs.
            try:
                tmp = stack.enter_context(TemporaryDirectory())
                config = Path(tmp) / "paths"
                config.write_text("\n".join((*stats, *paths)), encoding="utf-8", newline="\n")
            except OSError as exc:
                raise _ConfigUnavailable from exc
        args = (*flags, "--") if use_config else (*stats, *flags, "--", *paths)
        return rg.run(base, *_SCAN, "--max-count", "1", *args, config=config)


def _scan_files(rg, base, flags, paths, use_config):
    """Return name records, clean exit and batch coverage for a filename-only scan."""
    try:
        code, out, err = _run_scan(rg, base, flags, paths, use_config)
    except (_Incomplete, OSError):
        rg.scan_incomplete = True
        raise

    # Explicit directories are skipped at depth zero. The stats suffix
    # follows the last NUL, so even a filename containing newlines is safe.
    names, _, stats = out.rpartition(b"\0")
    count = re.search(rb"(?m)^(\d+) files searched\r?$", stats)
    clean = code in (0, 1) and not err
    full = count is not None and int(count[1]) == len(paths)
    rg.scan_incomplete |= not clean or not full
    if use_config and not count:
        raise _ConfigUnavailable
    return names, clean, full


def _check_encoding(rg, base, names, use_config, config_failed):
    # A Unicode regex spans a whole line only if every byte decodes.
    flags = ("--text", "--invert-match", "--line-regexp", "--files-with-matches", "-e", ".*")
    limit = _ARG_LIMIT - _arg_size((*rg.command, *_SCAN, *flags, "--")) - 128
    use_config = use_config and not config_failed
    if not use_config:
        batches = list(_name_batches(names, limit, False))
        # Even small grouped scans can leave too few launches for argv.
        if len(batches) > rg.runs and not config_failed and sys.getfilesystemencoding() == "utf-8":
            use_config = all(name.isprintable() and not name[-1].isspace() for name in names)
    if use_config:
        batches = _name_batches(names, _GLOB_LIMIT, True)
    for batch in batches:
        out, clean, full = _scan_files(rg, base, flags, batch, use_config)
        rg.remaining()
        if not clean or not full:
            raise _Incomplete("Incomplete UTF-8 scan.")
        if out:
            return _INVALID_UTF8
    return None


def _classify(rg, base, batch, use_config):
    # Print only binary names in large batches. On read errors require
    # positive evidence of text before accepting any matches.
    # With --stats, consume the rest of the line once even on invalid UTF-8.
    nul = r"(?-u)\x00.*"
    clean = True
    if use_config:
        flags = ("--text", "--files-with-matches", "-e", nul)
        out, clean, full = _scan_files(rg, base, flags, batch, use_config)
        if clean and full:
            excluded = _names(out)
            binary_names = {"." + os.sep + str(p) for p in excluded}
            paths = [name for name in batch if name not in binary_names]
            if len(batch) - len(paths) != len(excluded):
                raise _Incomplete("Unexpected binary file names.")
            return paths, excluded, True

    flags = ("--text", "--files-without-match", "-e", nul)
    out, verified, full = _scan_files(rg, base, flags, batch, use_config)
    text = _names(out)
    paths = [name for name in batch if Path(name) in text]
    excluded = set(map(Path, batch)) - text if full else set()
    return paths, excluded, clean and verified


_VARIANT_NOTE = "Possible variant with different spacing, quotes or name style."
_NAME_BREAK = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|(?<=[^\W_])[_-](?=[^\W_])")


def _variant_regex(pattern):
    # Short names and punctuation alone give too many unrelated candidates.
    if len(pattern) > 4096 or sum(c.isalnum() for c in pattern) < 8:
        return None
    # Outer whitespace is optional. Never consume a preceding blank line.
    text = pattern.strip()
    # Insert possible whitespace only at common formatting boundaries.
    spaced = re.sub(r"(?<=[(:,=])(?=\S)|(?<=\S)(?=[=(])", " ", text)
    parts = []
    for token in re.findall(r"""\s+|['"]|[^\s'"]+""", spaced):
        if token.isspace():
            parts.append(r"\s*")
        elif token in ("'", '"'):
            parts.append("""["']""")
        else:
            parts.append(r"[_-]?".join(map(re.escape, _NAME_BREAK.split(token))))
    regex = "".join(parts)
    if regex == re.escape(pattern):
        return None
    # A single hyphen joins words. A double dash can start an option.
    # Treat every edge except ASCII punctuation as part of a name.
    delimiters = string.punctuation.replace("_", "")
    if text[0] not in delimiters:
        regex = r"(?m:^|[^\w\n-]|(?:^|[^\w\n])-)" + regex
    if text[-1] not in delimiters:
        regex += r"(?m:$|[^\w\n-]|-(?:$|[^\w\n]))"
    return regex


def _variant_location(rg, base, batches, regex):
    # Reuse only classified text names. Never walk the directory a second time.
    if len(batches) == 1:
        paths, config = batches[0]
    else:
        paths = [name for batch, _ in batches for name in batch]
        config = (sys.getfilesystemencoding() == "utf-8" and
                  all(name.isprintable() and not name[-1].isspace() for name in paths))
        if config and sum(len(name.encode()) + 1 for name in paths) > _GLOB_LIMIT:
            return None
    # Replace even a multiline match with a constant. No source line or
    # matched bytes are needed to point an agent to its starting line.
    multiline = ("--multiline",) if r"\s*" in regex else ()
    flags = ("--with-filename", "--line-number", "--only-matching", "--replace=X",
             "--ignore-case", *multiline, "-e", regex)
    code, out, err = _run_scan(rg, base, flags, paths, config)
    rg.remaining()
    if code or err:
        return None
    name, _, record = out.partition(b"\0")
    line = re.match(rb"([1-9][0-9]{0,18}):X\r?\n", record)
    filename = os.fsdecode(bytes(name))
    if line and filename in paths:
        file = _path(base / filename)
        if file.is_relative_to(base) and file.is_file():
            return file, int(line[1])


def _hit_without_glob(rg, root, outer, target, eligible, literal, limit, listing):
    # Bound path decoding and sorting between deadline checks.
    rg.left = min(rg.left, 128 * 1024)
    # Reuse the ignore-aware listing in bounded chunks. A hidden name
    # might be explicitly re-included, so only a normal walk can rule it out.
    if listing is not None:
        hidden = set()
        names = iter(listing)
        while chunk := list(islice(names, 1024)):
            visible = set()
            for path in chunk:
                rg.remaining()
                if path in eligible:
                    continue
                parent = path
                while parent != root and not _hidden(parent):
                    parent = parent.parent
                if parent == root:
                    visible.add(path)
                else:
                    hidden.add(path)
            if _first_hit(rg, target, visible, literal, limit):
                return True
        if not hidden:
            return False
    visible, incomplete = _workspace_paths(rg, root, outer, target, False)
    if incomplete:
        raise _Incomplete("Incomplete glob check.")
    if listing is not None:
        visible.intersection_update(hidden)
    visible.difference_update(eligible)
    if outer is not None:
        visible = _restricted(rg, outer, target, visible, "--hidden", "--no-ignore-vcs")
    return _first_hit(rg, target, visible, literal, limit)


def _first_hit(rg, base, files, literal, limit):
    for batch in _batches(files, base, limit):
        paths, _, clean = _classify(rg, base, batch, False)
        if not clean or rg.scan_incomplete:
            raise _Incomplete("Incomplete binary check.")
        if paths:
            code, _, err = _run_scan(rg, base, ("--quiet", *literal), paths, False)
            rg.remaining()
            if err or code not in (0, 1):
                raise _Incomplete("Incomplete literal check.")
            if code == 0:
                return True
    return False


# Folders that Git keeps in a bare repository, next to possible linked worktrees.
_GIT_FOLDERS = {"branches", "hooks", "info", "lfs", "logs", "modules", "objects", "rebase-apply", "rebase-merge", "refs",
                "reftable", "remotes", "rr-cache", "sequencer", "svn", "worktrees"}


def _outside_exclusions(rg, workspace, threads):
    # A filename-only walk finds even ignored HEAD markers before rg opens
    # any candidates. Never search if the inventory was incomplete.
    hidden = ("--glob", "!**/.*")
    code, out, err = rg.run(workspace, *_LIST, threads, "--no-ignore", "--hidden", "--iglob", "HEAD", *hidden, "--", ".")
    if err or code not in (0, 1):
        raise _Incomplete("Incomplete Git metadata check.")
    exclusions = list(hidden)
    for name in _names(out):
        folder = workspace / name.parent
        if not rg.in_metadata(str(folder)) or rg.in_metadata(str(folder.parent)):
            continue
        # Keep other folders. They can be or contain linked worktrees.
        with os.scandir(folder) as entries:
            for entry in entries:
                rg.remaining()
                if not entry.is_dir(follow_symlinks=False) or entry.name in _GIT_FOLDERS and not os.path.lexists(
                        os.path.join(entry.path, ".git")):
                    exclusions.extend(("--glob", "!/" + "/".join(map(_literal_glob, (*name.parent.parts, entry.name)))))
    return exclusions


def _outside_pattern(pattern, case_flag, multiline):
    # Never cut a name in two, but let "run(" match "run(x". This tests both
    # sides of each edge, so only rg decides what belongs to a word.
    # Old rg versions reject an escaped space, so write whitespace as a code.
    text = "".join(rf"\x{{{ord(c):x}}}" if c.isspace() else re.escape(c) for c in pattern)
    return (case_flag, *multiline, "-e", r"(?m:^|\b|[^\w\n])" + text + r"(?m:$|\b|[^\w\n])")


def _hit_outside_path(rg, workspace, target, glob, pattern_flags, limit, safe_path):
    rg.remaining()
    if workspace != workspace.parent:
        rg.metadata.setdefault(str(workspace.parent), False)
    rg.left = min(rg.left, 128 * 1024)
    flags = ("--glob", glob) if glob else ()
    # A type honors ignores but can select dotfiles. Exclude those separately.
    if glob and not glob.startswith(("!", "#")):
        flags = ("--type-add", "probe:" + glob, "--type", "probe")
    exclude = "!/" + "/".join(map(_literal_glob, target.relative_to(workspace).parts))
    found = None

    def verify(raw):
        nonlocal found
        # rg flushes newline records immediately but buffers NULs. A filename
        # can contain newlines, so verify even the literal on the exact path.
        rel = Path(os.fsdecode(raw))
        if rel.anchor or ".." in rel.parts or not rel.name or not safe_path(rel.as_posix()):
            return False
        path = workspace / rel
        try:
            if path.is_relative_to(target) or _path(path) != path or not path.is_file():
                return False
        except (OSError, ValueError):
            return False
        if rg.in_metadata(str(path.parent)):
            return False
        if path not in _files(rg, workspace, "--no-require-git", *exclusions, *_prune(rel.parts)):
            return False
        # An explicit retry applies its glob separately and can start at a nested checkout.
        if path not in _selected(rg, path, False, glob, workspace):
            return False
        root = _walk_root(path.parent, workspace)
        if root != workspace and path not in _workspace_walk(rg, root, path, True):
            return False
        if not _first_hit(rg, path.parent, {path}, pattern_flags, limit):
            return False
        found = rel.as_posix()
        return True

    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    threads = f"--threads={min(4, cpus or 1)}"
    exclusions = _outside_exclusions(rg, workspace, threads)
    rg.run(workspace, "--no-require-git", threads, "--line-buffered", "--files-with-matches",
           "--no-mmap", *pattern_flags, *flags, "--glob", exclude, *exclusions, "--", ".", candidate=verify)
    return found


def _inventory(rg, target, suffix, known, *, hidden=False):
    # Count only additional names. Hidden exclusions have their own allowance
    # and are collected after the visible verdict and examples are known.
    files = set()
    known_names = set(map(str, known))
    prefix = len(os.fsencode(target))
    left = _OUTPUT_LIMIT
    stack = [str(target)]
    while stack:
        parent = stack.pop()
        with os.scandir(parent) as entries:
            for entry in entries:
                rg.remaining()
                if os.path.normcase(entry.name) == ".git" or entry.is_symlink():
                    continue
                attrs = entry.stat(follow_symlinks=False).st_file_attributes if os.name == "nt" else 0
                if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                included = suffix and entry.name.endswith(suffix)
                dot = entry.name.startswith(".") or attrs & stat.FILE_ATTRIBUTE_HIDDEN
                if dot and not (hidden or included):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif (not suffix or included) and entry.is_file(follow_symlinks=False):
                    if entry.path in known_names or rg.in_metadata(parent):
                        continue
                    left -= len(os.fsencode(entry.path)) - prefix + 2
                    if left < 0:
                        raise _Limit("Search exceeded its inventory limit.")
                    files.add(Path(entry.path))
    return files


def _skip(base, path, kind, *, is_dir=False) -> SkippedPath:
    return {"path": path.relative_to(base).as_posix(), "kind": kind, "is_dir": is_dir, "rule": None}


def _sample(base, selected, skipped, binaries, remaining):
    # Group a wholly skipped subtree when it contains multiple ignored files or
    # starts at a dot directory where hidden filtering skipped its descendants.
    # Reuse each directory's Path across siblings and both grouping passes.
    parents = {}
    depth = len(base.parts)

    def ancestors(path):
        while len(path.parts) > depth + 1:
            key = path.parts[:-1]
            if key not in parents:
                parents[key] = path.parent
            path = parents[key]
            yield path

    dirs = {}
    if skipped:
        for path in selected:
            remaining()
            if Path(path.name) in _CONTROL_NAMES:
                continue
            kind = skipped.get(path)
            for parent in ancestors(path):
                size, prev = dirs.get(parent, (0, kind))
                dirs[parent] = size + 1, kind if kind == prev else None

    examples = {"ignored": set(), "hidden": set(), "binary": {(p, False) for p in binaries}}
    for path, kind in skipped.items():
        remaining()
        if Path(path.name) in _CONTROL_NAMES:
            continue
        representative = path
        for parent in ancestors(path):
            size, group = dirs[parent]
            if kind == group and (parent.name.startswith(".") if kind == "hidden" else size > 1):
                representative = parent
        examples[kind].add((representative, representative != path))

    # Give each observed reason a place before taking more examples of the same kind.
    ranked = [(kind, nsmallest(_EXAMPLE_LIMIT, items, key=lambda item: item[0].as_posix()))
              for kind, items in examples.items()]
    return [_skip(base, paths[i][0], kind, is_dir=paths[i][1])
            for i in range(_EXAMPLE_LIMIT) for kind, paths in ranked if i < len(paths)][:_EXAMPLE_LIMIT]


def _attribute(rg, root, base, examples):
    if not rg.runs or not (root / ".git").exists():
        return
    paths = {}
    for item in examples:
        if item["kind"] != "ignored":
            continue
        path = base / item["path"]
        parents = chain((path,), path.parents) if item["is_dir"] else path.parents
        for parent in parents:
            rg.remaining()
            if parent == root:
                paths[path] = item
                break
            if (parent / ".git").exists():
                # A rule in the nested repository cannot explain a parent walk
                # pruning that repository before its own rules were loaded.
                break
    if paths:
        from .evidence_rules import git_rules

        rg.runs -= 1
        for path, rule in git_rules(paths, root, rg.remaining).items():
            paths[path]["rule"] = rule


def _result(status, detail, files_searched=None, *, skipped_paths=(), coverage_complete=False) -> ExplainReport:
    return {"status": status, "detail": detail, "files_searched": files_searched,
            "skipped_paths": list(skipped_paths), "coverage_complete": coverage_complete}


def _skip_note(ignored, hidden, binary):
    notes = [f"{count} {kind}" for kind, count in (("ignored", ignored), ("hidden", hidden), ("binary", binary))
             if count]
    return " Files skipped (" + ", ".join(notes) + ")." if notes else ""


def explain(pattern, path=".", glob=None, *, timeout=5.0) -> ExplainReport:
    """Explain a local search. Literal matching excludes ignored files and links.
    Git metadata detection can read up to 80 bytes from a regular `HEAD` file even when it is ignored.

    Directories use directory-relative globs and ripgrep's default hidden-file rules
    unless a positive glob selects hidden entries.
    A file glob is relative to the current directory if it contains the file, otherwise
    to the file's parent. Ignore rules also apply to explicitly named files. Git
    metadata is excluded, and .gitignore applies even without a Git repository.

    files_searched counts eligible text files searched, including empty files. NUL
    bytes after ripgrep's default decoding indicate binary data. Ignored or binary
    inputs in the selected scope make a miss partial. A miss that could match
    non-ASCII text also requires UTF-8 validation. Default hidden filtering
    retains its original search status. A confirmed text match takes precedence
    over exclusions and interruptions. The count is unknown if the eligible search
    is interrupted.

    skipped_paths contains up to three observed examples, relative to the requested
    directory or the explicit file's parent, with POSIX separators. Ignored paths
    failed the ignore-aware selection, hidden paths were omitted by the default
    hidden filter, binary files contained NUL bytes, and an excluded explicit file
    failed the requested glob. Directory examples represent skipped descendants.
    Git metadata, links and ignore control files are omitted from examples. A rule
    is optional and, when verified, gives its repository-relative POSIX source,
    one-based line number and pattern. coverage_complete indicates that the engine
    finished exclusion accounting within the requested scope, including binary
    classification. It can be true when some files were skipped and false when a
    match and search count are known. Optional rule attribution does not affect it.

    One deadline covers all phases, with a shared 4 MiB ripgrep output budget and
    at most 64 process invocations. Coverage describes the files observed
    during the search, which can change while the search is running.
    """
    return _explain(pattern, path, glob, timeout=timeout, executable=_rg_path())


def _explain(pattern, path, glob, *, timeout, executable, workspace=None, matches=None, ignore_case=False,
             cli_counts=None):
    started = time.monotonic()
    matched = False
    searched = ignored = hidden = binary = 0
    target = None
    count = None
    examples, binaries = [], []
    try:
        path = os.fspath(path)
        if (not isinstance(pattern, str) or not isinstance(path, str) or not path
                or glob is not None and not isinstance(glob, str)
                or any("\0" in value for value in (pattern, path, glob or ""))):
            raise ValueError("Expected a literal pattern, nonempty path and optional glob without NUL bytes.")
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("Timeout must be a finite nonnegative number of seconds.")
        target = _path(path)
        if workspace is not None and not target.is_relative_to(workspace):
            raise ValueError("Search path is outside the workspace.")
        directory = target.is_dir()
        if not directory and not target.is_file():
            raise ValueError("Search path must be a regular file or directory.")
        if Path(".git") in map(Path, target.parts):
            return _result("no_files", "Git metadata is outside the search scope.", 0, coverage_complete=True)
        rg = _Ripgrep(started + timeout, executable)
        if workspace is not None:
            # Walk applicable rules inside the workspace explicitly, independent of the host cwd.
            rg.command += ("--no-ignore-parent", "--no-ignore-global")
        base = target if directory else target.parent
        root = _walk_root(base, workspace)
        glob_args = ("--glob", glob) if glob is not None else ()
        explicit = not directory or bool(glob and not glob.startswith(("!", "#") if workspace else "!"))
        if not directory and rg.in_metadata(str(base)):
            return _result("no_files", "Git metadata is outside the search scope.", 0, coverage_complete=True)
        scope = set()
        if not directory:
            scope = _selected(rg, target, False, glob, workspace)
        elif workspace is None:
            scope = _files(rg, target, "--no-require-git", *glob_args)
        elif explicit and not _has_extension_file(target, glob):
            # A quiet name-only probe can prove a glob empty without printing
            # every unrelated filename. Include hidden and ignored candidates.
            code, _, err = rg.run(target, *_LIST, "--quiet", "--no-ignore", "--no-require-git",
                                  "--hidden", *glob_args, *_METADATA, "--", ".")
            if code == 1 and not err:
                return _result("no_files", "No files were selected by the requested scope.", 0, coverage_complete=True)
        outer = None
        if (scope or workspace is not None) and (root / ".git").exists():
            outer = next((p for p in reversed(root.parents)
                          if workspace is None or p.is_relative_to(workspace)
                          if (p / ".ignore").is_file() or (p / ".rgignore").is_file()), None)
        incomplete = False
        pending = set()
        listing = None
        if workspace is not None:
            eligible, incomplete = _workspace_paths(
                rg, root, outer, target, explicit, glob if directory else None, matches=matches
            )
            if not directory:
                eligible &= scope
            else:
                if explicit:
                    if outer is None:
                        listing = eligible
                    eligible, pending = _positive_files(rg, target, eligible, glob)
                scope |= eligible
        elif scope and (explicit or root != target):
            # A positive glob or an explicit target can override an ignore. Require
            # membership in an independent ignore-aware walk before reading file contents.
            allowed = _files(rg, root, "--no-require-git", "--hidden",
                             *_prune(target.relative_to(root).parts))
            eligible = scope & allowed
        else:
            # Outer verification narrows eligible in place. Keep scope for skip accounting.
            eligible = scope.copy()

        multiline = ("--multiline",) if "\n" in pattern else ()
        case_flag = "--ignore-case" if ignore_case else "--case-sensitive"
        literal = ("--fixed-strings", case_flag, *multiline, "-e", pattern)
        limit = _ARG_LIMIT - _arg_size((*rg.command, *_SCAN, "--files-with-matches", *literal, "--")) - 128

        # Unicode simple case folding includes long s and the Kelvin sign.
        check_utf8 = not pattern.isascii() or (ignore_case and any(c in "sSkK" for c in pattern))
        text_names = []
        # Ripgrep may know newer Unicode case pairs than this Python.
        probe_case = matches is not None and not ignore_case and (
            not pattern.isascii() or pattern.lower() != pattern.upper()
        )
        probe_batches = []
        filter_reason = None
        used_fallback = False

        def record_binary(excluded):
            nonlocal binary, binaries, examples
            binary += len(excluded)
            names = (base / name for name in excluded if Path(name.name) not in _CONTROL_NAMES)
            binaries = nsmallest(_EXAMPLE_LIMIT, chain(binaries, names), key=Path.as_posix)
            examples = [_skip(base, name, "binary") for name in binaries]

        large = directory and len(eligible) >= _LARGE_TREE and root == target and outer is None
        suffix = _suffix(glob)
        compact = large and (glob is None or suffix is not None)
        # Fall back to argv for names that config would split, trim or fail to decode.
        use_config = large and sys.getfilesystemencoding() == "utf-8" and all(
            str(p).isprintable() and not p.name[-1].isspace() for p in chain(eligible, pending)
        )

        group_hits = set()

        def confirm(paths, out, grouped):
            nonlocal matched
            # Require exact argv names, including the relative path prefix.
            hits = set(os.fsdecode(bytes(out)).split("\0"))
            hits.discard("")
            confirmed = hits.intersection(paths)
            if confirmed:
                matched = True
                if matches is not None:
                    matches.add(base, confirmed - group_hits)
                    if grouped:
                        group_hits.update(confirmed)
            return confirmed == hits

        def scan(batch, *, grouped=False, config=False):
            nonlocal incomplete, searched
            paths, excluded, classified = _classify(rg, base, batch, config)
            if not classified:
                if grouped:
                    raise _Incomplete("Incomplete binary check.")
                incomplete = True
            elif not grouped and not config:
                record_binary(excluded)
            clean = classified
            if paths:
                flags = ("--files-with-matches", *literal)
                try:
                    out, ok, full = _scan_files(rg, base, flags, paths, config)
                except _OutputLimit as exc:
                    confirm(paths, exc.records, grouped)
                    raise
                clean &= confirm(paths, out, grouped)
                clean &= ok and full
                if grouped and not clean:
                    raise _Incomplete("Incomplete literal search.")
                searched += len(paths)
                if check_utf8 and not matched:
                    text_names.extend(paths)
                if not matched:
                    probe_batches.append((paths, config))
                incomplete |= not clean
            if grouped or (config and classified):
                record_binary(excluded)
            return clean

        def fallback(files, flags, reason):
            nonlocal filter_reason, incomplete
            # Finish the first probe before planning ahead. Grow only on success:
            # a failed group adds at most one listing and two scans before retry.
            for parent, paths in groupby(sorted(files), key=lambda p: p.parent):
                size = 1
                while group := list(islice(paths, size)):
                    if size > 1:
                        group_hits.clear()
                        try:
                            candidates = set(group)
                            allowed = candidates & _outer_group(rg, outer, parent, candidates, flags)
                            excluded = candidates - allowed
                            if any(not p.is_file() for p in excluded):
                                raise _Incomplete("Candidate vanished.")
                            batches = list(_batches(allowed, base, limit))
                            if len(batches) > 1:
                                raise _FilterLimit("Group exceeds argument limit.")
                            if batches:
                                scan(batches[0], grouped=True)
                        except (_Incomplete, OSError):
                            size = 1
                        else:
                            files.difference_update(excluded)
                            size = min(16, size * 2)
                            continue
                    for path in group:
                        rg.remaining()
                        try:
                            verified = _restricted(rg, outer, path, {path}, *flags)
                        except _FilterLimit as exc:
                            filter_reason = exc if matches is not None else reason
                            continue
                        if not verified:
                            if path.is_file():
                                files.discard(path)
                            else:
                                incomplete = True
                        elif not scan(next(_batches(verified, base, limit))):
                            size = 1
                            continue
                        if len(group) == 1:
                            size = 2

        def verified_batches(files):
            nonlocal used_fallback
            # A Git boundary resets Git rules, but outer ripgrep rules still apply.
            if files and outer is not None:
                flags = ("--hidden", "--no-ignore-vcs")
                try:
                    files.intersection_update(_restricted(rg, outer, target, files, *flags))
                except _FilterLimit as exc:
                    used_fallback = True
                    fallback(files, flags, exc)
                    return
            yield from _batches(files, base, _GLOB_LIMIT if use_config else limit, config=use_config)

        def batches():
            nonlocal incomplete
            # A positive glob already selects matching dotfiles in visible folders.
            yield from verified_batches(eligible)
            if pending:
                recovered, partial = _workspace_paths(
                    rg, root, outer, target, False, glob, pending, matches=matches
                )
                incomplete |= partial
                recovered &= pending
                yield from verified_batches(recovered)
                scope.update(recovered)
                eligible.update(recovered)

        config_failed = False
        for batch in batches():
            if not config_failed:
                try:
                    scan(batch, config=use_config)
                    continue
                except _ConfigUnavailable:
                    config_failed = True
            # Remaining config batches can also exceed the argv cap.
            for small in _batches((base / name for name in batch), base, limit):
                scan(small)
        if incomplete:
            raise _Incomplete("Ripgrep could not read or search all eligible files.")
        if filter_reason:
            raise filter_reason
        count = searched
        if rg.scan_incomplete:
            raise _Incomplete("Incomplete file scan.")
        # Count excluded names after searching so a large ignored tree cannot hide a verified hit.
        if compact:
            selected = scope | _inventory(rg, target, suffix, scope)
        else:
            selected = scope | _selected(rg, target, directory, glob) if directory else scope
        skipped = dict.fromkeys(selected - eligible, "ignored")
        ignored = len(skipped)
        # The search verdict is known. Extra evidence can use only the remaining budget.
        extra_detail = ""
        try:
            examples = _sample(base, selected, skipped, binaries, rg.remaining)
            if directory:
                if compact:
                    inventory = _inventory(rg, target, suffix, selected, hidden=True)
                else:
                    inventory = _files(rg, target, "--no-ignore", "--hidden", *glob_args)
                all_selected = inventory | selected
                hidden_paths = {p for p in all_selected - selected if Path(p.name) not in _CONTROL_NAMES}
                if hidden_paths:
                    # A local rule can unhide a name below a workspace exclusion.
                    # This last pass only refines the explanation, never eligibility.
                    if workspace is not None and root != target:
                        local = _restricted(rg, target, target, hidden_paths, "--no-require-git", *glob_args)
                        selected.update(local)
                        skipped.update(dict.fromkeys(local, "ignored"))
                        ignored += len(local)
                        hidden_paths -= local
                    skipped.update(dict.fromkeys(hidden_paths, "hidden"))
                    examples = _sample(base, all_selected, skipped, binaries, rg.remaining)
                hidden = len(hidden_paths)
            elif not selected and Path(target.name) not in _CONTROL_NAMES:
                examples = [_skip(base, target, "excluded")]
            rg.remaining()
        except (_Incomplete, OSError) as exc:
            _record_incomplete(matches, exc)
            if used_fallback and not matched:
                raise _Incomplete(str(exc)) from exc
            extra_detail = f" Exclusion examples incomplete: {exc}"
    except (FileNotFoundError, NotADirectoryError):
        if target is None:
            return _result("missing_path", "The requested path does not exist.", 0)
        detail = "The search scope changed during the search." + _skip_note(ignored, hidden, binary)
        return _result("matched" if matched else "partial", detail, count, skipped_paths=examples)
    except _Incomplete as exc:
        if isinstance(exc, _UnsupportedRipgrep) and not matched:
            if matches is not None:
                matches.ripgrep_error = str(exc)
            return _result("error", str(exc), skipped_paths=examples)
        _record_incomplete(matches, exc)
        detail = f"Found a literal match. {exc}" if matched else str(exc)
        return _result("matched" if matched else "partial", detail + _skip_note(ignored, hidden, binary), count,
                       skipped_paths=examples)
    except OSError as exc:
        status = "matched" if matched else "partial" if count is not None else "error"
        return _result(status, str(exc) + _skip_note(ignored, hidden, binary), count, skipped_paths=examples)
    except (ValueError, TypeError) as exc:
        return _result("error", str(exc), skipped_paths=examples)

    if cli_counts is not None and not extra_detail:
        # Use the same totals as _skip_note, including ignored rule files absent from examples.
        cli_counts.update(ignored=ignored, hidden=hidden, binary=binary)
    if matches is not None and not extra_detail:
        # The inventory includes eligible files and rule files omitted from examples.
        inventory = all_selected if directory else selected
        matches.skipped_counts = {"hidden or ignored": len(inventory) - len(eligible), "binary": binary}
    if workspace is None and not extra_detail and any(item["kind"] == "ignored" for item in examples):
        try:
            _attribute(rg, root, base, examples)
        except (_Incomplete, OSError):
            pass  # Optional provenance can run out of time after exclusions are accounted for.
    if (matches is not None and workspace is not None and target != workspace and not matched and not extra_detail
            and not (glob and ("/" in glob or "\\" in glob))):
        # Defer the walk until the agent has checked for higher priority hints.
        outside = _outside_pattern(pattern, case_flag, multiline)
        matches.probe_path = partial(_hit_outside_path, rg, workspace, target, glob, outside, limit)
    if not selected:
        rg.deadline = min(rg.deadline, time.monotonic() + _PROBE_SECONDS)
        detail = "No files were selected by the requested scope." + _skip_note(ignored, hidden, binary)
        return _result("no_files", detail + extra_detail, 0, skipped_paths=examples, coverage_complete=not extra_detail)

    encoding_note = None
    detail = "Found no literal match in the searched text files." if searched else "No eligible text files were searched."
    if matched:
        detail = "Found a literal match."
    elif text_names and extra_detail:
        encoding_note = "Text encoding could not be checked."
        extra_detail += " " + encoding_note
        if matches is not None:
            matches.encoding_note = " ".join(filter(None, (encoding_note, matches.limit)))
    elif text_names:
        try:
            encoding_note = _check_encoding(rg, base, text_names, use_config, config_failed)
        except (_Incomplete, _ConfigUnavailable, OSError) as exc:
            encoding_note = "Text encoding could not be checked."
            if isinstance(exc, _Limit):
                encoding_note += f" {exc}"
        if encoding_note:
            extra_detail = " " + encoding_note
            if matches is not None:
                matches.encoding_note = encoding_note
    # Try the original scope first and share one deadline across optional checks.
    probe_glob = (matches is not None and directory and searched and explicit
                  and "/" not in glob and "\\" not in glob and glob != "*")
    if (probe_batches or matches is not None) and not matched and not extra_detail:
        rg.deadline = min(rg.deadline, time.monotonic() + _PROBE_SECONDS)
        try:
            case_failed = False
            case_batches = probe_batches if probe_case else ()
            for paths, config in case_batches:
                # No ordered output is needed for this existence check.
                threads = ("--threads=4",) if len(paths) >= _LARGE_TREE else ()
                flags = ("--quiet", *threads, "--fixed-strings", "--ignore-case", *multiline, "-e", pattern)
                code, _, err = _run_scan(rg, base, flags, paths, config)
                rg.remaining()
                if err or code != 1:
                    matches.case_hit = code == 0 and not err
                    case_failed = not matches.case_hit
                    break
            if probe_glob and not matches.case_hit:
                matches.glob_hit = _hit_without_glob(rg, root, outer, target, eligible, literal, limit, listing)
            probe_glob = False
            if matches is None or not (case_failed or matches.case_hit or matches.glob_hit
                                       or matches.ignore_parse_error):
                rg.remaining()
                regex = _variant_regex(pattern)
                if probe_batches and regex and (location := _variant_location(rg, base, probe_batches, regex)):
                    rg.remaining()
                    if matches is None:
                        detail += " Possible variant with different spacing, quotes, name style or capitalization."
                    else:
                        matches.variant = location
        except (_Incomplete, _ConfigUnavailable, OSError, ValueError):
            if probe_glob:
                matches.glob_incomplete = True
    status = "matched" if matched else "partial" if ignored or binary or encoding_note else "no_match"
    return _result(status, detail + _skip_note(ignored, hidden, binary) + extra_detail, searched,
                   skipped_paths=examples, coverage_complete=not extra_detail)
