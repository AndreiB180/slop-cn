#!/usr/bin/env bash
# 把 skill 链接进 Claude Code。改仓库里的文件即时生效，不用重装。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${CLAUDE_SKILLS_DIR:-$HOME/.claude/skills}/slop-cn"
mkdir -p "$(dirname "$TARGET")"
if [ -e "$TARGET" ] || [ -L "$TARGET" ]; then
  echo "已存在 $TARGET，先删掉再装。"
  exit 1
fi
ln -s "$ROOT/skill" "$TARGET"
echo "已链接 $TARGET -> $ROOT/skill"
echo "在 Claude Code 里用 /slop-cn 调用，或者直接说\"把这段改成 AI 腔\"。"
