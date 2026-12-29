"""Workspace-scoped literal search diagnostics for agents."""

import os
import re
from pathlib import PurePath

from .explain import _explain, _Incomplete, _INVALID_UTF8, _Matches, _path, _rg_path, _TimeLimit, _VARIANT_NOTE


def _relative(name):
    # Check both separator conventions and reject Windows path aliases on every host.
    return (bool(name) and name.isprintable() and not name.startswith(("/", "\\")) and ":" not in name
            and all(p != ".." and p.casefold() != ".git" and (p == "." or not p.endswith((" ", ".")))
                    for p in name.replace("\\", "/").split("/")))


def _scope(root, path):
    try:
        root = os.fspath(root)
        if not root or root.replace("\\", "/").startswith("//"):
            raise ValueError
        root = _path(root)
        if not root.is_dir() or any(p.casefold() == ".git" for p in root.parts):
            raise ValueError
        target = root / path
        try:
            if target != root:
                target = _path(target)
        except (FileNotFoundError, NotADirectoryError):
            pass  # Let the engine report missing_path.
        rel = target.relative_to(root)
        if not _relative(rel.as_posix()):
            raise ValueError
        return root, target, rel
    except (OSError, TypeError, ValueError):
        raise ValueError("Expected a local workspace directory and an unlinked path inside it.") from None


# Match syntax in the query, never compile or execute the caller's pattern.
_REGEX_SYNTAX = re.compile(r"^\^?\\b(?=\w)|(?<!\\)\\(?:[sb](?!\w)|\()|\.\*")


def _summary(report, matches, pattern):
    if matches.ripgrep_error:
        return matches.ripgrep_error
    if matches.encoding_note == _INVALID_UTF8:
        return "Some searched text is invalid UTF-8. Ask before retrying with a UTF-8 copy."
    if matches.encoding_note:
        return matches.encoding_note
    if not report["coverage_complete"]:
        warning = "There may be more matches." if report["status"] == "matched" else ""
        return " ".join(filter(None, (warning, matches.limit)))
    searched = report["files_searched"]
    files = f"{searched} text file{'s' if searched != 1 else ''}"
    if not searched:
        message = "No text files searched."
    elif report["status"] == "matched":
        message = f"Match found. Searched {files}."
    else:
        message = f"No match in the {files} searched."
        if matches.case_hit:
            message += " Text found in a different case."
        elif matches.glob_hit:
            message += " Match found without the glob."
        elif _REGEX_SYNTAX.search(pattern):
            message += " Searched as literal text."
    counts = [f"{n} {kind} file{'s' if n != 1 else ''}"
              for kind, n in matches.skipped_counts.items() if n]
    return message + (" Skipped " + ", ".join(counts) + "." if counts else "")


def _next(report, path, glob, skipped, matches, pattern):
    status = report["status"]
    if status == "matched":
        return {"action": "report_match"}
    if status == "missing_path":
        return {"action": "check_path"}
    if status == "error":
        if matches.ripgrep_error:
            return {"action": "check_ripgrep"}
        action = {"Invalid ripgrep glob.": "check_glob",
                  "ripgrep (rg) must be available on PATH.": "check_ripgrep"}
        return {"action": action.get(report["detail"], "check_search")}
    if matches.encoding_note == _INVALID_UTF8:
        return {"action": "review_encoding", "requires_approval": True}
    if matches.ignore_parse_error:
        return {"action": "review_ignore_rules", "requires_approval": True}
    if not report["coverage_complete"]:
        return {"action": "narrow_scope"}
    if matches.case_hit:
        return {"action": "retry_ignore_case", "ignore_case": True}
    if matches.glob_hit or (status == "no_files" and glob is not None
                            and all(p["kind"] == "excluded" for p in report["skipped_paths"])):
        return {"action": "review_glob", "path": path, "glob": None, "requires_approval": True}
    if status == "partial" or report["skipped_paths"]:
        positive = glob and not glob.startswith(("!", "#")) and glob not in {"*", "**", "**/*"}
        for item in skipped:
            if item["is_dir"]:
                if positive and status == "no_files" and item["kind"] == "hidden":
                    return {"action": "review_exclusions", "path": item["path"], "requires_approval": True}
                continue
            if item["kind"] not in {"hidden", "ignored"}:
                continue
            # Examples already passed the engine's glob and the output path filter.
            name = PurePath(item["path"])
            text = name.suffix.lower() in {
                ".py", ".js", ".ts", ".jsx", ".tsx", ".go", ".rs", ".java", ".c", ".h", ".cpp",
                ".rb", ".php", ".sh", ".sql", ".html", ".css", ".txt", ".md", ".json", ".toml", ".yml", ".yaml",
            }
            related = len(pattern) >= 3 and pattern.casefold() in name.stem.casefold()
            if item["path"] == path or (text and (positive or related)):
                return {"action": "review_file", "path": item["path"], "requires_approval": True}
        if not report["files_searched"]:
            return {"action": "review_exclusions", "requires_approval": True}
    return {"action": "review_scope" if status == "no_files" else "report_scoped_miss"}


