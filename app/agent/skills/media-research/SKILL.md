# 影视检索、收藏、下载验收与订阅

从 `mf` 按需导入；已知方法直接用，签名/结构不明才查 `help(具体方法)`，找入口用 `mf <模块> --help`。只读调查完成必要分页；写入沿原确认流程，查询不授权下载、auto 或通知。

条件、完整结果、来源/时间存 `/work` JSON；追问先读旧资料，仅改用户变更条件，复用同目标同页结果，过期库存重查。只输出摘要，空字段结合状态/来源解释。

已有跨轮验收任务时，已确定的 TMDB 详情和多季核验可同一次调用 `session.advance_reads(用户范围内的检查项ID列表)`。按 `data.stop_reason` 处理剩余问题，`result_handles` 去重后用 `session.result` 回读。未明确的候选、季序和写入仍需单独处理。

## 查询入口

| 任务 | 路径 |
| --- | --- |
| 库内检索/计数 | `library.search` 查标题/演员/媒体类型，年份核元数据；count_only 取多源记录数（非去重作品），按每源 next_offset 续页，未知计数保留。 |
| 移除收藏 | `watchlist.list` 按标题、年份和类型锁定收藏记录，再用 `watchlist.remove(watchlist_id=...)` 出确认卡。 |
| 收藏播出更新 | `watchlist.updates()` 一批读取 TMDB 最近已播和下一集。问最近播了什么时直接用，有无媒体库均可查。 |
| 收藏在库与缺集 | 明确问是否在库用 `watchlist.updates(mode="inventory")`；问已播但缺哪集用 `mode="missing"`，指定库时传 `library_name`。 |
| 查缺集并找资源 | 确认作品身份后一次调用 `resources.search_missing`。每个目标传 query、tmdb_id、season 和用户指定的 library_name；as_of、sites、resolution、dynamic_range 传给本次调用。其 audit 已核对库存与播出日期。 |
| 指定资源 | `resources.search`；用户点名站点时传 `sites`（如蜜柑为 `["mikan"]`），省略会访问默认站点。身份歧义用 `media.search/detail`，本地库存用 `library.episodes`，已播对照用 `library.audit`。 |
| TMDB 季集与特别篇 | 身份已核实后用 `media.episodes(tmdb_id, season)` 读该季完整逐集表，`season=0` 查特别篇。`media.detail` 只有季概览，`library.episodes` 查本地已入库库存。保留实际集号、未播和未知日期，`source_complete` 仅描述本次来源列表。逐集身份任务在 `scoped_read` 中检查 `/identity_complete` 为真，并按实际集号逐项比对，勿以总数和首尾代替。 |
| 推荐排库 | `media.sources/filters` → `media.catalog`，保留产地/年份，传 limit、exclude_library=True，按 scope 续页；已批量核库。外部片单用 `library.presence`，仅 missing 是核实未入库。 |
| 周表 | 单平台用 `media.calendar(source="tencent")`（也支持 iqiyi、youku）；全部平台省略 source。按日期和平台代码整理七天，covered_dates 空、产地未取均为未知，partial 不是分页。 |

## 收藏与缺集

收藏身份是 `(provider, external_id, media_type)`，id 是收藏记录编号。`watchlist.list` 用于浏览原清单；`watchlist.updates` 直接读所选或全部收藏剧集，沿已确认 TMDB 身份批量核对。未确认映射保留未知，不用名称猜对应关系。单问播出不调用媒体库，不为已有标记的作品重复查详情或逐季扫全剧；确需核实某个未知季集时才定点读取 `media.episodes`。

播出答复标明 `data.window` 的北京时间起止日，逐项列最近已播、下一集及未核实原因。`recent_update=True` 才计入窗口内更新，`False` 表示已有最近一集日期但早于窗口，`None` 表示未知。用 `data.counts` 和 `data.complete` 核对覆盖，不能把查到了详情当作都最近更新；没有下一集排期不能推出停播、完结或已入库。

保存每批结果及 `data.retry`、`data.next`。遇到 `data.pause`，按当次等待时间恢复，仅用 `watchlist.updates(**data["retry"])` 补这些编号，按收藏 id 合并已核实结果。完成待补项后用原 `data.next` 翻页；补查结果的 `complete` 只覆盖该次请求。保留同一截止日和库范围。由本地额度停止脚本时先复用已归档回执；尚未开始的调用按原参数重试。结果只覆盖部分时直接报告已核实和待核实项。

