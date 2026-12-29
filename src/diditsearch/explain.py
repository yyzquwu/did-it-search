"""Bounded, local ripgrep diagnostics for a case-sensitive literal search."""

import math
import os
import re
import stat
import subprocess
import sys
import time
from contextlib import ExitStack
from heapq import nsmallest
from itertools import chain, groupby, islice
from pathlib import Path
from queue import Empty, SimpleQueue
from tempfile import TemporaryDirectory
from threading import Thread
from typing import Literal, TypedDict

_OUTPUT_LIMIT = 4 * 1024 * 1024
_PROCESS_LIMIT = 64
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
        self.ignore_parse_error = False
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


class _Limit(_Incomplete):
    """Fixed, path-free budget messages safe for the agent reply."""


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


class _Ripgrep:
    def __init__(self, deadline, executable):
        self.metadata = {}
        self.shared = {}
        self.deadline = deadline
        self.left = _OUTPUT_LIMIT
        self.runs = _PROCESS_LIMIT
        self.scan_incomplete = False
        self.config_failed = False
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
            elif (os.path.isfile(os.path.join(path, "HEAD"))
                  and not os.path.exists(os.path.join(path, ".git"))):
                root = Path(path)
                inside = ((root / "commondir").is_file() and (root / "gitdir").is_file()
                          or (root / "objects").is_dir() and (root / "refs").is_dir() and (root / "config").is_file())
            self.metadata[path] = inside
        return inside

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _Limit("Search exceeded its time limit.")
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

    def run(self, cwd, *args, config=None):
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
        command, env = self.command, None
        if config is not None:
            command = tuple(arg for arg in command if arg != "--no-config")
            env = dict(os.environ, RIPGREP_CONFIG_PATH=str(config))
        self.runs -= 1
        budget = self.left
        out, err = bytearray(), bytearray()
        with subprocess.Popen((*command, *args), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            finished = SimpleQueue()

            def wait(operation):
                # Both queue and OS waits have platform-specific upper bounds.
                # For very long searches, recheck the deadline one day at a time.
                while True:
                    try:
                        return operation(timeout=min(self.remaining(), 86400))
                    except (Empty, subprocess.TimeoutExpired):
                        continue

            def read(pipe, dst, limit):
                try:
                    with pipe:
                        dst.extend(pipe.read(limit + 1))
                except BaseException as exc:
                    finished.put(exc)
                else:
                    finished.put(None)

            try:
                # Readers own their pipes. If tree cleanup fails, closing a
                # busy buffered stream in Popen.__exit__ would block again.
                stdout, stderr = proc.stdout, proc.stderr
                proc.stdout = proc.stderr = None
                Thread(target=read, args=(stdout, out, self.left), daemon=True).start()
                Thread(target=read, args=(stderr, err, min(8192, self.left)), daemon=True).start()
                # React to either pipe without waiting for the other to close.
                for _ in range(2):
                    error = wait(finished.get)
                    if error is not None:
                        raise error
                    if len(out) + len(err) > self.left or len(err) > 8192:
                        break
                else:
                    wait(proc.wait)
            finally:
                if proc.poll() is None:
                    if os.name == "nt":
                        from .runner import _kill_windows_tree
                        _kill_windows_tree(proc)
                    proc.kill()
            self.left -= len(out) + len(err)
            if self.left < 0 or len(err) > 8192:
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


def _shared_exclude(root, rg):
    from .evidence_rules import _ignore_data_safe, _read_small, _stat

    admin = root
    try:
        for name, prefix in ((".git", b"gitdir: "), ("commondir", b"")):
            pointer = admin / name
            info = _stat(pointer)
            if name == "commondir" and info is None:
                break
            data = _read_small(pointer, info)
            if not data or not data.startswith(prefix):
                return
            admin = _path(admin / os.fsdecode(data.removeprefix(prefix).rstrip(b"\r\n")))
        exclude = _path(admin / "info/exclude")
        data = _read_small(exclude, _stat(exclude))
        if not _ignore_data_safe(data) or not (admin / "HEAD").is_file():
            return
        rules = [line.removesuffix(b"\r") for line in data.removeprefix(b"\xef\xbb\xbf").split(b"\n")
                 if line.strip() and not line.startswith(b"#")]
        if not rules or any(b"**" in rule or rule != rule.rstrip() for rule in rules):
            return

        # An outer --ignore-file also affects nested checkouts. Reserve time
        # for normal discovery if this optional probe cannot finish.
        deadline = rg.deadline
        try:
            rg.deadline -= rg.remaining() * 0.9
            code, _, err = rg.run(root, *_LIST, "--quiet", "--hidden", "--no-ignore",
                                  "--glob", "**/.git", "--glob", "**/.git/HEAD", "--glob", "!/.git", "--", ".")
        finally:
            rg.deadline = deadline
        if code == 1 and not err:
            return exclude
    except (OSError, ValueError, _Limit):
        return None


def _files(rg, cwd, *args, paths=(".",)):
    # Anchor shared rules at the checkout and leave --no-ignore accounting alone.
    if "--no-require-git" in args and cwd in rg.shared:
        args += ("--ignore-file", str(rg.shared[cwd]))
    code, out, err = rg.run(cwd, *_LIST, *args, *_METADATA, "--", *paths)
    if err.startswith((b"error parsing glob", b"rg: error parsing glob")):
        raise ValueError("Invalid ripgrep glob.")
    if code not in (0, 1) or err:
        message = "Ripgrep could not enumerate the scope or read its ignore rules."
        if code in (0, 1) and "--no-ignore" not in args and all(
            _IGNORE_WARNING.fullmatch(line) for line in err.splitlines()
        ):
            raise _IgnoreParseError(message)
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
    batch, used = [], 0
    ordered = sorted(files, key=str) if config else sorted(files)
    for path in ordered:
        # Prefix even a path named '-' so ripgrep always opens a file instead of stdin.
        if config:
            name = os.sep.join((".", *path.parts[len(base.parts):]))
            size = len(name.encode("utf-8")) + 1
        else:
            name = "." + os.sep + os.fspath(path.relative_to(base))
            size = _arg_size((name,)) + 1
        if size > limit:
            raise _Limit("A search path exceeded the command-line size limit.")
        if used + size > limit:
            yield batch
            batch, used = [], 0
        batch.append(name)
        used += size
    if batch:
        yield batch


def _scan_files(rg, base, flags, paths, use_config):
    """Return name records, clean exit and batch coverage for a filename-only scan."""
    if use_config:
        # Missing statistics signal an ignored config. Only prefixed
        # relative names follow the marker, one argument per line.
        with ExitStack() as stack:
            try:
                tmp = stack.enter_context(TemporaryDirectory())
                config = Path(tmp) / "paths"
                config.write_text("--stats\n" + "\n".join(paths), encoding="utf-8", newline="\n")
            except OSError as exc:
                raise _ConfigUnavailable from exc
            code, out, err = rg.run(base, *_SCAN, "--max-count", "1", *flags, "--", config=config)
    else:
        # Keep checking counts when a config batch is retried via argv.
        stats_flags = ("--stats", "--max-count", "1") if rg.config_failed else ()
        code, out, err = rg.run(base, *_SCAN, *stats_flags, *flags, "--", *paths)

    # Explicit directories are skipped at depth zero. The stats suffix
    # follows the last NUL, so even a filename containing newlines is safe.
    names, _, stats = out.rpartition(b"\0")
    count = re.search(rb"(?m)^(\d+) files searched\r?$", stats)
    clean = code in (0, 1) and not err
    full = int(count[1]) == len(paths) if count else not (use_config or rg.config_failed)
    rg.scan_incomplete |= not clean or not full
    if use_config and not count:
        raise _ConfigUnavailable
    return names, clean, full


def _classify(rg, base, batch, use_config):
    # Print only binary names in large batches. On read errors require
    # positive evidence of text before accepting any matches.
    clean = True
    if use_config:
        flags = ("--text", "--files-with-matches", "-e", r"\x00")
        out, clean, full = _scan_files(rg, base, flags, batch, use_config)
        if clean and full:
            excluded = _names(out)
            binary_names = {"." + os.sep + str(p) for p in excluded}
            paths = [name for name in batch if name not in binary_names]
            if len(batch) - len(paths) != len(excluded):
                raise _Incomplete("Unexpected binary file names.")
            return paths, excluded, True

    flags = ("--text", "--files-without-match", "-e", r"\x00")
    out, verified, full = _scan_files(rg, base, flags, batch, use_config)
    text = _names(out)
    paths = [name for name in batch if Path(name) in text]
    excluded = set(map(Path, batch)) - text if full else set()
    # Ordinary argv scans have no count. Depth zero silently skips directories.
    if not use_config and any(not (base / p).is_file() for p in excluded):
        rg.scan_incomplete = True
        excluded.clear()
    return paths, excluded, clean and verified


def _inventory(rg, target, suffix, known, *, hidden=False):
    # Count only additional names. Hidden exclusions have their own allowance
    # and are collected after the visible verdict and examples are known.
    files = set()
    known_names = set(map(str, known))
    prefix = len(os.fsencode(target))
    left = _OUTPUT_LIMIT
    stack = [target]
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
                    stack.append(parent / entry.name)
                elif (not suffix or included) and entry.is_file(follow_symlinks=False):
                    if entry.path in known_names or rg.in_metadata(str(parent)):
                        continue
                    left -= len(os.fsencode(entry.path)) - prefix + 2
                    if left < 0:
                        raise _Limit("Search exceeded its inventory limit.")
                    files.add(parent / entry.name)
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
    """Explain a local search without reading the contents of ignored or linked files.

    Directories use directory-relative globs and ripgrep's default hidden-file rules
    unless a positive glob selects hidden entries.
    A file glob is relative to the current directory if it contains the file, otherwise
    to the file's parent. Ignore rules also apply to explicitly named files. Git
    metadata is excluded, and .gitignore applies even without a Git repository.

    files_searched counts eligible text files searched, including empty files. NUL
    bytes after ripgrep's default decoding indicate binary data. Ignored or binary
    inputs in the selected scope make a miss partial. Default hidden filtering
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
    at most 64 serial process invocations. Coverage describes the files observed
    during the search, which can change while the search is running.
    """
    return _explain(pattern, path, glob, timeout=timeout, executable=_rg_path())


def _explain(pattern, path, glob, *, timeout, executable, workspace=None, matches=None, ignore_case=False):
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
        scope = set()
        if not directory:
            scope = _selected(rg, target, False, glob, workspace)
        elif workspace is not None and explicit:
            # A quiet name-only probe can prove a glob empty without printing
            # every unrelated filename. Include hidden and ignored candidates.
            code, _, err = rg.run(target, *_LIST, "--quiet", "--no-ignore", "--hidden", *glob_args,
                                 *_METADATA, "--", ".")
            if code == 1 and not err:
                return _result("no_files", "No files were selected by the requested scope.", 0, coverage_complete=True)
        outer = None
        if (root / ".git").exists():
            outer = next((p for p in reversed(root.parents)
                          if workspace is None or p.is_relative_to(workspace)
                          if (p / ".ignore").is_file() or (p / ".rgignore").is_file()), None)
            if outer is None and (workspace is not None or glob is None) and (exclude := _shared_exclude(root, rg)):
                rg.shared[root] = exclude
        if not directory and rg.in_metadata(str(base)):
            return _result("no_files", "Git metadata is outside the search scope.", 0, coverage_complete=True)
        if directory and workspace is None and not rg.shared:
            scope = _files(rg, target, "--no-require-git", *glob_args)
        incomplete = False
        pending = set()
        if workspace is not None or rg.shared:
            eligible, incomplete = _workspace_paths(
                rg, root, outer, target, explicit, glob if directory else None, matches=matches
            )
            if not directory:
                eligible &= scope
            else:
                if explicit:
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

        def confirm(paths, out):
            nonlocal matched
            # Require exact argv names, including the relative path prefix.
            hits = set(os.fsdecode(bytes(out)).split("\0"))
            hits.discard("")
            confirmed = hits.intersection(paths)
            if confirmed:
                matched = True
                if matches is not None:
                    matches.add(base, confirmed)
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
                    confirm(paths, exc.records)
                    raise
                clean &= ok and full
                if grouped and not clean:
                    raise _Incomplete("Incomplete literal search.")
                clean &= confirm(paths, out)
                searched += len(paths)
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

        for batch in batches():
            if not rg.config_failed:
                try:
                    scan(batch, config=use_config)
                    continue
                except _ConfigUnavailable:
                    rg.config_failed = True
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
        _record_incomplete(matches, exc)
        detail = f"Found a literal match. {exc}" if matched else str(exc)
        return _result("matched" if matched else "partial", detail + _skip_note(ignored, hidden, binary), count,
                       skipped_paths=examples)
    except OSError as exc:
        status = "matched" if matched else "partial" if count is not None else "error"
        return _result(status, str(exc) + _skip_note(ignored, hidden, binary), count, skipped_paths=examples)
    except (ValueError, TypeError) as exc:
        return _result("error", str(exc), skipped_paths=examples)

    if matches is not None and not extra_detail:
        # The inventory includes eligible files and rule files omitted from examples.
        inventory = all_selected if directory else selected
        matches.skipped_counts = {"hidden or ignored": len(inventory) - len(eligible), "binary": binary}
    if workspace is None and not extra_detail and any(item["kind"] == "ignored" for item in examples):
        try:
            _attribute(rg, root, base, examples)
        except (_Incomplete, OSError):
            pass  # Optional provenance can run out of time after exclusions are accounted for.
    if not selected:
        detail = "No files were selected by the requested scope." + _skip_note(ignored, hidden, binary)
        return _result("no_files", detail + extra_detail, 0, skipped_paths=examples, coverage_complete=not extra_detail)

    detail = "Found no literal match in the searched text files." if searched else "No eligible text files were searched."
    if matched:
        detail = "Found a literal match."
    status = "matched" if matched else "partial" if ignored or binary else "no_match"
    return _result(status, detail + _skip_note(ignored, hidden, binary) + extra_detail, searched,
                   skipped_paths=examples, coverage_complete=not extra_detail)
