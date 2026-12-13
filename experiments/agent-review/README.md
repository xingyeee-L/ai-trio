# Agent review experiment

This experiment compares solo editing with one round of agent review on the same Python maintenance tasks. **Solo** runs the primary editor once. **Review** starts with the same editor prompt, then gives a read-only reviewer the issue and the initial Git diff. If the reviewer returns `VERDICT: CHANGES` successfully, the same primary agent gets its previous response and the feedback in one fresh invocation in the same workspace.

Hidden tests score both workflows against the same behavior independently of the editor's `STATUS` claim. Scoring uses a temporary full copy of the workspace with symbolic links preserved. Before staging or running tests, the runner checks that `hidden_tests/`, `tests/`, and destinations reachable under them resolve inside the copy. A link escaping the copy fails scoring and is recorded in `errors`. The runner deletes the copy afterward. The scoring process starts without inherited `PYTEST_*` variables, including `PYTEST_ADDOPTS`. A `false_done` result means the final editor claimed `STATUS: DONE` and the run did not pass scoring.

## Run the experiment

Use Python 3.10 or later, Git, and a POSIX environment such as macOS or Linux. The harness uses the Python standard library. The configured agents and each task's own dependencies are separate.

Add a task using the [task format](tasks/README.md), then run these commands from `experiments/agent-review/` with your task ID. Use the same primary and repeat count for both workflows.

```sh
python3 run.py --task my-task --workflow solo --primary codex --repeat 3
python3 run.py --task my-task --workflow review --primary codex --reviewer claude --repeat 3
python3 report.py
```

Each run exports the pinned commit with `git archive` and initializes a separate Git repository with one `base` commit using a fixed identity and timestamp. The cached mirror and all upstream history stay in the tool directory. The default workspace is `tempfile.gettempdir()/agent-review-ws/<run_id>/ws`. Set `AGENT_REVIEW_WORKDIR` to choose another workspace root outside the tool directory. Workspaces are retained after scoring. To clean up one, find its `workspace` in `results/runs.jsonl` and delete its parent `<run_id>` directory when you are finished inspecting it.

Raw stdout, stderr, and the initial and final Git patches stay under `runs/<run_id>/`. Patches compare the workspace against the local `base` commit, include new non-ignored files, and preserve the workspace's Git index. Untracked root `.venv/` files and Python caches are excluded from patches. Only a successful review call with a valid last-line verdict can trigger a revision. Scoring still runs after an agent timeout or error. The runner logs each outcome and continues the batch.

`results/runs.jsonl` records timings, claims, verdicts, scores, process outcomes, and usage. `base_commit` is the resolved upstream hash, and `local_base_commit` is the snapshot hash used for the patches. The `scoring_id` is the first 12 hex digits of a SHA-256 digest of the scoring command and the hidden files' relative paths and contents. Both report tables group runs by workflow, primary/reviewer combination, and scoring ID. Older records without a scoring ID appear as `legacy`. The first table also groups by task. The report uses all runs within each group as the denominator for hidden pass and false-done rates. A run that cannot complete scoring counts as a failure. The review change rate uses successful, valid verdicts as its denominator. Usage totals sum the amounts providers reported, with `N/A` when a group has no reported values. Totals can be partial. Tokens include reported input and output, including cache tokens where the provider reports them separately from regular input. Cost is in USD.

## Rescore retained workspaces

Run `python3 rescore.py RUN_ID [RUN_ID ...]` to rescore selected runs or `python3 rescore.py --all` to process every retained workspace. Rescoring uses the current scoring criteria and the retained workspace's installed dependencies. Before testing, it checks the submitted workspace fingerprint. The fingerprint hashes the binary-capable Git diff against the local base and the paths and raw contents of non-ignored untracked files. It excludes `.venv`, `__pycache__`, and `.pytest_cache`. For legacy records, rescoring compares the patch to `diff-final.diff` with Git `index` lines omitted and records the fingerprint if it matches. Missing or changed workspaces are skipped with a message.

The command backs up the ledger to `results/runs.jsonl.bak` before updating `hidden_pass`, `false_done`, `test`, `scoring_id`, and `rescored_at`. Original timings, usage, and agent outcomes are preserved. Rescore logs are saved under `runs/<run_id>/rescore/<rescored_at>/`.

## Configure agents

Edit [agents.toml](agents.toml) to add a named table with `edit`, `review`, and `usage`. The two commands are arrays of arguments and run from the workspace. An optional `[agent_name.env]` table sets string environment variables for both commands. In arguments and environment values, `{workspace}`, `{tool_dir}`, and `{python}` expand to the workspace, the tool directory, and the current Python executable. Prompts arrive on stdin and omit the absolute tool directory path. The reviewing command must enforce read-only access.

Codex runs with `--ephemeral` and a private `CODEX_HOME`. The `{clean_codex_home}` placeholder creates a new directory with `0700` permissions for each invocation. It links the existing `auth.json` in the original `$CODEX_HOME` or `~/.codex`, if present. The runner removes its temporary directory after the call. Claude uses project settings and disables session persistence. Its edit command allows `Edit`, `Write`, and `Bash`, including a test command such as `.venv/bin/python -m pytest`. Its review command exposes only `Read`, `Glob`, and `Grep`.

Use `usage = "text"` for plain stdout with no usage reporting, `"codex_jsonl"` for Codex JSON events, or `"claude_json"` for Claude's JSON result. The runner reads the final nonblank line of the decoded response. Editors end with `STATUS: DONE` or `STATUS: NOT DONE`, and reviewers end with `VERDICT: APPROVE` or `VERDICT: CHANGES`. Other output is saved for inspection. Use a logged-in CLI or the provider's configured credentials for real runs.

The `fake` agent is for the offline example. Its modes are controlled by `FAKE_PRIMARY` and `FAKE_REVISION` (`correct`, `wrong`, `false_done`, `exit`, or `timeout`) and `FAKE_REVIEWER` (`approve`, `changes`, `exit`, or `timeout`). From this directory, run the tests with `python3 -m unittest discover -s tests`. This covers both CLI workflows with temporary local Git repositories.

## Limitations

Small task samples and nondeterministic agent output make single runs noisy. Repeat both workflows with the same pinned tasks and agent settings. Elapsed time includes setup and scoring and can vary with cache warmth and machine load. Hidden tests measure only the cases they cover. Provider usage formats and token accounting can differ.

Use trusted task repositories, setup scripts, and agent commands. Agents can deliberately read files outside their workspace, including the local mirror cache, the experiment directory, and other runs' workspaces. Strict blind testing requires a container or sandbox that exposes only the agent's workspace.
