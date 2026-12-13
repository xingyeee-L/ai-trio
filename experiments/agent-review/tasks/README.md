# Task format

Put each task in `tasks/<task_id>/`. The ID starts with a letter or digit and may also contain dots, underscores, and hyphens. Each task contains `task.toml` and a `hidden_tests/` directory. When copying upstream tests, include the upstream license verbatim in `UPSTREAM_LICENSE` and reference it in `task.toml`.

```toml
repo = "https://example.org/team/project.git"
base_commit = "0123456789abcdef0123456789abcdef01234567"
prompt = '''
Fix the issue in the same terms you would use in a public issue.
Include any behavior that the maintainer needs to preserve.
'''
setup = [
    "python3 -m venv .venv",
    ".venv/bin/python -m pip install -e . pytest",
]
test_cmd = ".venv/bin/python -m pytest -q hidden_tests/"
timeout = 300
```

- `repo` is a Git URL or a local path. Relative paths start in the task directory. The runner caches one mirror per normalized local path or URL and reuses it across repetitions and tasks. Cached mirrors do not fetch automatically.
- `base_commit` identifies the starting commit. Use a full commit hash for reproducible runs. The runner exports it with `git archive` into a separate workspace outside the tool directory and creates a single local `base` commit. The result records both hashes. Account for any `export-ignore` attributes or submodules when choosing a base.
- `prompt` is the issue description shown to both agents. Keep private test cases and solutions out of it.
- `setup` is a list of shell commands. The runner executes them in order in one `/bin/sh` process in each fresh workspace and stops on failure. Install project dependencies and pytest into that run's venv. If the build derives its version from Git tags, supply the version using its build tooling. Use explicit venv paths in `test_cmd` because setup and scoring use separate shell processes. Use `setup = []` if the task needs no setup.
- `test_cmd` runs from the root of a temporary full copy of the final workspace. Use workspace-relative paths and reserve `hidden_tests/` for the runner. The runner preserves symbolic links, redirects workspace-local absolute links and editable `.venv` paths into the copy, and removes inherited `PYTEST_*` variables. You can copy or overwrite files inside that copy during scoring. Exit code zero passes. The runner deletes the copy afterward and keeps the original workspace for inspection or rescoring. `rescore.py` uses the current task's command and hidden tests with the retained workspace's existing dependencies.
- `timeout` is a positive number of seconds. It applies separately to setup, each agent call, the scoring command, and each Git command.

For compatibility with Python 3.10, use bare keys, strings (including TOML multiline strings), numbers, and arrays of strings. Agent configuration also uses named tables.

`example/` is the offline fixture for the experiment's own tests. The test suite creates its local repository and base tag in a temporary directory. The fixture uses `unittest` and a pip-free venv so the experiment tests can run offline.
