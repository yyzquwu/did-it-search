import json
import os
import shutil
import subprocess
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from diditsearch.agent import diagnose_search
from diditsearch.explain import _rg_path, explain


@unittest.skipUnless(shutil.which("rg"), "ripgrep is unavailable")
class ExplainTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def put(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def check(self, status, count, pattern="needle", path=".", glob=None, **kwargs):
        return self.report(status, count, pattern, path, glob, **kwargs)["detail"]

    def report(self, status, count, pattern="needle", path=".", glob=None, **kwargs):
        kwargs.setdefault("timeout", 20.0)
        result = explain(pattern, self.root / path, glob, **kwargs)
        self.assertEqual(set(result), {"status", "detail", "files_searched", "skipped_paths", "coverage_complete"})
        self.assertEqual((result["status"], result["files_searched"]), (status, count), result)
        self.assertTrue(result["detail"])
        self.assertIsInstance(result["coverage_complete"], bool)
        self.assertEqual(json.loads(json.dumps(result)), result)
        return result

    @staticmethod
    def skip(path, kind, is_dir=False, rule=None):
        return dict(path=path, kind=kind, is_dir=is_dir, rule=rule)

    def test_invalid_utf8_only_qualifies_encoding_sensitive_misses(self):
        for codec, word in [("latin1", "café"), ("cp1252", "€"), ("shift_jis", "日本"), ("gbk", "中文")]:
            with self.subTest(codec=codec):
                self.put("a.txt", ("Test " + word).encode(codec))
                report = self.report("partial", 1, word)
                self.assertFalse(report["coverage_complete"])
                self.assertIn("UTF-8", report["detail"])
                self.assertTrue(self.report("no_match", 1, "absent")["coverage_complete"])
                self.check("matched", 1, "Test")
                for query in (word, "absent", "KEY"):
                    result = diagnose_search(self.root, query, ignore_case=True)
                    self.assertEqual(result["status"], "partial")
                    self.assertFalse(result["coverage_complete"])
                    self.assertIn("invalid UTF-8", result["summary"])
                    self.assertEqual(result["next_step"], {"action": "review_encoding", "requires_approval": True})
                result = diagnose_search(self.root, "find", ignore_case=True)
                self.assertEqual(result["status"], "no_match")
                self.assertTrue(result["coverage_complete"])

    def test_invalid_lines_and_binary_exclusions(self):
        self.put("a.txt", b"")
        self.put("b.txt", b"ok\r\n" + b"x" * 100000 + "€".encode())
        self.put("le.txt", b"\xff\xfe" + "café".encode("utf-16le"))
        self.put("be.txt", b"\xfe\xff" + "café".encode("utf-16be"))
        self.assertTrue(self.report("no_match", 4, "中")["coverage_complete"])
        self.put("data.bin", b"\x80\x00")
        report = self.report("partial", 4, "中")
        self.assertTrue(report["coverage_complete"])
        self.assertEqual(report["skipped_paths"], [self.skip("data.bin", "binary")])
        for bad in (b"\xc0\x80", b"\xed\xa0\x80", b"\xf4\x90\x80\x80", b"\xe2\x82"):
            with self.subTest(bad=bad):
                self.put("a.txt", b"ok\r\n" + b"x" * 100000 + bad)
                self.assertFalse(self.report("partial", 4, "中")["coverage_complete"])
                self.assertTrue(self.report("matched", 4, "café")["coverage_complete"])

    def test_encoding_check_only_covers_searched_text(self):
        self.put(".gitignore", b"ignored.txt\n")
        self.put("ignored.txt", b"\xff")
        self.put("other.dat", b"\xff")
        self.put("a.txt", b"ok")
        self.assertTrue(self.report("partial", 1, "é", glob="*.txt")["coverage_complete"])
        self.put("a.txt", b"\xff")
        with patch("diditsearch.explain._PROCESS_LIMIT", 2):
            report = explain("é", self.root)
        self.assertEqual(report["status"], "partial")
        self.assertFalse(report["coverage_complete"])

    @unittest.skipUnless(os.name == "posix", "POSIX command-line batches")
    def test_long_paths_leave_room_for_validation_and_exclusion_counts(self):
        for i in range(100):
            self.put(f"{i:03}" + "x" * 165, b"ok")
        with patch("diditsearch.explain._ARG_LIMIT", 1200), patch("diditsearch.explain._PROCESS_LIMIT", 45):
            self.assertTrue(self.report("no_match", 100, "é")["coverage_complete"])

    def test_validation_never_spends_the_literal_search_budget(self):
        path = self.put("a.txt", b"\xff" + "café".encode())
        with patch("diditsearch.explain._PROCESS_LIMIT", 3):
            self.assertEqual(explain("café", path)["status"], "matched")
            miss = explain("中", path)
            self.assertEqual(miss["status"], "partial")
            self.assertFalse(miss["coverage_complete"])
            self.assertIn("process limit", miss["detail"])

    def test_literal_case_and_exact_count(self):
        self.put("plain.txt", b"-needle[.]\nsecond\n")
        self.put("empty.txt", b"")
        self.put("case.txt", b"-NEEDLE[.]\nsecond\n")
        self.put("-", b"different")
        self.check("matched", 4, "-needle[.]\nsecond")
        self.check("no_match", 4, "-needle.")
        self.check("no_match", 4, "-Needle[.]")
        self.check("matched", 1, "different", "-")
        self.check("no_match", 1, path="empty.txt")

    @unittest.skipUnless(os.name == "nt", "Windows executable lookup")
    def test_executable_resolution_uses_absolute_path_entries(self):
        installed = _rg_path()
        self.assertIsNotNone(installed)
        self.put("rg.exe", b"")
        with chdir(self.root), patch.dict(os.environ, {"PATH": os.pathsep.join((".", str(Path(installed).parent)))}):
            self.assertEqual(_rg_path(), installed)
            with patch.dict(os.environ, {"PATH": "."}):
                self.assertIsNone(_rg_path())

    def test_missing_empty_and_glob_scope(self):
        self.put("other/migrations/a.js", b"needle")
        self.put("repo/migrations/a.js", b"different")
        self.put("repo/deep/migrations/a.js", b"needle")
        self.check("missing_path", 0, path="missing")
        self.check("missing_path", 0, path="repo/migrations/a.js/child")
        self.check("no_files", 0, path="repo", glob="*.rs")
        self.check("no_match", 1, path="repo", glob="/migrations/*.js")
        self.check("matched", 2, path="repo", glob="**/migrations/*.js")
        self.check("no_files", 0, path="repo/deep/migrations/a.js", glob="!*.js")
        self.check("error", None, path="repo", glob="[")
        self.check("error", None, pattern="bad\0pattern")

    def test_glob_and_explicit_paths_cannot_override_ignores(self):
        self.put(".gitignore", b"/repo/generated/\n/repo/ignored.ts\n")
        self.put("repo/generated/a.ts", b"needle")
        self.put("repo/ignored.ts", b"needle")
        self.put("repo/kept.ts", b"different")
        self.put("outside.ts", b"needle")
        for path, count in (("repo", 1), ("repo/generated", 0), ("repo/ignored.ts", 0),
                            ("repo/generated/a.ts", 0)):
            with self.subTest(path=path):
                detail = self.check("partial", count, path=path, glob="*.ts")
                self.assertIn("ignored", detail)
        self.check("matched", 1, "different", "repo", "*.ts")
        self.check("no_files", 0, path="repo", glob="*.rs")

    def test_explicit_pruning_handles_glob_metacharacters_and_unicode(self):
        self.put(".ignore", b"unrelated/\n")
        folder = "caf\u00e9[!,^-]"
        self.put(f"{folder}/target.txt", b"different")
        self.put(f"{folder}/target.txt.extra", b"needle")
        self.put(f"{folder}/target.tx", b"needle")
        self.put(f"{folder}more/target.txt", b"needle")
        self.check("no_match", 1, path=f"{folder}/target.txt", glob="*.txt")

    def test_binary_requires_full_classification_and_utf16_is_decoded(self):
        self.put("early.txt", b"\x00needle")
        self.put("late.txt", b"needle\n" + b"x\n" * 40_000 + b"\x00")
        self.put("plain.txt", b"different")
        detail = self.check("partial", 1)
        self.assertIn("2 binary", detail)
        self.put("utf16.txt", "needle".encode("utf-16"))
        detail = self.check("matched", 2)
        self.assertIn("2 binary", detail)
        self.check("partial", 0, path="late.txt")

    def test_nul_check_uses_decoded_bytes_on_long_or_invalid_lines(self):
        binary = [b"\0needle", b"nee\0dle\r", b"needle\0", b"\xff\0\xff\n",
                  b"line\r\n" * 20000 + b"needle\0", b"x" * 1_100_000 + b"\0\r\n"]
        text = [b"", b"\xff\r\n", b"x" * 1_100_000 + b"\xffa+b[.]"]
        for codec in ("utf-16-le", "utf-16-be"):
            binary.append("\ufeffneedle\0".encode(codec))
            text.append("\ufeffa+b[.]".encode(codec))
        for i, data in enumerate(binary + text):
            self.put(str(i), data)
        detail = self.check("partial", len(text))
        self.assertIn(f"{len(binary)} binary", detail)
        self.check("matched", len(text), "a+b[.]")
        self.check("partial", len(text), "a+b.")

    def test_hidden_git_metadata_and_configuration(self):
        self.put(".git/metadata.txt", b"needle")
        self.put(".hidden.txt", b"needle")
        self.put("scope/visible.txt", b"NEEDLE")
        config = self.put("other/config", b"--ignore-case\n--hidden\n--no-ignore\n")
        with patch.dict(os.environ, {"RIPGREP_CONFIG_PATH": str(config)}):
            self.check("no_match", 1, path="scope")
            self.check("no_match", 2)
        self.check("matched", 2, glob="*.txt")
        self.put(".ignore", b"!.hidden.txt\n")
        self.check("matched", 3)
        self.check("matched", 2, glob="!visible.txt")
        self.check("no_files", 0, path=".git")
        self.check("no_files", 0, glob="**/metadata.txt")

    def test_nested_repository_uses_its_own_gitignore(self):
        (self.root / ".git").mkdir()
        self.put(".gitignore", b"/child/\n")
        self.put("child/main.py", b"needle\n")
        (self.root / "child/.git").mkdir()
        self.check("matched", 1, path="child")
        self.check("matched", 1, path="child/main.py")

    def test_git_ignores_stop_at_each_checkout(self):
        (self.root / ".git").mkdir()
        self.put(".gitignore", b"*.py\n")
        self.put("plain/hit.py", b"needle")
        self.put("pkg/src/hit.py", b"needle")
        (self.root / "pkg/.git").mkdir()
        self.put("pkg/.gitignore", b"blocked.py\n*.js\n")
        self.put("pkg/src/blocked.py", b"needle")
        self.put("pkg/sub/.git", b"gitdir: ../.git/modules/sub\n")
        self.put("pkg/sub/src/hit.js", b"needle")

        for path, count in ((".", 2), ("pkg", 2), ("pkg/src", 1), ("pkg/src/hit.py", 1),
                            ("pkg/sub", 1), ("pkg/sub/src", 1), ("plain", 0)):
            status = "matched" if count else "partial"
            with self.subTest(path=path, interface="cli"):
                self.check(status, count, path=path)
            with self.subTest(path=path, interface="agent"):
                result = diagnose_search(self.root, "needle", path)
                self.assertEqual((result["status"], result["files_searched"]), (status, count))
                self.assertNotIn("pkg/src/blocked.py", result["matching_paths"])
                self.assertNotIn("plain/hit.py", result["matching_paths"])

    def test_explicit_and_reincluded_hidden_directories(self):
        self.put(".github/workflows/ci.yml", b"needle\n")
        self.check("matched", 1, path=".github/workflows")
        self.put(".ignore", b"!.github/\n")
        self.check("matched", 1, glob="*.yml")
        self.put("outside.yml", b"other\n")
        self.check("matched", 2, glob="*.yml")
        self.put(".ignore", b".github/\n")
        self.assertIn("ignored", self.check("partial", 0, path=".github/workflows"))

    def test_parent_ripgrep_ignore_can_exclude_a_nested_repository(self):
        self.put("inner/main.py", b"needle\n")
        (self.root / "inner/.git").mkdir()
        for name in (".ignore", ".rgignore"):
            with self.subTest(name=name):
                rule = self.put(name, b"/inner/\n")
                self.check("partial", 0, path="inner/main.py")
                self.check("partial", 0, path="inner")
                rule.unlink()
                self.check("matched", 1, path="inner/main.py")

    def test_outer_rule_preserves_selection_and_skips_ignored_subtrees(self):
        (self.root / "inner/.git").mkdir(parents=True)
        self.put("inner/.ignore", b"!.visible\n")
        self.put("inner/.visible", b"needle\n")
        self.put(".ignore", b"/inner/\n")
        self.assertIn("ignored", self.check("partial", 0, path="inner"))
        self.put(".ignore", b"/unrelated/\n")
        self.put("inner/.gitignore", b"generated/\n")
        self.put("inner/generated/.ignore", b"[z-a]\n")
        self.put("inner/generated/nested/file", b"ignored\n")
        self.check("matched", 1, path="inner")
        for i in range(70):
            self.put(f"inner/pkgs/pkg{i}/main.py", b"other\n")
        self.check("matched", 71, path="inner", timeout=30)

    def test_many_ignored_siblings_do_not_hide_one_eligible_file(self):
        (self.root / "inner/.git").mkdir(parents=True)
        self.put(".ignore", b"/unrelated/\n")
        self.put("inner/.gitignore", b"cache-*/\n")
        self.put("inner/main.txt", b"needle\n")
        # A smaller argv budget triggers the same fallback with fewer directories.
        for i in range(30):
            (self.root / "inner" / f"cache-generated-exports-{i:03}").mkdir()
        with patch("diditsearch.explain._ARG_LIMIT", 1024):
            self.check("matched", 1, path="inner")
            self.put(".ignore", b"/inner/\n")
            self.check("partial", 0, path="inner")

    def test_linked_paths_and_descendants(self):
        self.put("outside/file.txt", b"needle")
        self.put("scope/file.txt", b"different")
        try:
            (self.root / "scope" / "link").symlink_to(self.root / "outside", target_is_directory=True)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"Cannot create a directory symlink: {exc}")
        self.assertEqual(self.report("no_match", 1, path="scope")["skipped_paths"], [])
        self.check("error", None, path="scope/link/file.txt")

    def test_unreadable_file_keeps_count_unknown_and_preserves_a_confirmed_hit(self):
        locked = self.put("blocked.txt", b"different")
        self.put("available.txt", b"needle")
        if os.name == "nt":
            import msvcrt

            file = self.enterContext(locked.open("r+b"))
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            locked.chmod(0)
            self.addCleanup(locked.chmod, 0o600)
            if os.access(locked, os.R_OK):
                self.skipTest("This user can read files with no read permissions")
        self.assertIn("could not read", self.check("partial", None, "absent"))
        self.check("matched", None)
        self.put(".ignore", b"blocked.txt\n")
        self.assertIn("ignored", self.check("partial", 1, "absent", glob="*.txt", timeout=40))

    def test_deadline_output_and_process_limits(self):
        self.put("directory-with-a-long-name/file.txt", b"needle")
        self.assertIn("time limit", self.check("partial", None, timeout=0))
        with patch("diditsearch.explain._OUTPUT_LIMIT", 12):
            self.assertIn("output limit", self.check("partial", None))
        with patch("diditsearch.explain._PROCESS_LIMIT", 2):
            self.assertIn("process limit", self.check("partial", None))
        with patch("diditsearch.explain._PROCESS_LIMIT", 3):
            report = self.report("matched", 1)
            self.assertIn("process limit", report["detail"])
            self.assertFalse(report["coverage_complete"])

    def test_accounting_flags_and_observed_evidence_on_interruption(self):
        self.put(".gitignore", b"generated/\n")
        self.put("generated/client.ts", b"needle")
        self.put("a.txt", b"needle")
        self.put("b.txt", b"\0needle")
        self.assertFalse(self.report("missing_path", 0, path="missing")["coverage_complete"])
        self.assertFalse(self.report("partial", None, timeout=0)["coverage_complete"])
        self.assertTrue(self.report("no_files", 0, glob="*.rs")["coverage_complete"])
        with patch("diditsearch.explain._PROCESS_LIMIT", 4):
            report = self.report("matched", 1)
        self.assertFalse(report["coverage_complete"])
        self.assertIn("1 ignored, 1 binary", report["detail"])
        self.assertEqual(report["skipped_paths"], [self.skip("generated/client.ts", "ignored"),
                                                   self.skip("b.txt", "binary")])

    def test_hidden_inventory_limit_preserves_completed_visible_miss(self):
        self.put("visible.txt", b"other")
        for i in range(12):
            self.put(f".cache/long-generated-filename-{i}.txt", b"needle")
        with patch("diditsearch.explain._OUTPUT_LIMIT", 500):
            report = self.report("no_match", 1)
        self.assertFalse(report["coverage_complete"])
        self.assertIn("output limit", report["detail"])

    def test_hidden_directory_and_binary_are_reported_separately(self):
        self.put(".gitignore", b"other/\n")
        self.put(".git/metadata.txt", b"needle")
        self.put("nested/.github/workflows/ci.yml", b"needle")
        self.put("visible/.a.txt", b"needle")
        self.put("visible/.b.txt", b"needle")
        self.put("z.bin", b"\x00needle")
        self.put("a.txt", b"other")
        report = self.report("partial", 1)
        self.assertTrue(report["coverage_complete"])
        self.assertEqual(report["skipped_paths"], [self.skip("nested/.github", "hidden", True),
                                                   self.skip("z.bin", "binary"),
                                                   self.skip("visible/.a.txt", "hidden")])
        report = self.report("no_files", 0, path="nested")
        self.assertTrue(report["coverage_complete"])
        self.assertEqual(report["skipped_paths"], [self.skip(".github", "hidden", True)])
        report = self.report("matched", 1, path="nested/.github")
        self.assertEqual(report["skipped_paths"], [])

    def test_grouping_is_stable_and_keeps_single_ignored_file(self):
        self.put(".gitignore", b"generated/\ncache-*/\n")
        self.put("generated/client.ts", b"needle")
        self.put("cache-b/sub/b.ts", b"needle")
        self.put("cache-b/a.ts", b"needle")
        self.put("cache-a/a.ts", b"needle")
        self.put("cache-a/b.ts", b"needle")
        self.put("visible.txt", b"other")
        expected = [self.skip("cache-a", "ignored", True), self.skip("cache-b", "ignored", True),
                    self.skip("generated/client.ts", "ignored")]
        for _ in range(2):
            report = self.report("partial", 1)
            self.assertTrue(report["coverage_complete"])
            self.assertEqual(report["skipped_paths"], expected)

    def test_grouping_keeps_same_named_directories_separate_within_scope(self):
        self.put("src/.gitignore", b"*.generated.ts\n")
        for folder in ("one/lib", "two/lib"):
            for name in ("a", "b"):
                self.put(f"src/{folder}/{name}.generated.ts", b"needle")
        self.put("src/two/lib/app.ts", b"other")
        self.assertEqual(self.report("partial", 1, path="src")["skipped_paths"], [
            self.skip("one", "ignored", True),
            self.skip("two/lib/a.generated.ts", "ignored"),
            self.skip("two/lib/b.generated.ts", "ignored"),
        ])

    def test_a_subtree_with_searched_files_keeps_specific_ignored_examples(self):
        self.put(".gitignore", b"*.generated.ts\n")
        self.put("src/a.generated.ts", b"needle")
        self.put("src/b.generated.ts", b"needle")
        self.put("src/app.ts", b"other")
        self.assertEqual(self.report("partial", 1)["skipped_paths"], [
            self.skip("src/a.generated.ts", "ignored"), self.skip("src/b.generated.ts", "ignored"),
        ])

    def test_explicit_file_paths_are_relative_to_parent(self):
        self.put(".gitignore", b"generated/\n")
        self.put("generated/client.ts", b"needle")
        report = self.report("partial", 0, path="generated/client.ts")
        self.assertEqual(report["skipped_paths"], [self.skip("client.ts", "ignored")])
        report = self.report("no_files", 0, path="generated/client.ts", glob="*.rs")
        self.assertEqual(report["skipped_paths"], [self.skip("client.ts", "excluded")])

    @unittest.skipUnless(shutil.which("git"), "Git is unavailable")
    def test_ignored_caller_gets_verified_rule_in_git_repository(self):
        home = self.root / ".home"
        home.mkdir()
        self.enterContext(patch.dict(os.environ, {
            **{key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")},
            "HOME": str(home), "USERPROFILE": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
        }, clear=True))
        subprocess.run(["git", "init", "-q", "--template=", str(self.root)], check=True, capture_output=True, timeout=15)
        self.put(".gitignore", b"# generated SDK\ngenerated/\n")
        self.put("generated/client.ts", b"legacy_export();\n")
        self.put("app.ts", b"startServer();\n")
        report = self.report("partial", 1, "legacy_export")
        self.assertTrue(report["coverage_complete"])
        self.assertEqual(report["skipped_paths"], [self.skip("generated/client.ts", "ignored", rule={
            "source": ".gitignore", "line": 2, "pattern": "generated/",
        })])
