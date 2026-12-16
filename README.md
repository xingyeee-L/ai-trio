# ai-trio

**English summary.** ai-trio is a small set of rules and shell scripts that lets Claude Code delegate work to two other coding agents on macOS: Gemini (via the Antigravity CLI) reads code and drafts plans, and Codex writes self-contained code and does read-only reviews before anything is merged. Claude stays the single point of contact and verifies the results itself. Every hand-off is logged, and a local dashboard (plus an optional pixel-art desktop pet) shows what each agent is doing and how much quota it has used.

The rest of this README is in Chinese. The setup is personal and macOS-only.

**Experiment: when is a second coding agent worth it?** [`experiments/agent-review/`](experiments/agent-review/) is a standalone harness that does not depend on the rest of ai-trio. It runs real maintenance tasks from open-source Python projects in two ways, one agent alone, or the same agent plus a read-only reviewer and one revision pass. Each run is scored with acceptance tests that the agents never see. It records whether the hidden tests pass, how long the run took, what it cost, and how often an agent said "done" when the tests disagreed. It uses only the Python standard library and git, and it can wrap any command-line agent.

---

# 三 AI 协作工作流

在 Mac 上的 Claude Code 里让 Claude、Gemini、Codex 分工合作：Claude 当总指挥，Gemini 当顾问，Codex 当工程师。平时照常只和 Claude 说话，它会按 `CLAUDE.md` 里的规则找 Gemini 出方案或改文案、把成块代码派给 Codex 在后台写，做完自己核实再汇报。

另外附带两个小工具：一个网页看板，一个桌宠。三个 AI 在忙什么、用了多少额度，一眼就能看到。

![桌宠](docs/pet.png)

![看板](docs/dashboard.png)

## 分工

| 角色 | 谁 | 做什么 |
|---|---|---|
| 总指挥 | Claude（Claude Code） | 理解需求、拆任务、写前端和小改动、核实结果、向你汇报 |
| 顾问 | Gemini（Antigravity CLI） | 读代码和资料交摘要；大方案独立出一份供对比；帮忙改界面文案。只读，不改文件 |
| 工程师 | Codex（Codex CLI） | 写和页面无关的代码、修问题；合并前做只读审查 |

分工规则写在 [`CLAUDE.md`](CLAUDE.md) 里。这是作者自己的规则，你可以直接改成你的习惯。

## 需要准备

- macOS 13 或更新
- 三个账号：Claude 订阅（Claude Code）、ChatGPT 账号（Codex CLI，OpenAI 的命令行工具）、Google 账号（Antigravity CLI，Google 的命令行工具）
- Python 3.10 或更新（看板要用）
- Xcode 命令行工具（编译桌宠要用；没有也能用其他部分）

## 安装

```bash
git clone https://github.com/xingyeee-L/ai-trio.git
cd ai-trio
bash setup.sh
```

`setup.sh` 会做这几件事，可以重复运行：

1. 把脚本、看板复制到 `~/ai-workflow`，命令放进 `~/.local/bin`，并把 `~/.local/bin` 加进 `~/.zshrc` 的 PATH。
2. 把 `~/.claude/CLAUDE.md` 和 `~/.codex/AGENTS.md` 都链接到同一份规则文件。原来已有的文件会先改名备份，不会删掉；想保留自己原来的规则，把它合并进仓库的 `CLAUDE.md` 再运行一次 `setup.sh`。
3. 在 `~/.claude/settings.json` 里加两项（改之前先备份，不动你已有的设置）：每次你发消息时附上一行三家额度给 Claude 看；状态栏显示 Claude 额度。你已经有自己的状态栏的话不替换。
4. 把仓库 `personal/` 下每个带 `SKILL.md` 的文件夹链接成 Claude Code 和 Codex 的技能（`~/.claude/skills`、`~/.codex/skills`）。`personal/` 放个人技能，比如规则里提到的 `my-voice`（照你的说话风格写中文、从你的反馈里学习），不随公开版发布；没有这个文件夹就跳过。
5. 编译桌宠，装到 `~/Applications/AI桌宠.app` 并启动。第一次启动会打开开机自启，不想要可以在右键菜单里关掉。
6. 检查 Claude Code、Codex CLI、Antigravity CLI：已装的跳过，没装的用官方安装脚本装上。

装完重开一个终端，依次运行 `claude`、`codex`、`agy`，各登录一次。之后进入任意项目文件夹运行 `claude`，照常提需求就行。想确认装通了，可以跟它说：“用 agy-ask 问一下 Gemini 这个项目是做什么的”。

## 平时怎么用

派活命令一般不用手动敲，Claude 会按规则自己调用。想手动用时：

```bash
agy-ask --read <目录> "要弄清什么"               # 请 Gemini 读代码、日志、文档，交回摘要
agy-ask <目录> "任务"                            # 请 Gemini 独立出一份方案
agy-ask --copy <目录> "任务"                     # 请 Gemini 当文案顾问
codex-worker <git目录> "任务"                    # 派成块代码给 Codex（目录要是 git 仓库）
codex-worker --small <git目录> "任务"            # 派修问题、小改动给 Codex
codex-worker --review <git目录> "范围"           # 请 Codex 只审查、不修改
codex-worker --resume <会话ID> <git目录> "追加"  # 接着上次的会话（ID 在上次输出末尾）
```

