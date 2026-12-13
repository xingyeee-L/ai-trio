"""Read and update the run ledger under a lock shared by all entry points."""

import fcntl
import json
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path


RESULTS = Path(__file__).resolve().parent / "results" / "runs.jsonl"


@contextmanager
def results_lock(path, mode):
    # Lock a separate file because rescoring replaces the ledger's inode.
    with path.with_name(path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, mode)
        yield


def parse_runs(source, path):
    runs = []
    for number, line in enumerate(source.split("\n"), 1):
        if not line.strip():
            continue
        try:
            runs.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}, line {number}: {exc.msg}") from exc
    return runs


def load_runs(path=RESULTS):
    if not path.parent.exists():
        return []
    with results_lock(path, fcntl.LOCK_SH):
        if not path.exists():
            return []
        return parse_runs(path.read_text(encoding="utf-8"), path)


def append_run(record, path=RESULTS):
    path.parent.mkdir(exist_ok=True)
    with results_lock(path, fcntl.LOCK_EX), path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def update_scores(updates, path=RESULTS):
    with results_lock(path, fcntl.LOCK_EX):
        original = path.read_bytes()
        records = parse_runs(original.decode("utf-8"), path)
        for record in records:
            record.update(updates.get(record["run_id"], {}))
        with tempfile.TemporaryDirectory(dir=path.parent) as temporary:
            backup = Path(temporary) / "backup"
            updated = Path(temporary) / "updated"
            backup.write_bytes(original)
            updated.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            mode = stat.S_IMODE(path.stat().st_mode)
            backup.chmod(mode)
            updated.chmod(mode)
            backup.replace(path.with_name(path.name + ".bak"))
            updated.replace(path)
