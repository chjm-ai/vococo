"""持久源码写入的防误操作门槛；不是任意子进程的文件系统沙箱。"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
import stat

from ..core import business_repositories as repos, workspace_volume
from ..memory import agents, session_store

_SUFFIXES = frozenset((
    ".py .pyi .js .jsx .mjs .cjs .ts .tsx .css .scss .less .vue .svelte .astro .go .rs .java .kt .kts "
    ".swift .c .h .cc .cpp .hpp .cs .rb .php .sh .bash .zsh .ps1 .sql .ipynb .dart .lua .ex .exs .scala "
    ".r .pl .m .mm .gradle .proto .sol .tf .zig"
).split())
_MANIFESTS = frozenset((
    "package.json pyproject.toml cargo.toml go.mod pom.xml gemfile dockerfile makefile cmakelists.txt "
    "composer.json pubspec.yaml build.gradle requirements.txt tsconfig.json"
).split())
_GUIDANCE = ("持久代码先定仓再写：查找并指定关联主仓；多个候选先确认，确属新项目才在专用代码目录 git init。"
             "调用 prepare_repository(path=原仓绝对路径)，成功后在返回的工作树中修改。不要复制项目继续开发。")
_SHELL_WRITERS = re.compile(r">|\b(?:cp|mv|rsync|install|git|tee|touch|sed|patch|apply_patch)\b")
_INLINE_WRITES = re.compile(r"\b(?:write_text|write_bytes|writeFileSync|writeFile|copytree|copyfile)\s*\(|\bopen\([^\n)]{0,400},\s*['\"][wax]")
_SOURCE_LITERAL = re.compile(r"[\w./-]+\.[\w]+(?=['\"`])")


def _source(path: Path) -> bool:
    return path.suffix.lower() in _SUFFIXES or path.name.lower() in _MANIFESTS


def _git_root(target: Path) -> Path | None:
    return next((p for p in (target, *target.parents) if (p / '.git').exists()), None)


def _prepared(key: str, target: Path) -> bool:
    root = _git_root(target)
    if not key or root is None:
        return False
    owner = agents.agent_for_session(key)
    business = owner and owner['id'] != agents.GENERAL_ID and owner['execution_mode'] == 'workspace'
    if not business and session_store.get_worktree(key) == str(root):
        from .. import config
        from ..core import tasks, worktree

        task = tasks.task_for_session(key)
        source = config.resolve_execution_root(session_key=key, cwd=task.get('cwd') if task else None)
        slug = worktree._slug(key.split(':')[-1])
        if not source or not (root / '.git').is_file() or root.name not in (slug, slug + '-2'):
            return False
        git_dir = repos._git_path(root, '--git-dir')
        if (repos._git_path(root, '--git-common-dir') != repos._git_path(Path(source), '--git-common-dir')
                or (git_dir / 'gitdir').read_text().strip() != str(root / '.git')):
            return False
        repos.verify_checkout_branch(root, 'vococo/' + root.name)
        return True
    if owner:
        for binding in repos.copies_for_session(owner, key):
            if root == binding.checkout:
                repos._verify_copy(binding)
                return True
    return False


def _managed_checkout(target: Path) -> bool:
    if workspace_volume.repository_base(target) is not None:
        return True
    root = _git_root(target)
    return bool(root and (root / '.git').is_file() and root.parent.parent.name == 'worktrees'
                and root.parent.parent.parent.name == 'data')


def _wrong_checkout(target: Path) -> str:
    return f'目标不在本会话已核验的仓库副本内：{target}。不能用审批写旧副本或其他会话的副本。' + _GUIDANCE


def _literal(base: Path, value: str) -> Path:
    return (base / os.path.expanduser(value)).resolve()


def is_setup_denial(message: str) -> bool:
    return message.endswith(_GUIDANCE)


def is_prepared_write(key: str, raw: str, cwd: str | None) -> bool:
    try:
        return bool(raw and _prepared(key, _literal(Path(cwd or '/'), raw)))
    except repos.RepositoryBranchError:
        return False


def repository_for_location(raw: str, cwd: str) -> str | None:
    root = _git_root(_literal(Path(cwd), raw)) if raw else None
    return str(root) if root else None


def _project_dir(p: Path) -> bool:
    if not p.is_dir():
        return False
    if (p / '.git').exists() or any((p / name).is_dir() for name in ('src', 'app', 'lib', 'tests')):
        return True
    return any(_source(f) for f in p.iterdir() if f.is_file())


def _stages(command: str):
    # 与危险命令解析分开：这里需要区分读取参数与输出重定向。
    lexer = shlex.shlex(command, posix=True, punctuation_chars='|;&\n<>()')
    lexer.whitespace = ' \t\r'
    lexer.whitespace_split = True
    stage = []
    for token in lexer:
        if token and all(c in '|;&\n()' for c in token):
            if stage:
                yield stage
            stage = []
        else:
            stage.append(token)
    if stage:
        yield stage


def _operands(words: list[str]) -> list[str]:
    from .danger import _without_redirections

    return [w for w in _without_redirections(words[1:]) if not w.startswith('-')]


def _shell_targets(words: list[str], base: Path):
    for i, word in enumerate(words[:-1]):
        if word in ('>', '>>', '>|', '&>'):
            yield words[i + 1]
    name = os.path.basename(words[0])
    args = _operands(words)
    if name in ('tee', 'touch') or (name == 'sed' and any(w.startswith('-i') for w in words[1:])):
        yield from args
    if name in ('cp', 'mv', 'rsync', 'install') and len(args) >= 2:
        dest = _literal(base, args[-1])
        yield args[-1]
        if name == 'mv':
            yield from args[:-1]
        if dest.is_dir():
            yield from (str(dest / Path(src).name) for src in args[:-1])


def _native_publish_entry(target: Path, workspace: str | None) -> bool:
    if not workspace or not target.is_relative_to(root := Path(workspace).resolve()):
        return False
    parts = target.relative_to(root).parts
    return len(parts) > 1 and parts[0].startswith('publish-') and target.name == 'index.html'


def _git_checkout_reason(words: list[str], base: Path, key: str) -> str | None:
    """拦截在错误副本里执行的常见 Git 改写，不阻挡普通排查。"""
    rest = iter(words[1:])
    scopes = []
    plain = True
    command = next(rest, '')
    while command.startswith('-'):
        if command == '-C':
            base = _literal(base, next(rest, '') or '.')
        elif command in ('--git-dir', '--work-tree'):
            scopes.append(_literal(base, next(rest, '') or '.'))
        elif command.startswith(('--git-dir=', '--work-tree=')):
            scopes.append(_literal(base, command.split('=', 1)[1]))
        elif command == '-c':
            next(rest, '')
            plain = False
        command = next(rest, '')
    read = {'status', 'log', 'show', 'diff', 'rev-parse', 'ls-files', 'rev-list', 'merge-base'}
    if plain and command in read and not any(x.startswith(('--output', '--ext-diff')) for x in rest):
        return None
    for target in (base.resolve(), *scopes):
        if _managed_checkout(target) and not _prepared(key, target):
            return _wrong_checkout(target)
    return None


def _command_reason(words: list[str], base: Path, key: str, *, native_workspace: str | None = None) -> str | None:
    name = os.path.basename(words[0])
    args = _operands(words)
    if name == 'git' and (blocked := _git_checkout_reason(words, base, key)):
        return blocked
    if name == 'git' and 'clone' in args:
        operands = args[args.index('clone') + 1:]
        if any(_project_dir(_literal(base, w.removeprefix('file://'))) for w in operands):
            return '本地仓库不要 clone 出第二份。' + _GUIDANCE
        if operands and any(_literal(base, operands[-1]).is_relative_to(root) for root in workspace_volume.roots()):
            return '不要在会话临时目录克隆工程；首次引入上游请指定正式主仓路径。' + _GUIDANCE
    if name in ('cp', 'mv', 'rsync') and len(args) >= 2:
        for raw in args[:-1]:
            src = _literal(base, raw)
            if _project_dir(src) and ((src / '.git').exists() or not _prepared(key, _literal(base, args[-1]))):
                return '不能将工程目录作为普通文件夹复制或移出工作树。' + _GUIDANCE
    if (name == 'apply_patch' or (name == 'patch' and '--dry-run' not in words)
            or (name == 'git' and 'apply' in args and ('--check' not in words or '--apply' in words))):
        return '请通过工作树内的 Edit/Write 修改文件；终端补丁的实际写入路径无法逐项确认。'
    for raw in _shell_targets(words, base):
        target = _literal(base, raw)
        workspace_volume.check_use(target, key)
        if _managed_checkout(target):
            if not _prepared(key, target):
                return _wrong_checkout(target)
            continue
        app_html = target.suffix.lower() in ('.html', '.htm') and (
            _application_html(target, {}) or any('<script' in w.lower() for w in words))
        if (_source(Path(raw)) or _source(target) or app_html
                or (native_workspace and _git_root(target) is not None)) and not _prepared(key, target):
            if _native_publish_entry(target, native_workspace):
                return '发布打包失败：不要手动覆盖发布入口；请将待公开的单文件 HTML 作为 publish_website 的 entry_file。'
            return f'仓库写入门槛：{target}。' + _GUIDANCE
    return None


def _shell_reason(command: str, cwd: str | None, key: str, *, native_workspace: str | None = None) -> str | None:
    from .danger import _strip_inert_text, _unwrap_command

    if not (_SHELL_WRITERS.search(command) or _INLINE_WRITES.search(command)):
        return None
    command = _strip_inert_text(command)
    if (_INLINE_WRITES.search(command) and re.search(r'\b(?:python[\d.]*|node|ruby)\b', command)
            and ('copytree(' in command or any(_source(Path(m[0])) for m in _SOURCE_LITERAL.finditer(command)))):
        return '请用 Edit/Write 写入源码，避免内联脚本产生未登记的副本。' + _GUIDANCE
    base = Path(cwd or '/')
    try:
        for stage in _stages(command):
            words = _unwrap_command(stage) or stage
            if os.path.basename(words[0]) == 'cd' and len(words) >= 2:
                base = _literal(base, words[-1])
            elif blocked := _command_reason(words, base, key, native_workspace=native_workspace):
                return blocked
    except (repos.RepositoryBranchError, workspace_volume.VolumeError) as exc:
        return str(exc)
    except ValueError:
        # 无法解释的引号不能作为已核实写入目标；普通只读 heredoc 仍可运行。
        if any(_source(Path(x)) for x in re.findall(r'[\w./-]+', command)):
            return '无法确认终端源码写入位置，请改用文件工具。' + _GUIDANCE
    return None


def _application_html(target: Path, args: dict) -> bool:
    if target.suffix.lower() not in {'.html', '.htm'}:
        return False
    snippets = [args.get('content', ''), args.get('new_string', '')]
    snippets.extend(edit.get('new_string', '') for edit in args.get('edits', []))
    if target.is_file():
        with target.open('rb') as stream:
            existing = stream.read(262145)
        if len(existing) > 262144:
            return True  # 不在工具钩子内解析大文件。
        snippets.append(existing.decode('utf-8', errors='replace'))
    for attrs in re.findall(r'<script\b([^>]*)>', '\n'.join(snippets), re.I):
        if not re.search(r'''\btype\s*=\s*['"]?application/(?:ld\+)?json\b''', attrs, re.I):
            return True
    return target.name.lower() == 'index.html' and _project_dir(target.parent)


def _native_html_delivery(raw: str, target: Path, cwd: str | None, workspace: str) -> bool:
    from .. import config

    root = Path(workspace).resolve()
    handoff = config.AGENT_WORKSPACES_DIR.resolve() / 'agy-handoff'
    if root.parent != handoff or not root.name.startswith('session-'):
        return False
    if not Path(raw).is_absolute() and (not cwd or Path(cwd).resolve() != root):
        return False
    path = Path(cwd or '/') / raw
    deliveries = root / 'deliverables'
    if (path != target or not path.is_relative_to(deliveries) or path == deliveries
            or path.suffix.lower() not in ('.html', '.htm') or _git_root(path) is not None):
        return False
    # 只认直接路径和普通文件，防止利用已有链接把交付写入转到别处。
    try:
        info = path.lstat()
    except FileNotFoundError:
        return True
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def reason(tool: str, args: dict, cwd: str | None, key: str,
           *, native_workspace: str | None = None) -> str | None:
    if cwd:
        workspace_volume.check_use(Path(cwd), key)
    if tool == 'Bash':
        return _shell_reason(args.get('command') or '', cwd, key, native_workspace=native_workspace)
    raw = args.get('file_path') or args.get('notebook_path')
    if not raw:
        return None
    target = _literal(Path(cwd or '/'), raw)
    workspace_volume.check_use(target, key)
    if _managed_checkout(target):
        try:
            return None if _prepared(key, target) else _wrong_checkout(target)
        except repos.RepositoryBranchError as exc:
            return str(exc)
    native_file = bool(native_workspace and tool in ('Write', 'Edit'))
    if native_file and _native_html_delivery(raw, target, cwd, native_workspace):
        return None
    if not (_source(Path(raw)) or _source(target) or _application_html(target, args)
            or (native_file and _git_root(target) is not None)):
        return None
    try:
        if (not cwd and not Path(raw).is_absolute()) or not _prepared(key, target):
            return f'仓库写入门槛：{target} 不在本会话已准备的仓库内。' + _GUIDANCE
    except repos.RepositoryBranchError as exc:
        return str(exc)
    return None
