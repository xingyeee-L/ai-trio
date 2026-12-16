# 三 AI 看板：采集服务规格

只用 Python 3.11 标准库，不装任何依赖。服务只监听 127.0.0.1。

## 文件

- `collector.py`：读三处记录，算出快照（纯函数为主，便于测试）。
- `server.py`：HTTP 服务。`python3 server.py [--port 8765]`。
- `index.html`：看板页面（Claude 写，你不要改）。
- `tests/`：`python3 -m unittest discover -s tests` 能跑通。测试只用 `tests/fixtures/` 里的假数据，不读真实主目录。

## 数据来源（路径都可用环境变量覆盖，测试里要用）

| 变量 | 默认 |
|---|---|
| `AIDASH_EVENTS` | `~/ai-workflow/logs/events.jsonl` |
| `AIDASH_CLAUDE_DIR` | `~/.claude/projects` |
| `AIDASH_CODEX_DIR` | `~/.codex/sessions` |

“今天”一律按本机时区的日期算。时间戳都是 UTC ISO 8601（带 `Z`）。

### 1. 派活事件 events.jsonl（agy-ask、codex-worker 写入，一行一个 JSON）

```json
{"ts":"2026-12-03T00:20:01.123Z","event":"start","run_id":"20261203002001-12345","agent":"gemini","pid":12345,"role":"plan","cwd":"/Users/x/proj","task":"任务前 120 个字","log":"/Users/x/ai-workflow/logs/agy-....md"}
{"ts":"2026-12-03T00:21:13.456Z","event":"end","run_id":"20261203002001-12345","agent":"gemini","pid":12345,"exit_code":0,"duration_ms":72333,"usage":{"input_tokens":14798,"output_tokens":748,"cache_read_tokens":9982}}
```

- `agent`：`gemini` 或 `codex`。`role`：gemini 为 `plan`/`copy`/`read`（`read` 是读和查、交摘要），codex 为 `code`/`resume`/`review`（`review` 是只审查不修改）。
- codex 的 end 事件里 `usage` 为 null，另带 `"codex_session":"<会话ID>"`（可能为 null）。
- 只有 start、没有 end：若 `pid` 进程还活着 → 运行中；进程不在了 → 中断（`interrupted`）。判断进程是否存活的函数要能在测试里替换。
- 坏行（不是 JSON、缺字段）跳过，计入 `errors`，不能让整个服务出错。

### 2. Claude 会话 `~/.claude/projects/**/*.jsonl`（递归，含子目录）

- 只读今天修改过的文件。按文件记住上次读到的位置，只读新增部分；文件变小了就从头读。
- `type=="assistant"` 的行：`message.usage` 有 `input_tokens`、`cache_creation_input_tokens`、`cache_read_input_tokens`、`output_tokens`；`message.model`；`message.stop_reason`（`tool_use` / `end_turn` / 其他）；`timestamp`。**同一个 `message.id` 会出现在多行，用量只算一次。**
- `type=="user"` 的行：`message.content` 为字符串时是用户发的话；为数组且含 `tool_result` 时是工具结果。
- `type=="last-prompt"` 的行：`lastPrompt` 是该会话最近一次用户请求的文字。
- 会话 = 一个顶层 jsonl 文件（`<项目>/<会话ID>.jsonl`）；子目录里的文件（子代理）用量计入，但不单独算会话状态。

### 3. Codex 会话 `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`

- 只读今天和昨天目录里的文件，同样增量读取。
- `type=="session_meta"`：`payload.id` 是会话 ID，`payload.originator`（`codex_exec` 是派活脚本跑的，其他是桌面版等）。
- `type=="event_msg"` 且 `payload.type=="task_started"` / `"task_complete"`：一轮活的开始和结束。
- `type=="event_msg"` 且 `payload.type=="token_count"`：`payload.info.total_token_usage` 是**该会话累计**用量（`input_tokens`、`cached_input_tokens`、`output_tokens`、`total_tokens`），取该会话最后一条；`payload.rate_limits.primary/secondary` 有 `used_percent`、`window_minutes`、`resets_at`（Unix 秒），`plan_type`。额度取所有会话里时间最新的一条；已过 `resets_at` 的窗口是上一轮的旧数，置为 null（显示未知）；两个窗口都没有时 quota 为 null，`quota_note` 写“最近没用过或额度已重置，下次用 Codex 后更新”。`info` 可能为 null。

