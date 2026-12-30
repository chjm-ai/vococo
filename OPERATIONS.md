# OPERATIONS.md — 运维坑 & 排障速查

> 从 AGENTS.md 拆出来的详细版:AGENTS.md 只放"做什么/别做什么"的一句话索引,
> 这里放完整背景、踩坑细节、命令示例。改代码前先看 AGENTS.md,遇到具体问题再来这里查。

## 安全模型细节

三档表(block / escalate / allow)的唯一维护处在 [AGENTS.md](AGENTS.md)「安全模型」
(每个 AI 会话必读的那份);概念定义见 CONTEXT.md「危险分级 / 审批闸 / Hard Guard」。
判定逻辑在 [tools/danger.py](vococo/tools/danger.py),经 PreToolUse hook 生效。
本节不复述表格——之前两处各存一份,规则改动时必然漂移。

## 运维坑(踩过的,别重犯)

- **worktree 会话**:Web 端每个项目会话跑在独立 git worktree + 分支,根治互相抢分支。改动提交后合回 main 生效。
- **合回 main 用 `zsh deploy/merge-main.sh`**(只合并,不重启)。worktree 里 `git checkout main` **永远**报 "main 已经被工作区使用"(exit 128,main 被主仓库工作区占用)——已有 7 个会话踩过,别再试;脚本自带预检(未提交/主仓库脏/不在 main)和冲突自动 abort。
- **重启 serve 只有两条正路**:vococo 会话内(改自身代码)用 `restart_self` 工具;外部会话/终端跑 `zsh deploy/restart.sh`。**禁止手搓 pgrep/kill 流程**——sandbox 里 pgrep 静默为空,曾诱发模型虚构"重启成功"(2026-07-06);汇报重启结果必须引用脚本/工具输出里真实出现的 PID。
  - **合并后要重启验证,走两步法**:先 `merge-main.sh`(不带任何参数)完成合并,再调 `restart_self` 工具。后者有"遗书+还魂"自动续聊验证闭环,重启完自动回到当前会话继续验证;`restart.sh` 是硬杀重启,没有还魂,会打断正在生成的回复,**AI 会话内禁用**。
  - **自动重发不是还魂**：网页手动发送且已登记的 Claude SDK 轮次被强制重启中断后，服务端从发送队列取原提示词和附件，在同一会话自动重发一次，无需打开网页。包括聊天或语音派出的独立会话里，用户后来从网页发送的追问；不重跑原派单、跨会话指令、定时或子任务。重发不继承完全访问权限。原轮保留；已完成、手动取消、已重发又中断、模型/供应商/上下文变化的轮次不自动重发。重发不继承旧审批，提醒先核对上轮可能已完成的外部操作。未领取的消息继续正常投递；旧版无登记的中断项、原生或自研模型及后台任务不追溯重发。
  - `merge-main.sh --restart` **已于 2026-08 移除**(理由同上,它内部调的就是硬杀的 `restart.sh`)。现在传这个参数脚本会直接报错退出并提示两步法,见 [deploy/merge-main.sh](deploy/merge-main.sh) 开头。旧会话若照冻结的旧指引去传 `--restart`,请按报错改用两步法,**别把这个报错当 bug 去私改脚本**(2026-08-04 踩过)。
- **别误杀原版 hermes**:本项目配置在 `~/.vococo/`,**刻意独立于**原版 Hermes 的 `~/.hermes`,两者互不干扰。重启只动 vococo 自己的进程。
- **记忆唯一主库**:记忆实体文件只存在 AI_BRAIN 主库,`.claude` 项目侧全是软链;**禁止**在 Claude Code 项目记忆目录新建实体文件(会成孤本)。
- **editable 安装 + worktree**:`pip install -e` 会让 worktree 里的改动被主仓库的已安装包屏蔽,调试时用 `uv run` 从当前目录跑。
- **换过 `claude setup-token` / 别处重新登录后,必须同步更新 `.env` 的 `CLAUDE_CODE_OAUTH_TOKEN` 并重启**:同账号签发新令牌会吊销旧的,不同步就把服务的官方模型通道掐了,而且**失效是静默的**(日常对话走第三方、后台任务自动回落)。详见下方「订阅令牌」一节。
- **假死看门狗**([gateway/watchdog.py](vococo/gateway/watchdog.py)):run.sh 只兜"进程退出",兜不住"活着但事件循环卡死"(2026-07-21 假死 70 分钟,全靠系统超时运气恢复)。现在循环无响应 30s → 全线程堆栈写入 `data/logs/watchdog.log`(排查卡点看这里),180s → 自杀退出码 70 交 run.sh 拉起。阈值可用环境变量 `WATCHDOG_DUMP_SEC`/`WATCHDOG_EXIT_SEC` 调。