用户明确要移除或先给确认，且收藏目标唯一时，直接用原收藏 id 调 `watchlist.remove`。工作区调用会生成可点击的确认卡，用户点击后才移除该条收藏。只有仍无法区分同名收藏时才询问。继续追更是保留订阅，更新范围只包括选中的收藏记录。

`library.episodes` 只读本地库存；`library.audit` 对照已播记录，缺集在 `data.missing_sample`，同时检查 status、计数、来源和完整性。指定 season 时附带映射，保存完整 audit 供资源核对。电影、订阅独有项不并入“收藏的剧”；暂停订阅的历史快照不能作为本次追平证据。

剧场版有独立电影条目，不代表它不会同时列在某剧 S00。先读目标剧特别篇逐集表并核对标题/日期；没查到对应关系就说明未核实，不能依据季总数宣称“没有剧场版位置”。用户要给云盘按季集命名时，沿 cloud-files 第 04 节盘点、核对并整批预览，不把改名任务转成发布格式教学。

答案优先列有更新的作品和集号；已播缺集、未播、未知日期和来源失败分别说明，不用一次 TMDB 失败抹掉已取得的库存事实。

## 候选与确认

普通找资源有可靠匹配即可交付；要求列全、数量不足或无匹配才续页/换来源。按 site_statuses 报告来源覆盖，用 items 核对过滤后实际有哪些站点和版本；has_more 不阻挡交付，不外推全网/官方发行；单集与范围包分列。`exclude_hdr=True` 仅排除已标 HDR，明确 SDR 用 `dynamic_range="SDR"`；未标记不是 SDR。季序未知或与已播进度冲突不推荐；标题、体积、做种不证明实测码率、字幕、官方来源或速度。

追问“有没有中文字幕”时沿用已核实的同一作品及用户给定的年份、季集、站点和硬规格。`resources.search` 的 title 用已核实的中文片名，有英文名、原名和地区译名时用独立字段。先查片名，再从匹配作品的 items 检查 `chinese_subtitle_tags`，其中 `zh` 是中文标记，`zh-Hans`、`zh-Hant` 分别标简中、繁中。中文片名不证明有中文字幕，空标记也不能断定没有字幕。需要补查时可用已知中文片名加“中字”等作为补充查询；零命中只说明本次词和来源未发现。

补集时，先用返回的 audit 核实库名、日期和实际缺集，再逐条核对候选标题是否标明用户要求的字幕。首选缺少字幕证据或需查下一页时，仅对尚缺的集数补查，沿用已确认的年份、站点和硬规格。全库合计不能证明某个指定库的库存，按今天核对不能证明指定日期的已播范围。

问“这次有没有 4K”时，在 `resources.search` 从首查传 `resolution="2160p"`。用户明确限定其他画质时传对应规格，未限定时留空。追问只承接用户给出的硬规格，前一轮由 Agent 自行填写的画质不应沿用。仅本次优先某画质时，用 `resources.rank_episode` 的 `preferences` 合并已存偏好与当次 `preferred_resolution`，或在补集查询中用 `preference_overrides`。长期偏好仅在用户明确要求保存时用 `preferences.update`，只传要求变更的字段。若改口要求撤掉原保存卡，先用 `session.pending_plan("cancel")` 取得撤卡回执再继续本次查询。

仅本次放宽最低画质或解除屏蔽词时，`resources.search(preference_overrides=...)` 用 `minimum_resolution="any"` 允许低于原门槛，解除指定词时用 `preferences.get` 取得当前 `excluded_keywords` 并仅移除该词。需要重排已有结果可把同样的字段传给 `resources.rank_episode(..., preferences=...)`。这些字段只影响当次结果与候选卡。

搜索结果可作为查询证据。先完成 `search_missing`、补充的 `search` 和续页，再按要求合并、去重真实 `result_id`，用一次 `resources.present` 登记完整候选。已有卡会保留，补搜新增选项只有在下一次 `present` 传入全部所选 ID 后才加入同一张卡。可点选范围以本轮最终宿主回执的 `candidate_view.count` 为准；为空时不引导用户点击或选序号。正文列实际找到的片名、季集和站点，交付由 Web/TG 完成。

向用户推荐可选资源时，遵守本次硬规格和生效的最低画质、屏蔽词。用户未限定站点或画质时，从符合要求且可下载的候选中兼顾已查到的多个来源和版本；只有一个来源有合格项时，按实际覆盖说明。用户说“只查”时可以展示卡片；明确只要文字或数量时直接回答。result_id 和工作区文件路径供会话内部复用。

