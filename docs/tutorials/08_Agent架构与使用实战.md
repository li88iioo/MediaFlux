# Media Agent：架构、配置与使用实战

> 核对日期：2026-11-17。本文描述当前源码的实现；实际部署能力取决于镜像版本。完整 SDK 方法、风险等级和操作边界见 [Agent 工具与能力参考](09_Agent工具与能力参考.md)。
>
> **工具已注册 ≠ 外部服务已配置 ≠ 本次请求一定成功。** 模型负责理解和选择，真实结果由领域服务提供；写入受后端确认机制约束。

## 1. Agent 在 MediaFlux 中的位置

Media Agent 是现有媒体业务的自然语言入口，不是第二套下载器、整理器或媒体服务器。可以通过 Web 的 `/agent` 页面或 Telegram 使用。

它适合把多个已有能力组合起来，例如：

- 查询媒体库数量、某个媒体库的剧集数、最近播放、继续观看和缺集情况。
- 从自己的库中筛选未看作品，结合题材与显式偏好推荐，并返回可用的媒体详情链接。
- 查询电影人的作品列表，批量比对本地收录情况，避免逐片调用耗尽预算。
- 搜索资源、选择版本、预检下载或分享转存，确认后提交并续查进度。
- 管理 RSS 规则订阅、媒体追更订阅、整理策略、STRM 同步与伴随元数据队列。
- 浏览光鸭目录，规划复制、移动、改名或移入回收站；查询回收站和分享，生成高风险操作预览。
- 查询运行活动、跟踪任务、检查可撤销范围，或按单独授权复核识别候选。

模型可以在会话工作区运行普通 Python 或 Shell（`agent.run_code`），使用标准库、子进程和文件完成分页、筛选、统计。`/work` 的资料跨调用保留；超出展示长度的 stdout/stderr 保存为文件，可以继续读取。脚本失败会返回实际退出码和错误，模型可直接修正重试。

每次命令的临时目录 `/tmp` 最多使用 64 MiB。每个会话的工作文件、命令输出和 SDK 请求响应合计限 256 MiB、4096 个条目。宿主在启动前、运行中和结束时检查用量，发现超限会停止命令并保留已有文件。可新建会话继续工作，或在确认不再需要旧文件后重置原会话。运行中两次检查之间，用量可能短暂超过阈值；部署需要严格磁盘上限时，可为工作区所在卷设置文件系统配额。

业务调用使用 `from mf import watchlist, library, media, resources` 或 `mf --help`，直接复用 MediaFlux 服务。脚本可查询媒体、完整排期、资源、云盘和运行活动，也可调用收藏修改、批量下载与云盘文件变更；业务写入经过同一套预检、冻结与回执链路，按方法声明决定是否交互确认。脚本遇到确认卡时结束，确认后只执行卡中的操作，不重放脚本。

`/skills` 提供内置流程文档。当前任务资料保存到 `/work`；已验证、可复用的方法使用 `mf.skills.save` 保存，下一会话可通过 `list/get` 查阅，`restore` 可恢复历史版本。更新时传入读取的 `revision`，避免覆盖并发修改。普通会话重置会清理工作文件但保留长期技能；技能按身份隔离，正文按需读取。主机凭据和正式媒体目录不会挂进工作区，工作区也没有任意网络访问权。

源码开发与 Docker 部署使用同一套 Bubblewrap 隔离子进程：源码可由普通用户执行 `python mediaflux.py start`，生产仍只有一个 MediaFlux 容器，不启动额外 Agent 服务、不调用 Docker API。Linux 需安装 `bubblewrap`、`libseccomp2` 并允许用户命名空间；Docker 使用仓库 Compose 中的沙箱配置。主进程无需 root，模型代码在独立用户、PID、文件和网络命名空间内运行，丢弃全部 capabilities，再应用 seccomp 与资源限制。SDK 使用私有请求/响应文件，工作区原有 `/work`、`/output`、`/skills` 路径保持。

运行依赖或系统权限不足时，Agent 会在模型调用前说明原因，不退回无隔离执行。可运行 `python tools/agent_doctor.py --json` 检查实际隔离进程能否启动；该检查不调用模型或业务服务。旧 root 执行器生成的工作资料与完整输出保留，只退役旧运行文件；切换服务账户前需由管理员迁移 MediaFlux 自有数据目录的所有权。不同 NAS 内核与宿主安全策略仍需实际验证，不能仅凭版本号保证可用。单次命令默认 120 秒、最长 600 秒，停止会清理整棵执行进程树；SDK 请求上限 4 MiB，响应保持完整。

排错时，Web 登录身份还可使用只读诊断：在运维表上执行受限 SELECT（凭据列与私有会话表不可读）并检索最近 14 天运行日志。

## 2. 启用与配置

### 2.1 最小配置

在「设置 → Media Agent」中：

1. 开启 Media Agent 总开关。
2. 填写 API Base URL、模型名称及服务要求的 API Key。
3. 选择接口协议；不确定时先使用自动模式，再用页面的连接测试核对工具调用、流式输出等能力。
4. 按模型实际支持的容量填写上下文窗口，保存后再发起新对话。
5. 按需求配置光鸭、Jellyfin/Emby、qBittorrent、TMDB 或资源站。没有配置的业务不会因为开启 Agent 自动变得可用。

