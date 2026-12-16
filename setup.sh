#!/usr/bin/env bash
# 一键安装多模型协作工作流（Claude 总指挥 + Gemini 顾问 + Codex 工程师）
# 用法：bash ~/Desktop/AI/ai-workflow/setup.sh
# 可以重复运行：已经装好的会跳过。
set -uo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
WF="$HOME/ai-workflow"
BIN="$HOME/.local/bin"

# 备份用不重名的文件名：同一秒备份两次也不会覆盖前一份
backup_name() { local n="$1.bak.$(date +%Y%m%d-%H%M%S)" i=1; while [[ -e "$n" || -L "$n" ]]; do n="$1.bak.$(date +%Y%m%d-%H%M%S).$i"; i=$((i+1)); done; echo "$n"; }
say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  ✓ %s\n' "$*"; }
warn() { printf '  ! %s\n' "$*"; }

# 1. 把文件放到主目录下的 ~/ai-workflow（不放桌面，避免命令行工具读桌面时反复弹权限）
say "1/4 复制工作流文件到 $WF"
mkdir -p "$WF/bin" "$WF/logs" "$WF/dashboard" "$BIN" "$HOME/.claude"
TOOLS=(agy-ask codex-worker ai-event ai-dash ai-quota ai-statusline)
for t in "${TOOLS[@]}"; do cp "$SRC/bin/$t" "$WF/bin/$t"; chmod +x "$WF/bin/$t"; done
cp "$SRC/dashboard/index.html" "$SRC/dashboard/server.py" "$SRC/dashboard/collector.py" "$SRC/dashboard/quota.py" "$SRC/dashboard/todos.py" "$WF/dashboard/"
mkdir -p "$WF/dashboard/sprites" && cp "$SRC/dashboard/sprites/"*.png "$WF/dashboard/sprites/"
# 桌宠：用系统自带的 Swift 编译，装到 ~/Applications/AI桌宠.app（没有 Swift 就跳过，网页看板照常可用）
if command -v swiftc >/dev/null 2>&1; then
  if bash "$SRC/pet/build.sh" >/dev/null 2>&1; then
    echo "   桌宠已安装：~/Applications/AI桌宠.app"
    pgrep -x AIPet >/dev/null || open "$HOME/Applications/AI桌宠.app" 2>/dev/null || true
  else
    echo "   桌宠编译没成功，可以单独运行 bash $SRC/pet/build.sh 看原因"
  fi
fi
# 派活记录和完整输出只让自己能读
chmod 700 "$WF/logs"
find "$WF/logs" -type f -exec chmod go-rwx {} +
# 规则文件只有一份 CLAUDE.md，Claude Code 和 Codex 都链接到它
if [[ -f "$WF/CLAUDE.md" ]] && ! cmp -s "$SRC/CLAUDE.md" "$WF/CLAUDE.md"; then
  cp "$WF/CLAUDE.md" "$(backup_name "$WF/CLAUDE.md")" && warn "旧版 CLAUDE.md 已备份在 $WF"
fi
cp "$SRC/CLAUDE.md" "$WF/CLAUDE.md"
# 记下仓库位置：规则里说“改原件”，AI 要知道原件在哪
printf '%s\n' "$SRC" > "$WF/.source"
for t in "${TOOLS[@]}"; do ln -sf "$WF/bin/$t" "$BIN/$t"; done
ok "${TOOLS[*]} 已放进 $BIN"
# 看板在跑的话重启一下，用上新版本
if "$WF/bin/ai-dash" status 2>/dev/null | grep -q "^看板在运行"; then "$WF/bin/ai-dash" stop >/dev/null; "$WF/bin/ai-dash" start >/dev/null && ok "看板已重启"; fi

# 2. 让 Claude Code 和 Codex 读到规则文件（链接过去，改原件两边同时生效）
say "2/4 链接规则文件"
mkdir -p "$HOME/.codex"
targets=("$HOME/.claude/CLAUDE.md" "$HOME/.codex/AGENTS.md")
# 主目录里早先放过一份 AGENTS.md 的，也改成链接，免得留着旧规则
[[ -e "$HOME/AGENTS.md" || -L "$HOME/AGENTS.md" ]] && targets+=("$HOME/AGENTS.md")
for target in "${targets[@]}"; do
  if [[ -e "$target" && ! -L "$target" ]]; then
    # 备份没成功就不动原文件
    if mv "$target" "$(backup_name "$target")"; then warn "原来的 $target 已改名备份"; else warn "$target 备份失败，没有替换它"; continue; fi
  fi
  # -n：目标本身是指向文件夹的旧链接时，替换链接本身，不往那个文件夹里写
  ln -sfn "$WF/CLAUDE.md" "$target"
  # 装完核对：两处读到的必须就是仓库里这一份
  if cmp -s "$target" "$SRC/CLAUDE.md"; then ok "$target → $WF/CLAUDE.md"; else warn "$target 没有指向最新规则，请检查"; fi
done

# 让 Claude Code 每次收到消息时看到三家额度（ai-quota），状态栏顺便存下 Claude 自己的额度（ai-statusline）
# 只加我们这两项，不动已有的其他设置；改之前先备份
settings="$HOME/.claude/settings.json"
SETTINGS="$settings" QUOTA_CMD="$WF/bin/ai-quota" STATUS_CMD="$WF/bin/ai-statusline" python3 - <<'PY' || warn "没能改 ${settings}，额度提示没接上"
import json, os, shlex, stat, sys, tempfile, time

