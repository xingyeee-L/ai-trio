"""桌宠下方的待办清单：自己加的任务、最近 AI 在推进的项目、让 AI 总结并补上规划任务。

数据存在 ~/ai-workflow/state/todos.json（只有自己能读）。看板服务通过 /api/todos 读写。
"""

import fcntl
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

UTC = timezone.utc
MAX_TEXT = 200
MAX_ITEMS = 300
PLAN_MODEL = "gemini-4-carbon-low"
# 临时目录里跑的会话（试验、探针）不算项目
SKIP_PREFIXES = ("/private/tmp/", "/tmp/", "/private/var/folders/", "/var/folders/")


def iso(t):
    return t.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z") if t else None


def clip(text, n):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def skipped(cwd):
    return not isinstance(cwd, str) or not cwd or any((cwd + "/").startswith(p) for p in SKIP_PREFIXES)


def parse_time(value):
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return at.astimezone(UTC) if at.tzinfo is not None else at.replace(tzinfo=UTC)
    except (ValueError, OverflowError):
        return None


def tail_lines(path, size=512 * 1024):
    """只读文件末尾一段：会话记录可能有几十 MB，最近的标题和需求都在末尾。"""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        end = f.tell()
        f.seek(max(0, end - size))
        data = f.read()
    lines = data.split(b"\n")
    if end > size:
        lines = lines[1:]  # 第一行可能被截断
    for raw in lines:
        try:
            yield json.loads(raw)
        except ValueError:
            continue


# Claude Code 塞进对话里的内部标记（命令回显、系统提醒、后台通知等），不是用户说的话
INTERNAL_TAGS = ("<command-", "<local-command", "<system-reminder", "<task-notification", "<user-prompt-submit-hook",
                 "<bash-input", "<bash-stdout", "<bash-stderr", "<ide_", "<pasted_content")


def internal(text):
    return text.lstrip().startswith(INTERNAL_TAGS)


def user_text(row):
    message = row.get("message")
    if not isinstance(message, dict) or row.get("isMeta") or row.get("isCompactSummary"):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        parts = [block.get("text") for block in content
                 if isinstance(block, dict) and block.get("type") == "text"]
    else:
        return ""
    return " ".join(part.strip() for part in parts
                    if isinstance(part, str) and part.strip() and not internal(part))


def claude_sessions(root, since):
    """Claude Code 的对话：标题、最后一句需求、所在目录。"""
    out = []
    for path in Path(root).glob("*/*.jsonl"):
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            if mtime < since:
                continue
            title = prompt = cwd = active = None
            last_user = ""
            for d in tail_lines(path):
                if not isinstance(d, dict):
                    continue
                t = d.get("type")
                if t in ("user", "assistant") and "timestamp" in d:
                    # 桌面版会改写会话文件（比如更新标题），文件修改时间不等于最后干活的时间
                    at = parse_time(d["timestamp"])
                    if at is None:
                        continue
                    active = max(active, at) if active is not None else at
                if t == "user":
                    last_user = user_text(d) or last_user
                if t == "custom-title" and isinstance(d.get("customTitle"), str):
                    title = d["customTitle"].strip()
                elif t == "last-prompt":
                    prompt = d.get("lastPrompt")
                    prompt = prompt.strip() if isinstance(prompt, str) else ""
                    if internal(prompt):
                        prompt = ""
                if isinstance(d.get("cwd"), str):
                    cwd = d["cwd"]
        except OSError:
            continue
        active = active or mtime
        if skipped(cwd) or active < since:
            continue
        out.append({"key": "claude:" + path.stem, "name": clip(title or Path(cwd).name, 40), "cwd": cwd,
                    "agents": ["claude"], "last": clip(prompt or last_user, 120), "last_active": active})
    return out


def dispatches(events_path, since):
    """派给 Gemini、Codex 的活，按目录归成项目。"""
    groups = {}
    try:
        rows = list(tail_lines(events_path, 2 * 1024 * 1024))
    except OSError:
        return []
    for d in rows:
        if not isinstance(d, dict) or d.get("event") != "start":
            continue
        cwd, agent = d.get("cwd"), d.get("agent")
        at = parse_time(d.get("ts"))
        if at is None or at < since or skipped(cwd) or agent not in ("gemini", "codex"):
            continue
        g = groups.setdefault(cwd, {"key": "dir:" + cwd, "name": Path(cwd).name or cwd, "cwd": cwd,
                                    "agents": [], "last": "", "last_active": at})
        if agent not in g["agents"]:
            g["agents"].append(agent)
        if at >= g["last_active"]:
            g["last_active"], g["last"] = at, clip(d.get("task"), 120)
    return list(groups.values())