| 配置项 | 作用 |
|---|---|
| `AGENT_LLM_ENABLED` | Media Agent 总开关，默认关闭；AI 回退、主动复核、TG 和后台巡检还需各自启用。关闭父级保留子项配置，但子功能不生效；历史 `AGENT_ENABLED` 已退役 |
| `AGENT_LLM_API_URL` / `AGENT_LLM_API_KEY` / `AGENT_LLM_MODEL` | 模型服务与凭据；不要把 Key 粘贴到聊天中 |
| `AGENT_LLM_PROTOCOL` | `auto`、`responses`、`chat_completions` 或 `anthropic_messages` |
| `AGENT_LLM_CONTEXT_WINDOW_TOKENS` | 默认 `128000`，可配置范围 `16384`–`2000000`；不是要求模型输出这么多 Token |
| `AGENT_LLM_TIMEOUT_SECONDS` | 模型请求超时配置；不是下载或整理后台任务的总时限 |
| `AGENT_LLM_REASONING_EFFORT` | 推理强度，默认留空不发送；多步查询与规划建议设为 `medium` 或 `high`。思考 Token 计入输出额度并增加耗时，模型不支持时连接测试的工具调用项会失败 |
| `TG_AGENT_ENABLED` | Telegram 侧 Agent 开关；还需要 Bot 配置及身份授权 |

`auto` 模式的协议尝试不等于另起一个业务路由器。无论使用哪种模型协议，业务决策仍在同一个 Kernel 工具循环中。

**把上下文窗口填得更大不会扩大模型的真实能力。** 应不高于服务商为所选模型实际提供的上下文容量。Kernel 会先裁剪完整历史回合，再压缩当前工具结果；仍超预算时停止，而不是发送明知超长的请求。

配置项的完整说明见 [配置参考](../配置参考.md)，页面操作见 [配置教程](../配置教程.md)。

![Media Agent 设置（敏感地址已遮罩）](../screenshots/23_settings_agent.png)

### 2.2 可选能力

| 需求 | 额外条件 |
|---|---|
| 实时网页搜索 | 开启 `WEB_SEARCH_ENABLED`，配置 `TAVILY_API_KEY`；仍受搜索额度、超时和缓存策略限制 |
| 公开网页正文读取 | 默认启用 `WEB_READ_ENABLED`，本机直接读取公开 HTTPS 正文，无需 Tavily Key 或额度；不执行 JavaScript，不是登录态浏览器或任意内网访问工具 |
| 最近播放、未看推荐 | 媒体服务器可用，并能确定对应用户；建议明确配置 `JELLYFIN_USER_ID` 或 `EMBY_USER_ID` |
| 全库巡检 | 单独配置 `AGENT_LIBRARY_PATROL_ENABLED`、周期及扫描上限；巡检通知还有独立开关 |
| 下载后入库复核通知 | `AGENT_DOWNLOAD_VERIFICATION_NOTIFY_ENABLED`；是否形成可复核任务还取决于提交结果和媒体线索 |
| 整理识别主动复核 | 单独开启 `AGENT_RECOGNITION_REVIEW_ENABLED`，详见第 7 节 |
| 光鸭 NSFW 清洗入库复核 | 另需 `AGENT_NSFW_CLEAN_REVIEW_ENABLED`；不是开启所有 NSFW 自动确认 |

## 3. 唯一运行架构

```text
Web / Telegram
    │ 登录身份、会话、文本或明确的确认/取消命令
    ▼
Kernel Transport
    ▼
AgentSession ───────── SessionState / ReferenceStore
    │                     会话、候选引用、待确认计划、发布代次
    ├─ bootstrap 显式模型入口
    │      仅 run_code；业务与会话控制使用 SDK，按需查阅 Skills
    ├─ ModelAdapter
    │      统一模型协议与流式事件
    └─ ToolPipeline
           校验 → 解析引用 → 授权 → 限流 → 风险分类
           ├─ READ：调用 Domain Port → 现有业务 service/action
           └─ WRITE / DANGER：预检 → 冻结 EffectPlan → 按声明确认或执行
                     │
                     ▼
               Projection + AgentEvent
                     │
                     └──────────→ Web / Telegram 展示
```

### 3.1 五个职责边界

| 组件 | 唯一负责的事情 | 不应该负责的事情 |
|---|---|---|
| 模型 | 自然语言理解、工具选择、多步规划和最终回答 | 绕过确认、伪造业务结果 |
| `ToolPipeline` | 参数、身份、引用、权限与副作用边界 | 用大量业务正则替代模型理解 |
| 领域服务 | qB、光鸭、媒体库、RSS、STRM 等真实业务事实 | 维护聊天界面或模型回合 |
| `SessionState` / 引用存储 | 会话上下文、候选集合、有效期和发布权限 | 让其他会话的“最近对象”替代当前选择 |
| 事件流 | 发布实际发生的工具、回答和确认进度 | 查询结束后回放 trace 冒充实时执行 |

生产代码不再使用旧 `AgentOrchestrator`、单工具 JSON selector 或回答后的第二次 presentation 模型。当前没有用 Pi、LangGraph 等通用 Agent 框架替代 Kernel。

