"""本机 CLI 交接：准备可检查的上下文和技能快照，不读取会话正文或执行 agy。"""

import json
import os
import re
import secrets
import stat
import sys
import tomllib
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import NamedTuple

_MAX_FILE = 128 * 1024


def _small_text(path: Path):
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open('rb') as file:
            data = file.read(_MAX_FILE + 1)
    except OSError:
        return None
    if len(data) > _MAX_FILE or b'\0' in data:
        return None
    return data.decode('utf-8', errors='replace')


_SKILL_SUFFIXES = {'.md', '.txt', '.py', '.sh', '.zsh', '.js', '.mjs', '.ts', '.html', '.css', '.svg',
                   '.json', '.toml'}
_SKILL_SKIP_DIRS = {'.git', '.venv', '.cache', '.pytest_cache', '__pycache__', 'node_modules', 'private',
                    'output', 'outputs', 'dist', 'build'}
# 该 Skill 的安装目录同时存放未纳入公开模板的私有资产（见其 SKILL.md）。
_PRIVATE_SKILL_RESOURCES = {'webppt-maker': ['data/templates']}
_SKILL_SKIP_FILES = {'.git', '.gitignore', '.gitattributes', '.DS_Store'}
_SKILL_METADATA = {'uv.lock', 'poetry.lock', 'LICENSE', 'COPYING', 'NOTICE'}
_IMAGE_HEADERS = {'.png': b'\x89PNG\r\n\x1a\n', '.jpg': b'\xff\xd8\xff', '.jpeg': b'\xff\xd8\xff'}
_MAX_SKILL_FILE = 2 * 1024 * 1024
_MAX_SKILL_BYTES = 8 * 1024 * 1024
_MAX_SKILL_FILES = 512
_MAX_SKILL_TOTAL = 32 * 1024 * 1024
_SKILL_NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,63}')
_SKILL_SECRET_VALUE = re.compile(
    rb'-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-[A-Za-z0-9_\-]{16,}|AIza[A-Za-z0-9_\-]{30,}|'
    rb'gh[pousr]_[A-Za-z0-9]{20,})|\b(?:api[_-]?key|password|access[_-]?token|client[_-]?secret)\b["\']?\s*[:=]\s*'
    rb'["\'][A-Za-z0-9_+./=-]{12,}["\']|\bhttps?://[^\s/:@]+:[^\s/@]+@|'
    rb'\bauthorization["\']?\s*[:=]\s*["\']?(?:basic|bearer)\s+\S{8,}', re.I,
)
_SKILL_SECRET_NAME = re.compile(r'credential|password|secrets?|(?:^|[-_])token(?:[-_.]|$)|private[-_]?key', re.I)
# 模板的设计 tokens 是普通数据；只拒绝凭据字段。
_SECRET_CONFIG_KEYS = {
    'token', 'apikey', 'xapikey', 'secret', 'authorization', 'password', 'passwd', 'privatekey',
    'clientsecret', 'accesstoken', 'refreshtoken', 'idtoken', 'oauthtoken', 'credential', 'credentials', 'secretkey',
}
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class _SkillUnavailable(ValueError):
    pass


class _SkillFile(NamedTuple):
    content: bytes
    executable: bool


def _check_skill_name(name: str) -> None:
    if name.startswith('.') or _SKILL_SECRET_NAME.search(name) or not name.isprintable():
        raise _SkillUnavailable('含不允许交接的隐藏、私有配置或凭据文件')


def _read_skill_file(fd: int, name: str, relative: str) -> _SkillFile:
    _check_skill_name(name)
    suffix = Path(name).suffix.lower()
    header = _IMAGE_HEADERS.get(suffix)
    if not header and suffix not in _SKILL_SUFFIXES and name not in _SKILL_METADATA:
        raise _SkillUnavailable(f'不支持的文件类型：{relative}')
    try:
        raw = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(raw, 'rb') as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise _SkillUnavailable(f'不是可交接的普通文件：{relative}')
            data = file.read(((_MAX_FILE if relative == 'SKILL.md' else _MAX_SKILL_FILE)) + 1)
    except OSError:
        raise _SkillUnavailable(f'文件不可读或为链接：{relative}') from None
    if len(data) > (_MAX_FILE if relative == 'SKILL.md' else _MAX_SKILL_FILE):
        raise _SkillUnavailable(f'文件超过大小限制：{relative}')
    if _SKILL_SECRET_VALUE.search(data):
        raise _SkillUnavailable('检测到疑似凭据，未交接该 Skill')
    if header:
        if not data.startswith(header):
            raise _SkillUnavailable(f'图片类型不匹配：{relative}')
    else:
        _validate_skill_text(data, name, suffix, relative)
    return _SkillFile(data, bool(info.st_mode & stat.S_IXUSR))