## 飞书绑定能力与上线验收

- **定位和局部编辑**：先用 `fetch` 的 `with-ids` 读取标题、章节或相邻块，拿到 `revision_id`。删除用 `update` 的 `block_delete`（不传 `content`）；替换用 `block_replace`（只接收 Markdown）。两者都必须给一个真实 `block_id`，或同一父节点下连续的首末 ID 和最新正整数修订号，写后读回验证。真人网页及其同 Agent 网页目标使用可写绑定时不另弹确认；其他能执行的来源仍走单次确认，超时不补发旧操作。不要拿 `0`、`-1` 或整篇 `overwrite` 当局部删除方案；旧版本冲突应先重读，不要盲目重试。
- **按绑定直接执行**：所有 Agent 的真人网页轮次使用可写绑定时，宿主已核验的文档、工作表和多维表格操作统一免逐次确认，包括整篇覆盖、全局替换、清空格值、关系字段修改、排版、建表和建字段。执行前复核来源与账号并留审计。真人启动的同 Agent 持续目标仍受原任务范围、补空和防重约束，不能借此清空或改写关系字段。批量更新使用 `{"update_records":{"rec记录ID":{"字段名":"新值"}}}`；无效矩阵格式直接提示修正。覆盖前注意资源和评论可能丢失；任务若要求只补空字段，仍须写前读表。
- **指定附件移除**：免批范围与指定块删除相同，且必须有 Base、表、记录、附件字段和具体 `file-token` 标识；不用名称猜附件，不清空整个字段。其他能执行的来源或非精确目标仍走原有单次确认。
- **边界**：无人值守的定时任务、语音和普通后台派单沿用原来源权限；未核验的新格式、适配器改写实际参数或此前已被搁置的目标写入不自动免批。只读绑定、受限来源不得借免批扩大权限；分享、改权限、整份资源删除、任意 CLI/文件和资源型富文本替换仍不开放。
- **发布前按业务流程回归**：分别验证多账号选错时拒绝、文档定位→小范围编辑→读回保留相邻块、MP4 图片使用授权文件和正确审批、以及 Base 解析→读数据→记录写入/附件。测试至少覆盖前台和派发任务各一条路径。生产写入验收只能用明确授权的测试文档或表，不在业务文档试删；没有测试目标时记明只验读链路和模拟写入。
- **定位故障先分层**：先查 `/healthz` 的 `revision`，再看同会话工具是否暴露所需参数、Agent 绑定和飞书实际权限、文件是否授权、写入回执和读回。不要用浏览器或改走 Bash 掩盖受控入口缺项；上游新增能力先把参数和副作用归类，再接进一个受控入口，不把全量工具定义塞进对话。

- **持续目标漏掉表格链接**：优先用本轮明确链接或同会话已核实的唯一表。没锁表时先只读定位与核对；若真实写请求返回 `goal_scope_missing`，或操作意图待确认（`goal_write_intent_unconfirmed`），保留目标并暂停。原会话回复「继续」后，只有宿主证明定位、读回与拟写是同一表和登录身份，才提供范围确认卡。多个候选不猜；已锁定的表不换掉。确认只恢复该表的空项回填或空附件栏追加，不等于账号扩权。
- **不要把范围错误说成账号没权限**：`account_read_only` 是绑定只读；`goal_scope_mismatch` 是目标范围不符；`goal_data_protection` 是数据保护；`approval_not_granted` 是审批未通过；`wrong_route` 是工具入口不匹配。用 `inspect_sessions.py show --events` 看原会话的真实工具回执；定位成功不等于写入成功，验收以原表实际写入及读回为准。

## 飞书独立发布与回退