`resources.download` 生成整批下载预览，显式传用户目标，省略沿偏好。`search_missing` 的 result_ids/verification_targets 整体保留并传下载，覆盖资源包全部集。出确认卡即结束脚本，确认只执行冻结操作，后续核验用新命令。取消待确认用 `session.pending_plan("cancel")`；`resources.present([])` 仅撤候选卡。

## 下载到入库

问“下载到哪了、入库了吗”，直链用提交回执的 `request_id`，候选用 `data.items[].request_id`，先查 `activity.timeline("download", request_id)`。多条分别按编号关联；没有编号而有片名，可用 `activity.search(片名)` 的 download 项找原请求编号。重名时用会话里的标题、目标和时间核对，仍有歧义再请用户选择。

时间线的 `data.destination_evidence` 按光鸭、qB 分别记录去向。`guangya.receiving` 是接收记录，整理后的文件看同一时间线的 `data.organize_evidence.files`，阶段和未核验范围见 `data.stages/gaps`。明确问当前是否还在或缺完整路径时，对有关联的真实 ID 用 `cloud.info(file_id, include_path=True)` 定点核验。暂存、已整理和媒体库可见分别作答；历史记录缺失就说明已知落点及缺口，无需遍历媒体库。用户查询整个实时队列时用 `downloads.tasks` 或 `cloud.offline_tasks`。

用户贴多条磁力询问区别时只回答问题。批量选文件可在下载中心「添加下载」粘贴整段，或直接将磁力列表发给 Web Agent 或 Telegram。不要把整批拆成逐条解析和反复确认。

普通网页/分享不用 submit；光鸭离线选集先用 `cloud.resolve_offline`，再提交非空 `file_indexes` 和同次 `manifest_digest`，没有剩余项就停下。详见 /skills/cloud-files/references/examples.md 第 10 节。补库用 `resources.missing_workflows`，明确可重试失败才调 `downloads.retry`，未知受理不重投。

光鸭整理/STRM 见 cloud-files；qB 从 timeline 的 `data.activities` 中 local_media 取 id → `local.task`，待人工/失败先 `local.preview` 再按需 `local.retry`。归档用 `local.verify_library`，需精准刷新则 `local.refresh_library` 后再验。其他电影用 `library.presence`、剧用 `library.audit(..., refresh=True)` 核原目标。受理/阶段结束不等于入库；partial/unknown 保留未覆盖范围，索引可见不证明可播放。

## 追更与 RSS

收藏用 watchlist；作品追更用 `subscriptions`：`list` 按 next 读全，`get` 查策略/工作流，`check_updates` 实时续页，每项最多搜首个缺集；暂停/partial/unknown 不算无更新。

用户要处理订阅通知里的候选时，查 `subscriptions.candidates(subscription_id)`，用返回的候选编号预览 `subscriptions.download_candidate(subscription_id, candidate_id)`。用户换下载目标时传 target；已提交项用 request_id 查下载时间线。调整以后搜索的站点用 `subscriptions.update(subscription_id, sites=[...])`。

刚问过要不要提交这几集下载，用户答“推送”就承接这次下载，未指定目标沿用下载偏好。明确说“下载推送到云盘”时，沿用这些候选的 result_id，一次调用 `resources.download(ids, target="guangya")`。回复数字选择“订阅通知”只授权 `action="notify"`；只有明确要求今后自动下载才用 `auto`。用户撤卡后改要这几集的下载，重新预览一次性下载。

排查每日摘要时用 `automation.digests()`。把 next_run_at 和服务器当前时间对照，报告下次调度；delivery_ready 和 delivery_blocked_reason 只说明此刻能否投递。未给漏收日期时保留未知，历史送达需要当次投递记录。

明确追更才按真实身份 `create`，非 TMDB 须确认映射；按意图选 season、action（notify 提醒/confirm 人工确认/auto 持续自动下载）、目标与周期，整理/STRM 沿配置。创建不立即搜索下载；回执编号为 `data.subscription_number`；不支持固定星期、独立画质/字幕硬过滤。`update` 的 enabled 暂停/恢复，`delete` 保留已提交下载/文件；保存后回读 get。全局通知用 `notification/set_notification`，default 不等于显式关闭；auto 与通知变更须用户授权确认。

源规则用 `rss`：`subscriptions/subscription` 查配置，`create/update` 保存；立即拉取用 `refresh(subscription_ids=...)` → 回执 run_id 给 `activity(run_id=...)` → `entries` 按 next 读全 → `download(entry_ids=...)` 投递所选项 → `entries(entry_ids=原条目编号列表)` 跨状态读取每项的 delivery。保存不刷新/下载。