### Gemini 额度（quota.py）
- 后台线程每 120 秒跑一次 `agy usage --json`，取 `command.data.groups` 里名字以 Gemini 开头的组；`buckets[].remaining_fraction` 换成已用百分比，`window` 含 week 的记为 secondary（10080 分钟），否则 primary（300 分钟），`reset_time` 早于 2000 年视为无。取数只读缓存，不卡看板；`AIDASH_AGY` 可指定命令，设为空则关闭。
### Claude 额度（quota.py · ClaudeQuota）
- 先看 `~/ai-workflow/state/claude-limits.json`（`ai-statusline` 在 Claude Code 每次刷新状态栏时写，`AIDASH_CLAUDE_LIMITS` 可改路径）：10 分钟内写过就直接用；下面的接口查不了（登录过期等）时，15 分钟内写过的也用，更旧的不用；已过重置时间的窗口不用。
- 后台每 120 秒：从钥匙串 `Claude Code-credentials`（找不到再读 `~/.claude/.credentials.json`）取 `claudeAiOauth.accessToken / expiresAt / subscriptionType`，GET `https://api.anthropic.com/api/oauth/usage`（头 `anthropic-beta: oauth-2025-04-20`）。`five_hour.utilization` → primary，`seven_day.utilization` → secondary。
- 只读不刷新令牌；令牌过期、没登录、401/403 且状态栏 15 分钟内没存过数时 quota 为 null，原因写进 `quota_note` 给页面显示。令牌只在内存里，不写日志和文件。`AIDASH_CLAUDE_USAGE=off` 关闭。
- 每个 agent 都有 `quota_note` 字段，默认 null。
- Claude、Gemini 额度在后台定时取；取数失败时还显示上次的数，但超过 15 分钟没取到新数就不再显示（quota 为 null，`quota_note` 说明原因），失败原因（异常、接口报错、登录失效）只在变化时往看板日志写一行；写日志失败也不影响下次重试。

## 用量口径（三家统一）

`tokens` = 新消耗的 token，不含缓存命中：
- Claude：`input_tokens + cache_creation_input_tokens + output_tokens`；另给 `cache_read`。
- Codex：每个今天有活动的会话取最后的累计值，`input_tokens - cached_input_tokens + output_tokens`，再求和；另给 `cache_read` = `cached_input_tokens` 之和。（会话跨天时也整段算进今天，可以接受。）
- Gemini：今天的 end 事件求和 `input_tokens + output_tokens`（agy 的 input_tokens 本身不含缓存命中，cache_read_tokens 可能比它还大）；另给 `cache_read` = `cache_read_tokens` 之和。

`calls`：Claude = 今天的回复条数（去重后的 message.id 数）；Gemini/Codex = 今天的 start 事件数（Codex 再加上今天非 `codex_exec` 会话的 task_started 数）。

## 状态规则

状态取值：`work` 工作中、`wait` 等你、`done` 刚做完、`err` 出错/中断、`rest` 休息。

- **Claude**：对每个今天的顶层会话，看最后一条 assistant / user 行：
  - 最后是 assistant 且 `stop_reason=="tool_use"`，或最后是带 tool_result 的 user 行，或最后是用户发的话（Claude 正在想）→ 若距今 < 10 分钟为 `work`。
  - 最后是 assistant 且 `stop_reason=="end_turn"` → 距今 < 30 分钟为 `wait`。
  - 其他或更久 → `rest`。
  - 整体状态取优先级 work > wait > rest；`running` = 处于 work 的会话数；`task` = 最近活动的那个 work（没有就 wait）会话的 `lastPrompt`，截到 40 字。
- **Gemini / Codex**：
  - 运行中的派活数 > 0 → `work`，`task` 为最近开始那个的 task。
  - Codex 另有：任一会话最后一个 task_started 晚于它的 task_complete 且文件 2 分钟内有更新 → 也算 `work`（非 codex_exec 会话的 task 写 "Codex 桌面版在干活"）。
  - 否则看最近一次结束：2 分钟内且 exit_code==0 → `done`；2 分钟内且非 0 或中断 → `err`。
  - 否则 → `rest`。