模型按活的轻重自动选：Gemini 读和查用快的模型，出方案、改文案用强的；Codex 小改动思考浅一档，成块代码深一档，审查最深。Antigravity 里也能选 Claude 模型，用的是它那边单独的一份额度，不占 Claude 订阅，Claude 额度紧时规则会让 Claude 这样借力。想自己指定，设环境变量 `AGY_ASK_MODEL`（可选的模型用 `agy models` 查）或 `CODEX_WORKER_MODEL`、`CODEX_WORKER_EFFORT`。

看板命令：

```bash
ai-dash          # 启动并在浏览器打开看板（ai-dash mini 是精简版）
ai-dash status   # 看板在不在跑，有没有读不懂的记录
ai-dash stop     # 停掉看板（桌宠开着时会再把它拉起来）
```

所有派活都会记一笔，看板上能看到。完整输出在 `~/ai-workflow/logs`。

### 三家额度平衡着用

Claude 最贵也最容易先用完，所以规则让它把读和查交给 Gemini、把和页面无关的代码改动交给 Codex，自己只管页面、视觉和最后的核实。你每次发消息时，Claude 都会看到这样一行：

```
【三家额度已用】Claude 5小时 72%（1小时30分后重置）、本周 30%；Codex 本周 12%；Gemini 5小时 0%、本周 7%。偏紧：Claude，能派的优先派给 Codex、Gemini。
```

哪家用过六成算偏紧，Claude 会把活往另外两家挪。

## 看板

运行 `ai-dash` 打开，地址是 `http://127.0.0.1:8765/`；桌宠开着时会自动把它拉起来。能看到：

- 三个 AI 现在的状态：在干活、等你回复、刚做完、出错了、休息
- 今天用了多少 token，订阅额度用了多少、多久后重置
- 最近派过的活
- 有新回复或状态变化时，头顶会弹出对话气泡

## 桌宠

三个像素小人坐在屏幕右下角的小桌后面，状态和看板同步，有新回复时会冒对话气泡。

- 点小人或菜单栏的三个小圆点：弹出小面板，看额度和最近派活
- 拖动：换位置
- 调大小：触控板双指捏合、按住 ⌥ 滚动，或右键菜单里拖滑块
- 右键菜单（小人或菜单栏图标上都行）：隐藏/显示小人、开机自动启动、打开完整看板、退出

小人下面挂着一张待办清单，跟着小人一起移动：

- 在输入框里打字、回车，加一条自己的任务；点圆圈标为做完，鼠标移上去可以删掉
- 「最近在推进」列出最近 7 天 Claude、Gemini、Codex 干过活的项目
- 点「AI 规划」：Gemini 读这些项目最近的需求和提交记录，每个项目写一句进展，再补上接下来该做的任务（标着「AI 规划」）
- 不想要：右键菜单里关掉「待办清单」

有程序全屏时（比如全屏看视频）它不会出现在画面上；平时想藏起来，用右键菜单里的「隐藏小人」。

## 隐私

- 看板只在本机 `127.0.0.1` 上开服务，不对外。
- 看板读的都是本机文件：Claude Code、Codex 的会话记录和派活日志。
- 显示 Claude 额度时，优先用 Claude Code 状态栏传来的数（存在 `~/ai-workflow/state`，只有你自己能读）；没有时从钥匙串读取 Claude Code 的登录凭证，用它向 Anthropic 官方接口查询用量。凭证只在内存里用，不写文件、不打印，请求不跟随跳转。钥匙串里读不到时，会改读 `~/.claude/.credentials.json`。不想要这个功能：在 `~/.zprofile` 里加一行 `export AIDASH_CLAUDE_USAGE=off`，先从右键菜单退出桌宠，再开一个新终端运行 `ai-dash stop`，然后重新打开桌宠或看板。
- Gemini 额度用 `agy usage` 查询。
- 待办存在 `~/ai-workflow/state/todos.json`，只有你自己能读。点「AI 规划」时，最近项目的名称、目录、最后一句需求和最近 5 条提交说明会发给 Gemini；不点就不会发。
- 派活记录和 Gemini、Codex 的完整输出都在 `~/ai-workflow/logs`，设成只有你自己能读。

## 改规则

直接改仓库里的 `CLAUDE.md`，别改 `~/.claude/CLAUDE.md`（下次运行 `setup.sh` 会被覆盖）。改完重新运行 `bash setup.sh`，Claude Code 和 Codex 就都用上新规则了。

## 测试（改代码时用）

```bash
python3 -m unittest discover -s dashboard/tests
```

## 已知限制

- 只支持 macOS。
- 看板依赖 Claude Code、Codex 记录文件的格式。工具升级后如果格式变了，`ai-dash status` 会提示有记录没读懂，需要更新看板。

## 许可

代码使用 [MIT 许可](LICENSE)。

三个小人的像素形象，是参照网上流传的 AI 生成角色图重画的。如果你是原图作者、希望撤下，请提 issue。
