#!/usr/bin/env bash
# agent-bridge 安装脚本
#
#   ./install.sh [--skills-dir DIR] [--link-to DIR]... [--no-link] [--bin-dir DIR]
#                [--mode copy|link] [--name NAME] [--data-dir DIR] [--no-setup] [--force]
#   ./install.sh --check      只检查所需工具（见 INSTALL.md），不安装任何东西
#
# 默认：skill 复制到 ~/.agents/skills/agent-bridge（Codex 从这里读），
#       再在 ~/.claude/skills 建软链接（Claude Code 从这里读），
#       命令行链接到 ~/.local/bin/agent-bridge，然后进入交互式 setup。
# --mode link：skill 目录直接软链接到本仓库（开发用，改代码立即生效）。
# --name NAME：skill 用别的名字安装（只支持 copy 模式），例如验收用的 agent-bridge-dev，避免和正式版同名。
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SKILLS_DIR="$HOME/.agents/skills"
LINK_TO=()
NO_LINK=0
BIN_DIR="$HOME/.local/bin"
MODE=copy
NAME=agent-bridge
DATA_DIR=""
RUN_SETUP=1
FORCE=0
CHECK_ONLY=0

check_tools() {
  # 只检查、不安装。缺什么、怎么装见 INSTALL.md
  # 必需项（git、Python 3.9+、ps）由这里自己检查；执行方名单由源码里的注册表给出（不维护第二份名单）
  local extra="$HOME/.local/node/bin:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$HOME/.npm-global/bin"
  local PATH="$PATH:$extra"
  local missing=0 py_ok=0
  row() { printf '%-8s %-12s %s\n' "$1" "$2" "$3"; }
  echo "agent-bridge 依赖检查（不会安装任何东西；安装方式见 INSTALL.md）"
  if command -v git >/dev/null; then row ok git "$(git --version)"; else row missing git "必需"; missing=1; fi
  if command -v python3 >/dev/null && python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
    row ok python3 "$(python3 --version 2>&1)"; py_ok=1
  else row missing python3 "必需 3.9+"; missing=1; fi
  # 运行器用 ps 确认执行方进程组是否真的退出了
  if command -v ps >/dev/null; then row ok ps "系统自带"; else row missing ps "系统工具缺失"; missing=1; fi
  if command -v pandoc >/dev/null; then row ok pandoc "$(pandoc --version | head -1)"
  else row warn pandoc "可选：docx 附件需要它"; fi
  # 各类 agent（主窗口、执行方）都是选装：只列出状态，不提醒、不算缺失
  if [ $py_ok -eq 1 ]; then
    # 用本仓库的源码入口（不是 PATH 上可能是旧版的 agent-bridge），跳过模型发现
    local detected
    if detected="$(python3 "$SRC/scripts/agent-bridge" setup --detect --no-models 2>/dev/null)"; then
      printf '%s' "$detected" | python3 -c '
import json, sys
d = json.load(sys.stdin)
# 版本门槛（能不能派发）和能力证据（doctor 的能力说明，只认验收时的确切版本）分开写，免得两边说法对不上
names = {"ok": "版本可用", "unverified": "未验证的版本，默认不派发", "probe_failed": "读不到版本"}
for kind in d.get("workers_supported_now", []):
    info = d["agents"].get(kind)
    if not info:
        print("%-8s %-12s %s" % ("agent", kind, "未安装（选装）"))
        continue
    v = info.get("version") or {}
    state = "比已验证的发行线新，派发时会提醒" if v.get("newer") else names.get(v.get("status"), "")
    ev = info.get("capability_evidence") or {}
    if v.get("status") == "ok" and ev.get("verified_on"):
        where = "%s %s / %s" % (ev["verified_on"], "、".join(ev.get("platforms") or []), "、".join(ev.get("arches") or []))
        state += "；能力证据：" + ("与验收环境一致（按 %s 验收；沙箱预检以 doctor 为准）" % where if ev.get("current") else
                                   "和验收环境不一致（按 %s 验收），doctor 里显示未验证" % where)
    print("%-8s %-12s %s（%s） %s" % ("agent", kind, v.get("version") or "?", state, info["bin"]))
'
    else
      row warn agents "执行方探测失败（不影响安装）"
    fi
  else
    row skip agents "需要 Python 3.9+ 才能列出执行方"
  fi
  if command -v node >/dev/null; then row agent node "$(node --version)"; else row agent node "未安装（用 npm 装 Codex / Claude Code 时才需要）"; fi
  [ $missing -eq 0 ] && echo "总结：必需项齐全，可以运行 ./install.sh" || echo "总结：有必需项缺失，见上面的 missing"
  return $missing
}

while [ $# -gt 0 ]; do
  case "$1" in
    --skills-dir) SKILLS_DIR="$2"; shift 2 ;;
    --link-to) LINK_TO+=("$2"); shift 2 ;;
    --no-link) NO_LINK=1; shift ;;
    --bin-dir) BIN_DIR="$2"; shift 2 ;;
    --name) NAME="$2"; shift 2 ;;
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
case "$NAME" in ""|*/*|.*) echo "--name 不合法：$NAME" >&2; exit 2 ;; esac
if [ "$NAME" != agent-bridge ] && [ "$MODE" = link ]; then echo "--name 只支持 copy 模式（link 模式会改到仓库里的 SKILL.md）" >&2; exit 2; fi

command -v python3 >/dev/null || { echo "需要 python3（3.9+），见 INSTALL.md；可先运行 ./install.sh --check" >&2; exit 2; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || { echo "需要 Python 3.9+" >&2; exit 2; }

TARGET="$SKILLS_DIR/$NAME"
mkdir -p "$SKILLS_DIR"

# 已存在同名 skill：只有它本来就是我们装的（或加了 --force）才替换
if [ -e "$TARGET" ] || [ -L "$TARGET" ]; then
  if [ -L "$TARGET" ] && [ "$(cd "$TARGET" 2>/dev/null && pwd -P)" = "$SRC" ]; then
    # 已经链接到本仓库：link 模式保留；copy 模式必须先删掉链接，否则会把文件复制到仓库自己身上
    if [ "$MODE" = copy ]; then rm "$TARGET"; fi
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
  rm -rf "$TARGET/docs/plans"   # 开发过程的方案记录，运行时不需要
  if [ "$NAME" != agent-bridge ]; then
    python3 - "$TARGET/SKILL.md" "$NAME" <<'PYEOF'
import re, sys
path, name = sys.argv[1], sys.argv[2]
text = open(path, encoding="utf-8").read()
text = re.sub(r"^name: .*$", "name: " + name, text, count=1, flags=re.M)
open(path, "w", encoding="utf-8").write(text)
PYEOF
  fi
  echo "source=$SRC" > "$TARGET/.agent-bridge-install"
fi
chmod +x "$TARGET/scripts/agent-bridge"
echo "skill：$TARGET"

for dir in "${LINK_TO[@]}"; do
  mkdir -p "$dir"
  link="$dir/$NAME"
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