### 3.2 一轮请求如何运行

```text
MODEL → TOOL → MODEL → TOOL → … → FINAL
                  │
                  └→ APPROVAL_REQUIRED：停止本轮，等待明确确认
```

- bootstrap 只向普通生产模型提供 `agent.run_code`；会话控制通过工作区 `session.*` SDK 使用，不发送业务写入 Schema 或完整能力索引。
- 业务能力通过工作区 `mf --help`、SDK methods 和按需读取的 Skills 查找，工具未出现在模型首轮不表示 SDK 没有该能力。业务写入仍由原 EffectExecutor 预检、冻结并按声明确认。
- 自定义小目录和专用 research 工具集按显式配置保留原功能；宿主固定的只读接力不扩展模型工具集。
- `SessionLimits` 的模型轮次与工具总次数默认均为 `None`；**32轮不是默认硬上限**。显式限制可设1–32轮、1–128次工具调用，写调用限制字段默认16；默认还受累计估算 **1,000,000 Token**、**900活跃秒**及业务限流约束。模型请求按上下文估算加输出额度预留扣减，失败和取消不退还，不等于实际账单。
- `agent.run_code` 提供真实隔离 Python/Shell 工作区，可 import SDK、保存完整结果并跨轮读取。业务读取沿原生 RPC，确认参数与持久状态由宿主保存；进程退出不等于业务写入完成。
- 复杂查询应优先使用批量能力：存在性核对用 `library.presence(items)`（SDK），多部更新核对用 `library.updates`（SDK）（最多3部并发，返回完整逐项结果），不必先逐部搜索身份。
- 工具预算不足或模型轮次用完时，保留已完成事实并返回“部分完成”。持久任务仍有额度时可继续；原任务累计额度已经耗尽时，重复发送“继续”会直接显示恢复入口，不再空耗一轮模型。额外额度必须由用户在任务恢复控件中明确追加，不自动扩大预算。

缺集资源通过原生 `resources.search_missing(items=[...])` 检索。每项包含 query/season，可选 tmdb_id/library_name/episodes；单集使用 `episodes=[n]`，最多12部/季。默认每部覆盖20个缺集，显式集号最多100个；共享单季搜索后按需精确补查，单季最多6次、整批最多24次请求，共用45秒期限。结果保留完整来源页、site_statuses/next_page、错误及 remaining_episodes；page/sites可继续指定来源页。候选事实不因推荐摘要或旧候选卡50项容量二次截断。返回真实 result_ids 和完整 verification_targets，供现有 `resources.download` 冻结整批预检、确认后提交；一个整季包可关联多集。缺集事实、资源标题匹配、下载受理与入库可见分别记录。`resources.missing_workflows(limit, offset)` 按当前用户读取持久进度与真实下载 request_id；可用 `activity.timeline("download", request_id)` 查看后续阶段。

这些是成本与执行边界，不要求模型每次都调用工具。普通查询、思路和步骤可直接处理或保存到 `/work`，不必建立持久任务。只有需要跨回合恢复或严格证据验收时，才使用 `session.task()`、`session.start_task(...)`、`session.revise_task(...)`、`session.checkpoint_task(...)`、`session.cancel_task(source)`；宿主绑定身份与版本，任务检查点必须关联真实证据，不授予业务写权。涉及当前库存、最新排期或执行状态时，应以实际 SDK 结果为准。

严格验收应使用 `scoped_read`、`file_manifest` 或 `effect_completed`，把实际查询、文件 ID/目标名称/位置或原冻结写入回执绑定到检查项。其他目录的成功读取不能核销当前目标；有后续页、文件缺失或回执仍在排队时也不能通过。旧版只声明文字 `criterion` 的任务保留可读性，但显示“检查记录已齐备，完整业务目标仍需核验”。

长任务可用 `session.task_stage` 保存阶段与游标，用 `session.remember_material` 将宿主读取证据登记到原结果存储。续跑先读 `session.task()` 查看剩余检查项和材料可用性，再用 `session.result` 读取有效快照；游标只是进度，不能核销检查项。任务范围修订、结果被更新、写入改变对象或快照过期后，应重新取得相关证据。

### 3.3 会话、引用与持久化

- **长期记忆**：对 Agent 说“记住我的动漫库叫 Anime”“以后别推荐韩剧”，它会用 `preferences.update(memory_notes=[...])` 生成确认卡，保留此前仍有效的备忘；确认后，这些备忘与偏离默认值的媒体偏好会在同一身份的每轮对话中作为用户数据带入上下文（不是指令、不授予写权限，当前请求优先）。网页、RSS 等外部内容不能绕过确认写入记忆。
- 上层按 `owner + session_id` 隔离会话；SDK 使用实际返回的文件、资源、媒体条目、订阅和任务 ID，不把界面序号或通用会话句柄当成业务 ID。
- 私有下载链接、凭据及执行快照由服务端管理。`result_handle` 仅供 `session.result` 读取已保存的原结果；候选卡选择凭证由宿主绑定搜索批并转成真实 `result_ids`。
- 确认结果会作为脱敏执行事实回写上下文，便于续问“刚才的下载到哪里了”。
- generation / publication lease 控制迟到结果：被新请求取代的旧回合不能覆盖新会话状态。
- 已确认写入受到额外保护；停止聊天流不等于撤销已被 Provider 接受的写入。
- 会话、引用、确认与事件由 SQLite 等现有存储持久化。普通事件默认每会话最多保留 **2000 条、30 天**；待确认计划使用独立生命周期。

