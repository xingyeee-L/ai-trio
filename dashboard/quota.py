"""Gemini 和 Claude 的额度，换算成和 Codex 一样的格式：
{"plan": ..., "primary": 5 小时窗口, "secondary": 每周窗口}，窗口为
{"used_percent", "window_minutes", "resets_at"}。
"""

import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

UTC = timezone.utc


def _iso(dt):
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _window(used, minutes, reset, now):
    if not isinstance(used, (int, float)) or isinstance(used, bool) or not math.isfinite(used):
        return None
    if reset is not None and reset <= now:
        # 窗口已经重置、新数还没取到：显示未知，不冒充 0%
        return None
    # 不在这里舍入，由页面统一取整，避免两次舍入多出 1 个百分点
    used = max(0.0, min(100.0, float(used)))
    return {"used_percent": used, "window_minutes": minutes,
            "resets_at": _iso(reset) if reset is not None else None}


def parse_agy_usage(raw, now):
    """把 `agy usage --json` 的输出换算成额度。只取 Gemini 模型组。"""
    data = json.loads(raw, strict=False)
    groups = (((data or {}).get("command") or {}).get("data") or {}).get("groups") or []
    for group in groups:
        if not isinstance(group, dict) or not str(group.get("name", "")).startswith("Gemini"):
            continue
        quota = {"plan": None, "primary": None, "secondary": None}
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            remaining = bucket.get("remaining_fraction")
            if not isinstance(remaining, (int, float)) or isinstance(remaining, bool):
                continue
            try:
                reset = datetime.fromisoformat(str(bucket.get("reset_time")).replace("Z", "+00:00"))
                if reset.year < 2000:
                    reset = None
            except ValueError:
                reset = None
            window = str(bucket.get("window") or bucket.get("id") or "")
            key, minutes = ("secondary", 10080) if "week" in window else ("primary", 300)
            quota[key] = _window((1 - remaining) * 100, minutes, reset, now)
        if quota["primary"] or quota["secondary"]:
            return quota
    return None


def parse_claude_usage(raw, now, plan=None):
    """把 Claude 订阅用量接口的返回换算成额度：five_hour → primary，seven_day → secondary。"""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("usage must be an object")
    quota = {"plan": plan, "primary": None, "secondary": None}
    for name, key, minutes in (("five_hour", "primary", 300), ("seven_day", "secondary", 10080)):
        w = data.get(name)
        if not isinstance(w, dict):
            continue
        try:
            reset = datetime.fromisoformat(str(w.get("resets_at")).replace("Z", "+00:00")) if w.get("resets_at") else None
            if reset is not None and reset.tzinfo is None:
                reset = reset.replace(tzinfo=UTC)
        except ValueError:
            reset = None
        quota[key] = _window(w.get("utilization"), minutes, reset, now)
    return quota if quota["primary"] or quota["secondary"] else None


class LoginInvalid(Exception):
    """登录没了或失效：旧额度不能再显示。"""


class CachedQuota:
    """后台定时取额度，看板取数时直接拿缓存，不会卡住。子类实现 fetch()，返回 (额度或 None, 说明或 None)。"""

    interval = 120
    stale = 900  # 这么久没取到新数，旧数就不再显示（免得一直挂着过时的数）

    def __init__(self):
        self.lock = threading.Lock()
        self.value = None
        self.note = None
        self.fetched = 0.0
        self.ok_at = None  # 上次取数成功的时间（墙上时间，电脑睡眠也算在内）
        self.last_error = None
        self.busy = False

    def enabled(self):
        return True

    def fetch(self):
        raise NotImplementedError

    def get_note(self):
        with self.lock:
            return self.note

    def refresh(self):
        clear = False
        value = note = None
        try:
            try:
                result = self.fetch()  # (额度, 说明) 或 (额度, 说明, 这份数据的时间)
                value, note = result[:2]
                data_at = result[2] if len(result) > 2 else time.time()
            except LoginInvalid as exc:
                note, clear = str(exc), True
            except Exception as exc:
                note = "最近读不到新数"
                self.log_failure(f"{type(exc).__name__}: {str(exc)[:200]}")
            else:
                if value is None:
                    self.log_failure(note or "没取到额度")
            if clear:
                self.log_failure(note)
            elif value is not None:
                self.last_error = None
            with self.lock:
                if clear:
                    self.value = None
                if value is not None:
                    self.value, self.ok_at = value, data_at  # 按数据本身的时间算新旧
                self.note = note
        finally:
            with self.lock:
                self.busy = False  # 不管中间出了什么错，都要允许下次重试

    def log_failure(self, error):
        """失败原因变了才往看板日志写一行，免得刷屏；写日志本身失败也不影响取数。"""
        if error == self.last_error:
            return
        self.last_error = error
        try:
            print(f"[额度] {type(self).__name__} 取数失败：{error}", file=sys.stderr, flush=True)
        except Exception:
            pass

    def get(self, now):
        if not self.enabled():
            return None
        with self.lock:
            # 缓存里有窗口过了重置时间，就提前去取新数
            expired = self.value is not None and any(
                w and w["resets_at"] and datetime.fromisoformat(w["resets_at"].replace("Z", "+00:00")) <= now
                for w in (self.value["primary"], self.value["secondary"]))
            elapsed = time.monotonic() - self.fetched
            # 取数失败时也别每秒都跑：过期后最快 15 秒重试一次
            due = not self.busy and (elapsed >= self.interval or (expired and elapsed >= 15))
            if due:
                self.busy, self.fetched = True, time.monotonic()
            value = self.value
        if due:
            threading.Thread(target=self.refresh, daemon=True).start()
        if value is None or (self.ok_at is not None and time.time() - self.ok_at > self.stale):
            return None
        # 用缓存时也要按当前时间判断窗口是否已重置
        quota = {"plan": value["plan"],
                 **{k: (_window(w["used_percent"], w["window_minutes"],
                                datetime.fromisoformat(w["resets_at"].replace("Z", "+00:00")) if w["resets_at"] else None, now)
                        if w else None) for k, w in (("primary", value["primary"]), ("secondary", value["secondary"]))}}
        return quota if quota["primary"] or quota["secondary"] else None