- 某家数据读取出错（目录不存在不算错，算空）→ 该家 `state` 为 `err`，`detail` 写原因。

## 接口

- `GET /` → `index.html`；同目录静态文件按扩展名给类型。不允许 `..` 跳出目录。
- `GET /api/snapshot` → 快照 JSON。
- `GET /api/stream` → SSE。连上立刻发一次 `data: <快照>`；之后每秒算一次，变了才发（比较时忽略 `now`）；每 15 秒发一行 `: ping` 保活。
- 所有响应加 `Cache-Control: no-store`。

快照格式：

```json
{
  "now": "2026-12-03T00:21:00.000Z",
  "agents": {
    "claude": {"state":"work","task":"…","detail":"","running":1,"model":"claude-opus-5-5","last_active":"…",
               "today":{"tokens":186000,"cache_read":2400000,"calls":42},"quota":null},
    "gemini": {"state":"rest","task":null,"detail":"","running":0,"model":null,"last_active":"…",
               "today":{"tokens":46000,"cache_read":30000,"calls":3},"quota":null},
    "codex":  {"state":"done","task":"…","detail":"","running":0,"model":null,"last_active":"…",
               "today":{"tokens":93000,"cache_read":68000,"calls":2},
               "quota":{"plan":"plus","primary":{"used_percent":3.0,"window_minutes":300,"resets_at":"…ISO"},
                        "secondary":{"used_percent":3.0,"window_minutes":10080,"resets_at":"…ISO"}}}
  },
  "feed": [
    {"run_id":"…","agent":"gemini","task":"…","role":"plan","started":"…","ended":"…或null",
     "status":"running|ok|fail|interrupted","duration_ms":72333,"tokens":5564}
  ],
  "errors": ["…"]
}
```

- `feed`：events.jsonl 里最近 30 个派活，新的在前。`tokens` 口径同上；codex 的用 `codex_session` 去 Codex 会话里找该会话累计用量，找不到为 null。
- `task`、`detail` 都是纯文字，页面会当文字显示。

## 测试必须覆盖

1. Claude：同一 message.id 多行只算一次；三种状态判断；子目录文件用量计入；增量读取（追加新行后再算，数字正确；文件被截短后从头读）。
2. Codex：多会话求和；额度取最新；`info` 为 null 不出错；task_started 无 task_complete 时为 work。
3. 事件：start+end 正常；只有 start 且进程活着 → running；进程不在 → interrupted；坏行跳过并记入 errors。
4. “今天”的边界：昨天的数据不计入今天的用量。
5. 服务：`/api/snapshot` 返回合法 JSON；`/../` 路径被拒绝；SSE 首条消息能读到。

## 待办清单（/api/todos）

- `GET /api/todos`：`{"items": [{id, text, done, source: "me"|"ai", project, created, done_at}], "projects": [{key, name, cwd, agents, last, last_active, summary}], "planning", "plan_error", "plan_at"}`。
- `POST /api/todos`：只收 `Content-Type: application/json` 且带 `X-AI-Trio: 1` 的请求（别的网页发不出来），body 为 `{"action": "add", "text", "project"?}`、`toggle`/`delete`（带 `id`）、`clear_done`、`plan`。成功返回同 GET；参数不对 400，任务不存在 404。
- 数据存 `~/ai-workflow/state/todos.json`（`AIDASH_TODOS` 可改），0600；文件坏了改名留着（`.bad-时间`），不覆盖。
- 最近项目：最近 7 天的 Claude Code 会话（标题、最后一句需求、所在目录，时间取记录里最后一条对话的时间，不取文件修改时间）和派活记录（按目录归并），临时目录里的不算，最多 6 个。
- AI 规划：后台用 `agy`（默认 `gemini-4-carbon-low`，`AIDASH_PLAN_MODEL` 可改）在空的临时目录里只读运行，每个项目回一句进展和最多 3 条任务；已有的同名任务不重复加。失败原因放在 `plan_error`。