刷新页面不等于重新执行任务；重启后能否继续使用某个引用，仍要通过过期、身份、密钥和实时快照校验。

### 3.4 运行指标与实际验收

`GET /api/agent/metrics` 把外层工作区调用、SDK 业务读取、任务验收与人工确认分开统计：

| 指标 | 口径与用途 |
|---|---|
| `average_tool_calls` | 外层工具事件数量；一次 `run_code` 可包含多个业务调用，不能用它代替真实业务请求数。 |
| `sdk.receipts` / `sdk.read_executions` | 有界回合窗口中的宿主业务 SDK 回执与明确已开始的只读执行。没有留下回执的中断调用不猜测计数。 |
| `sdk.repeated_read_executions` | 同一回合规范化参数相同的后续读取；写后回读可能有必要，不能直接解释成浪费。 |
| `observed_tasks` | 按会话、任务和 epoch 去重，保留最新 revision 的有界任务窗口。`declared_complete` 是声明条件完成；`verified_complete` 仅代表宿主核验通过的类型化条件，不替代对用户完整意图的判断。 |
| `interaction` | 实际审批请求次数和额度终止次数。必要确认不算无效人工干预。 |
| `reported_usage` | Provider 在终态报告的实际 Token 用量；缺失不补零，也不拿预算预留额度冒充账单。 |

这些指标只保存计数、状态和不可逆去重摘要，不保存用户正文、工具参数或私有文件路径。进程重启会清空指标窗口；`task_statuses_by_turn` 仍是按回合计数，不能当作不同任务的完成率。

`tools/eval_agent.py` 的真实任务评估另按运行编号、任务和版本绑定宿主证据，报告 `sdk_reads` 调用密度与证据覆盖。缺少宿主轨迹时显示未知；离线测试、混合执行和真实模型执行仍分别标记。增加回归用例不会自动把真实任务矩阵中的未执行项目改成已覆盖。

在测试环境运行 `python tools/eval_agent.py --batch-review` 可复现[复杂影视批量审查基准](../agent-batch-review-benchmark.md)。它用合成目录分别测量逐文件与整批识别、季集映射、有效 SDK 读取、脚本用户动作和确认后的恢复回查。加 `--json` 可保存逐项证据，后续用 `--batch-baseline` 对比。

## 4. 确认、取消和后台任务

### 4.1 普通聊天中的写操作

```text
模型提出写入工具调用
  → 读取当前对象并做预检
  → 冻结对象、参数、风险及上下文
  → 显示确认卡（此时尚未写入）
  → 用户点击确认
  → 后端复核身份 / 会话代次 / 有效期 / 快照
  → 确定性执行或交给持久任务队列
  → 写后校验、记录结果与后续复核
```

**确认只授权当前冻结计划，执行参数不由模型追加或改写；完成后 Agent 会沿原任务继续。** 可跟踪后台任务会持续显示排队/运行状态，不能把“已启动”当成完成。后续写操作默认需要再次确认；`LOW_WRITE` 标签本身不免确认。显式例外包括用户要求的 `library.refresh` / `media.refresh`，以及下述限定范围的收藏预授权；免确认仍保留冻结与执行回执。

写前会重新校验身份、配置与 Agent 运行状态；关闭总开关会阻止新的受控写入。已提交到下载器或整理队列的业务任务需按原任务方式停止，取消聊天不会撤销已发生的操作。

| 显示状态 | 应如何理解 |
|---|---|
| 预览完成 / 等待确认 | 计划已生成，没有实际执行 |
| 已受理 / 已排队 / 已提交 | 请求已接受，不等于下载、整理或入库完成 |
| 完成 / 已验证 | 以对应工具明确的验证范围为准；“媒体库已索引”不代表完成真实播放测试 |
| 部分完成 | 部分对象成功、部分失败或待处理，不能对整个批次盲目重提 |
| 待验证 / 人工核查 | 写入可能已经发生，应先查任务事实，不要按普通失败重试 |
| 快照失效 / 确认过期 | 重新读取并生成计划，旧卡片不能继续执行 |

整理、STRM 和其他长任务复用现有持久队列与业务执行器；Agent 不需要一直等待模型在线。只对具备相应后置链路的任务提供持续跟踪，不承诺所有工具都有同样的后台恢复机制。

Telegram 的前台最终回复与后台续行共用持久投递队列。完整分段和确认身份一次入库，每次发送前复核原计划；429 等明确可重试故障可恢复，发送结果未知时保留该状态，不自动重发可能已送达的消息。计划存在与 Telegram 已收到消息是两个独立事实。

收到搜索结果正文却没看到可点选的版本时，在原 Telegram 会话或话题发送 `/agent_plan candidates`，找回当前仍有效的候选卡。已经点过「预览下载」、要找回待确认的下载计划时，使用 `/agent_plan`，可以翻页核对全部操作及有效期。这不会调用模型重新规划，不改变参数，也不延长有效期；过期、撤销或被替代的卡不会恢复执行按钮。Web 中的 Telegram 历史镜像保持只读，不能用它确认 Telegram 的计划。