- 第一次部署宿主桥接需安全重启。之后仅修改 `vococo/lark_worker/` 下 `documents.py`、`tables.py`、`__main__.py` 的命令、参数或菜单，定向测试、独立评审、按原流程合入本机 main 即生效，**不要为此重启宿主**。发布会影响所有账号，不能跳过评审。新增文档参数走 `document_options`，表格继续走 `table_command` 和 `table_options`。不要在开关文件中写代码。
- 普通命令：主仓每次调用固定 `refs/heads/main:vococo/lark_worker` 的 Git 树，从同一版取上述三个文件，独立 Python 短进程校验并生成请求；宿主自己维护权限判断、固定回读和直通校验，不导入独立代码，也不加载工作区未提交的版本。开发 worktree 和非 Git 安装包用随包版本，不跟随主仓。子进程不传账号、凭据环境或附件原件；它不是不可信代码沙箱，只允许合入已评审代码。
- 批量导入：`vococo/lark_worker/imports.py` 单独按 main 的文件版本取快照。启动请求内的预检、审批、整批任务共用一版；独立预检只代表当时版本，新的启动重新预检，已运行任务不换版。通过标准输入输出交换受限动作及清单所需字段、附件标识和大小，不传本地路径、图片或命令行。宿主从授权清单构造实际写入，拒绝改目标、覆盖非空字段、重复图片和伪造回执。
- 批量验收：在同一个 `/healthz` 的 `boot_id` 下，核对 `base_import_preview.preview_worker_version` 等于 `git rev-parse main:vococo/lark_worker/imports.py`，不要用普通菜单的树版本代替。`base_import_status.import_worker_version` 是该任务启动时的版本，旧任务可能为空。回退只还原对应执行器文件，走测试评审和合入；坏版本不重放写入，状态查询不依赖执行器。
- 验收：原会话查 `table_capabilities`，`worker_version` 须等于主仓 `git rev-parse main:vococo/lark_worker`，`worker_protocol` 为 1；对照 `table_commands`、`document_operations` 和 `/healthz` 的 `boot_id`，再执行一次获准的真实只读操作。宿主 `revision` 不一定等于最新 main。已提交审批的请求使用原来的参数，不重新生成，不重放写入。
- 错误版本、Git 取版失败或超时会阻止本次调用，不降级到未提交代码。回退：在隔离分支只还原适配器目录到已验证版本，复测、评审并合入主线，再查版本和真实读操作；不要重置整个主仓。若写入结果不明，先读回，不自动重试。
- 新写入格式不继承旧直通权限，仍需可写绑定及单次审批。账号、审批、持续目标、附件安全、宿主协议及新媒体类型属于宿主边界，改变它们仍须集中发布。官方 CLI 仍由宿主在身份复核与审批后串行启动。

## 飞书多维表格清单导入

- 使用 `lark_document` 的 `base_import_preview`、`base_import_start`、`base_import_status`，传同一 `profile`、`manifest_path`。仅原真人网页会话可启动；可写绑定通过来源与身份复核后免逐批确认，重启后的自动重发不能启动导入。审计记录账号、目标表和清单摘要；模块只给已有行补空白、追加附件，不创建记录或覆盖已读到的非空字段。
- JSON 须含 `base-token`、`table-id`、`key-field`、`rows`（产品编号 → 字段对象）、`images`（每项 `sku`、`field`、`file`、`sha256`）。图片 `file` 相对清单目录，摘要是原文件 SHA-256。`verified-token` 仅用于已有人工核验的附件映射，启动时检查该附件仍在对应格，不能在多个条目复用。
- 不按图片张数设总上限。清单限 4 MiB，单图仍按已有授权、格式、像素和 20 MiB 限制。明细按记录数和编码字节分批，附件串行提交，独立于聊天轮次，最终读回。飞书未提供本流程确认过的条件写操作；执行期间请暂停编辑目标表的产品编号和本次涉及的列。
- 使用官方 CLI 与原绑定身份，不能用终端绕过。本机回执保存在私有 `data/lark-import/`；同表不并发导入。服务重启不自动恢复，请在原真人网页会话用同一清单重新发起续跑。结果不明确会锁住该目标的批量导入，禁止换会话或换清单重传；当前没有自动解除入口，须由维护者对账后处理。
- 批量桥接首次加载或改宿主协议、安全边界才需在批准的维护窗口重启，确认无进行中的会话及导入。之后只改 `imports.py` 的分批、顺序、断点匹配、重读及终验策略不重启。执行进程由宿主管理，不能跨宿主重启继续运行。上线验收先只读预览，再用已授权的小批量样本核验，最后执行实际清单；未线上验证前不宣称吞吐提升倍数。

