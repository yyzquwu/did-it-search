import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from diditsearch.agent import diagnose_search
from diditsearch.explain import (
    _explain, _git_head, _OutputLimit, _prune, _REJECT_CONFIG, _REJECT_REQUIRE_GIT, _Ripgrep, explain,
)


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "workspace"
        self.root.mkdir()

    def put(self, name, data="needle"):
        file = self.root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data.encode())
        return file

    def test_checkout_with_git_metadata_markers(self):
        (self.root / ".git").mkdir()
        self.put("nested/.git", "gitdir: ../.git\n")
        for checkout in (self.root / "nested", self.root):
            self.put(checkout / "HEAD", "ref: refs/heads/main\n")
            (checkout / "config").touch()
            for name in ("objects", "refs"):
                (checkout / name).mkdir()
            hit = self.put(checkout / "src/hit.txt")
            path = hit.relative_to(self.root)
            for glob in (None, "*.txt"):
                with self.subTest(path=path, glob=glob, interface="cli"):
                    self.assertEqual(explain("needle", hit, glob)["status"], "matched")
                with self.subTest(path=path, glob=glob, interface="agent"):
                    result = diagnose_search(self.root, "needle", path, glob)
                    self.assertEqual(result["matching_paths"], [path.as_posix()])

    @unittest.skipUnless(shutil.which("git"), "Git is unavailable")
    def test_git_metadata_outside_dot_git(self):
        admin = self.root / "admin"
        subprocess.run(["git", "init", "-q", "--separate-git-dir", admin, self.root], check=True)
        self.put("admin/info/private.txt")
        self.put("source.txt")
        for path in (".", "admin", "admin/info/private.txt"):
            result = diagnose_search(self.root, "needle", path, "*.txt")
            self.assertEqual(result["matching_paths"], ["source.txt"] if path == "." else [])
            self.assertEqual(result["skipped_paths"], [])
        bare = self.root / "archive"
        subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
        self.put("archive/private.txt")
        self.assertEqual(diagnose_search(bare, "needle")["status"], "no_files")
        self.assertEqual(diagnose_search(self.root, "needle")["files_searched"], 1)

    @unittest.skipUnless(shutil.which("git"), "Git is unavailable")
    def test_checkout_boundaries_in_worktree_layouts(self):
        def git(*args):
            subprocess.run(["git", *args], check=True, capture_output=True, timeout=15)

        for layout in ("bare", "wrapper", "checkout", "separate"):
            with self.subTest(layout=layout):
                root = self.root / layout
                admin = {"wrapper": root / ".bare", "checkout": root / ".git"}.get(layout, root)
                if layout == "separate":
                    admin = root / "admin"
                    git("init", "-q", "--separate-git-dir", admin, root)
                elif layout == "checkout":
                    git("init", "-q", root)
                else:
                    git("init", "-q", "--bare", admin)
                if layout == "wrapper":
                    self.put(root / ".git", "gitdir: .bare\n")
                parent = root / ".worktrees" if layout == "checkout" else root
                for branch in ("first", "second"):
                    tree = parent / branch
                    git("--git-dir", admin, "worktree", "add", "--orphan", "-b", branch, tree)
                    self.put(tree / "src/hit.py")
                    decoy = self.put(admin / "worktrees" / branch / "decoy.py")
                    self.put(decoy.parent / "modules/sub/decoy.py")
                    for target in (decoy.parent, decoy):
                        self.assertEqual(explain("needle", target)["files_searched"], 0)
                        if layout == "checkout":
                            with self.assertRaises(ValueError):
                                diagnose_search(root, "needle", target.relative_to(root))
                        else:
                            result = diagnose_search(root, "needle", target.relative_to(root))
                            self.assertEqual(result["files_searched"], 0)
                self.put(admin / "modules/sub/decoy.py")
                for path, count in ((parent, 2), (parent / "first", 1), (parent / "first/src", 1),
                                    (parent / "first/src/hit.py", 1)):
                    for glob in (None, "*.py"):
                        result = diagnose_search(root, "needle", path.relative_to(root), glob)
                        self.assertEqual(result["matching_files"], count, result)
                        expected = [(parent / name / "src/hit.py").relative_to(root).as_posix()
                                    for name in ("first", "second")[:count]]
                        self.assertEqual(result["matching_paths"], expected)
                        report = explain("needle", path, glob)
                        self.assertEqual((report["status"], report["files_searched"]), ("matched", count))
                self.assertEqual(diagnose_search(parent / "first", "needle")["matching_paths"], ["src/hit.py"])
                self.assertEqual(diagnose_search(root, "needle")["matching_files"], 0 if layout == "checkout" else 2)

    def test_worktree_marker_names_are_source(self):
        for name in ("HEAD", "gitdir", "commondir"):
            self.put(f"fixture/{name}", "sample")
        self.put("fixture/source.py")
        for count in (4, 516):
            if count == 516:
                self.large_files()
            for result in (explain("needle", self.root), diagnose_search(self.root, "needle")):
                self.assertEqual((result["status"], result["files_searched"]), ("matched", count))
                self.assertTrue(result["coverage_complete"])

    @unittest.skipUnless(os.name == "posix", "Requires FIFO and symlink support")
    def test_special_head_files_are_not_opened(self):
        head = self.root / "HEAD"
        os.mkfifo(head)
        with patch("builtins.open", side_effect=AssertionError):
            self.assertFalse(_git_head(head))
            self.assertFalse(_git_head(Path(os.devnull)))
            head.unlink()
            head.symlink_to("refs/heads/main")
            self.assertFalse(_git_head(head))

    def test_linked_head_keeps_source(self):
        self.put("fixture/config", "")
        self.put("fixture/objects/source.py")
        (self.root / "fixture/refs").mkdir()
        try:
            (self.root / "fixture/HEAD").symlink_to("refs/heads/main")
        except OSError as exc:
            self.skipTest(str(exc))
        for dangling in (True, False):
            if not dangling:
                self.put("fixture/refs/heads/main", "a" * 40)
            self.assertEqual(explain("needle", self.root)["status"], "matched")
            self.assertEqual(diagnose_search(self.root, "needle")["matching_paths"], ["fixture/objects/source.py"])

    def test_partial_git_layout_and_nested_checkout_are_source(self):
        self.put("fixture/HEAD", "sample")
        self.put("fixture/refs/sample.py")
        self.put("fixture/objects/sample.py")
        self.assertEqual(diagnose_search(self.root, "needle")["matching_files"], 2)
        self.put("fixture/config", "[core]\n\tbare = true\n")
        for head in ("sample", "f" * 41, "ref: other/", "a" * 40 + "\nextra", "0" * 4096,
                     "ref:refs/", "ref:\trefs/", "ref:  refs/heads/main", "f" * 40 + " "):
            self.put("fixture/HEAD", head)
            self.assertEqual(explain("needle", self.root)["status"], "matched")
            self.assertEqual(diagnose_search(self.root, "needle")["matching_files"], 2)
        for head in ("a" * 40, "a" * 40 + "\n", "F" * 64 + "\r\n", "ref: refs/",
                     "ref: refs/heads/.invalid", "ref: refs/heads/" + "long/" * 220 + "main\n"):
            self.put("fixture/HEAD", head)
            self.assertEqual(diagnose_search(self.root, "needle")["files_searched"], 0)
        with patch("diditsearch.explain.open", side_effect=PermissionError):
            self.assertEqual(diagnose_search(self.root, "needle")["matching_files"], 2)
        (self.root / "fixture/project/.git").mkdir(parents=True)
        self.put("fixture/project/hit.py")
        self.put("fixture/project/.git/modules/sub/decoy.py")
        self.assertEqual(diagnose_search(self.root, "needle")["matching_paths"], ["fixture/project/hit.py"])

    def test_invalid_inputs_never_search(self):
        bad = {"pattern": ["", None, 42, "x\0", "\ud800", "p" * 4097],
               "path": ["", 1, None, "a\0b", "p" * 1025, "dir/../x", r"a\..\x", "/root",
                        r"\x", r"C:\x", "C:x", r"\\host\share", "f:stream", ".git", "a/.GiT./x"],
               "glob": ["", 1, "g" * 513, "../x", "!/abs", r"C:\x", "**/.git/*", "x\0"],
               "ignore_case": [0, 1, "true", None],
               "timeout": [0, -1, True, None, "5", 31, float("nan"), float("inf")],
               "root": [None, "", self.root / "missing", self.put("file"), r"\\host\share"]}
        with patch("diditsearch.agent._explain") as search:
            for key, values in bad.items():
                for value in values:
                    with self.subTest(key=key, value=repr(value)[:30]), self.assertRaises(ValueError) as err:
                        diagnose_search(**{"root": self.root, "pattern": "needle", key: value})
                    self.assertNotIn(str(self.root), str(err.exception))
            search.assert_not_called()

    def test_private_details_and_unsafe_evidence_are_not_returned(self):
        secret = f"{self.root} private stderr and rule"
        report = dict(status="error", files_searched=None, coverage_complete=False, detail=secret,
                      skipped_paths=[dict(path=p, kind="ignored", is_dir=False, rule={"pattern": secret})
                                     for p in ["safe.txt", "../outside", str(self.root / "file")]])
        with patch("diditsearch.agent._explain", return_value=report):
            result = diagnose_search(self.root, "needle")
        self.assertEqual(result["next_step"], {"action": "check_search"})
        self.assertEqual(result["skipped_paths"], [{"path": "safe.txt", "kind": "ignored", "is_dir": False}])
        self.assertNotIn("private", json.dumps(result))

    def test_normal_search_does_not_probe_version(self):
        self.put("app.py")
        with patch("diditsearch.explain._check_ripgrep_version") as probe:
            self.assertEqual(diagnose_search(self.root, "needle")["status"], "matched")
            self.assertEqual(explain("absent", self.root)["status"], "no_match")
            probe.assert_not_called()

    def test_unsupported_ripgrep_on_failed_listing(self):
        for failure, version in (
            ((1, b"", _REJECT_CONFIG), "0.7.1"),
            ((1, b"", _REJECT_REQUIRE_GIT), "0.10.0"),
            ((2, b"", _REJECT_REQUIRE_GIT + b"\n"), "11.0.2"),
            ((0, b"", b"private/commondir: No such file or directory (os error 2)\n"), "12.0.0"),
            ((0, b"", b"repo\\commondir: The system cannot find the file specified. (os error 2)\r\n"), "12.0.0"),
        ):
            banner = f"ripgrep {version} (rev abc)\nprivate build details".encode()
            with self.subTest(version=version), patch.object(_Ripgrep, "run", side_effect=[
                failure, (0, banner, b""), failure, (0, banner, b"")
            ]) as run:
                result = diagnose_search(self.root, "needle")
                self.assertEqual(run.call_args.args[1:], ("--version",))
                self.assertEqual(result["status"], "error")
                self.assertEqual(result["next_step"], {"action": "check_ripgrep"})
                message = f"Found ripgrep {version}. Install ripgrep 12.0.1 or later."
                self.assertEqual(result["summary"], message)
                self.assertEqual(explain("needle", self.root)["detail"], message)

    def test_mixed_ripgrep_diagnostics_do_not_probe_version(self):
        for error in (
            b"EACCES (os error 13)", b"permission denied", "Accès refusé".encode(),
            b"Access is denied.", b"Operation not permitted", b"Permission denied",
        ):
            for diagnostic in (_REJECT_CONFIG, _REJECT_REQUIRE_GIT, _REJECT_REQUIRE_GIT + b"\n",
                               b"repo/commondir: missing (os error 2)\n"):
                err = diagnostic + b"denied: " + error + b"\n"
                with self.subTest(err=err), patch.object(_Ripgrep, "run", return_value=(2, b"", err)) as run:
                    self.check("partial", None, "narrow_scope", complete=False)
                    run.assert_called_once()

    def test_listing_failure_requires_verified_old_version(self):
        for banner in (b"ripgrep 12.0.1", b"ripgrep 11.0.private", b"private"):
            with self.subTest(banner=banner), patch.object(_Ripgrep, "run", side_effect=[
                (2, b"", _REJECT_REQUIRE_GIT), (0, banner, b"")
            ]):
                result = self.check("partial", None, "narrow_scope", complete=False)
                self.assertNotIn("private", json.dumps(result))

    def test_unreadable_ignored_directory_preserves_hit_on_old_ripgrep(self):
        self.put("visible.txt")
        self.put(".ignore", "ignored/\n")
        self.put("ignored/other.txt")
        original = _Ripgrep.run

        def run(rg, cwd, *args, **kwargs):
            if args == ("--version",):
                return 0, b"ripgrep 12.0.0", b""
            if "--files" in args and "--no-ignore" in args:
                return 2, b"visible.txt\0", diagnostic
            return original(rg, cwd, *args, **kwargs)

        for diagnostic, probe in (
            (b"./ignored: Permission denied (os error 13)", False),
            (b"error: Found argument '--other'", False),
            (b".git/commondir: No such file or directory\n./ignored: Permission denied", False),
            (b"./ignored/commondir: Permission denied (os error 13)", False),
            (b".git/commondir: No such file or directory (os error 2)", True),
        ):
            with self.subTest(diagnostic=diagnostic), patch.object(_Ripgrep, "run", autospec=True,
                                                                  side_effect=run) as calls:
                result = self.check("matched", 1, "report_match", complete=False)
                self.assertEqual(result["matching_paths"], ["visible.txt"])
                report = explain("needle", self.root)
                self.assertEqual(report["status"], "matched")
                self.assertFalse(report["coverage_complete"])
                self.assertEqual(any("--version" in c.args for c in calls.call_args_list), probe)

    def test_missing_executable(self):
        with patch("diditsearch.agent._rg_path", return_value=None):
            result = diagnose_search(self.root, "needle")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["next_step"], {"action": "check_ripgrep"})

    def check(self, status, count, action, path=".", glob=None, pattern="needle", complete=True, **opts):
        if not shutil.which("rg"):
            self.skipTest("ripgrep is unavailable")
        opts.setdefault("timeout", 20)
        result = diagnose_search(self.root, pattern, path, glob, **opts)
        if complete or status == "matched" or "summary" in result:
            self.assertIsInstance(result["summary"], str)
        self.assertEqual(set(result) - {"summary"}, {
            "schema_version", "status", "coverage_complete", "files_searched",
            "matching_files", "matching_paths", "skipped_paths", "next_step",
        })
        self.assertEqual((result["schema_version"], result["status"], result["files_searched"],
                          result["coverage_complete"], result["next_step"]["action"]),
                         (1, status, count, complete, action), result)
        self.assertEqual(json.loads(json.dumps(result)), result)
        self.assertNotIn(self.root.as_posix(), json.dumps(result).replace("\\\\", "/"))
        return result

    def test_finished_miss_counts_files_not_examples(self):
        self.put("main.py", "other")
        self.put(".editorconfig")
        self.put(".gitignore", "generated/\n")
        for i in range(5):
            self.put(f"generated/{i}.py")
            self.put(f"{i}.bin", "\0needle")
        result = diagnose_search(self.root, "needle")
        self.assertEqual(result["next_step"], {"action": "report_scoped_miss"})
        self.assertEqual(result["summary"], "No match in the 1 text file searched. "
                         "Skipped 7 hidden or ignored files, 5 binary files.")

    def test_outer_exclusion_counts_locally_reincluded_rules_once(self):
        self.put(".gitignore", "src/\n")
        self.put("src/.ignore", "!.other\n!.gitignore\n")
        self.put("src/.gitignore", "# rule\n")
        self.put("src/.other", "")
        self.put("src/public", "")
        result = self.check("partial", 0, "review_exclusions", "src", pattern="TOKEN")
        self.assertEqual(result["summary"], "No text files searched. Skipped 4 hidden or ignored files.")

    def test_hidden_rules_count_only_when_skipped(self):
        for name in (".gitignore", ".ignore", ".rgignore"):
            self.put(name, "# rule")
        self.put("a.py", "other")
        self.put("b.py", "other")
        result = diagnose_search(self.root, "needle")
        self.assertEqual(result["summary"], "No match in the 2 text files searched. Skipped 3 hidden or ignored files.")
        self.assertEqual(result["skipped_paths"], [])
        self.assertNotIn("hidden", explain("needle", self.root)["detail"])
        self.assertEqual(diagnose_search(self.root, "needle", glob="*.py")["summary"],
                         "No match in the 2 text files searched.")

    def test_targeted_review_only(self):
        self.put(".github/workflows/test.yml")
        result = diagnose_search(self.root, "needle", glob="*.yml")
        self.assertEqual(result["next_step"], dict(action="review_exclusions", path=".github",
                                                   requires_approval=True))
        self.assertIn("No text files searched.", result["summary"])
        self.put(".editorconfig")
        self.put(".needle.py")
        self.assertEqual(diagnose_search(self.root, "needle")["next_step"]["path"], ".needle.py")
        self.put(".gitignore", "image.png\n")
        self.put("image.png")
        self.assertNotIn("path", diagnose_search(self.root, "needle", glob="*.png")["next_step"])

    def test_interrupted_summary(self):
        self.put("file")
        for limit, reason in [("_PROCESS_LIMIT", "process limit"), ("_OUTPUT_LIMIT", "output limit")]:
            with patch("diditsearch.explain." + limit, 1):
                self.assertIn(reason, diagnose_search(self.root, "needle")["summary"])
        self.assertIn("time limit", diagnose_search(self.root, "needle", timeout=1e-10)["summary"])
        with patch("diditsearch.explain._PROCESS_LIMIT", 4):
            hit = diagnose_search(self.root, "needle")
            self.assertIn("more matches", hit["summary"])
            self.assertIn("process limit", hit["summary"])

    def test_literal_match_and_scoped_miss(self):
        self.put("src/a.py", "-needle[.]\nprivate text")
        self.put("src/empty.py", "")
        self.put(".git/config", "needle")
        result = self.check("matched", 2, "report_match", pattern="-needle[.]\nprivate")
        self.assertEqual(result["matching_paths"], ["src/a.py"])
        self.assertNotIn("needle", json.dumps(result))
        miss = self.check("no_match", 2, "retry_ignore_case", pattern="Needle")
        self.assertEqual(miss["next_step"], {"action": "retry_ignore_case", "ignore_case": True})
        self.assertIn("different case", miss["summary"])
        self.assertEqual(miss["matching_files"], 0)
        self.assertEqual(miss["matching_paths"], [])
        self.check("no_match", 2, "report_scoped_miss", pattern="-needle.", glob="*.py")

    def test_ignore_case_only_affects_literal_text(self):
        self.put("src/api.py", "Legacy[0]\nCALL")
        self.put("src/other.py", "legacy0\ncall")
        self.put("src/config.PY", "legacy[0]\ncall")
        self.put("src/ignored.py", "legacy[0]\ncall")
        self.put(".gitignore", "src/ignored.py\n")
        args = dict(path="src", glob="*.py", pattern="legacy[0]\ncall")
        default = self.check("partial", 2, "retry_ignore_case", **args)
        self.assertEqual(default, diagnose_search(self.root, **args, ignore_case=False))
        hit = self.check("matched", 2, "report_match", **args, ignore_case=True)
        self.assertEqual(hit["matching_paths"], ["src/api.py"])
        self.assertEqual(hit["skipped_paths"], default["skipped_paths"])
        self.put("src/api.py", "other")
        self.put("src/binary.py", "LEGACY[0]\nCALL\0")
        self.check("partial", 2, "review_glob", **args)
        retry = diagnose_search(self.root, args["pattern"], "src")
        self.assertEqual(retry["matching_paths"], ["src/config.PY"])
        self.put("src/config.PY", "other")
        self.check("partial", 2, "review_file", **args)

    def test_literal_notice_is_selective(self):
        self.put("main.py", r"actual\s+text")
        for pattern in (r"fn\s+build", r"\bname\b", r"call\(", "begin.*end",
                        r"\bload_settings", r"^\bload_settings"):
            miss = self.check("no_match", 1, "report_scoped_miss", pattern=pattern)
            self.assertIn("literal", miss["summary"])
        for pattern in ("foo(", "a.b", "[0]", "x*y", r"C:\src\bin", r"file\\settings",
                        r"C:\build\src", r"src\build", r"\sload_settings"):
            miss = self.check("no_match", 1, "report_scoped_miss", pattern=pattern)
            self.assertNotIn("literal", miss["summary"])
        hit = self.check("matched", 1, "report_match", pattern=r"actual\s+text")
        self.assertNotIn("literal", hit["summary"])

    def test_slash_glob_skips_workspace_probe(self):
        self.put("docs/lib/example.py", "other")
        self.put("lib/example.py")
        with patch.object(_Ripgrep, "run", autospec=True, side_effect=_Ripgrep.run) as run:
            miss = self.check("no_match", 1, "report_scoped_miss", "docs", "lib/*.py")
        self.assertEqual(miss["summary"], "No match in the 1 text file searched.")
        self.assertFalse(any("--line-buffered" in call.args for call in run.call_args_list))

    def test_candidate_exception_charges_both_pipes_and_releases_reservation(self):
        rg = _Ripgrep(time.monotonic() + 10, sys.executable)
        rg.command = (sys.executable, "-c")
        rg.left = 100

        def fail(name):
            rg.left -= 3  # Simulate output from a nested verification.
            raise ValueError("verification failed")

        script = "import os; os.write(2, b'error'); os.write(1, b'file\\n')"
        with self.assertRaisesRegex(ValueError, "verification failed"):
            rg.run(self.root, script, candidate=fail)
        self.assertEqual(rg.left, 100 - 3 - 5 - 5)
        rg.left = 1
        with self.assertRaises(_OutputLimit):
            rg.run(self.root, script)
        self.assertEqual(rg.left, 0)

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_outside_path_preserves_scope_and_local_hints(self):
        self.put("docs/read.py", "other")
        self.put("packages/sub/main.py")
        miss = self.check("no_match", 1, "review_path", "docs", "*.py")
        self.assertEqual(miss["matching_paths"], [])
        self.assertEqual(miss["matching_files"], 0)
        self.assertIn("Match found outside this path.", miss["summary"])
        self.assertEqual(miss["next_step"], dict(action="review_path", path="packages/sub/main.py", glob="*.py",
                                                 requires_approval=True))
        self.check("matched", 1, "report_match", "packages/sub/main.py", "*.py")
        self.put("docs/read.txt")
        self.check("no_match", 1, "review_glob", "docs", "*.py")
        self.put("docs/read.py", "Needle")
        self.check("no_match", 1, "retry_ignore_case", "docs", "*.py")

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_outside_path_globs_never_expand_visibility(self):
        self.put("docs/read.py", "other")
        self.put("docs/.env", "other")
        for glob in ("*", "*.py", ".env", "!*.txt", None):
            with self.subTest(glob=glob):
                before = diagnose_search(self.root, "needle", "docs", glob)
                files = [self.put(name) for name in ("pkg/.env", ".private/main.py", ".hidden.py")]
                self.assertEqual(diagnose_search(self.root, "needle", "docs", glob), before)
                for file in files:
                    file.unlink()
        self.put("docs/.env")
        self.check("matched", 1, "report_match", "docs", ".env")

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_outside_search_excludes_git_before_content_scan(self):
        self.put("docs/read", "other")
        self.put(".ignore", "HEAD\n")
        for folder in ("backup", "pkg/archive[1]"):
            self.put(folder + "/HEAD", "ref: refs/heads/main\n")
            for name in ("config", "refs/ref", "objects/obj"):
                self.put(folder + "/" + name)
        run = _Ripgrep.run
        candidates = []

        def record(rg, cwd, *args, candidate=None, **kwargs):
            def observe(raw):
                candidates.append(raw)
                return candidate(raw)

            return run(rg, cwd, *args, candidate=observe if candidate else None, **kwargs)

        with patch.object(_Ripgrep, "run", record):
            self.check("no_match", 1, "report_scoped_miss", "docs")
            self.assertEqual(candidates, [])
            self.put("pkg/source")
            self.check("no_match", 1, "review_path", "docs")
            self.assertEqual(len(candidates), 1)

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_outside_search_keeps_worktrees_in_a_bare_repository(self):
        for bare, other in (("archive/", "indexer"), ("backup/", "hooks"), ("", "config-service")):
            with self.subTest(bare=bare):
                # More Git files than candidates. They must not crowd out the hit.
                for name in ("config", "refs/ref", "objects/obj", "worktrees/first/HEAD", "info/x", *map(str, range(9))):
                    self.put(bare + name)
                self.put(bare + "HEAD", "ref: refs/heads/main\n")
                self.put(bare + "first/.git", "gitdir: ../worktrees/first\n")
                self.put(bare + "first/docs/read", "other")
                self.check("no_match", 1, "report_scoped_miss", bare + "first/docs")
                self.put(bare + other + "/.git", "gitdir: ../worktrees/other\n")
                self.put(bare + other + "/src/hit.py")
                result = self.check("no_match", 1, "review_path", bare + "first/docs")
                self.assertEqual(result["next_step"]["path"], bare + other + "/src/hit.py")
                if bare:
                    shutil.rmtree(self.root / bare)

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_outside_retry_keeps_case(self):
        self.put("docs/read.py", "other")
        self.put("pkg/code.py", "NEEDLE")
        result = self.check("no_match", 1, "review_path", "docs", "*.py", ignore_case=True)
        step = result["next_step"]
        self.assertIs(step["ignore_case"], True)
        self.check("matched", 1, "report_match", step["path"], step["glob"], ignore_case=step["ignore_case"])

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_outside_path_checks_only_word_edges(self):
        self.put("docs/read", "other")
        for pattern, decoy, hit in (("db", "feedback", "db.open()"), ("run(", "rerun(x)", "run(x)"),
                                    (".id", "a.identifier", "a.id"), ("a.b", "axb", "a.b"),
                                    ("v2", "v2_1", "v2"), ("_id", "user_id", "_id"),
                                    ("cafe\u0301", "cafe\u0301teria", "cafe\u0301 = 1"), ("one\ntwo", "one\ntwos", "one\ntwo"), ("a\tb  c", "a\tb  cd", "a\tb  c")):
            with self.subTest(pattern=pattern):
                self.put("decoy", decoy)
                self.check("no_match", 1, "report_scoped_miss", "docs", pattern=pattern)
                file = self.put("source", hit)
                result = self.check("no_match", 1, "review_path", "docs", pattern=pattern)
                self.assertEqual(result["next_step"]["path"], "source")
                file.unlink()

    def test_variant_summary_is_tentative(self):
        self.put("cost.py", "result = balance-tax")
        result = self.check("no_match", 1, "review_variant", pattern="balanceTax")
        self.assertIn("possible variant", result["summary"].lower())

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_outside_path_miss_lists_only_head_markers_before_search(self):
        self.put("docs/read", "other")
        self.put("pkg/source", "unrelated")
        with patch.object(_Ripgrep, "run", autospec=True, side_effect=_Ripgrep.run) as run:
            miss = self.check("no_match", 1, "report_scoped_miss", "docs")
        self.assertEqual(miss["summary"], "No match in the 1 text file searched.")
        args = [call.args for call in run.call_args_list]
        case = next(i for i, cmd in enumerate(args) if "--ignore-case" in cmd)
        self.assertEqual(len(args), case + 3)
        self.assertIn("--files", args[-2])
        self.assertIn("HEAD", args[-2])
        self.assertIn("--files-with-matches", args[-1])
        self.assertIn("!/docs", args[-1])

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_outside_path_stream_stops_on_verified_candidate(self):
        self.put("docs/read", "other")
        self.put("pkg/source")
        self.put("unsafe/data")
        self.put("fake/data", "unrelated")
        self.put("bin/data", "needle\0")
        self.put("skip/data")
        self.put(".ignore", "skip/\n")
        popen = subprocess.Popen
        probes = []

        def stream(command, **kwargs):
            if "--line-buffered" in command:
                # A newline in a name can split a record. Never trust the pieces.
                output = b"../escape\nunsafe/data\nfake/data\nbin/data\nskip/data\npkg/source\n"
                script = f"import sys,time; sys.stdout.buffer.write({output!r}); sys.stdout.flush(); time.sleep(5)"
                proc = popen([sys.executable, "-c", script], **kwargs)
                probes.append(proc)
                return proc
            return popen(command, **kwargs)

        with (patch("subprocess.Popen", stream),
              patch("diditsearch.agent._relative", lambda p: "unsafe" not in p)):
            result = self.check("no_match", 1, "review_path", "docs")
        self.assertEqual(result["next_step"]["path"], "pkg/source")
        self.assertEqual(len(probes), 1)
        self.assertIsNotNone(probes[0].returncode)
        self.assertNotEqual(probes[0].returncode, 0)

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_outside_path_names_a_safe_place(self):
        self.put("docs/read", "other")
        self.put("pkg/bad.py")
        with patch("diditsearch.agent._relative", lambda p: "bad" not in p):
            self.check("no_match", 1, "report_scoped_miss", "docs")

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_outside_file_matches_when_followed(self):
        self.put("docs/read.py", "other")
        (self.root.parent / ".ignore").write_text("*.py\n")
        for name, glob in (("top.py", "*.py"), ("pkg/visible.py", "*.py"), ("pkg/UPPER.PY", "!*.pyx")):
            with self.subTest(name=name):
                file = self.put(name)
                step = self.check("no_match", 1, "review_path", "docs", glob)["next_step"]
                self.assertEqual((step["path"], step["glob"]), (name, glob))
                self.check("matched", 1, "report_match", step["path"], step["glob"])
                file.unlink()

    def test_withheld_variant_does_not_hide_outside_match(self):
        self.put("docs/bad", "search_parallel")
        self.put("src/main", "searchParallel")
        with (patch("diditsearch.agent._relative", lambda path: "bad" not in path),
              patch("diditsearch.explain._PROBE_SECONDS", 3)):
            step = self.check("no_match", 1, "review_path", "docs", pattern="searchParallel")["next_step"]
        self.assertEqual(step["path"], "src/main")

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_outside_path_candidate_limit(self):
        self.put("docs/read", "other")
        self.put("archive/HEAD", "ref: refs/heads/main")
        for name in ("config", "objects/obj", "refs/ref"):
            self.put("archive/" + name)
        with patch("diditsearch.explain._CANDIDATE_LIMIT", 2):
            miss = self.check("no_match", 1, "report_scoped_miss", "docs")
        self.assertEqual(miss["summary"], "No match in the 1 text file searched.")
        self.assertNotIn("archive", json.dumps(miss))

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_outside_path_requires_workspace_text_hit(self):
        self.put("docs/read.py", "other")
        self.put("pkg/.git/HEAD", "ref: refs/heads/main")
        self.put(".ignore", "pkg/skip.py\n")
        for name in ("pkg/skip.py", ".cache/file.py", "other.txt", "pkg/.git/data.py"):
            self.put(name)
        self.put("data.py", "needle\0")
        self.check("no_match", 1, "report_scoped_miss", "docs", "*.py")
        self.put("archive/HEAD", "ref: refs/heads/main")
        for name in ("config", "objects/obj", "refs/ref", "secret.py"):
            self.put("archive/" + name)
        self.check("no_match", 1, "report_scoped_miss", "docs", "*.py")
        self.put("pkg/lib.py", "Needle")
        self.check("no_match", 1, "report_scoped_miss", "docs", "*.py")
        self.check("no_match", 1, "review_path", "docs", "*.py", ignore_case=True)

    @unittest.skipIf(os.name == "nt", "Requires a colon in a directory name")
    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_outside_path_withholds_unsafe_folder(self):
        self.put("docs/read", "other")
        self.put("unsafe:name/src")
        self.put(r"pkg/unsafe\name")
        miss = self.check("no_match", 1, "report_scoped_miss", "docs")
        self.assertNotIn("unsafe", json.dumps(miss))

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_glob_probe_reuses_listing_larger_than_output_budget(self):
        self.put("one.kt", "other")
        for i in range(1100):
            self.put("x" * 115 + str(i) + ".java")
        self.check("no_match", 1, "review_glob", glob="*.kt")

    def test_optional_limits_preserve_scoped_miss(self):
        self.put("docs/read.py", "other")
        self.put("docs/data.txt")
        self.put("pkg/file.py")
        with patch("diditsearch.explain._PROBE_SECONDS", 0):
            miss = self.check("no_match", 1, "report_scoped_miss", "docs", "*.py")
        self.assertIn("Check without the glob incomplete.", miss["summary"])
        self.assertIn("Check outside this path incomplete.", miss["summary"])

    def test_glob_hint_checks_only_visible_text_in_same_directory(self):
        self.put("src/main.cpp", "other")
        self.put("src/.hidden.c")
        self.put("src/.cache/data.c")
        self.put("src/binary.c", "needle\0")
        self.put("src/ignored.c")
        self.put(".gitignore", "src/ignored.c\n")
        self.put("elsewhere/main.c")
        before = self.check("no_match", 1, "report_scoped_miss", "src", "*.cpp")
        self.put("src/main.c")
        result = self.check("no_match", 1, "review_glob", "src", "*.cpp")
        self.assertEqual(result["next_step"], dict(action="review_glob", path="src", glob=None,
                                                   requires_approval=True))
        self.assertEqual(dict(result, summary=before["summary"], next_step=before["next_step"]), before)
        self.assertEqual(diagnose_search(self.root, "needle", "src")["matching_paths"], ["src/main.c"])
        self.put("src/main.cpp", "Needle")
        self.check("no_match", 1, "retry_ignore_case", "src", "*.cpp")

    def test_small_extension_miss_reuses_listing(self):
        self.put("src/main.cpp", "other")
        self.put("src/main.c")
        self.put("src/data", "needle\0")
        with patch.object(_Ripgrep, "run", autospec=True, side_effect=_Ripgrep.run) as run:
            self.check("no_match", 1, "review_glob", "src", "*.cpp")
        self.assertLessEqual(run.call_count, 8)
        self.put("src/main.c", "other")
        self.check("no_match", 1, "report_scoped_miss", "src", "*.cpp")

    def test_glob_probe_rechecks_hidden_paths_and_reinclusions(self):
        self.put("main.cpp", "other")
        self.put(".cache/data.c")
        self.put(".hidden.c")
        self.check("no_match", 1, "report_scoped_miss", glob="*.cpp")
        self.put(".ignore", "!.hidden.c\n")
        self.check("no_match", 1, "review_glob", glob="*.cpp")

    def test_case_and_glob_checks_share_one_deadline(self):
        self.put("main.c")
        self.put("main.cpp", "other")
        deadlines = []
        run = _Ripgrep.run

        def record(rg, cwd, *args, **kwargs):
            if "--quiet" in args and "--fixed-strings" in args:
                deadlines.append(rg.deadline)
            return run(rg, cwd, *args, **kwargs)

        with patch.object(_Ripgrep, "run", record):
            self.check("no_match", 1, "review_glob", glob="*.cpp")
        self.assertEqual(len(deadlines), 2)
        self.assertEqual(deadlines[0], deadlines[1])
        with patch("diditsearch.explain._PROBE_SECONDS", 0):
            self.check("no_match", 1, "report_scoped_miss", glob="*.cpp")

    def test_variant_whole_phrase_and_first_visible_line(self):
        self.put("sample", "superUsernameBackup\nuser  nameSuffix\n" + "\n" * 248 + "  user  name\n--no-ignore-parent")
        for query in ("user name", " user name "):
            result = self.check("no_match", 1, "review_variant", pattern=query)
            self.assertEqual(result["next_step"]["line"], 251)
        for query in ("ignoreParent", "noIgnore"):
            self.check("no_match", 1, "report_scoped_miss", pattern=query)
        self.check("no_match", 1, "review_variant", pattern="noIgnoreParent")

    def test_variant_edges_with_underscore_or_mark(self):
        for query, decoy, name in (
            ("_private_name", "other_privateName", "_privateName"),
            ("private_name_", "privateName_other", "privateName_"),
            ("client cafe\u0301", "clientCafe\u0301Backup", "clientCafe\u0301"),
            ("private_name\u203f", "privateName\u203fBackup", "privateName\u203f"),
            ("\u200dprivate_name", "other\u200dprivateName", "\u200dprivateName"),
        ):
            with self.subTest(query=query):
                self.put("sample", f"{decoy}\n")
                self.check("no_match", 1, "report_scoped_miss", pattern=query)
                self.put("sample", f"{decoy}\n{name}\n")
                self.assertEqual(self.check("no_match", 1, "review_variant", pattern=query)["next_step"]["line"], 2)

    def test_variant_cli_case_only(self):
        file = self.put("sample", "PLEASE WAIT")
        self.assertIn("capitalization", explain("please wait", file)["detail"])
        self.check("no_match", 1, "retry_ignore_case", pattern="please wait")

    def test_variant_rechecks_parent_after_scan(self):
        self.put("src/main.py", "search_parallel")
        run = _Ripgrep.run

        def swap(rg, cwd, *args, **kwargs):
            result = run(rg, cwd, *args, **kwargs)
            if "--replace=X" in args:
                folder = self.root / "src"
                moved = folder.rename(self.root / "moved")
                try:
                    folder.symlink_to(moved, target_is_directory=True)
                except OSError:
                    folder.mkdir()
            return result

        with patch.object(_Ripgrep, "run", swap):
            self.check("no_match", 1, "report_scoped_miss", "src", pattern="searchParallel")

    def test_variant_location_without_source_or_literal_counts(self):
        for query, spelling in [
            ("searchParallel", "search_parallel"), ("search_parallel", "SEARCH-Parallel"),
            ("header='cache'", 'header = "cache"'), ("def send_file(path:", "def send_file(\r\n\tpath:"),
            ("sqlite3_step (", "sqlite3_step("), ("register[0].value ()", "register[0].value()"),
        ]:
            with self.subTest(query=query):
                file = self.put("src/main.py", "other\n" + "private" * 20000 + "\x1b" + spelling + " private")
                result = self.check("no_match", 1, "review_variant", "src", "*.py", query)
                self.assertEqual(result["next_step"], {"action": "review_variant", "path": "src/main.py", "line": 2})
                self.assertEqual((result["matching_files"], result["matching_paths"]), (0, []))
                self.assertNotIn("private", json.dumps(result))
                self.assertIn("different spacing", result["summary"])
                self.assertIn("different spacing", explain(query, file)["detail"])

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_scoped_hint_order(self):
        query = "searchParallel"
        self.put("outside.py", query)
        self.put("src/main.py", "SEARCHPARALLEL search_parallel")
        self.put("src/helper.js", query)
        with patch("diditsearch.explain._hit_outside_path") as outside:
            self.check("no_match", 1, "retry_ignore_case", "src", "*.py", query)
            self.put("src/main.py", "search_parallel")
            self.check("no_match", 1, "review_glob", "src", "*.py", query)
            self.put("src/helper.js", "other")
            self.check("no_match", 1, "review_variant", "src", "*.py", query)
            outside.assert_not_called()
        self.put("src/main.py", "other")
        self.check("no_match", 1, "review_path", "src", "*.py", query)

    def test_variant_scope_and_existing_advice(self):
        self.put("src/main.py", "other")
        self.put("src/.ignore", "skip.py\n")
        for name in ("src/skip.py", "src/.hidden/file.py", "src/helper.js", "outside.py"):
            self.put(name, "search_parallel")
        query = "searchParallel"
        result = diagnose_search(self.root, query, "src", "*.py")
        self.assertNotIn("different spacing", result["summary"])
        self.put("src/main.py", "search_parallel")
        self.put("src/helper.js", query)
        self.check("partial", 1, "review_glob", "src", "*.py", query)
        self.put("src/main.py", "SEARCHPARALLEL search_parallel")
        self.check("partial", 1, "retry_ignore_case", "src", "*.py", query)
        self.put("src/main.py", "search_parallel")
        self.check("matched", 2, "report_match", "src", pattern=query)

    def test_variant_threshold_escaping_and_invalid_bytes(self):
        file = self.put("main.py", "setIn timeOut register0Xvalue() prefix_search_parallel_more")
        for query in ("set_in", "time_out", "register[0].value ()", "searchParallel"):
            self.check("no_match", 1, "report_scoped_miss", pattern=query)
        file.write_bytes(b"\xffPRIVATE\nsearch_parallel\n")
        result = self.check("no_match", 1, "review_variant", pattern="searchParallel")
        self.assertNotIn("PRIVATE", json.dumps(result))
        self.check("partial", 1, "review_encoding", pattern="searchParallel", ignore_case=True, complete=False)
        file.write_bytes(b"\x00search_parallel")
        self.assertNotIn("different spacing", diagnose_search(self.root, "searchParallel")["summary"])

    def test_variant_uses_classified_paths_and_preserves_link_counts(self):
        file = self.put("main.py", "search_parallel")
        os.link(file, self.root / "alias.py")
        result = self.check("no_match", 2, "review_variant", pattern="searchParallel", ignore_case=True)
        self.assertIn(result["next_step"]["path"], ("main.py", "alias.py"))
        self.assertEqual(result["matching_files"], 0)
        exact = self.check("matched", 2, "report_match", pattern="search_parallel")
        self.assertEqual(exact["matching_files"], 2)

    def test_variant_one_call_shared_deadline_and_silent_failure(self):
        self.put("main.py", "search_parallel")
        run = _Ripgrep.run
        deadlines = []

        def record(rg, cwd, *args, **kwargs):
            if "--ignore-case" in args:
                deadlines.append(rg.deadline)
            if "--replace=X" in args:
                return 0, b"./outside.py\x001:X\n", b""
            return run(rg, cwd, *args, **kwargs)

        with patch.object(_Ripgrep, "run", record):
            miss = self.check("no_match", 1, "report_scoped_miss", pattern="searchParallel")
        self.assertEqual(len(deadlines), 2)
        self.assertEqual(deadlines[0], deadlines[1])
        with patch("diditsearch.explain._PROBE_SECONDS", 0):
            self.assertEqual(miss, diagnose_search(self.root, "searchParallel"))

    def test_case_hint_uses_ripgrep_unicode_folding(self):
        self.put("sample", "CAFÉ ſ K")
        with patch("diditsearch.explain._LARGE_TREE", 1):
            for query in ("café", "s", "K"):
                self.check("no_match", 1, "retry_ignore_case", pattern=query)
            self.put("bad").write_bytes(b"\xff")
            self.check("partial", 2, "review_encoding", pattern="café", complete=False)
            self.check("no_match", 2, "report_scoped_miss", pattern="SKIP")

    def test_case_hint_uses_ripgrep_even_for_new_unicode_letters(self):
        self.put("sample", "\u1c8a")
        if not diagnose_search(self.root, "\u1c89", ignore_case=True)["matching_files"]:
            self.skipTest("Installed ripgrep predates this Cyrillic case pair")
        self.check("no_match", 1, "retry_ignore_case", pattern="\u1c89")

    def test_case_probe_timeout_stops_process_and_preserves_exact_reply(self):
        self.put("sample", "TARGET")
        expected = diagnose_search(self.root, "123")
        popen = subprocess.Popen
        probes = []

        def slow_probe(command, **kwargs):
            if "--ignore-case" in command:
                process = popen([sys.executable, "-c", "import time; time.sleep(2)"], **kwargs)
                probes.append(process)
                return process
            return popen(command, **kwargs)

        with patch("subprocess.Popen", slow_probe):
            self.assertEqual(diagnose_search(self.root, "target"), expected)
        self.assertEqual(len(probes), 1)
        self.assertIsNotNone(probes[0].returncode)
        self.assertNotEqual(probes[0].returncode, 0)

    def test_optional_case_probe_respects_budget_and_exact_hits(self):
        self.put("sample", "TARGET")
        run = _Ripgrep.run
        probes = []

        def exhaust(rg, cwd, *args, **kwargs):
            if "--quiet" in args and "--ignore-case" in args:
                probes.append(args)
                if len(probes) == 1:
                    rg.runs = 0
                else:
                    rg.deadline = 0
            return run(rg, cwd, *args, **kwargs)

        with patch.object(_Ripgrep, "run", exhaust):
            self.check("matched", 1, "report_match", pattern="TARGET")
            self.check("no_match", 1, "report_scoped_miss", pattern="123")
            self.check("no_match", 1, "report_scoped_miss", pattern="other", ignore_case=True)
            self.assertEqual(probes, [])
            miss = self.check("no_match", 1, "report_scoped_miss", pattern="target")
            self.assertEqual(len(probes), 1)
            self.assertEqual(miss, diagnose_search(self.root, "123"))
            self.assertEqual(miss, diagnose_search(self.root, "target"))
            self.assertEqual(len(probes), 2)

    def test_matching_paths_use_existing_search_and_cap_examples(self):
        for i in range(5):
            self.put(f"lib/{i}.py", "needle private text")
        self.put("lib/.ignore", "0.py\n")
        result = self.check("matched", 4, "report_match", "lib", "*.py")
        self.assertEqual(result["matching_files"], 4)
        self.assertEqual(result["matching_paths"], ["lib/1.py", "lib/2.py", "lib/3.py"])
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(result["skipped_paths"][0]["path"], "lib/0.py")

    def large_files(self, data="", width=60):
        for i in range(511):
            self.put(f"{i:03}-{'x' * width}.go", data)
        return self.put("last.go", data)

    def test_large_inventory_and_config_exclude_git_metadata(self):
        self.large_files()
        for i in range(9):
            self.put(f"source/{i}.go", "")
        self.put("archive/HEAD", "ref: refs/heads/main\n")
        self.put("archive/config")
        self.put("archive/objects/private.go")
        self.put("archive/refs/.hidden.go")
        run = _Ripgrep.run
        configs = []

        def observe(rg, cwd, *args, config=None):
            if config:
                configs.append(config.read_bytes())
            return run(rg, cwd, *args, config=config)

        with patch.object(_Ripgrep, "run", observe):
            for glob in (None, "*.go"):
                for result in (explain("needle", self.root, glob), diagnose_search(self.root, "needle", ".", glob)):
                    self.assertEqual(result["files_searched"], 521)
                    self.assertTrue(result["coverage_complete"])
                    self.assertEqual(result["skipped_paths"], [])
                    self.assertNotEqual(result["status"], "matched")
        self.assertTrue(configs)
        self.assertNotIn(b"archive", b"".join(configs))

    def test_large_stats_stop_after_first_matching_line(self):
        self.large_files("needle\n" * 20)
        self.put("asset", "\0" * 100_000 + "\n\0")
        counts = []
        run = _Ripgrep.run

        def observe(rg, cwd, *args, **kwargs):
            code, out, err = run(rg, cwd, *args, **kwargs)
            if kwargs.get("config") and "--max-count" in args:
                self.assertTrue(kwargs["config"].read_bytes().startswith(b"--stats\n"))
                stats = out.rpartition(b"\0")[2]
                counts.append(int(stats.split()[0]))
            return code, out, err

        with patch.object(_Ripgrep, "run", observe):
            self.check("matched", 512, "report_match")
        self.assertEqual(counts, [1, 512])

    def test_argv_scans_require_a_full_count(self):
        self.put("a", "")
        last = self.put("b", "")
        run = _Ripgrep.run

        def interrupt(rg, cwd, *args, **kwargs):
            if phase not in args:
                return run(rg, cwd, *args, **kwargs)
            if missing_stats:
                code, out, err = run(rg, cwd, *args, **kwargs)
                return code, out[:out.rfind(b"\0") + 1], err
            last.unlink()
            last.mkdir()
            try:
                return run(rg, cwd, *args, **kwargs)
            finally:
                last.rmdir()
                last.touch()

        for phase in ("--text", "--fixed-strings"):
            for missing_stats in (False, True):
                with (self.subTest(phase=phase, missing_stats=missing_stats),
                      patch.object(_Ripgrep, "run", interrupt)):
                    report = diagnose_search(self.root, "needle")
                    self.assertEqual(report["status"], "partial", report)
                    self.assertFalse(report["coverage_complete"])
                    self.assertEqual(report["skipped_paths"], [])

    def test_large_directory_replacement(self):
        last = self.large_files()
        self.put(".ignore", "y\n")
        run = _Ripgrep.run
        for child in (True, False, None):
            def replace(rg, cwd, *args, **kwargs):
                if "--text" in args and last.is_file():
                    last.unlink()
                    last.mkdir()
                    if child:
                        self.put("last.go/y")
                elif "--files-without-match" in args and child is None:
                    last.rmdir()
                    last.touch()
                return run(rg, cwd, *args, **kwargs)

            with self.subTest(child=child), patch.object(_Ripgrep, "run", replace):
                report = diagnose_search(self.root, "needle")
                self.assertEqual((report["status"], report["files_searched"], report["matching_paths"]),
                                 ("partial", 512 if child is None else 511, []), report)
                self.assertFalse(report["coverage_complete"])
                self.assertEqual(report["skipped_paths"], [])
            if last.is_dir():
                shutil.rmtree(last)
                last.touch()

    def test_large_ignored_config_falls_back_once(self):
        self.large_files(width=0)
        self.put("café.go")
        run = _Ripgrep.run

        def ignore_config(rg, cwd, *args, **kwargs):
            nonlocal attempts
            if kwargs.pop("config", None):
                attempts += 1
            return run(rg, cwd, *args, **kwargs)

        for encoding, limit, expected in (("utf-8", 6, 1), ("iso8859-1", 3, 0)):
            attempts = 0
            with (self.subTest(encoding=encoding), patch("sys.getfilesystemencoding", return_value=encoding),
                  patch("diditsearch.explain._GLOB_LIMIT", 3000),
                  patch("diditsearch.explain._PROCESS_LIMIT", limit),
                  patch.object(_Ripgrep, "run", ignore_config)):
                report = self.check("matched", 513, "report_match", complete=not expected)
                self.assertEqual(report["matching_paths"], ["café.go"])
                self.assertEqual(attempts, expected)

    def test_large_scan_failures_survive_retries(self):
        self.put("hit.go")
        self.put("binary.go", "needle\0")
        run = _Ripgrep.run

        def launch(rg, cwd, *args, config=None):
            if "--text" not in args and "--fixed-strings" not in args:
                return run(rg, cwd, *args, config=config)
            if config and victim.name not in config.read_text(encoding="utf-8"):
                return run(rg, cwd, *args, config=config)
            step = next(steps, "ok")
            if step == "ignore":
                return run(rg, cwd, *args)
            if step == "remove":
                victim.unlink()
            if step == "directory":
                victim.unlink()
                victim.mkdir()
                self.put(victim / "decoy")
            if step == "restore":
                if victim.is_dir():
                    shutil.rmtree(victim)
                victim.touch()
            code, out, err = run(rg, cwd, *args, config=config)
            return (2 if step == "fail" else code), out, (b"warning" if step == "warn" else err)

        for actions in (("remove", "restore"), ("directory", "ignore", "restore"),
                        ("warn", "ignore"), ("fail", "restore"), ("ok", "ignore", "directory"),
                        ("directory",)):
            steps = iter(actions)
            victim = self.put(".dir.go/last.go" if actions[0] == "remove" else "last.go", "")
            threshold = 512 if actions == ("directory",) else 1
            with (self.subTest(actions=actions), patch("diditsearch.explain._LARGE_TREE", threshold),
                  patch.object(_Ripgrep, "run", launch)):
                report = diagnose_search(self.root, "needle", glob="*.go")
                self.assertFalse(report["coverage_complete"], report)
                self.assertEqual(report["matching_paths"], ["hit.go"], report)
                self.assertTrue(all(p["kind"] != "binary" or p["path"] == "binary.go"
                                    for p in report["skipped_paths"]), report)
            if victim.is_dir():
                shutil.rmtree(victim)
            else:
                victim.unlink(missing_ok=True)

    def test_large_unexpected_literal_name(self):
        self.large_files()
        run = _Ripgrep.run

        def unexpected(rg, cwd, *args, **kwargs):
            code, out, err = run(rg, cwd, *args, **kwargs)
            if "--fixed-strings" in args:
                return 0, b"./last.go/y\0" + out, err
            return code, out, err

        with patch.object(_Ripgrep, "run", unexpected):
            report = self.check("partial", None, "narrow_scope", complete=False)
            self.assertEqual(report["matching_files"], 0)

    def test_large_failed_check_stays_incomplete(self):
        last = self.large_files()
        run = _Ripgrep.run
        for vanish in (True, False):
            first = True

            def interrupt(rg, cwd, *args, **kwargs):
                nonlocal first
                if first and "--text" in args:
                    first = False
                    if vanish:
                        last.unlink()
                    code, out, err = run(rg, cwd, *args, **kwargs)
                    if vanish:
                        last.touch()
                    return code, out, err if vanish else b"warning"
                return run(rg, cwd, *args, **kwargs)

            with self.subTest(vanish=vanish), patch.object(_Ripgrep, "run", interrupt):
                self.check("partial", None, "narrow_scope", complete=False)

    def test_large_hidden_inventory_is_optional(self):
        self.large_files()
        hidden = self.put(".cache/file").parent
        scandir = os.scandir

        def unreadable(path):
            if str(path) == str(hidden):
                raise PermissionError
            return scandir(path)

        with self.subTest("unreadable"), patch("os.scandir", unreadable):
            self.check("no_match", 512, "narrow_scope", complete=False)
        for i in range(700):
            self.put(f".cache/{i}-{'x' * 90}")
        with patch("diditsearch.explain._OUTPUT_LIMIT", 65000):
            with self.subTest("limit"):
                report = self.check("no_match", 512, "narrow_scope", complete=False)
                self.assertIn("inventory limit", report["summary"])
            self.put(".ignore", "ignored.go\n")
            self.put("ignored.go")
            report = self.check("partial", 512, "narrow_scope", complete=False)
            self.assertEqual(report["skipped_paths"], [dict(path="ignored.go", kind="ignored", is_dir=False)])

    def test_large_unavailable_temp_directory(self):
        self.large_files().write_text("needle")
        for error in (FileNotFoundError, PermissionError):
            with self.subTest(error=error), patch("diditsearch.explain.TemporaryDirectory", side_effect=error):
                self.check("matched", 512, "report_match")

    def test_large_reader_error_is_not_a_config_failure(self):
        self.large_files()
        run = _Ripgrep.run

        def fail(rg, cwd, *args, **kwargs):
            if "--text" in args and kwargs.get("config"):
                raise OSError("reader failed")
            return run(rg, cwd, *args, **kwargs)

        with patch.object(_Ripgrep, "run", fail):
            self.check("error", None, "check_search", complete=False)

    def test_large_cut_name_is_not_a_hit_even_if_the_prefix_exists(self):
        self.large_files()
        self.put("a")
        self.put("b", "")
        self.put("b-ext", "")
        self.put("b-extra")
        run = _Ripgrep.run

        def cut(rg, cwd, *args, **kwargs):
            if "--fixed-strings" in args:
                rg.left = len(b"./a\0./b")
            return run(rg, cwd, *args, **kwargs)

        with patch.object(_Ripgrep, "run", cut):
            report = self.check("matched", None, "report_match", complete=False)
            self.assertEqual((report["matching_files"], report["matching_paths"]), (1, ["a"]))
            self.put("a", "")
            self.assertEqual(explain("needle", self.root)["status"], "partial")

    def test_large_output_preserves_complete_hits(self):
        self.large_files("needle", width=100)
        with patch("diditsearch.explain._OUTPUT_LIMIT", 105000):
            with self.subTest("agent"):
                report = self.check("matched", None, "report_match", complete=False)
                self.assertGreater(report["matching_files"], 0)
                self.assertLess(report["matching_files"], 512)
                self.assertIn("ripgrep output limit", report["summary"])
                self.assertTrue(all((self.root / name).is_file() for name in report["matching_paths"]))
            with self.subTest("cli"):
                report = explain("needle", self.root)
                self.assertEqual((report["status"], report["coverage_complete"]), ("matched", False), report)

    def test_large_root_search_with_bounded_processes_and_output(self):
        for i in range(800):
            self.put(f"src/{i:04}-{'x' * 60}.go", "other")
        self.put("vendor/last.go").write_bytes("needle".encode("utf-16"))
        self.put("src/binary.go", "needle" + "x" * 100_000 + "\0")
        self.put(".ignore", "ignored/\n")
        self.put("ignored/decoy.go")
        self.put(".cache/decoy.go")
        self.put("src/decoy.GO")
        self.put("src/.dot.go", "other")
        with patch("diditsearch.explain._PROCESS_LIMIT", 8), patch("diditsearch.explain._OUTPUT_LIMIT", 150_000):
            hit = self.check("matched", 802, "report_match", glob="*.go")
            self.assertEqual(hit["matching_paths"], ["vendor/last.go"])
            self.assertEqual(hit["matching_files"], 1)
            self.assertEqual([p["kind"] for p in hit["skipped_paths"]], ["ignored", "hidden", "binary"])
            miss = explain("absent", self.root)
            self.assertEqual((miss["status"], miss["files_searched"], miss["coverage_complete"]),
                             ("partial", 802, True))

    def test_large_clean_tree_proves_miss(self):
        for i in range(800):
            self.put(f"src/{i:04}-{'x' * 60}.go", "")
        with patch("diditsearch.explain._PROCESS_LIMIT", 6):
            self.check("no_match", 800, "report_scoped_miss")
            self.assertEqual(explain("needle", self.root, "*.go")["status"], "no_match")

    def test_matching_files_across_batches_and_at_process_limit(self):
        for i in range(40):
            self.put(f"{i:02}-{'x' * 80}.py", "needle\nneedle")
        with patch("diditsearch.explain._ARG_LIMIT", 1000):
            result = self.check("matched", 40, "report_match")
            self.assertEqual(result["matching_files"], 40)
            with patch("diditsearch.explain._PROCESS_LIMIT", 3):
                partial = self.check("matched", None, "report_match", complete=False)
            self.assertGreater(partial["matching_files"], 3)
            self.assertLess(partial["matching_files"], 40)
            self.assertEqual(partial["matching_paths"], result["matching_paths"])

    def test_matching_files_counts_hard_links_separately(self):
        original = self.put("a.py")
        try:
            (self.root / "b.py").hardlink_to(original)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Cannot create a hard link: {exc}")
        complete = self.check("matched", 2, "report_match")
        with patch("diditsearch.explain._PROCESS_LIMIT", 3):
            limited = self.check("matched", 2, "report_match", complete=False)
        for result in (complete, limited):
            self.assertEqual(result["matching_files"], 2)
            self.assertEqual(result["matching_paths"], ["a.py", "b.py"])

    @unittest.skipIf(os.name == "nt", "Requires POSIX filenames and long paths")
    def test_matching_files_includes_withheld_paths(self):
        self.put("unsafe:name")
        self.put(("x" * 128 + "/") * 8 + "caller.py")
        result = self.check("matched", 2, "report_match")
        self.assertEqual(result["matching_files"], 2)
        self.assertEqual(result["matching_paths"], [])

    def test_nested_repository_keeps_workspace_ignore_rules(self):
        self.put("pkg/.git/HEAD", "ref: refs/heads/main")
        self.put("pkg/src/item.py")
        self.put(".ignore", "pkg/\n")
        self.check("partial", 0, "review_file", "pkg/src/item.py")
        self.put(".ignore", "")
        self.put("pkg/.gitignore", "src/\n")
        self.check("partial", 0, "review_exclusions", "pkg/src")

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_directory_search_preserves_workspace_negations(self):
        self.put(".ignore", "!src/.hit\n!src/caller.py\n")
        self.put("src/.hit", "hidden target")
        self.put("src/.gitignore", "caller.py\n")
        self.put("src/caller.py")
        self.put("other/caller.py", "decoy")
        for literal, name in [("hidden target", ".hit"), ("needle", "caller.py")]:
            for glob in (None, "!*.txt"):
                result = self.check("matched", 2, "report_match", "src", glob, pattern=literal)
                self.assertEqual(result["matching_paths"], ["src/" + name])
        miss = self.check("no_match", 2, "review_path", "src", pattern="decoy")
        self.assertEqual(miss["matching_paths"], [])
        self.assertEqual(miss["next_step"]["path"], "other/caller.py")
        result = self.check("no_match", 1, "report_scoped_miss", "src", "!*.py")
        self.assertEqual(result["matching_paths"], [])

    def test_hidden_target_and_nested_repository_respect_parent_rules(self):
        self.put(".ignore", "!pkg/.src/.hit\n!pkg/.src/caller.py\n")
        self.put("pkg/.git/HEAD", "ref: refs/heads/main")
        self.put("pkg/.src/.gitignore", "caller.py\n")
        self.put("pkg/.src/.hit")
        self.put("pkg/.src/.sibling")
        self.put("pkg/.src/caller.py")
        result = self.check("matched", 2, "report_match", "pkg/.src")
        self.assertEqual(result["matching_paths"], ["pkg/.src/.hit", "pkg/.src/caller.py"])
        self.assertEqual(result["skipped_paths"][0]["path"], "pkg/.src/.sibling")
        self.check("matched", 1, "report_match", "pkg/.src/caller.py")
        self.put(".ignore", "/pkg/.src/\n")
        self.check("partial", 0, "review_exclusions", "pkg/.src")

    def test_ignored_parent_is_not_unhidden_by_explicit_directory(self):
        self.put(".gitignore", ".config/\n")
        self.put(".config/plugin/module.py")
        result = self.check("partial", 0, "review_exclusions", ".config/plugin")
        self.assertEqual(result["matching_paths"], [])

    def test_nested_ignore_negations_survive_outer_git_pruning(self):
        self.put(".git/HEAD", "ref: refs/heads/main")
        self.put(".gitignore", "/pkg/\n")
        self.put(".ignore", "!pkg/src/.hit\n!pkg/src/caller.py\n!pkg/src/blocked/decoy.py\n")
        self.put("pkg/.git/HEAD", "ref: refs/heads/main")
        self.put("pkg/src/visible.py", "unrelated")
        self.put("pkg/src/.hit")
        self.put("pkg/src/caller.py")
        self.put("pkg/src/.gitignore", "caller.py\nother.py\nblocked/\n")
        self.put("pkg/src/other.py", "decoy")
        self.put("pkg/src/blocked/decoy.py", "decoy")
        result = self.check("matched", 3, "report_match", "pkg/src")
        self.assertEqual(result["matching_files"], 2)
        self.assertEqual(result["matching_paths"], ["pkg/src/.hit", "pkg/src/caller.py"])
        self.check("matched", 1, "report_match", "pkg/src/caller.py")
        miss = self.check("partial", 3, "review_file", "pkg/src", pattern="decoy")
        self.assertEqual(miss["next_step"]["path"], "pkg/src/blocked/decoy.py")

    def test_reincluded_directory_still_respects_its_own_exclusions(self):
        self.put(".gitignore", "/pkg/\n")
        self.put(".ignore", "!pkg/src/.extra/\n!pkg/src/generated/\n")
        self.put("pkg/.git/HEAD", "ref: refs/heads/main")
        self.put("pkg/src/.gitignore", "generated/\n")
        self.put("pkg/src/generated/.gitignore", "skip.py\n!.hit\n")
        self.put("pkg/src/generated/.hit")
        self.put("pkg/src/generated/skip.py", "decoy")
        self.put("pkg/src/generated/app.py")
        self.put("pkg/src/.extra/item.py")
        self.put("pkg/src/other.py", "unrelated")
        result = self.check("matched", 4, "report_match", "pkg/src")
        self.assertEqual(result["matching_paths"], ["pkg/src/.extra/item.py", "pkg/src/generated/.hit",
                                                    "pkg/src/generated/app.py"])
        self.assertEqual(result["skipped_paths"][0]["path"], "pkg/src/generated/skip.py")

    def test_nested_git_pruning_skips_invalid_rules_in_excluded_tree(self):
        self.put(".gitignore", "/pkg/\n")
        self.put(".ignore", "!pkg/src/.hit\n")
        self.put("pkg/.git/HEAD", "ref: refs/heads/main")
        self.put("pkg/src/.gitignore", "blocked/\n")
        self.put("pkg/src/blocked/.ignore", "{bad\n")
        self.put("pkg/src/blocked/decoy.py", "decoy")
        self.put("pkg/src/main.py")
        result = self.check("matched", 1, "report_match", "pkg/src")
        self.assertEqual(result["matching_paths"], ["pkg/src/main.py"])
        self.check("partial", 1, "report_scoped_miss", "pkg/src", pattern="absent")
        with patch("diditsearch.explain._NESTED_LIMIT", 0):
            self.check("matched", None, "report_match", "pkg/src", complete=False)
            self.check("partial", None, "narrow_scope", "pkg/src", pattern="absent", complete=False)

    def test_narrower_path_avoids_malformed_rule_outside_glob(self):
        self.put("good/main.py")
        self.put("other/.ignore", "build/{\n")
        result = self.check("partial", None, "review_ignore_rules", ".", "good/*.py", complete=False)
        self.assertEqual(result["next_step"], {"action": "review_ignore_rules", "requires_approval": True})
        hit = self.check("matched", 1, "report_match", "good", complete=True)
        self.assertEqual(hit["matching_paths"], ["good/main.py"])

    def test_hidden_accounting_retains_ignore_failure(self):
        self.put(".gitignore", "src/\n")
        self.put("src/.ignore", "!.cache/\nbuild/{\n")
        self.put("src/.cache/caller.py")
        result = self.check("no_files", 0, "review_ignore_rules", "src", "*.py", complete=False)
        self.assertEqual(result["next_step"], {"action": "review_ignore_rules", "requires_approval": True})
        self.assertNotIn("build/{", json.dumps(result))

    def test_nested_replay_retains_ignore_failure_and_searches_verified_files(self):
        self.put(".gitignore", "/pkg/\n")
        self.put(".ignore", "!pkg/src/.cache/\n")
        self.put("pkg/.git/HEAD", "ref: refs/heads/main")
        self.put("pkg/src/.cache/.ignore", "build/{\n")
        self.put("pkg/src/.cache/decoy.py")
        self.put("pkg/src/main.py")
        hit = self.check("matched", None, "report_match", "pkg/src", complete=False)
        self.assertEqual(hit["matching_paths"], ["pkg/src/main.py"])
        self.assertEqual(hit["matching_files"], 1)
        for limit in (64, 4, 3):
            # The fourth process replays the rules. A later limit cannot undo that diagnosis.
            action = "review_ignore_rules" if limit >= 4 else "narrow_scope"
            with self.subTest(limit=limit), patch("diditsearch.explain._PROCESS_LIMIT", limit):
                result = self.check("partial", None, action, "pkg/src", pattern="absent", complete=False)
                if limit >= 4:
                    self.assertTrue(result["next_step"]["requires_approval"])

    @unittest.skipIf(os.name == "nt", "Requires a colon in a directory name")
    def test_ambiguous_ignore_diagnostic_keeps_generic_advice(self):
        self.put("dir:x/.ignore", "build/{\n")
        self.put("dir:x/caller.py")
        self.check("partial", None, "narrow_scope", complete=False)

    def test_empty_missing_bad_and_excluded(self):
        self.check("no_files", 0, "review_scope")
        self.check("missing_path", 0, "check_path", "missing", complete=False)
        self.put("src/item.js")
        self.check("error", None, "check_glob", glob="[", complete=False)
        for path in ("src", "src/item.js"):
            with patch("diditsearch.agent._explain", wraps=_explain) as search:
                result = self.check("no_files", 0, "review_glob", path, "*.py")
                search.assert_called_once()
                self.assertEqual(search.call_args.args, ("needle", self.root / path, "*.py"))
            self.assertEqual(result["next_step"], dict(action="review_glob", path=path,
                                                       glob=None, requires_approval=True))
        self.assertEqual(result["skipped_paths"], [dict(path=path, kind="excluded", is_dir=False)])

    def test_ignored_glob_and_explicit_path_remain_excluded(self):
        self.put(".gitignore", "src/ignored.py\n")
        self.put("src/ignored.py")
        self.put("src/visible.py", "other")
        for path, count in [("src", 1), ("src/ignored.py", 0)]:
            result = self.check("partial", count, "review_file", path, "*.py")
            self.assertEqual(result["skipped_paths"], [dict(path="src/ignored.py", kind="ignored", is_dir=False)])
            self.assertEqual(result["next_step"], dict(action="review_file", path="src/ignored.py",
                                                       requires_approval=True))

    def test_positive_glob_respects_reincluded_directory(self):
        self.put(".ignore", "!src/generated/\n!src/.allowed/\n")
        self.put("src/.gitignore", "generated/\nblocked/\n")
        self.put("src/generated/caller.py")
        self.put("src/generated/.cache/hidden.py")
        self.put("src/generated/other.js")
        self.put("src/.allowed/also.py")
        self.put("src/.allowed/.caller.py")
        self.put("src/blocked/ignored.py")
        for name in ("x", "y", "z"):
            self.put(f"src/{name}.py")
        result = self.check("matched", 6, "report_match", "src", "*.py")
        self.assertEqual(result["matching_files"], 6)
        self.assertEqual(result["matching_paths"], ["src/.allowed/.caller.py", "src/.allowed/also.py",
                                                    "src/generated/caller.py"])
        self.assertEqual([(p["path"], p["kind"]) for p in result["skipped_paths"]],
                         [("src/blocked/ignored.py", "ignored"), ("src/generated/.cache", "hidden")])
        result = self.check("matched", 1, "report_match", "src", "generated/*.py")
        self.assertEqual(result["matching_paths"], ["src/generated/caller.py"])

    def test_positive_glob_search_precedes_exclusion_inventory(self):
        self.put(".gitignore", "src/blocked/\n")
        self.put("src/a.py")
        for i in range(12):
            self.put(f"src/blocked/long-generated-filename-{i}.py")
        for local in (False, True):
            if local:
                self.put("src/.gitignore", "blocked/\n")
            # Allow both scan statistics blocks, then cut off the inventory.
            with patch("diditsearch.explain._OUTPUT_LIMIT", 500):
                result = self.check("matched", 1, "report_match", "src", "*.py", complete=False)
            self.assertEqual(result["matching_paths"], ["src/a.py"])

    def test_workspace_exclusion_skips_bad_rules_below_target(self):
        self.put(".gitignore", "/src/blocked/\n")
        self.put("src/caller.py")
        self.put("src/blocked/.ignore", "{bad\n")
        self.put("src/blocked/decoy.py")
        for glob in ("*.py", None, "!*.rs"):
            result = self.check("matched", 1, "report_match", "src", glob)
            self.assertEqual(result["matching_paths"], ["src/caller.py"])
            self.assertEqual(result["skipped_paths"][0]["path"], "src/blocked/decoy.py")

    def test_positive_glob_anchors_paths_and_keeps_explicitly_visible_parents(self):
        self.put(".ignore", "!.allowed/\n")
        self.put(".allowed/.caller.py")
        self.put("main.py", "other")
        result = self.check("matched", 2, "report_match", glob="*.py")
        self.assertEqual(result["matching_paths"], [".allowed/.caller.py"])
        self.put("src[1]/lib/a.py", "other")
        self.put("src[1]/deeper/lib/b.py")
        self.put("src1/lib/c.py")
        self.check("no_match", 1, "report_scoped_miss", "src[1]", "lib/*.py")

    def test_nested_replay_only_budgets_matching_names(self):
        self.put(".ignore", "!pkg/src/generated/\n")
        self.put(".gitignore", "/pkg/\n")
        self.put("pkg/.git/HEAD", "ref: refs/heads/main")
        self.put("pkg/src/.gitignore", "generated/\n")
        for i in range(257):
            self.put(f"pkg/src/{i}.js")
        self.check("no_files", 0, "review_glob", "pkg/src", "*.rs")
        self.put("pkg/src/generated/caller.py")
        result = self.check("matched", 1, "report_match", "pkg/src", "*.py")
        self.assertEqual(result["matching_paths"], ["pkg/src/generated/caller.py"])

    def test_positive_glob_does_not_repeat_long_prefix_before_scan(self):
        self.put(".git/HEAD", "ref: refs/heads/main")
        path = "/".join(["directory"] * 8)
        for i in range(12):
            self.put(f"{path}/f{i}.py", "other" if i else "needle")
        self.put(f"{path}/README.md")
        with patch("diditsearch.explain._OUTPUT_LIMIT", 2000):
            result = self.check("matched", 12, "report_match", path, "*.py")
        self.assertEqual(result["matching_paths"], [f"{path}/f0.py"])

    def test_glob_comment_is_not_turned_into_a_path(self):
        self.put(".git/HEAD", "ref: refs/heads/main")
        self.put("src/#draft/a.py", "other")
        self.put("src/visible.py")
        result = self.check("matched", 2, "report_match", "src", "#draft/*.py")
        self.assertEqual(result["matching_paths"], ["src/visible.py"])

    def test_selective_glob_with_many_empty_siblings(self):
        self.put(".git/HEAD", "ref: refs/heads/main")
        self.put("src/caller.py")
        for i in range(32):
            self.put(f"src/{i}.js")
            (self.root / f"src/empty-generated-directory-with-a-long-name-{i}").mkdir()
        with patch("diditsearch.explain._ARG_LIMIT", 1200), patch("diditsearch.explain._PROCESS_LIMIT", 12):
            result = self.check("matched", 1, "report_match", "src", "caller.py")
        self.assertEqual(result["matching_paths"], ["src/caller.py"])

    def test_glob_counts_selected_rule_in_hidden_folder(self):
        for i in range(512):
            self.put(f"f{i}.py", "other")
        self.put(".hidden/.gitignore", "")
        self.put(".hidden/other.py")
        result = self.check("no_match", 512, "report_scoped_miss", glob="{*.py,.gitignore}")
        self.assertEqual(result["summary"], "No match in the 512 text files searched. Skipped 2 hidden or ignored files.")
        self.assertEqual(result["skipped_paths"], [{"path": ".hidden", "kind": "hidden", "is_dir": True}])

    def test_large_ignored_siblings_do_not_spend_the_glob_search_budget(self):
        self.put(".gitignore", "src/cache-*/\n")
        self.put("src/caller.py")
        for i in range(24):
            self.put(f"src/cache-generated-directory-with-a-long-name-{i:02}/caller.py", "decoy")
        with patch("diditsearch.explain._ARG_LIMIT", 1200), patch("diditsearch.explain._OUTPUT_LIMIT", 500):
            result = self.check("matched", 1, "report_match", "src", "caller.py", complete=False)
        self.assertEqual(result["matching_paths"], ["src/caller.py"])

    def test_directory_batches_preserve_relative_globs_and_hidden_exclusions(self):
        self.put(".gitignore", "src/cache-*/\n")
        self.put("src/lib/caller.py")
        self.put("src/.other/caller.py", "decoy")
        for i in range(32):
            self.put(f"src/cache-generated-directory-with-a-long-name-{i}/caller.py", "decoy")
            self.put(f"src/module-{i}/lib/caller.py", "decoy")
        with patch("diditsearch.explain._ARG_LIMIT", 1200), patch("diditsearch.explain._PROCESS_LIMIT", 12):
            result = self.check("matched", 1, "report_match", "src", "lib/*.py")
        self.assertEqual(result["matching_paths"], ["src/lib/caller.py"])

    def test_negative_glob_filters_before_enumerating_sibling_trees(self):
        self.put(".gitignore", "src/cache-*/\n")
        self.put("src/caller.py")
        for i in range(32):
            self.put(f"src/cache-generated-directory-with-a-long-name-{i}/caller.py", "decoy")
            self.put(f"src/mod{i}/other.js")
        with patch("diditsearch.explain._ARG_LIMIT", 1200), patch("diditsearch.explain._PROCESS_LIMIT", 12):
            result = self.check("matched", 1, "report_match", "src", "!*.js")
        self.assertEqual(result["matching_paths"], ["src/caller.py"])

    def test_negative_globs_apply_below_the_target(self):
        self.put(".ignore", "")
        self.put("src[1]/lib/one.py")
        self.put("src[1]/deep/lib/two.py")
        self.put("src[1]/deep/main.py", "other")
        self.check("matched", 2, "report_match", "src[1]", "!lib/one.py")
        self.check("no_match", 1, "report_scoped_miss", "src[1]", "!lib/")
        self.check("matched", 3, "report_match", "src[1]", "!src*/")

    def test_glob_reaches_hidden_caller_without_loading_ignored_rules(self):
        self.put(".gitignore", "src/.cache/\n")
        self.put("src/.github/workflow.yml")
        self.put("src/.cache/.ignore", "{bad\n")
        self.put("src/.cache/decoy.yml")
        for path in ("src", "."):
            with self.subTest(path=path):
                result = self.check("matched", 1 if path == "src" else 2, "report_match", path, "*")
                self.assertEqual(result["matching_paths"], ["src/.github/workflow.yml"])

    def test_ignored_siblings_do_not_force_a_probe_per_hidden_parent(self):
        self.put(".gitignore", "src/cache-*/\n")
        for i in range(24):
            self.put(f"src/cache-generated-directory-with-a-long-name-{i}/.ignore", "{bad\n")
            self.put(f"src/.github/module-{i}/workflow.yml", "other")
        caller = "src/.github/" + "m" * 100 + "/workflow.yml"
        self.put(caller)
        config = self.put("external", "--glob=!*\n")
        with (patch.dict(os.environ, {"RIPGREP_CONFIG_PATH": str(config)}),
              patch.object(_Ripgrep, "run", autospec=True, side_effect=_Ripgrep.run) as run,
              patch("diditsearch.explain._ARG_LIMIT", 1200), patch("diditsearch.explain._PROCESS_LIMIT", 12)):
            result = self.check("matched", 25, "report_match", "src", "*")
        self.assertEqual(result["matching_paths"], [caller])
        [filters] = [c.kwargs["config"] for c in run.call_args_list if c.kwargs.get("config")]
        self.assertFalse(filters.exists())

    @unittest.skipIf(os.name == "nt", "Windows disallows newlines in filenames")
    def test_multiline_directory_filter_stops_before_spilling(self):
        self.put(".gitignore", "src/cache-*/\n")
        self.put("src/.github/workflow.yml")
        for i in range(24):
            (self.root / f"src/cache-generated-directory-with-a-long-name-\n{i}").mkdir()
        with patch("diditsearch.explain._ARG_LIMIT", 1200):
            self.check("partial", None, "narrow_scope", "src", "*", complete=False)

    def check_outer_filter_fallback(self, suffix, reason):
        self.put(".ignore", "/inner/decoy.py\n")
        self.put("inner/.git/HEAD", "ref: refs/heads/main")
        self.put("inner/.gitignore", "cache-*/\n")
        self.put("inner/decoy.py", "needle excluded")
        self.put("inner/cache-ignored/hidden.py", "needle excluded")
        self.put("inner/-", "needle excluded\0")
        for i in range(40):
            self.put(f"inner/file {i:02}.py", "other")
        self.put("inner/main.py")
        for i in range(30):
            (self.root / "inner" / f"cache-generated-directory-with-a-long-name-{i}{suffix}").mkdir()

        # Scale down the argv budget so the sibling filters require a spill.
        with patch("diditsearch.explain._ARG_LIMIT", 1200):
            for pattern, status, action, hits in [
                ("needle", "matched", "report_match", ["inner/main.py"]),
                ("excluded", "partial", "narrow_scope", []),
            ]:
                with self.subTest(pattern=pattern):
                    report = explain(pattern, self.root / "inner")
                    self.assertEqual(report["status"], status, report)
                    self.assertFalse(report["coverage_complete"])
                    self.assertIn(reason, report["detail"])
                    result = self.check(status, None, action, "inner", pattern=pattern, complete=False)
                    self.assertEqual(result["matching_paths"], hits)
                    self.assertEqual(result["matching_files"], len(hits))

    def outer_scope(self):
        self.put(".ignore", "/inner/excluded.py\n")
        self.put("inner/.git/HEAD", "ref: refs/heads/main")
        self.put("inner/.gitignore", "cache-*/\nwide*\n")
        for i in range(40):
            (self.root / "inner" / f"cache-generated-directory-with-a-long-name-{i}").mkdir()
        self.enterContext(patch("diditsearch.explain._ARG_LIMIT", 1200))
        self.enterContext(patch("diditsearch.explain._GLOB_LIMIT", 1500))

    def test_large_non_ascii_miss(self):
        self.large_files("plain text")
        result = diagnose_search(self.root, "café")
        self.assertEqual((result["status"], result["files_searched"]), ("no_match", 512))
        self.assertTrue(result["coverage_complete"])
        with patch("diditsearch.explain.TemporaryDirectory", side_effect=PermissionError) as config:
            self.assertEqual(diagnose_search(self.root, "café"), result)
            config.assert_called_once()

    def test_encoding_check_counts_files_replaced_by_directories(self):
        run = _Ripgrep.run

        def replace(rg, cwd, *args, **kwargs):
            if "--invert-match" in args:
                self.assertEqual(kwargs.get("config") is not None, use_config)
                last.unlink()
                last.mkdir()
            return run(rg, cwd, *args, **kwargs)

        for use_config in (False, True):
            last = self.large_files("café") if use_config else self.put("last.go", "café")
            with self.subTest(config=use_config), patch.object(_Ripgrep, "run", replace):
                self.assertEqual(diagnose_search(self.root, "café")["status"], "matched")
                self.assertTrue(last.is_file())
                report = diagnose_search(self.root, "中")
                self.assertTrue(last.is_dir())
                self.assertEqual(report["status"], "partial")
                self.assertFalse(report["coverage_complete"])
                self.assertIn("encoding could not be checked", report["summary"])
                self.assertEqual(report["next_step"], {"action": "narrow_scope"})
            if last.is_dir():
                last.rmdir()

    def test_config_encoding_check_distinguishes_invalid_text_from_missing_stats(self):
        self.put("a.txt").write_bytes(b"caf\xe9")
        self.enterContext(patch("diditsearch.explain._LARGE_TREE", 1))
        result = diagnose_search(self.root, "café")
        self.assertEqual(result["next_step"], {"action": "review_encoding", "requires_approval": True})
        self.assertIn("invalid UTF-8", result["summary"])
        self.assertIn("Ask before retrying", result["summary"])
        run = _Ripgrep.run

        def omit_stats(rg, cwd, *args, **kwargs):
            if "--invert-match" in args:
                self.assertIsNotNone(kwargs.get("config"))
                return 1, b"", b""
            return run(rg, cwd, *args, **kwargs)

        with patch.object(_Ripgrep, "run", omit_stats):
            result = diagnose_search(self.root, "café")
        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["coverage_complete"])
        self.assertIn("encoding could not be checked", result["summary"])
        self.assertEqual(result["next_step"], {"action": "narrow_scope"})

    @patch("diditsearch.explain._PROBE_SECONDS", 3)
    def test_encoding_check_joins_outer_groups_after_inventory(self):
        self.outer_scope()
        for i in range(20):
            self.put(f"inner/f{i:02}", "other")
        run = _Ripgrep.run
        calls = []

        def record(rg, cwd, *args, **kwargs):
            calls.append(args)
            return run(rg, cwd, *args, **kwargs)

        with patch.object(_Ripgrep, "run", record):
            result = diagnose_search(self.root, "é", "inner")
        self.assertTrue(result["coverage_complete"])
        first_probe = next(i for i, args in enumerate(calls) if "--ignore-case" in args)
        # The HEAD inventory and streaming search follow the quiet case probes.
        self.assertIn("--files", calls[-2])
        self.assertIn("HEAD", calls[-2])
        self.assertIn("--files-with-matches", calls[-1])
        self.assertIn("!/inner", calls[-1])
        self.assertGreater(len(calls) - 2, first_probe)
        self.assertTrue(all("--quiet" in args and "--ignore-case" in args for args in calls[first_probe:-2]))
        exact = calls[:first_probe]
        self.assertGreater(sum("--fixed-strings" in args for args in exact), 1)
        self.assertEqual([args for args in exact if "--invert-match" in args], [exact[-1]])
        self.assertEqual(len(exact[-1]) - exact[-1].index("--") - 1, 20)

        calls.clear()
        with patch.object(_Ripgrep, "run", record):
            self.check("no_match", 20, "retry_ignore_case", "inner", pattern="OTHER")
        self.assertEqual(sum("--ignore-case" in args for args in calls), 1)

    def test_encoding_check_reports_limit_after_examples(self):
        self.put("a.txt", "text")
        self.put("b.bin", "\0")
        with patch("diditsearch.explain._PROCESS_LIMIT", 5):
            result = diagnose_search(self.root, "é")
        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["coverage_complete"])
        self.assertEqual(result["files_searched"], 1)
        self.assertEqual(result["skipped_paths"][0]["path"], "b.bin")
        self.assertIn("encoding could not be checked", result["summary"])
        self.assertIn("process limit", result["summary"])
        self.assertEqual(result["next_step"], {"action": "narrow_scope"})

    def test_outer_first_probe_precedes_planning_and_long_names_use_groups(self):
        self.outer_scope()
        self.put("inner/a")
        last = "z" * 60
        self.put("inner/b", "other")
        self.put("inner/" + last)
        with patch("diditsearch.explain._prune", wraps=_prune) as prune:
            result = self.check("matched", 3, "report_match", "inner")
        self.assertEqual(result["matching_paths"], ["inner/a", "inner/" + last])
        self.assertFalse(any(last in call.args[0] for call in prune.call_args_list))

    def test_outer_short_group_keeps_hit_once_across_retries(self):
        self.outer_scope()
        self.put("inner/a", "")
        self.put("inner/b")
        last = self.put("inner/c", "")
        run = _Ripgrep.run

        def short_group(rg, cwd, *args, **kwargs):
            if "--fixed-strings" not in args or len(args[args.index("--") + 1:]) == 1:
                return run(rg, cwd, *args, **kwargs)
            last.unlink()
            last.mkdir()
            try:
                return run(rg, cwd, *args, **kwargs)
            finally:
                last.rmdir()
                last.touch()

        for limit, searched in ((10, None), (64, 3)):
            with (patch.object(_Ripgrep, "run", short_group),
                  patch("diditsearch.explain._PROCESS_LIMIT", limit)):
                result = self.check("matched", searched, "report_match", "inner", complete=False)
                self.assertEqual(result["matching_files"], 1)
                self.assertEqual(result["matching_paths"], ["inner/b"])

    def test_outer_retries_failed_groups_in_order(self):
        self.outer_scope()
        for name in "abc":
            self.put("inner/" + name)
        run = _Ripgrep.run

        def fail_group(rg, cwd, *args, **kwargs):
            if phase in args and len(args[args.index("--") + 1:]) > 1:
                if phase == "--fixed-strings":
                    raise OSError("reader failed")
                return 2, b"", b"unreadable"
            return run(rg, cwd, *args, **kwargs)

        with patch.object(_Ripgrep, "run", fail_group):
            for phase in ("--files-without-match", "--files-with-matches", "--fixed-strings"):
                with self.subTest(phase=phase):
                    result = self.check("matched", 3, "report_match", "inner", complete=False)
                    self.assertEqual(result["matching_paths"], ["inner/a", "inner/b", "inner/c"])

    @unittest.skipIf(os.name == "nt", "Uses POSIX read permissions")
    def test_outer_mixed_permissions_preserve_late_hit(self):
        self.outer_scope()
        for i in range(23):
            path = self.put(f"inner/f{i:02}", "needle" if i == 22 else "other")
            if i % 2:
                path.chmod(0)
                if os.access(path, os.R_OK):
                    self.skipTest("Current user can read mode-zero files")
        self.assertEqual(explain("needle", self.root / "inner")["status"], "matched")

    def test_outer_order_keeps_nested_hit_before_later_siblings(self):
        self.outer_scope()
        self.put("inner/a", "other")
        self.put("inner/b/hit")
        for i in range(8):
            self.put(f"inner/z{i}", "other")
        for parent in ("inner", "inner/b"):
            for i in range(50):
                self.put(f"{parent}/wide-generated-file-with-a-long-name-{i}")
        with patch("diditsearch.explain._PROCESS_LIMIT", 9):
            result = self.check("matched", None, "report_match", "inner", complete=False)
        self.assertEqual(result["matching_paths"], ["inner/b/hit"])

    @unittest.skipIf(os.name == "nt", "Windows disallows tabs in filenames")
    def test_outer_skipped_names_do_not_spend_processes(self):
        self.outer_scope()
        for i in range(12):
            self.put("inner/" + "a" * 50 + f"\t{i}", "other")
        self.put("inner/hit")
        for i in range(50):
            self.put(f"inner/wide-generated-file-with-a-long-name-{i}")
        with patch("diditsearch.explain._PROCESS_LIMIT", 8):
            result = self.check("matched", None, "report_match", "inner", complete=False)
        self.assertEqual(result["matching_paths"], ["inner/hit"])

    def test_outer_dense_listing_keeps_first_hit(self):
        self.outer_scope()
        self.put("inner/a")
        for i in range(40):
            self.put(f"inner/z-generated-file-{i:02}", "other")
        with patch("diditsearch.explain._OUTPUT_LIMIT", 1400):
            self.assertEqual(explain("needle", self.root / "inner")["status"], "matched")

    def test_outer_sibling_exclusions_can_spill(self):
        self.outer_scope()
        for i in range(20):
            self.put(f"inner/wide-generated-file-with-a-long-name-{i}")
            self.put(f"inner/f{i:02}", "other")
        self.put("inner/z")
        # Five growing groups, plus inventories. Singles would take over 60.
        self.enterContext(patch("diditsearch.explain._GLOB_LIMIT", 2000))
        with patch("diditsearch.explain._PROCESS_LIMIT", 20):
            result = self.check("matched", 21, "report_match", "inner")
        self.assertEqual(result["matching_paths"], ["inner/z"])

    def test_outer_wide_ignored_siblings_leave_room_for_hit(self):
        self.outer_scope()
        self.put("inner/main.py", "NEEDLE")
        self.put("inner/excluded.py")
        for i in range(60):
            self.put(f"inner/wide-generated-file-with-a-long-name-{i}")
        with patch("diditsearch.explain._OUTPUT_LIMIT", 1000):
            self.assertEqual(explain("NEEDLE", self.root / "inner")["status"], "matched")
            hit = self.check("matched", 1, "report_match", "inner", ignore_case=True, complete=False)
            self.assertEqual(hit["matching_paths"], ["inner/main.py"])
            self.check("partial", 1, "narrow_scope", "inner", complete=False)

    def test_outer_miss_requires_final_inventory(self):
        self.outer_scope()
        self.put("inner/main.py", "other")
        run = _Ripgrep.run

        def interrupt(rg, cwd, *args, **kwargs):
            if args[:4] == ("--files", "--null", "--no-ignore", "--hidden"):
                if failure == "warning":
                    return 0, b"", b"warning"
                if failure == "exit":
                    return 2, b"", b""
                rg.left = 1
            return run(rg, cwd, *args, **kwargs)

        with patch.object(_Ripgrep, "run", interrupt):
            for failure in ("warning", "exit", "output"):
                with self.subTest(failure=failure):
                    self.check("partial", 1, "narrow_scope", "inner", complete=False)

    def test_outer_vanished_candidate_is_not_ignored(self):
        self.outer_scope()
        file = self.put("inner/main.py")
        self.put("inner/other.py", "other")
        run = _Ripgrep.run

        def remove_before_walk(rg, cwd, *args, **kwargs):
            if "--no-ignore-vcs" in args:
                file.unlink(missing_ok=True)
            return run(rg, cwd, *args, **kwargs)

        with patch.object(_Ripgrep, "run", remove_before_walk):
            report = self.check("partial", None, "narrow_scope", "inner", complete=False)
        self.assertEqual(report["skipped_paths"], [])

    def test_outer_batches_verify_all_candidates_before_a_miss(self):
        self.outer_scope()
        for i in range(40):
            self.put(f"inner/file [{i:02}] with spaces.py", "other")
        self.put("inner/cache-bad/.ignore", "[z-a]\n")
        last = "inner/" + "z" * 50 + ".py"
        self.put(last)
        # Allow that probe to spill while still forcing the outer fallback.
        self.enterContext(patch("diditsearch.explain._GLOB_LIMIT", 4000))
        for i in range(60):
            (self.root / "inner" / f"cache-extra-generated-directory-with-a-long-name-{i}").mkdir()
        self.assertEqual(explain("needle", self.root / "inner")["status"], "matched")
        self.check("matched", 41, "report_match", "inner")
        self.check("matched", 41, "report_match", "inner", pattern="NEEDLE", ignore_case=True)
        self.check("no_match", 41, "report_scoped_miss", "inner", pattern="absent")
        self.put(".ignore", f"/{last}\n")
        self.check("partial", 40, "report_scoped_miss", "inner")

    @patch("diditsearch.explain._GLOB_LIMIT", 1500)
    def test_outer_filters_exceed_spill_budget(self):
        self.put("inner/" + "a" * 50 + "/file.py", "needle excluded")
        self.check_outer_filter_fallback("", "Too many directory filters.")

    @unittest.skipIf(os.name == "nt", "Windows disallows tabs in filenames")
    def test_outer_limit_reports_single_file_retry(self):
        self.outer_scope()
        self.put("inner/" + "a" * 27 + "\t/file.py")
        # The directory filters exceed the spill budget. The retry fits but contains a tab.
        with patch("diditsearch.explain._GLOB_LIMIT", 2000):
            result = self.check("partial", None, "narrow_scope", "inner", complete=False)
        self.assertEqual(result["summary"], "Cannot encode directory filters as single-line globs.")

    @unittest.skipIf(os.name == "nt", "Windows disallows tabs in filenames")
    def test_outer_filters_cannot_encode_tabs(self):
        self.put("inner/" + "a" * 50 + "\t/file.py", "needle excluded")
        self.check_outer_filter_fallback("\t", "Cannot encode directory filters as single-line globs.")

    @unittest.skipIf(os.name == "nt", "Windows disallows tabs in filenames")
    def test_outer_filters_skip_unencodable_candidate_before_hit(self):
        self.put("inner/" + "a" * 151 + "\t/file.py", "needle excluded")
        self.check_outer_filter_fallback("\t", "Cannot encode directory filters as single-line globs.")

    def test_nested_replay_only_budgets_matching_hidden_names(self):
        self.put(".ignore", "!pkg/src/.allowed/\n")
        self.put(".gitignore", "/pkg/\n")
        self.put("pkg/.git/HEAD", "ref: refs/heads/main")
        self.put("pkg/src/.allowed/caller.py")
        self.put("pkg/src/.allowed/other.js")
        with patch("diditsearch.explain._NESTED_LIMIT", 1):
            result = self.check("matched", 1, "report_match", "pkg/src", "*.py")
        self.assertEqual(result["matching_paths"], ["pkg/src/.allowed/caller.py"])

    def test_empty_glob_does_not_inventory_unrelated_names(self):
        for i in range(12):
            self.put(f"long-generated-filename-{i}.json")
        with patch("diditsearch.explain._OUTPUT_LIMIT", 180):
            self.check("no_files", 0, "review_glob", glob="*.rs")

    @unittest.skipIf(os.name == "nt", "Windows normalizes trailing spaces in directory names")
    def test_trailing_space_in_an_empty_sibling_does_not_prune_a_match(self):
        self.put(".git/HEAD", "ref: refs/heads/main")
        self.put("src/keep/caller.py")
        (self.root / "src/keep ").mkdir()
        result = self.check("matched", 1, "report_match", "src", "*.py")
        self.assertEqual(result["matching_paths"], ["src/keep/caller.py"])

    def test_glob_is_valid_when_parent_excludes_a_locally_visible_caller(self):
        self.put("src/.cache/caller.py")
        self.check("no_files", 0, "review_exclusions", "src", "*.py")
        self.put(".gitignore", "src/\n")
        self.put("src/.ignore", "!.cache/\n")
        result = self.check("partial", 0, "review_file", "src", "*.py")
        self.assertEqual(result["next_step"]["path"], "src/.cache/caller.py")
        self.assertEqual(result["skipped_paths"][0]["kind"], "ignored")

    def test_hidden_binary_and_directory_examples(self):
        self.put("src/.hidden")
        self.put("src/visible", "other")
        result = self.check("no_match", 1, "report_scoped_miss", "src")
        self.assertNotIn("path", result["next_step"])
        self.assertEqual(result["skipped_paths"][0]["path"], "src/.hidden")
        self.put("other/.cache/file")
        self.put("other/data.bin", "\0needle")
        result = self.check("partial", 0, "review_exclusions", "other")
        self.assertEqual(result["skipped_paths"], [dict(path="other/.cache", kind="hidden", is_dir=True),
                                                   dict(path="other/data.bin", kind="binary", is_dir=False)])

    def test_incomplete_accounting_preserves_status(self):
        self.put("visible")
        interrupted = self.check("partial", None, "narrow_scope", timeout=1e-10, complete=False)
        self.assertEqual(interrupted["matching_files"], 0)
        with patch("diditsearch.explain._OUTPUT_LIMIT", 1):
            self.check("partial", None, "narrow_scope", complete=False)
        warning = b"rg: ./.gitignore: line 1: error parsing glob 'bad{': unclosed alternate group"
        for code, err in [(2, warning), (1, b"rg: ./other: " + warning), (1, warning + b"\nother error")]:
            with patch.object(_Ripgrep, "run", return_value=(code, b"", err)):
                self.check("partial", None, "narrow_scope", complete=False)
        with patch("diditsearch.explain._PROCESS_LIMIT", 4):
            self.check("matched", 1, "report_match", complete=False)
            self.check("no_match", 1, "narrow_scope", pattern="absent", complete=False)

    def test_ancestor_rules_and_cwd_cannot_expand_workspace(self):
        self.put("src/target.py")
        (self.root.parent / ".ignore").write_text("workspace/\n")
        with chdir(self.root.parent), patch.object(_Ripgrep, "run", autospec=True, side_effect=_Ripgrep.run) as run:
            self.check("matched", 1, "report_match", "src/target.py", "src/*.py")
            self.check("matched", 1, "report_match")
            for call in run.call_args_list:
                self.assertTrue(call.args[1].is_relative_to(self.root))

    def test_link_and_descendants(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "secret").write_text("needle")
        link = self.root / "link"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
        doc = self.put("docs/file", "other")
        self.check("no_match", 1, "report_scoped_miss", "docs")
        doc.unlink()
        for root, path in [(self.root, "link/secret"), (self.root, "link"), (link, ".")]:
            with self.assertRaises(ValueError):
                diagnose_search(root, "needle", path)
        self.put("visible", "other")
        self.check("no_match", 1, "report_scoped_miss")