settings = os.environ["SETTINGS"]
path = os.path.realpath(settings)
quota_path, status_path = os.environ["QUOTA_CMD"], os.environ["STATUS_CMD"]
quota, status = shlex.quote(quota_path), shlex.quote(status_path)


def read_settings():
    try:
        with open(path, "rb") as f:
            return f.read(), stat.S_IMODE(os.fstat(f.fileno()).st_mode)
    except FileNotFoundError:
        return None, 0o600


def write_settings_file(contents, mode, suffix):
    fd, name = tempfile.mkstemp(prefix=os.path.basename(path) + suffix, dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(contents)
            f.flush()
            os.fchmod(f.fileno(), mode)
    except BaseException:
        os.unlink(name)
        raise
    return name


original, mode = read_settings()
try:
    data = json.loads(original.decode("utf-8")) if original is not None else {}
    before = json.dumps(data, sort_keys=True)
except ValueError:
    print(f"  ! {path} 不是有效的 JSON，没有改它")
    sys.exit(1)
groups = data.setdefault("hooks", {}).setdefault("UserPromptSubmit", [])
installed = False
for group in groups:
    for hook in group.get("hooks", []):
        if hook.get("command") in (quota_path, quota):
            hook["command"] = quota
            installed = True
if not installed:
    groups.append({"hooks": [{"type": "command", "command": quota, "timeout": 5}]})
line = data.get("statusLine")
if line is None:
    data["statusLine"] = {"type": "command", "command": status}
elif line.get("command") in (status_path, status):
    line["command"] = status
else:
    print("  ! 你已经有自己的状态栏，没有替换；看板的 Claude 额度只能靠终端登录读取")
if json.dumps(data, sort_keys=True) == before:
    print("  ✓ 额度提示和状态栏已经接好")
    sys.exit(0)

contents = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
tmp = write_settings_file(contents, mode, ".tmp.")
backup = None
try:
    if original is not None:
        backup = write_settings_file(original, mode, time.strftime(".bak.%Y%m%d-%H%M%S."))
    if os.path.realpath(settings) != path or read_settings()[0] != original:
        print("  ! 设置在安装时被改过，请重跑 setup.sh")
        sys.exit(1)
    os.replace(tmp, path)
except BaseException:
    os.unlink(tmp)
    if backup is not None:
        os.unlink(backup)
    raise
print("  ✓ Claude Code 每次收到消息会看到三家额度；状态栏显示 Claude 额度")
PY

# 个人技能（personal/ 下每个带 SKILL.md 的文件夹，不对外发布）：链接给 Claude Code 和 Codex，
# 链接到仓库原件，技能学习时改的就是原件
for skill in "$SRC"/personal/*/; do
  [[ -f "$skill/SKILL.md" ]] || continue
  name="$(basename "$skill")"
  for dir in "$HOME/.claude/skills" "$HOME/.codex/skills"; do
    mkdir -p "$dir"
    target="$dir/$name"
    if [[ -e "$target" && ! -L "$target" ]]; then
      mv "$target" "$(backup_name "$target")" || { warn "$target 备份失败，没有替换它"; continue; }
    fi
    ln -sfn "${skill%/}" "$target" && ok "技能 $name → $target"
  done
done

# 3. 确保 ~/.local/bin 在命令路径里
say "3/4 检查命令路径"
if ! grep -qs 'HOME/.local/bin' "$HOME/.zshrc"; then
  printf '\n# AI 工作流命令\nexport PATH="$HOME/.local/bin:$PATH"\n' >> "$HOME/.zshrc"
  ok "已把 ~/.local/bin 加进 ~/.zshrc"
else
  ok "~/.local/bin 已在 ~/.zshrc 里"
fi
export PATH="$BIN:$PATH"

# 4. 安装三个命令行工具（官方安装脚本）
say "4/4 安装命令行工具"
install_one() {
  local name="$1" cmd="$2" url="$3" runner="$4"
  if command -v "$cmd" >/dev/null 2>&1; then
    ok "$name 已安装（$(command -v "$cmd")），跳过"
    return
  fi
  echo "  正在安装 $name ..."
  if curl -fsSL "$url" | "$runner"; then
    ok "$name 安装完成"
  else
    warn "$name 安装失败，可以稍后单独运行：curl -fsSL $url | $runner"
  fi
}
install_one "Claude Code"     claude https://claude.ai/install.sh             bash
install_one "Codex CLI"       codex  https://chatgpt.com/codex/install.sh     sh
install_one "Antigravity CLI" agy    https://antigravity.google/cli/install.sh bash

say "装好了。接下来三步："
cat <<'EOF'
  1. 关掉这个终端窗口，重新打开一个（让新的命令路径生效）。
  2. 依次运行下面三个命令，各登录一次，登录完输入 /exit 或按两次 Ctrl+C 退出：
       claude      ← 用你的 Claude 订阅账号登录
       codex       ← 选 “Sign in with ChatGPT”
       agy         ← 用你的 Google 账号登录
  3. 进入任意一个项目文件夹，运行 claude，就可以开始了。
     想试一下协作是否通：在 claude 里说“用 agy-ask 问一下 Gemini：这个项目是做什么的”。
EOF