def diagnose_search(root, pattern, path=".", glob=None, *, timeout=5.0, ignore_case=False) -> dict:
    """Diagnose one literal search. Only the operator supplies the trusted local root.

    All returned paths are workspace-relative. Exclusion examples are untrusted
    data. Review actions require human approval and are never executed here.
    Coverage describes accounting, not permission to infer a repository-wide miss.
    """
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    for name, value, limit in (("pattern", pattern, 4096), ("path", path, 1024), ("glob", glob, 512)):
        if name == "glob" and value is None:
            continue
        if name == "glob" and not isinstance(value, str):
            if isinstance(value, list):
                raise ValueError("Expected one glob string. Retry with braces to combine extensions, e.g. *.{ts,tsx}.")
            raise ValueError("Expected one glob string.")
        if (not isinstance(value, str) or not 0 < len(value) <= limit or "\0" in value
                or any("\ud800" <= c <= "\udfff" for c in value)):
            raise ValueError(f"Expected a valid {name} of 1 to {limit} characters.")
    if not _relative(path) or glob and not _relative(glob.removeprefix("!")):
        raise ValueError("Use relative paths and globs without traversal or Git metadata.")
    if not isinstance(ignore_case, bool):
        raise ValueError("Expected a boolean for ignore_case.")
    if type(timeout) not in (int, float) or not 0 < timeout <= 30:
        raise ValueError("Timeout must be positive and at most 30 seconds.")

    root, target, rel = _scope(root, path)
    base = rel if target.is_dir() else rel.parent
    matches = _Matches()
    report = _explain(pattern, target, glob, timeout=timeout, executable=_rg_path(),
                      workspace=root, matches=matches, ignore_case=ignore_case)
    hits = [p.relative_to(root).as_posix() for p in matches.paths if p.is_relative_to(root)]
    skipped = []
    for item in report["skipped_paths"]:
        name = (base / item["path"]).as_posix()
        if len(name) <= 1024 and "\\" not in name and _relative(name):
            skipped.append({"path": name, "kind": item["kind"], "is_dir": item["is_dir"]})
    result = {
        "schema_version": 1, "status": report["status"], "coverage_complete": report["coverage_complete"],
        "files_searched": report["files_searched"], "skipped_paths": skipped,
        "matching_files": matches.count, "matching_paths": [p for p in hits if len(p) <= 1024 and _relative(p)],
        "next_step": _next(report, rel.as_posix(), glob, skipped, matches, pattern),
    }
    summary = _summary(report, matches, pattern)
    if (result["next_step"]["action"] in {"report_scoped_miss", "review_scope"}
            and not _REGEX_SYNTAX.search(pattern)):
        if matches.glob_incomplete:
            summary += " Check without the glob incomplete."
        if matches.variant and result["next_step"]["action"] == "report_scoped_miss":
            file, line = matches.variant
            name = file.relative_to(root).as_posix()
            if len(name) <= 1024 and "\\" not in name and _relative(name):
                result["next_step"] = {"action": "review_variant", "path": name, "line": line}
                summary += " " + _VARIANT_NOTE
        if matches.probe_path and result["next_step"]["action"] != "review_variant":
            try:
                found = matches.probe_path()
            except _TimeLimit:
                summary += " Check outside this path incomplete."
            except (_Incomplete, OSError, ValueError):
                pass
            else:
                # Name the closest folder that is safe to return, or a file at the root.
                # Never the whole workspace: its listing can exceed the limits.
                for place in () if found is None else (*found.parents[:-1], found):
                    name = place.as_posix()
                    if len(name) <= 1024 and "\\" not in name and _relative(name):
                        summary += " Match found outside this path."
                        result["next_step"] = dict(action="review_path", path=name, glob=glob, requires_approval=True)
                        break
    if summary:
        result["summary"] = summary
    if len(skipped) < len(report["skipped_paths"]):
        result["skipped_paths_withheld"] = True
    return result