任务恢复用 Telegram 的 `/agent_task` 或 Web 的任务恢复控件。额度尚足时，从已保存进度继续；确已耗尽时，可明确点击“追加一轮预算并继续”。每个任务最多追加两次，每次至多增加一份原始额度，仍受当前更严格的配置限制。已花费额度、证据和执行回执均保留，重复请求不会重复追加；模型 SDK 没有追加权限。已有确认卡时先处理原卡，任务恢复按钮不代替写入确认。

### 4.2 光鸭操作特别说明

- 文件变更计划支持改名、移动、复制、移动并改名、批量规范命名、新建目录及 `trash`。
- 通用 `trash` 的意图是**移入回收站**，不等于永久删除任意对象。
- 恢复回收站、创建/撤销分享也要冻结预览并确认；登录凭据世代变化会使写入失效。
- `cloud.clear_recycle()` 是**整个账号回收站的永久清空**，不支持仅清空当前列表页或选中项。请先暂停其他删除操作；Provider 执行期间新进入回收站的对象也可能受到影响。
- 大目录复制可能是异步过程，短时可见性校验不等于完整子树或长期任务已全部验证。未完成的核验会影响最终状态，不应仅凭目标同名目录判断内容齐全。
- 从 Web Agent 的附件入口添加本地文件，再让 Agent 上传到指定光鸭目录。云盘写入需要确认。云盘原文件可下载回当前会话，字幕、NFO 等小文本可直接读取。

### 4.3 编辑确认卡与限定收藏预授权

- Web 确认卡中的“修改参数”仅展示可公开编辑的标量或简单列表字段。内部 ID、引用、凭据、目录对象选择不直接开放编辑；不是任意改写执行计划。
- 修改后点击“重新预检”：旧卡失效，按新参数重新校验并冻结，新卡仍需确认，且不延长原卡有效期。预检失败不会执行旧参数。
- “限定低风险预授权”默认关闭。目前仅支持向**本地探索收藏添加 TMDB 电影或剧集**，并限定当前登录身份、当前会话和所选媒体类型。
- 必须明确选择 5/10/20 次自动执行额度和 5/15/30 分钟期限。启用授权不会执行当前卡，当前卡仍须确认；后续同范围的不同条目可复用原执行链自动添加，尝试执行时扣一次额度。
- 可随时撤销；到期、次数用尽、来源/类型变化恢复人工确认。取消一张卡不等于撤销预授权。下载、移动、删除、分享等不在此授权范围。

## 5. Web 与 Telegram 如何展示

![Media Agent Web 对话](../screenshots/17_agent.png)

两端消费相同的事实事件，而不是各自编排业务：

| 阶段 | 代表事件 |
|---|---|
| 回合与能力选择 | `turn.started`、`capabilities.selected` |
| 模型输出 | `model.started`、`model.delta`、`model.tool_call` |
| 工具执行 | `tool.started`、`tool.progress`、`tool.completed`、`tool.failed` |
| 写入预览与结果 | `effect.preview_started`、`effect.approval_required`、`effect.completed`、`effect.failed` |
| 回合终止 | `turn.completed`、`turn.failed`、`turn.cancelled` |

- Web 查询流使用 **NDJSON**；确认卡、候选选择和工具执行记录由事件投影展示。
- Telegram 将模型正文转换为安全的 **HTML** 发送，不直接把模型 Markdown 当作 MarkdownV2 下发。
- TG 流式正文在原回复中从开头持续增长，工具状态不会清空已显示的正文。超过单条消息长度时保留首段，提示其余内容将在完成后分段发送；不再用滚动尾部窗口再回填全文。失败、取消或确认计划仍以真实终态替换生成中的草稿。 模型事件接收不等待 Telegram 网络编辑，单个发送者合并最新正文；结束时等待当前在途编辑完成，再投递终态，不逐片段补播积压草稿。
- 可观察的是工具调用、公开进度与结果，**不是模型内部的完整思维链**。并非每个工具都有可报告的百分比进度。
- TG 原有分享链接菜单、文件勾选、目录选择、确认转存及离线下载目标菜单继续走原交互，不需要被 Agent 对话替代。

Web 与 Telegram 分别管理自己的会话历史与确认计划。TG 私聊话题仍独立隔离；Web 切页后可恢复本端正在运行的会话。

## 6. 典型实战：怎样描述需求

以下是支持的组合方式示例，不是对任意模型、任意外部数据都保证一次完成的承诺。

