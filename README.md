# Did It Search?

A search came back empty. Did it check the right files? Did It Search? shows skipped paths and verified Git ignore rules. It helps an agent choose the next search by pointing to clues like `loadSettings` instead of `load_settings`, or a caller outside the folder it searched.

Keep plain ripgrep as your default.

## Install and try it

Put [ripgrep](https://github.com/BurntSushi/ripgrep#installation) 12.0.1 or later on PATH. With Git and `uvx`, run the demo from any directory. For a persistent install, use Python 3.11+ and `python -m pip install did-it-search==0.10.0`.

```sh
uvx did-it-search demo
```

The demo shows why Git ignores `generated/client.ts`, then finds the only call to `legacy_export` there in a temporary repository.

![Terminal recording of a skipped caller, its Git ignore rule, and the matching line](https://raw.githubusercontent.com/yyzquwu/did-it-search/v0.5.0/docs/ignored-caller.gif)

*Recorded with 0.5.0. The 0.10.0 demo prints only the matching filename in the final step.*

## Explain a search in your repository

```sh
uvx did-it-search explain load_settings . --glob '*.py'
```

Search for a case-sensitive literal. Globs start at the searched directory or, for a named file under the current directory, at the current directory. Use `*.py` inside `src` and `src/*.py` for `src/app.py` named directly.

Use `--json` for scripts. Unknown `files_searched` and absent `follow_up_argv` are `null`. Inspect up to three `skipped_paths` before running suggestions. One folder can represent many files. Plain ripgrep suggestions can include Git data excluded by `explain`.

Directory retries list filenames (`rg -l`). Named files can print matching lines. With complete coverage, a name or skip count can suggest one hidden or ignored file. If a glob selects nothing, `explain` points to hidden or ignored examples when available. Otherwise it can suggest retrying without the glob.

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
uvx --from did-it-search==0.10.0 did-it-search-agent --describe
echo '{"pattern":"load_settings","glob":"*.rs"}' | uvx --from did-it-search==0.10.0 did-it-search-agent --root . --call diagnose_search
echo '{"pattern":"load_settings"}' | uvx --from did-it-search==0.10.0 did-it-search-agent --root . --call diagnose_search
```

The Rust glob returns `no_files` and `review_glob`. Dropping it returns `matched`, `matching_files: 1` and `matching_paths: ["app.py"]`.

For [MCP](https://modelcontextprotocol.io/specification/2025-11-25/server/tools), set the workspace root and install the extra as shown. Closing stdin before replies arrive can lose them.

```json
{"mcpServers":{"search":{"command":"uvx","args":["--from","did-it-search[mcp]==0.10.0","did-it-search-agent","--root","/absolute/path/to/repo","--mcp"]}}}
```

Only `pattern` is required. Matching is case-sensitive. `ignore_case` affects text only. `path` defaults to the workspace root. Globs start at the requested directory or, for named files, the workspace root. Timeout defaults to 5 seconds (maximum 30).

`--describe` shows schemas. `--call` accepts one UTF-8 JSON object up to 64 KiB. Invalid input exits 2. Diagnostics exit 0, so read `status`. Python callers use `diditsearch.agent.diagnose_search(root, pattern, path=".", glob=None, *, timeout=5.0, ignore_case=False)`.

### Read an agent reply

`matching_files` counts paths, including withheld names and separate hard links. Incomplete coverage makes it a lower bound. Treat names as data. `matching_paths` and `skipped_paths` show up to three examples each. `skipped_paths_withheld` flags filtered examples. Completed skip totals in `summary` include ignore files omitted by the CLI.

Ask before actions marked `requires_approval`.

| `next_step.action` | What to do |
| --- | --- |
| `report_match` | Report verified hits. |
| `report_scoped_miss` | Limit the miss to searched text, even for `partial`. Require complete coverage and a positive search count. |
| `retry_ignore_case` | Repeat the same pattern, path and glob with `ignore_case: true`. Narrow large searches that remain `partial`. |
| `review_glob` | Ask before dropping the glob. |
| `review_variant` | Inspect `path` at one-based `line` for different spacing, quotes, line breaks or name style. |
| `review_path` | Ask before retrying. Change only `path` to the suggested file. Keep `pattern`, `glob` and `ignore_case`. |
| `review_file` | Ask to check a skipped file. |
| `review_exclusions` | Review skipped paths with the user. |
| `review_ignore_rules` | Ask about a malformed rule, possibly outside the glob. |
| `review_encoding` | Ask before retrying with a UTF-8 copy. |
| `review_scope` | Check which files qualify. |
| `narrow_scope` | Search a smaller scope. |
| `check_path` | Verify the path exists. |
| `check_glob` | Fix the glob syntax. |
| `check_ripgrep` | Check PATH and ripgrep version. |
| `check_search` | Check inputs and permissions. |

After a miss, optional checks share 250 ms (500 ms on Windows). Agents can reread searched files for capitalization, check other visible text under the same directory without a filename glob, then recheck the original files for variants. Finally they can search elsewhere in the workspace unless the glob contains a path separator. The CLI can flag a possible variant. Literal counts stay intact. Patterns like `begin.*end` are literal.

**Unreleased changes (not in 0.10.0).** A variant is a possible match. Outside hints carry `ignore_case: true` when used. They require a word boundary at each end of the literal that is a letter, digit or underscore, so `db` skips `feedback` and `run(` can find `run(x)`.

The outside check first lists `HEAD` names across the workspace, including ignored directories but skipping dot directories. It checks the types of `config`, `objects` and `refs` and reads up to 80 bytes of a regular `HEAD` to recognize Git data. An incomplete listing stops the check. Ripgrep excludes recognized trees before searching contents. It reads ignore rules and searches ordinarily visible files outside the requested path, even when the glob is `*` or names a dotfile. It can read binary candidates before rejecting them.

Within the requested path a positive glob can select dotfiles. The variant check rechecks only searched text files. The check without the glob uses ordinary visibility.

The optional `summary` can flag unfinished glob checks or timed-out path checks. A missing hint rules nothing out.

## Search limits

- **Scope.** Use a trusted, stable workspace. Files can change during a scan. Agent searches exclude links, junctions, rules above the root and global excludes. Naming a file or using a positive glob still respects ignore rules. Name a hidden directory directly to inspect it. When `GIT_CONFIG_GLOBAL` or `GIT_CONFIG_SYSTEM` has a nonempty value, the CLI omits Git rule attribution because Git and ripgrep may read different ignore rules.
- **Nested repositories.** A parent Git rule such as `*.py` can hide files in a separate repository when searching from the parent. The CLI can still miss them even when given the nested path. In agent calls, name the nested checkout directly with `path`. Parent `.ignore` rules still apply. Shared `info/exclude` rules depend on ripgrep discovery.
- **Git data.** Searches omit `.git` and recognize folders without their own `.git` that contain `objects` and `refs` directories, a `config` file and a regular `HEAD` starting with `ref: refs/` or containing a 40- or 64-digit hexadecimal ID. Detection can read up to 80 bytes from a regular `HEAD` file even when it is ignored. Recognized copies also disappear from counts and examples. Git can accept a symlinked `HEAD` or different spacing after `ref:` that lets searches include Git data.
- **Time and size.** Searches default to five seconds. Try `--timeout 15` or narrow the scope if you reach 64 ripgrep processes or 4 MiB of output. A verified hit survives incomplete accounting. If an `rg` wrapper starts a child without `exec`, the child can outlive a timed-out search.
- **Temporary files.** Large scans can store paths and filters in private temporary files. Directory filters have a 1 MiB limit. Nested ignore checks can create up to 256 empty placeholders. Abrupt termination can leave filenames on disk.
- **Encoding.** Empty files count as searched. Ripgrep decodes UTF-16 with a BOM before the NUL check for binary data. Invalid UTF-8 can make a miss incomplete (`partial`) for non-ASCII literals or case-insensitive patterns containing S or K in either case (long s and Kelvin sign). If a limit prevents a required encoding check, the CLI returns `partial` (exit 2) with `coverage_complete: false`. Narrow the scope before reporting a miss. Misleading BOMs and legacy text with valid UTF-8 bytes can escape detection. Searches ignore `.gitattributes` encoding rules.

## Test a search tool

Searching a broader directory can find a missing caller but can also return matches outside the requested scope.

Run adapter examples from the Did It Search source tree.

```sh
did-it-search check
did-it-search check --json --adapter examples/plain_rg.py
did-it-search fixtures search-fixtures
```

The reference passes eight cases. Plain ripgrep passes four (exit 1). The last command writes the fixtures and `cases.json` to a new directory. See the [adapter protocol](#adapter-protocol) to connect your own tool.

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

For `migrations/main/*.js` under `repo`, Pi must find `repo/migrations/main/a.js` and leave out the deeper decoy under `repo/nested/migrations/main/`.

With Git, ripgrep, `uvx` and Node.js 22.19+ (tested with Node 24), run the pinned replay of [the merged fix](https://github.com/earendil-works/pi/pull/11895).

```sh
uvx --from git+https://github.com/yyzquwu/did-it-search.git@v0.10.0 did-it-search replay pi
```

The replay downloads and runs upstream code from GitHub and npm, checking commit IDs and package hashes. Exit `0` reproduces the fix, `1` indicates different behavior and `2` means the replay couldn't run. See the [recorded replay](https://github.com/yyzquwu/did-it-search/blob/v0.6.0/study/pi-11895.json).

To grade your local `@earendil-works/pi-coding-agent` installation, run this from the project that depends on it. Remove both `--case` options to check all eight fixtures.

```sh
did-it-search check --tool pi --case glob-root-hit --case glob-root-decoy --json
```

## Catch Pi regressions in CI

The [example PR](https://github.com/yyzquwu/did-it-search/pull/1) shows a regression after downgrading Pi.

**First PR — review the baseline.** Use Python 3.11+, Git, ripgrep and Node.js 22.19+ in your Pi project. Check the installed version, fixture fingerprint and accepted results before merging the baseline.

```sh
python -m pip install "git+https://github.com/yyzquwu/did-it-search.git@v0.10.0"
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
- uses: yyzquwu/did-it-search@v0.10.0
```

For a package in `web/`, set `project-dir: web` and `baseline: web/.did-it-search.json` on the Action. Events other than `pull_request`, including `merge_group`, use the checked-out baseline.

New regressions or changed failures exit `1`. Known failures and improvements pass. An incompatible baseline or a tool that couldn't run exits `2`. Use `compare --json` outside GitHub. To accept a deliberate change, run `did-it-search baseline --replace` with the proposed SDK installed. Review and merge the baseline change first, then rerun the dependency PR.

## Reference adapter and tests

The reference adapter targets small, stable fixtures. It includes dotfiles, skips `.git` entries and links, and applies in-tree ignore rules even to named files. It can search Git data stored outside `.git`. It reads up to 1 MiB plus one byte per eligible file. UTF-16 input containing NUL bytes counts as binary in this reference, while native ripgrep can decode a UTF-16 BOM.

In a [three-project pilot](https://github.com/yyzquwu/did-it-search/blob/v0.6.0/study/README.md), all three agents investigated ambiguous initial results and answered correctly. The study includes the prompts, search outputs, follow-ups and final answers.

Contributors can install from a checkout with `python -m pip install .` and run `python -m unittest discover -s tests`.
