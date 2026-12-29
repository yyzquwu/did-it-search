"""Present a local search diagnosis and an optional follow-up."""

import json
import os
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path

from .explain import _explain, _path, _rg_path


_EXIT = {"matched": 0, "no_match": 1, "no_files": 1, "missing_path": 2, "partial": 2, "error": 2}


def _win_arg(arg):
    native = subprocess.list2cmdline([arg])
    if native.startswith('"'):
        return native
    # Quote even whitespace-free arguments so native wildcard expansion stays off.
    trailing = len(native) - len(native.rstrip("\\"))
    return '"' + native + "\\" * trailing + '"'


def _ps_quote(arg):
    return "'" + re.sub("['\u2018-\u201b]", lambda m: m[0] * 2, arg) + "'"


def _shell_command(argv):
    if os.name != "nt":
        return shlex.join(argv)
    if all(re.fullmatch(r"[\w./:\\-]+", arg) for arg in argv):
        return " ".join(argv)
    # PowerShell 5's native argument passing can drop empty values and literal quotes.
    native = " ".join(map(_win_arg, argv[1:]))
    return (f"$LASTEXITCODE = (Start-Process -FilePath {_ps_quote(argv[0])} -NoNewWindow -Wait -PassThru "
            f"-ArgumentList {_ps_quote(native)}).ExitCode")


def _in_git(path):
    return any((part.rstrip(" .").casefold() if os.name == "nt" else part) == ".git"
               for part in path.parts)


def _skipped_file(path, pattern, report, skipped_count):
    entries = report.get("skipped_paths", ())
    if not entries:
        return None
    req = Path(path)
    try:
        target = _path(req)
    except (OSError, ValueError):
        return None
    if _in_git(target):
        return None
    directory = target.is_dir()
    if directory and not report.get("coverage_complete"):
        return None
    if directory and skipped_count != 1:
        if not any(char.isalnum() for char in pattern):
            return None
        entries = [entry for entry in entries if pattern in entry["path"]]
        if len(entries) != 1:
            return None
    entry = entries[0]
    rel = Path(entry["path"])
    if (entry["kind"] not in {"ignored", "hidden"} or entry["is_dir"] or rel.anchor
            or not rel.parts or ".." in rel.parts or rel.name in {".gitignore", ".ignore", ".rgignore"}
            or (not directory and rel != Path(target.name))):
        return None
    candidate = (req if directory else req.parent) / rel
    if _in_git(candidate.absolute()):
        return None
    try:
        actual = _path(candidate)
        if not _in_git(actual) and actual.is_file():
            return candidate.as_posix(), directory
    except (OSError, ValueError):
        return None
    return None


def _has_skipped_candidate(report):
    return any(entry["kind"] in {"hidden", "ignored"} for entry in report.get("skipped_paths", ()))


def _glob_retry_flag(path):
    try:
        target = Path(path).absolute()
        if _in_git(target):
            return None
        kind = stat.S_IFMT(target.stat().st_mode)
    except OSError:
        return None
    return {stat.S_IFDIR: "-l", stat.S_IFREG: "-n"}.get(kind)


def _diagnose(pattern, path, glob=None, *, timeout=5.0, executable):
    counts = {}
    report = _explain(pattern, path, glob, timeout=timeout, executable=executable, cli_counts=counts)
    skipped_count = sum(counts.values())
    status = report["status"]
    follow_up = None
    flags = ["-F", *(["--multiline"] if "\n" in pattern else [])]
    if executable and status in {"partial", "no_match", "no_files"}:
        if status == "no_files" and glob is not None:
            if not _has_skipped_candidate(report) and (output := _glob_retry_flag(path)):
                follow_up = [executable, "--no-config", output, *flags, "--", pattern, "./-" if path == "-" else path]
        elif candidate := _skipped_file(path, pattern, report, skipped_count):
            target, directory = candidate
            output = ["-l"] if directory else ["-H", "-n"]
            follow_up = [executable, "--no-config", "--no-follow", "--max-depth", "0",
                         *output, *flags, "--", pattern, "./-" if target == "-" else target]
    return {**report, "follow_up_argv": follow_up}, skipped_count


def _safe(value):
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in value)


def _render(report, stream, *, skipped_count, without_glob=False, display_exe=None):
    print(f"{report['status']}: {_safe(report['detail'])}", file=stream)
    count = report["files_searched"]
    if count is not None:
        print(f"{count} {'file' if count == 1 else 'files'} searched.", file=stream)
    examples = report.get("skipped_paths", ())
    if examples and skipped_count > len(examples):
        print("Skipped examples:", file=stream)
    for entry in examples:
        suffix = "/" if entry["is_dir"] else ""
        kind = "excluded by the glob" if entry["kind"] == "excluded" else entry["kind"]
        print(f"Skipped: {_safe(entry['path'])}{suffix} ({_safe(kind)})", file=stream)
        if rule := entry["rule"]:
            print(f"  Rule: {_safe(rule['source'])}:{rule['line']}  {_safe(rule['pattern'])}", file=stream)
    if without_glob and _has_skipped_candidate(report):
        print("A skipped file or folder may contain the match.", file=stream)
    if argv := report["follow_up_argv"]:
        filename_only = "-l" in argv[1:argv.index("--")]
        if all(arg.isprintable() for arg in argv):
            print("To list matching filenames without the glob, run" if without_glob and filename_only
                  else "To try ripgrep without the glob, run" if without_glob
                  else "To print only the filename if the text matches, run" if filename_only
                  else "To check only that file, run", file=stream)
            print(f"  {_shell_command([display_exe or argv[0], *argv[1:]])}", file=stream)
        else:
            print("Use --json for the exact arguments to try the same search without the glob." if without_glob
                  else "Use --json for the exact arguments to print only the filename on a match." if filename_only
                  else "Use --json for the exact arguments to check only that file.", file=stream)


def explain_cmd(args):
    report, skipped_count = _diagnose(args.pattern, args.path, args.glob, timeout=args.timeout, executable=_rg_path())
    code = _EXIT[report["status"]]
    if args.json:
        print(json.dumps(report, allow_nan=False))
    else:
        _render(report, sys.stderr if code == 2 else sys.stdout, skipped_count=skipped_count,
                without_glob=args.glob is not None and report["status"] == "no_files")
    return code
