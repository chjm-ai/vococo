"""Web 端运行时设置：技能白名单 / MCP 开关(内置 + 外部) / 模型&供应商 的持久化与生效计算。

落一个 JSON(data/web_settings.json)当"运行时覆盖层"。agent 每轮构建 options
时读它来决定挂哪些 skill、挂哪些 MCP —— 所以在网页改完设置【下一轮就生效，
不用重启进程】。文件不存在 = 全走 config 默认(和没这套东西时行为一致)。

设计要点:
- skills 有 default / custom 两态。default 完全跟随 config.SKILLS(通常是 None=全量),
  不改今天的 token 行为;用户在设置页第一次动某个 skill 才"固化"成显式白名单(custom),
  之后就按白名单挂。这样"不碰就零副作用,碰了才显式接管"。
- 隐藏(hidden)只影响设置列表折叠,与是否加载无关。
- MCP:内置 vococo 一个总开关;外部 server 存 stdio/sse/http 配置 + enabled 位,
  开启的那些直接并进 ClaudeAgentOptions.mcp_servers(SDK 0.2.110 原生支持外部 server)。
- 模型/供应商:web_extra_models 是新模型档位还没进代码前的手动补录(id+label,
  可选 group/provider 指向已有第三方服务商;没指向时按官方订阅走)。id 是键、重复 id
  直接覆盖 label=编辑;web_providers 是第三方端点(base_url+api_key+model),直接落
  data/web_settings.json。
  避免两边互相覆写。disabled_models 是模型选择面板的隐藏名单，内置档位和
  第三方服务商模型都能隐藏、也都能恢复。providers.py 每次都现读现并，
  同样【改完下一轮就生效】。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path

from .. import config

_PATH: Path = config.DATA_DIR / "web_settings.json"
_SKILLS_DIR: Path = Path.home() / ".claude" / "skills"
_LOCK = threading.Lock()  # 网页多请求可能并发读改写,加锁保证 JSON 不被写花

_DEFAULTS: dict = {
    "skills_mode": "default",   # default=跟随 config.SKILLS;custom=用下面的白名单
    "skills_enabled": [],       # custom 态生效的显式白名单
    "skills_hidden": [],        # 仅设置列表折叠用
    "skill_profiles": {},       # profile 名 -> skill 白名单，如 {"coding": ["skill-a"]}
    "vococo_mcp_enabled": True,
    "external_mcp": {},         # name -> {type,command,args,env,url,headers,enabled}
    "web_default_model": "",    # web 端上次选定的模型;新会话没显式选就用它(空=回落 config.MODEL)
    "web_effort": "",           # 旧版全局思考深度,作为 web_efforts 未设时的兼容回落
    "web_service_tiers": {},    # 模型 -> 优先档；空=不申请优先处理
    "web_summaries": {},        # 模型 -> 思考摘要；空=模型默认
    "web_verbosities": {},      # 模型 -> 输出详细程度；空=模型默认
    "web_efforts": {},           # 模型 -> 思考深度;不同模型分别记住自己的选择
    "web_extra_models": [],     # 设置页手动加的模型档位:[{id,label,group?,provider?}]
    "web_providers": {},        # 设置页手动加的第三方服务商:name -> {base_url,api_key,model,label}
    "disabled_models": [],      # 模型选择面板隐藏名单，覆盖内置和第三方模型
    "shown_native_models": [],  # 用户显式恢复了默认隐藏的 Antigravity 模型
    # 兼容 2026-09 前的设置文件；读取时会迁入 disabled_models。
    "disabled_builtin_models": [],
}


# ── 读写 ────────────────────────────────────────────────────────────────
def _load() -> dict:
    try:
        raw = json.loads(_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError, ValueError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    data = {**_DEFAULTS, **raw}
    # 旧版只允许隐藏官方档位，沿用原名单，避免升级后已隐藏的模型重新出现。
    if "disabled_models" not in raw:
        data["disabled_models"] = raw.get("disabled_builtin_models", [])
    # 保证子结构类型正确(手改坏了也不崩)——同时必须复制出新对象,不能直接拿 _DEFAULTS
    # 里的 list/dict 引用:文件不存在时 data[key] 会等于 _DEFAULTS[key] 本身,调用方一
    # mutate(如 list.append/dict[k]=v)就把模块级默认值永久污染了。
    for key in ("skills_enabled", "skills_hidden", "web_extra_models", "disabled_models",
                "disabled_builtin_models", "shown_native_models"):
        data[key] = list(data[key]) if isinstance(data.get(key), list) else []
    for key in ("external_mcp", "web_providers", "web_efforts", "web_verbosities", "web_summaries", "web_service_tiers", "skill_profiles"):
        data[key] = dict(data[key]) if isinstance(data.get(key), dict) else {}
    return data


def _save(data: dict) -> None:
    _PATH.parent.mkdir(parents=True, exist_ok=True)
    # 随机临时文件以 600 创建,防止写入密钥时短暂可读或跟随预置软链接。
    fd, name = tempfile.mkstemp(prefix=f"{_PATH.name}.", suffix=".tmp", dir=_PATH.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        tmp.replace(_PATH)  # 原子替换也保留临时文件的私有权限。
    finally:
        tmp.unlink(missing_ok=True)


# ── 技能扫描 ────────────────────────────────────────────────────────────
def _parse_front_matter(text: str) -> dict:
    """从 SKILL.md 头部 --- YAML --- 里抠出 name / description(不引入 yaml 依赖)。

    兼容 YAML 块标量:很多 skill 写成 `description: >-` 然后把正文放到后续缩进行,
    此时得把缩进行拼起来,否则只会拿到 ">-" 这种指示符。
    """
    out: dict = {}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return out
    body = lines[1:]
    i, n = 0, len(body)
    while i < n:
        ln = body[i]
        if ln.strip() == "---":
            break
        m = re.match(r"^([A-Za-z_][\w-]*):(.*)$", ln)
        if not m:
            i += 1
            continue
        key, val = m.group(1).strip(), m.group(2).strip()
        if val in (">", ">-", ">+", "|", "|-", "|+"):
            # 块标量:收集后续缩进行,直到下一个顶格 key 或 ---
            parts: list[str] = []
            i += 1
            while i < n:
                nx = body[i]
                if nx.strip() == "---" or (nx.strip() and not nx[0].isspace()):
                    break
                if nx.strip():
                    parts.append(nx.strip())
                i += 1
            val = " ".join(parts)
        else:
            val = val.strip('"').strip("'")
            i += 1
        if key in ("name", "description"):
            out[key] = val
    return out


def _scan_skills() -> list[dict]:
    """扫 ~/.claude/skills/*/SKILL.md，返回 [{name, description}]（跟随符号链接）。"""
    found: list[dict] = []
    try:
        entries = sorted(_SKILLS_DIR.iterdir(), key=lambda p: p.name.lower())
    except (FileNotFoundError, OSError):
        return found
    for d in entries:
        if d.name.startswith("."):
            continue
        skill_md = d / "SKILL.md"  # is_file() 会自动跟随符号链接
        try:
            if not skill_md.is_file():
                continue
            text = skill_md.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        fm = _parse_front_matter(text)
        name = fm.get("name") or d.name
        found.append({"name": name, "description": fm.get("description", "")})
    # 同名去重(符号链接可能重复),保留首个
    seen: set[str] = set()
    uniq: list[dict] = []
    for s in found:
        if s["name"] in seen:
            continue
        seen.add(s["name"])
        uniq.append(s)
    return uniq


def _available_names() -> set[str]:
    return {s["name"] for s in _scan_skills()}


def _base_enabled_set(available: set[str]) -> set[str]:
    """config.SKILLS 语义下"当前启用集":None/'all'=全部可用;list=白名单。"""
    base = config.SKILLS
    if base is None or base == "all":
        return set(available)
    if isinstance(base, list):
        return set(base)
    return set(available)


def _global_enabled_set(data: dict, available: set[str]) -> set[str]:
    if data["skills_mode"] == "custom":
        return set(data["skills_enabled"])
    return _base_enabled_set(available)


# ── 技能:对外查询 / 修改 ────────────────────────────────────────────────
def list_skills() -> list[dict]:
    """给设置页用:每个可用 skill 的通用/编程启用状态及隐藏状态。"""
    d = _load()
    skills = _scan_skills()
    available = {s["name"] for s in skills}
    hidden = set(d["skills_hidden"])
    enabled = _global_enabled_set(d, available)
    coding = d["skill_profiles"].get("coding")
    coding_enabled = set(coding) if isinstance(coding, list) else enabled
    out = []
    for s in skills:
        out.append({
            "name": s["name"],
            "description": s["description"],
            "enabled": s["name"] in enabled,
            "coding_enabled": s["name"] in coding_enabled,
            "hidden": s["name"] in hidden,
        })
    return out


def skills_mode() -> str:
    return _load()["skills_mode"]


def coding_skills_mode() -> str:
    """coding 未单独配置时继承通用名单；空列表仍是有效的独立名单。"""
    return "custom" if isinstance(_load()["skill_profiles"].get("coding"), list) else "inherit"


def set_skill(
    name: str, enabled: bool | None = None, hidden: bool | None = None, *, scope: str = "general",
) -> None:
    if scope not in {"general", "coding"}:
        raise ValueError("scope 只能是 general 或 coding")
    with _LOCK:
        d = _load()
        if hidden is not None:
            hs = set(d["skills_hidden"])
            hs.add(name) if hidden else hs.discard(name)
            d["skills_hidden"] = sorted(hs)
        if enabled is not None:
            available = _available_names()
            if scope == "coding":
                # 首次改单个 coding Skill 时，把当前通用名单复制为独立配置，避免意外清空。
                saved = d["skill_profiles"].get("coding")
                es = set(saved) if isinstance(saved, list) else _global_enabled_set(d, available)
                es.add(name) if enabled else es.discard(name)
                profiles = dict(d["skill_profiles"])
                profiles["coding"] = sorted(es)
                d["skill_profiles"] = profiles
            else:
                if d["skills_mode"] != "custom":
                    # 第一次动 → 把当前(default 语义下的)启用集固化成显式白名单
                    d["skills_enabled"] = sorted(_base_enabled_set(available))
                    d["skills_mode"] = "custom"
                es = set(d["skills_enabled"])
                es.add(name) if enabled else es.discard(name)
                d["skills_enabled"] = sorted(es)
        _save(d)


def reset_skills() -> None:
    """通用 Skill 回到"跟随默认(通常全量)",清掉显式白名单;隐藏保留。"""
    with _LOCK:
        d = _load()
        d["skills_mode"] = "default"
        d["skills_enabled"] = []
        _save(d)


def reset_coding_skills() -> None:
    """Git 编程项目重新继承通用 Skill 名单。"""
    with _LOCK:
        d = _load()
        profiles = dict(d["skill_profiles"])
        profiles.pop("coding", None)
        d["skill_profiles"] = profiles
        _save(d)


# ── web 端默认模型 ──────────────────────────────────────────────────────
def get_web_default_model() -> str:
    """web 端上次选定的模型;没设过返回空串(调用方回落 config.MODEL)。"""
    return _load().get("web_default_model") or ""


def set_web_default_model(model: str) -> None:
    """web 端切模型时记住它:新开的 web 会话没显式选就默认用这个。"""
    with _LOCK:
        d = _load()
        d["web_default_model"] = model or ""
        _save(d)


# ── web 端思考深度(effort)─────────────────────────────────────────────
# 这里只做"是不是一个认识的档位"的粗筛,具体某模型支持哪几档由
# providers.effort_choices_for_model 决定。"off" 是关闭思考开关(仅 DeepSeek)。
_WEB_EFFORTS = frozenset(("off", "low", "medium", "high", "xhigh", "ultra", "max"))


def get_web_effort(model: str = "") -> str:
    """取某模型上次选定的思考深度；未单独设置时兼容旧版全局值。

    空模型参数保留给旧调用方，直接返回旧版全局值。具体模型是否支持这个值由
    providers.effort_levels_for_model 在 Web 接口与 agent 运行时共同校验。
    """
    d = _load()
    if model:
        effort = d["web_efforts"].get(model) or ""
        if effort in _WEB_EFFORTS:
            return effort
    effort = d.get("web_effort") or ""
    return effort if effort in _WEB_EFFORTS else ""


def set_web_effort(effort: str, *, model: str = "") -> None:
    """记住思考深度；传 model 时只影响该模型，空模型保留旧版全局写入语义。"""
    effort = effort if effort in _WEB_EFFORTS else ""
    with _LOCK:
        d = _load()
        if model:
            if effort:
                d["web_efforts"][model] = effort
            else:
                d["web_efforts"].pop(model, None)
        else:
            d["web_effort"] = effort
        _save(d)


def get_web_service_tier(model: str) -> str:
    value = _load()["web_service_tiers"].get(model, "")
    return value if isinstance(value, str) and value == "priority" else ""


def set_web_service_tier(tier: str, *, model: str) -> None:
    if not isinstance(tier, str) or tier not in ("", "priority"):
        raise ValueError("优先档仅支持关闭或 priority")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("缺少模型")
    with _LOCK:
        data = _load()
        if tier:
            data["web_service_tiers"][model] = tier
        else:
            data["web_service_tiers"].pop(model, None)
        _save(data)


# 输出详细程度独立于思考强度，不复用 web_efforts。
_WEB_VERBOSITIES = ("", "low", "medium", "high")


def get_web_verbosity(model: str) -> str:
    value = _load()["web_verbosities"].get(model, "")
    return value if isinstance(value, str) and value in _WEB_VERBOSITIES else ""


def set_web_verbosity(verbosity: str, *, model: str) -> None:
    if not isinstance(verbosity, str) or verbosity not in _WEB_VERBOSITIES:
        raise ValueError("输出详细程度仅支持 默认/low/medium/high")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("缺少模型")
    with _LOCK:
        data = _load()
        if verbosity:
            data["web_verbosities"][model] = verbosity
        else:
            data["web_verbosities"].pop(model, None)
        _save(data)


_WEB_SUMMARIES = ("", "auto", "concise", "detailed", "none")


def get_web_summary(model: str) -> str:
    value = _load()["web_summaries"].get(model, "")
    return value if isinstance(value, str) and value in _WEB_SUMMARIES else ""


def set_web_summary(summary: str, *, model: str) -> None:
    if not isinstance(summary, str) or summary not in _WEB_SUMMARIES:
        raise ValueError("思考摘要仅支持 默认/auto/concise/detailed/none")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("缺少模型")
    with _LOCK:
        data = _load()
        if summary:
            data["web_summaries"][model] = summary
        else:
            data["web_summaries"].pop(model, None)
        _save(data)


# ── 设置页手动加的模型档位 ────────────────────────────────────────────────
def model_record_id(record: dict) -> str:
    model_id = record.get("id", "")
    provider = record.get("provider", "")
    if isinstance(model_id, str) and model_id.startswith("claude-") and "/" not in model_id and isinstance(provider, str) and provider:
        return f"{provider}/{model_id}"
    return model_id


def list_web_extra_models() -> list[dict]:
    """旧第三方 Claude 记录按选择 ID 读取，显式选择 ID 优先。"""
    records = _load()["web_extra_models"]
    result = {}
    for record in records:
        key = model_record_id(record)
        if key not in result or record.get("id") == key:
            result[key] = {**record, "id": key}
            result[key].pop("cli_context_window", None)
    return list(result.values())


_UNSET = object()


def upsert_web_extra_model(
    model_id: str, label: str, *, group: str = "", provider: str | None = None,
    order: int | None = None, context_window: object = _UNSET,
    effort_levels: object = _UNSET,
) -> str | None:
    """新增/编辑模型档位;可选复用已有第三方服务商的连接配置。"""
    if not isinstance(model_id, str) or not model_id.strip():
        return "缺少模型 id"
    if not isinstance(label, str) or not isinstance(group, str):
        return "模型名称和分组必须是字符串"
    if provider is not None and not isinstance(provider, str):
        return "供应商必须是字符串"
    if order is not None and (type(order) is not int or abs(order) > 1_000_000):
        return "排序必须是 -1000000 到 1000000 的整数"
    if context_window is not _UNSET and context_window is not None and (
        type(context_window) is not int or context_window <= 0
    ):
        return "上下文窗口必须是正整数或 null"
    if effort_levels is not _UNSET and effort_levels is not None and (
        not isinstance(effort_levels, list)
        or any(not isinstance(level, str) or level not in _WEB_EFFORTS for level in effort_levels)
        or len(set(effort_levels)) != len(effort_levels)
    ):
        return "思考深度必须是不重复的有效档位列表或 null"
    model_id = model_id.strip()
    fields = {"label": label.strip() or model_id}
    if context_window is not _UNSET:
        fields["context_window"] = context_window
    if effort_levels is not _UNSET:
        fields["effort_levels"] = effort_levels
    if group:
        fields["group"] = group.strip()
    if provider is not None:
        fields["provider"] = provider.strip()
    if order is not None:
        fields["order"] = order
    with _LOCK:
        d = _load()
        extra = next((m for m in d["web_extra_models"] if m.get("id") == model_id
                      and model_record_id(m) == model_id), None)
        if extra is None:
            extra = next((m for m in d["web_extra_models"] if model_record_id(m) == model_id), None)
        if extra is None:
            extra = {"id": model_id}
            d["web_extra_models"].append(extra)
        extra["id"] = model_id
        extra.pop("cli_context_window", None)
        extra.update(fields)
        _save(d)
    return None


def remove_web_extra_model(model_id: str) -> None:
    with _LOCK:
        d = _load()
        d["web_extra_models"] = [m for m in d["web_extra_models"] if model_record_id(m) != model_id]
        _save(d)


# ── 模型选择面板的可见性 ───────────────────────────────────────────────────
# 之前从聊天中固定排除的三款 Orchestrator 改成默认隐藏；Carbon 的 ID 没有代号后缀。
_DEFAULT_HIDDEN_NATIVE = {
    "agy-native:gemini-pro-orchestrator", "agy-native:gemini-pro-orchestrator-neon",
    "agy-native:gemini-pro-orchestrator-argon",
}


def list_disabled_models() -> list[str]:
    """返回用户隐藏的模型，内置和第三方模型共用。"""
    return list(_load()["disabled_models"])


def _visibility_keys(ids: Iterable[str]) -> set[str]:
    from .agy_trial import native_model_family

    return {native_model_family(mid) for mid in ids if isinstance(mid, str)}


def hidden_native_models(model_ids: Iterable[str]) -> set[str]:
    from .agy_trial import native_model_family

    data = _load()
    shown = _visibility_keys(data["shown_native_models"])
    hidden = _visibility_keys(data["disabled_models"]) | (_DEFAULT_HIDDEN_NATIVE - shown)
    return {mid for mid in model_ids if native_model_family(mid) in hidden}


def set_model_disabled(model_id: str, disabled: bool) -> None:
    """隐藏或恢复模型选择面板中的一个当前候选。"""
    from .agy_trial import native_model_family

    model_id = native_model_family(model_id)
    with _LOCK:
        d = _load()
        hidden = _visibility_keys(d["disabled_models"])
        hidden.add(model_id) if disabled else hidden.discard(model_id)
        d["disabled_models"] = sorted(hidden)
        if model_id in _DEFAULT_HIDDEN_NATIVE:
            shown = _visibility_keys(d["shown_native_models"])
            shown.discard(model_id) if disabled else shown.add(model_id)
            d["shown_native_models"] = sorted(shown)
        _save(d)


# 兼容旧调用方与旧设置接口；存储语义已扩展到所有模型。
def list_disabled_builtin_models() -> list[str]:
    return list_disabled_models()


def set_builtin_model_disabled(model_id: str, disabled: bool) -> None:
    set_model_disabled(model_id, disabled)


# ── 设置页手动加的第三方服务商 ────────────────────────────────────────────
def list_web_providers() -> list[dict]:
    """给设置页用:每个供应商的 name + 配置(含 api_key 明文)。"""
    d = _load()
    out = [{"name": name, **cfg} for name, cfg in d["web_providers"].items()]
    out.sort(key=lambda x: x["name"].lower())
    return out


def clean_web_provider(body: dict) -> tuple[dict, str | None]:
    """校验设置页提交的供应商字段;返回 (cfg, 错误)——错误非空时 cfg 为 {}。"""
    base_url = (body.get("base_url") or "").strip()
    model = (body.get("model") or "").strip()
    if not base_url:
        return {}, "缺少 base_url"
    if not model:
        return {}, "缺少 model"
    from urllib.parse import urlsplit

    scheme = urlsplit(base_url).scheme.lower()
    if scheme not in ("http", "https"):
        return {}, "base_url 必须是 http(s) 协议"
    api_key = (body.get("api_key") or "").strip()
    label = (body.get("label") or "").strip()
    # vision=是否支持直传图片(Codex OAuth 代理背后的 GPT 系勾选);只接受 "1",
    # 其余一律落空串,避免脏值进存储
    vision = "1" if str(body.get("vision", "")).strip() == "1" else ""
    # mgmt_key=本地 Codex 代理的 Management API 钥匙(填了才有 GPT 订阅额度查询,
    # 见 providers.codex_usage);空串=不查额度
    mgmt_key = (body.get("mgmt_key") or "").strip()
    return {"base_url": base_url, "api_key": api_key, "model": model, "label": label,
            "vision": vision, "mgmt_key": mgmt_key}, None


def upsert_web_provider(name: str, body: dict) -> str | None:
    """新增/覆盖一个设置页供应商;返回错误说明(None=成功)。"""
    name = (name or "").strip()
    if not name:
        return "缺少服务商名称"
    cfg, err = clean_web_provider(body)
    if err:
        return err
    with _LOCK:
        d = _load()
        d["web_providers"][name] = cfg
        _save(d)
    return None


def remove_web_provider(name: str) -> None:
    with _LOCK:
        d = _load()
        d["web_providers"].pop(name, None)
        _save(d)


def web_providers_raw() -> dict[str, dict]:
    """给 providers.py 用:原始 name→entry 字典(字段名和旧 cc-switch 条目同形状,便于迁移)。"""
    return dict(_load()["web_providers"])


def is_git_workspace(cwd: str | None) -> bool:
    """目录或任一父目录存在 Git 元数据；兼容主仓和 linked worktree 的 .git 文件。"""
    if not cwd:
        return False
    try:
        here = Path(cwd).expanduser().resolve()
    except OSError:
        return False
    if not here.is_dir():
        return False
    return any((path / ".git").exists() for path in (here, *here.parents))


def effective_skills(
    cwd: str | None = None, *, is_explicit_project: bool = False,
) -> list[str] | str | None:
    """传给 ClaudeAgentOptions.skills 的值。

    普通聊天虽会回退到 vococo 根目录，但不是项目会话。只有用户明确选择的 Git
    工作区才加载 `coding` Profile；非 Git 目录和普通聊天仍走全局 Skill 配置。
    """
    d = _load()
    if is_explicit_project and is_git_workspace(cwd):
        profile_skills = d["skill_profiles"].get("coding")
        if isinstance(profile_skills, list):
            return list(profile_skills)
    if d["skills_mode"] == "custom":
        return list(d["skills_enabled"])
    return config.SKILLS


# ── MCP:对外查询 / 修改 ─────────────────────────────────────────────────
def vococo_enabled() -> bool:
    return bool(_load()["vococo_mcp_enabled"])


def set_vococo(enabled: bool) -> None:
    with _LOCK:
        d = _load()
        d["vococo_mcp_enabled"] = bool(enabled)
        _save(d)


def list_external() -> list[dict]:
    """外部 MCP 列表(给设置页;含 enabled 位)。"""
    d = _load()
    out = []
    for name, cfg in d["external_mcp"].items():
        out.append({"name": name, **cfg})
    out.sort(key=lambda x: x["name"].lower())
    return out


def clean_external_config(body: dict) -> tuple[dict, str | None]:
    """把外部(如 Web 设置页)提交的字段清洗成合法的 stdio/sse/http MCP 配置;
    返回 (cfg, 错误)——错误非空时 cfg 为 {}。"""
    typ = (body.get("type") or "stdio").strip().lower()
    enabled = bool(body.get("enabled", True))
    if typ == "stdio":
        # 远程注册 stdio MCP = 让服务端拉起任意子进程,等同远程 RCE(审计 web#6 / 2-5)。
        # 默认拒绝,除非显式 WEB_ALLOW_STDIO_MCP=1。sse/http 型不受此限。
        if not config.WEB_ALLOW_STDIO_MCP:
            return {}, ("出于安全,已禁止从 Web 注册本地 stdio MCP(可执行任意命令)。"
                        "如确需,请在 .env 设 WEB_ALLOW_STDIO_MCP=1 后重启;"
                        "或改用 sse/http 型 MCP。")
        command = (body.get("command") or "").strip()
        if not command:
            return {}, "stdio 类型需要 command"
        raw_args = body.get("args")
        if isinstance(raw_args, str):
            stripped = raw_args.strip()
            if stripped.startswith("["):
                import json as _json
                try:
                    parsed = _json.loads(stripped)
                    args = [str(a) for a in parsed] if isinstance(parsed, list) else stripped.split()
                except _json.JSONDecodeError:
                    args = stripped.split()
            else:
                args = stripped.split()
        elif isinstance(raw_args, list):
            args = [str(a) for a in raw_args]
        else:
            args = []
        env = body.get("env") if isinstance(body.get("env"), dict) else {}
        env = {str(k): str(v) for k, v in env.items()}
        return (
            {"type": "stdio", "command": command, "args": args,
             "env": env, "enabled": enabled},
            None,
        )
    if typ in ("sse", "http"):
        url = (body.get("url") or "").strip()
        if not url:
            return {}, f"{typ} 类型需要 url"
        headers = body.get("headers") if isinstance(body.get("headers"), dict) else {}
        headers = {str(k): str(v) for k, v in headers.items()}
        return (
            {"type": typ, "url": url, "headers": headers, "enabled": enabled},
            None,
        )
    return {}, f"不支持的类型:{typ}"


def upsert_external(name: str, body: dict) -> str | None:
    """新增/覆盖一个外部 MCP:先清洗校验 body,合法才落库。返回 None=成功,
    否则返回错误说明(调用方原样透传给用户,半成品配置不会落库)。

    校验以前只在 web.py 的 handler 里做(先调 _clean_mcp_config 再传清洗结果进来);
    直接调这个函数会绕过校验。2026-07-23 把校验收口进本函数,保证这条不变量
    不管谁调用都成立——本模块自己的数据自己保证合法,而不是指望调用方记得先清洗。
    """
    cfg, err = clean_external_config(body)
    if err:
        return err
    with _LOCK:
        d = _load()
        d["external_mcp"][name] = cfg
        _save(d)
    return None


def remove_external(name: str) -> None:
    with _LOCK:
        d = _load()
        d["external_mcp"].pop(name, None)
        _save(d)


def set_external_enabled(name: str, enabled: bool) -> None:
    with _LOCK:
        d = _load()
        if name in d["external_mcp"]:
            d["external_mcp"][name]["enabled"] = bool(enabled)
            _save(d)


def effective_external_mcp(names: set[str] | None = None) -> dict:
    """按请求名返回已启用的外部 server，None 兼容旧调用而返回全部。"""
    d = _load()
    servers: dict = {}
    for name, cfg in d["external_mcp"].items():
        if names is not None and name not in names:
            continue
        if not cfg.get("enabled", True):
            continue
        c = {k: v for k, v in cfg.items() if k != "enabled" and v not in (None, "", [], {})}
        c.setdefault("type", "stdio")
        servers[name] = c
    return servers
