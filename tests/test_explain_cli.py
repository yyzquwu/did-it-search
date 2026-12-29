import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from diditsearch.cli import main
from diditsearch.explain import _rg_path


ROOT = Path(__file__).resolve().parents[1]


class ExplainCliTests(unittest.TestCase):
    def run_cli(self, *args, cwd=ROOT):
        return subprocess.run([sys.executable, "-I", "-m", "diditsearch", "explain", "--timeout=20", *args],
                              cwd=cwd, capture_output=True, timeout=30)

    def run_shell(self, cmd, root):
        if os.name == "nt":
            script = Path(root, "follow-up.ps1")
            script.write_text(f"{cmd}\nexit $LASTEXITCODE\n", encoding="utf-8-sig")
            argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(script)]
        else:
            argv = ["sh", "-c", cmd]
        return subprocess.run(argv, cwd=root, capture_output=True, timeout=20)

    def test_status_exit_codes_and_streams(self):
        for status, code, count in (("matched", 0, 1), ("no_match", 1, 2), ("no_files", 1, 0),
                                    ("missing_path", 2, None), ("partial", 2, None), ("error", 2, None)):
            report = dict(status=status, detail="Search diagnosis", files_searched=count)
            for as_json in (False, True):
                out, err = StringIO(), StringIO()
                args = ["explain", "--timeout", "0.25", *(["--json"] if as_json else []), "--", "-literal", "-file"]
                with (self.subTest(status=status, as_json=as_json),
                      patch("diditsearch.explain_cli._explain", return_value=report) as engine,
                      redirect_stdout(out), redirect_stderr(err)):
                    self.assertEqual(main(args), code)
                    engine.assert_called_once_with("-literal", "-file", None, timeout=0.25,
                                                   executable=_rg_path(), cli_counts={})
                    if as_json:
                        self.assertEqual(err.getvalue(), "")
                        self.assertEqual(json.loads(out.getvalue()), dict(report, follow_up_argv=None))
                    else:
                        used, empty = (err, out) if code == 2 else (out, err)
                        self.assertIn("Search diagnosis", used.getvalue())
                        self.assertEqual(empty.getvalue(), "")

    def test_readme_search_can_be_broadened_explicitly(self):
        args = ("createGrepTool", "src/diditsearch", "--glob", "*.rs")
        run = self.run_cli(*args, "--json")
        self.assertEqual((run.returncode, run.stderr), (1, b""))
        report = json.loads(run.stdout)
        self.assertEqual((report["status"], report["files_searched"]), ("no_files", 0))
        follow_up = report["follow_up_argv"]
        self.assertEqual(follow_up, [_rg_path(),
                                     "--no-config", "-l", "-F", "--", *args[:2]])
        rerun = subprocess.run(follow_up, cwd=ROOT, capture_output=True, timeout=20)
        self.assertEqual((rerun.returncode, rerun.stderr), (0, b""))
        self.assertIn(b"pi_adapter.mjs", rerun.stdout)
        hit = self.run_cli(*args[:2], "--json")
        self.assertEqual((hit.returncode, hit.stderr), (0, b""))
        self.assertEqual(json.loads(hit.stdout)["status"], "matched")

    def test_glob_with_hidden_candidate_does_not_broaden_the_search(self):
        with TemporaryDirectory() as tmp:
            Path(tmp, ".folder").mkdir()
            Path(tmp, ".folder/a.py").write_bytes(b"hit")
            Path(tmp, "public.txt").write_bytes(b"hit synthetic")
            args = ("hit", ".", "--glob", "*.py")
            run = self.run_cli(*args, "--json", cwd=tmp)
            report = json.loads(run.stdout)
            self.assertEqual((run.returncode, report["status"], report["files_searched"]), (1, "no_files", 0))
            self.assertEqual(report["skipped_paths"], [
                dict(path=".folder", kind="hidden", is_dir=True, rule=None)])
            self.assertIsNone(report["follow_up_argv"])
            human = self.run_cli(*args, cwd=tmp)
            self.assertIn(b"Skipped: .folder/ (hidden)", human.stdout)
            self.assertIn(b"may contain the match", human.stdout)
            self.assertNotIn(b"without the glob", human.stdout)

    def test_glob_retry_for_an_explicit_file_keeps_line_output(self):
        with TemporaryDirectory() as tmp:
            Path(tmp, "public.txt").write_bytes(b"hit synthetic\n")
            run = self.run_cli("hit", "public.txt", "--glob", "*.py", "--json", cwd=tmp)
            argv = json.loads(run.stdout)["follow_up_argv"]
            self.assertEqual(argv[1:], ["--no-config", "-n", "-F", "--", "hit", "public.txt"])
            retry = subprocess.run(argv, cwd=tmp, capture_output=True, timeout=20, check=True)
            self.assertEqual(retry.stdout.splitlines(), [b"1:hit synthetic"])

    def test_json_follow_up_keeps_the_executable_used_for_the_search(self):
        exe = _rg_path()
        self.assertIsNotNone(exe)
        with (TemporaryDirectory() as tmp,
              patch("diditsearch.explain_cli._rg_path", side_effect=[exe]) as lookup,
              patch("diditsearch.explain._rg_path", lookup),
              redirect_stdout(StringIO()) as out):
            Path(tmp, "app.py").write_text("needle\n")
            self.assertEqual(main(["explain", "needle", tmp, "--glob", "*.rs", "--json", "--timeout=20"]), 1)
            self.assertEqual(json.loads(out.getvalue())["follow_up_argv"][0], exe)
            lookup.assert_called_once_with()

    def test_printed_follow_up_round_trips_hostile_arguments(self):
        name = "- dir '$(echo injected) & echo bad; %TEMP% [x]\u2018\u2019\u201a\u201b"
        pattern = '-text " & echo unexpected; \\' + "'$(echo injected) " + chr(96) + " $HOME %TEMP%"
        with TemporaryDirectory() as tmp:
            target = Path(tmp, name)
            target.mkdir()
            (target / "match.txt").write_text(pattern + "\n", encoding="utf-8")
            args = ("--glob=*.rs", "--", pattern, name)
            run = self.run_cli(*args, cwd=tmp)
            self.assertEqual((run.returncode, run.stderr), (1, b""))
            self.assertNotIn(b"match.txt", run.stdout)
            command = run.stdout.decode().splitlines()[-1].strip()
            follow_up = self.run_shell(command, tmp)
            self.assertEqual((follow_up.returncode, follow_up.stderr), (0, b""))
            self.assertEqual(follow_up.stdout.decode().splitlines(), [str(Path(name, "match.txt"))])
            structured = self.run_cli("--json", *args, cwd=tmp)
            argv = json.loads(structured.stdout)["follow_up_argv"]
            self.assertEqual(argv[-3:], ["--", pattern, name])
            direct = subprocess.run(argv, cwd=tmp, capture_output=True, timeout=20)
            self.assertEqual((direct.returncode, direct.stdout, direct.stderr),
                             (0, follow_up.stdout, b""))

    def test_no_glob_retry_for_vanished_target(self):
        report = dict(status="no_files", detail="Glob selected no files.", files_searched=0)
        with TemporaryDirectory() as tmp:
            target = Path(tmp, "gone")
            target.mkdir()
            target.rmdir()
            with patch("diditsearch.explain_cli._explain", return_value=report), redirect_stdout(StringIO()) as out:
                self.assertEqual(main(["explain", "--json", "--glob=*.rs", "hit", str(target)]), 1)
            self.assertEqual(json.loads(out.getvalue()), dict(report, follow_up_argv=None))

    def test_no_glob_retry_on_stat_error(self):
        report = dict(status="no_files", detail="Glob selected no files.", files_searched=0)
        with (patch("diditsearch.explain_cli._explain", return_value=report),
              patch("diditsearch.explain_cli._rg_path", return_value="rg"),
              patch.object(Path, "stat", side_effect=PermissionError("denied")),
              redirect_stdout(StringIO()) as out):
            self.assertEqual(main(["explain", "--json", "--glob=*.rs", "hit", "."]), 1)
        self.assertEqual(json.loads(out.getvalue()), dict(report, follow_up_argv=None))

    def test_follow_up_treats_lone_dash_as_a_filename(self):
        with TemporaryDirectory() as tmp:
            Path(tmp, "-").write_text("-needle\n", encoding="utf-8")
            result = self.run_cli("--json", "--glob=*.rs", "--", "-needle", "-", cwd=tmp)
            self.assertEqual(result.returncode, 1)
            argv = json.loads(result.stdout)["follow_up_argv"]
            self.assertEqual(argv[-3:], ["--", "-needle", "./-"])
            run = subprocess.run(argv, input=b"", cwd=tmp, capture_output=True, timeout=20)
            self.assertEqual((run.returncode, run.stdout.splitlines()), (0, [b"1:-needle"]))

    def test_nonprinting_input_cannot_add_terminal_commands(self):
        detail = "Glob selected no files.\x1b[0m\ninjected"
        report = dict(status="no_files", detail=detail, files_searched=0)
        args = ["explain", "--glob=*.rs", "first\nsecond"]
        with patch("diditsearch.explain_cli._explain", return_value=report):
            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(args), 1)
            self.assertNotIn("\x1b", out.getvalue())
            self.assertNotIn("\ninjected", out.getvalue())
            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(main([*args, "--json"]), 1)
            self.assertEqual(json.loads(out.getvalue())["follow_up_argv"][-4:],
                             ["--multiline", "--", "first\nsecond", "."])

    def test_git_metadata_has_no_follow_up(self):
        with TemporaryDirectory() as tmp:
            Path(tmp, ".git").mkdir()
            run = self.run_cli("needle", ".git", "--glob", "*.rs", "--json", cwd=tmp)
        self.assertEqual((run.returncode, run.stderr), (1, b""))
        self.assertIsNone(json.loads(run.stdout)["follow_up_argv"])

    def test_ignored_file_follow_up_is_opt_in_and_respects_the_requested_path(self):
        with TemporaryDirectory() as tmp, TemporaryDirectory() as home, patch.dict(os.environ):
            # Rule attribution requires a known Git configuration and no global excludes.
            for key in list(os.environ):
                if key.upper().startswith("GIT_"):
                    del os.environ[key]
            os.environ.update(HOME=home, USERPROFILE=home, XDG_CONFIG_HOME=home)
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", "--template="], cwd=root, check=True)
            (root / ".gitignore").write_bytes(b"/source/-\n")
            (root / "source").mkdir()
            (root / "source" / "-").write_bytes(b"-needle\nsecond\n")
            (root / "source" / "visible").write_bytes(b"other\n")
            pattern = "-needle\nsecond"
            for cwd, path, expected in ((root, "source", "source/-"), (root, "source/-", "source/-"),
                                        (root / "source", "-", "./-")):
                with self.subTest(path=path):
                    run = self.run_cli("--json", "--", pattern, path, cwd=cwd)
                    self.assertEqual((run.returncode, run.stderr), (2, b""))
                    report = json.loads(run.stdout)
                    self.assertTrue(report["coverage_complete"])
                    self.assertEqual(report["skipped_paths"], [{
                        "path": "-", "kind": "ignored", "is_dir": False,
                        "rule": {"source": ".gitignore", "line": 1, "pattern": "/source/-"},
                    }])
                    argv = report["follow_up_argv"]
                    self.assertEqual(argv[0], _rg_path())
                    self.assertEqual(argv[-4:], ["--multiline", "--", pattern, expected])
                    hit = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=20)
                    self.assertEqual((hit.returncode, hit.stderr), (0, b""))
                    if path == "source":
                        self.assertEqual(hit.stdout.replace(b"\\", b"/").splitlines(), [b"source/-"])
                    else:
                        self.assertIn(b":1:-needle", hit.stdout)
            human = self.run_cli("--", pattern, "source", cwd=root)
            self.assertEqual((human.returncode, human.stdout), (2, b""))
            self.assertIn(b".gitignore:1  /source/-", human.stderr)
            self.assertIn(b"Use --json", human.stderr)
            self.assertNotIn(b":1:-needle", human.stderr)

    def test_hidden_file_follow_up_round_trips_in_the_shell(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            name = ".- dir '$(echo injected) & echo bad; %TEMP% [x]"
            pattern = '-text " & echo unexpected; \\' + "'$(echo injected) " + chr(96)
            (root / name).write_text(pattern + "\n", encoding="utf-8")
            run = self.run_cli("--", pattern, ".", cwd=root)
            self.assertEqual((run.returncode, run.stderr), (1, b""))
            self.assertIn(b" (hidden)", run.stdout)
            self.assertNotIn(b":1:", run.stdout)
            command = run.stdout.decode().splitlines()[-1].strip()
            hit = self.run_shell(command, root)
            self.assertEqual((hit.returncode, hit.stderr), (0, b""))
            self.assertEqual(hit.stdout.splitlines(), [name.encode()])

    def test_unrelated_hidden_examples_keep_the_diagnosis_without_a_command(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "visible").write_bytes(b"other")
            (root / ".editorconfig").write_bytes(b"other")
            (root / ".github").mkdir()
            (root / ".github" / "ci.yml").write_bytes(b"actions/checkout")
            run = self.run_cli("actions/checkout", ".", cwd=root)
            structured = self.run_cli("actions/checkout", ".", "--json", cwd=root)
            self.assertEqual((run.returncode, structured.returncode), (1, 1))
            report = json.loads(structured.stdout)
            self.assertEqual((report["status"], report["files_searched"]), ("no_match", 1))
            self.assertIn(b"Skipped: .editorconfig (hidden)", run.stdout)
            self.assertIn(b"Skipped: .github/ (hidden)", run.stdout)
            self.assertIsNone(report["follow_up_argv"])
            self.assertNotIn(b"To check only", run.stdout)

    def test_mixed_skips_need_a_unique_path_clue(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ignore").write_bytes(b"generated.txt\n")
            (root / "generated.txt").write_bytes(b"other")
            (root / "data.bin").write_bytes(b"\0other")
            name = ".generated 'checkout & tools"
            (root / name).write_bytes(b"checkout")
            for pattern, expected in (("missing", None), ("generated", None), ("checkout", name)):
                with self.subTest(pattern=pattern):
                    run = self.run_cli(pattern, "--json", cwd=root)
                    self.assertEqual(run.returncode, 2)
                    report = json.loads(run.stdout)
                    self.assertEqual({s["kind"] for s in report["skipped_paths"]},
                                     {"ignored", "hidden", "binary"})
                    argv = report["follow_up_argv"]
                    self.assertEqual(argv and argv[-1], expected)
            human = self.run_cli("checkout", cwd=root)
            hit = self.run_shell(human.stderr.decode().splitlines()[-1].strip(), root)
            self.assertEqual(hit.stdout.splitlines(), [name.encode()])

    def test_glob_can_narrow_ignored_files_to_one(self):
        with TemporaryDirectory() as tmp:
            Path(tmp, ".ignore").write_bytes(b"*.txt\n*.py\n")
            Path(tmp, "other.txt").write_bytes(b"other")
            Path(tmp, "caller.py").write_bytes(b"needle")
            for glob, expected in (("*.*", None), ("*.py", "caller.py")):
                with self.subTest(glob=glob):
                    run = self.run_cli("needle", "--glob", glob, "--json", cwd=tmp)
                    argv = json.loads(run.stdout)["follow_up_argv"]
                    self.assertEqual(argv and argv[-1], expected)

    def test_omitted_ignore_file_counts_as_a_second_skip(self):
        with TemporaryDirectory() as tmp:
            Path(tmp, ".ignore").write_bytes(b".ignore\ngenerated.txt\n")
            Path(tmp, "generated.txt").write_bytes(b"needle")
            args = ("needle", ".", "--glob", "*")
            report = json.loads(self.run_cli(*args, "--json", cwd=tmp).stdout)
            self.assertEqual([s["path"] for s in report["skipped_paths"]], ["generated.txt"])
            self.assertIn("2 ignored", report["detail"])
            self.assertIsNone(report["follow_up_argv"])
            human = self.run_cli(*args, cwd=tmp)
            self.assertIn(b"Skipped examples:", human.stderr)
            self.assertNotIn(b"To check", human.stderr)

    def test_directory_follow_up_prints_only_the_matching_name(self):
        for name in (".env", ".pgpass", ".htpasswd", ".kubeconfig", "terraform.tfstate", "tokens.py", "auth.ts"):
            with self.subTest(name=name), TemporaryDirectory() as tmp:
                Path(tmp, ".ignore").write_text(name + "\n")
                Path(tmp, name).write_bytes(b"pg synthetic\n")
                for path in (".", name):
                    run = self.run_cli("pg", path, "--json", cwd=tmp)
                    report = json.loads(run.stdout)
                    self.assertEqual(report["skipped_paths"][0]["path"], name)
                    argv = report["follow_up_argv"]
                    hit = subprocess.run(argv, cwd=tmp, capture_output=True, timeout=20, check=True)
                    if path == ".":
                        self.assertEqual(argv[5:], ["-l", "-F", "--", "pg", name])
                        self.assertEqual(hit.stdout.splitlines(), [name.encode()])
                    else:
                        self.assertEqual(argv[5:], ["-H", "-n", "-F", "--", "pg", name])
                        self.assertEqual(hit.stdout.splitlines(), [f"{name}:1:pg synthetic".encode()])

    def test_pg_path_clue_only_reports_the_filename(self):
        with TemporaryDirectory() as tmp:
            Path(tmp, ".editorconfig").write_bytes(b"other")
            Path(tmp, ".pgpass").write_bytes(b"pg synthetic")
            human = self.run_cli("pg", ".", cwd=tmp)
            self.assertIn(b"only the filename", human.stdout)
            hit = self.run_shell(human.stdout.decode().splitlines()[-1].strip(), tmp)
            self.assertEqual(hit.stdout.splitlines(), [b".pgpass"])

    def test_windows_follow_up_quotes_special_paths(self):
        from diditsearch.explain_cli import _shell_command

        with patch("diditsearch.explain_cli.os.name", "nt"):
            command = _shell_command(["rg", "--", "checkout", ".it's & [tools]"])
        self.assertIn("""-ArgumentList '"--" "checkout" ".it''s & [tools]"'""", command)

    def test_no_follow_up_for_grouped_or_binary_skips_or_a_confirmed_hit(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ignore").write_bytes(b"generated/\nignored.txt\n")
            (root / "generated").mkdir()
            for name in ("generated/a.txt", "generated/b.txt", "ignored.txt"):
                (root / name).write_bytes(b"needle\n")
            (root / "binary.txt").write_bytes(b"\x00needle")
            (root / "visible.txt").write_bytes(b"needle\n")
            hit = json.loads(self.run_cli("needle", "--json", cwd=root).stdout)
            self.assertEqual(hit["status"], "matched")
            self.assertIsNone(hit["follow_up_argv"])
            (root / "visible.txt").unlink()
            (root / "ignored.txt").unlink()
            miss = json.loads(self.run_cli("needle", "--json", cwd=root).stdout)
            self.assertEqual(miss["status"], "partial")
            self.assertEqual({(s["kind"], s["is_dir"]) for s in miss["skipped_paths"]},
                             {("ignored", True), ("binary", False)})
            self.assertIsNone(miss["follow_up_argv"])

    def test_follow_up_rechecks_the_candidate_is_an_ordinary_file_in_scope(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp, "scope")
            root.mkdir()
            (root / "directory").mkdir()
            (root / ".git").mkdir()
            outside = Path(tmp, "outside")
            outside.write_bytes(b"needle")
            (root / ".git" / "metadata").write_bytes(b"needle")
            try:
                (root / "link").symlink_to(outside)
            except OSError as exc:
                self.skipTest(f"Cannot create a symbolic link: {exc}")
            report = dict(status="partial", detail="Some files were skipped.", files_searched=0,
                          coverage_complete=True)
            for path in ("directory", ".git/metadata", "../outside", "link"):
                entry = dict(path=path, kind="ignored", is_dir=False, rule=None)
                with (self.subTest(path=path), redirect_stdout(StringIO()) as out,
                      patch("diditsearch.explain_cli._explain", return_value=dict(report, skipped_paths=[entry]))):
                    self.assertEqual(main(["explain", "--json", path, str(root)]), 2)
                    self.assertIsNone(json.loads(out.getvalue())["follow_up_argv"])

    def test_skip_diagnostics_escape_control_characters(self):
        report = dict(status="partial", detail="Search incomplete.", files_searched=1,
                      coverage_complete=True, skipped_paths=[{
                          "path": "first\nsecond\x1b[0m", "kind": "ignored", "is_dir": False,
                          "rule": {"source": "\u202e.gitignore", "line": 2, "pattern": "pat\ttern"},
                      }])
        with patch("diditsearch.explain_cli._explain", return_value=report), redirect_stderr(StringIO()) as err:
            self.assertEqual(main(["explain", "needle"]), 2)
        self.assertIn(r"Skipped: first\nsecond\x1b[0m (ignored)", err.getvalue())
        self.assertIn(r"Rule: \u202e.gitignore:2  pat\ttern", err.getvalue())
        self.assertEqual(len(err.getvalue().splitlines()), 4)

    def test_invalid_timeout_has_a_json_diagnostic(self):
        for value in ("-1", "nan", "inf"):
            with self.subTest(value=value):
                run = self.run_cli("needle", f"--timeout={value}", "--json")
                self.assertEqual((run.returncode, run.stderr), (2, b""))
                report = json.loads(run.stdout)
                self.assertEqual((report["status"], report["files_searched"]), ("error", None))

    def test_zero_timeout_is_partial(self):
        run = self.run_cli("needle", "--timeout", "0", "--json")
        self.assertEqual((run.returncode, run.stderr), (2, b""))
        report = json.loads(run.stdout)
        self.assertEqual((report["status"], report["files_searched"]), ("partial", None))