## 多维表格可选能力

- 绑定飞书账号的会话可调用 `lark_document(operation="table_capabilities")`，查询当前开放的操作、参数和账号的只读／可写绑定。菜单查询本身不会连接飞书；执行表格操作时照常核对登录身份和飞书访问权限。
- 首次部署此功能需要加载新代码。此后由实例维护者在**运行中的服务主仓** `data/lark-table-extensions.json` 配置一份 JSON 字符串数组，例如 `["base.view-list", "base.view-get"]`。这两个操作分别列出视图、查看视图详情，默认关闭；原有表格操作不受影响。
- 先在同目录写好临时文件，再原子替换配置；下一次查菜单或调用即读取新配置，不重启、不另开会话。查菜单的 `extension_status`：`active` 已加载、`default` 未配置、`invalid_using_previous` 配置有误且仍用当前进程上次有效清单、`invalid_using_defaults` 配置有误且只用默认项。要主动关闭全部扩展时写有效的 `[]`，别靠写坏配置停用。
- 配置只选择预先审核过的只读操作，不能写任意命令、参数或权限。不新增账号权限、写入审批或本地文件访问权限；新执行机制仍需代码评审。不要把有效的生产配置存进 Git。

## 外置工作区（macOS，可选，默认不启用）

- 服务、数据库、会话锁、项目主仓、开发项目的 `data/worktrees`、业务 Agent 的默认目录和所有旧工作区留在原处。不要替换 `AGENT_WORKSPACES_DIR`，也不要把整个工作区改成软链接。
- 维护窗口内先确认备份可用、无任务或导入在途。用 `diskutil info /Volumes/卷名` 核实外接 APFS、可写和卷 UUID；在该卷创建专用空目录 `VococoWork`，不要使用已有的历史资料目录。内置盘 `data/workspace-volume` 和 `data/workspace-volume.json` 初始均不存在。首次启用时离线建目录（仅服务账户可写），将目录内 `mode` 文件写为 `conversations`，再在目录外创建不可随模式切换替换的身份文件 `data/workspace-volume.json`，格式为 `{"mount":"/Volumes/卷名","uuid":"实际卷 UUID","state_inode":123}`，其中数字须取 `stat -f %i data/workspace-volume` 的实际值。两者须成对备份，缺失任一项或目录被替换会拒绝分配。不能在服务运行中先建空目录或手改归属记录。
- 先用 `conversations` 试新建会话的中立目录；用原路径确认旧会话和文件交付。再经确认改为 `all`，让新业务会话首次准备的 Git 副本落到外盘（不改变 Agent 主目录）。验证 `git worktree list --porcelain` 的 `locked` 标记和未提交内容复用。外置工作树只列清单，不自动解锁或回收。
- 断盘、同名错盘或只读时，已绑定工作区禁止回落到空目录。新会话可在内置盘建立救援入口，接回后仍走内置盘。外盘断开前须先停止相关写入、正常推出；挂载校验不能保护已经运行的第三方进程或未刷盘的数据。工作盘不是备份，另行保全未提交内容。
- 暂停新分配时仅将 `mode` 改为 `off`，保留卷名、UUID、全部 `.route` 和锁。归属记录包含目录身份，不可直接覆盖、改名或把同名空目录当作原目录。失去配置、重新格式化或需要回退到不认识双根的旧版前，先停写并人工核对双方目录及 Git 登记；不能只回退程序。未启用过的环境无需配置。

## 会话工作树自动回收