def _contains_config_credentials(value) -> bool:
    if isinstance(value, dict):
        return any((child and re.sub(r'[\W_]+', '', key.casefold()) in _SECRET_CONFIG_KEYS)
                   or _contains_config_credentials(child) for key, child in value.items())
    if isinstance(value, list):
        return any(_contains_config_credentials(item) for item in value)
    return False


def _validate_skill_text(data: bytes, name: str, suffix: str, relative: str) -> None:
    metadata = None
    try:
        if b'\0' in data:
            raise ValueError
        text = data.decode('utf-8')
        if suffix == '.json':
            metadata = json.loads(text)
        elif suffix == '.toml' or name in {'uv.lock', 'poetry.lock'}:
            metadata = tomllib.loads(text)
        has_credentials = _contains_config_credentials(metadata)
    except (ValueError, RecursionError):
        raise _SkillUnavailable(f'文本或配置文件格式无效：{relative}') from None
    if has_credentials:
        raise _SkillUnavailable('检测到配置含凭据字段，未交接该 Skill')


def _skill_walk_error(error):
    raise error


def _portable_skill(folder: Path) -> dict[str, _SkillFile]:
    if folder.is_symlink() or not folder.is_dir():
        raise _SkillUnavailable('找不到 Skill 目录，或目录为链接')
    docs, total = {}, 0
    private = set(_PRIVATE_SKILL_RESOURCES.get(folder.name, ()))
    for root, dirs, files, fd in os.fwalk(folder, onerror=_skill_walk_error, follow_symlinks=False):
        relative = Path(root).relative_to(folder)
        # 安装目录里也可能混有私有模板、生成的作品和依赖缓存；这些不是 Skill 代码包。
        dirs[:] = sorted(name for name in dirs if name not in _SKILL_SKIP_DIRS
                         and (relative / name).as_posix() not in private)
        for name in dirs:
            _check_skill_name(name)
            if stat.S_ISLNK(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                raise _SkillUnavailable('目录含链接，未交接该 Skill')
        for name in sorted(set(files) - _SKILL_SKIP_FILES):
            path = (relative / name).as_posix()
            item = _read_skill_file(fd, name, path)
            total += len(item.content)
            if total > _MAX_SKILL_BYTES or len(docs) >= _MAX_SKILL_FILES:
                raise _SkillUnavailable('技能包超过体积或文件数限制')
            docs[path] = item
    if 'SKILL.md' not in docs or not docs['SKILL.md'].content.strip():
        raise _SkillUnavailable('缺少有效的 SKILL.md')
    return docs


def _portable_skills(names):
    from . import settings_store

    root = settings_store._SKILLS_DIR.resolve()
    docs, shared, unavailable, remaining = {}, [], {}, _MAX_SKILL_TOTAL
    for name in sorted({value for value in names if isinstance(value, str)}):
        if not _SKILL_NAME.fullmatch(name):
            unavailable[name] = '技能目录名不符合 AGY 交接格式'
            continue
        try:
            files = _portable_skill(root / name)
            size = sum(len(item.content) for item in files.values())
            if size > remaining:
                raise _SkillUnavailable('本轮技能快照总量超过限制')
        except _SkillUnavailable as exc:
            unavailable[name] = str(exc)
            continue
        except (OSError, RecursionError):
            unavailable[name] = '技能目录无法完整读取'
            continue
        remaining -= size
        docs.update({f'.agents/skills/{name}/{path}': item for path, item in files.items()})
        shared.append(name)
    return docs, shared, unavailable


def _skill_description(text: str) -> str:
    # 只取 SKILL.md frontmatter/首段的简短说明，不把技能正文塞进常驻上下文。
    front = re.match(r'---\s*\n(.*?)\n---', text, re.S)
    if front:
        found = re.search(r'(?m)^description\s*:\s*(.+?)\s*$', front.group(1))
        if found:
            return found.group(1).strip('"\'')[:200]
    body = re.sub(r'(?m)^---\s*$', '', text)
    for line in body.splitlines():
        line = line.strip().lstrip('#').strip()
        if line:
            return line[:200]
    return ''


def _owned_memory_dir(brain: Path, path: Path) -> Path | None:
    relative = path.absolute().relative_to(brain.absolute()) if path.absolute().is_relative_to(brain.absolute()) else None
    if relative is None or not relative.parts or relative.parts[0] != 'memory' or '..' in relative.parts:
        return None
    # AI_BRAIN 本身可以是 iCloud 软链；其下不允许再跳到另一个 Agent 的目录。
    current = brain.resolve()
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            return None
    return current


def _memory_docs(runtime):
    from .. import config
    from ..core.prompt import filter_memory_sections

    docs = {}
    sections = runtime.get('memory_sections')
    # 总助理没有分区；不将整份全局画像/记忆默认交给另一家服务。
    if sections is None:
        from ..memory.agents import default_memory_sections

        sections = default_memory_sections()
    if sections and (index := _small_text(config.AI_BRAIN_DIR / 'MEMORY.md')):
        scoped = filter_memory_sections(index, sections).split('\n\n(以下分节', 1)[0]
        if (first := re.search(r'(?m)^## ', scoped)):
            docs['context/MEMORY.md'] = scoped[first.start():][:12000]
    if (own := runtime.get('memory_dir')):
        path = _owned_memory_dir(config.AI_BRAIN_DIR, Path(own))
        if path and (text := _small_text(path / 'INDEX.md')):
            docs['context/AGENT-MEMORY.md'] = text[:12000]
    return docs


def _context(key, draft_owner=None, scoped_skills=None):
    from .. import config
    from ..memory import agents, session_store
    from . import settings_store

    # 准备目录与正常发送可能同时发生；已有持久归属优先于草稿参数。
    if draft_owner is not None and session_store.session_binding(key):
        draft_owner = None
    owner = draft_owner or agents.agent_for_session(key) or agents.get(agents.GENERAL_ID)
    agent_id = owner['id']
    if not re.fullmatch(r'general|[a-f0-9]{6,32}', agent_id):
        raise ValueError('无效的 Agent ID')
    source = Path(owner['workdir'] or config.ROOT_DIR).resolve(strict=True)
    runtime = agents.runtime_for_agent(owner) if draft_owner is not None else agents.runtime_for_session(key)
    skill_names = runtime['skills']
    if skill_names is None:
        skill_names = settings_store.effective_skills(str(source), is_explicit_project=bool(owner['workdir']))
    if not isinstance(skill_names, list):
        skill_names = [item['name'] for item in settings_store.list_skills() if item['enabled']]
    if scoped_skills is not None:
        skill_names = [name for name in skill_names if name in scoped_skills]
        mcp_names = []  # 原生受控续接暂不装载外部 MCP。
    else:
        requested = set(runtime['mcp'] or ()) | set(session_store.get_external_mcp_names(key))
        mcp_names = sorted(settings_store.effective_external_mcp(requested))
    docs, shared, unavailable = _portable_skills(skill_names)
    memory = _memory_docs(runtime)
    docs.update(memory)
    meta = dict(global_agent_id=agents.GENERAL_ID, agent_id=agent_id, source_project=str(source),
                native_skills=shared, unmapped_skills=sorted(unavailable), unmapped_skill_reasons=unavailable,
                excluded_skill_resources={name: _PRIVATE_SKILL_RESOURCES[name] for name in shared
                                          if name in _PRIVATE_SKILL_RESOURCES},
                unmapped_vococo_mcp=mcp_names, memory_files=sorted(memory))
    return owner, source, docs, meta


def _read_scope(source, agent_id):
    from .. import config
    from ..memory import agents

    docs = {}
    # 独立安装的总助理不应把宿主仓库的开发、发布指令当成用户项目规则。
    if not (config.WEB_NATIVE_DEFAULT and agent_id == agents.GENERAL_ID and source == config.ROOT_DIR):
        project_rule = _small_text(source / 'AGENTS.md') or _small_text(source / 'CLAUDE.md')
        if project_rule:
            docs['context/PROJECT-RULES.md'] = project_rule
        readme = _small_text(source / 'README.md')
        if readme:
            docs['context/README.md'] = readme
    for aid, label in ((agents.GENERAL_ID, 'GLOBAL-AGENT'), (agent_id, 'AGENT')):
        if aid == agents.GENERAL_ID and label == 'AGENT':
            continue
        home = agents.home(aid)
        if not home.is_symlink() and (doc := _small_text(home / 'AGENT.md')):
            docs[f'context/{label}.md'] = doc
    return docs


_CONTEXT_TOOLS = ('read_agent_context', 'read_agent_memory', 'read_context_file',
                  'list_skills', 'read_skill')
_CONTEXT_FILES = ('agent-context.json', 'MEMORY.md', 'AGENT-MEMORY.md',
                  'PROJECT-RULES.md', 'README.md', 'AGENT.md', 'GLOBAL-AGENT.md')


def _cli_settings(server_name):
    settings = {'allowNonWorkspaceAccess': False}
    path = Path.home() / '.gemini/antigravity-cli/settings.json'
    try:
        if os.path.lexists(path):
            existing = json.loads(_small_text(path) or 'null')
            if not isinstance(existing, dict) or existing.get('permissions'):
                return settings  # 不因会话覆盖而抹掉用户自己配置的拒绝或询问规则
    except (OSError, ValueError):
        return settings
    settings['permissions'] = {'allow': [f'mcp({server_name}/{tool})' for tool in _CONTEXT_TOOLS]}
    return settings


def prepare(key: str, *, draft_owner: dict | None = None, scoped_skills=None):
    from .. import config

    root = config.AGENT_WORKSPACES_DIR.resolve() / 'agy-handoff'
    if (root.is_symlink() or root.is_relative_to(config.ROOT_DIR.resolve())
            or any(os.path.lexists(path / '.git') for path in (root, *root.parents))):
        raise ValueError('交接目录必须独立于项目和 Git 仓库')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_mode & 0o077 or root.stat().st_uid != os.getuid():
        raise ValueError('交接目录权限必须仅属于当前用户')
    workspace = Path(mkdtemp(prefix='session-', dir=root))
    try:
        options = {"scoped_skills": scoped_skills} if scoped_skills is not None else {}
        meta = prepare_into(workspace, key, draft_owner=draft_owner, **options)
    except Exception:
        # 准备失败时不留下空快照目录；只删刚创建且仍为空的那一层。
        with suppress(OSError):
            workspace.rmdir()
        raise
    return {'workspace': str(workspace), **meta}


def _replace_skills(agents_fd: int, stage_fd: int) -> None:
    had_previous = False
    with suppress(FileNotFoundError):
        previous = os.stat('skills', dir_fd=agents_fd, follow_symlinks=False)
        if not stat.S_ISDIR(previous.st_mode):
            raise ValueError('技能快照目录不可用')
        os.rename('skills', 'previous', src_dir_fd=agents_fd, dst_dir_fd=stage_fd)
        had_previous = True
    try:
        os.rename('next', 'skills', src_dir_fd=stage_fd, dst_dir_fd=agents_fd)
    except OSError:
        if had_previous:
            os.rename('previous', 'skills', src_dir_fd=stage_fd, dst_dir_fd=agents_fd)
        raise


def _write_skills(workspace: Path, files: dict[str, _SkillFile]):
    folder = workspace / '.agents'
    folder.mkdir(mode=0o700, exist_ok=True)
    agents_fd = os.open(folder, _DIR_FLAGS)
    try:
        # 只替换受管技能目录；旧轮留下的多余文件或链接不能进入新一轮。
        with TemporaryDirectory(prefix='.skills-', dir=folder) as temp:
            next_root = Path(temp) / 'next'
            next_root.mkdir(mode=0o700)
            for relative, item in files.items():
                target = next_root / relative
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with target.open('xb') as handle:
                    os.fchmod(handle.fileno(), 0o700 if item.executable else 0o600)
                    handle.write(item.content)
            stage_fd = os.open(Path(temp).name, _DIR_FLAGS, dir_fd=agents_fd)
            try:
                _replace_skills(agents_fd, stage_fd)
            finally:
                os.close(stage_fd)
    finally:
        os.close(agents_fd)


def prepare_into(workspace: Path, key: str, *, draft_owner: dict | None = None, scoped_skills=None):
    """把当前 Agent 的规则、技能、记忆索引和只读 MCP 写进既有工作区。

    网页 ACP 会话每轮都调用它，让技能/记忆索引跟随 vococo 最新配置；
    只写 vococo 自己的交接目录，不读会话正文、不改原项目。"""
    scope = {"scoped_skills": scoped_skills} if scoped_skills is not None else {}
    owner, source, docs, meta = _context(key, draft_owner, **scope)
    workspace = Path(workspace)
    if (workspace.is_symlink() or not workspace.is_dir()
            or workspace.resolve().is_relative_to(Path(source).resolve())
            or any(os.path.lexists(path / '.git') for path in (workspace, *workspace.parents))):
        raise ValueError('交接目录不可用')
    server_name = f"vococo-context-{workspace.name.split('-', 1)[-1]}"
    meta['local_mcp'] = [server_name]
    skill_prefix = '.agents/skills/'
    meta['skills'] = [
        {'name': name, 'description': _skill_description(docs[f'{skill_prefix}{name}/SKILL.md'].content.decode('utf-8'))}
        for name in meta['native_skills']
    ]
    docs.update(_read_scope(source, owner['id']))
    skill_names = '、'.join(item['name'] for item in meta['skills']) or '无'
    docs['AGENTS.md'] = (
        '# vococo 本机交接\n\n'
        f"总助理 ID：`{meta['global_agent_id']}`；当前 Agent ID：`{meta['agent_id']}`。\n"
        '开始任务前用下面的只读 MCP 读取 `agent-context.json`；需要时再读 '
        '`PROJECT-RULES.md`、`AGENT.md`、`GLOBAL-AGENT.md`。\n'
        f'可用 Skill：{skill_names}。任务匹配某个 Skill 时，先调用只读 MCP `{server_name}` 的 '
        '`read_skill` 读取正文再遵循；所需参考、脚本和素材按原相对路径在 `.agents/skills/<名称>/`。'
        '在技能目录读取或调用脚本，作品和输出留在该目录之外。Skill 文件每轮可能更新，不要沿用历史正文。'
        '缺文件或运行依赖就明确说明缺项，不要改用手写结果假装按 Skill 完成。'
        '未交接的技能与原因见 `unmapped_skill_reasons`，未交接的私有资源路径见 `excluded_skill_resources`'
        '（都在 `agent-context.json`）。若所需模板在私有目录，先说明权限缺口，不当成已交接。\n'
        f'项目规则、Agent 职责和项目说明通过只读 MCP `{server_name}` 的 `read_context_file` 读取'
        '（PROJECT-RULES.md / AGENT.md / GLOBAL-AGENT.md / README.md），不要假设自己已经读过。'
        f'涉及历史决策、习惯或经验时，先调用 `read_agent_memory`；'
        f'技能清单可用 `list_skills` 查询，Agent 身份与能力清单可用 `read_agent_context`。'
        '工具不可用就按清单读取本地记忆索引，不去原笔记库。\n'
        '这里仅有交接快照，不含原会话、完整仓库或凭据；文件、命令和联网权限以'
        '当前会话设置为准。不把未迁移的 vococo MCP 当成可用；'
        '对外或破坏性操作先简要说明再执行。\n'
    )
    docs['context/agent-context.json'] = json.dumps(meta, ensure_ascii=False, indent=2)
    docs['context/cli-settings.json'] = json.dumps(_cli_settings(server_name))
    docs['.agents/mcp_config.json'] = json.dumps({'mcpServers': {server_name: {
        'command': sys.executable, 'args': [str(Path(__file__).resolve()), '--serve', str(workspace)],
    }}})
    skills = {key.removeprefix(skill_prefix): docs.pop(key) for key in list(docs) if key.startswith(skill_prefix)}
    _write_skills(workspace, skills)
    _write_context(workspace, docs)
    return meta


def _write_context(workspace: Path, docs: dict[str, str]) -> None:
    from contextlib import ExitStack

    with ExitStack() as cleanup:
        root = os.open(workspace, _DIR_FLAGS)
        cleanup.callback(os.close, root)
        dirs = {'.': root}
        for name in ('context', '.agents'):
            with suppress(FileExistsError):
                os.mkdir(name, mode=0o700, dir_fd=root)
            dirs[name] = os.open(name, _DIR_FLAGS, dir_fd=root)
            cleanup.callback(os.close, dirs[name])
        # 旧记忆/规则不得在刷新后继续被只读 MCP 读到。
        for name in _CONTEXT_FILES:
            if f'context/{name}' not in docs:
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=dirs['context'])
        for relative, text in docs.items():
            path = Path(relative)
            _replace_context_file(dirs[str(path.parent)], text.encode('utf-8'), path.name)