def recent_projects(now, *, claude_root=None, events_path=None, days=7, limit=6):
    since = now - timedelta(days=days)
    claude_root = claude_root or os.path.expanduser(os.environ.get("AIDASH_CLAUDE_DIR") or "~/.claude/projects")
    events_path = events_path or os.path.expanduser(os.environ.get("AIDASH_EVENTS") or "~/ai-workflow/logs/events.jsonl")
    items = claude_sessions(claude_root, since) + dispatches(events_path, since)
    items.sort(key=lambda p: p["last_active"], reverse=True)
    return items[:limit]


def git_log(cwd):
    try:
        r = subprocess.run(["git", "-C", cwd, "log", "-5", "--format=%s"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return []
    return [clip(x, 100) for x in r.stdout.splitlines() if x.strip()] if r.returncode == 0 else []


def find_agy():
    cmd = os.environ.get("AIDASH_AGY")
    if cmd is None:
        cmd = shutil.which("agy") or os.path.expanduser("~/.local/bin/agy")
    return cmd if cmd and os.path.exists(cmd) else None


def plan_prompt(projects):
    lines = []
    for p in projects:
        lines.append(f"- 项目 key={p['key']}｜{p['name']}｜目录 {p['cwd']}｜参与：{'、'.join(p['agents'])}"
                     f"｜最近一次：{p['last'] or '（无）'}")
        for c in p.get("commits") or []:
            lines.append(f"  - 最近提交：{c}")
    return f"""你是我的项目助理。下面是我最近用 AI 推进的项目。
请为每个项目：用一句话总结现在进展到哪；再给出 0 到 3 条接下来该做的具体任务（动词开头，20 字以内，能直接照着做）。
看不出下一步就留空。不要读文件、不要运行命令，只根据下面的信息回答。

最近的项目：
{chr(10).join(lines)}

只输出一个 JSON，不要别的文字，格式：
{{"projects": [{{"key": "项目 key", "summary": "一句话进展", "tasks": ["任务", "..."]}}]}}"""


def parse_plan(text):
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("AI 没给出规划")
    data = json.loads(text[start:end + 1])
    out = []
    for p in data.get("projects") or []:
        if not isinstance(p, dict) or not isinstance(p.get("key"), str):
            continue
        tasks = [clip(t, 60) for t in (p.get("tasks") or []) if isinstance(t, str) and t.strip()][:3]
        out.append({"key": p["key"], "summary": clip(p.get("summary"), 120), "tasks": tasks})
    return out


def run_agy(prompt, timeout=240):
    agy = find_agy()
    if agy is None:
        raise RuntimeError("没找到 agy（Antigravity CLI）")
    with tempfile.TemporaryDirectory() as d:
        r = subprocess.run([agy, "-p", prompt, "--mode", "plan", "--sandbox", "--output-format", "json",
                            "--model", os.environ.get("AIDASH_PLAN_MODEL") or PLAN_MODEL,
                            "--print-timeout", f"{timeout}s"],
                           cwd=d, capture_output=True, text=True, timeout=timeout + 30)
    try:
        response = json.loads(r.stdout, strict=False).get("response") or ""
    except ValueError:
        response = ""
    if not response.strip():
        raise RuntimeError(f"Gemini 没有回答（退出码 {r.returncode}）")
    return response


class TodoStore:
    def __init__(self, path=None, *, projects=recent_projects, ask=run_agy, now=lambda: datetime.now(UTC)):
        self.path = Path(os.path.expanduser(path or os.environ.get("AIDASH_TODOS") or "~/ai-workflow/state/todos.json"))
        self.projects, self.ask, self.now = projects, ask, now
        self.lock = threading.Lock()
        self.planning = False
        self.plan_error = None
        with self.file_lock():
            self.data, _ = self.load()
        self.cache = (0.0, [])

    # ---- 存取

    @contextmanager
    def file_lock(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.path.with_name(self.path.name + ".lock")
        with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "rb+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def load(self):
        backup = None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.validate(data)
        except FileNotFoundError:
            data = {"items": []}
        except (ValueError, RecursionError):
            # 文件坏了不覆盖：挪到一边留着，重新开始
            backup = self.path.with_name(self.path.name + f".bad-{time.time_ns()}")
            self.path.rename(backup)
            data = {"items": []}
        for item in data["items"]:
            item.setdefault("done", False)  # 手改过的文件可能缺这个字段，桌宠要求一定有
        data.setdefault("summaries", {})
        data.setdefault("plan_at", None)
        return data, backup

    @staticmethod
    def validate(data):
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError("待办清单格式不对")
        nullable_text = (str, type(None))
        for item in data["items"]:
            if (not isinstance(item, dict)
                    or not isinstance(item.get("id"), str)
                    or not isinstance(item.get("text"), str)
                    or not isinstance(item.get("done", False), bool)
                    or not isinstance(item.get("source", "me"), str)
                    or ("created" in item and not isinstance(item["created"], str))
                    or not isinstance(item.get("project"), nullable_text)
                    or not isinstance(item.get("done_at"), nullable_text)):
                raise ValueError("待办任务格式不对")
        summaries = data.get("summaries", {})
        if not isinstance(summaries, dict) or not isinstance(data.get("plan_at"), nullable_text):
            raise ValueError("待办规划格式不对")
        for summary in summaries.values():
            if (not isinstance(summary, dict) or not isinstance(summary.get("summary"), str)
                    or not isinstance(summary.get("at"), nullable_text)):
                raise ValueError("待办规划摘要格式不对")

    def save(self, data):
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".todos-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @contextmanager
    def edit(self):
        with self.lock, self.file_lock():
            # 重新读取文件得到独立的数据，写盘成功后才替换当前快照。
            data, backup = self.load()
            yield data
            try:
                self.save(data)
            except BaseException:
                if backup is not None:
                    backup.rename(self.path)
                raise
            self.data = data

    # ---- 操作

    def add(self, text, project=None, source="me"):
        if text is not None and not isinstance(text, str):
            raise ValueError("任务必须是文字")
        text = (text or "").strip()
        if not text:
            raise ValueError("任务不能为空")
        if len(text) > MAX_TEXT:
            raise ValueError(f"任务不能超过 {MAX_TEXT} 字")
        text = " ".join(text.split())
        with self.edit() as data:
            if len(data["items"]) >= MAX_ITEMS:
                raise ValueError("待办太多了，先清掉一些做完的")
            data["items"].append({"id": uuid.uuid4().hex[:12], "text": text, "done": False, "source": source,
                                  "project": clip(project, 40) or None, "created": iso(self.now())})

    def toggle(self, item_id):
        with self.edit() as data:
            item = self.find(data["items"], item_id)
            item["done"] = not item.get("done")
            item["done_at"] = iso(self.now()) if item["done"] else None

    def delete(self, item_id):
        with self.edit() as data:
            items = data["items"]
            items.remove(self.find(items, item_id))

    def clear_done(self):
        with self.edit() as data:
            data["items"] = [i for i in data["items"] if not i.get("done")]

    @staticmethod
    def find(items, item_id):
        for item in items:
            if item["id"] == item_id:
                return item
        raise KeyError(item_id)

    # ---- 最近项目和 AI 规划

    def recent(self):
        # 扫会话记录要读文件，10 秒内重复来取就用上次的结果
        at, items = self.cache
        if time.monotonic() - at > 10:
            items = self.projects(self.now())
            self.cache = (time.monotonic(), items)
        return items

    def start_plan(self):
        with self.lock:
            if self.planning:
                return False
            self.planning, self.plan_error = True, None
        threading.Thread(target=self.plan, daemon=True).start()
        return True

    def plan(self):
        try:
            projects = [dict(p) for p in self.recent()]
            if not projects:
                raise RuntimeError("最近 7 天没有 AI 推进过的项目")
            for p in projects:
                p["commits"] = git_log(p["cwd"])
            result = parse_plan(self.ask(plan_prompt(projects)))
            names = {p["key"]: p["name"] for p in projects}
            with self.edit() as data:
                items = data["items"]
                existing = {i["text"] for i in items}  # 做完的同名任务也不再加
                for r in result:
                    if r["key"] not in names:
                        continue
                    if r["summary"]:
                        data["summaries"][r["key"]] = {"summary": r["summary"], "at": iso(self.now())}
                    for t in r["tasks"]:
                        if t not in existing and len(items) < MAX_ITEMS:
                            existing.add(t)
                            items.append({"id": uuid.uuid4().hex[:12], "text": t, "done": False,
                                          "source": "ai", "project": names[r["key"]], "created": iso(self.now())})
                data["plan_at"] = iso(self.now())
        except Exception as exc:  # noqa: BLE001 — 任何失败都只显示在清单上，不影响看板
            with self.lock:
                self.plan_error = clip(str(exc) or type(exc).__name__, 80)
        finally:
            with self.lock:
                self.planning = False

    def view(self):
        projects = self.recent()
        with self.lock:
            summaries = self.data["summaries"]
            return {
                "items": [dict(i) for i in self.data["items"]],
                "projects": [{"key": p["key"], "name": p["name"], "cwd": p["cwd"], "agents": p["agents"],
                              "last": p["last"], "last_active": iso(p["last_active"]),
                              "summary": (summaries.get(p["key"]) or {}).get("summary")} for p in projects],
                "planning": self.planning,
                "plan_error": self.plan_error,
                "plan_at": self.data.get("plan_at"),
            }

    def handle(self, body):
        """处理页面发来的一次操作。"""
        action = body.get("action")
        if action == "add":
            self.add(body.get("text"), body.get("project"))
        elif action == "toggle":
            self.toggle(str(body.get("id")))
        elif action == "delete":
            self.delete(str(body.get("id")))
        elif action == "clear_done":
            self.clear_done()
        elif action == "plan":
            self.start_plan()
        else:
            raise ValueError("不认识的操作")
        return self.view()
