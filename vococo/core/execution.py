"""集中解析 Agent 的执行目录，成果目录与项目身份保持不变。"""
from __future__ import annotations

import os
import subprocess
from urllib.parse import urlsplit
from dataclasses import dataclass
from pathlib import Path

from .. import config
from . import business_repositories
from .business_repositories import RepositoryCopy, prepare_repositories


def execution_mode(workdir: str | None, explicit: str | None = None) -> str:
    """显式策略优先；iCloud 或非 Git 目录默认使用本地业务空间。"""
    if explicit in ("workspace", "project"):
        return explicit
    if not workdir:
        return "workspace"
    path = Path(workdir).expanduser().resolve()
    # 软链也按真实路径判断，避免对 iCloud 目录运行 Git。
    if "Mobile Documents" in path.parts or "com~apple~CloudDocs" in path.parts:
        return "workspace"
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"], cwd=path,
            capture_output=True, text=True, timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "workspace"
    return "project" if result.returncode == 0 and result.stdout.strip() == "true" else "workspace"


@dataclass(frozen=True)
class ExecutionPolicy:
    """业务执行目录及后续权限集成所需的可写目录，不代表已授予权限。"""

    agent_id: str
    workspace: Path
    output_dir: Path
    writable_roots: tuple[Path, ...]
    source_dir: Path | None = None
    repositories: tuple[RepositoryCopy, ...] = ()


def policy_for_session(
    session_key: str | None, cwd: str | None = None,
) -> ExecutionPolicy | None:
    """业务 Agent 返回策略并创建 workspace/tmp；开发 Agent、总助理返回 None。

    cwd 仅为调用方兼容参数，业务 Agent 不因显式或历史 cwd 改变身份与执行目录。
    成果目录及关联目录只登记，不创建、不写入。
    """
    if not session_key:
        return None
    from ..memory import agents

    agent = agents.agent_for_session(session_key)
    if not agent or agent["id"] == agents.GENERAL_ID or agent["execution_mode"] != "workspace":
        return None
    workspace = (config.AGENT_WORKSPACES_DIR / agent["id"]).expanduser().resolve()
    output_dir = Path(agent.get("output_dir") or agent["workdir"]).expanduser().resolve()
    roots = [workspace, output_dir, agents.home(agent["id"]).resolve()]
    available = agent.get("workdir_available")
    source_dir = Path(agent["workdir"])
    if available is True:
        roots.append(source_dir)  # 已核实是规范路径，不再跟随可能刚换入的符号链接。
    elif available is False:
        source_dir = None  # 保留隔离对话，以便主人重新绑定。
    else:
        source_dir = source_dir.expanduser().resolve()
    roots.extend(Path(link["path"]).resolve() for link in agent["links"])
    repositories = business_repositories.copies_for_session(agent, session_key)
    roots.extend(binding.checkout for binding in repositories)
    (workspace / "tmp").mkdir(parents=True, exist_ok=True)
    return ExecutionPolicy(agent["id"], workspace, output_dir, tuple(dict.fromkeys(roots)), source_dir, repositories)


def linked_file_roots(session_key: str | None) -> tuple[Path, ...]:
    """关联即授权读写和私有交付；Agent 配置目录不作为交付来源。"""
    if not session_key:
        return ()
    from ..memory import agents

    agent = agents.agent_for_session(session_key)
    if not agent:
        return ()
    return tuple(dict.fromkeys(
        Path(link["path"]).expanduser().resolve()
        for link in agent["links"]
    ))


def prompt_note(policy: ExecutionPolicy) -> str:
    """成果目录是显式目的地，不让相对路径草稿冒充已交付成果。"""
    return (
        "\n\n## 业务文件目录\n"
        f"运行目录：{policy.workspace}\n临时文件：{policy.workspace / 'tmp'}\n"
        f"正式成果目录：{policy.output_dir}\n原项目/技能资源目录：{policy.source_dir or policy.output_dir}\n"
        "原规则中的 scripts/ 等相对命令必须改用原资源目录的绝对路径，不要从运行目录猜测。"
        "报告、表格等正式成果默认写到正式成果目录，关联目录也可作为成果目的地。"
        "使用绝对路径，相对路径仅用于临时文件。标准权限可直接读写关联目录，写未关联目录需授权；"
        "完全访问可读写操作系统允许的目录，无需关联或重复审批。仍遵守禁用工具及安全保护。"
        "指定的成果目的地不可读写时明确报错，不得擅自换目录或把临时副本报告成已交付。"
        "启用 Agent 飞书绑定后只用 lark_document；普通文档用 fetch，多维表格 /base/ 或带 table/view 的 /wiki/ 链接"
        "用 operation=table、table_command=base.url-resolve、table_options={url:原链接}；然后 field-list、record-list 读表，"
        "已有记录用 base.record-batch-update 更新并读回。不要因 docs fetch 拒绝表格就认定整个工具不可用。"
        "参数不熟先用 table_capabilities；账号不明确时先问用户，不能用 Bash 换号或探测。"
        "只有未迁移的旧 Agent 才使用官方 lark-cli 的完整原生能力；先用 --help、schema 或 skills read 按需发现参数。"
        "本地帮助/schema/技能阅读免批；实例预授权仅适用于旧模式允许的原生命令。"
        "长篇纯 Markdown 写入用 lark_document 直接传正文；CLI 的 @文件正文、DocxXML 或拼接其他 shell 动作不在免批范围。"
        "未预授权则按当前档位审批。"
        "局部编辑先读目标块，优先原位修改，写后读回核验；不要用整篇覆盖替代局部编辑。"
        "所有 Agent 均可编写和修改代码、创建和修改 AI 或脚本定时任务，不按业务/开发身份限制能力。"
        "写入其他目录、推送、发布等操作仍遵循危险操作审批；定时任务通过内置工具设置。"
        "凭据写盘、钥匙串或 TLS 失败不等于授权过期，不要因此反复登录或关闭证书校验。"
    ) + business_repositories.prompt_note(policy.repositories)


def network_settings() -> dict:
    """复用已有本机 HTTP 代理；普通 TCP 仍经 SDK 的 SOCKS 代理。"""
    network = {"allowedDomains": ["*"]}
    proxy = next((os.environ[name] for name in
                  ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY")
                  if os.environ.get(name)), "")
    try:
        url = urlsplit(proxy)
        if (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1")
                and not url.username and not url.password):
            port = url.port if url.port is not None else 80
            if port > 0:
                network["httpProxyPort"] = port
    except ValueError:
        pass  # 无法复用时仍保留 SDK 默认代理，不放宽网络或文件边界。
    return network


def shell_env() -> dict[str, str]:
    """脚本内 subprocess 调用 ssh 时也使用 SDK 注入的代理参数。"""
    adapters = Path(__file__).parent / "sandbox_bin"
    return {"PATH": str(adapters) + os.pathsep + os.environ.get("PATH", os.defpath)}


def sandbox_settings(policy: ExecutionPolicy) -> dict:
    """业务 Agent 与开发 Agent 使用同一审批模型，不再强制启用文件/网络沙箱。

    显式关闭以覆盖旧会话或本机设置遗留的沙箱开关；危险操作仍由 hook 审批。
    """
    return {"enabled": False}
