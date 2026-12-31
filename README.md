<p align="center">
  <img src="docs/images/logo.png" width="120" alt="vococo logo">
</p>

<h1 align="center">vococo</h1>

<p align="center">
  单用户个人 AI 助理 · 支持 Claude、Codex 原生和 Antigravity（agy），网页与本地数据独立部署。
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-≥3.11-blue" alt="Python">
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey" alt="Platform">
  <img src="https://img.shields.io/badge/license-MIT-green" alt="License">
</p>

---

**首次装到另一台 Mac：** [按顺序安装 Codex 原生 + Antigravity](#mac-native)。只需网页聊天时，不需要 Claude 订阅、代理中转或原作者的任何文件。已有实例不要重复初始化。

给负责安装的 AI 复制这段即可：

> 请在这台 Mac 上安装 https://github.com/chjm-ai/vococo ，先读 main 分支 README 的「Mac 双通道安装」，按该节执行并逐项验收。只允许本机访问，用本人的 Codex 和 agy；遇到已有目录、凭据冲突、管理员权限、人工登录或额外费用时停下询问，不要代填或输出凭据。不改源码、不提交、不推送、不发布。报告实际安装版本、访问地址、两路真实对话及重启续聊各自是否通过；未验证的明确列出。

## 截图

| 聊天 · 工具调用 | 工作台 |
|:---:|:---:|
| ![chat](docs/images/chat.jpg) | ![workbench](docs/images/workbench.jpg) |
| **语音对话** | **定时任务** |
| ![voice](docs/images/voice.jpg) | ![cron](docs/images/cron.jpg) |

---

> 完整需求与验收标准见 [REQUIREMENTS.md](REQUIREMENTS.md)。

## 特性

- **多渠道，一个会话** — TUI / CLI / Web（自建 PWA，手机浏览器直达）；全端共享同一主会话
- **Web 自建 UI** — 多会话侧边栏、工具调用卡片、模型面板 + 限额环、设置页全在线改
- **语音优先** — 按住说话（STT）、TTS 朗读、Omni 实时免提通话（可打断）
- **统一会话** — 新会话统一 `session:<id>`；定时、进度、通知为附加能力，任务与规则 ID 独立关联；旧会话继续兼容
- **共用执行流程** — 普通聊天与后台任务共用上下文、压缩、事件记录；`continue_session` 支持空闲任务会话，忙碌时拒绝跨会话打断；代码任务仍隔离运行
- **Agent 分层委托** — 持久 Agent 间创建普通独立会话，可继续追问；自动派单两层/五任务与可靠回执，不等于同步子代理
- **长期记忆** — 启动注入 `~/AI_BRAIN`；`save_memory` 沉淀、`recall_past` 召回，纯 Markdown
- **记忆库体检** — 原 `REFLECT_*` 调度只审计 `MEMORY.md` 与 `memory/**/*.md`，不读聊天、不改记忆；结构全查、正文轮巡，具体边界见 [OPERATIONS.md](OPERATIONS.md#共享记忆库体检)。
- **多供应商热切换** — DeepSeek / Kimi / 任意 Anthropic 兼容中转，设置页添加即生效
- **运行数据面板** — 设置页「数据」:工作强度日历、各模型用量与花费、缓存命中/工具成功率，逐个会话可下钻
- **安全模型 + 自我运维** — 危险三档闸、手机审批；`vococo doctor` 自检、`restart_self` 安全重启、看门狗防假死

### 网页聊天表格上色

在 Markdown 表格的数据格开头写 `[红]`、`[绿]`、`[黄]`、`[蓝]` 或 `[灰]`，标记后留空格，例如 `| 某股票 | [红] +2.35% |`。只有明确标记的格子才变色；表头、正文和未标记的格子保持原样。写涨跌时保留正负号，不只靠颜色区分。

可以直接请 AI「用 `[红] +2.35%`、`[绿] -1.20%` 的格式写涨跌，持平不加颜色」。这是 vococo 网页聊天的显示约定，其他 Markdown 阅读器可能显示原始标记。

## Agent 工作目录与权限

Agent 的 `workdir` 保留项目身份及规则来源；`execution_mode=workspace` 时，从仓库外
`~/vococo-workspaces/<id>/` 运行，正式成果写 `output_dir`（默认原 workdir，可为 iCloud）。
iCloud/非 Git 目录默认 workspace，开发 Git 项目默认 project；总助理不变。
所有 Agent 都支持写代码和设置 AI/脚本定时任务，不再按业务/开发身份强制启用文件或网络沙箱。
工作区、成果目录及可写关联沿用直接写入豁免；其他目录使用常规审批，不再直接拒绝。
推送、发布等危险操作保留审批，直接修改 Agent 权限配置仍拦截；iCloud 失败明确报错，不自动改存源码目录。
注意：审批钩子不是系统级隔离，Bash 子进程不具备强制文件边界；仅运行可信任务与脚本。
业务 Agent 可在「设置 → 代码仓库」绑定多个 Git 根目录（`repositories`）。每会话自动在
`~/vococo-workspaces/.repositories/<agent>/<会话哈希>/<仓库哈希>/` 建独立克隆与分支，
不共享 Git 元数据；默认使用副本避免相互覆盖。修改、构建和本地提交优先使用提示词提供的副本路径，推送/发布保留原有审批。
副本不含未提交修改、忽略的 `.env` 或依赖，不自动拉取远端；取消绑定从下一轮生效，
不强行中断当前命令、不删除已有副本。初始化可用 `scripts/bind_business_repositories.py
--data-dir /实际/data目录 --bind AGENT_ID=/仓库根目录`，默认预览，`--apply` 备份配置并准备主会话副本。
业务会话仍不能自行注册/切换 MCP；AI 和脚本 cron 均可通过内置工具管理，创建仍需主人当场批准，后台不能自行创建。固定脚本保持原目录。

迁移先预览，带 `--apply` 才更新并备份；不会移动历史产物或修改固定脚本：
```sh
uv run python scripts/migrate_business_workspaces.py --data-dir /实际/data目录
# 单个嵌套技能 Agent 可另指定仓库外成果目录：--workspace-agent ID=/绝对/iCloud目录
```
要更换既有业务 Agent 的项目工作目录，在该 Agent 的普通 Web 会话中明确指定已存在的普通资料目录，由 `update_agent` 提交一次性审批（`id` + `workdir`）。旧会话、Agent ID、记忆、正式成果目录和调度保留，不搬文件，临时命令仍在独立工作区运行。目录被替换时不授予新目录权限，可重新发起绑定。

Bash 与同步子代理使用正常系统网络和命令，不再注入业务沙箱专用 SSH/sshpass 适配器。
旧适配器及其离线测试保留供兼容排查，不代表当前会话仍受沙箱保护。

飞书通过 Bash 使用官方 `lark-cli` 的完整原生能力，不再按业务身份强制跳转到有限的文档包装。
用 `lark-cli --help`、`<domain> --help`、`schema`、`skills read` 按需发现命令；
文档、画板、表格、附件、权限等功能与后续新增命令均以官方 CLI 和账号授权为准。
原生实际调用统一走常规审批（含读取，保守处理），纯帮助/schema/内嵌技能阅读免批；
拒绝不执行，后台标准档拒绝，完全访问及审批闸开关沿用既有规则。禁用 Bash 的 Agent 不因此获得 Bash 权限。
内置 `lark_document` 保留兼容和便捷操作，不代表飞书能力上限；其原有文件快照、串行及审批保护不变。
官方 CLI 管理认证，不关闭证书验证，不因 TLS/钥匙串错误反复登录；写入不确定时先读回而非重试。
此接入不新增每个 Agent 的独立飞书账号隔离，实际可访问范围取决于当前 CLI 账号及飞书授权。

权限回归：`uv run pytest tests/test_business_runtime.py tests/test_business_write_guard.py -q`。
`eval/check_business_sandbox.py` 与 `eval/check_business_network.py` 是旧隔离方案验收脚本，
不再适用于当前策略；飞书宿主入口可用 `eval/check_lark_documents.py` 单独检查。

## 私有实例配置

个人值放在 `data/instance_config.json`（`version: 1`，Git 忽略），不再作为源码默认值。

| 分组 | 内容 |
|---|---|
| `brain` | `agent_id`：任务桥绑定的 Agent；`origin`：MCP 的 HTTPS 来源地址 |
| `publishing` | `share_origin`：分享地址；`kimmy`：SSH 主机、发布目录、域名和部署脚本校验契约 |
| `preferences` | `persona`、`memory_sections`、`memory_rules`（`{dir}` 为记忆目录）、`decision_rules`、`people_folders` |
| `mcp` | `task_keywords`：工具名到关键词列表；`groups`：组名到工具名列表，`"all"` 表示所有已注册外部 MCP |
| `local_services` | `display_names`：launchd 标签到显示名；`proxy_launchd_label`：本机代理标签，不含 `gui/UID/`；未配置则不自动重启 |
| `upwork` | `cdp_port`、`chrome_bin`、`chrome_profile`、`output_dir`、`search_queries`、`match_keywords`；路径为绝对路径，关键词列表可为空 |
| `xhs_health` | `crawl_dir`：爬虫项目绝对路径；`cron_jobs_path`：正式任务 JSON 绝对路径；`publish_job_id`：发布任务编号；`publish_log_path`：远程发布日志位置（仅用于提示，不读取或执行） |
| `cron_job_defaults` | 按现有任务编号补入 `failure_policy`、`track_script_runs`；仅补缺失字段，不覆盖已有策略、不创建任务 |
| `video_assets` | `library_dir`：视频素材库绝对路径；`VOCOCO_VIDEO_ASSETS_DIR` 可覆盖 |
| `session_routing` | `env_file`：开发验收复用的认证文件绝对路径；`VOCOCO_SESSION_ENV_FILE` 可覆盖，仅在本安装没有 `.env` 时使用 |

### 自研网页聊天

自研仅用于手动网页聊天。普通任务、后台、委派和 AI 定时不走自研；既有 SDK、专用原生通道和纯脚本定时入口不变。旧自研任务的工具、Git 状态查询和专用审批均已删除；旧账本数据留存，不再由运行时读写。已有会话可切回 Claude SDK，历史、附件和副本保留，旧队列不会自动重发。退役实现见 Git 历史。

- [模型表](vococo/core/free_provider.py)统一声明模型协议与图片能力。已登记的 GPT 使用现有本机 Codex 中转；Gemini API 需在供应商设置中填写 Google 官方兼容地址 `https://generativelanguage.googleapis.com/v1beta/openai` 和相应 API Key，并选择已登记模型。Gemini API 直连只用于自研聊天，不改变默认模型；已有 Antigravity / `agy-native:` 仍是独立原生通道，不复用其登录作为 API Key。
- 文本和支持的 Office 文档在本地提取，长文本按需分页；音频仅将转写文字交给对话模型。支持图片的模型可发送去除元数据的静态预览和 PDF 可见页预览。自研不执行命令、不开放仓库与 MCP 工具，不支持原生视频和作品引用。
- 公开网页只读用户给出或本轮搜索返回的无参数 HTTPS 链接；不带登录态、不执行页面脚本。设置 `VOCOCO_BRAVE_SEARCH_KEY` 后才开放 Brave Search；从「查广州天气」这类明确查询中只取本轮原话的关键词，不发旧对话或画像。可在一轮内先搜再读；无搜索凭据时可直接给公开链接。
- 通用四则、日期天数和本会话当前段查找由宿主执行。旧附件查找只返回最近一批可复用文件名，正文仍按既有明确续用规则读取。
- 工作台、日历和飞书等个人数据未开放给自研聊天，需要专门的单轮授权和历史隔离。

旧安装升级前，从**改动前的提交**提取原值，只新建权限为 `0600` 的文件，不覆盖、不联网：

```sh
python3 scripts/migrate_instance_config.py --source-ref <旧提交> --output /绝对/正式/data/instance_config.json
```

本机服务和 Upwork 升级使用追加迁移（必须指定这两项改动前的提交）：

```sh
python3 scripts/migrate_local_preferences.py --source-ref <旧提交> --output /绝对/正式/data/instance_config.json
# 检查通过后，同一命令加 --apply：先备份，再原子追加；已有不同值则拒绝覆盖。
```

Upwork 默认读取脚本所属安装的 `data/instance_config.json`，可用 `VOCOCO_INSTANCE_CONFIG` 指定其他配置文件。
运行前先验证配置，不需要助理登录令牌；配置不全则报错退出，不启动 Chrome、不写去重历史。
保留原 `output_dir` 就会继续使用原有 `seen_ids.json`；不会自动复制或重置历史。

小红书巡检同样支持 `VOCOCO_INSTANCE_CONFIG`，缺配置时输出异常信号并退出，不猜目录或任务。
从小红书配置外置前的提交追加原值（不执行巡检、不改任务启停状态）：

```sh
python3 scripts/migrate_local_preferences.py --section xhs_health --source-ref <旧提交> --output /绝对/正式/data/instance_config.json
# 检查通过后，同一命令加 --apply；旧配置先备份，其他配置节保持不变。
```

素材库、PPT 安装和开发验收路径也通过追加迁移保留旧值（选这三项改动前的提交）：

```sh
python3 scripts/migrate_local_preferences.py --section tool_paths --source-ref <旧提交> --output /绝对/正式/data/instance_config.json
# 同样先检查，再加 --apply；只存路径，不读取认证内容、不搬动素材、不运行工具。
```

这三个独立工具默认读所属安装的私有实例配置，支持 `VOCOCO_INSTANCE_CONFIG` 指定其他配置文件。
路径可用 `~`，展开后必须为绝对路径；对应环境变量优先，显式空值或错误类型报错，不猜其他目录。
素材库与 PPT 缺配置拒绝执行；会话验收没有本地 `.env`、也未指定备用文件时仅使用进程已有认证环境，指定的备用文件不存在则报错。
备用认证不覆盖已有环境变量。配置文件只记录认证文件位置，不能存令牌；`--help` 不读取认证、不调用模型。

必须写入正式运行目录，不只是开发 worktree。新安装可从 `{"version":1}` 开始按需配置；
未配置的任务桥、公开分享和远端发布拒绝执行，偏好/工具组合为空，不猜个人目标。
`VOCOCO_BRAIN_AGENT_ID`、`PEOPLE_PROFILES_OBSIDIAN_FOLDERS` 环境变量仍优先；后者显式空值表示不扫描。
远端目标 `kimmy` 必须包含 `ssh_host`、`public_origin`、`deploy_root`、`web_root`、`snippet_root`、
`script_sha256` 和完整的 `contract_lines`（DOMAIN、URL_MODE、SSL_CERT、SSL_KEY），详见 `vococo/deployment_settings.py` 校验。
迁移时记录的 `legacy_kimmy_fingerprint` 仅兼容旧目标；换目标后不能把旧站当成新目标操作。
修改此文件与 Agent 权限一样需要审批；修改偏好后新会话读取，已有会话仍沿用提示词快照。
密钥继续由原环境变量/认证存储管理，不搬进此文件。

## 飞书预授权

默认关闭。只有管理员在宿主机创建以下标记、再重启 `vococo serve` 才生效；用普通账号运行服务，不要用 root 运行。

```sh
sudo install -o root -m 0644 /dev/null /etc/vococo-lark-cli-auto-allow
```

开启后，单条合规飞书 CLI 业务命令和文档便捷工具不重复弹窗，包含远程派发和定时任务；操作仍受飞书账号权限限制，并记录审计。CLI 本机认证、配置、升级、复合 shell、文档外部资源引用和旧铃铛重跑不豁免。长篇纯 Markdown 用 `lark_document` 直接传正文。要关闭，管理员移除标记后重启；工作目录或 `.env` 里的设置不能开启这项权限。

## 架构

```
vococo/__main__.py     CLI 入口:tui / chat / serve / cron / doctor
core/                  agent 循环(claude-agent-sdk)· client 保温池 · prompt 组装
                       · 每会话 git worktree 隔离 · 后台任务引擎(task_runner)
gateway/               平台内核(命令注册表 / converse / 会话路由)
  ├─ adapters/web        自建 PWA(SSE 流式 / 多会话 / 设置页)
  ├─ adapters/web_push   VAPID Web Push 系统通知
  ├─ settings_store.py   设置页存储(供应商/模型/skill/MCP/effort)
  └─ stats.py            运行数据面板:日志增量 ETL(stats.db)+ 用量/花费/会话聚合
cron/                  cron / interval / once 调度 + 自动化建议(consent-first)
memory/                SQLite 会话库(state.db)+ 检索 + 图片/音频/视频附件
tools/                 内置 MCP server(记忆/定时/发消息/自我重启…)
                       + danger.py(灾难拦截 + 审批闸 PreToolUse hook)
tui/                   rich/prompt_toolkit 流式 TUI(工具过程 + Markdown)
voice/                 语音:STT 转写 · TTS 朗读 · Omni 免提实时通话
plugin/                内置 skill 插件(只给 vococo 自己用,如 vococo-web-publish)
deploy/                run.sh 守护循环(崩溃自启)/ stop / restart / launchd
```

## 入口

```bash
vococo            # 默认进 TUI
vococo chat       # 纯文本对话(调试 fallback)
vococo serve      # 常驻:Web + 调度器(heartbeat/主动推送)
vococo cron       # 列出定时任务
vococo doctor     # 自检:配置/认证/DB/AI_BRAIN/进程
```

Web 入口:`serve` 时设 `WEB_ENABLED=1` 即在同进程起网页服务(默认只听 `127.0.0.1:8848`),
配合 Cloudflare Tunnel / Tailscale 暴露到公网即得手机 PWA(走公网必设 `WEB_AUTH_TOKEN`)。

## 快捷命令(TUI/Web 通用)

`/new` 开新会话(旧史保留) · `/clear` 清屏+开新 · `/model [名]` 切模型 · `/history` 看历史 · `/status` 会话信息 · `/suggest` 看/接受自动化建议 · `/help`

### 网页持续任务 `/goal`

在普通网页聊天里发送一句话即可启动（使用支持后台任务的 Claude SDK 模型）：

```text
/goal 把当前产品表里缺失的图片和字段补齐
```

- 默认从目标和本会话的近期线索判断范围，使用文件或飞书的实际回读结果做独立模型复核。只读授权不会因目标模式升级为写入；目标或资料不清楚时先确认，证据不足不会标记通过。多维表格自动复核目前不把分多页或被截断的结果当作整表验收。
- 如需覆盖默认验收，可另起一行写 `验收：文件 output/report.md 包含 核对完成`。这是宿主文件检查，不执行任意 Shell，也不等同于测试通过。
- 不限执行段数。有进展就续跑，直到达到验收、遇到阻塞或用尽安全额度。`限时` 单位分钟（默认 720、最多 1440，包含排队和等待），`预算` 单位 token（默认 2,000,000、最多 5,000,000），均可另起一行指定；实例的更低限制仍生效。这不是账单上限。
- 工具过程、审批和进展都追加到原聊天的同一条回复，不新开任务会话或状态卡。`/goal` 查进度；暂停后在原会话回复「继续」即可接续；没锁定表的旧目标会显示已核实的表和账号，点「继续此目标」即可，不用重新贴链接；`/goal cancel` 或聊天停止按钮可取消并保留产出。飞书回填遇到单笔审批超时会先搁置该笔、推进其余可安全完成的项目；续接不复用旧审批，也不重置额度。
- 飞书多维表格目标只补已确认的空字段或追加附件，先核对记录和现值，再写入并回读。回执不明不重发；普通字段或有上传回执的附件可通过后续回读确认，缺少上传回执的附件须人工核对。同一进程内串行提交，不保证飞书网页或其他客户端同时改同一格时不发生覆盖。
- 重启后仅自动接续已落盘的排队段；有待核对的飞书写入会保留原目标供手动接续，不自动重放。没有新进展、无法验收或达到限额时停止。

## 多供应商切换

Web 的「设置 → 模型」只管理聊天选择器：点「隐藏」移出，展开「已隐藏」再点「显示」恢复。
改动即时生效，不会切换当前会话或停用模型。Antigravity 与常规模型共用这套操作。
会话里也可用 `/model <模型名>` 临时覆盖。

**DeepSeek / Kimi** 和第三方 Anthropic 兼容中转的接入不在这个页面配置。
原有 `data/web_settings.json` 配置、`/settings/provider` 和 `/settings/model` 接口保留，
已有供应商和手动型号不受影响；认证细节见 [REQUIREMENTS.md](REQUIREMENTS.md) §6。

## Agent 分层委托

委托只是普通独立会话的来源关系，不是新会话种类，也不是一次性只读任务。
接单后使用普通 `chat` task 路径；用户可以在原会话继续、追问和重试，历史不清空。

| 工具（内置 `vococo` MCP） | 用途 |
|---|---|
| `list_delegate_agents` | 列出 ID/名称；重名时用唯一 ID |
| `delegate_to_agent` | 必填 `agent`、`title`、`prompt`；来源身份由服务端绑定 |
| `get_agent_delegation` | 按任务 ID 查询状态、完整结果和本轮回执投递状态 |

- **正常执行**：加载目标 Agent 自己的资料、记忆、技能、MCP 和工具，不继承目标主会话历史。
  Git 项目使用普通独立 worktree；非 Git 目录直接使用普通任务目录。模型沿用来源选择。
  超时、token、轮数、排队、取消和重启恢复均遵循普通任务设置。
- **自动链限制**：最多两层、同链累计五个子任务，禁止回到祖先（含自己）；更换自动派发
  入口不能重置链路。真人在原会话开新轮次不受旧 depth 限制，可重新发起一条自动链。
- **权限**：自动执行只继承服务端绑定的来源身份、显式禁用工具和审批档位，不复制来源的
  MCP/hooks/skills 配置。目标的 `full` 不能越过来源标准档；敏感操作仍走普通安全闸，
  后台没有可用审批通道不能绕过审批。真人续聊使用目标正常权限，而非旧自动派单权限。
  这是普通执行器的权限约束，不是操作系统沙箱；未知来源或被明确禁止的委托拒绝执行。
- **回执**：成功/失败/取消使用普通 `result_summary` 和任务引用，不另调付费摘要模型。
  普通任务的持久递增执行版本作为幂等标记，尚未开始生成就取消也计入新版本；
  旧回执已投递后，续聊的新结果仍单独投递，重启可补投。
  下级先于上级；来源繁忙或待用户回答时排队，绝不打断、冒充用户、回答提问或授予批准。
  新回执仍在下一次真实 query 中以不可信数据增量加入，保留 warm/resume 和 SDK 原上下文。
- **已废弃**：专用 token/摘要预算、900 秒链配额、动态 deadline、配置快照求交集、只读工具
  白名单、专用冷目录和 workspace。旧数据库列仅兼容保留，不再控制执行；旧失败/取消/
  预算耗尽的任务无需重建。`token_budget`、`timeout_seconds` 为可选兼容参数，接收但忽略，
  不改变普通任务规则；不限额不等于免费，仍需留意普通任务的成本设置。

隔离验收：`uv run --extra dev python -m pytest tests/test_delegation.py -q`。
模型传输与外部 MCP 使用本地夹具，实际经过 gateway、执行器、`stream_turn`、SDK 钩子、
内置 MCP 和临时 SQLite；不调用付费模型、不操作生产数据。

## 私有文件成果

- PPT Master 及内置 `editable-pptx` 适配入口已移除，不再提供这套 PPT 制作流程；已有 PPT 文件不受影响，仍可通过 `send_file` 交付。
- Web 由 `send_file` 交付持久下载卡片：当前工作目录/业务成果目录/当前 Agent 显式可写关联目录内文件、单个 ≤64MB、私有快照、会话绑定、认证下载；只读关联不授予交付权限，可写关联也不开放运行数据、隐藏或凭据目录。拒绝越界、软硬链、敏感文件/不安全压缩包，不公开发布、不进入图片作品库。快照存 SQLite，删除回合同步删除记录，但数据库体积不会自动缩小。
- 文件交付不依赖 PPT：`send_file` 与 `show_html` 共用受控读取、私有附件存储、会话生命周期和下载卡片。同一轮相同文件名/字节复用快照；HTML 下载保留原字节（含 BOM/换行），不是净化后的预览副本。
- ≤200KB 的有效 UTF-8 HTML 附件附带静态沙箱预览，禁止脚本和外链；更大或非 UTF-8 HTML 通过 `send_file` 时只提供下载。`show_html` 展示无需单独审批（含目录外文件），仍严格拒绝不符合预览条件的文件；历史链接点击仍限会话工作目录，不扩大普通附件来源权限。旧 HTML 历史记录继续读取，无需改写生产数据；新 HTML 只在附件表保存一份原文件。
- CLI/TUI 暂无文件卡片；需明确本机文件位置。PowerPoint/WPS 的实际打开和编辑仍需用户验收。

## 历史研究

原生深度研究已移除，不再提供助手研究工具，也不在重启后恢复未完成研究。
研究工具、执行器和内部模板已删除；仅保留历史读取、旧任务拒跑和用量补账兼容。
后续调研使用普通搜索与子代理，不新增自动流程。历史任务、报告、来源证据和检查点保留。
记忆体检仍使用通用隔离策略，与历史研究读取无关。

以下接口仍受现有 Web 登录认证保护：

| 接口 | 用途 |
|---|---|
| `POST /research` | 返回 410：原生深度研究已移除 |
| `GET /tasks/<id>/research` | 读取历史阶段、预算、来源证据和检查点 |
| `GET /tasks/<id>/research/progress` | 读取历史操作、来源与已提交产出的轻量快照 |
| `POST /tasks/<id>/resume` | 返回 410：不再恢复研究 |
| `GET /tasks/<id>/report` | 下载历史 Markdown 报告，未完成返回 409 |
| `POST /tasks/<id>/stop` | 保留取消入口 |

## 常驻(macOS)

> `deploy/*.sh` 目前假设 macOS + zsh。Linux 用户请照 `deploy/run.sh` 的思路自行写
> systemd unit;核心就是把 `uv run vococo serve` 跑成常驻进程。

```bash
zsh deploy/run.sh      # 后台启动(登录 shell,推荐)
zsh deploy/stop.sh     # 停止
tail -f data/logs/vococo.out.log   # 看日志
```

⚠️ **不要把项目放在 iCloud 同步的 `~/Desktop`/`~/Documents` 下**——常驻进程
`open()` 这些文件会被 File Provider 阻塞。放 `~/Repos` 等纯本地目录。

⚠️ **launchd 直接拉起在某些 Mac 上会卡死**:launchd 会话上下文不完整,
agent 派生的 `claude` 子进程会同步阻塞冻住事件循环。所以用 `deploy/run.sh`
(登录 shell)而非 `deploy/launchd.sh`。开机自启可把 `run.sh` 加为**登录项**
(系统设置 → 通用 → 登录项),它运行在完整 GUI 登录会话里,不受此限。

## 定时主动推送

编辑 `data/cron_jobs.json`(模板见 `deploy/cron_jobs.sample.json`),把任务 `enabled` 设 true,
`serve` 进程每 30s 检查到期任务并推送结果。支持 `cron` / `interval` / `once` 三种调度。
默认是需要分析/决策的 Agent 任务;固定脚本可设 `mode: "script"` 和 `command`,直接执行、不进
Agent。脚本末行输出 `##CRON_SIGNAL:0##` 时原样展示结果、零 LLM 调用;输出
`##CRON_SIGNAL:1##` 时才按可选 `summarize_prompt` 做一次轻量总结。
也可以直接对它说「每天早上 8 点给我发 XX」——它会用 `add_cron_job` 建好等你确认。

任务数据可携带两项策略，调度器不识别任何特定业务编号：
- `failure_policy`：省略或 `default` 保持同错抑制/自动停用；`always_notify` 每次失败均提醒且不自动停用；`always_notify_script` 仅在脚本模式下使用后一行为。
- `track_script_runs`：布尔值，默认 `false`；设为 `true` 时，脚本模式注入 `VOCOCO_CRON_RUN_ID` 与 `VOCOCO_CRON_PENDING_RUN_IDS`，保留运行编号、未确认通知及原补播协议。脚本必须支持该协议；只开配置不能替不兼容脚本补播。

旧安装升级时，可在私有 `instance_config.json` 的 `cron_job_defaults` 按任务编号准备上述两字段；新代码首次读取任务时，在调度器持锁事务内补入 `cron_jobs.json`，不从外部覆盖正在更新的任务文件。不改命令、调度、启停、历史或在途运行字段；已有策略优先，未知策略或错误类型报错，不静默降级。补入后移除 defaults 不会清除任务上的策略；改策略需在任务数据中显式设值，管理界面普通编辑会保留它们。

<a id="mac-native"></a>

## Mac 双通道安装

**范围：每人一台 Mac、本人账号、本机 Web。** Codex 走官方 `app-server`，Antigravity 走官方 `agy acp`。不安装 GPT 中转、Claude CLI、隧道或登录项。网页的「＋新任务」是普通网页会话入口，区别于后台任务、AI 定时、统一主会话及语音；后几项不继承这里的原生默认模型，需要单独配置和验收。只按本节操作，**不要再执行下面的 Claude 快速开始或旧实例迁移**。

### 1. 先做只读检查

使用朋友自己的普通 macOS 账户和 zsh。每个步骤成功再继续；已具备的依赖跳过。不要使用 `sudo` 启动服务，不要复制另一台机器的 `.env`、`data/`、记忆、代理或登录目录。仓库中的开发/合并要求不是安装任务。模型会接收输入，工具可操作本机文件和命令；审批不是系统沙箱。首次建议专用系统账户，不授权个人资料目录或完全磁盘访问。

```zsh
sw_vers -productVersion
uname -m
xcode-select -p
git --version
command -v brew uv codex agy
lsof -nP -iTCP:8848 -sTCP:LISTEN
for p in "$HOME/Apps/vococo" "$HOME/vococo-brain" "$HOME/vococo-workspaces"; do
  if [[ -e "$p" || -L "$p" ]]; then printf '已有路径，请先核对：%s\n' "$p"; fi
done
```

端口检查没输出通常表示空闲。被占用请另选空闲端口，并同步替换后文所有 `8848`，不结束已有进程。**任何目标路径已存在或是链接时，先确认是否续装或升级**，不覆盖、清空或另克隆同一工程。确认工作区和记忆库不在其他 Git 仓库、同步盘内。缺开发工具运行 `xcode-select --install`，让本人完成系统弹窗；缺 Homebrew 请按 [Homebrew 官网](https://brew.sh/) 的 macOS 安装包说明完成，重开终端核对 `brew --version`。若仓库无读取权限请本人授权，勿借其他账号。

### 2. 获取源码与锁定依赖

```zsh
command -v uv >/dev/null || brew install uv
mkdir -p "$HOME/Apps"
git clone --single-branch --branch main https://github.com/chjm-ai/vococo.git "$HOME/Apps/vococo"
cd "$HOME/Apps/vococo" && git rev-parse HEAD
uv sync --locked --python 3.12
.venv/bin/vococo doctor --help
```

记录提交号，帮助中应有 `--native`。确认安装目录正确、依赖成功；缺 Python 可先 `uv python install 3.12`。不要为通过安装而改 `uv.lock`。本节不需要安装测试依赖。

### 3. 两个 CLI 分别登录

**Codex** 优先用 ChatGPT.app 内置 CLI，其次才找 PATH；不要在一个版本登录、用另一个排错。若两处都没有，执行 `brew install --cask codex`。下列命令在同一个终端执行：

```zsh
cx=/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex
if [[ ! -x "$cx" ]]; then cx=$(command -v codex); fi
"$cx" --version
"$cx" login status
```

未登录时让本人在自己的终端运行 `"$cx" login` 并在浏览器授权，之后重查状态。应是 **ChatGPT 登录**，不是按量 API Key。登录者不符先停，不替别人退出。不要读取或提交令牌。参见 [Codex CLI](https://learn.chatgpt.com/docs/codex/cli.md)。

**Antigravity** 需要 CLI，不是 IDE。Vococo 读取 `~/.local/bin/agy`；该位置已有可执行文件直接跳过安装与链接。若仅 PATH 已有可信官方 CLI，先确认绝对路径再建立链接。以下是全新 [Homebrew 安装](https://formulae.brew.sh/cask/antigravity-cli)：

```zsh
brew install --cask antigravity-cli
mkdir -p "$HOME/.local/bin"
agy_bin="$(brew --prefix)/bin/agy"
if [[ -x "$agy_bin" && ! -e "$HOME/.local/bin/agy" && ! -L "$HOME/.local/bin/agy" ]]; then
  ln -s "$agy_bin" "$HOME/.local/bin/agy"
fi
"$HOME/.local/bin/agy" --version
"$HOME/.local/bin/agy" login --status
```

未登录让本人执行 `~/.local/bin/agy login`，回到终端检查 `~/.local/bin/agy login --status` 和 `~/.local/bin/agy models`。不要传递授权码或共享账号。遵守 [Google 官方使用边界](https://antigravity.google/docs/faq/) 和 [ACP 文档](https://antigravity.google/docs/ide/extensions/acp/)。

### 4. 创建最小本机配置（仅全新安装执行一次）

执行前确认本机两个 CLI 已登录，且未设置指向其他账户的 `CODEX_HOME`。不要读出密钥。以下代码只在目标不存在时创建；不要用 `set -x`，不要把生成的访问口令打印到 AI 会话。绝对路径检查或任何命令失败就停，勿重复覆盖。

```zsh
(
  set -euC
  umask 077
  cd "$HOME/Apps/vococo"
  [[ -x .venv/bin/vococo && ! -e .env && ! -L .env && ! -e data && ! -L data ]] || exit 1
  mkdir "$HOME/vococo-brain" "$HOME/vococo-workspaces"
  mkdir "$HOME/vococo-brain/memory"
  printf '# 记忆索引\n' > "$HOME/vococo-brain/MEMORY.md"
  token=$(openssl rand -hex 24)
  [[ ${#token} == 48 ]] || exit 1
  printf '%s\n' 'CLAUDE_SUBSCRIPTION_DISABLED=1' 'CLAUDE_CODE_OAUTH_TOKEN=' \
    'WEB_ENABLED=1' 'WEB_HOST=127.0.0.1' 'WEB_PORT=8848' "WEB_AUTH_TOKEN=$token" \
    'WEB_SHOW_CODEX_NATIVE=1' 'WEB_NATIVE_DEFAULT=codex-native:gpt-6-luna' \
    'AGY_PROXY=' 'AGENT_SKILLS=none' 'VOICE_ENABLED=0' 'REFLECT_ENABLED=0' 'PEOPLE_PROFILES_ENABLED=0' \
    'DANGER_GUARD=1' 'APPROVAL_GATE=1' 'WEB_ALLOW_STDIO_MCP=0' \
    'AI_BRAIN_DIR=~/vococo-brain' 'AGENT_WORKSPACES_DIR=~/vococo-workspaces' > .env
)
```

- `AGENT_SKILLS=none` 让新安装默认不交接 `~/.claude/skills` 下的个人技能，确需使用时由本人在设置页逐项选择授权。不要使用空值（旧版默认全部）。
- `WEB_SHOW_CODEX_NATIVE` 只控制菜单显示，不是安全开关。`WEB_NATIVE_DEFAULT` 只用于新建普通网页会话，可填面板支持的 `codex-native:` 完整型号或 `agy`（第一个可见 Gemini）。型号是否可用取决于本人账号。目标缺失时手动选其他模型，不自动跨供应商。不要把原生 ID 填进 `AGENT_MODEL`。不设这两个新变量，保留原有隐藏与默认模型行为。
- `AGY_PROXY=` 表示不强制代理。需要代理时由本人填可用的 HTTP 代理地址，不带账号密码；不设此变量会兼容旧版 `127.0.0.1:7890`。`VOICE_ENABLED=0` 关闭通话；未配转写密钥时不显示麦克风。空白记忆库可用，不需 Obsidian 或个人模板；未授权的全局画像不会自动发给两家模型。

### 5. 启动、验证和交接

```zsh
cd "$HOME/Apps/vococo"
.venv/bin/vococo doctor --native
zsh deploy/run.sh
curl --retry 10 --retry-delay 1 --retry-connrefused -fsS http://127.0.0.1:8848/healthz
open http://127.0.0.1:8848/
```

自检有错误先处理。未启动前的常驻提醒、缺少可选 `USER.md` 不阻塞。健康接口应有 `ok: true`、非空 `boot_id`，核对 `revision`。**由本人在本机打开 `.env`，将 `WEB_AUTH_TOKEN` 的值填入网页并妥善保管，安装 AI 不索要或回传该值。**

1. 在新网页会话确认默认显示「Codex 原生」，不是「GPT 中转」。经本人同意使用额度后发送“只回复：苹果 27”，再问“刚才的数字是多少？”应为 27。
2. 新建另一个普通会话，切换到「Antigravity」下可用 Gemini，测试“只回复：梨 38”及续问，应为 38。不要用敏感材料。切换已有会话可能把历史交接给新供应商。
3. 确认无在途工作且本人允许后，在安装目录执行 `zsh deploy/stop.sh`，确认端口释放，再执行 `zsh deploy/run.sh`。复查健康接口、`boot_id` 变化、两个旧会话各自的模型和续聊结果。后台常驻不等于开机自启，Mac 重启后手动启动即可。
4. 分项交付：提交号、CLI 版本、访问地址、登录状态、健康检查、两路新对话和重启续聊。真实消息未发、用户还未授权或未验证就标明，不用自检替代实测。

**排错**：缺 Codex 看口令、菜单开关、CLI 路径和型号权限。缺 AGY 看固定路径、登录、代理，以及 `~/.gemini` 中的全局规则、钩子、插件、MCP 等（不兼容时会主动停用；不要清空已有配置，必要时用独立系统账户）。仅在本机检查 `data/logs/vococo.out.log`，排错报告脱敏。升级前备份 `.env`、`data/`、记忆库、工作区及成果，保留旧版本；不要整目录覆盖。此流程不含对外发布、自动升级或后台模型配置。

## 快速开始（Claude 订阅 / 常规模型）

**前置**:Python ≥ 3.11、[uv](https://docs.astral.sh/uv/)、一份 Claude Pro/Max 订阅
(或任意 Anthropic 兼容的第三方端点,见「多供应商切换」)。平台:macOS / Linux
已验证;Windows 未测(常驻脚本走 zsh + launchd,仅 macOS)。

```bash
# 1) 装依赖(uv 推荐;也可 python -m venv + pip install -e .)
uv sync --extra dev

# 2) 配认证(需 Claude Pro/Max 订阅)
claude setup-token            # 生成 sk-ant-oat01-... 令牌
cp .env.example .env          # 把令牌填进 .env 的 CLAUDE_CODE_OAUTH_TOKEN

# 3) 自检 + 开聊
uv run vococo doctor   # 检查配置 / 激活供应商
uv run vococo chat
```

## 配置

全部配置走项目根的 `.env`(从 `.env.example` 复制,已 gitignore)。最常用的几项:

| 变量 | 必填 | 说明 |
|---|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | 是* | `claude setup-token` 生成的订阅令牌(*只用第三方供应商时可空) |
| `VOCOCO_USER_NAME` | 否 | 助理如何称呼你,默认「主人」 |
| `VOCOCO_PERSONA_NAME` | 否 | 助理人格代号(UI/提示文案里露出),默认「vococo」 |
| `AI_BRAIN_DIR` | 否 | 长期记忆目录,默认 `~/AI_BRAIN`;不存在则记忆功能自动跳过 |
| `AGENT_MODEL` | 否 | 默认 `claude-sonnet-5-5` |
| `WEB_ENABLED` / `WEB_AUTH_TOKEN` | 否 | 启用手机浏览器 Web 入口;走公网必设口令 |

其余变量(安全闸、语音、Web Push、多供应商…)在 `.env.example` 里逐条有注释。

人脉扫描的本人姓名及别名可放在 `AI_BRAIN_DIR/people-profile-owner.json`，格式为字符串数组（如 `["本人姓名", "本人别名"]`），不进入代码仓库。缺少文件时使用 `VOCOCO_USER_NAME`；显式空数组表示不排除任何姓名，文件损坏或读取失败时停止处理且不推进相应笔记水位。工作台新数据库默认为空，不再自动导入个人示例任务；已有项目和任务保持不变。

## 设计要点

设计原则、非目标红线、与原版 Hermes 的差异对照见 [REQUIREMENTS.md](REQUIREMENTS.md)
§1–§5;术语与安全模型见 [CONTEXT.md](CONTEXT.md) / [SECURITY.md](SECURITY.md)。

> ⚠️ 订阅令牌只配个人自用;商用/对外必须改回 API key 按量计费。

## 许可

[MIT](LICENSE)。这是个人自用助理框架,fork 后请生成属于自己的凭据
(Claude / VAPID),别把 `.env`、`data/` 提交进仓库(默认已 gitignore)。

### GPT 输出详细程度

现有 GPT 输出详细程度配置继续生效，模型设置页不再编辑这项高级参数。
管理接口 `POST /verbosity` 接受模型和 `verbosity` 档位（`low` / `medium` / `high`，空值使用模型默认）。
保存后下一条消息生效，思考强度不受影响。
所有档位均使用原生 verbosity，不再逐轮追加表达提示；本轮用户明确要求仍应遵循。
旧 SDK transcript 仍含此前的历史提醒，升级不会删除它们；干净对比请新建会话，不要清空所有现有会话。

vococo 使用 Claude Agent SDK，请求通过 Anthropic 兼容端点进入代理。
`CLAUDE_CODE_EXTRA_BODY` 携带 `text.verbosity`，但 CLIProxyAPI 原版的
Claude→Codex / OpenAI 转换会丢弃该字段。仓库提供经过回归测试的兼容补丁：

```bash
bash deploy/patch-codex-verbosity.sh /path/to/CLIProxyAPI
```

脚本只修改代理源码并运行测试，不替换二进制或重启服务；重复执行不会重复打补丁。
脚本要求独立 Git checkout 和可用 Go 工具链，按模块版本选择补丁；上下文不匹配时停止。
支持 v7.2.116（`a88197f845c979132c8978ea223c6af05cc81536`）及 v8 基线
`20c9095cac089c6a8e40554debe4dd8a19d4c14f`，无需为参数透传升级代理大版本。
v7 另外运行新增 executor 出站回归；其全量测试有 3 项上游既存设备指纹失败，不在此脚本范围内。
按代理原有流程构建、部署后，GPT 请求才会收到原生详细程度参数；未部署兼容补丁的代理不再有逐轮提示兜底。
它控制回答详略，不保证固定字数，也不使用输出 token 上限截断回答。

验证（不需要真实模型密钥）：

```bash
uv run pytest tests/test_verbosity.py tests/test_verbosity_wire.py tests/test_client_pool.py -q
```

`test_verbosity_wire.py` 使用真实 SDK/CLI 向本地 HTTP 服务发请求，验证最终请求参数，
不访问真实 GPT。代理补丁自带 Go 测试，验证最终 Codex Responses 的 `text.verbosity`
和 OpenAI Chat Completions 的顶层 `verbosity`，不向其他模型透传。

### GPT 思考摘要与真实效果测试

现有思考摘要配置继续生效。管理接口 `POST /reasoning-summary` 接受模型和 `summary` 档位
（`auto` / `concise` / `detailed` / `none`，空值使用模型默认）。
它只控制返回的摘要文字，不控制最终回答长短，也不会关闭模型思考；简单问题可能没有摘要。
设置保存后下一轮生效，修改摘要不会改动思考强度或输出详细程度。

上面的 `patch-codex-verbosity.sh` 现在同时应用两个补丁：详细程度透传 + 摘要档位保留。
已打过旧补丁时直接重跑脚本即可。摘要仅由 Codex Responses 链路支持；
普通 OpenAI Chat Completions 不提供这个摘要选项。关闭时 vococo 发兼容标记
`reasoning.summary: null`，代理将其转成省略字段，不把 null 发给 GPT。

真实模型效果测试（会使用本机现有 Codex 订阅额度，不打印或保存认证令牌）：

```bash
uv run python scripts/eval_gpt_output.py --model gpt-6.1-sol --repeats 2 --output /tmp/gpt-output-comparison.json
```

测试共 26 次请求：3 道问题 × 3 档详细程度 × 2 次重复，加 4 档摘要 × 2 次重复。
每组只变一个参数，不加固定字数要求、不设置输出 token 上限。记录模型与参数回显、
完整回答和摘要、去空白字符数、用时及 token 用量；失败或截断的回答不会计入有效样本。
结果是同名 JSON + TXT 文件。此测试直连原生 Responses，不能替代部署后 vococo 的端到端验证；
小样本不能保证每个问题的低档回答都更短，空摘要也不能证明摘要详略控制有效。