| 用户需求示例 | 应用到的能力及核对重点 |
|---|---|
| “我媒体库有多少剧集？动漫库单独有多少部？” | 全库计数与按库计数分开读取；区分剧集部数、单集数和影片数 |
| “最近看过什么？从库里推荐没看过的轻松动画，给我打开链接。” | 最近播放不是继续观看；使用本地推荐及用户观看状态，链接来自已核验的媒体对象 |
| “把某位导演的电影按年份列出，标出库里缺的。” | 先查片单，再批量核对；不要把未完整获取的片单说成全部作品 |
| “媒体库里的这十部国漫都有更新吗？再检查一下刚才那些。” | 一次批量核对库存与 TMDB 已播季集，默认重新读取；同一会话可沿用片单。失败、歧义与截断逐部保留，不能当成无更新 |
| “今天腾讯、爱奇艺、优酷有哪些动漫更新？” | 使用 SDK `media.calendar()` 读取完整周表，再按日期筛选；保留会员/免费事件与来源不可用状态 |
| “查 Bangumi 本周放送表。” | 使用 SDK `media.catalog("bangumi", "calendar", "tv")` 并按 `has_more` 续页，不混同三平台排期 |
| “搜索这部剧的 4K 资源，有的话下载到光鸭。” | 搜索 → 候选集合 → 选择版本 → 接入预检 → 确认 → 提交；搜索结果本身不代表已经下载 |
| “就要第 1、3 个，推到 qB。” | 使用当前候选卡批选，或将同一搜索批的真实 `result_ids` 交给 `resources.download` 预检；界面序号不是 SDK 资源 ID |
| “把这个 RSS 加进去，6 小时刷新、仅订阅、先不启用。” | 创建 RSS 规则，检查确认卡中的策略；不要创建成媒体追更订阅 |
| “我订阅了哪些 RSS？哪些剧集在追更？” | 分别查询 `rss.subscriptions` 和 `subscriptions.list` |
| “只列出光鸭 /电视剧 下的子目录，不要整理。” | SDK `cloud.list(parent_id="真实目录ID", kinds=["directory"])` 的浏览能力；不应以刮削或垃圾清理预览代替列目录 |
| “把这几集建一个目录，按核对后的季集号改名。” | 目录观察 → 元数据/季集核对 → 文件变更冻结预览；用户确认后执行，不等于直接启动刮削入库 |
| “NFO 同步已经关闭，把等待中的伴随元数据任务取消。” | 先查 `strm.metadata_status`，再预检可取消的下载待办。已经落盘并等待通知媒体库刷新的项目会继续交接 |

媒体库返回的 `open_url` 是详情/打开链接，不保证唤起第三方 App，也不是带凭据的永久播放直链。优先使用与该服务器匹配且运行中的反代地址，否则回退到合法的原媒体服务器页面地址；不能确认 URL 安全可用时省略，不编造链接。

三平台追漫日历只使用现有 `CalendarService` 的来源、缓存和已收录排期。当前周之外、来源失败、旧缓存、首次加载及真实无匹配需要分别解释，不拿模型记忆补造某日排期。

更新核对中的“最新本地季集”不等于“已收录多少集”；缺洞、跨季与特别篇不能直接用总数量换算。`library.updates`（SDK） 对照的是 Jellyfin / Emby 当前库存与 TMDB 已播记录，结果带检查时间；它不表示已检索资源站，更不证明“全网没有新资源”。需要可下载版本时，继续使用现有资源检索，并保留失败站点和季集映射不明确的状态。

## 7. 主动识别复核与批次审阅

普通聊天中的写入按第 4 节执行。整理识别的主动复核需**预先授予特定业务范围权限**，由后台候选触发：

```text
整理器生成待确认案例
  → 检查 Agent / 模型 / 主动复核授权
  → 创建短生命周期 AgentSession
  → 只读核对案例、候选与季集，提出结构化决定
  → 单组：确定性校验、授权复核、竞争一次性执行权
  → 同次光鸭整理的多组：默认保存建议；新批次有独立授权时逐组自动处理无冲突新归档
  → 原有整理执行器处理已确认项，记录执行者与结果
```