- 归档只记录开始时间，不立即删目录。恢复会话或继续运行会取消归档；再次归档从头计时。归档带改动的开发工作树或待巡检的业务工作树前，会提示到期回收风险。升级前已归档但没有时间的会话，从升级后首次读取数据库算起。
- 现有巡检在服务启动约 60 秒后运行，此后每 24 小时运行。归档满五天的标准开发工作树及 `~/vococo-workspaces/.repositories/` 下的受管 Git 工作树，复核通过才回收；开发工作树还要求文件和 Git 历史已稳定五天。保留会话、原仓库和会话分支；以后需要写代码时按需重建。
- 归档满十天仍未回收的受管工作树，确认归属且未被占用后，直接删除副本，不做备份，不要求可重建。未提交改动、只在副本里的本地配置或素材会一并删除。会话、原仓库和已提交的会话分支保留。已归档的会话仍按原归档时间计算，无需重新归档。
- 正在运行或排队、可续跑的关联评审、有打开文件的进程、未结束的 Git 操作，一律保留。遇到嵌套仓库、挂载点、旧式完整克隆、初始化残留、非标准路径或找不到会话的副本，只列清单。删除聊天会先记录保留位置，不视为授权清空目录。
- 回收与执行共用租约，目录移开后再复核。最近一轮结果写入 `data/repository-cleanup.json`。回执的字节数是目录占用估算，不保证等于磁盘可用空间的变化。

## 旧图片副本养护

- 默认关闭。实例维护者创建普通文件 `data/image-copy-cleanup.enabled` 后，服务的每日存储养护才执行；移开该文件即可暂停移入和到期清除。回执见 `data/storage-maintenance.json` 的 `image_copies`，有变动或失败才通知（未开启推送时看日志）。
- 从服务主仓执行 `python3 -m vococo.core.image_copy_cleanup --data "$PWD/data"` 只预览；加 `--apply` 且实例已启用才手动执行一次。转移不会立即释放空间。
- 只处理落盘满 30 天、所有会话的图片附件字段均无引用、且作品库原件逐字节相同的生图副本。不清作品库、聊天正文、已登记的聊天媒体或下载快照。旧正文直接写出的本地文件路径可能失效。
- 回收区 `data/image-copy-trash/<移入时间>-<随机串>/<原文件名>` 至少保留 14 天。到期仍要求原件存在且内容一致；核验失败就保留。恢复时先移开启用文件，再用上面的命令加 `--wait-stopped` 等待本轮清理结束。核对原路径无同名文件后，把副本移回 `data/images/`（不要覆盖已有文件），更新其修改时间以免下次立即回收；确认无误后可继续养护。

## 聊天下载件养护

- 实例维护者启用 `data/artifact-retention.enabled` 后，沿用现有每日存储养护处理 AI 交付的压缩包、代码、文档、表格和 HTML 快照。历史快照按所属回合时间算，新快照按交付时间算；不处理用户上传、视频和图片附件、作品库、已发布网站或原工作文件。
- 满 30 天且未标长期保留的下载件显示「已过期」，停止预览与下载。至少 14 天后才清除快照内容；在这之前可以从卡片「恢复并保留」。执行中及待重启恢复的回合不处理。移开启用文件可暂停后续巡检，不会恢复已经过期的卡片。
- 只清除 SQLite 中的快照字节，保留聊天正文、文件名和卡片。每轮清除不超过 128 MiB，回执见 `data/storage-maintenance.json` 的 `artifact_retention`。数据库会复用空闲页，但不会自动缩小；需要缩小文件时另行安排维护，不在线强制压缩。

## 订阅令牌(CLAUDE_CODE_OAUTH_TOKEN)

官方 Claude 模型的**唯一**认证来源是 `.env` 里的这个长效令牌(`claude setup-token` 生成),
**不是**本机 `claude` 的登录态。原因见 [core/agent.py](vococo/core/agent.py) `_turn_env()`:
config 启动时已把令牌从父进程 `os.environ` pop 掉,CLI 子进程只认这里显式注入的那份。
所以「我终端里 `claude` 跑得好好的」跟「服务能不能用官方模型」是两件独立的事。

**订阅账号已封锁/不再使用**:`.env` 里保留 `CLAUDE_SUBSCRIPTION_DISABLED=1`、
`CLAUDE_CODE_OAUTH_TOKEN` 那行注释掉即可。此时服务照常启动(不再因缺令牌起不来),
令牌探活与「令牌已失效」推送全部跳过;官方模型会话实际调用会报认证错(预期内)。
(2026-11-14 起生效:订阅账号 cloud 被封。)

