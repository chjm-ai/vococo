#!/usr/bin/env zsh
# 从会话 worktree 合并到本地 main，不推送、不重启。
# 会话先整合刚获取的远端主干与未推送的本地主干，再把已通过测试的版本快进到原仓。
set -eu

fail() {
  print -u2 -r -- "❌ $*"
  exit 1
}

if [[ $# -ne 0 ]]; then
  fail '用法：zsh deploy/merge-main.sh；重启仍需单独通过 restart_self。'
fi

fetch_main() {
  GIT_TERMINAL_PROMPT=0 git -C "$WORKTREE" fetch --no-tags origin refs/heads/main:refs/remotes/origin/main >&2 \
    || fail '获取 origin/main 失败，不用旧缓存继续合并。'
  git -C "$WORKTREE" rev-parse --verify 'refs/remotes/origin/main^{commit}'
}

verify_checkout() {
  local directory="$1" branch="$2" label="$3" gitdir changes item
  [[ $(git -C "$directory" symbolic-ref -q HEAD) == "refs/heads/$branch" ]] \
    || fail "$label 不在预期分支 $branch。"
  gitdir=$(git -C "$directory" rev-parse --absolute-git-dir) || fail "无法读取 $label 的 Git 目录。"
  for item in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD BISECT_START rebase-merge rebase-apply sequencer; do
    [[ ! -e "$gitdir/$item" ]] || fail "$label 有未完成的 Git 操作。"
  done
  changes=$(git -C "$directory" status --porcelain --untracked-files=all --ignore-submodules=none) \
    || fail "无法读取 $label 状态。"
  if [[ -n "$changes" ]]; then
    print -u2 -r -- "$changes"
    fail "$label 工作区不干净，不覆盖已有改动。"
  fi
}

select_base() {
  if git -C "$WORKTREE" merge-base --is-ancestor "$LOCAL_MAIN" "$REMOTE_MAIN"; then
    print -r -- "$REMOTE_MAIN"
  elif git -C "$WORKTREE" merge-base --is-ancestor "$REMOTE_MAIN" "$LOCAL_MAIN"; then
    print -r -- "$LOCAL_MAIN"
  else
    fail '本地 main 和 origin/main 已分叉（或历史不足以比较），先处理再合并。'
  fi
}

WORKTREE=$(git rev-parse --show-toplevel) || fail '请在会话 worktree 中运行。'
COMMON=$(git rev-parse --path-format=absolute --git-common-dir) || fail '无法定位主仓库。'
MAIN=$(cd "$(dirname "$COMMON")" && pwd -P) || fail '无法访问主仓库。'
BRANCH=$(git branch --show-current) || fail '无法读取当前分支。'
[[ -n "$BRANCH" && "$BRANCH" != main && -f "$WORKTREE/.git" && "$WORKTREE" != "$MAIN" ]] \
  || fail '请从独立会话 worktree 运行，不在主仓或游离 HEAD 上合并。'

verify_checkout "$WORKTREE" "$BRANCH" '会话副本'
verify_checkout "$MAIN" main '原仓'
LOCAL_MAIN=$(git -C "$MAIN" rev-parse HEAD)
REMOTE_MAIN=$(fetch_main) || exit 1
BASE=$(select_base) || exit 1

if ! git -C "$WORKTREE" merge-base --is-ancestor "$BASE" HEAD; then
  print -r -- '会话分支基线落后，先在会话副本整合，不动原仓。'
  if ! git -C "$WORKTREE" -c "branch.$BRANCH.mergeOptions=" -c submodule.recurse=false \
      merge --no-edit --no-squash --no-autostash --no-overwrite-ignore -- "$BASE"; then
    fail '会话副本整合失败；如有冲突，请只在会话副本处理，原仓未更新。'
  fi
fi
verify_checkout "$WORKTREE" "$BRANCH" '会话副本'
CANDIDATE=$(git -C "$WORKTREE" rev-parse HEAD)
git -C "$WORKTREE" merge-base --is-ancestor "$BASE" "$CANDIDATE" || fail '候选未包含选定主干。'
if [[ "$CANDIDATE" == "$LOCAL_MAIN" ]]; then
  print -r -- '本地 main 已包含本次内容，无需合并。'
  exit 0
fi

(cd "$WORKTREE" && uv run --locked --extra dev pytest -q tests/test_merge_main.py \
  tests/test_session_git_status.py tests/test_business_repositories.py tests/test_development_cleanup.py) \
  || fail '候选 Git 回归测试失败，原仓未更新。'
LATEST=$(fetch_main) || exit 1
[[ "$LATEST" == "$REMOTE_MAIN" ]] || fail '测试期间远端主干变化，请重跑合并检查。'
verify_checkout "$WORKTREE" "$BRANCH" '会话副本'
[[ $(git -C "$WORKTREE" rev-parse HEAD) == "$CANDIDATE" ]] || fail '测试后会话提交变化，请重新验证。'
verify_checkout "$MAIN" main '原仓'
[[ $(git -C "$MAIN" rev-parse HEAD) == "$LOCAL_MAIN" ]] || fail '测试期间本地 main 变化，请重跑合并检查。'

python3 "${0:A:h}/fast-forward-main.py" "$MAIN" "$LOCAL_MAIN" "$CANDIDATE" \
  || fail '原仓快进被拒绝，未做强制处理。'
[[ $(git -C "$MAIN" symbolic-ref -q HEAD) == refs/heads/main \
  && $(git -C "$MAIN" rev-parse HEAD) == "$CANDIDATE" ]] || fail '未能核实本地 main 的合并结果。'
print -r -- "✅ 本地 main 已快进至 $CANDIDATE，未推送、未重启。"
