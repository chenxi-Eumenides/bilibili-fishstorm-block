#!/usr/bin/env bash
# 数据分支辅助脚本：为 GitHub Actions 管理 "data" 持久化数据分支。
#
# 用法:
#   scripts/data_branch.sh prepare <worktree_dir>          准备数据分支工作树
#   scripts/data_branch.sh commit <worktree_dir> "<msg>"   提交并推送数据分支
#
# 约定:
# - 脚本在仓库根目录运行，主仓库命令直接执行；
#   对数据工作树内部的命令一律用 git -C，路径全部加引号。
# - 输出中不含任何凭据。
set -euo pipefail

BOT_NAME="github-actions[bot]"
BOT_EMAIL="41898282+github-actions[bot]@users.noreply.github.com"

usage() {
  echo "用法: $0 {prepare|commit} <worktree_dir> [commit message]" >&2
  exit 2
}

# prepare <worktree_dir>
# 数据分支来源优先级: 本地 data 分支 > origin/data > 全新 orphan 分支
cmd_prepare() {
  local dir="$1"
  # actions/checkout 默认浅克隆，不含其他分支的引用；
  # 这里补拉远端 data 分支。远端尚无 data 分支时静默失败即可。
  git fetch --quiet origin "+refs/heads/data:refs/remotes/origin/data" 2>/dev/null || true

  mkdir -p "$dir"
  if git show-ref --verify --quiet "refs/heads/data"; then
    # 1) 本地已有 data 分支（如同一运行内复用）
    git worktree add "$dir" data
  elif git show-ref --verify --quiet "refs/remotes/origin/data"; then
    # 2) 远端有 data 分支：基于它建立本地跟踪分支
    git worktree add "$dir" -b data origin/data
  else
    # 3) 首次运行：detached 工作树 + 全新 orphan 分支，并清空原有内容
    git worktree add --detach "$dir"
    git -C "$dir" checkout --orphan data
    # orphan 分支继承了上一个分支的 index，需清空跟踪文件与未跟踪文件
    git -C "$dir" rm -rf --ignore-unmatch --quiet . >/dev/null 2>&1 || true
    git -C "$dir" clean -fdxq || true
  fi
  # 建立数据目录约定（数据库放在 state/ 下）
  mkdir -p "$dir/state"
}

# commit <worktree_dir> "<message>"
cmd_commit() {
  local dir="$1" message="$2"
  git -C "$dir" add -A
  # 没有任何变化时直接成功返回，避免空提交
  if [ -z "$(git -C "$dir" status --porcelain)" ]; then
    echo "no changes"
    return 0
  fi
  # 以 github-actions[bot] 身份提交
  git -C "$dir" \
    -c "user.name=$BOT_NAME" \
    -c "user.email=$BOT_EMAIL" \
    commit --quiet -m "$message"
  # 推送到远端 data 分支
  git -C "$dir" push --quiet origin "HEAD:data"
}

main() {
  [ "$#" -ge 2 ] || usage
  local cmd="$1" dir="$2"
  shift 2
  case "$cmd" in
    prepare)
      cmd_prepare "$dir"
      ;;
    commit)
      local msg="${1-}"
      [ -n "$msg" ] || usage
      cmd_commit "$dir" "$msg"
      ;;
    *)
      usage
      ;;
  esac
}

main "$@"
