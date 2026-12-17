#!/usr/bin/env python3
"""锁住原仓索引，仅快进已验证的 main。"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


def git(root, *args, env=None):
    return subprocess.check_output(["git", "-C", root, *args], text=True, env=env).strip()


def verify_original(root, expected, env):
    if git(root, "symbolic-ref", "-q", "HEAD", env=env) != "refs/heads/main":
        raise ValueError("原仓没有检出 main")
    if git(root, "rev-parse", "--verify", "HEAD", env=env) != expected:
        raise ValueError("原仓 main 提交变化，请重新验证")
    if git(root, "-c", "core.fsmonitor=false", "status", "--porcelain", "--untracked-files=all",
           "--ignore-submodules=none", env=env):
        raise ValueError("原仓工作区不干净")
    gitdir = Path(git(root, "rev-parse", "--absolute-git-dir", env=env))
    if any((gitdir / name).exists() for name in (
        "MERGE_HEAD", "REVERT_HEAD", "CHERRY_PICK_HEAD", "BISECT_START", "rebase-merge", "rebase-apply", "sequencer"
    )):
        raise ValueError("原仓有未完成的 Git 操作")


def merge_with_alternate_index(root, candidate, index, destination, env):
    # 普通 Git checkout/switch 需要原索引锁；我们的 merge 用独立索引，不能借用该锁。
    fd, name = tempfile.mkstemp(prefix="vococo-merge-index-", dir=index.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        shutil.copyfile(index, temporary)
        alternate = {**env, "GIT_INDEX_FILE": str(temporary)}
        subprocess.run(["git", "-C", root, "-c", "branch.main.mergeOptions=", "-c", "submodule.recurse=false",
                        "merge", "--ff-only", "--no-squash", "--no-autostash", "--no-overwrite-ignore", "--", candidate],
                       check=True, env=alternate)
        verify_original(root, candidate, alternate)
        with temporary.open("rb") as stream:
            shutil.copyfileobj(stream, destination)
        destination.flush()
        os.fsync(destination.fileno())
    finally:
        temporary.unlink(missing_ok=True)


def fast_forward(root, expected, candidate):
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
    if any(name in env for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")):
        raise ValueError("不在自定义 Git 目录或索引下更新原仓")
    git(root, "merge-base", "--is-ancestor", expected, candidate, env=env)
    index = Path(git(root, "rev-parse", "--path-format=absolute", "--git-path", "index", env=env))
    lock = index.with_name("index.lock")
    # 按 Git 的原生协议排他创建，发现别的 Git 操作持锁就退出，不动它的锁。
    destination = lock.open("xb")
    try:
        with destination:
            verify_original(root, expected, env)
            merge_with_alternate_index(root, candidate, index, destination, env)
        lock.replace(index)
    except BaseException:
        lock.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    try:
        root, expected, candidate = sys.argv[1:]
        if not all(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision) for revision in (expected, candidate)):
            raise ValueError("需提供完整提交号")
        fast_forward(root, expected, candidate)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"原仓快进失败：{exc}", file=sys.stderr)
        sys.exit(1)