class GeminiQuota(CachedQuota):
    """跑 `agy usage --json`。"""

    def __init__(self, command=None):
        super().__init__()
        if command is None:
            command = os.environ.get("AIDASH_AGY")
            if command is None:
                command = "agy"
        # 空字符串表示关闭；命令名按 PATH 解析，找不到再试默认安装位置
        if command and os.sep not in command:
            command = shutil.which(command) or (os.path.expanduser("~/.local/bin/agy") if command == "agy" else None)
        self.command = command

    def enabled(self):
        return bool(self.command) and os.path.exists(self.command)

    def fetch(self):
        run = subprocess.run([self.command, "usage", "--json"], capture_output=True,
                             text=True, timeout=30)
        quota = parse_agy_usage(run.stdout, datetime.now(UTC)) if run.stdout.strip() else None
        if quota is None:
            raise RuntimeError(f"agy usage 没给出额度（退出码 {run.returncode}）")
        return quota, None


USAGE_URL = "https://api.anthropic.com/api/oauth/usage"


def read_claude_login():
    """读 Claude Code 存在钥匙串里的订阅登录。返回 (accessToken, expiresAt 毫秒, 套餐) 或 None。
    令牌只留在内存里用来查额度，不写日志、不写文件、不外传给别处。"""
    raw = None
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                           capture_output=True, text=True, timeout=20)
        if r.returncode == 0:
            raw = r.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    if raw is None:
        try:
            with open(os.path.expanduser("~/.claude/.credentials.json"), encoding="utf-8") as f:
                raw = f.read()
        except OSError:
            return None
    try:
        oauth = json.loads(raw).get("claudeAiOauth") or {}
    except (ValueError, AttributeError):
        return None
    token = oauth.get("accessToken")
    if not isinstance(token, str) or not token:
        return None
    expires = oauth.get("expiresAt")
    plan = oauth.get("subscriptionType")
    return token, expires if isinstance(expires, (int, float)) else None, plan if isinstance(plan, str) else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # 不跟随跳转：否则令牌会随请求头被带到别的网站
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


_opener = urllib.request.build_opener(_NoRedirect)


def fetch_claude_usage(token):
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "Accept": "application/json",
        "User-Agent": "ai-dashboard",
    })
    with _opener.open(req, timeout=15) as resp:
        return resp.read().decode("utf-8")


def read_statusline_limits(now, path=None):
    """读 ai-statusline 存下的 Claude 额度（Claude Code 状态栏每次刷新时写）。读不到返回 (None, None)。"""
    path = path or os.path.expanduser(os.environ.get("AIDASH_CLAUDE_LIMITS") or "~/ai-workflow/state/claude-limits.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        saved = float(data["saved_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None, None
    quota = {"plan": None, "primary": None, "secondary": None}
    for name, key, minutes in (("five_hour", "primary", 300), ("seven_day", "secondary", 10080)):
        w = data.get(name)
        if not isinstance(w, dict):
            continue
        reset = w.get("resets_at")
        try:
            reset = datetime.fromtimestamp(float(reset), UTC) if reset is not None else None
        except (TypeError, ValueError, OverflowError, OSError):
            reset = None
        quota[key] = _window(w.get("used_percentage"), minutes, reset, now)
    return (quota if quota["primary"] or quota["secondary"] else None), saved


class ClaudeQuota(CachedQuota):
    """用 Claude Code 的订阅登录查 Claude.ai 额度。只读登录，不刷新令牌（刷新由 Claude Code 自己做）。"""

    fresh = 600  # 状态栏 10 分钟内写过的数，直接用

    def __init__(self, read_login=read_claude_login, fetch=fetch_claude_usage, enabled=None,
                 read_cached=read_statusline_limits):
        super().__init__()
        self.read_login, self.fetch_usage, self.read_cached = read_login, fetch, read_cached
        self.on = (os.environ.get("AIDASH_CLAUDE_USAGE", "on") != "off") if enabled is None else enabled

    def enabled(self):
        return self.on

    def fetch(self):
        cached, saved = self.read_cached(datetime.now(UTC))
        if cached is not None and time.time() - saved <= self.fresh:
            return cached, None, saved
        try:
            return self.fetch_api()
        except LoginInvalid:
            # 只用桌面版时，终端的登录不会续期；用状态栏存下的数顶上，但太旧的不算
            if cached is not None and time.time() - saved <= self.stale:
                return cached, None, saved
            raise

    def fetch_api(self):
        login = self.read_login()
        if login is None:
            raise LoginInvalid("终端里的 Claude Code 没登录订阅")
        token, expires, plan = login
        if expires is not None and expires / 1000 <= time.time():
            raise LoginInvalid("登录已过期，在终端用一次 Claude Code 就会续上")
        try:
            raw = self.fetch_usage(token)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise LoginInvalid("登录已失效，请在终端重新登录") from None
            return None, f"查询失败（{exc.code}）"
        except (OSError, ValueError):
            return None, "暂时连不上 Claude 查额度"
        value = parse_claude_usage(raw, datetime.now(UTC), plan)
        return value, None if value else "没查到额度数据"