**纪律:任何时候重新跑 `claude setup-token`、或在别处重新 `/login`,都必须同步更新
`/Users/wesley/Repos/vococo/.env` 并重启服务。** 同账号签发新令牌会**吊销**旧的,不同步
就等于把服务的官方模型通道掐了。

**换令牌流程**(整套要在有浏览器的环境里做,`setup-token` 是交互式 OAuth):

1. `claude setup-token` → 浏览器授权 → 拿到 `sk-ant-oat01-...`
2. 替换 `.env` 里 `CLAUDE_CODE_OAUTH_TOKEN=` 那一行
3. `uv run vococo doctor` 确认探活通过
4. 按上面的两步法重启(`merge-main.sh` 若有改动,再 `restart_self`)

**为什么失效很难被发现**(2026-08-16 踩过,静默了五天):官方模型是唯一踩这个令牌的
路径,而日常对话默认走设置页的第三方端点(当时 `web_default_model` 是 Kimi),后台任务在
[core/task_runner.py](vococo/core/task_runner.py) 里还会自动回落 DeepSeek——三条路都绕开了它。
当时 `doctor` 也只判断令牌非空就报 ✅,纯假阳性。现在 `doctor` 会实打实发一个
`max_tokens=1` 的请求验活(`providers.probe_subscription_token`),401 直接报 ❌。

排查时认准服务端原话:`OAuth access token has been revoked` = 被吊销(多半是别处签了新令牌),
跟自然过期不是一回事——`setup-token` 令牌有效期约一年,几天就失效基本都是被顶掉的。

## 省上下文:每轮固定注入的三笔开销

system prompt 的 append 块 + skill 描述是每轮都进的固定成本,长会话里被 prompt cache 兜着不显眼,
但一直占着上下文窗口。2026-08-13 清过一轮,别再把这三笔加回来:

- **别重复注入 SDK 已经注了的东西**。`core/prompt.py` 现在会检测两处:①项目 `CLAUDE.md` 是
  `AGENTS.md` 的软链(本仓即如此)→ 跳过 `<project_guide>`,SDK 读 CLAUDE.md 时已注过;
  ② `~/.claude/projects/<slug>/memory/MEMORY.md` 软链到 AI_BRAIN 主库 → 跳过 `<memory_index>`
  全文,只留一句指针。两处合计曾每轮白烧约 6.5k token。判定都以 `realpath` 相同为准,
  不是同一份文件照旧注入,不会把索引弄丢。
- **显式 Git 项目自动加载 coding Profile**:`data/web_settings.json` 的 `skill_profiles.coding`
  是编码 Skill 白名单。用户明确选择的目录或后台任务显式 cwd，只要自身或父目录含 `.git`
  （主仓 `.git` 目录、linked worktree 的 `.git` 文件均可）就自动命中；不再维护项目路径白名单。
  普通聊天即使运行时回退到 vococo cwd 也仍走全局 `skills_enabled`。每个 skill 的 name+description
  都逐字进 system prompt，目前没有设置页 UI，直接改 JSON；改完下一轮生效(设置每轮重读)。
- **外部 MCP 按任务加载**:外部 server 的 `enabled` 只是总开关；日常不挂。明确查询/操作
  Lemlist、DataForSEO 或 GA4 时才为该轮加载相应 server，短时「继续」可续接；`set_external_mcp`
  的手动开关只作用当前会话。禁止恢复旧的“关键词命中后持久化开启全部 MCP”逻辑。
- **`_INJECT_MAX_CHARS`(prompt.py)是截断保险丝,不是目标值**:MEMORY.md 长过它就静默截尾,
  最新沉淀的记忆刚存就从索引里消失。上调前先看看是不是又有重复注入可以砍。

## 国内中转入口(cn-tunnel)

国内访问走 Cloudflare 会落到海外边缘(实测 colo=AMS),打开重会话要 1.5~3s;经国内服务器中转只要约 0.2s。
链路:本机 Web 端口 → SSH 反向隧道 → 国内服务器 `127.0.0.1:18849` → 服务器 nginx(https)反代出去。
原 Cloudflare 入口照常可用,两条并存。