def record_external_mcp(workspace: Path, meta: dict, discovery: dict[str, str]) -> dict[str, str]:
    """网页 ACP 启动前按实际发现刷新快照，不跟随可写工作区里的软链。"""
    names = sorted(name for name in discovery if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name))[:128]
    reported = {name: discovery[name] for name in names}
    snapshot = {**meta, 'requested_external_mcp': names,
                'mounted_external_mcp': [name for name in names if reported[name] == 'mounted'],
                'unmapped_vococo_mcp': [name for name in names if reported[name] != 'mounted'],
                'external_mcp_status': reported}
    payload = json.dumps(snapshot, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(payload) > _MAX_FILE:
        raise ValueError('交接上下文超出大小限制')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root = os.open(workspace, flags)
    try:
        folder = os.open('context', flags, dir_fd=root)
        try:
            _replace_context_file(folder, payload)
        finally:
            os.close(folder)
    finally:
        os.close(root)
    return reported


def _replace_context_file(folder: int, payload: bytes, name: str = 'agent-context.json') -> None:
    temporary = f'.handoff-{secrets.token_hex(12)}'
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(payload)
        os.replace(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=folder)


def _skill_files(workspace: Path):
    root = workspace / '.agents/skills'
    if root.is_symlink() or not root.is_dir():
        return {}
    found = {}
    for folder in root.iterdir():
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        text = _small_text(folder / 'SKILL.md')
        if text is not None:
            found[folder.name] = text
    return found


def _serve(workspace: Path):
    from mcp.server.mcpserver import MCPServer

    path = workspace / 'context/agent-context.json'
    payload = _small_text(path)
    if payload is None:
        raise ValueError('缺少交接快照')
    memory = {name: text for name in ('MEMORY.md', 'AGENT-MEMORY.md')
              if (text := _small_text(path.parent / name))}
    try:
        meta = json.loads(payload)
        allowed = set(meta.get('native_skills') or ())
        unavailable = meta.get('unmapped_skill_reasons') or {}
    except (ValueError, AttributeError, TypeError):
        allowed, unavailable = set(), {}
    # 工作区会按轮刷新；技能从 Agent 名单移除后，旧目录不再对外暴露（不删除文件）。
    skills = {name: text for name, text in _skill_files(workspace).items() if name in allowed}
    server = MCPServer('vococo-context')

    @server.tool()
    def read_agent_context() -> str:
        """读取本次交接的 Agent ID 和能力清单，无需路径，无写权限。"""
        return payload

    @server.tool()
    def read_agent_memory() -> dict[str, str]:
        """只读: 返回本次可用的全局分区与 Agent 记忆索引；不读原笔记库。"""
        return memory

    @server.tool()
    def read_context_file(name: str) -> str:
        """只读: 读取本次交接的项目规则/Agent 职责/说明文件（固定名单，不支持任意路径）。"""
        if not isinstance(name, str) or name not in _CONTEXT_FILES:
            raise ValueError('未找到该交接文件')
        text = _small_text(path.parent / name)
        if text is None:
            raise ValueError('未找到该交接文件')
        return text

    @server.tool()
    def list_skills() -> list[dict[str, str]]:
        """只读: 列出本次交接可用的 Skill 名称与说明。"""
        return [{'name': name, 'description': _skill_description(text)} for name, text in skills.items()]

    @server.tool()
    def read_skill(name: str) -> str:
        """只读: 读取技能原始 SKILL.md；其相对资源在工作区 .agents/skills/<名称>/。"""
        if not isinstance(name, str) or not _SKILL_NAME.fullmatch(name):
            raise ValueError('未找到该 Skill')
        if name not in skills:
            reason = unavailable.get(name) if isinstance(unavailable, dict) else None
            raise ValueError(f'该 Skill 未交接：{reason}' if reason else '未找到该 Skill')
        return skills[name]

    server.run(transport='stdio')


if __name__ == '__main__' and len(sys.argv) == 3 and sys.argv[1] == '--serve':
    _serve(Path(sys.argv[2]))
