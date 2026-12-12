"""Incremental collection of the three agents' local JSONL records."""

import json
import math
import os
import re
import stat
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from quota import ClaudeQuota, GeminiQuota


UTC = timezone.utc
ROLES = {"gemini": ("plan", "copy", "read"), "codex": ("code", "resume", "review")}


def timestamp(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("expected a UTC timestamp ending in Z")
    return datetime.fromisoformat(value).astimezone(UTC)


def iso(value):
    if value is None:
        return None
    precision = "microseconds" if value.microsecond % 1000 else "milliseconds"
    return value.isoformat(timespec=precision).replace("+00:00", "Z")


def string(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    return value


def nullable_string(value, field):
    return None if value is None else string(value, field)


def mapping(value, field):
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def integer(value, field, *, signed=False):
    minimum = -(2**63) if signed else 0
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError(f"{field} must be {'a signed' if signed else 'a nonnegative'} 64-bit integer")
    return value


def counters(usage, names):
    return tuple(integer(usage[name], name) for name in names)


def reject_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def process_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def recent(at, now, minutes):
    return at is not None and now - timedelta(minutes=minutes) < at <= now


def latest(*times):
    return max((at for at in times if at is not None), default=None)


_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_SENTENCE = re.compile(r"[。！？!?]")


def say_text(text, limit=60):
    """回复里挑第一句像人话的：跳过标题、代码块、表格，去掉 Markdown 记号，太长就截断。"""
    if not isinstance(text, str):
        return None
    fenced = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("```"):
            fenced = not fenced
            continue
        if fenced or not line or line.startswith(("#", "|", "---", "<")):
            continue
        line = _BULLET.sub("", _LINK.sub(r"\1", line))
        line = re.sub(r"[*_`>]+", "", line).strip()
        if not line:
            continue
        match = _SENTENCE.search(line)
        if match and 8 <= match.end() < len(line):
            line = line[:match.end()]
        return line if len(line) <= limit else line[:limit - 1] + "…"
    return None


def newer_say(current, at, text):
    text = say_text(text)
    if text is None or (current is not None and current[0] > at):
        return current
    return at, text


def say_json(say):
    return {"at": iso(say[0]), "text": say[1]} if say else None


def agent_snapshot(*, state="rest", task=None, running=0, model=None, last_active=None,
                   tokens=0, cache_read=0, calls=0, quota=None, say=None):
    return {
        "state": state, "task": task, "detail": "", "running": running, "say": say_json(say),
        "model": model, "last_active": iso(last_active),
        "today": {"tokens": tokens, "cache_read": cache_read, "calls": calls},
        "quota": quota, "quota_note": None,
    }


class JsonlFile:
    """Keep parsed summaries and a byte cursor, including any unfinished line."""

    def __init__(self, path, source, factory):
        self.path = path
        self.source = source
        self.factory = factory
        self.identity = None
        self.stamp = None
        self.io_error = None
        self.reset()

    def reset(self):
        self.data = self.factory()
        self.row_errors = []
        self.offset = 0
        self.tail = b""
        self.pending = bytearray()
        self.line_number = 0

    def update(self, info):
        identity = (info.st_dev, info.st_ino)
        stamp = (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if identity == self.identity and stamp == self.stamp:
            return
        self.stamp = None
        self.io_error = None
        try:
            # A file may have been replaced between stat and open.
            with open(self.path, "rb", opener=self.open_nonblocking) as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise OSError("expected a regular file")
                identity = (info.st_dev, info.st_ino)
                stamp = (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                if identity != self.identity or info.st_size < self.offset:
                    self.reset()
                elif self.tail:
                    # Catch a truncate-and-rewrite even if the file has grown again.
                    stream.seek(self.offset - len(self.tail))
                    if stream.read(len(self.tail)) != self.tail:
                        self.reset()
                self.identity = identity
                stream.seek(self.offset)
                while self.offset < info.st_size:
                    raw = stream.readline(info.st_size - self.offset)
                    if not raw:
                        break
                    self.offset += len(raw)
                    self.tail = (self.tail + raw[-64:])[-64:]
                    if not raw.endswith(b"\n"):
                        self.pending.extend(raw)
                        continue
                    if self.pending:
                        self.pending.extend(raw)
                        raw = self.pending
                        self.pending = bytearray()
                    self.line_number += 1
                    self.consume(raw)
            if self.offset == info.st_size:
                self.stamp = stamp
        except OSError as exc:
            self.io_error = f"{self.path}: {exc.strerror or exc}"

    @staticmethod
    def open_nonblocking(path, flags):
        return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))

    def consume(self, raw):
        agent = self.source
        try:
            row = mapping(json.loads(raw.decode("utf-8"), parse_constant=reject_constant),
                          "record")
            reported_agent = row.get("agent")
            if agent is None and isinstance(reported_agent, str) and reported_agent in ROLES:
                agent = reported_agent
            self.data.ingest(row)
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError, OSError) as exc:
            self.row_errors.append((agent, f"{self.path}:{self.line_number}: {exc}"))

    def errors(self):
        yield from self.row_errors
        if self.io_error:
            yield self.source, self.io_error


class ClaudeData:
    def __init__(self, day):
        self.day = day
        self.prompt = None
        self.activity = None
        self.model = None
        self.replies = defaultdict(dict)
        self.usage_revision = 0
        self.say = None

    def ingest(self, row):
        kind = string(row["type"], "type")
        if kind == "last-prompt":
            # 新版 Claude Code 也会写只带 leafUuid、没有 lastPrompt 的记录
            if row.get("lastPrompt") is not None:
                self.prompt = string(row["lastPrompt"], "lastPrompt")
        elif kind == "assistant":
            at = timestamp(row["timestamp"])
            message = mapping(row["message"], "message")
            identifier = string(message["id"], "message.id")
            model = nullable_string(message.get("model"), "message.model")
            reason = nullable_string(message.get("stop_reason"), "message.stop_reason")
            usage = mapping(message["usage"], "message.usage")
            inputs, outputs = counters(usage, ("input_tokens", "output_tokens"))
            created = integer(usage.get("cache_creation_input_tokens", 0), "cache_creation_input_tokens")
            cached = integer(usage.get("cache_read_input_tokens", 0), "cache_read_input_tokens")
            replies = self.replies[self.day(at)]
            reply = (at, inputs + created + outputs, cached)
            if identifier not in replies or (at >= replies[identifier][0] and reply != replies[identifier]):
                replies[identifier] = reply
                self.usage_revision += 1
            # 回完一轮才算等你；tool_use 或还没写完（stop_reason 为空）都算在干活
            self.activity = (at, "wait" if reason in ("end_turn", "stop_sequence", "max_tokens", "refusal") else "work")
            if model is not None:
                self.model = (at, model)
            content = message.get("content")
            if isinstance(content, list):
                text = "\n".join(part["text"] for part in content
                                 if isinstance(part, dict) and part.get("type") == "text"
                                 and isinstance(part.get("text"), str))
                self.say = newer_say(self.say, at, text)
        elif kind == "user":
            at = timestamp(row["timestamp"])
            content = mapping(row["message"], "message")["content"]
            if isinstance(content, str):
                self.activity = (at, "work")
            elif isinstance(content, list):
                # 工具结果，或带图片等的用户消息，Claude 接下来都要接着干
                self.activity = (at, "work")
            else:
                raise ValueError("message.content must be a string or an array")


def quota_window(value):
    if value is None:
        return None
    value = mapping(value, "rate limit window")
    used = value.get("used_percent")
    if used is not None and (type(used) not in (int, float) or not math.isfinite(used)):
        raise ValueError("used_percent must be a finite number")
    minutes = value.get("window_minutes")
    if minutes is not None:
        minutes = integer(minutes, "window_minutes")
    reset = value.get("resets_at")
    if reset is not None:
        reset = datetime.fromtimestamp(integer(reset, "resets_at"), UTC)
    return {"used_percent": used, "window_minutes": minutes, "resets_at": iso(reset)}


def drop_reset_windows(quota, now):
    """过了重置时间的窗口是上一轮的旧数：去掉（显示未知），和 Claude、Gemini 一致。"""
    if quota is None:
        return None
    out = dict(quota)
    for key in ("primary", "secondary"):
        w = out.get(key)
        if w and w.get("resets_at") and datetime.fromisoformat(w["resets_at"].replace("Z", "+00:00")) <= now:
            out[key] = None
    return out if out.get("primary") or out.get("secondary") else None


class CodexData:
    def __init__(self, day):
        self.day = day
        self.session = None
        self.originator = None
        self.active_days = set()
        self.last_active = None
        self.started = None
        self.completed = None
        self.calls = Counter()
        self.usage = None
        self.quota = None
        self.say = None
        # Codex 桌面版能导入别的 AI 的对话，导入的轮次不算 Codex 自己干的活
        self.imported = False

    def ingest(self, row):
        at = timestamp(row["timestamp"])
        day = self.day(at)
        kind = string(row["type"], "type")
        if kind == "session_meta":
            payload = mapping(row["payload"], "payload")
            session = string(payload["id"], "payload.id")
            originator = string(payload["originator"], "payload.originator")
            self.session, self.originator = session, originator
        elif kind == "event_msg":
            payload = mapping(row["payload"], "payload")
            event = string(payload["type"], "payload.type")
            if event == "task_started":
                turn = payload.get("turn_id")
                self.imported = isinstance(turn, str) and turn.startswith("external-import")
                if not self.imported:
                    self.started = latest(self.started, at)
                    self.calls[day] += 1
            elif self.imported:
                pass
            elif event == "task_complete":
                self.completed = latest(self.completed, at)
                self.say = newer_say(self.say, at, payload.get("last_agent_message"))
            elif event == "agent_message":
                self.say = newer_say(self.say, at, payload.get("message"))
            elif event == "token_count":
                self.ingest_tokens(payload, at)
        elif kind == "response_item" and not self.imported:
            payload = mapping(row["payload"], "payload")
            if payload.get("type") == "message" and payload.get("role") == "assistant":
                content = payload.get("content")
                if isinstance(content, list):
                    text = "\n".join(part["text"] for part in content
                                     if isinstance(part, dict) and part.get("type") in ("output_text", "text")
                                     and isinstance(part.get("text"), str))
                    self.say = newer_say(self.say, at, text)
        if self.imported:
            return
        self.active_days.add(day)
        self.last_active = latest(self.last_active, at)

    def ingest_tokens(self, payload, at):
        info = payload.get("info")
        usage = None
        if info is not None:
            info = mapping(info, "info")
            usage = mapping(info["total_token_usage"], "total_token_usage")
            inputs, cached, outputs = counters(usage, ("input_tokens", "cached_input_tokens", "output_tokens"))
            usage = (at, inputs - cached + outputs, cached)
        limits = payload.get("rate_limits")
        quota = None
        if limits is not None:
            limits = mapping(limits, "rate_limits")
            quota = {
                "plan": nullable_string(limits.get("plan_type"), "plan_type"),
                "primary": quota_window(limits.get("primary")),
                "secondary": quota_window(limits.get("secondary")),
            }
        if usage is not None:
            self.usage = usage
        if quota is not None and (self.quota is None or at >= self.quota[0]):
            self.quota = (at, quota)


@dataclass
class Start:
    at: datetime
    pid: int
    role: str
    task: str
    log: str = ""
    observed_alive: bool = False
    interrupted_at: datetime | None = None


@dataclass
class End:
    at: datetime
    exit_code: int
    duration_ms: int | None
    usage: tuple[int, int] | None
    session: str | None


class EventData:
    def __init__(self, day):
        self.day = day
        self.starts = {}
        self.ends = {}
        self.calls = Counter()
        self.usage = defaultdict(Counter)

    def ingest(self, row):
        at = timestamp(row["ts"])
        day = self.day(at)
        agent = string(row["agent"], "agent")
        if agent not in ROLES:
            raise ValueError(f"unknown agent {agent!r}")
        identifier = string(row["run_id"], "run_id")
        pid = integer(row["pid"], "pid")
        if pid == 0:
            raise ValueError("pid must be positive")
        if row["event"] == "start":
            role = string(row["role"], "role")
            if role not in ROLES[agent]:
                raise ValueError(f"invalid {agent} role {role!r}")
            string(row["cwd"], "cwd")
            log = string(row["log"], "log")
            task = string(row["task"], "task")
            self.starts[agent, identifier] = Start(at, pid, role, task, log)
            self.calls[agent, day] += 1
        elif row["event"] == "end":
            exit_code = integer(row["exit_code"], "exit_code", signed=True)
            duration = row["duration_ms"]
            if duration is not None:
                duration = integer(duration, "duration_ms")
            usage = row["usage"]
            session = None
            if agent == "gemini" and usage is not None:
                usage = mapping(usage, "usage")
                inputs = integer(usage.get("input_tokens", 0), "input_tokens")
                outputs = integer(usage.get("output_tokens", 0), "output_tokens")
                cached = integer(usage.get("cache_read_tokens", 0), "cache_read_tokens")
                usage = (inputs + outputs, cached)
            elif agent == "codex":
                if usage is not None:
                    raise ValueError("Codex event usage must be null")
                session = nullable_string(row["codex_session"], "codex_session")
            self.ends[agent, identifier] = End(at, exit_code, duration, usage, session)
            if usage is not None:
                self.usage[day].update(tokens=usage[0], cache_read=usage[1])
        else:
            raise ValueError(f"unknown event {row['event']!r}")


class Collector:
    def __init__(self, *, pid_alive=process_alive, local_timezone=None):
        def path(variable, default):
            return Path(os.path.expanduser(os.environ.get(variable) or default))

        self.events_path = path("AIDASH_EVENTS", "~/ai-workflow/logs/events.jsonl")
        self.claude_dir = path("AIDASH_CLAUDE_DIR", "~/.claude/projects")
        self.codex_dir = path("AIDASH_CODEX_DIR", "~/.codex/sessions")
        self.gemini_quota = GeminiQuota()
        self.claude_quota = ClaudeQuota()
        self.local_timezone = local_timezone
        self.pid_alive = pid_alive
        self.claude_files = {}
        self.codex_files = {}
        self.events_file = None
        self.log_says = {}
        self.claude_usage_key = None
        self.claude_usage = (0, 0, 0)

    def local_day(self, at):
        return at.astimezone(self.local_timezone).date()

    @staticmethod
    def file_info(path, agent, errors):
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise OSError("expected a regular file")
            return info
        except FileNotFoundError:
            return None
        except OSError as exc:
            errors.append((agent, f"{path}: {exc.strerror or exc}"))
            return None

    @staticmethod
    def mtime(info):
        return datetime.fromtimestamp(info.st_mtime, UTC)

    def claude_paths(self, errors):
        def walk_error(exc):
            if not isinstance(exc, FileNotFoundError):
                errors.append(("claude", f"{exc.filename}: {exc.strerror or exc}"))

        for directory, subdirs, names in os.walk(self.claude_dir, onerror=walk_error):
            subdirs.sort()
            for name in sorted(names):
                if name.endswith(".jsonl"):
                    yield Path(directory) / name

    def codex_paths(self, day, errors):
        for date in (day - timedelta(days=1), day):
            directory = self.codex_dir / f"{date.year:04d}" / f"{date.month:02d}" / f"{date.day:02d}"
            try:
                for path in sorted(directory.iterdir()):
                    if path.name.startswith("rollout-") and path.suffix == ".jsonl":
                        yield path
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors.append(("codex", f"{directory}: {exc.strerror or exc}"))

    def read_sessions(self, paths, files, source, factory, day, errors):
        current = {}
        for path in paths:
            info = self.file_info(path, source, errors)
            if info is None:
                continue
            try:
                modified = self.mtime(info)
                if source == "claude" and self.local_day(modified) != day:
                    continue
            except (ValueError, OverflowError, OSError) as exc:
                errors.append((source, f"{path}: {exc}"))
                continue
            file = files.get(path)
            if file is None:
                file = JsonlFile(path, source, factory)
            file.update(info)
            errors.extend(file.errors())
            current[path] = file, modified
        files.clear()
        files.update((path, file) for path, (file, _) in current.items())
        return current

    def claude_snapshot(self, now, day, errors):
        files = self.read_sessions(self.claude_paths(errors), self.claude_files, "claude",
                                   lambda: ClaudeData(self.local_day), day, errors)
        usage_key = (day, tuple((file.data, file.data.usage_revision) for file, _ in files.values()))
        if usage_key != self.claude_usage_key:
            replies = {}
            for file, _ in files.values():
                for identifier, reply in file.data.replies.get(day, {}).items():
                    if identifier not in replies or reply[0] >= replies[identifier][0]:
                        replies[identifier] = reply
            self.claude_usage = (sum(reply[1] for reply in replies.values()),
                                 sum(reply[2] for reply in replies.values()), len(replies))
            self.claude_usage_key = usage_key

        running = 0
        work = None
        waiting = None
        last_active = None
        model = None
        say = None
        for path, (file, _) in files.items():
            if len(path.relative_to(self.claude_dir).parts) != 2:
                continue
            data = file.data
            if data.model is not None and (model is None or data.model[0] >= model[0]):
                model = data.model
            if data.say is not None and (say is None or data.say[0] >= say[0]):
                say = data.say
            if data.activity is None:
                continue
            at, state = data.activity
            last_active = latest(last_active, at)
            if state == "work" and recent(at, now, 10):
                running += 1
                if work is None or at >= work[0]:
                    work = at, data.prompt
            elif state == "wait" and recent(at, now, 30) and (waiting is None or at >= waiting[0]):
                waiting = at, data.prompt
        active = work or waiting
        tokens, cache_read, calls = self.claude_usage
        return agent_snapshot(
            state="work" if work else "wait" if waiting else "rest",
            task=active[1][:40] if active and active[1] is not None else None,
            running=running, model=model[1] if model else None, last_active=last_active,
            tokens=tokens, cache_read=cache_read, calls=calls, say=say,
        )

    def codex_sessions(self, now, day, errors):
        files = self.read_sessions(self.codex_paths(day, errors), self.codex_files, "codex",
                                   lambda: CodexData(self.local_day), day, errors)
        sessions = defaultdict(list)
        for path, (file, modified) in files.items():
            data = file.data
            sessions[data.session or path].append((data, modified))

        usage_by_session = {}
        active = Counter()
        tokens = cache_read = calls = 0
        last_active = quota = say = None
        for session, records in sessions.items():
            usage = None
            started = completed = started_file_mtime = None
            used_today = False
            originator = None
            session_calls = 0
            for data, modified in records:
                originator = data.originator or originator
                used_today |= day in data.active_days
                session_calls += data.calls[day]
                last_active = latest(last_active, data.last_active)
                completed = latest(completed, data.completed)
                if data.started is not None and (started is None or data.started >= started):
                    started, started_file_mtime = data.started, modified
                if data.usage is not None and (usage is None or data.usage[0] >= usage[0]):
                    usage = data.usage
                if data.quota is not None and (quota is None or data.quota[0] >= quota[0]):
                    quota = data.quota
                if data.say is not None and (say is None or data.say[0] >= say[0]):
                    say = data.say
            if originator != "codex_exec":
                calls += session_calls
            if started is not None and (completed is None or started > completed) and recent(started_file_mtime, now, 2):
                active[originator == "codex_exec"] += 1
            if usage is not None:
                usage_by_session[session] = usage[1]
                if used_today:
                    tokens += usage[1]
                    cache_read += usage[2]
        current = drop_reset_windows(quota[1], now) if quota else None
        codex = agent_snapshot(last_active=last_active, tokens=tokens, cache_read=cache_read,
                               calls=calls, quota=current, say=say)
        if current is None:  # 额度只记在 Codex 自己的会话里，最近没用或已过重置时间就没有当前数
            codex["quota_note"] = "最近没用过或额度已重置，下次用 Codex 后更新"
        return codex, usage_by_session, active[False], active[True]

    def event_data(self, errors):
        info = self.file_info(self.events_path, None, errors)
        if info is None:
            self.events_file = None
            return EventData(self.local_day)
        if self.events_file is None:
            self.events_file = JsonlFile(self.events_path, None, lambda: EventData(self.local_day))
        self.events_file.update(info)
        errors.extend(self.events_file.errors())
        return self.events_file.data

    def dispatches(self, now, day, errors, gemini, codex, codex_usage, desktop_running, exec_running):
        events = self.event_data(errors)
        agents = {"gemini": gemini, "codex": codex}
        running = {agent: [] for agent in agents}
        finished = {agent: [] for agent in agents}
        last_active = dict.fromkeys(agents)
        feed = []
        for (agent, run_id), start in sorted(events.starts.items(),
                                              key=lambda entry: entry[1].at, reverse=True):
            end = events.ends.get((agent, run_id))
            last_active[agent] = latest(last_active[agent], start.at)
            duration = tokens = None
            if end is not None:
                status = "ok" if end.exit_code == 0 else "fail"
                finished[agent].append((end.at, status, start.task))
                duration = end.duration_ms
                tokens = end.usage[0] if end.usage is not None else codex_usage.get(end.session)
            else:
                try:
                    alive = self.pid_alive(start.pid)
                except (OSError, OverflowError) as exc:
                    errors.append((agent, f"PID {start.pid}: {exc}"))
                    alive = False
                if alive:
                    start.observed_alive, start.interrupted_at = True, None
                    status = "running"
                    running[agent].append(start.task)
                else:
                    if start.observed_alive and start.interrupted_at is None:
                        start.interrupted_at = now
                    interrupted = start.interrupted_at or start.at
                    last_active[agent] = latest(last_active[agent], interrupted)
                    status = "interrupted"
                    finished[agent].append((interrupted, status, start.task))
            if len(feed) < 30:
                feed.append({
                    "run_id": run_id, "agent": agent, "task": start.task, "role": start.role,
                    "started": iso(start.at), "ended": iso(end.at) if end else None,
                    "status": status, "duration_ms": duration, "tokens": tokens,
                })

        for (agent, run_id), end in events.ends.items():
            last_active[agent] = latest(last_active[agent], end.at)
            if (agent, run_id) not in events.starts:
                finished[agent].append((end.at, "ok" if end.exit_code == 0 else "fail", None))

        replies = sorted(((end.at, key) for key, end in events.ends.items()
                          if key[0] == "gemini" and end.exit_code == 0 and key in events.starts), reverse=True)
        # 最新那份日志暂时读不到时，退回上一份，不让上一句话消失
        for at, key in replies[:5]:
            text = self.log_reply(events.starts[key].log)
            if text:
                gemini["say"] = say_json((at, text))
                break
        gemini["today"].update(events.usage.get(day, {}))
        for agent, snapshot in agents.items():
            snapshot["today"]["calls"] += events.calls[agent, day]
            previous = snapshot["last_active"]
            snapshot["last_active"] = iso(latest(last_active[agent], timestamp(previous) if previous else None))
            count = len(running[agent])
            task = running[agent][0] if count else None
            if agent == "codex":
                # Exec sessions can be the same runs as live dispatches, which carry no session ID yet.
                count = max(count, exec_running) + desktop_running
                if task is None and desktop_running:
                    task = "Codex 桌面版在干活"
            if count:
                snapshot.update(state="work", task=task, running=count)
            elif finished[agent]:
                ended, status, task = max(finished[agent], key=lambda item: item[0])
                if recent(ended, now, 2):
                    snapshot.update(state="done" if status == "ok" else "err", task=task)
        return feed

    def log_reply(self, log):
        """Gemini 的回答写在派活日志里。只读日志目录里的 .md 普通文件（不跟随符号链接），只读开头一段。"""
        if log in self.log_says:
            return self.log_says[log]
        text = None
        try:
            path = Path(log)
            folders = {self.events_path.parent.resolve(), Path(os.path.expanduser("~/ai-workflow/logs")).resolve()}
            if path.is_absolute() and path.suffix == ".md" and path.parent.resolve() in folders:
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                with os.fdopen(fd, "rb") as stream:
                    if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        text = say_text(stream.read(16384).decode("utf-8", "replace"))
        except (OSError, ValueError, RuntimeError):
            text = None
        # 只记住读到的；没读到的下次再试（日志可能还没写完）
        if text is not None and len(self.log_says) < 500:
            self.log_says[log] = text
        return text

    def snapshot(self, now=None):
        now = datetime.now(UTC) if now is None else now.astimezone(UTC)
        day = self.local_day(now)
        errors = []
        claude = self.claude_snapshot(now, day, errors)
        claude["quota"] = self.claude_quota.get(now)
        if claude["quota"] is None:
            claude["quota_note"] = self.claude_quota.get_note()
        gemini = agent_snapshot(quota=self.gemini_quota.get(now))
        if gemini["quota"] is None:
            gemini["quota_note"] = self.gemini_quota.get_note()
        codex, usage, desktop_running, exec_running = self.codex_sessions(now, day, errors)
        agents = {"claude": claude, "gemini": gemini, "codex": codex}
        feed = self.dispatches(now, day, errors, gemini, codex, usage, desktop_running, exec_running)
        for source, reason in errors:
            for agent in (source,) if source else ROLES:
                agents[agent]["state"] = "err"
                if not agents[agent]["detail"]:
                    agents[agent]["detail"] = reason
        return {"now": iso(now), "agents": agents, "feed": feed,
                "errors": [reason for _, reason in errors]}
