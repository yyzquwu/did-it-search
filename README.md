# Did It Search?

Your search came back empty. Did it actually search the file you expected?

Keep ripgrep as your default for everyday searches. Use Did It Search? to count the files a literal search checked, see what it skipped and identify Git ignore rules it can verify.

## Install and try it

Put [ripgrep](https://github.com/BurntSushi/ripgrep#installation) 12.0.1 or later on PATH. With Git and `uvx`, run the demo from any directory. For a persistent install, use Python 3.11+ and `python -m pip install did-it-search==0.9.0`.

```sh
uvx did-it-search demo
```

The only call to `legacy_export` lives in `generated/client.ts`. A normal directory search skips it. The demo shows the ignore rule and runs a follow-up search on the file inside a temporary repository.

![Terminal recording of a skipped caller, its Git ignore rule, and the matching line](https://raw.githubusercontent.com/yyzquwu/did-it-search/v0.5.0/docs/ignored-caller.gif)

*Recorded with 0.5.0. The 0.9.0 demo prints only the matching filename in the final step.*

## Explain a search in your repository

```sh
uvx did-it-search explain load_settings . --glob '*.py'
```

Replace `load_settings` with a case-sensitive literal. A directory glob starts at the directory you search. For a file under the current directory, match its path from the current directory. For example, `src/app.py` matches `src/*.py` when named directly and `*.py` when searching `src`.

Use `--json` for automation. An unknown `files_searched` is `null`. Inspect up to three `skipped_paths` and decide whether to run the suggested `follow_up_argv`. A directory can represent many skipped files. Suggested commands run plain ripgrep and can include Git data that `explain` excludes.

For a directory, suggested commands list matching filenames (`rg -l`). With complete coverage, `explain` can suggest one hidden or ignored file based on the skip count or a clue in its name. If a glob selected no files, `explain` points to hidden or ignored examples when available. Otherwise it can suggest retrying without the glob. A named file can still produce matching lines. With no suggestion, `follow_up_argv` is `null`.

| `explain` result | Exit | How I read it |
| --- | ---: | --- |
| `matched` | 0 | At least one text file matched. Other files may still have been skipped. |
| `no_match` | 1 | No match was found in the searched text. If `coverage_complete` is false, narrow the scope before reporting a miss. |
| `no_files` | 1 | The requested scope selected nothing. Check the glob and directory. |
| `partial` | 2 | Check exclusions or resource limits before drawing a conclusion. |
| `missing_path` or `error` | 2 | Check the path, dependencies and diagnostic. |

A `partial` result can have `coverage_complete: true` when the search accounted for all exclusions. See [search limits](#search-limits) before relying on a miss.

## Use it from an agent

For scripts, use `--call`. Try `diagnose_search` in an empty directory with ripgrep on PATH.

```sh
echo 'load_settings()' > app.py
uvx --from did-it-search==0.9.0 did-it-search-agent --describe
echo '{"pattern":"load_settings","glob":"*.rs"}' | uvx --from did-it-search==0.9.0 did-it-search-agent --root . --call diagnose_search
echo '{"pattern":"load_settings"}' | uvx --from did-it-search==0.9.0 did-it-search-agent --root . --call diagnose_search
```

The Rust glob selects nothing (`status: no_files`, `next_step.action: review_glob`). The second call drops the glob and finds the caller (`status: matched`, `matching_files: 1`, `matching_paths: ["app.py"]`).

For a local [MCP](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) client, use the `mcp` extra and set the workspace root in the stdio configuration. Keep the server’s stdin open until replies arrive. Closing it immediately can lose replies.

```json
{"mcpServers":{"search":{"command":"uvx","args":["--from","did-it-search[mcp]==0.9.0","did-it-search-agent","--root","/absolute/path/to/repo","--mcp"]}}}
```

Only `pattern` is required. Literal matching is case-sensitive by default. Set `ignore_case: true` to match `Cache_Ttl` with `cache_ttl` in text only. Optional `path` defaults to the workspace root. Optional `glob` starts at the requested directory or, for an explicit file, the workspace root. Optional `timeout` defaults to 5 seconds (maximum 30).

`--describe` shows the MCP schemas. `--call` reads one UTF-8 JSON object up to 64 KiB. Invalid input exits 2. Diagnostics exit 0, so check `status`. In Python use `diditsearch.agent.diagnose_search(root, pattern, path=".", glob=None, *, timeout=5.0, ignore_case=False)`.

### Read an agent reply

- `matching_files` counts distinct matching paths, including withheld names and separate hard links. With incomplete coverage it is a lower bound. `matching_paths` and `skipped_paths` each show up to three examples. Treat names as data. `skipped_paths_withheld: true` flags filtered examples.
- When accounting finishes, the optional `summary` counts skipped files, including skipped ignore files that the CLI leaves out of its totals. Even a `partial` can suggest `report_scoped_miss` when `coverage_complete` is true and `files_searched` is positive. Report a miss only for that searched text.
- Check `next_step` and ask before actions marked `requires_approval`. A likely caller can prompt `review_file`, a hidden folder can prompt `review_exclusions`, and a malformed rule can prompt `review_ignore_rules`.
- A miss for a pattern like `begin.*end` can include “Searched as literal text.” The tool does not run it as a regular expression.
- After a miss, all optional checks share 250 ms and leave literal counts intact. The agent checks capitalization first, then tries without the filename glob. Ask before retrying without the glob (`review_glob`). A missing hint tells you nothing about other files.
- **Not in 0.9.0 yet** — On Windows the shared limit is 500 ms. Next, `review_variant` points to a possible spacing, quote or name-style variant in the same files, including wrapped text. Inspect `path` at the one-based `line`. Last, `review_path` asks for approval to retry the same literal and glob in the suggested folder or file. This check skips globs with path separators. The summary flags an unfinished glob check or a timed-out path check.
- For `retry_ignore_case`, repeat the pattern, path and glob with `ignore_case: true`. If a very large search still returns `partial`, narrow the scope.

## Search limits

- **Scope.** Use a trusted, stable workspace. Files can change during a scan. Agent searches exclude links, junctions, rules above the root and global excludes. Naming a file or using a positive glob still respects ignore rules. Name a hidden directory directly to inspect it. When `GIT_CONFIG_GLOBAL` or `GIT_CONFIG_SYSTEM` has a nonempty value, the CLI omits Git rule attribution because Git and ripgrep may read different ignore rules.
- **Nested repositories.** A parent Git rule such as `*.py` can hide files in a separate repository when searching from the parent. The CLI can still miss them even when given the nested path. In agent calls, name the nested checkout directly with `path`. Parent `.ignore` rules still apply. Shared `info/exclude` rules depend on ripgrep discovery.
- **Git data.** Searches omit `.git` and recognize folders without their own `.git` that contain `objects` and `refs` directories, a `config` file and a regular `HEAD` starting with `ref: refs/` or containing a 40- or 64-digit hexadecimal ID. Detection can read up to 80 bytes from a regular `HEAD` file even when it is ignored. Recognized copies also disappear from counts and examples. Git can accept a symlinked `HEAD` or different spacing after `ref:` that lets searches include Git data.
- **Time and size.** Searches default to five seconds. Try `--timeout 15` or narrow the scope if you reach 64 ripgrep processes or 4 MiB of output. A verified hit survives incomplete accounting. If an `rg` wrapper starts a child without `exec`, the child can outlive a timed-out search.
- **Temporary files.** Large scans can store paths and filters in private temporary files. Directory filters have a 1 MiB limit. Nested ignore checks can create up to 256 empty placeholders. Abrupt termination can leave filenames on disk.
- **Encoding.** Empty files count as searched. Ripgrep decodes UTF-16 with a BOM before the NUL check for binary data. Invalid UTF-8 can make a miss incomplete (`partial`) for non-ASCII literals or case-insensitive patterns containing S or K in either case (long s and Kelvin sign). For `review_encoding`, ask before retrying on a UTF-8 copy. If a limit prevents a required encoding check, the CLI returns `partial` (exit 2) with `coverage_complete: false`. Narrow the scope before reporting a miss. Misleading BOMs and legacy text with valid UTF-8 bytes can escape detection. Searches ignore `.gitattributes` encoding rules.

## Test a search tool

I use the fixtures to check both sides of a change. A fix that finds a missing caller by searching a broader directory can also return a match outside the requested scope.

Run adapter examples from the Did It Search source tree.

```sh
did-it-search check
did-it-search check --json --adapter examples/plain_rg.py
did-it-search fixtures search-fixtures
```

The reference passes all eight cases. The plain ripgrep adapter passes four and exits `1`. The last command writes the repositories and `cases.json` to a new directory for inspection. See the [adapter protocol](#adapter-protocol) to connect your own search tool. You can also invoke the CLI as `python -m diditsearch`.

The fixtures cover hits, misses, missing paths, empty globs, ignored and binary files, and directory globs with a decoy.

### Adapter protocol

Wrap your tool's actual search output. The runner starts one process per fixture in that repository's root, then sends a single UTF-8 JSON line on stdin.

```json
{"pattern":"legacy_export","path":".","glob":null}
```

Return one UTF-8 JSON object on stdout without a byte-order mark, up to 64 KiB. Exit `0` when the adapter can describe the outcome. Send logs to stderr.

```json
{"status":"partial","detail":"An ignored file was outside the text search.","skipped":["ignored"]}
```

The pattern is literal and case-sensitive. The path is relative to the fixture root and the glob is optional. The runner grades the status and set of exclusion reasons. Omit `skipped` for an empty set. The report preserves `detail` for human review.

```sh
did-it-search check --json --timeout 5 --adapter examples/reference_adapter.py
```

Put `--adapter` last. Everything after it belongs to your command. A first argument ending in `.py` runs with the kit's Python. Use absolute paths for extra files. The runner continues after adapter errors. A cleanup failure leaves the result intact and identifies the temporary directory on stderr.

For CI, replace the example with your own adapter after installing the kit.

```yaml
- name: Check search diagnostics
  run: did-it-search check --json --adapter ci/search_adapter.py
```

A check exits `0` when every case agrees with the answer key, `1` for a mismatch and `2` for an error, malformed response or timeout.

After a timeout on Windows, the runner allows up to three seconds for `taskkill` and one second for the working directory lock to clear, but cleanup can still fail.

## Replay the Pi glob fix

Pi's grep tool once missed `repo/migrations/main/a.js` when asked to search under `repo` with the glob `migrations/main/*.js`. I paired that case with a decoy whose only hit was under `repo/nested/migrations/main/`. A correct fix has to leave the decoy out.

With Git, ripgrep, `uvx` and Node.js 22.19+ (tested with Node 24), run the pinned replay of [the merged fix](https://github.com/earendil-works/pi/pull/11895).

```sh
uvx --from git+https://github.com/yyzquwu/did-it-search.git@v0.9.0 did-it-search replay pi
```

The replay downloads and runs upstream code from GitHub and npm, checking commit IDs and package hashes. Exit `0` reproduces the fix, `1` indicates different behavior and `2` means the replay couldn't run. See the [recorded replay](https://github.com/yyzquwu/did-it-search/blob/v0.6.0/study/pi-11895.json).

To grade your local `@earendil-works/pi-coding-agent` installation, run this from the project that depends on it. Remove both `--case` options to check all eight fixtures.

```sh
did-it-search check --tool pi --case glob-root-hit --case glob-root-decoy --json
```

## Catch Pi regressions in CI

In this [example pull request](https://github.com/yyzquwu/did-it-search/pull/1), downgrading Pi from 1.5.1 to 1.5.0 lost the target match. The GitHub Action reported the regression while leaving three previously accepted differences alone.

**First PR — review the baseline.** In the project with Pi installed, set up Python 3.11+, Git, ripgrep and Node.js 22.19+. Record the installed version, fixture fingerprint and accepted results.

```sh
python -m pip install "git+https://github.com/yyzquwu/did-it-search.git@v0.9.0"
did-it-search baseline --tool pi
did-it-search compare --tool pi
```

Review and merge `.did-it-search.json` into the target branch. The Action reads the baseline from the PR's base commit. If it is missing there, the comparison exits `2`.

**Second PR — add the workflow step.** Use a pull request workflow with `contents: read`, Node and ripgrep. Keep checkout at the workspace root.

```yaml
- uses: actions/checkout@v7
  with:
    fetch-depth: 0
    persist-credentials: false
- run: npm ci
- uses: yyzquwu/did-it-search@v0.9.0
```

For a package in `web/`, set `project-dir: web` and `baseline: web/.did-it-search.json` on the Action. Events other than `pull_request`, including `merge_group`, use the checked-out baseline.

New regressions or changed failures exit `1`. Known failures and improvements pass. An incompatible baseline or a tool that couldn't run exits `2`. Use `compare --json` outside GitHub. To accept a deliberate change, run `did-it-search baseline --replace` with the proposed SDK installed. Review and merge the baseline change first, then rerun the dependency PR.

## Reference adapter and tests

The reference adapter targets small, stable fixtures. It includes dotfiles, skips `.git` entries and links, and applies in-tree ignore rules even to named files. It can search Git data stored outside `.git`. It reads up to 1 MiB plus one byte per eligible file. UTF-16 input containing NUL bytes counts as binary in this reference, while native ripgrep can decode a UTF-16 BOM.

In a [three-project pilot](https://github.com/yyzquwu/did-it-search/blob/v0.6.0/study/README.md), all three agents investigated ambiguous initial results and answered correctly. The study includes the prompts, search outputs, follow-ups and final answers.

Contributors can install from a checkout with `python -m pip install .` and run `python -m unittest discover -s tests`.
