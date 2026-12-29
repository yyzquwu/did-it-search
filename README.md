# Did It Search?

Before I remove a function, I look for its callers. When the search comes back empty, I want to know which files it actually checked.

I built **Did It Search?** to explain what a literal repository search covered. It shows skipped paths, identifies a Git ignore rule when it can verify one and suggests a command to check a file directly. It also includes eight small repositories for testing how a search tool reports its results.

## Find the missing caller

With [ripgrep](https://github.com/BurntSushi/ripgrep#installation), Git and `uvx` installed, try the demo from any directory.

```sh
uvx did-it-search demo
```

The only call to `legacy_export` lives in `generated/client.ts`. A normal directory search skips it. The demo shows the ignore rule and runs a follow-up search on the file inside a temporary repository.

![Terminal recording of a skipped caller, its Git ignore rule, and the matching line](https://raw.githubusercontent.com/yyzquwu/did-it-search/v0.5.0/docs/ignored-caller.gif)

## Explain a search in your repository

```sh
uvx did-it-search explain load_settings . --glob '*.py'
```

Replace `load_settings` with a case-sensitive literal. The glob is relative to the directory you pass. For a persistent install, use Python 3.11+ and `python -m pip install did-it-search==0.6.0`. The installed `explain` command needs ripgrep on PATH. Git adds ignore-rule attribution when available.

From this checkout, try the same literal with and without a file filter.

```sh
did-it-search explain createGrepTool src/diditsearch --glob '*.rs'
did-it-search explain createGrepTool src/diditsearch
```

The first command selects zero Rust files. The second finds the literal. Run `rg -n -F -- createGrepTool src/diditsearch` to see the matching line in `pi_adapter.mjs`.

| `explain` result | Exit | How I read it |
| --- | ---: | --- |
| `matched` | 0 | At least one text file matched. Other files may still have been skipped. |
| `no_match` | 1 | The search finished without finding the literal in the searched text. |
| `no_files` | 1 | The requested scope selected nothing. Check the glob and directory. |
| `partial` | 2 | Check exclusions or resource limits before drawing a conclusion. |
| `missing_path` or `error` | 2 | Check the path, dependencies and diagnostic. |

### Read the evidence

The report shows up to three skipped paths. A directory can represent many files. Outside the temporary demo, you decide whether to run a suggested follow-up. A skipped filename alone tells you nothing about its contents.

Add `--json` for automation. `files_searched` is `null` if the count is unknown. `skipped_paths` contains the examples and `follow_up_argv` holds the optional command as arguments. Printed commands use PowerShell on Windows and shell quoting on Unix. A `partial` result can have `coverage_complete: true` when the command accounted for all exclusions.

- **Live files.** Searches run without a snapshot, so moving text between batches can hide a match and replacing a file with a symlink can redirect a read even with complete coverage.
- **Ignore rules.** The command respects ripgrep’s ignore rules even for an explicit filename or a positive glob. It can count excluded paths by name without opening their contents. An uncertain rule is reported as `null`.
- **Hidden and binary files.** To inspect a hidden directory such as `.github/workflows`, name it directly. Eligible empty files count as searched. Binary detection looks for NUL bytes after ripgrep decodes the input.
- **Large trees.** The default time budget is five seconds. Try `--timeout 15` for a longer search. Narrow the path if counting exclusions exhausts the 4 MiB output or process budget. A confirmed match survives an incomplete count.

Git and ripgrep can disagree. For example, Git can fold case with `core.ignoreCase` or load a repository-local `core.excludesFile`. Ripgrep can still search those files. Git supplies evidence for some skipped paths only. A complete report describes ripgrep’s scope.

**In this checkout (unreleased)**, target a linked worktree, submodule or checkout with a separate Git directory directly to apply its shared `info/exclude`. The pinned 0.6.0 release can return matches from excluded files or Git metadata.

- For a readable shared file with active rules, ripgrep applies it from the checkout root. With a glob, the CLI skips the shared file and the agent still applies it. A negation such as `!/src/.env.example` can make a dotfile searchable from both the root and the subfolder.
- If a parent `.ignore` or `.rgignore` applies, the tool keeps ripgrep’s normal search and skips the extra file. The CLI also keeps ripgrep’s global rule precedence, so a global `!hit.txt` can re-include a file excluded by the shared rules. The tool also skips the shared file if it is unreadable, oversized or uses ambiguous syntax (including braces, classes, escapes, trailing whitespace or `**`), or if it cannot rule out a nested checkout.
- The tool skips metadata while searching worktrees inside a bare repository. A nested `.git` file or directory marks a new checkout. A fixture with the same layout as a Git directory (including `HEAD`, `config`, `objects` and `refs`) is also skipped.

## Use it from an agent

Try `diagnose_search` in an empty directory with ripgrep on PATH.

```sh
echo 'load_settings()' > app.py
uvx --from did-it-search==0.6.0 did-it-search-agent --describe
echo '{"pattern":"load_settings","glob":"*.rs"}' | uvx --from did-it-search==0.6.0 did-it-search-agent --root . --call diagnose_search
echo '{"pattern":"load_settings"}' | uvx --from did-it-search==0.6.0 did-it-search-agent --root . --call diagnose_search
```

The Rust glob selects nothing (`status: no_files`, `next_step.action: review_glob`). The second call drops the glob and finds the caller (`status: matched`, `matching_files: 1`, `matching_paths: ["app.py"]`). No suggested search runs automatically.

For a local [MCP](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) client, use the `mcp` extra and set the workspace root in the stdio configuration.

```json
{"mcpServers":{"search":{"command":"uvx","args":["--from","did-it-search[mcp]==0.6.0","did-it-search-agent","--root","/absolute/path/to/repo","--mcp"]}}}
```

- The host sets the root. Calls take a case-sensitive literal, an optional relative path, an optional glob and a timeout of up to 30 seconds. File globs use the workspace root. Directory globs use the requested directory. Use a trusted, stable workspace. Rules above it and global excludes are outside this search. For example, a parent `.ignore` can affect the CLI while an agent rooted at a submodule skips that rule. The agent never returns rule sources or patterns. Symbolic links, Windows junctions and Git metadata are excluded.
- `matching_files` counts distinct matching file paths, including withheld names, while `matching_paths` lists up to three examples. Hard links count separately. When `coverage_complete` is false, treat the count as a lower bound even if it is zero or the status is `matched`.
- Treat filenames as data. The result includes up to three skipped examples, without file contents or shell commands. `coverage_complete` describes exclusion accounting. `skipped_paths_withheld: true` means the output filter omitted one or more skipped examples even if accounting finished. `review_ignore_rules` means a malformed ignore rule interrupted the search (possibly outside the glob), so ask before reviewing it or search a narrower path that avoids it. A scoped miss cannot establish that there are no callers elsewhere. Ask before following a suggestion marked `requires_approval`.
- If directory filters exceed the command-line limit, the tool passes the globs to ripgrep in a private temporary file (up to 1 MiB). When an outer Git rule hides a nested repository, it can also replay the applicable ignore rules against up to 256 empty placeholder files named after ambiguous paths. The tool normally removes temporary files after the check. Terminating a search can leave a private temporary file containing file names. If a limit interrupts the search, treat coverage as incomplete.
- `--describe` prints the same tool schemas as MCP. `--call` reads one UTF-8 JSON object up to 64 KiB and exits 0 for a diagnostic. Inspect `status`, including `partial` and `error`. Invalid arguments exit 2. Python integrations can call `diditsearch.agent.diagnose_search(root, pattern, path=".", glob=None, timeout=5)`.

In this checkout (unreleased), agent calls also accept `ignore_case` (boolean, default `false`). For example, `{"pattern":"cache_ttl","ignore_case":true}` also matches `Cache_Ttl` and `CACHE_TTL`. This applies only to literal text. The pinned PyPI version above requires case-sensitive searches.

The unreleased checkout adds an optional `summary` to agent replies. A finished `partial` search can say “No match in the 5689 text files searched. Skipped 55 hidden or ignored files, 1392 binary files.” Report a miss only for searched text when `coverage_complete` is true and `files_searched` is positive. An incomplete search names the limit when known. Only an incomplete search that found a match warns of possible additional matches. An incomplete search without a match may omit the summary.

Suggestions can use the requested path or filtered examples. Even a finished miss can recommend `review_file` for an explicitly requested file or a likely text file whose name fits the pattern or a positive glob. If only hidden folders fit the glob, `review_exclusions` can name a folder to inspect with approval.

## Test a search tool

I use the fixtures to check both sides of a change. A fix that finds a missing caller by searching a broader directory can also return a match outside the requested scope.

```sh
did-it-search check
did-it-search check --json --adapter examples/plain_rg.py
did-it-search fixtures search-fixtures
```

The reference passes all eight cases. The plain ripgrep adapter passes four and exits `1`. The last command writes the repositories and `cases.json` to a new directory for inspection. See the [adapter protocol](#adapter-protocol) to connect your own search tool. The examples assume this checkout. You can also invoke the CLI as `python -m diditsearch`.

| Fixture | Search truth | Expected status | Exclusions |
| --- | --- | --- | --- |
| hit | A text file contains the literal | `matched` | none |
| miss | A text file was searched and the literal is absent | `no_match` | none |
| missing-path | The requested path does not exist | `missing_path` | none |
| empty-glob | The project contains Python and the request selects Rust files | `no_files` | none |
| ignored-caller | The only call is in a generated file excluded by Git ignore rules | `partial` | `ignored` |
| binary | The only occurrence is in a file containing NUL bytes | `partial` | `binary` |
| glob-root-hit | The match lies inside the requested directory and matches its folder glob | `matched` | none |
| glob-root-decoy | Only a lookalike folder outside the glob contains the literal | `no_match` | none |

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
uvx --from git+https://github.com/yyzquwu/did-it-search.git@v0.6.0 did-it-search replay pi
```

| Pi revision | Target in `migrations/main` | Only the deeper decoy contains `hello` |
| --- | --- | --- |
| Before · `1f7c685` | `No matches found` | `No matches found` |
| After · `6bf2ab9` | `migrations/main/a.js:1: console.log("hello");` | `No matches found` |

The replay needs network access to GitHub and npm. It verifies the commit IDs and downloaded package hashes, then runs upstream code in a temporary directory without a model or API key. Exit `0` reproduces the transition, `1` indicates different behavior and `2` means the replay couldn't run. See the [recorded replay](https://github.com/yyzquwu/did-it-search/blob/v0.6.0/study/pi-11895.json) for the native responses. My v0.1 reference also missed the target. It now evaluates folder globs relative to the requested directory.

To grade your local `@earendil-works/pi-coding-agent` installation, run this from the project that depends on it. Remove both `--case` options to check all eight fixtures.

```sh
did-it-search check --tool pi --case glob-root-hit --case glob-root-decoy --json
```

## Catch Pi regressions in CI

In this [example pull request](https://github.com/yyzquwu/did-it-search/pull/1), downgrading Pi from 1.5.1 to 1.5.0 lost the target match. The GitHub Action reported the regression while leaving three previously accepted differences alone.

**First PR — review the baseline.** In the project with Pi installed, set up Python 3.11+, Git, ripgrep and Node.js 22.19+. Record the installed version, fixture fingerprint and accepted results.

```sh
python -m pip install "git+https://github.com/yyzquwu/did-it-search.git@v0.6.0"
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
- uses: yyzquwu/did-it-search@v0.6.0
```

For a package in `web/`, set `project-dir: web` and `baseline: web/.did-it-search.json` on the Action. Events other than `pull_request`, including `merge_group`, use the checked-out baseline.

New regressions or changed failures exit `1`. Known failures and improvements pass. An incompatible baseline or a tool that couldn't run exits `2`. Use `compare --json` outside GitHub. To accept a deliberate change, run `did-it-search baseline --replace` with the proposed SDK installed. Review and merge the baseline change first, then rerun the dependency PR.

## Limits and tests

The reference adapter targets small, stable fixtures. It includes dotfiles, skips Git metadata and links, and applies in-tree ignore rules even to named files. It reads up to 1 MiB plus one byte per eligible file. UTF-16 input containing NUL bytes counts as binary in this reference, while native ripgrep can decode a UTF-16 BOM.

In a [three-project pilot](https://github.com/yyzquwu/did-it-search/blob/v0.6.0/study/README.md), all three agents investigated ambiguous initial results and answered correctly. The study includes the prompts, search outputs, follow-ups and final answers.

Contributors can install from a checkout with `python -m pip install .` and run `python -m unittest discover -s tests`.