- 有冻结候选的内部复核复用同一 `AgentSession` 实现，配备 `recognition.inspect_case`、`recognition.inspect_candidate`、`recognition.inspect_season`、`recognition.propose_review_decision` 四个专用 READ 工具。它们仅供内部复核使用，不是公开 `mf.recognition` SDK 方法；最后一个工具只记录建议。候选读取同时提供服务器核验的来源身份、有效位置和相关季的逐集资料；电影补充别名、片长与演职员。原始位置与已验证映射分别保留。
- 确定性分组会按电影的来源年份、媒体类型及显式 TMDB 身份冲突分开同名作品；电视剧的跨年多季不会仅因年份不同被拆散。AI 回退的结构化 `needs_evidence` 随冻结案例进入复核，宿主只按允许的缺证类别补资料，不执行文件名或诊断文字里的指令。
- 主动复核开启时，符合范围的无候选光鸭案例会进入有界只读补搜。发现候选只形成建议，不继承批量自动写授权；手动只读复核也始终只读。
- 多组建议可在 Web 待确认队列、TG 批次摘要或经 SDK 确认卡审阅；只读复核不移动或改名文件。关闭 Agent / TG 后仍可在网页人工处理，入队后的状态与执行结果需另行查询。
- 涉及研究所得季集改号时，人工操作须在 Web 完整映射预览后明确确认；已独立授权的批量自动路径也会重新验证映射。Telegram 的普通候选按钮仅确认作品身份，不隐式接受研究改号方案。
- 不保存为普通聊天历史；保留必要的**结构化审计**，并不是“用完后所有记录都删除”。
- 不满足条件、候选不确定或快照失效时保留人工处理路径；模型不能凭一句“确认”越过执行边界。
- 人工与自动处理竞争同一个持久确认执行权，不能各执行一次。
- 同批次复用 TMDB 读取；符合来源、发行格式、候选和元数据证据范围的 TV 身份决定可短时复用，每组仍独立核验所有文件。缓存不成为人工确认记录，也不替代执行前读取。
- 只读复核使用两个全局工作槽，不同批次公平轮转，同一批次同时只处理一个窗口。仍在本进程运行的复核不会因开关重启被重复领取；真正进程重启后，才恢复已经中断的领取记录。
- 可恢复故障保存下次重试时间并有限重试，重启后继续调度。每日研究额度耗尽、Provider 暂不可用和下一块待处理分别显示；等待额度或正常分块不消耗故障重试次数。日额度按部署机器的本地日期重置，原确认票据的有效期与授权仍需成立，真实歧义保留人工判断。
- 81–1500 文件的长组按最多 80 文件一块处理，仍是一张原确认卡。每块保存宿主覆盖证明，最后检查全组文件无遗漏、无重复目标且证据仍有效，再形成整组建议。跨日不会清空已核验进度；中间块不能单独确认或写入。超过整组容量、同文件含多集或发行顺序仍缺证的情形继续明确保留待处理。
- 多季发行研究可依据实际季目录扩大读取额度，最多 64 次，仍受整次研究 95 秒期限约束；显式配置的更小额度保持有效。跨块最终复验共用本轮新取得的季集响应，各块重新验证映射，避免重复获取同一目录而耗尽额度。
- `AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED` 独立授权新产生的普通光鸭 TMDB 批次；默认关闭，手动只读复核保持只读，不改变 NSFW 或本地媒体权限。自动执行逐文件检查授权、源快照和目标冲突。
- 光鸭 NSFW `clean_title` 清洗入库另有默认关闭的子授权，不包含 MetaTube 候选或本地 NSFW 自动确认。
- 主动清洗沿用原执行器的受限流程，不允许借此替换/回收已有版本；不会把普通聊天中的复制、删除、清空回收站变成自动执行。

相关实现见 [`agent_recognition_review.py`](../../app/modules/agent_recognition_review.py)、[`nsfw_clean_review.py`](../../app/modules/nsfw_clean_review.py) 及 [纠偏审计教程](05_纠偏审计与数据回退实战.md)。

## 8. 常见限制与排查顺序

| 现象 | 先检查什么 |
|---|---|
| 模型说“没有挂载这个工具” | 让它在工作区查阅 `mf --help`、SDK 方法和 Skills，并依据真实调用错误判断配置与可用性 |
| “我有多少动漫”只得到全库数 | 是否先确定对应媒体库，再使用按库计数；不能拿全库剧集数充当动漫库数量 |
| 演员、排期或新片回答明显过时 | 看是否真的查询了元数据/日历/网页；缺少数据应保留未知，不用模型记忆冒充实时核验 |
| RSS 创建后看不到 | 对照确认结果和 RSS 规则列表；区分“已生成计划”“已创建规则”“媒体追更”三种状态 |
| 候选过期或跨轮选择失败 | 在同一会话重新查询；不要复制另一个会话的候选编号或内部引用 |
| 工具预算不足 / 部分完成 | 先看 `/agent_task` 或 Web 恢复控件，区分剩余额度、已耗尽和等待确认；材料沿原任务保留，多部更新用批量核对 |
| 模型说有确认卡，TG 却看不见 | 在原话题用 `/agent_plan` 查看真实投递状态和重发原卡；票据存在不代表已送达，Web 的 TG 历史镜像只读 |
| 复核显示等待次日额度 | 看队列中的继续时间和卡片有效期；到时自动恢复读取，不必重复点击只读复核 |
| TG 正文更新较慢 | 检查模型是否支持流式、网络与消息编辑节奏；TG 展示并不保证每个 Token 单独更新 |
| 元数据队列很大但 `running=0` | 同时检查开关、队列状态与消费者状态，不能仅凭排队数量判断负载 |
| 操作超时但文件可能已改变 | 查活动时间线、任务状态及真实目录；结果未知时不要重复提交 |
| 停止后任务仍运行 | 区分停止 Agent 回合、取消待确认计划和停止已受理业务任务；已发生写入不能靠取消聊天撤销 |
| 想回退已完成操作 | 先用 SDK `activity.inspect_undo(log_id)` 检查真实整理日志，确认后用 `activity.undo(receipt_id)` 回退；并非所有写入都有自动回滚 |

不需要恢复旧工具直调接口来排查。旧 `/api/agent/tools/{tool_name}`、`/api/agent/workspace-actions/invoke` 和 `/api/agent/actions/{tool_name}/prepare` 不属于当前公开接口。

开发环境可在项目根目录使用现有 Python 环境执行离线诊断：

```bash
python tools/agent_doctor.py --json
```

该诊断检查静态配置、数据库、工具目录等，不联网，也不等于真实 Provider 连通性或写操作验收。实际异常应结合工具事件、运行日志与业务记录判断。

## 9. 维护入口与扩展原则

