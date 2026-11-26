#!/usr/bin/env bash
# agent-bridge 安装脚本
#
#   ./install.sh [--skills-dir DIR] [--link-to DIR]... [--no-link] [--bin-dir DIR]
#                [--mode copy|link] [--data-dir DIR] [--no-setup] [--force]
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
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done
[ ${#LINK_TO[@]} -eq 0 ] && [ $NO_LINK -eq 0 ] && LINK_TO=("$HOME/.claude/skills")
case "$MODE" in copy|link) ;; *) echo "--mode 只能是 copy 或 link" >&2; exit 2 ;; esac

command -v python3 >/dev/null || { echo "需要 python3（3.9+）" >&2; exit 2; }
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
  for item in SKILL.md manifest.yaml README.md LICENSE agents references templates schemas scripts docs; do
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