- 安装/卸载:`bash deploy/cn-tunnel.sh install <ssh主机别名>`;`status` / `logs` / `restart` / `uninstall` 同 launchd.sh 用法。
- 服务器侧 sshd 要配 `ClientAliveInterval`,否则本机断网重连时,旧转发还占着端口,新连接会反复失败(见脚本头注释)。
- 隧道断开时入口返回 502,先看 `bash deploy/cn-tunnel.sh logs`。

## 共享记忆库体检

- 原地复用 `REFLECT_ENABLED`、`REFLECT_CRON`、`REFLECT_TARGET`，不新增 cron/launchd/OpenClaw 调度；旧的「main 最近 80 轮」复盘已移除。既有实例定义登记到 `~/ai-automation/tasks.yaml`，执行仍由 vococo 内置 `_reflect` 承担。
- 输入仅为 `AI_BRAIN/MEMORY.md`、`memory/**/*.md`，包含各项目记忆和历史归档；不读会话数据库或模型会话历史。允许 AI_BRAIN 根目录为软链，库内软链、读取失败、超大文件会报未完成，不把缺失当无问题。
- 每次检查全部文件的精确重复、标准索引 Markdown/箭头链接和注入长度；不检查外部 URL、非标准引用或真实服务状态，不能据此断言所有引用有效。
- 语义审计每次轮巡约 60,000 字符正文，长文按行分段，不截尾；全局索引同时提供作对照。不同批次正文并未全面交叉比较。模型使用现有默认供应商，严格隔离、无工具/技能/MCP/自动记忆/历史，只能给建议。报告原文引用逐条核对路径、行号及内容；冲突/重复仍须两处不同位置的依据。
- 不合格候选合并补证一次（最多追加一次模型调用），只允许补证据，不能降低类型标准或改写结论。首次审计 180 秒、补证 90 秒触发取消；仍需等待既有 SDK 中断和断连清理，不是严格的墙钟耗时上限。这里不强行跳过清理，避免留下运行中的模型子进程。单条校验或补证失败不丢弃已合格的语义结果和结构检查结果；模型整体失败也保留结构检查，明确报告「部分完成」。没有通过核验的候选不作为记忆问题输出。
- `data/memory-audit.json` 保存轮巡位置、当前内容版本的覆盖统计、本轮 findings、未完成原因 `incomplete` 和已通知的问题指纹，不复制整库正文或存储不合格候选。无新增问题且完整完成时静默（不代表零模型调用）；部分完成仍保存合格结果和通知指纹，但不推进游标、不新增本批完成覆盖，同版本的历史成功覆盖保留，下次重新审计本批。持续补证失败仍会阻塞本批轮巡并提醒，不伪装完成。记忆读取失败仍整轮失败，不保存新的进度；同一合格问题不反复通知。
- 所有建议均待确认；日期更新不代表事实更正确，历史归档与现行结论不同也不直接判冲突。审计绝不自动修改、合并或删除记忆。

## 排障:查会话

会话数据在 `data/state.db`(SQLite,`turns`/`session_meta`/`projects` 三张表,见 [session_store.py](vococo/memory/session_store.py))。别再手写 SQL 或翻 `~/.claude/projects/`——用 [scripts/inspect_sessions.py](scripts/inspect_sessions.py):

```bash
python3 scripts/inspect_sessions.py list                        # 列出所有会话(key/标题/轮数/最后活跃/模型/是否有worktree)
python3 scripts/inspect_sessions.py list --platform web --project <关键词>
python3 scripts/inspect_sessions.py show <session_key> -n 20     # 看某会话最近 N 轮(--all-history 含 /new 前的历史,--events 带工具调用时间线)
python3 scripts/inspect_sessions.py search "关键词1 关键词2"       # 跨会话关键词检索
python3 scripts/inspect_sessions.py projects                     # 项目 hash → 路径
python3 scripts/inspect_sessions.py sdk <session_key>            # 解析该会话对应的 claude CLI transcript(~/.claude/projects/.../*.jsonl)路径
```

⚠️ 在某个项目会话的 worktree 里跑本脚本,默认路径解出的是**这个 worktree 自己的空库**,不是真实数据——真实库在跑 `serve` 的那个主仓库下,用 `--db ~/Repos/vococo/data/state.db` 显式指定(或你实际部署的路径)。