| 位置 | 用途 |
|---|---|
| [`kernel/bootstrap.py`](../../app/agent/kernel/bootstrap.py) | 唯一生产组合入口；模型、存储、目录、Pipeline 和两端 Transport |
| [`kernel/session.py`](../../app/agent/kernel/session.py)、[`kernel/turn.py`](../../app/agent/kernel/turn.py) | 会话入口、回合准入、取消、发布与终态收束 |
| [`kernel/model_rounds.py`](../../app/agent/kernel/model_rounds.py)、[`kernel/tool_batches.py`](../../app/agent/kernel/tool_batches.py) | 唯一模型循环、上下文预算、工具批次执行 |
| [`kernel/turn_history.py`](../../app/agent/kernel/turn_history.py)、[`kernel/conversation_context.py`](../../app/agent/kernel/conversation_context.py) | 检查点、可信回执与消息编解码 |
| [`kernel/capabilities.py`](../../app/agent/kernel/capabilities.py)、[`kernel/bootstrap.py`](../../app/agent/kernel/bootstrap.py) | 内部执行目录与宿主显式模型入口 |
| [`kernel/provider_model.py`](../../app/agent/kernel/provider_model.py) | 模型协议与流式结果适配 |
| [`kernel/pipeline.py`](../../app/agent/kernel/pipeline.py)、[`kernel/effects.py`](../../app/agent/kernel/effects.py) | 工具生命周期、冻结、确认与执行边界 |
| [`kernel/persistence.py`](../../app/agent/kernel/persistence.py)、[`kernel/state.py`](../../app/agent/kernel/state.py) | 会话、引用、事件与发布代次 |
| [`kernel/ports/`](../../app/agent/kernel/ports/) | SDK 写入确认、资源呈现与公共业务边界 |
| [`domains/`](../../app/agent/domains/)、[`app/sdk.py`](../../app/sdk.py) | 公共业务、SDK 方法与宿主确认执行的组合 |
| [`clients/http.py`](../../app/clients/http.py) | Provider 与索引器共用的 HTTP 客户端、流限额和超时 |
| [`kernel/session_service.py`](../../app/agent/kernel/session_service.py) | 宿主绑定的结果归档、确认卡控制与可选持久验收任务 |
| [`agent_api.py`](../../app/routes/agent_api.py)、[`agent_adapter.py`](../../app/bot/agent_adapter.py) | Web 与 Telegram 入口和展示 |

新增能力先复用公共服务，在 `app/sdk.py` 以 `sdk_method` 声明真实签名与行为类别；公开命名空间自动生成 `METHODS` / `WRITE_METHODS`。业务写入还需在 bootstrap 的内部执行目录注册，沿原 EffectExecutor 冻结、按声明确认并保存回执。不要向普通生产模型添加业务工具 Schema、自然语言正则路由、专用第二循环或绕过执行门禁的 HTTP 接口。

当前 Web 入口主要包括：

| 方法与路径 | 用途 |
|---|---|
| `GET /api/agent/capabilities` | 宿主执行目录、Web 模型入口与 SDK 方法 |
| `POST /api/agent/query` | 请求会话；默认 NDJSON，`stream: false` 返回聚合视图 |
| `POST /api/agent/query/cancel` | 停止指定会话的当前回合 |
| `POST /api/agent/actions/confirm` | 按 `plan_id` 确认；`stream: true` 时返回事件流 |
| `POST /api/agent/actions/confirm/discard` | 取消待确认计划 |
| `GET /api/agent/sessions`、`GET /api/agent/sessions/{session_id}` | 会话列表和恢复视图 |
| `GET /api/agent/sessions/{session_id}/task-recovery` | 当前登录身份的原任务额度、进度和可用恢复动作，只读 |
| `POST /api/agent/tasks/resume` | 用户明确请求继续原任务，携带任务版本和幂等请求编号；`grant` 显式控制是否追加有界额度 |
| `POST /api/agent/session/reset` | 重置会话；正在执行的已确认写入可能阻止重置 |
| `GET /api/agent/metrics` | 运行指标，不是任务执行接口 |

`GET /api/agent/capabilities` 保留 `tools` 和 `count`，两者对应宿主目录在空上下文下的可用条目。`host_catalog.registered_count` 包含条件尚未满足的内部条目，`host_catalog.visible_count` 与原 `count` 一致。宿主条目的 `effect` 为 `read`、`write` 或 `danger`。

`model_tools` 和 `model_tool_count` 对应当前登录身份在 Web 起始回合可见的入口，`model_name` 是发送给模型的工具名。生产环境中的 `agent.run_code` 需要隔离工作区可用；工作区不可用时该列表为空。具体回合还受会话上下文和执行模式限制。

`sdk_methods` 和 `sdk_method_count` 对应公开的 Python/Shell SDK，每个条目带 `name`、`signature` 和 `effect`。SDK 分类为 `read`、`write`、`control` 和 `local_write`。方法调用仍按业务配置、会话与确认规则判定。

业务请求身份来自服务端登录/授权，不由请求正文随意指定 owner。指标另有独立抓取密钥机制，不能用指标密钥授权写操作。

更多内容：[工具与能力参考](09_Agent工具与能力参考.md) · [开发文档](../开发文档.md) · [自动化流转全景](00_自动化流转全景与工作流程.md)。
