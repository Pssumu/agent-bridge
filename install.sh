#!/usr/bin/env bash
# agent-bridge 安装脚本
#
#   ./install.sh [--skills-dir DIR] [--link-to DIR]... [--no-link] [--bin-dir DIR]
#                [--mode copy|link] [--data-dir DIR] [--no-setup] [--force]
#   ./install.sh --check      只检查所需工具（见 INSTALL.md），不安装任何东西
#
# 默认：skill 复制到 ~/.agents/skills/agent-bridge（Codex 从这里读），
#       再在 ~/.claude/skills 建软链接（Claude Code 从这里读），
#       命令行链接到 ~/.local/bin/agent-bridge，然后进入交互式 setup。
# --mode link：skill 目录直接软链接到本仓库（开发用，改代码立即生效）。
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SKILLS_DIR="$HOME/.agents/skills"
LINK_TO=()
NO_LINK=0
BIN_DIR="$HOME/.local/bin"
MODE=copy
DATA_DIR=""
RUN_SETUP=1
FORCE=0
CHECK_ONLY=0

check_tools() {
  # 只检查、不安装。缺什么、怎么装见 INSTALL.md
  local extra="$HOME/.local/node/bin:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$HOME/.npm-global/bin"
  local PATH="$PATH:$extra"
  local missing=0 workers=0
  row() { printf '%-8s %-12s %s\n' "$1" "$2" "$3"; }
  echo "agent-bridge 依赖检查（不会安装任何东西；安装方式见 INSTALL.md）"
  if command -v git >/dev/null; then row ok git "$(git --version)"; else row missing git "必需"; missing=1; fi
  if command -v python3 >/dev/null && python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'; then
    row ok python3 "$(python3 --version 2>&1)"
  else row missing python3 "必需 3.9+"; missing=1; fi
  if command -v claude >/dev/null; then row ok claude "$(claude --version 2>/dev/null | head -1)"
  else row warn claude "未找到 Claude Code（如果主窗口用别的 agent 可以忽略）"; fi
  if command -v codex >/dev/null; then
    if codex login status >/dev/null 2>&1; then row ok codex "$(codex --version 2>/dev/null | head -1)，已登录"; workers=1
    else row warn codex "已安装但未登录：请用户运行 codex login"; fi
  else row missing codex "可选执行方：npm install -g @openai/codex"; fi
  if command -v opencode >/dev/null; then
    if opencode auth list 2>/dev/null | sed 's/\x1b\[[0-9;]*m//g' | grep -qi deepseek; then
      row ok opencode "$(opencode --version 2>/dev/null | head -1)，已配置 DeepSeek"; workers=1
    else row warn opencode "已安装但没有 DeepSeek 凭据：请用户运行 opencode auth login"; fi
  else row missing opencode "可选执行方（DeepSeek）：npm install -g opencode-ai"; fi
  if command -v node >/dev/null; then row ok node "$(node --version)"
  else row warn node "用 npm 安装 Codex / OpenCode 时需要 Node.js（https://nodejs.org/）"; fi
  if command -v pandoc >/dev/null; then row ok pandoc "$(pandoc --version | head -1)"
  else row warn pandoc "可选：docx 附件需要它"; fi
  if command -v pgrep >/dev/null; then row ok pgrep "系统自带"; else row missing pgrep "系统工具缺失"; missing=1; fi
  [ $workers -eq 0 ] && { echo "总结：没有可用的执行方（Codex 已登录，或 OpenCode 已配置 DeepSeek，至少一个）"; missing=1; }
  [ $missing -eq 0 ] && echo "总结：必需项齐全，可以运行 ./install.sh" || echo "总结：有必需项缺失，见上面的 missing"
  return $missing
}

while [ $# -gt 0 ]; do
  case "$1" in
    --skills-dir) SKILLS_DIR="$2"; shift 2 ;;
    --link-to) LINK_TO+=("$2"); shift 2 ;;
    --no-link) NO_LINK=1; shift ;;
    --bin-dir) BIN_DIR="$2"; shift 2 ;;
    --mode) MODE="$2"; shift 2 ;;
    --data-dir) DATA_DIR="$2"; shift 2 ;;
    --no-setup) RUN_SETUP=0; shift ;;
    --force) FORCE=1; shift ;;
    --check) CHECK_ONLY=1; shift ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done
if [ $CHECK_ONLY -eq 1 ]; then check_tools; exit $?; fi
[ ${#LINK_TO[@]} -eq 0 ] && [ $NO_LINK -eq 0 ] && LINK_TO=("$HOME/.claude/skills")
case "$MODE" in copy|link) ;; *) echo "--mode 只能是 copy 或 link" >&2; exit 2 ;; esac

command -v python3 >/dev/null || { echo "需要 python3（3.9+），见 INSTALL.md；可先运行 ./install.sh --check" >&2; exit 2; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || { echo "需要 Python 3.9+" >&2; exit 2; }

TARGET="$SKILLS_DIR/agent-bridge"
mkdir -p "$SKILLS_DIR"

# 已存在同名 skill：只有它本来就是我们装的（或加了 --force）才替换
if [ -e "$TARGET" ] || [ -L "$TARGET" ]; then
  if [ -L "$TARGET" ] && [ "$(cd "$TARGET" 2>/dev/null && pwd -P)" = "$SRC" ]; then
    : # 已经链接到本仓库
  elif [ -f "$TARGET/.agent-bridge-install" ] || [ $FORCE -eq 1 ]; then
    rm -rf "$TARGET"
  else
    echo "已存在 $TARGET，且不是 agent-bridge 安装的；确认可以覆盖请加 --force" >&2
    exit 2
  fi
fi

if [ "$MODE" = link ]; then
  [ -L "$TARGET" ] || ln -s "$SRC" "$TARGET"
else
  mkdir -p "$TARGET"
  for item in SKILL.md manifest.yaml README.md INSTALL.md LICENSE agents references templates schemas scripts docs; do
    [ -e "$SRC/$item" ] && cp -R "$SRC/$item" "$TARGET/"
  done
  find "$TARGET" -name '__pycache__' -type d -prune -exec rm -rf {} +
  echo "source=$SRC" > "$TARGET/.agent-bridge-install"
fi
chmod +x "$TARGET/scripts/agent-bridge"
echo "skill：$TARGET"

for dir in "${LINK_TO[@]}"; do
  mkdir -p "$dir"
  link="$dir/agent-bridge"
  if [ -L "$link" ]; then
    rm "$link"
  elif [ -e "$link" ]; then
    echo "跳过 $link：已存在同名目录（不是软链接），请手动处理" >&2
    continue
  fi
  ln -s "$TARGET" "$link"
  echo "链接：$link → $TARGET"
done

mkdir -p "$BIN_DIR"
ln -sf "$TARGET/scripts/agent-bridge" "$BIN_DIR/agent-bridge"
echo "命令：$BIN_DIR/agent-bridge"
case ":$PATH:" in *":$BIN_DIR:"*) ;; *) echo "提示：$BIN_DIR 不在 PATH 里，请加入，或用完整路径调用" ;; esac

if [ $RUN_SETUP -eq 1 ]; then
  if [ -t 0 ]; then
    args=(setup)
    [ -n "$DATA_DIR" ] && args+=(--data-dir "$DATA_DIR")
    "$TARGET/scripts/agent-bridge" "${args[@]}" || {
      echo "setup 没有完成；已有配置时可用：agent-bridge setup --force" >&2; }
  else
    echo "非交互环境，跳过 setup；请运行：agent-bridge setup"
  fi
fi
