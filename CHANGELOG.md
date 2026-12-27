# Changelog

所有关于 MediaFlux 的重大变更都将记录在此文件中。格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/)，并遵循 [语义化版本 2.0.0](https://semver.org/lang/zh-CN/)。

## [Unreleased]

## [0.1.23] - 2026-12-27

### Added

- 完整校准 STRM 时，Web 和 Telegram 的 `/status` 可查看扫描阶段和已读页数。点击看板上的同步异常可直达当次运行详情，有文件可重试时则进入失败台账。[扫描进度](https://github.com/li88iioo/MediaFlux/commit/d484e14f0b918956da17332a654339cc370b63ad) · [看板入口](https://github.com/li88iioo/MediaFlux/commit/76462b3a6c444270043a1625aee8021a6041645c)
- “光鸭 → STRM 同步 → 自动调度与运行”统一展示运行历史。可清除单条或全部已结束记录，保留进行中的任务、失败台账和实际文件。[运行历史](https://github.com/li88iioo/MediaFlux/commit/dee6abd4752bd8c4a431ccd1e172067cc7b9500e)

### Changed

- 修复光鸭将每页结果限制为 100 条时可能漏读文件的问题。完整校准会核对两轮清单和根目录，单独处理保险箱与空目录的返回差异。分页总数持续变化时，额外逐目录复核最多覆盖 512 个目录。超过这个范围会停止该来源本轮生成和清理，保留已有 STRM。[分页复核](https://github.com/li88iioo/MediaFlux/commit/75008592b8d3a26fc2ece059f85cad168838296f) · [大库扫描](https://github.com/li88iioo/MediaFlux/commit/055f9bceb72271c547c8ce49c095b27d07a7f43f)
- Agent 递归盘点光鸭大库时可复用批量清单。默认仍限 64 个目录，可显式提高至 10,000 个。盘点子目录时须明确允许读取全账号元数据才会使用该加速方式，结果仅返回所选范围。[云盘盘点](https://github.com/li88iioo/MediaFlux/commit/d593a0572ffbf11e842740f673fec8c4e308d19d)
- Web Agent 首屏可直接选择只读检查或先编辑草稿。Telegram 论坛话题分别保存对话和模型，资源选择、分享和批量下载恢复时保留原话题及选择。[快捷检查](https://github.com/li88iioo/MediaFlux/commit/d6ad3f92fd03728f8042bdba1fdc1aa33acac9bd) · [话题与下载](https://github.com/li88iioo/MediaFlux/commit/3cd5df9dc303f622fc54fb30360fd41d7ff64e11)
- 光鸭文件操作会保存执行回执，重启后遇到结果不明的操作先核对，避免重复提交。GCID 秒传恢复时会重新核对账号、目录和文件。[操作回执](https://github.com/li88iioo/MediaFlux/commit/e3953639c842794bfd1273082653e25b891def73) · [秒传恢复](https://github.com/li88iioo/MediaFlux/commit/33678e9b9b925984c14ac69c61538ba14e567ad0)

### Fixed

- 修复下载状态未变时，轮询仍会刷新旧请求更新时间的问题。重新下载相同的 qB 种子时，已完成的旧请求保留原时间，当前下载进度继续写入日志。[下载回执](https://github.com/li88iioo/MediaFlux/commit/2b4fb53c4c50e2e68c69e92d908e733edc3a013e)
- 修复发行方分季编号与媒体库连续编号混用时可能替换错误集数的问题。刮削混合目录时逐部核对作品和季集，人工纠正或整理规则变化后阻止执行过期预览。[合并季编号](https://github.com/li88iioo/MediaFlux/commit/868f39ed9be187df42bace41f5682ee1bb604a93) · [混合目录](https://github.com/li88iioo/MediaFlux/commit/1cd359a6256f087c107297d8e1cd7b3f1d050608) · [整理预览](https://github.com/li88iioo/MediaFlux/commit/17880854d773e9f6d6858b78ec984b18c76620cb)
- 改进推广附件识别，子目录清空后复查父目录。STRM 同步保护手动保存的字幕，合并媒体库刷新请求并更新原下载卡。保存配置前检查 STRM 输出目录。[残留清理](https://github.com/li88iioo/MediaFlux/commit/b5782bc598bc562f382375852ef65b50b39d887c) · [字幕与刷新](https://github.com/li88iioo/MediaFlux/commit/b22e918a2ddd365cdcedaa8811050b4a0b5a65a6) · [目录检查](https://github.com/li88iioo/MediaFlux/commit/5f57a184fccd49b261b405305ab9aebf6434f897)
- 修复 Jellyfin 同时删除父目录和子项时的重复处理，联动删除前核对共享片源。光鸭回收文件后若父目录更新时间延迟变化，会复核目录，并区分尚未提交和已提交但结果未知的情况。[批量删除](https://github.com/li88iioo/MediaFlux/commit/51ff0168a8dc59ea9f2067a2269d836a19fca0b1) · [空目录复核](https://github.com/li88iioo/MediaFlux/commit/a76f55d3d94b41c942cb004ba4938cefd57a4383)
- 追更日历保留指定季和多个 RSS 来源的发布信息，跨日更新排期。RSS 刷新恢复时按来源及附件核对提交结果，订阅巡检在来源变化后重新检查下载条件。[日历](https://github.com/li88iioo/MediaFlux/commit/fb93c3355267905644c9b9bc6a1e871ac0c55bc1) · [RSS](https://github.com/li88iioo/MediaFlux/commit/2007a75cabd4f988ca16a7cd6e46a2720b39a54a) · [订阅巡检](https://github.com/li88iioo/MediaFlux/commit/c7bebb72ec588bb5da90479b2eb1d0f7c6e27861)
- 资源搜索按技术规格继续检索别名，翻页保留已选版本。修复下载列表加载期间全选无效、qB 任务变更后重试关联错误的问题。本地整理按原媒体库绑定提交刷新，保护在用的来源与归档目录。[资源搜索](https://github.com/li88iioo/MediaFlux/commit/76fa6632a149905433b6eaac510f7e70729591b6) · [全选](https://github.com/li88iioo/MediaFlux/commit/11a20398b83328efd5ddf759e431e0fc80a4bd75) · [下载重试](https://github.com/li88iioo/MediaFlux/commit/9cd54185ba390959375ae47aca71e42a475d50d4) · [本地整理](https://github.com/li88iioo/MediaFlux/commit/9afcd9e9a19d8c6629ea4779d6bbf9019bd3e12a)
- Agent 按媒体库跟踪缺集任务，确认下载前再次核对库存。分批审计恢复时沿用原来源，修复续行预算和确认状态不一致的问题。[缺集核对](https://github.com/li88iioo/MediaFlux/commit/3ad3b23f58f9d5fbe039ece412a85018c7155ce1) · [任务恢复](https://github.com/li88iioo/MediaFlux/commit/65f6644355bc35ebbe131d59440fac5a7a172662)
- 修复切换反代上游后旧会话仍能回写、手动刷新最近入库仍显示旧数据的问题。返回光鸭登录页会重新检查扫码与短信授权状态。[媒体反代](https://github.com/li88iioo/MediaFlux/commit/580bc25f89e7b4d241e67b947698e0d9085a312a) · [最近入库](https://github.com/li88iioo/MediaFlux/commit/d1013b973bc559638a5f87aeb10a5cdc500c1f54) · [光鸭登录](https://github.com/li88iioo/MediaFlux/commit/9bb8cc7f1f3fdb570243a63df996435658354b3d)
- 修复整理日志翻页时记录与总数不一致、旧识别候选干扰新选择的问题。诊断日志可跨日期和轮转文件读取。[整理记录](https://github.com/li88iioo/MediaFlux/commit/fb0abb4ac248ec97e481baf9860a7a651f937c80) · [诊断日志](https://github.com/li88iioo/MediaFlux/commit/798543789040dff352d07a88b063754dfd4feb1f)

### 升级说明

- 从 v0.1.22 升级时，数据库自动迁移 **schema 52 → 53**，为 Agent 缺集任务增加媒体库名称。历史任务缺少媒体库信息时，请在目标库重新检查缺集后再选择资源。升级前请备份并校验完整数据目录，另行保存 STRM 目录。请勿用 schema52 程序直接打开 schema53 数据库。回退时先停止服务，按[离线恢复步骤](https://github.com/li88iioo/MediaFlux/blob/v0.1.23/docs/部署指南.md#6-版本升级与数据备份)还原升级前的数据和配置，再启动旧版。[数据库迁移](https://github.com/li88iioo/MediaFlux/commit/3ad3b23f58f9d5fbe039ece412a85018c7155ce1)
- **回退前请核对备份格式。** v0.1.22 手动创建的 v2 备份可用旧版恢复。v0.1.23 在迁移前自动生成的备份仍是 schema 52，但已使用 v3 格式并保存光鸭登录代次。请用 v0.1.23 的离线工具校验和恢复这份归档，确认数据库回到 schema 52 后再启动 v0.1.22。恢复旧备份后，结果未明的回收操作请先核对原文件与回收站。[备份与恢复](https://github.com/li88iioo/MediaFlux/commit/798543789040dff352d07a88b063754dfd4feb1f) · [恢复说明](https://github.com/li88iioo/MediaFlux/commit/65f89b8846dc46f4cbc292f20293a1e886fa8ad7)
- Jellyfin 插件 **v0.1.9** 独立安装。使用批量联动删除时，请同步更新插件并重启 Jellyfin。更新主程序镜像不会替换插件。安装方法见[插件指南](https://github.com/li88iioo/MediaFlux/blob/v0.1.23/docs/jellyfin-plugin.md)。

## [0.1.22] - 2026-12-21

### Added

- 下载中心、Web Agent 和 Telegram 支持整段粘贴磁力或导入 UTF-8 `.txt`。预览时合并重复资源，可选“仅媒体”、手选多集与字幕，或按成功归档记录排除已有文件。每批最多 50 个资源、4,096 个文件，确认后才会提交。预览有效期为 15 分钟，服务重启后需重新解析。[批量导入](https://github.com/li88iioo/MediaFlux/commit/f6dff342de22e58449f852f38188b45fc0c88aea)
- 光鸭和 qBittorrent 可以按同一份选择下载。提交前核对文件路径与大小，qB 自动整理也只处理选中的文件。选集核对失败时会停止，避免误下整包。[双端选集](https://github.com/li88iioo/MediaFlux/commit/978f66c1adffb61f5cc40bc52e4d192467fda0f6)
- “订阅 → 追更日历”汇总收藏、媒体订阅和 RSS 关联的剧集。周视图和月视图按北京时间显示，可按来源或状态筛选。同日同一集合并展示，RSS 发布时间单独列出。蜜柑条目可按需加载海报，已完结且本期无播出的剧集不再占用排期说明。[追更日历](https://github.com/li88iioo/MediaFlux/commit/dfb56b56eef1da742efb57251fcdab1891c6777c)
- 可在 Web 或 Telegram 管理员私聊中用光鸭 App 扫码登录。私聊发送 `/gylogin` 即可获取二维码，Web 仍可切换到短信登录。两处共用当前实例的光鸭账号，恢复登录后需重新发起整理。[光鸭扫码](https://github.com/li88iioo/MediaFlux/commit/9de3091741b2b188182f303ce435b5405374157c)

### Changed

- Agent 可合并核对同批剧集，继续未完成的只读检查时复用仍有效的结果。整理复核只采纳作出决定前已核实的证据，资料不足时保留人工确认。[批量复核](https://github.com/li88iioo/MediaFlux/commit/f0011f9c4a3437a137fc21772f10d63fc119ef5e) · [续查](https://github.com/li88iioo/MediaFlux/commit/a790a078d9f8608104e5fa6f249e74ad331c2256) · [证据核验](https://github.com/li88iioo/MediaFlux/commit/359fd68cce9233bed7bd31f0e221dd991ddb64b4)
- Agent 确认受限且尚未执行时保留原卡，显示可重试时间或过期提示。等待期间可取消，额度恢复后需手动确认。Web 可展开查看思考摘要。[确认限流](https://github.com/li88iioo/MediaFlux/commit/ad88ea474d768501809b7672f1f1804b549dc273)
- 光鸭整理会在批次结束时重新核对回收后的目录，分别报告文件与目录清理结果。遇到残留文件时依据归档记录判断能否清理，同时改进带站点前缀、DV 编号和 LTX 后缀的文件识别。[目录复查](https://github.com/li88iioo/MediaFlux/commit/891cbea4f954d2c8a8197742627aaed1e4151929) · [清理结果](https://github.com/li88iioo/MediaFlux/commit/1c721881479060685992a6426be86b88a9074649) · [发行名与来源清理](https://github.com/li88iioo/MediaFlux/commit/f2221b6466b5ee0f04fe48071672b746198fcc81)
- 订阅候选优先显示可选资源和仍需处理的下载，已入库、已跳过或已取消的记录可在历史中查看。GCID 清单导入可按本轮明细恢复进度，重试只处理失败项。[订阅候选](https://github.com/li88iioo/MediaFlux/commit/957fa94be52044e4c2fdd51a72ff550cd2a081cd) · [GCID 导入](https://github.com/li88iioo/MediaFlux/commit/ffa089517a96827a4db67d82c70b6635bce7b6e4)

### Fixed

- 修复番外篇误配正片、季内集号与累计集号冲突时误选资源的问题。改进同名剧、多集套装和电影目录日期的识别，避免同集异片或字幕被错误清理。[集号匹配](https://github.com/li88iioo/MediaFlux/commit/e67b3a45ce6197fce16eb55d641d400c68dfe9c2) · [同名剧](https://github.com/li88iioo/MediaFlux/commit/77028ba41927bde44b9ef57c1edaac6eb31d97e9) · [混合套装](https://github.com/li88iioo/MediaFlux/commit/be402f190eb575272e68036c253fea3d07e4569a) · [电影目录](https://github.com/li88iioo/MediaFlux/commit/94e7d7e2d3243e04dee38b3a64c8db7fe2e4d576) · [文件归属](https://github.com/li88iioo/MediaFlux/commit/6794518b7d3f4cf5f5dc7214e2cf39fc26d73d7b)
- 修复 qB 任务移除和本地整理重试相互干扰、跨盘归档与替换结果核对不完整的问题。双端下载可分别核对提交和整理进度，原下载卡会随结果更新。[本地归档](https://github.com/li88iioo/MediaFlux/commit/20b00f7c8c4051a4fd281e0c2ae35b00816acae1) · [下载进度](https://github.com/li88iioo/MediaFlux/commit/22db713cebda57e2a015cc0c2f64836571ee054e)
- 修复光鸭登录失效后整理卡停在启动中、后台接管后 Telegram 持续显示“正在输入”的问题。Web 手动纠正和后续刷新结果会同步到原汇总卡，跳过 STRM 同步时不再显示排队。[登录检查](https://github.com/li88iioo/MediaFlux/commit/8e9049fac018005c99e2e5c115087381f3a945ea) · [启动反馈](https://github.com/li88iioo/MediaFlux/commit/6caedc245e0c1c931c65a9db9f3b4be52cb96ce8) · [输入提示](https://github.com/li88iioo/MediaFlux/commit/425006bb2e63d7a7b60e8b0906f311932337cc63) · [汇总更新](https://github.com/li88iioo/MediaFlux/commit/f22147828ea7d7cf9a6afba7b50ee560064e77c6) · [STRM 状态](https://github.com/li88iioo/MediaFlux/commit/9aeb522f12ff6a4cfe7ac4fbb3a4e4a84d412de1)
- 适配看片狂人新版详情页和磁力列表。部分站点请求失败时保留有效结果，修复 Bangumi 周历刷新失败后旧缓存被续期，以及 RSS 来源恢复后遗漏未提交条目的问题。[看片狂人](https://github.com/li88iioo/MediaFlux/commit/c5dff7f5a8b55c596a2acad5f5dfc1c2d9f452a4) · [站点检索](https://github.com/li88iioo/MediaFlux/commit/5c9ce4eae1e58a8c6c4516a47314375f0386d7db) · [周历](https://github.com/li88iioo/MediaFlux/commit/c54f2509c7ce90835aed15eea20da7a9d1f593ca) · [RSS 恢复](https://github.com/li88iioo/MediaFlux/commit/ac77214e37d2b9fd84fe4dbf0568695f470ecca7)
- 修复跨库核对剧集时范围不一致、缺集巡检中断后进度丢失的问题。STRM 刷新按原媒体服务器恢复，媒体反代的播放统计和明细使用同一批已保存的记录。[跨库核对](https://github.com/li88iioo/MediaFlux/commit/31046b2b641546f54486f13c73f5d7626a64f0af) · [缺集巡检](https://github.com/li88iioo/MediaFlux/commit/493778794fea4c323fc128bfd83ff4294ff16e72) · [STRM 刷新](https://github.com/li88iioo/MediaFlux/commit/37a2d80fedb7e4068e1297179a200ae3b3ce9944) · [播放统计](https://github.com/li88iioo/MediaFlux/commit/bb4cb5b668606c4f95892ccf17d567753d7866b6)
- 修复 Agent 停止或恢复时误用旧候选的问题，改进整理批量纠正与回滚的结果反馈。Telegram 日报、巡检和分段消息恢复时会重新核对收件范围。[Agent 恢复](https://github.com/li88iioo/MediaFlux/commit/9718b4d6aced56c5616e6a54b4dd00b10fa1e43e) · [整理回执](https://github.com/li88iioo/MediaFlux/commit/2c9981ccda3a9c10dbf7064beef6babf1c8f8f50) · [通知恢复](https://github.com/li88iioo/MediaFlux/commit/7878bc8b3e666ab5bfd28c5f0ba4b67dc27c73fe)

### 升级说明

- 从 v0.1.21 升级，数据库保持 schema 52 → 52，本版不新增数据库迁移。升级前请备份并校验完整数据目录，另行保留 STRM 目录。如需回退，请先停止服务，按[离线恢复步骤](https://github.com/li88iioo/MediaFlux/blob/v0.1.22/docs/部署指南.md#6-版本升级与数据备份)恢复升级前的数据和配置，再启动旧版。[备份与恢复](https://github.com/li88iioo/MediaFlux/commit/3588f034ad52ea19020e10d18515c60f545f059a)
- qBittorrent 选集需要 Web API 2.11.9 或更高版本，并关闭重复种子的 Tracker 合并。无法读取文件清单时，只有逐条明确选择整包才会提交到 qBittorrent。[选集要求](https://github.com/li88iioo/MediaFlux/commit/978f66c1adffb61f5cc40bc52e4d192467fda0f6)
- Docker 镜像已包含更新的依赖。调度组件 croniter 升至 8.0.0，使用自定义 Cron 表达式时建议核对下次执行时间。源码部署请同步更新运行依赖，包括用于生成二维码的 `segno` 和用于解析看片狂人资源的 `quickjs-ng`。[发布依赖](https://github.com/li88iioo/MediaFlux/commit/00a8354a4a9edf67e5feb3d450792cdb1c56ec92)

## [0.1.21] - 2026-12-13

### Added

- 本地媒体来源可直接选择归档总目录或专类目录。qBittorrent 下载完成后按媒体类型归档。整理已有媒体库时可选“手动原地”，先预览每个文件的去向，已归位的文件会跳过。[本地分类与原地整理](https://github.com/li88iioo/MediaFlux/commit/da13732e3b9b88d6380b45be7ec38130d59d0b80)
- 光鸭新增“批量复核通过后自动归档”，默认关闭。启用 Agent 主动复核并单独授权后，新批次中核验通过、目标无冲突的普通 TMDB 媒体可自动归档。已有文件不会被替换，手动只读复核仍需人工确认。[批量归档](https://github.com/li88iioo/MediaFlux/commit/85bd91aa6693fbe37db8828d524af8de466c11bb) · [授权范围](https://github.com/li88iioo/MediaFlux/commit/95db9b0bd5d98471d4bed48afce940fbb9bb74ef)
- Agent 可保存任务进度与核验结果。Web 和 Telegram 可查看中断原因、继续处理未完成的工作，或找回待确认计划。回复 Telegram 整理批次摘要可请求跳过全批待确认项，回复单组详情只处理该组，执行前会展示确认卡。[任务恢复](https://github.com/li88iioo/MediaFlux/commit/9c2050984ac57d98e74fc63618539cf3ac634ac7) · [按引用跳过](https://github.com/li88iioo/MediaFlux/commit/9133eb34bb15608dae45904a5b86b06b4868a386)
- 收藏片单支持批量核对更新、查询媒体库缺集并检索候选资源。Telegram 资源批选支持取消，可直接切换下载目标。[收藏与缺集](https://github.com/li88iioo/MediaFlux/commit/4ab1f1d4294c5f5e5987af16156db310db93e421) · [资源批选](https://github.com/li88iioo/MediaFlux/commit/dc5fe452101d04e2e78e8d4ab2d06864b86557fa)

### Changed

- 整理复核结合双语目录、季度年份、分集标题和已核验的同批副本判断作品与集号。长剧可分段核验，服务临时不可用时延后重试。[目录识别](https://github.com/li88iioo/MediaFlux/commit/a98e1a47f1537bb571542ec7d06eaee574287863) · [分集标题](https://github.com/li88iioo/MediaFlux/commit/3df414051ef2f9f7e7caf3d215ef314d51c5520d) · [重复副本](https://github.com/li88iioo/MediaFlux/commit/a8b2ef3a61ce1344b4e921cd179b840668e20fda) · [长剧复核](https://github.com/li88iioo/MediaFlux/commit/c3dc9ac786d79fc0d814a1f6bd0ee5a1058bf40b)
- 资源检索保留各站点的分页与重试进度，先展示已返回的候选。按用户要求筛选画质，区分发布标题中的字幕标记与已核实的字幕信息。[分站检索](https://github.com/li88iioo/MediaFlux/commit/6d3ed0515600c6eef31f5a7f8e2def95c8cc7bb2) · [画质与字幕](https://github.com/li88iioo/MediaFlux/commit/acccc7a2447e10bf2fc5a3bd44580febb6a9f389)
- 更新 Python 运行依赖、前端图标及构建环境。[运行依赖](https://github.com/li88iioo/MediaFlux/commit/aa416abe11aa98628be84f3882bcd29b93f03d57) · [FastAPI](https://github.com/li88iioo/MediaFlux/commit/a6a4b9c7be6ec186284a117be1de3934a6d43333) · [前端构建](https://github.com/li88iioo/MediaFlux/commit/879f22015e16d8185ccfb46589df75e4315f7931)

### Fixed

- 修复部分 Emby 实例直连可播、通过反代却返回 401 的问题。STRM 换源后按文件版本核对直链，目录改名后撤销过时的元数据任务。[Emby 反代](https://github.com/li88iioo/MediaFlux/commit/345aea1e91490a88c67ff3923b15b8e106b4a87c) · [STRM 与播放](https://github.com/li88iioo/MediaFlux/commit/54f2e8a9360a490e34cd398f868cf5e3b9eda562)
- 已归档但 qB 种子移除未确认时，可在本地整理日志单独重试移除种子并保留文件。修复跨盘移动、备份与回滚过程中可能覆盖同名文件的问题。[本地整理与种子移除](https://github.com/li88iioo/MediaFlux/commit/9ab782feebe3632ff4b332ca2e2355082d4c6276)
- 光鸭整理前重新核对下载目录与文件，移动后复查可清理的空目录。人工纠正、跳过或过期后，原日志和确认卡同步更新。MetaTube 详情读取失败时可在 Telegram 改选来源。[隔离目录](https://github.com/li88iioo/MediaFlux/commit/9765393a8da6808300cc1122b945c5a5b3714a86) · [空目录清理](https://github.com/li88iioo/MediaFlux/commit/ec7caf010b81c02b1e5050b151d71aec345dbdec) · [确认状态](https://github.com/li88iioo/MediaFlux/commit/bba9d0d9f4a8283f3b71e0a52660ba3fbc736888) · [改选来源](https://github.com/li88iioo/MediaFlux/commit/a9f7f14b38330706f57dc7b23c6a10125e23fc35)
- 修复下载按目标重试时的状态误报。RSS 刷新失败后逐步延长重试间隔，故障恢复后撤销尚未发出的旧提醒。季集清单不完整时，保留未核验范围并停止对这些集自动补缺。[下载回执](https://github.com/li88iioo/MediaFlux/commit/08ac3f7ebb93d651895e07d588e45f6872625119) · [刷新重试](https://github.com/li88iioo/MediaFlux/commit/fa884dd63ce0aac5cf4dd374f98f6a29f5ce75a8) · [RSS 提醒](https://github.com/li88iioo/MediaFlux/commit/a1dffdf54d58cc5c9e7db82750612becb1530ae2) · [订阅核验](https://github.com/li88iioo/MediaFlux/commit/1897127c727c7d1e8e074fd0173825699cb9cdc7)
- 修复后台回执覆盖新查询、旧确认卡重复投递和断线后无法继续任务的问题。修正追更日历的收藏归属、媒体库用户播放历史及看板异常统计。[Agent 与 Telegram](https://github.com/li88iioo/MediaFlux/commit/6d0c6863723c6c5e710b4122fc3f0f1f36aa8f99) · [日历](https://github.com/li88iioo/MediaFlux/commit/63cd3100daeced92c2299b4a3b5f093d983d7e0a) · [播放历史](https://github.com/li88iioo/MediaFlux/commit/c721767d0b015fb4c1619514df7318ee4a2547bd) · [看板](https://github.com/li88iioo/MediaFlux/commit/cb67f7d5474f57f078a77569f75c540cd7827870)
- RSS 更换来源后只自动下载仍有效来源的条目。手动标记“已处理”的条目在历史清理后再次出现时仍保持已处理，可在 Web 撤销。同一集已有订阅在下载其他版本时，RSS 会等待并继续处理后面的条目。[来源与人工标记](https://github.com/li88iioo/MediaFlux/commit/0e988a701e3dc9741e5b60c900d5e46aff47d0cf)
- 下载重试期间重复提交会返回正在处理的下载单号。后续请求受理后会一并结清同一下载端的旧失败记录。另一下载端的失败和待核验记录仍保留。[下载重试](https://github.com/li88iioo/MediaFlux/commit/51ab9220912bc6fc2ddbde1a6050fd76a28f0329) · [重复提交回执](https://github.com/li88iioo/MediaFlux/commit/d7e4f4fd1df9bcd470bf64480e18174b50bc0519)
- qB 本地入库中断后，若原文件已完整还原、目标无残留且计划一致，可确认重试。跨盘移动已完成时，核对目标文件后继续收尾。入库失败也会更新原 Telegram 通知。[中断恢复](https://github.com/li88iioo/MediaFlux/commit/72e044754942cefd1d00ab3796c86e7f26eeb356) · [入库通知](https://github.com/li88iioo/MediaFlux/commit/6c350e1bd446c0975c346d7f0074dba69bea9a91)
- 新确认卡过期后，Agent 可继续核对先前已执行的操作，避免重复执行。Telegram 整理批次已送达但服务未收到回执时，点击原消息的“刷新摘要”可恢复操作按钮。[任务回查](https://github.com/li88iioo/MediaFlux/commit/fac6aa71dfd2d3cffdc2b5fd8055fa7bc3409574) · [批次摘要](https://github.com/li88iioo/MediaFlux/commit/da8a675041f0f30df9e8638cb26a22be9ca54cdd)
- Jellyfin 插件 v0.1.8 修复 STRM 起播等待和片源变更后复用旧探测结果的问题。播放与后台预探测重叠时，直接使用 Jellyfin 原生探测。[播放与预探测](https://github.com/li88iioo/MediaFlux/commit/07aba0ab1e45a11c519e8dd2e7398c590ac1a2ad) · [探测结果复用](https://github.com/li88iioo/MediaFlux/commit/2f219bdca7cf97b2a7c154c3318ee573247be88d)

### 升级说明

- 从 v0.1.20 升级时，数据库会自动从 schema 47 → 52，新增 qB 任务身份、STRM 元数据刷新记录、分目标下载状态、RSS 来源与人工处理记录、跨盘归档文件身份。无法核实原 qB 任务身份的历史记录需要人工检查。[数据库迁移与备份](https://github.com/li88iioo/MediaFlux/commit/7f673afbadba26b82ce8586412415ec3c3baaf4b) · [新增迁移](https://github.com/li88iioo/MediaFlux/commit/7350c4d31a8b198304eb67258becd1c5425231bb)
- 升级前请备份并校验完整数据目录，另行保留 STRM 目录。请勿用 schema47 程序直接打开 schema52 数据库。如需回退，请先停止服务，按[离线恢复步骤](https://github.com/li88iioo/MediaFlux/blob/v0.1.21/docs/部署指南.md#6-版本升级与数据备份)还原升级前的数据库和配置，再启动旧版。

## [0.1.20] - 2026-11-28

### Added

- 光鸭通过云盘索引分页搜索，保留同名结果和所在目录。批量文件操作记录源对象、目标和逐项结果，方便核对操作是否已执行。 [光鸭搜索与批量回执](https://github.com/li88iioo/MediaFlux/commit/2da13f9355633630b2cf852ae9b8e6dcd3dbf524)
- RSS 条目保留对应的投递记录，追更订阅可从已保存的候选发起下载确认。Telegram 订阅确认显示作品与季号，修改 RSS 排除词时可核对前后值和近期条目的匹配结果。 [订阅与投递](https://github.com/li88iioo/MediaFlux/commit/f3c2ee45d65e7b97b1648999a1dfddc07761bbfa) · [RSS 确认预览](https://github.com/li88iioo/MediaFlux/commit/5bf193f4191578ba62d5a637e89abdfc4b6f66aa)

### Fixed

- 缺少季号的发布文件可复用同篇章成功的人工季号纠正，归档前复核当前 TMDB 季集。历史冲突或目标季集失效时保留待确认，用户可从原确认组补填季号。 [篇章季号与纠正](https://github.com/li88iioo/MediaFlux/commit/54a4be7fee243b0c7e861d918051da72c00d3bfe)
- 同一发布目录有正片归档或重复版本回收记录时，光鸭可回收已核实内容签名的推广短片。 [发布目录清理](https://github.com/li88iioo/MediaFlux/commit/dcbc7d187ddbef1374832f7ccedb05cc4f3ccd2f)
- 缺集查询按指定作品版本核对库存，资源按发布年份和质量条件筛选，各索引站保留自己的翻页进度和查询结果。标题匹配优先使用完整片名或别名，Nyaa 文件大小按原始字节数读取。 [缺集与分站结果](https://github.com/li88iioo/MediaFlux/commit/52bc4c4589d4109c9f80a8ad12c3e46e59674d29) · [标题匹配与大小](https://github.com/li88iioo/MediaFlux/commit/602be5a7ca4da595ae1317fe6b18c0203cbf9679)
- Web Agent 发送单独的磁力链接时进入下载预检，可选择目标并引用提交回执。断线重连可回读原确认结果，处理后续消息期间会暂缓旧卡片的确认操作。 [磁力链接与回执](https://github.com/li88iioo/MediaFlux/commit/f5a61d296f8d7e65a14e6688225ebff8a0f1ca5f) · [确认与对话](https://github.com/li88iioo/MediaFlux/commit/5bf193f4191578ba62d5a637e89abdfc4b6f66aa)
- 追更日历按请求的平台刷新。等待刷新时，以所选平台的完成状态为准。 [追更日历](https://github.com/li88iioo/MediaFlux/commit/6e8014cf621ee9bb9e97d3eb6a3a062e7afae15e)
- STRM 同步保留已停止状态，无符合条件的失败项可重试时给出说明。播放列表核对实际保存顺序，播放反代显示所选实例的监听状态。 [STRM 同步](https://github.com/li88iioo/MediaFlux/commit/16c1d8c1696ee60c27b0bc85babcdd8357142a21) · [播放列表与反代](https://github.com/li88iioo/MediaFlux/commit/1c95a18c6f047bdaa0505647c4351d83cd161651)
- 历史下载的媒体库验收会更新原 Telegram 消息或在本地结算，服务重启后恢复的旧验收也遵循同一规则。日报诊断可查看当前投递受阻原因，历史投递状态按已有记录核实。 [历史下载验收](https://github.com/li88iioo/MediaFlux/commit/a42c0cd9f809a2643f5383cfed33c06207824fb2) · [诊断与投递状态](https://github.com/li88iioo/MediaFlux/commit/5bf193f4191578ba62d5a637e89abdfc4b6f66aa)

### Changed

- 更新 HTTPX、lxml 和 Lucide 图标库，同步发布依赖锁与前端图标资源。 [依赖更新](https://github.com/li88iioo/MediaFlux/commit/54c0b114818114937c79e03c85e98006a80d0be4)

### 升级说明

- 从 v0.1.19 升级的数据库跨度为 schema 47 → 47，无数据库版本迁移。升级前请备份完整数据目录。回退时先停止服务，使用离线恢复还原升级前的备份，再启动旧版。

## [0.1.19] - 2026-11-26

### Added

- 光鸭批量审阅支持纠正同一部作品的多条待确认记录。可按片名或 TMDB ID 找到作品，在预览中核对每个文件的季集号与目标路径后提交。启用 Agent 识别复核后，遇到零候选的普通媒体，也可从原文件名和父目录补搜 TMDB，由用户确认建议。[批量纠正与只读复核](https://github.com/li88iioo/MediaFlux/commit/3d44ae98)

### Fixed

- 整季发布包使用各不相同的分集标题时，识别会保留共同剧名，减少手动刮削误报“目录包含多个不同媒体”。纠正剧集识别时要求明确集号，执行范围以确认时选中的文件为准。[剧名与分集标题](https://github.com/li88iioo/MediaFlux/commit/79641222) · [集号核验](https://github.com/li88iioo/MediaFlux/commit/3e1d204a) · [确认范围](https://github.com/li88iioo/MediaFlux/commit/ada883c6)
- 光鸭整理成功后可回收已识别的发布附带宣传文件，字幕按同目录的视频归属处理。撤销整理会核对文件身份，替换归档时保留并发写入的新文件。本地整理的检查和执行也会选取相同的正片，避免样片干扰。[清理与撤销](https://github.com/li88iioo/MediaFlux/commit/023a4703) · [并发替换](https://github.com/li88iioo/MediaFlux/commit/ada883c6) · [本地正片筛选](https://github.com/li88iioo/MediaFlux/commit/4f837575)
- 云端文件正在移动时，STRM 完整扫描会保留上次有效索引，等目录稳定后再更新。手动重试会补交尚未完成的路径刷新。媒体库发现失败时保留原刷新范围，已生成的 STRM 路径可独立于伴随元数据投递。[云端移动](https://github.com/li88iioo/MediaFlux/commit/d7c887a9) · [重试与调度](https://github.com/li88iioo/MediaFlux/commit/04a498d0) · [媒体库刷新](https://github.com/li88iioo/MediaFlux/commit/d1680857)
- 媒体反代校验上游身份并统一处理按字节范围播放的请求。可选音轨协商超时时，可继续使用已取得的 HLS 播放流。看板的点播库统计和跳转排除了电视直播，播放历史按用户筛选。[反代校验](https://github.com/li88iioo/MediaFlux/commit/c21e7725) · [播放回退与历史](https://github.com/li88iioo/MediaFlux/commit/5f56840f) · [看板分区](https://github.com/li88iioo/MediaFlux/commit/b0ffb3d4)
- 光鸭文件操作会核对确认时的账号和文件，翻页时可继续读取短页之后的项目。分享转存区分明确拒绝与结果待核对，活动下载保留所需的离线记录。GCID 导入可从中断恢复，并重新定位被替换的云盘目录。[目录操作](https://github.com/li88iioo/MediaFlux/commit/cddd2f38) · [转存与离线](https://github.com/li88iioo/MediaFlux/commit/91552fa0) · [GCID 恢复](https://github.com/li88iioo/MediaFlux/commit/e4ec7482) · [目标目录](https://github.com/li88iioo/MediaFlux/commit/7b987408)
- 下载重试保留原完成时间，迟到的旧任务结果不会覆盖新一次提交。订阅检查按最新保存的暂停状态决定是否投递，RSS 按已保存的筛选条件处理。探索页可从各索引站失败的页码分别重试并保留选择，追更日历跨周后会刷新。[下载重试](https://github.com/li88iioo/MediaFlux/commit/6ba321f2) · [完成时间](https://github.com/li88iioo/MediaFlux/commit/3a0f3dfd) · [订阅投递](https://github.com/li88iioo/MediaFlux/commit/90982838) · [RSS 筛选](https://github.com/li88iioo/MediaFlux/commit/d8cbff85) · [探索与日历](https://github.com/li88iioo/MediaFlux/commit/e21e407b)
- Telegram 下载通知在整理跳过 STRM 时能更新为最终状态，多次更新媒体详情会保留正确的分隔线。Web 确认后对应的 Telegram 卡片会失效，Agent 取消操作只停止指定轮次，发送进度消息失败后仍可交付最终回复。[下载状态](https://github.com/li88iioo/MediaFlux/commit/35022d49) · [通知排版](https://github.com/li88iioo/MediaFlux/commit/e2c54f1a) · [确认卡片](https://github.com/li88iioo/MediaFlux/commit/67edf1c9) · [Agent 取消与回复](https://github.com/li88iioo/MediaFlux/commit/e8ad6193)
- 中断的备份操作可恢复，恢复期间能保留有效快照。只读安装可将诊断包写入数据目录，日志页重试会回到实际浏览的页码。版本更新检查和发布构建使用相同的版本排序规则。[备份恢复](https://github.com/li88iioo/MediaFlux/commit/32d54632) · [只读安装](https://github.com/li88iioo/MediaFlux/commit/18ea1714) · [日志重试](https://github.com/li88iioo/MediaFlux/commit/e05da7f1) · [版本排序](https://github.com/li88iioo/MediaFlux/commit/fdcf83db)

### Changed

- 更新 FastAPI、GuessIt、qBittorrent 客户端等 Python 运行依赖，以及前端图标和构建工具。Docker 运行镜像构建时同步安装当前 Debian 发行版的可用补丁。[运行依赖](https://github.com/li88iioo/MediaFlux/commit/4257614d) · [镜像与静态资源](https://github.com/li88iioo/MediaFlux/commit/8d1899e3)

### 升级说明

- 从 v0.1.18 升级的数据库跨度为 schema 47 → 47，本版不新增数据库版本迁移。升级前请备份完整数据目录。需要回退时先停止服务，使用离线恢复还原升级前的备份，再启动旧版。

## [0.1.18] - 2026-11-22

### Added

- 光鸭目录浏览支持按名称搜索整个云盘，结果显示所在目录。文件和文件夹均可通过已有目录选择器复制或移动，也可在当前目录新建文件夹。[目录浏览](https://github.com/li88iioo/MediaFlux/commit/a22f1546) · [键盘焦点](https://github.com/li88iioo/MediaFlux/commit/47d95e84)
- GCID 清单支持后台导出，切换页面后可回来下载 JSON。导入前可预览文件树，导入后可查看逐项结果、重试可重试的失败项或清除已结束记录。能否秒传取决于光鸭对每个文件的命中结果。[GCID 导入与导出](https://github.com/li88iioo/MediaFlux/commit/aa518840)
- Web 和 Telegram 的 Agent 可列出光鸭离线链接或种子里的文件，按所选集数确认下载。Agent 也能读取光鸭字幕和 NFO 文本，并查询账号容量、会员权益与流量余额。[离线选文件](https://github.com/li88iioo/MediaFlux/commit/40ca12b5) · [读取文本](https://github.com/li88iioo/MediaFlux/commit/12847ec6) · [账号权益](https://github.com/li88iioo/MediaFlux/commit/454efb0f)

### Changed

- 新配置默认关闭地区二次分类和年份三次分类，版本优先级相同时默认保留较大的文件。STRM 小文件默认过滤阈值为 10 MB，显式设置的阈值和整理规则继续生效。[默认值调整](https://github.com/li88iioo/MediaFlux/commit/4eea64be)
- STRM 同步通知按原因归并覆盖冲突，列出受影响文件，方便定位需要核对的指针。[通知摘要](https://github.com/li88iioo/MediaFlux/commit/ac97fc85)

### Fixed

- 换机复制 STRM 库后，完整校准会核对已有指针的文件 ID 和相对路径。匹配成功即可在原目录更新，Jellyfin 或 Emby 可沿用原媒体库路径。低于新阈值的小视频也参与目录归属核对，无法确认归属的目录会保留。[目录复用](https://github.com/li88iioo/MediaFlux/commit/b63c9507) · [小视频核验](https://github.com/li88iioo/MediaFlux/commit/0af381ba)
- 综合索引改善了搜索结果的匹配与回退，分别显示站点读取失败、结果不完整和没有匹配资源，方便判断是否需要重试。[索引检索](https://github.com/li88iioo/MediaFlux/commit/9ce8dbd4)
- 删除光鸭目录时，已被云盘明确删除的历史下载暂存目录不再阻止删除其他项目。正在使用的下载目录仍受保护。[目录占用检查](https://github.com/li88iioo/MediaFlux/commit/568e5ee2)

### 升级说明

- 从 v0.1.17 升级时，数据库由 schema 44 → 47。迁移为 GCID 导入记录补充目标账号、文件 MD5 和已清除任务的防重记录，并为下载请求保存光鸭离线文件选择。已有记录中的未知值保留为空。
- 升级前请备份完整数据目录。回退时先停止服务，使用离线恢复还原升级前备份，再启动 v0.1.17。直接让 schema44 程序打开 schema47 数据库会被拒绝。[备份与回退指南](https://github.com/li88iioo/MediaFlux/blob/v0.1.18/docs/部署指南.md)

## [0.1.17] - 2026-11-19

### Added
- 光鸭整理新增跨页批量候选复核、人工选择与冻结预览，Web、Telegram 和 Agent 共用原确认队列；Telegram 可一键确认批次内全部已通过校验的建议，无建议项仍留待人工处理（[`80639db2`](https://github.com/li88iioo/MediaFlux/commit/80639db2)、[`4ee6f020`](https://github.com/li88iioo/MediaFlux/commit/4ee6f020)）。
- Web 整理日志支持单组及批量跳过待确认项，保留源文件，逐项反馈过期或处理失败，并保留失败选择以便继续处理（[`5e7b623f`](https://github.com/li88iioo/MediaFlux/commit/5e7b623f)、[`2dd7d9f6`](https://github.com/li88iioo/MediaFlux/commit/2dd7d9f6)）。
- Agent 新增固定主要聊天、旁聊与只读 Telegram 会话栏，支持历史消息全文搜索、引用回复及跳转原消息；向上阅读时保留位置并显示下方消息数量，窄屏可收起会话栏。手机和平板窄屏的标题栏只保留菜单、标题和会话入口（[小屏标题栏](https://github.com/li88iioo/MediaFlux/commit/c4b3ada5)、[`5e2ac950`](https://github.com/li88iioo/MediaFlux/commit/5e2ac950)、[`01eccfaf`](https://github.com/li88iioo/MediaFlux/commit/01eccfaf)、[`f3f3c820`](https://github.com/li88iioo/MediaFlux/commit/f3f3c820)、[`ec5ea4a7`](https://github.com/li88iioo/MediaFlux/commit/ec5ea4a7)）。
- Agent 输入框支持直接添加种子或磁力链接，不调用模型即可选择下载目标；与 Telegram 共用 qBittorrent、光鸭默认目录、成人整理来源及双目标选项，提交时重新校验目标（[`161d2797`](https://github.com/li88iioo/MediaFlux/commit/161d2797)、[`187af856`](https://github.com/li88iioo/MediaFlux/commit/187af856)、[`bf2ccc44`](https://github.com/li88iioo/MediaFlux/commit/bf2ccc44)）。
- Agent 可将光鸭分享链接直接展示为转存卡片，不调用模型即可分页勾选文件、修改目录并确认转存；预览与取消不写入云盘，已提交请求通过下载记录查询。预览后切换云盘账号须重新解析。同账号通过 Web、Telegram 或 Agent 确认相同分享、文件集与目标目录时复用已有请求，首次转存结果待核对时也能防止重复提交（[账号校验](https://github.com/li88iioo/MediaFlux/commit/d2e3290f)、[跨渠道防重](https://github.com/li88iioo/MediaFlux/commit/613cfb94)、[`9e6cb01d`](https://github.com/li88iioo/MediaFlux/commit/9e6cb01d)）。
- 订阅中心支持安全清空已结束的巡检历史，保留运行中记录及下载所需的候选关联（[`ab238060`](https://github.com/li88iioo/MediaFlux/commit/ab238060)）。
- Jellyfin 独立插件新增可选 STRM 起播加速：已成功探测且内容未变时复用媒体信息，新入库或内容变化的 STRM 由后台限量预探测；联动删除与加速分别控制，插件版本为 **0.1.6**（[`f53d1710`](https://github.com/li88iioo/MediaFlux/commit/f53d1710)、[`4a1a5577`](https://github.com/li88iioo/MediaFlux/commit/4a1a5577)）。

### Changed
- 光鸭整理默认开启“自动回收同版本落选文件”，可通过 `GY_ORGANIZE_RECYCLE_DUPLICATES_ENABLED` 关闭。归档完成后复核实际保留版本，再将落选视频及其专属伴随文件移入回收站；仅回收已完成核验的落选文件，归属不明时保留来源，复用已有整理回收链路（[`30c9ae8e`](https://github.com/li88iioo/MediaFlux/commit/30c9ae8e)、[`e131d784`](https://github.com/li88iioo/MediaFlux/commit/e131d784)、[`d1b8bbcd`](https://github.com/li88iioo/MediaFlux/commit/d1b8bbcd)）。
- STRM 单来源与多来源统一分配独立本地目录，来源增删、重名及重启沿用持久化分配；保留已有非空路径，选择云盘子目录时不额外拼接其父路径，不批量搬迁已有文件（[`6cb33151`](https://github.com/li88iioo/MediaFlux/commit/6cb33151)、[`0208a58d`](https://github.com/li88iioo/MediaFlux/commit/0208a58d)）。
- Jellyfin／Emby 自动刷新统一按真实变化路径合并，定位电影、单集、季或整剧，补充新条目图片及整剧汇总；移除内部全库刷新兜底。刷新失败或路径未匹配时记录原因并结束，不自动重试、不等待配置变更重放，由用户在媒体服务器手动刷新；已完成的整理与 STRM 不受影响（[`18a205cd`](https://github.com/li88iioo/MediaFlux/commit/18a205cd)、[`b2db8548`](https://github.com/li88iioo/MediaFlux/commit/b2db8548)、[`1991b1ea`](https://github.com/li88iioo/MediaFlux/commit/1991b1ea)）。
- AI 能力统一受 `AGENT_LLM_ENABLED` 总开关控制，各子功能保留独立开关；每次模型请求检查最新状态。模型请求超时统一默认 120 秒、范围 2–120 秒，Agent、AI 辅助识别及连接测试共用该设置（[`8a0f0bd9`](https://github.com/li88iioo/MediaFlux/commit/8a0f0bd9)、[`e737d778`](https://github.com/li88iioo/MediaFlux/commit/e737d778)、[`4e76fd49`](https://github.com/li88iioo/MediaFlux/commit/4e76fd49)、[`c5f308ab`](https://github.com/li88iioo/MediaFlux/commit/c5f308ab)）。
- 媒体探索、探索页豆瓣来源及媒体档案站点资源开关仅控制 Web 展示；Agent、Telegram、订阅和整理辅助识别按各自能力与站点配置运行。新安装的探索与站点资源展示默认关闭，订阅收藏在隐藏探索页后仍可使用（[`9122ac21`](https://github.com/li88iioo/MediaFlux/commit/9122ac21)、[`e8cd6995`](https://github.com/li88iioo/MediaFlux/commit/e8cd6995)、[`c5f308ab`](https://github.com/li88iioo/MediaFlux/commit/c5f308ab)、[`9054387c`](https://github.com/li88iioo/MediaFlux/commit/9054387c)）。
- Telegram、资源站和 RSS 的 qB 下载类别统一为 `QB_CATEGORY`；新 RSS 订阅明确保存下载目标，下载目录按订阅配置，未指定时交由 qB 决定。光鸭目录留空时继续动态继承离线转存默认目录，页面显示当前有效值（[`b73a8305`](https://github.com/li88iioo/MediaFlux/commit/b73a8305)、[`aacb946a`](https://github.com/li88iioo/MediaFlux/commit/aacb946a)）。
- 重整光鸭分享转存工作区，集中展示步骤、文件选择与容量统计，保存时再选择目标目录；优化整理复核、日志详情固定操作栏、识别规则编辑及移动端布局，媒体播放映射从所属反代实例管理（[`3dcf35bc`](https://github.com/li88iioo/MediaFlux/commit/3dcf35bc)、[`d913b659`](https://github.com/li88iioo/MediaFlux/commit/d913b659)、[`d3b6b1e9`](https://github.com/li88iioo/MediaFlux/commit/d3b6b1e9)、[`4e478f31`](https://github.com/li88iioo/MediaFlux/commit/4e478f31)）。
- 首次安装与未配置字段统一使用后端默认值：离线最小文件体积为 50 MB、允许 HTTP(S)，STRM 视频扩展名覆盖页面“全量”集合；已有显式配置继续保留（[`3caaf430`](https://github.com/li88iioo/MediaFlux/commit/3caaf430)、[`9086de99`](https://github.com/li88iioo/MediaFlux/commit/9086de99)）。
- 更新运行依赖锁与构建基础镜像，优化媒体库概览和统计查询；补充快速开始，更新使用指南、配置截图及业务拓扑（[`61b3f6f7`](https://github.com/li88iioo/MediaFlux/commit/61b3f6f7)、[`35cf4b13`](https://github.com/li88iioo/MediaFlux/commit/35cf4b13)、[`ca24a663`](https://github.com/li88iioo/MediaFlux/commit/ca24a663)、[`31203876`](https://github.com/li88iioo/MediaFlux/commit/31203876)）。

### Fixed
- 人工确认入库后，原整理汇总会补入本次确认的集数。Telegram 待确认卡只保留仍可操作的分组，完成后显示 STRM 与媒体库刷新回执；独立 STRM 任务也会将最终刷新结果更新到原消息。[集数汇总](https://github.com/li88iioo/MediaFlux/commit/19672aae) · [确认批次](https://github.com/li88iioo/MediaFlux/commit/bbfea21f) · [操作按钮](https://github.com/li88iioo/MediaFlux/commit/009bb220) · [STRM 回执](https://github.com/li88iioo/MediaFlux/commit/388c1273)
- 本地整理和下载通知分别显示各阶段结果，整理清理失败也会反映在确认回执中。订阅只统计本次新建的下载请求，Agent 媒体库巡检按当前通知策略投递后续发现。[整理与下载](https://github.com/li88iioo/MediaFlux/commit/9da172f8) · [清理回执](https://github.com/li88iioo/MediaFlux/commit/5cb2b9db) · [订阅计数](https://github.com/li88iioo/MediaFlux/commit/bb410a7f) · [巡检通知](https://github.com/li88iioo/MediaFlux/commit/9a4462d0)
- 整理确认冻结所选候选及文件快照，人工整理后结清旧确认，跳过、取消及过期只更新对应快照内的日志；STRM 与媒体刷新结果持久回写原运行，不受通知开关影响，迟到回执不覆盖新运行（[`84bbc92a`](https://github.com/li88iioo/MediaFlux/commit/84bbc92a)、[`25f906f8`](https://github.com/li88iioo/MediaFlux/commit/25f906f8)、[`2dd7d9f6`](https://github.com/li88iioo/MediaFlux/commit/2dd7d9f6)、[`7fb0fef1`](https://github.com/li88iioo/MediaFlux/commit/7fb0fef1)）。
- Agent 历史在会话事务中完整保存，归档后保留引用关系；切换会话、停止和失败恢复绑定原会话，未配置模型时仍可读取已有对话，切换 Telegram Agent 不再中断 Web 查询（[`731fd5a5`](https://github.com/li88iioo/MediaFlux/commit/731fd5a5)、[`59a061f7`](https://github.com/li88iioo/MediaFlux/commit/59a061f7)、[`a4dfd5d3`](https://github.com/li88iioo/MediaFlux/commit/a4dfd5d3)、[`285c1992`](https://github.com/li88iioo/MediaFlux/commit/285c1992)、[`fa8e5a53`](https://github.com/li88iioo/MediaFlux/commit/fa8e5a53)）。
- Agent 原生 SDK 只读等待可持久恢复，不重放整段脚本或已执行写入；统一读取配额、调用身份和证据归属，保留确认与实际执行回执（[`432e6a13`](https://github.com/li88iioo/MediaFlux/commit/432e6a13)、[`ef4e3a15`](https://github.com/li88iioo/MediaFlux/commit/ef4e3a15)、[`2e8d5d49`](https://github.com/li88iioo/MediaFlux/commit/2e8d5d49)、[`ad5fac41`](https://github.com/li88iioo/MediaFlux/commit/ad5fac41)）。
- 下载、RSS 和分享转存的取消检查贯穿准备与实际提交，保留已经受理的任务并释放未提交占用；统一 qB／光鸭的部分成功和结果不确定回执，避免把未知状态当成失败而重复下载（[`b97d0289`](https://github.com/li88iioo/MediaFlux/commit/b97d0289)、[`dbc5f128`](https://github.com/li88iioo/MediaFlux/commit/dbc5f128)、[`480deb74`](https://github.com/li88iioo/MediaFlux/commit/480deb74)、[`ba09ee7d`](https://github.com/li88iioo/MediaFlux/commit/ba09ee7d)、[`118c17ca`](https://github.com/li88iioo/MediaFlux/commit/118c17ca)）。
- 下载待处理聚焦下载失败与待核对结果，整理或 STRM 失败不再引导重复下载；从 RSS 或下载中心重试均沿用首次提交给 qB 的目录，活动列表自动更新，批量失败项继续保留选中（[首次投递目录](https://github.com/li88iioo/MediaFlux/commit/1de395c2)、[`3a4eb0a7`](https://github.com/li88iioo/MediaFlux/commit/3a4eb0a7)、[`d5ff0674`](https://github.com/li88iioo/MediaFlux/commit/d5ff0674)、[`cf21e113`](https://github.com/li88iioo/MediaFlux/commit/cf21e113)）。
- RSS 与媒体追更保留完整集数集合，巡检候选按所属运行原子发布，正确反馈部分下载和取消结果；取消刷新停止后续批次并回滚不完整订阅源，定时通知带出失败原因（[`24602e67`](https://github.com/li88iioo/MediaFlux/commit/24602e67)、[`5be847f3`](https://github.com/li88iioo/MediaFlux/commit/5be847f3)、[`ec6cd553`](https://github.com/li88iioo/MediaFlux/commit/ec6cd553)、[`f59a5c48`](https://github.com/li88iioo/MediaFlux/commit/f59a5c48)、[`d5b77211`](https://github.com/li88iioo/MediaFlux/commit/d5b77211)）。
- STRM 清理按全局实际路径归属保护其他来源，恢复已核验的历史相对索引。旧输出根为符号链接时，核实仍指向原目录后才能清理遗留 STRM。完整、增量与重试统一重复文件选择和过滤策略，提前拒绝视频与伴随扩展名冲突，来源退役时撤销旧任务，增量读取限定到受影响文件（[旧输出目录核验](https://github.com/li88iioo/MediaFlux/commit/188d28f8)、[`8c69a921`](https://github.com/li88iioo/MediaFlux/commit/8c69a921)、[`516418c3`](https://github.com/li88iioo/MediaFlux/commit/516418c3)、[`d837934f`](https://github.com/li88iioo/MediaFlux/commit/d837934f)、[`73cb618a`](https://github.com/li88iioo/MediaFlux/commit/73cb618a)、[`afdabfd1`](https://github.com/li88iioo/MediaFlux/commit/afdabfd1)、[`e89a1c05`](https://github.com/li88iioo/MediaFlux/commit/e89a1c05)、[`71b842a3`](https://github.com/li88iioo/MediaFlux/commit/71b842a3)）。
- 本地整理提供中断写入的已校验重试入口，回执归属原预览；按来源的路径映射保护未完成的 qB 下载，其他来源的任务不会误拦本次回收。临时事务文件名不再因媒体名称过长而写入失败，跨任务沿用已归档身份（[下载路径核对](https://github.com/li88iioo/MediaFlux/commit/3b4563ce)、[`661a1e20`](https://github.com/li88iioo/MediaFlux/commit/661a1e20)、[`0733b599`](https://github.com/li88iioo/MediaFlux/commit/0733b599)、[`42322116`](https://github.com/li88iioo/MediaFlux/commit/42322116)、[`48191305`](https://github.com/li88iioo/MediaFlux/commit/48191305)、[`278e2e7e`](https://github.com/li88iioo/MediaFlux/commit/278e2e7e)）。
- 电影分片身份贯穿命名与冲突判定，预处理保留原始目录名，修正发布编码识别与电影别名核验；手动刮削先搜索完整标题，无结果再尝试单语言名称，结果仍由用户选择（[`bd79937a`](https://github.com/li88iioo/MediaFlux/commit/bd79937a)、[`dcd4b195`](https://github.com/li88iioo/MediaFlux/commit/dcd4b195)、[`6e93cb5c`](https://github.com/li88iioo/MediaFlux/commit/6e93cb5c)、[`f0e6450f`](https://github.com/li88iioo/MediaFlux/commit/f0e6450f)）。
- 媒体反代按运行实例维护播放授权及有界缓存，上游请求 Cookie 相互隔离；保留活动播放范围，正确结算流式失败，允许停用故障上游，并支持已核验 Web 直放经局域网 HTTP 接入（[`df14f6fc`](https://github.com/li88iioo/MediaFlux/commit/df14f6fc)、[`16df8a6c`](https://github.com/li88iioo/MediaFlux/commit/16df8a6c)、[`3cbee495`](https://github.com/li88iioo/MediaFlux/commit/3cbee495)、[`2bc58f0b`](https://github.com/li88iioo/MediaFlux/commit/2bc58f0b)、[`e007dc12`](https://github.com/li88iioo/MediaFlux/commit/e007dc12)）。
- 设置显示与运行时共用默认值，显式空开关保持关闭，空 Cron 保存被拒绝；配置无效或预览过期时不撤销正在使用的运行授权，回滚恢复键缺失与显式空值的区别。修改管理员凭据后撤销旧 Web 会话，备份恢复仅在提交成功后清理回滚日志（[`fde18c3f`](https://github.com/li88iioo/MediaFlux/commit/fde18c3f)、[`9086de99`](https://github.com/li88iioo/MediaFlux/commit/9086de99)、[`e5b668df`](https://github.com/li88iioo/MediaFlux/commit/e5b668df)、[`5f9566de`](https://github.com/li88iioo/MediaFlux/commit/5f9566de)、[`04fef53c`](https://github.com/li88iioo/MediaFlux/commit/04fef53c)、[`c46c852b`](https://github.com/li88iioo/MediaFlux/commit/c46c852b)）。
- Jellyfin 插件只在探测真正成功后登记 STRM 指纹，避免源地址变化且探测失败时沿用旧媒体信息；后台预探测失败不循环重排，单项超时不终止整个队列，加速接入失败时保留联动删除；修正大小写不同的伴随文件归属（[`4a1a5577`](https://github.com/li88iioo/MediaFlux/commit/4a1a5577)、[`60c72870`](https://github.com/li88iioo/MediaFlux/commit/60c72870)、[`3b0b510c`](https://github.com/li88iioo/MediaFlux/commit/3b0b510c)）。
- 整理日志更正和停止操作按用户确认的任务执行。目录刮削支持刷新页面后继续查询，移动失败时回收本次创建的空目录。([日志更正](https://github.com/li88iioo/MediaFlux/commit/fe9879c9)、[目录刮削](https://github.com/li88iioo/MediaFlux/commit/87055553)、[移动失败清理](https://github.com/li88iioo/MediaFlux/commit/a4cc60f0))
- RSS 手动刷新显示各订阅源的部分失败，自动下载遵循各订阅策略；订阅可重新选择继承光鸭离线目录。([部分失败](https://github.com/li88iioo/MediaFlux/commit/52f9f555)、[订阅策略](https://github.com/li88iioo/MediaFlux/commit/6d2c5ec9)、[继承目录](https://github.com/li88iioo/MediaFlux/commit/5eecdcf1))
- 光鸭原画取址和画质查询遇到凭证被拒时，在同一次播放请求内尝试续签一次，覆盖 HTTP 401 和云盘返回的业务码 401。登录页分别显示访问令牌过期、凭证校验失败和暂时无法校验。媒体反代按具体媒体源优先匹配，Android 播放混合片源时保留本地来源。([播放续签](https://github.com/li88iioo/MediaFlux/commit/2a8a7132)、[画质查询](https://github.com/li88iioo/MediaFlux/commit/c5b4abdb)、[凭证状态](https://github.com/li88iioo/MediaFlux/commit/5d4652fe)、[媒体源匹配](https://github.com/li88iioo/MediaFlux/commit/c45eb32d)、[本地来源](https://github.com/li88iioo/MediaFlux/commit/d6ff48ea))
- 全局搜索能找到媒体订阅并打开匹配项目，跳转到下载或整理日志时保留筛选。[订阅搜索](https://github.com/li88iioo/MediaFlux/commit/ddb18d5e) · [日志筛选](https://github.com/li88iioo/MediaFlux/commit/8055e3d0)
- 设置页的连接诊断和预览使用正在编辑的凭据。Telegram 配置保存后可重试待生效的 Bot 重载，STRM 计划预览采用最近一次修改的结果。[凭据草稿](https://github.com/li88iioo/MediaFlux/commit/b8f3afa4) · [Bot 重载](https://github.com/li88iioo/MediaFlux/commit/8c1d7832) · [计划预览](https://github.com/li88iioo/MediaFlux/commit/ce743466)

### 升级说明
- 从 v0.1.16 升级的数据库跨度为 **schema41 → 44**。schema42 为待发送的媒体刷新记录保存目标上游，schema43 为反代手动绑定记录上游身份，schema44 为下载请求保存首次投递给 qB 的目录。升级前的 RSS 失败请求若缺少原目录记录，重试时会提示核对，避免误投到后来修改的目录。升级前停止服务并备份数据目录。schema41 程序无法直接打开 schema44 数据库；若需回退，用 v0.1.16 的离线工具恢复升级前的备份，再启动旧版。新版恢复工具也会保留旧备份的授权格式。[恢复兼容性](https://github.com/li88iioo/MediaFlux/commit/7ed8afe7) · [离线恢复流程](docs/部署指南.md#63-离线恢复与安全回退)
- 升级前的分享转存记录缺少云盘账号标识，只能在原会话匹配。若旧请求仍待核对，先检查目标目录，再决定是否从其他入口重新转存。[历史转存记录](https://github.com/li88iioo/MediaFlux/commit/613cfb94)
- 已有手动绑定会显示“待核对上游”。如依赖某条绑定播放，在“媒体反代”中打开所属实例的播放映射，核对实际 Jellyfin／Emby 上游、条目及光鸭文件后重新建立绑定。([刷新迁移](https://github.com/li88iioo/MediaFlux/commit/c95a41fe)、[绑定迁移](https://github.com/li88iioo/MediaFlux/commit/463fe513))
- 核对整理规则中的“自动回收同版本落选文件”：缺失配置时默认开启；不希望自动回收来源文件时，显式关闭 `GY_ORGANIZE_RECYCLE_DUPLICATES_ENABLED`。该项与“回收被替换的归档旧版本”分别控制（[`e131d784`](https://github.com/li88iioo/MediaFlux/commit/e131d784)）。
- Agent 总开关统一为 `AGENT_LLM_ENABLED`，若旧 Agent 开关关闭而模型开关开启，升级后 Web Agent 会启用，Telegram 按其子开关和凭据接入。反向组合会关闭 Agent。升级前请按需要设置模型总开关。配置与对话历史保留，关闭总开关不自动撤销已交给下载器或整理队列的业务任务（[`c5f308ab`](https://github.com/li88iioo/MediaFlux/commit/c5f308ab)、[`8a0f0bd9`](https://github.com/li88iioo/MediaFlux/commit/8a0f0bd9)）。
- qB 类别按 **显式 `QB_CATEGORY`（含空值）→ 旧 `TG_QB_CATEGORY` → 旧 `RSS_QB_CATEGORY`** 读取，最终所有渠道共用一项；历史两渠道类别不同时，请在下载器设置中核对统一分类。旧 `TG_QB_SAVE_PATH`／`RSS_QB_SAVE_PATH` 不再作为全局保存路径，RSS 特定目录请在各订阅中设置，留空由 qB 决定（[`b73a8305`](https://github.com/li88iioo/MediaFlux/commit/b73a8305)）。
- 自动媒体刷新失败后不再重试，也不保留等待配置的失败积压；核对路径映射后在 Jellyfin／Emby 手动刷新即可，无需重新下载或整理。升级前已排队、无法核实原服务器的任务会在原运行记录中结束并提示手动刷新。刷新已排队或请求已受理不表示媒体服务器已完成扫描（[历史回执](https://github.com/li88iioo/MediaFlux/commit/5f2e0d76)、[`b2db8548`](https://github.com/li88iioo/MediaFlux/commit/b2db8548)、[`7fb0fef1`](https://github.com/li88iioo/MediaFlux/commit/7fb0fef1)）。
- Jellyfin 插件独立升级到 **0.1.6**（程序集／manifest 为 `0.1.6.0`），更新 MediaFlux 主程序不会替换插件；安装后重启 Jellyfin，按需启用 STRM 起播加速。旧版未验证的探测指纹不再用于加速，各条目下次播放成功探测后重新登记，不批量刷新存量媒体库（[`4a1a5577`](https://github.com/li88iioo/MediaFlux/commit/4a1a5577)）；安装方式见[插件指南](docs/jellyfin-plugin.md)。
- [Pathfin（Android）](https://github.com/li88iioo/Pathfin/releases)仍是独立客户端，不随主程序或 Jellyfin 插件升级。开启“STRM 原始地址”后，可连接 MF 反代或原 Jellyfin，通过解析云盘地址直连 CDN；已验证范围为 MF STRM＋光鸭，不将官方 Android 播放器的兼容中继行为等同于 Pathfin，详见[客户端接入说明](docs/strm-cloud-quality.md)（[`dc43e73a`](https://github.com/li88iioo/MediaFlux/commit/dc43e73a)）。

## [0.1.16] - 2026-11-11

### Added
- Agent 新增原生隔离工作区，支持通过 Python／Shell 调用业务 SDK、保存会话工作文件，以及修订和恢复用户私有 Skill；开发环境由 Python 启动，Docker 部署仍为单个容器（[`a778285e`](https://github.com/li88iioo/MediaFlux/commit/a778285e)）。
- 支持针对指定整理日志，在同一确认计划中完成媒体身份、季集纠错与重新整理；返回关联下载请求的整理证据，避免把文件改名等同于已入库（[`0c2b95f3`](https://github.com/li88iioo/MediaFlux/commit/0c2b95f3)、[`23e8769c`](https://github.com/li88iioo/MediaFlux/commit/23e8769c)）。
- 下载中心支持跨页清空当前筛选范围的日志；保留确认期间新增记录，清理日志不影响下载请求、媒体文件及分享重试资格（[`a5a08aa5`](https://github.com/li88iioo/MediaFlux/commit/a5a08aa5)）。

### Changed
- Agent 统一通过工作区调用原生 SDK，退役旧业务工具与 Provider 网关；SDK 方法必须显式声明行为类别，业务写入统一预检、冻结计划、按策略确认并执行。设置写入与 Web 共用运行时刷新入口（[`a778285e`](https://github.com/li88iioo/MediaFlux/commit/a778285e)、[`aa4636e6`](https://github.com/li88iioo/MediaFlux/commit/aa4636e6)、[`c111fedc`](https://github.com/li88iioo/MediaFlux/commit/c111fedc)、[`ad47fd3a`](https://github.com/li88iioo/MediaFlux/commit/ad47fd3a)）。
- 人工季集编号学习独立持久化，清理整理日志后仍可复用；补充下载、整理、网页研究及光鸭多目录操作的内置流程说明（[`8c64ba7e`](https://github.com/li88iioo/MediaFlux/commit/8c64ba7e)、[`d27fd7dd`](https://github.com/li88iioo/MediaFlux/commit/d27fd7dd)、[`3783e4d0`](https://github.com/li88iioo/MediaFlux/commit/3783e4d0)）。
- 简化 Web／Telegram 对话、执行进度与展开详情，支持配置 HTTP 模型服务地址；优化云盘路径查询、递归读取与批量预检，减少重复请求并保留完整性边界（[`a778285e`](https://github.com/li88iioo/MediaFlux/commit/a778285e)、[`510aaa20`](https://github.com/li88iioo/MediaFlux/commit/510aaa20)、[`90be5c39`](https://github.com/li88iioo/MediaFlux/commit/90be5c39)）。
- 数据访问统一由领域仓储负责，通知统一经事件结果入口投递；合并重复 SQL、RSS 健康状态和设置默认值，移除未使用入口及旧整理通知实现。退役未公开的 `ORGANIZE_GROUP_PIPELINE` 环境回退开关（[`554a0882`](https://github.com/li88iioo/MediaFlux/commit/554a0882)、[`27a4e8d1`](https://github.com/li88iioo/MediaFlux/commit/27a4e8d1)、[`35867974`](https://github.com/li88iioo/MediaFlux/commit/35867974)、[`e7f00cc1`](https://github.com/li88iioo/MediaFlux/commit/e7f00cc1)、[`a8b58feb`](https://github.com/li88iioo/MediaFlux/commit/a8b58feb)、[`eb12677a`](https://github.com/li88iioo/MediaFlux/commit/eb12677a)）。
- 更新运行依赖锁、基础镜像与前端构建依赖，统一 npm 官方源与锁文件下载地址，避免构建时因镜像源触发 `EALLOWREMOTE`；容器冒烟新增真实 Agent 沙箱能力检查（[`5188278f`](https://github.com/li88iioo/MediaFlux/commit/5188278f)、[`f5d2cf1a`](https://github.com/li88iioo/MediaFlux/commit/f5d2cf1a)、[`4cbc252b`](https://github.com/li88iioo/MediaFlux/commit/4cbc252b)、[`71d5aed0`](https://github.com/li88iioo/MediaFlux/commit/71d5aed0)）。

### Fixed
- 修复人工学习跨作品误锁定、不完整候选证据授权识别、明确季集调整被自动映射覆盖，以及前置季信息不足时错误换算累计集号；统一文件名清洗和目录上下文取舍（[`d8809ccc`](https://github.com/li88iioo/MediaFlux/commit/d8809ccc)、[`c1660b5b`](https://github.com/li88iioo/MediaFlux/commit/c1660b5b)、[`be5b47a8`](https://github.com/li88iioo/MediaFlux/commit/be5b47a8)、[`858ed80b`](https://github.com/li88iioo/MediaFlux/commit/858ed80b)、[`35cdca0d`](https://github.com/li88iioo/MediaFlux/commit/35cdca0d)）。
- 下载取消后停止尚未提交的后续操作，光鸭下载确认绑定登录凭据代次；下载记录和 Agent 读取保留关联请求状态及已解析文件名（[`2a8ac770`](https://github.com/li88iioo/MediaFlux/commit/2a8ac770)、[`c0f6aee5`](https://github.com/li88iioo/MediaFlux/commit/c0f6aee5)、[`98233047`](https://github.com/li88iioo/MediaFlux/commit/98233047)）。
- RSS 返回明确的重试阻塞原因和剩余冷却时间，取消后停止后续批次；缺少下载来源时在确认前拒绝，并修复空数据库字段导致的全局搜索误命中（[`8950d485`](https://github.com/li88iioo/MediaFlux/commit/8950d485)、[`88456a8b`](https://github.com/li88iioo/MediaFlux/commit/88456a8b)、[`3bbfcb6b`](https://github.com/li88iioo/MediaFlux/commit/3bbfcb6b)、[`6e0cfe16`](https://github.com/li88iioo/MediaFlux/commit/6e0cfe16)）。
- 日志纠错后的 STRM 同步按实际文件变更执行，避免单文件重新整理触发全源扫描；Web 处理完成同步收口 Telegram 原确认卡，跳过确认与日志状态原子结算，STRM 部分完成状态正确展示（[`d1381239`](https://github.com/li88iioo/MediaFlux/commit/d1381239)、[`18c8ac0d`](https://github.com/li88iioo/MediaFlux/commit/18c8ac0d)、[`43816824`](https://github.com/li88iioo/MediaFlux/commit/43816824)、[`4fe9bfff`](https://github.com/li88iioo/MediaFlux/commit/4fe9bfff)）。
- 保留历史裁剪后的用户与回执身份，退役工具调用仅作为历史事实参与上下文；修复工作区错误中的写入状态丢失、超大撤销批次被截断，以及沙箱内存预算下的分配失败（[`fd89ce4a`](https://github.com/li88iioo/MediaFlux/commit/fd89ce4a)、[`40896568`](https://github.com/li88iioo/MediaFlux/commit/40896568)、[`95a19dc1`](https://github.com/li88iioo/MediaFlux/commit/95a19dc1)、[`17276f99`](https://github.com/li88iioo/MediaFlux/commit/17276f99)、[`57980d8c`](https://github.com/li88iioo/MediaFlux/commit/57980d8c)）。
- 资源重排、媒体库集数合并和发现映射统一核验媒体身份；评分查询保留来源失败信息，避免把冲突作品或不完整结果当成确定事实（[`31223fb0`](https://github.com/li88iioo/MediaFlux/commit/31223fb0)、[`0e8cb504`](https://github.com/li88iioo/MediaFlux/commit/0e8cb504)、[`5be88914`](https://github.com/li88iioo/MediaFlux/commit/5be88914)、[`e3d9336f`](https://github.com/li88iioo/MediaFlux/commit/e3d9336f)）。
- 完善 Jellyfin 多分段媒体及明确文件夹删除的联动授权，继续校验实际 STRM、目录和来源范围；插件安装包已独立发布为 0.1.4（[`b9ef751c`](https://github.com/li88iioo/MediaFlux/commit/b9ef751c)、[`67445898`](https://github.com/li88iioo/MediaFlux/commit/67445898)）。
- 修正设置页显式空值的默认值展示、无名离线目录命名差异，以及异常回退时丢失诊断信息的问题；收敛测试导入顺序和时钟依赖（[`f61482e9`](https://github.com/li88iioo/MediaFlux/commit/f61482e9)、[`c4fb39f9`](https://github.com/li88iioo/MediaFlux/commit/c4fb39f9)、[`3a3c9851`](https://github.com/li88iioo/MediaFlux/commit/3a3c9851)、[`b46fbb84`](https://github.com/li88iioo/MediaFlux/commit/b46fbb84)、[`fe491275`](https://github.com/li88iioo/MediaFlux/commit/fe491275)）。

### 升级说明
- 本版本数据库由 **schema36 → 41**，首次启动顺序迁移人工季集学习、下载验收目标、撤销私有快照、缺集工作流来源和分享重试计数。已有任务、关联及历史记录按迁移规则保留；没有有效私有快照的旧撤销记录需要重新预检。
- 升级前停止服务并完整备份数据目录，校验备份；迁移前自动备份失败会阻止启动。回退时必须停止服务，按[离线恢复流程](docs/部署指南.md#63-离线恢复与安全回退)恢复升级前数据库与配套配置，再启动旧版；不要让 schema36 程序打开 schema41 数据库。
- Docker 仍只需要一个 MediaFlux 容器。使用新版 Agent 时，在原 Compose 服务中补齐 `security_opt: [seccomp=unconfined, apparmor=unconfined]`，并重新创建容器；仅更新镜像或重启旧容器不会生效。宿主必须支持 user namespace；工作区内层仍使用 Bubblewrap、seccomp 和独立权限隔离，详见[部署指南](docs/部署指南.md)。
- 从旧运行锁布局升级时，停止所有共用数据目录的服务，将镜像固定为 `ghcr.io/li88iioo/mediaflux:0.1.16`，拉取后执行 `docker compose run --rm --no-deps --pull never mediaflux python mediaflux.py runtime-migrate`，成功后再重新创建服务。该命令收纳旧锁和陈旧 PID，不移动业务数据；保留根目录 `.mediaflux-runtime-lifecycle.lock`，不要手工清锁。源码部署使用相同数据路径配置执行对应 Python 命令。
- 原 Agent 对话、审计和执行回执保留；退役 Provider 的旧待确认计划失效，需通过原生入口重新预检。中断写入保持待核对，不自动重放；不要把旧对话中的工具调用当作新的操作授权。
- Jellyfin 插件与 Pathfin 仍是独立安装包。需要本次关联的多分段／文件夹删除修复时，安装 Jellyfin 插件 0.1.4；更新主程序镜像不会替换插件。

## [0.1.15] - 2026-10-31

### Added
- 新增签名 STRM 的云盘画质查询与解析接口，供支持该协议的客户端选择云盘已有版本；一个媒体仍只需要一个 STRM，不创建云端转码任务（[`9853f8cc`](https://github.com/li88iioo/MediaFlux/commit/9853f8cc)）。
- MF 302 反代在播放信息中保留云盘画质入口，并通过当前连接入口提供查询，支持 Pathfin 经公网反代接入；文档补充前置代理改写 Host 或遗漏公网端口时的客户端处理方式（[`5dd49053`](https://github.com/li88iioo/MediaFlux/commit/5dd49053)、[`18a65db6`](https://github.com/li88iioo/MediaFlux/commit/18a65db6)、[`39961019`](https://github.com/li88iioo/MediaFlux/commit/39961019)）。
- 整理日志支持批量选择媒体移入光鸭回收站，并清理本次操作后变空的父目录（[`07ac0ae8`](https://github.com/li88iioo/MediaFlux/commit/07ac0ae8)）。

### Changed
- 整理日志回收成功独立显示“已删除”，不再计入整理失败；删除后的本地清理使用精准目标，避免整源 STRM 扫描（[`abd5e9f8`](https://github.com/li88iioo/MediaFlux/commit/abd5e9f8)、[`6273f5b6`](https://github.com/li88iioo/MediaFlux/commit/6273f5b6)）。
- Jellyfin 插件链路移除仅允许 12.2 的小版本限制，映射统一从 MediaFlux 同步，并补充在线安装更新清单及图标；插件安装包仍独立发布（[`6705b73f`](https://github.com/li88iioo/MediaFlux/commit/6705b73f)）。
- 下载验证通知统一读取持久化事实，日历元数据刷新不再延长旧排期事实的新鲜度（[`02879f37`](https://github.com/li88iioo/MediaFlux/commit/02879f37)、[`68e42df4`](https://github.com/li88iioo/MediaFlux/commit/68e42df4)）。

### Fixed
- 手动整理与日志身份修正尊重明确选择的 MetaTube 条目，保留选择来源和确认时的文件版本；后续 STRM 交接被拒绝时明确反馈，避免看似成功但未完成同步（[`75046a2e`](https://github.com/li88iioo/MediaFlux/commit/75046a2e)、[`d0ba006f`](https://github.com/li88iioo/MediaFlux/commit/d0ba006f)、[`d57e7aee`](https://github.com/li88iioo/MediaFlux/commit/d57e7aee)、[`12d37c1d`](https://github.com/li88iioo/MediaFlux/commit/12d37c1d)）。
- 归档名称统一等价间隔点，避免同一媒体因“·／‧”产生重复目录；电影标题与花絮标记分开判断（[`a1cd0b38`](https://github.com/li88iioo/MediaFlux/commit/a1cd0b38)、[`0b2deb8d`](https://github.com/li88iioo/MediaFlux/commit/0b2deb8d)）。
- 修复整理取消、回执结算和重启恢复：保留已完成组及操作事实，恢复送回目录的执行回执，取消贯穿空目录清理，避免重新执行已完成的写入（[`1920fcd4`](https://github.com/li88iioo/MediaFlux/commit/1920fcd4)、[`270e0858`](https://github.com/li88iioo/MediaFlux/commit/270e0858)、[`636f9ffa`](https://github.com/li88iioo/MediaFlux/commit/636f9ffa)、[`7c2d3ac2`](https://github.com/li88iioo/MediaFlux/commit/7c2d3ac2)）。
- STRM 修复元数据消费者异常后的锁释放、失败回执恢复、来源退役前旧路径清理，以及来源配置发布与文件写入并发；旧同步事实不再覆盖后到的新变化（[`cc025a7e`](https://github.com/li88iioo/MediaFlux/commit/cc025a7e)、[`0354c8da`](https://github.com/li88iioo/MediaFlux/commit/0354c8da)、[`32d41b40`](https://github.com/li88iioo/MediaFlux/commit/32d41b40)、[`87657a63`](https://github.com/li88iioo/MediaFlux/commit/87657a63)、[`4109fd42`](https://github.com/li88iioo/MediaFlux/commit/4109fd42)）。
- RSS 投递回执绑定稳定的下载请求和目标，取消后释放对应集数占用，清理时保留未决回执；重试不再错误归属到后续请求（[`25fb3304`](https://github.com/li88iioo/MediaFlux/commit/25fb3304)、[`3db9745f`](https://github.com/li88iioo/MediaFlux/commit/3db9745f)、[`358ef5dd`](https://github.com/li88iioo/MediaFlux/commit/358ef5dd)、[`419ad2c2`](https://github.com/li88iioo/MediaFlux/commit/419ad2c2)）。
- 下载已受理结果不再因展示日志失败而丢失；多目标提交等待全部回执结算，qB 去重与任务身份核验保持同一提交范围。光鸭已核验的单文件 BT 不再携带不适用的文件索引，并保留远端失败原因（[`98eac111`](https://github.com/li88iioo/MediaFlux/commit/98eac111)、[`1a3d62d8`](https://github.com/li88iioo/MediaFlux/commit/1a3d62d8)、[`669d299f`](https://github.com/li88iioo/MediaFlux/commit/669d299f)、[`6ea4d02a`](https://github.com/li88iioo/MediaFlux/commit/6ea4d02a)、[`e19faf32`](https://github.com/li88iioo/MediaFlux/commit/e19faf32)、[`df446d69`](https://github.com/li88iioo/MediaFlux/commit/df446d69)）。
- 更新爱盼资源接口，Mikan 各端点独立保留读取时间，BTBtla 首批资源采用流式读取；聚合检索保留来源受限状态，避免把不完整结果当成完整搜索（[`9f09de11`](https://github.com/li88iioo/MediaFlux/commit/9f09de11)、[`0e457e7c`](https://github.com/li88iioo/MediaFlux/commit/0e457e7c)、[`3f1944f0`](https://github.com/li88iioo/MediaFlux/commit/3f1944f0)、[`89aba6ba`](https://github.com/li88iioo/MediaFlux/commit/89aba6ba)）。
- 探索收藏状态跨卡片和缓存视图保持一致；分页失败可在原位置重试，只有结果被接纳后才提交分页与查询快照（[`5d1602c7`](https://github.com/li88iioo/MediaFlux/commit/5d1602c7)、[`a05d5ace`](https://github.com/li88iioo/MediaFlux/commit/a05d5ace)、[`f00678e0`](https://github.com/li88iioo/MediaFlux/commit/f00678e0)、[`9e4b8955`](https://github.com/li88iioo/MediaFlux/commit/9e4b8955)）。
- Agent 保留推荐过滤约束、后台结果和被限流拒绝的待确认状态；取消计划结算完成后再释放会话，持久化异常不再泄漏回合占用。Telegram 整理通知和控制确认卡保留原话题（[`d5923089`](https://github.com/li88iioo/MediaFlux/commit/d5923089)、[`46aa9420`](https://github.com/li88iioo/MediaFlux/commit/46aa9420)、[`ce017856`](https://github.com/li88iioo/MediaFlux/commit/ce017856)、[`22f0010f`](https://github.com/li88iioo/MediaFlux/commit/22f0010f)、[`7973c1dd`](https://github.com/li88iioo/MediaFlux/commit/7973c1dd)、[`8f18f9f4`](https://github.com/li88iioo/MediaFlux/commit/8f18f9f4)、[`17cfad2b`](https://github.com/li88iioo/MediaFlux/commit/17cfad2b)）。
- 整理探测、媒体库刷新和通知恢复在启动失败后继续重试，通知快照在同一写入事务内验证（[`a118bd14`](https://github.com/li88iioo/MediaFlux/commit/a118bd14)、[`c12569e0`](https://github.com/li88iioo/MediaFlux/commit/c12569e0)、[`045e0e23`](https://github.com/li88iioo/MediaFlux/commit/045e0e23)、[`bfc354dd`](https://github.com/li88iioo/MediaFlux/commit/bfc354dd)）。
- 备份只读快照正确处理特殊 SQLite 路径；非法 Unicode 签名及 CSRF 令牌不再引发服务器异常；代理编辑器异步响应绑定发起时的会话（[`96881780`](https://github.com/li88iioo/MediaFlux/commit/96881780)、[`7c98c275`](https://github.com/li88iioo/MediaFlux/commit/7c98c275)、[`bad01e10`](https://github.com/li88iioo/MediaFlux/commit/bad01e10)、[`e07df015`](https://github.com/li88iioo/MediaFlux/commit/e07df015)）。

### 升级说明
- 本版本数据库由 schema35 → 36；从 v0.1.14 升级时自动迁移 RSS 投递归属，保留下载请求、目标及历史回执关联。
- 升级前停止服务并完整备份配置、凭据和数据库；需要回退时停止服务，按离线恢复流程恢复升级前数据，不要让 schema35 程序打开 schema36 数据库。
- 云盘画质切换需要支持 MediaFlux 协议的客户端；Pathfin 需启用 STRM 原始地址播放。仅列出云盘已有档位，可能只有原画；本版不提供官方 Jellyfin Web／客户端云盘切档适配。
- Jellyfin 插件与 Pathfin 为独立安装包，不随 MediaFlux 镜像更新。旧插件手动映射应重新从 MediaFlux 同步后再启用联动。

## [0.1.14] - 2026-10-22

### Added
- 设置页新增 Tavily API Key 只读连接测试，支持测试尚未保存的输入，并区分认证失败和服务暂不可用（[`319f1887`](https://github.com/li88iioo/MediaFlux/commit/319f1887)）。
- 新增独立的本地网页正文读取及开关、超时和缓存配置；Tavily 保留搜索职责，正文读取不再依赖 Tavily Extract 或消耗搜索额度，仅抓取公开 HTTPS HTML/文本，不执行网页 JavaScript（[`1431bc85`](https://github.com/li88iioo/MediaFlux/commit/1431bc85)）。
- Agent 支持按名称、扩展名、大小与类型规则筛选光鸭目录，预览并确认后批量移动、移入回收站、平铺目录或清理本次变空的子目录；重名可保留两份，不提供覆盖模式，扫描不完整时不生成执行计划（[`654139a9`](https://github.com/li88iioo/MediaFlux/commit/654139a9)）。
- Telegram 支持话题隔离、会话模型选择与分页菜单；选择或取消后收起按钮，首条消息及后续回复使用相同话题路由（[`6d8d73a7`](https://github.com/li88iioo/MediaFlux/commit/6d8d73a7)、[`be6fb4f3`](https://github.com/li88iioo/MediaFlux/commit/be6fb4f3)、[`e545d4aa`](https://github.com/li88iioo/MediaFlux/commit/e545d4aa)）。
- Agent 增加流式显示开关、按实际媒体库范围查询最近入库、核对公网推荐与本地库存，以及整批资源预检与提交能力（[`37f56dae`](https://github.com/li88iioo/MediaFlux/commit/37f56dae)、[`be7ac825`](https://github.com/li88iioo/MediaFlux/commit/be7ac825)、[`2015239c`](https://github.com/li88iioo/MediaFlux/commit/2015239c)、[`6809bb3b`](https://github.com/li88iioo/MediaFlux/commit/6809bb3b)）。
- 整理日志支持通过预览批量修正媒体身份；RSS 增加 12/24 小时刷新间隔；探索页增加空闲隐藏的返回顶部按钮（[`781d4329`](https://github.com/li88iioo/MediaFlux/commit/781d4329)、[`1bf0632b`](https://github.com/li88iioo/MediaFlux/commit/1bf0632b)、[`4d200b93`](https://github.com/li88iioo/MediaFlux/commit/4d200b93)）。

### Changed
- Agent 按领域拆分业务与内核职责，分离回合、模型流、工具执行和终态处理；只读探索使用固定有界额度，不再靠成功读取逐次增加规划额度（[`852dbb4d`](https://github.com/li88iioo/MediaFlux/commit/852dbb4d)、[`479131ae`](https://github.com/li88iioo/MediaFlux/commit/479131ae)、[`10ec9bdd`](https://github.com/li88iioo/MediaFlux/commit/10ec9bdd)、[`68eeee23`](https://github.com/li88iioo/MediaFlux/commit/68eeee23)）。
- 整理统一单文件身份与季集规划、主文件和伴随文件事务及失败补偿；媒体推荐和偏好下沉到共享业务层，避免 Web 与 Agent 各自实现（[`3fe15878`](https://github.com/li88iioo/MediaFlux/commit/3fe15878)、[`50b1e996`](https://github.com/li88iioo/MediaFlux/commit/50b1e996)、[`1163b31c`](https://github.com/li88iioo/MediaFlux/commit/1163b31c)）。
- 首次安装收敛为 Web 初始化流程；配置校验、持久发布与运行快照使用统一事务入口（[`bc9d6e85`](https://github.com/li88iioo/MediaFlux/commit/bc9d6e85)、[`4dea3297`](https://github.com/li88iioo/MediaFlux/commit/4dea3297)）。
- RSS 条目统一分页浏览，批量全选限定当前页；媒体订阅与收藏清单支持逐页读全，按真实媒体身份解析订阅状态，不再将首批返回当作完整清单。同批订阅复用相同范围的库存快照，减少重复读取（[`5f914b97`](https://github.com/li88iioo/MediaFlux/commit/5f914b97)、[`76ac2027`](https://github.com/li88iioo/MediaFlux/commit/76ac2027)、[`0d770bc7`](https://github.com/li88iioo/MediaFlux/commit/0d770bc7)）。
- Jellyfin 插件删除媒体后，仅在云盘回收已确认时精准退役对应 STRM／元数据索引及关联任务，不再触发整个来源的扫描与媒体库刷新；本地媒体删除仍由 Jellyfin 负责（[`85258af7`](https://github.com/li88iioo/MediaFlux/commit/85258af7)）。
- 索引站独立配置，区分前端搜索和 Agent 来源权限；资源目录先完成分页再应用结果上限。公网磁力在下载接入边界补充 Tracker，移除固定片名别名推断（[`275fe24b`](https://github.com/li88iioo/MediaFlux/commit/275fe24b)、[`4c867b68`](https://github.com/li88iioo/MediaFlux/commit/4c867b68)、[`9facc6d6`](https://github.com/li88iioo/MediaFlux/commit/9facc6d6)、[`705471ba`](https://github.com/li88iioo/MediaFlux/commit/705471ba)、[`5bcba2a5`](https://github.com/li88iioo/MediaFlux/commit/5bcba2a5)）。
- 刷新 Python 3.13 发布哈希锁，升级 FastAPI、Starlette、Pydantic、HTTP 客户端及加密依赖；更新 Node/Python 基础镜像摘要，构建使用 Node 24.22.1、npm 12.2.0，并升级静态压缩、Ruff 和 Playwright 工具链（[`78c1a25e`](https://github.com/li88iioo/MediaFlux/commit/78c1a25e)、[`f3bc1a21`](https://github.com/li88iioo/MediaFlux/commit/f3bc1a21)、[`5a0bae21`](https://github.com/li88iioo/MediaFlux/commit/5a0bae21)）。
- 本地 Lucide/GSAP 更新并纳入 npm 精确锁定，测试校验分发文件与锁定包字节一致；Jellyfin 插件测试依赖更新，运行兼容目标仍保持 Jellyfin 12.2（[`5a0bae21`](https://github.com/li88iioo/MediaFlux/commit/5a0bae21)、[`765cf6dc`](https://github.com/li88iioo/MediaFlux/commit/765cf6dc)）。

### Fixed
- 按 TMDB ID 的单项存在性／剧集候选查询复用统一分页库存读取，移除未受支持的服务端等值过滤；库存未扫描完整时不再把未命中报告为不存在（[`de66b8ce`](https://github.com/li88iioo/MediaFlux/commit/de66b8ce)）。
- 媒体库存统一展开电影合集成员，不再把 Jellyfin / Emby 的界面折叠清单当作完整库存，避免推荐重复的已入库影片（[`c099e8e9`](https://github.com/li88iioo/MediaFlux/commit/c099e8e9)）。
- 连续对话按窗口剩余容量保留最近查询工具的 Schema，仍重新核验当前权限；修复能力召回把工具示例中的“排除已入库”误当成工具动作，导致推荐工具被压低的问题（[`59d4ed53`](https://github.com/li88iioo/MediaFlux/commit/59d4ed53)、[`73c65809`](https://github.com/li88iioo/MediaFlux/commit/73c65809)）。
- 修复 Agent 中断流、跨轮约束、部分查询失败和确认后后台任务的状态交接；停止、过期确认及重试保留执行身份，不把提交、检查或文件移动当作入库完成（[`077ea313`](https://github.com/li88iioo/MediaFlux/commit/077ea313)、[`fc9adc27`](https://github.com/li88iioo/MediaFlux/commit/fc9adc27)、[`0f7fae6b`](https://github.com/li88iioo/MediaFlux/commit/0f7fae6b)、[`42f2cd6c`](https://github.com/li88iioo/MediaFlux/commit/42f2cd6c)）。
- 日历查询自动补齐请求范围；缺集搜索排除明确错集/错作品候选，媒体库存支持合并集文件；推荐翻页保留来源偏移（[`e60a79c8`](https://github.com/li88iioo/MediaFlux/commit/e60a79c8)、[`b2cac42d`](https://github.com/li88iioo/MediaFlux/commit/b2cac42d)、[`6207504a`](https://github.com/li88iioo/MediaFlux/commit/6207504a)、[`24212db5`](https://github.com/li88iioo/MediaFlux/commit/24212db5)）。
- RSS 条目与下载中心重试共享状态，未处理条目优先排序，耗尽重试的提醒不丢失；电影追更预览与执行复用相同观察事实，策略和范围原子更新（[`226a2c01`](https://github.com/li88iioo/MediaFlux/commit/226a2c01)、[`ed615a3f`](https://github.com/li88iioo/MediaFlux/commit/ed615a3f)、[`eea85ed6`](https://github.com/li88iioo/MediaFlux/commit/eea85ed6)、[`33f58359`](https://github.com/li88iioo/MediaFlux/commit/33f58359)、[`47e11608`](https://github.com/li88iioo/MediaFlux/commit/47e11608)）。
- 下载提交时钟与进度更新时间分离；重启后恢复尚未开始的整理交接；显示名称补齐不改变原有下载路由（[`f2bb8467`](https://github.com/li88iioo/MediaFlux/commit/f2bb8467)、[`f52e13e1`](https://github.com/li88iioo/MediaFlux/commit/f52e13e1)、[`8fbc0d33`](https://github.com/li88iioo/MediaFlux/commit/8fbc0d33)）。
- STRM 元数据输出与刷新绑定同一冻结根目录，恢复中断后的未索引安装，保留同步期间到达的增量变化；完整性不足时不执行删除型清理（[`7e74db7d`](https://github.com/li88iioo/MediaFlux/commit/7e74db7d)、[`49b7aa4f`](https://github.com/li88iioo/MediaFlux/commit/49b7aa4f)、[`1188ccb4`](https://github.com/li88iioo/MediaFlux/commit/1188ccb4)、[`7f288bfc`](https://github.com/li88iioo/MediaFlux/commit/7f288bfc)）。
- 修复索引器取消请求后浏览器会话提前释放，以及媒体代理握手取消时连接泄漏；探索弹窗释放关闭后的结果，侧栏展开收起时文字不再换行跳变（[`9a2e9301`](https://github.com/li88iioo/MediaFlux/commit/9a2e9301)、[`cd437066`](https://github.com/li88iioo/MediaFlux/commit/cd437066)、[`ab799610`](https://github.com/li88iioo/MediaFlux/commit/ab799610)、[`daed6895`](https://github.com/li88iioo/MediaFlux/commit/daed6895)）。
- 启动与备份并发测试显式隔离首次模块导入，消除单独运行与全量套件之间的顺序依赖，保留原锁顺序与备份完整性断言（[`acb41080`](https://github.com/li88iioo/MediaFlux/commit/acb41080)）。
- 整理人工确认重新核对冻结文件与实际执行规则，避免无关配置变化误报“整理规则已变化”；排队受理持久化后再回复，迟到的受理回执不覆盖已完成结果，Telegram 确认回执按序交付（[`eb66e30c`](https://github.com/li88iioo/MediaFlux/commit/eb66e30c)、[`479762ad`](https://github.com/li88iioo/MediaFlux/commit/479762ad)）。
- NSFW 自动识别、日志重新整理与分段处理复用相同番号清洗逻辑，正确处理紧凑文件名、字幕／版本后缀和域名噪声，修复搜索能找到候选却因原文件名校验失败而无法重新整理的问题（[`1c9fe966`](https://github.com/li88iioo/MediaFlux/commit/1c9fe966)、[`3d77a09d`](https://github.com/li88iioo/MediaFlux/commit/3d77a09d)）。
- 整理日志重新执行须有当前成功预览，提交前检查日志快照及云端文件是否过期；切换记录后，旧请求或错误不再覆盖当前详情（[`0b8793e3`](https://github.com/li88iioo/MediaFlux/commit/0b8793e3)、[`d1d323a9`](https://github.com/li88iioo/MediaFlux/commit/d1d323a9)、[`a9220e33`](https://github.com/li88iioo/MediaFlux/commit/a9220e33)）。
- 整理日志清除仅作用于当前来源、状态及关键词匹配的记录，保留运行中和待确认关联记录；本地整理补齐历史分页与分批清除，清除记录不删除媒体文件（[`3f01d952`](https://github.com/li88iioo/MediaFlux/commit/3f01d952)、[`7a5d6867`](https://github.com/li88iioo/MediaFlux/commit/7a5d6867)）。
- 统一下载、订阅和通知中的后处理状态：部分目标失败、整理或 STRM 交接失败仍标为“需要处理”，不会被下载已完成掩盖；错误通知脱敏，并保留对应恢复入口（[`a4b50ce1`](https://github.com/li88iioo/MediaFlux/commit/a4b50ce1)、[`a5cb2d85`](https://github.com/li88iioo/MediaFlux/commit/a5cb2d85)、[`8a6fd2de`](https://github.com/li88iioo/MediaFlux/commit/8a6fd2de)、[`8b7409f3`](https://github.com/li88iioo/MediaFlux/commit/8b7409f3)、[`0a374cd8`](https://github.com/li88iioo/MediaFlux/commit/0a374cd8)）。
- STRM 选中重试与批量重试共用失败恢复链路；元数据手动恢复与后台安装、确认及刷新交接统一，已安装但确认中断的文件可复用，避免重复下载或排队（[`f9d872ae`](https://github.com/li88iioo/MediaFlux/commit/f9d872ae)、[`e06b5790`](https://github.com/li88iioo/MediaFlux/commit/e06b5790)）。
- RSS 刷新结果绑定同一订阅配置修订并原子提交；重试预检失败保留原下载受理回执与状态，不把已受理任务误当作未提交（[`09f30581`](https://github.com/li88iioo/MediaFlux/commit/09f30581)、[`6ae00fae`](https://github.com/li88iioo/MediaFlux/commit/6ae00fae)）。
- 分享转存的回执绑定确认时的预览、文件选择与目标目录；修改链接或切换预览后，旧异步结果不再覆盖当前状态（[`50a9f0de`](https://github.com/li88iioo/MediaFlux/commit/50a9f0de)）。
- 库存查询的降级与缺集审计保留扫描不完整状态，不将未知库存报告为未入库；自动化通知保留创建时的 Telegram 话题，局部修改每日摘要规则不再重置未修改的发送时间（[`a046ad79`](https://github.com/li88iioo/MediaFlux/commit/a046ad79)、[`e6b6918b`](https://github.com/li88iioo/MediaFlux/commit/e6b6918b)、[`c14c961f`](https://github.com/li88iioo/MediaFlux/commit/c14c961f)）。

### Security
- 更新 certifi 至 2026.10.19，并提高 aiohttp、urllib3、multidict 和 pip 的安装下限；Node 构建阶段先更新同发行版 Alpine 系统包与 CA bundle，再安装 npm 依赖，修复固定基础镜像仍携带受影响的 emSign G3 根证书及旧版 zlib 的问题（[`78c1a25e`](https://github.com/li88iioo/MediaFlux/commit/78c1a25e)、[`5a0bae21`](https://github.com/li88iioo/MediaFlux/commit/5a0bae21)）。

### Removed
- 退役未使用的 `POST /api/offline/preview`、`POST /api/offline/submit`，资源接入复用统一下载链路；离线规则查询与配置保留（[`fa894152`](https://github.com/li88iioo/MediaFlux/commit/fa894152)）。
- 移除独立依赖安全扫描工作流及其发布前置依赖，不再定时扫描或因此阻塞构建；已有依赖更新、证书修复、单元测试、浏览器测试和容器冒烟门禁保留（[`262b1e06`](https://github.com/li88iioo/MediaFlux/commit/262b1e06)）。

### 升级说明
- 本版本数据库由 schema31 → 35；从 v0.1.13 升级时自动执行连续迁移，增加下载展示名称、后台轮询索引、巡检周期身份和独立下载提交时钟，保留已有任务与历史记录。
- 升级前请停止服务，对配置、凭据和数据库进行完整离线备份；WAL 模式下不要在运行中只复制主 `.db` 文件。先确认数据卷与 STRM 输出目录的挂载和运行账户权限。
- 回退必须停止服务，并按离线恢复流程恢复升级前配置和数据库；不要直接让 schema31 程序打开 schema35 数据库。
- Web 与 Telegram 功能及外部来源仍取决于各自配置。已有历史确认、未知远端写入结果需要按当前状态复核，不应通过反复提交来验证升级。
- 自建 API 客户端需适配分页响应：`/api/rss/entries` 的响应数据改为含 `items/total/offset/limit/has_more` 的对象；`/api/subscriptions/media`、`/api/subscriptions/watchlist`、`/api/discovery/watchlist` 改为含 `items/total/has_more/next` 的对象。旧离线预览与提交接口已移除，外部脚本不能继续调用；项目内 Web、Telegram 与 Agent 调用已迁移。

### 已知限制
- 外部索引、云盘离线下载与模型服务可能超时或限流；下载受理不代表媒体已传输完成。发布组季集映射仍需可核验依据。
- 自动化通过与有界真实对话验收不等于所有模型、所有媒体和全部生产任务都已验证；未覆盖的第三方环境仍需部署后按自身配置验收。
- 依赖更新不代表镜像已无漏洞：本次核查仍发现 Debian 运行系统包及 npm/pip 内置依赖的已知公告，其中部分尚无发行方修复；安全核查需单独执行，不能据此保证规避未知零日漏洞。

## [0.1.13] - 2026-09-19

### Added
- 媒体发现新增经过核验的动漫日历，并可通过 Agent 查询；日历卡片沿用资源展示模式（[`0dbfb99`](https://github.com/li88iioo/MediaFlux/commit/0dbfb99268881ed248e4272f3c81c7113febe7d8)、[`d2318f4`](https://github.com/li88iioo/MediaFlux/commit/d2318f46d9fa313c0ea4460b3f7aa1bb27ace207)）。
- Agent 支持一次核对多部剧集的真实媒体库存与已播缺集，并将多作品资源候选带入同一批次预检和确认（[`4b5a484`](https://github.com/li88iioo/MediaFlux/commit/4b5a48460565819d5be4b7d5e4309ab48f6eb512)、[`6fdf6ef`](https://github.com/li88iioo/MediaFlux/commit/6fdf6efeb81d57f7cb767c23c5c2b5b34e6ffee4)）。
- 增加复杂季集编号的受限研究能力、统一光鸭剧集命名计划，以及复用现有识别器的文件名预览工具；研究结果仍需证据与确认（[`9b05516`](https://github.com/li88iioo/MediaFlux/commit/9b05516769a32ced0547088ec7c740f579317d5d)、[`5622798`](https://github.com/li88iioo/MediaFlux/commit/5622798f1c0f19b5dedaef59f1fd010eb4cf3fe9)、[`30bc181`](https://github.com/li88iioo/MediaFlux/commit/30bc181794b1b7281acf716f2486bb4541c43ff5)）。
- 设置页显示经实际认证核验的豆瓣 dbcl2 Cookie 状态；失败原因与未能确认状态不会被当成有效登录（[`2045ddc`](https://github.com/li88iioo/MediaFlux/commit/2045ddc569f0eae076f7b7239e1e4e84b06ff429)）。

### Changed
- 发布格式教学保留后端与 Agent 的确认后复用能力，移除独立前端教学工作台和聊天输入框教学按钮，避免重复入口（[`fb985a3`](https://github.com/li88iioo/MediaFlux/commit/fb985a32a99055094527fd829772b2171fab8e96)、[`c7689eb`](https://github.com/li88iioo/MediaFlux/commit/c7689eb3623371e54ef00252d812431c6b8af059)、[`2120fb2`](https://github.com/li88iioo/MediaFlux/commit/2120fb24bcc79574316e2c97fc107203e1c4a5f6)、[`bbb37ec`](https://github.com/li88iioo/MediaFlux/commit/bbb37ec0df330509a84c881bb619f5948f287eee)）。
- 确认按钮统一作为任务授权继续点：Web 与 Telegram 在确认后接回同一会话执行循环，并核对真实工具回执，不把“任务已启动”当成整个请求已完成（[`2284bc5`](https://github.com/li88iioo/MediaFlux/commit/2284bc5c85b5417e6df4c782885f304a3af85219)、[`f9453db`](https://github.com/li88iioo/MediaFlux/commit/f9453db6f2678f51eb18c607c43502121771452c)、[`fbed218`](https://github.com/li88iioo/MediaFlux/commit/fbed218c8a110d6f272aecd08538fbb7bcafb927)）。
- 云盘媒体清洗与目录迁移可合并进一次确认；普通移动不再重复改名，上传经同一可核验任务链路完成（[`1315f66`](https://github.com/li88iioo/MediaFlux/commit/1315f66ce687e1d15c2da17f055bbca0f1936d80)、[`634fd1b`](https://github.com/li88iioo/MediaFlux/commit/634fd1b9c9fd3ad12180182a096db362efb987d7)、[`caa9611`](https://github.com/li88iioo/MediaFlux/commit/caa96115d783511cf3456f0f47e95d9a54001b0e)）。
- 统一云盘文件变更的 STRM 联动，只校准受影响的已配置来源；空目录创建和无关目录操作不触发媒体同步，同时保留原大批量改名能力（[`76cd962`](https://github.com/li88iioo/MediaFlux/commit/76cd9622b77273a4c23d998aba7a1370f71cdc14)、[`1437e51`](https://github.com/li88iioo/MediaFlux/commit/1437e51da5ac43a93f6671d81d41017e6961d13b)）。
- 本地整理只保留持久执行链，任务与下载回执原子提交；共享目录遍历、目标批量快照和同次预览的源季集证据，减少重复解析与读取（[`d59e03e`](https://github.com/li88iioo/MediaFlux/commit/d59e03ef918e1fc1b0829a5fc4392e83700694d3)、[`4605f60`](https://github.com/li88iioo/MediaFlux/commit/4605f60680d655d0eea6028a9fecc941055ac461)、[`f1ddec2`](https://github.com/li88iioo/MediaFlux/commit/f1ddec2d3e904e231cc73a0c138907750c4f2b93)、[`812ea8d`](https://github.com/li88iioo/MediaFlux/commit/812ea8d7f5334f21dbac41b320f7a7e4c760c3cf)、[`609900a`](https://github.com/li88iioo/MediaFlux/commit/609900a6442e976315c3dbbc68900df161faa281)）。
- 收敛数据库启动恢复与迁移入口、RSS 下载提交、订阅搜索诊断、播放 GET/HEAD 入口和 STRM 索引清理；移除未使用的发布/维护及通知续租接口（[`d06515f`](https://github.com/li88iioo/MediaFlux/commit/d06515f38d0ce72edd3b5a5e3f4ad5d12dab15cf)、[`d67968b`](https://github.com/li88iioo/MediaFlux/commit/d67968b287fb827ac3bd706e3e22d662ea1f88b7)、[`104f81b`](https://github.com/li88iioo/MediaFlux/commit/104f81b3e734d434fe5287d6ec70416f95756bbb)、[`73dfbd5`](https://github.com/li88iioo/MediaFlux/commit/73dfbd521b2bb3a2cffc638dc3b6bee50dc1a084)、[`cb3b1c8`](https://github.com/li88iioo/MediaFlux/commit/cb3b1c8f8af32f5c3a28ecb1a548b377e51fe180)、[`8412e11`](https://github.com/li88iioo/MediaFlux/commit/8412e119894d50615c5619b08cc91403c783b71f)、[`a904ad9`](https://github.com/li88iioo/MediaFlux/commit/a904ad9f30e975eceb1bd2a09766fe302ed942a8)、[`310ff76`](https://github.com/li88iioo/MediaFlux/commit/310ff763bc7743002888e3f750e08a527c54bab7)）。

### Fixed
- 修复 Telegram Agent 操作完成或取消后按钮残留、已处理批次重新回到选择界面，以及编辑失败后旧卡未收尾；多阶段确认同步转交候选状态，无进度事件时也保留群组话题（[`a6dc430`](https://github.com/li88iioo/MediaFlux/commit/a6dc430408832dbc9aea2c35ff3b97845976f011)）。
- 普通资源搜索先供 Agent 核对，不再把旧集或无关命中自动显示为资源卡；只展示明确筛选的候选，同一轮新结果替换旧卡、空结果移除旧卡。会话恢复按当前候选关联确认计划，并保留筛选后的下载确认链路（[`a5f7f80`](https://github.com/li88iioo/MediaFlux/commit/a5f7f809939d20dc76c30e957cb5784eae7da9ec)）。
- 修复 GM-Team 等分类双语标题、发布组季号/总集号、特别篇和正片混组；数字前缀番号、显式 TV 映射尾集号和人工季集映射不再被错误清洗或覆盖（[`e06f049`](https://github.com/li88iioo/MediaFlux/commit/e06f0492c9f31c0cdd0cbf665495ddbb4391cd27)、[`4ac9ba9`](https://github.com/li88iioo/MediaFlux/commit/4ac9ba9a10155444f983cdba601a77609d4151f7)、[`74e6a93`](https://github.com/li88iioo/MediaFlux/commit/74e6a93b654707be5601fbaa45a1200500af3aea)、[`5b69c9e`](https://github.com/li88iioo/MediaFlux/commit/5b69c9e832c5d152acb1d22960226444ec9eadb8)、[`868751f`](https://github.com/li88iioo/MediaFlux/commit/868751fcbfdcb89e960d101bcee73cf9ac1718e1)、[`17f69d0`](https://github.com/li88iioo/MediaFlux/commit/17f69d01395b25df1aa8857562f58b425b5a2cae)）。
- 修复 Agent 工具预算耗尽或取消时丢失已完成查询结果、不完整模型流被当作成功，以及续问使用陈旧库存；保留逐项事实和未核实结论（[`8e7ee55`](https://github.com/li88iioo/MediaFlux/commit/8e7ee559e11e25c2af375b20a9d10fa87d6c9ed8)、[`dd577f8`](https://github.com/li88iioo/MediaFlux/commit/dd577f8ff58c5537f8b7505122819dc0627fe928)、[`d5c01fb`](https://github.com/li88iioo/MediaFlux/commit/d5c01fb72af309c1c97e4abebec72c6951b21efc)、[`df94759`](https://github.com/li88iioo/MediaFlux/commit/df947591ef0641068d4ddaa63d7ad258dfbadf08)、[`4b8ab5e`](https://github.com/li88iioo/MediaFlux/commit/4b8ab5e99319150011299bcc97fc9139d65a7470)、[`8ea6124`](https://github.com/li88iioo/MediaFlux/commit/8ea6124eb5a55914b76e19599bcb673ac2497856)）。
- 只有经核验覆盖缺集的候选才生成补缺推荐；无可操作结果时不再显示空的资源批选卡片和下载按钮，正常文本回答仍保留（[`6438b87`](https://github.com/li88iioo/MediaFlux/commit/6438b8717fcfee4a40b4b1d21cd93d4d3a99e367)、[`bbf327c`](https://github.com/li88iioo/MediaFlux/commit/bbf327ccef03c3b2331a0740dcf3db7dd480aa0c)）。
- Telegram 提交失败与 Agent 后续状态查询共享安全失败原因，例如光鸭“文件违规”；部分成功、结果未知、重复提交和普通等待状态保持区分（[`e58fe73`](https://github.com/li88iioo/MediaFlux/commit/e58fe73f273e98f638c5d3750ae465f5bf531423)、[`16abdaa`](https://github.com/li88iioo/MediaFlux/commit/16abdaa87b5058750c83c0d60f6c2149ac4ebe56)、[`3ef98d6`](https://github.com/li88iioo/MediaFlux/commit/3ef98d692cff928186165af4a728dd83f77c7d60)、[`e67ceca`](https://github.com/li88iioo/MediaFlux/commit/e67ceca764c1e7d703471a1a5dea7853bae82f78)）。
- 修复确认过期/拒绝反馈、流结束与已提交终态不一致，以及 Telegram 取消任务后执行容量未释放；继续保留人工审查窗口（[`9e6191e`](https://github.com/li88iioo/MediaFlux/commit/9e6191eb6f320250e902209d09dd95d14f4ef7ce)、[`2f84dfe`](https://github.com/li88iioo/MediaFlux/commit/2f84dfefd32ee4620f9cc2245537dab2313c9994)、[`af23751`](https://github.com/li88iioo/MediaFlux/commit/af237518ce6deac2f21ac083e42afce677947e04)、[`e3bc984`](https://github.com/li88iioo/MediaFlux/commit/e3bc984a571a7c261e478e9953064e017f589535)）。
- 云盘进程中断后，持久队列与签名变更计划统一收束终态；未知远端结果保留人工核对，不重放已完成操作、不让计划永久占用活动配额（[`1437e51`](https://github.com/li88iioo/MediaFlux/commit/1437e51da5ac43a93f6671d81d41017e6961d13b)）。
- RSS 不再接受实际无法调度的新 cron 配置，明确提示使用刷新间隔；历史 cron 数据和旧客户端原值回传无损保留（[`c8fe8c4`](https://github.com/li88iioo/MediaFlux/commit/c8fe8c45c92c0a71a51bd6955fb9adfda5626854)）。
- 修复媒体发现的标题查询与 TMDB 默认季选择、整理异常跳转和 qB 重试，并改善设置说明提示、滚动反馈和页面对齐（[`537dcd4`](https://github.com/li88iioo/MediaFlux/commit/537dcd48eb0bb7e83630de8f0e1214bceb1f7254)、[`7951fb3`](https://github.com/li88iioo/MediaFlux/commit/7951fb3ab74a64aad78d6f33fbe9a91fd489e0ac)、[`809611d`](https://github.com/li88iioo/MediaFlux/commit/809611d83dd85c1090d3396aef5a0715bc255a9e)、[`1a8cecf`](https://github.com/li88iioo/MediaFlux/commit/1a8cecfe46f85810a74d8ffbf05a169d23bf4f57)）。

### 升级说明
- 已经安装 v0.1.13 的用户也需要重新拉取镜像并重建容器，以获得本版全部修复；本次更新不新增数据库迁移。
- 本版本数据库由 schema29 → 31；从 v0.1.12 升级时会自动执行连续迁移，保留已有配置、任务、历史记录与发布格式规则。
- 升级前请停止服务，对数据目录和 SQLite 数据库进行完整离线备份；使用 WAL 模式时不要在运行中仅复制主 `.db` 文件。
- 回退旧版本前必须停止服务，并按离线恢复流程恢复升级前数据库；不要直接让 schema29 程序打开 schema31 数据库。
- 现有云盘大批量改名计划及通用文件变更计划保持各自原有签名与执行约束；中断且远端结果未知的任务需要人工核对，不自动重放写操作。

### 已知限制
- 发布组季集映射、TMDB 已播记录与索引站资源发布时间可能不一致；无足够证据时保持待核对，不承诺任意发布格式自动识别。
- 新增 STRM 来源范围控制不会把任意移动/删除简化为仅更新新路径；需要校准时仍对受影响来源执行完整核对，避免遗留旧路径。

## [0.1.12] - 2026-09-09

### Added
- Agent 新增动态能力发现、元数据队列控制与光鸭 SDK 管理能力，继续通过明确确认后执行写操作（[`6ee901c`](https://github.com/li88iioo/MediaFlux/commit/6ee901c5b1f3f03ae862e12a4284b01f6e3c1be3)、[`1bca74e`](https://github.com/li88iioo/MediaFlux/commit/1bca74ea5b04aa8488ed6ae8fb411eadc77afcb8)）。
- 补齐媒体发现、媒体库识别与可信详情链接，以及播放活动、偏好和媒体自动化流程（[`ae47eae`](https://github.com/li88iioo/MediaFlux/commit/ae47eaef4df0cc87ad888456da83f61df30961e9)、[`72459a4`](https://github.com/li88iioo/MediaFlux/commit/72459a411d7f7eee8203d5feeb99259d2d9b30b5)、[`8e9bc79`](https://github.com/li88iioo/MediaFlux/commit/8e9bc7944dae32a69ebc64a14800b1566d545bc1)）。
- 新增 Agent 辅助整理识别复核；光鸭敏感内容净标题复核为可选功能，默认关闭（[`1bb1a23`](https://github.com/li88iioo/MediaFlux/commit/1bb1a232a80f172b790f017350f1e21872139352)、[`4077240`](https://github.com/li88iioo/MediaFlux/commit/4077240eb71b6755ead0eab63e83613d0c45b051)）。
- Agent 增加草稿保留、候选预览和会话操作，并统一 Web 与 Telegram 的资源批量选择与确认（[`6122fba`](https://github.com/li88iioo/MediaFlux/commit/6122fba78a2dfa83ec1543d5aac03c15813211d2)、[`2389e0c`](https://github.com/li88iioo/MediaFlux/commit/2389e0c57a5d4dc53669ecaed85cc932f0499932)）。
- 新增下载隔离目录对账与整理后的空目录清理生命周期；活动任务、永久来源、归档根及无法核验的删除状态继续保留，不凭目录名称推断清理授权（[`99ba542`](https://github.com/li88iioo/MediaFlux/commit/99ba5424979a9bb37f9eb00af4b6de8786b9ac3b)）。

### Changed
- Agent 控制面统一为模型驱动的事件式 Kernel，Web 与 Telegram 共用会话、私有工具引用、确认和可信结果合同；移除退役的旧控制面执行入口（[`d0000fa`](https://github.com/li88iioo/MediaFlux/commit/d0000fa439bfb7760e18861cbd04068a3c526a42)、[`4848e8f`](https://github.com/li88iioo/MediaFlux/commit/4848e8f86b1d2352f1525e38f84a26fd208e58b1)、[`f2c3884`](https://github.com/li88iioo/MediaFlux/commit/f2c3884bef78f084d8615b8ee69cd67d35eb54a2)、[`c127cf3`](https://github.com/li88iioo/MediaFlux/commit/c127cf3a82f147772c680b501e7b14e68d15b8c1)、[`e6a49c4`](https://github.com/li88iioo/MediaFlux/commit/e6a49c451d0076647cee4e47b1e0e8364383c440)）。
- 收敛数据库与整理职责、操作历史仓储和云端补偿实现；优化独立目录刷新、长季冲突预演、STRM 重复读取及备份资源占用（[`8929644`](https://github.com/li88iioo/MediaFlux/commit/89296443e86cd5409e6726b858f0817ed10f1588)、[`a0310b7`](https://github.com/li88iioo/MediaFlux/commit/a0310b777bf1a21269cfe3fe034362ef9de1e876)、[`20dee8d`](https://github.com/li88iioo/MediaFlux/commit/20dee8d4b2c20f177b0b67e3d926a1a6efa9a264)）。
- 调整 Agent 输入区提示和移动端控件对齐，保持桌面与移动端交互布局一致（[`bead475`](https://github.com/li88iioo/MediaFlux/commit/bead475688050efaa4a72d416a8752d67da36f42)、[`75e9f82`](https://github.com/li88iioo/MediaFlux/commit/75e9f82d1a5714f1b2ebdf7a75001671da3eebf3)）。
- 统一媒体库存、播放、RSS 和本地绑定的批量读取快照；活动检索保持全局排序，展示分页不再截断成员及关联任务的完整状态汇总（[`fce3ba9`](https://github.com/li88iioo/MediaFlux/commit/fce3ba98781df0c2b45e4d09c4f4dd156c5f624c)、[`0a42208`](https://github.com/li88iioo/MediaFlux/commit/0a42208c91b078c9e47721c0588bd8facf144fa3)、[`5524165`](https://github.com/li88iioo/MediaFlux/commit/552416500b13573dba10751c0924d988be170c8f)、[`79c3dc3`](https://github.com/li88iioo/MediaFlux/commit/79c3dc36576f21204facab455e3044106b9fa488)、[`d2563be`](https://github.com/li88iioo/MediaFlux/commit/d2563be91b23b42c731c4b377ebb4b8d2d5b6d04)、[`35514e1`](https://github.com/li88iioo/MediaFlux/commit/35514e1b459c142be6a093370bc2ea1f6b7ac079)）。
- 将发布检查要求归并到正式部署与开发指南，持续保留运行时锁定、真实浏览器和逐架构镜像验收门禁（[`7397a80`](https://github.com/li88iioo/MediaFlux/commit/7397a807b633464a31618ef0ac34879ee5fe8c6e)）。

### Fixed
- 修复 qBittorrent 重提任务时的身份保持、本地路径映射推导，以及下载完成到整理/媒体刷新之间的交接竞态（[`071a425`](https://github.com/li88iioo/MediaFlux/commit/071a4255a8b9d7444c1701b02ec291c576bccd05)、[`e6a0b26`](https://github.com/li88iioo/MediaFlux/commit/e6a0b260bf6da6d4849d7326aa4c8ea4d56f5413)、[`53c84cf`](https://github.com/li88iioo/MediaFlux/commit/53c84cf28bf76666897d64e6f7aba374eec0882f)）。
- 修复光鸭种子上传、BT 任务分发和批次结果判定，统一种子解码；不完整离线分页不再被当作任务已消失（[`e34921a`](https://github.com/li88iioo/MediaFlux/commit/e34921a17fe84b32a20bf75edfc3121539a15902)、[`2893b56`](https://github.com/li88iioo/MediaFlux/commit/2893b56cd18cc713bfa6ee925151e14a1ed1cee6)、[`20dee8d`](https://github.com/li88iioo/MediaFlux/commit/20dee8d4b2c20f177b0b67e3d926a1a6efa9a264)）。
- 修复云端文件移动后 STRM 路径收敛、进程中断恢复和可信旧指针清理；刷新未定位或交接暂不可用时保留持久意图（[`a47855f`](https://github.com/li88iioo/MediaFlux/commit/a47855fd8da7908f566a7f8e4824d50c617b58d6)、[`a0310b7`](https://github.com/li88iioo/MediaFlux/commit/a0310b777bf1a21269cfe3fe034362ef9de1e876)、[`20dee8d`](https://github.com/li88iioo/MediaFlux/commit/20dee8d4b2c20f177b0b67e3d926a1a6efa9a264)）。
- 纠偏回退同步恢复媒体身份、季集和成员目标；后台规格改名提交后仅重试收尾，不重复探测，也不覆盖后续人工纠偏的有效快照（[`20dee8d`](https://github.com/li88iioo/MediaFlux/commit/20dee8d4b2c20f177b0b67e3d926a1a6efa9a264)、[`03a2f9c`](https://github.com/li88iioo/MediaFlux/commit/03a2f9c1bed4a07cc1656a357ffcf8a2864e04c5)）。
- 修复混合季动画识别与人工季集持久化，以及长标题、扩展名、自定义模板、宽季集编号和版本标签的命名截断（[`fed3920`](https://github.com/li88iioo/MediaFlux/commit/fed3920643da212d07e2f628e14b3b93963b14e1)、[`20dee8d`](https://github.com/li88iioo/MediaFlux/commit/20dee8d4b2c20f177b0b67e3d926a1a6efa9a264)、[`03a2f9c`](https://github.com/li88iioo/MediaFlux/commit/03a2f9c1bed4a07cc1656a357ffcf8a2864e04c5)）。
- 修复光鸭 Token 更换后的刮削服务恢复，收敛确认、客户端、线程和跨事件循环运行时的生命周期边界（[`1136404`](https://github.com/li88iioo/MediaFlux/commit/11364048c7263ef6324e5b01861c4f04d5a8cb3b)、[`613ee7f`](https://github.com/li88iioo/MediaFlux/commit/613ee7f29f13b705f9618dea8aa64ef81e0f91a8)、[`2893b56`](https://github.com/li88iioo/MediaFlux/commit/2893b56cd18cc713bfa6ee925151e14a1ed1cee6)）。
- Telegram 投递异常不再覆盖已经受理的下载或已确认业务结果；旧票据的取消和终态回写不再清除较新的待确认计划（[`20dee8d`](https://github.com/li88iioo/MediaFlux/commit/20dee8d4b2c20f177b0b67e3d926a1a6efa9a264)、[`a0310b7`](https://github.com/li88iioo/MediaFlux/commit/a0310b777bf1a21269cfe3fe034362ef9de1e876)）。
- 修复 Agent 页面恢复时的对话布局跳动与整理规则锚点页签刷新闪现；适配 Telegram 消息选项并隔离进度投递失败（[`92f6e76`](https://github.com/li88iioo/MediaFlux/commit/92f6e76d4c54e1e54f876d4ca4072b49f24f346f)、[`778cc8a`](https://github.com/li88iioo/MediaFlux/commit/778cc8a53c72a28bdf2219617a549d95fec413e5)、[`f5f0f9a`](https://github.com/li88iioo/MediaFlux/commit/f5f0f9a850a4bbf39e32243c0c83bc418cb19406)）。
- 修复光鸭单文件 BT 清单、磁力任务恢复和 qBittorrent 移除意图丢失；收敛云端读写校验、任务分发、下载状态与混合发布标题处理（[`5acb84e`](https://github.com/li88iioo/MediaFlux/commit/5acb84e5faf9c106b23d58c78de609d4e8968630)、[`580e359`](https://github.com/li88iioo/MediaFlux/commit/580e3597e9d236e7c97e85761a4c01efa6507f58)、[`437f688`](https://github.com/li88iioo/MediaFlux/commit/437f68836b37da4403acd33f8911d0baac3ca1b5)、[`7068c54`](https://github.com/li88iioo/MediaFlux/commit/7068c54f6736a84ef07fca3131c20aed08441ca4)、[`0ab30fd`](https://github.com/li88iioo/MediaFlux/commit/0ab30fd412f6f1a7d140927c439931402dcc0739)）。
- 修复任务重试、索引器启动、RSS 公平调度与退出交接中的恢复缺口；保留已确认的重试意图，隔离单项读取和通知失败，不让旧执行者覆盖新一代结果（[`f098013`](https://github.com/li88iioo/MediaFlux/commit/f09801353948a897b905eb66e0bde7dbb201f459)、[`2325b25`](https://github.com/li88iioo/MediaFlux/commit/2325b255c2f7399ffa8426830ddc0eab2a487d2b)、[`ddbdb69`](https://github.com/li88iioo/MediaFlux/commit/ddbdb69d79adcba28231935c83e434a5bf25ce1b)、[`fce3ba9`](https://github.com/li88iioo/MediaFlux/commit/fce3ba98781df0c2b45e4d09c4f4dd156c5f624c)、[`0a42208`](https://github.com/li88iioo/MediaFlux/commit/0a42208c91b078c9e47721c0588bd8facf144fa3)、[`07de969`](https://github.com/li88iioo/MediaFlux/commit/07de969eda211f05300bfb6552b90ec59b34794f)）。
- 修复媒体刷新启停交接、GCID 清单校验与重试持久化、通知规则重新确认及异常自动化规则阻塞；播放和活动读取保持一致快照，完整传播关联任务状态（[`5524165`](https://github.com/li88iioo/MediaFlux/commit/552416500b13573dba10751c0924d988be170c8f)、[`aa5931c`](https://github.com/li88iioo/MediaFlux/commit/aa5931c9a8293c400b22acd26ba13536b4aea77f)、[`79c3dc3`](https://github.com/li88iioo/MediaFlux/commit/79c3dc36576f21204facab455e3044106b9fa488)、[`d2563be`](https://github.com/li88iioo/MediaFlux/commit/d2563be91b23b42c731c4b377ebb4b8d2d5b6d04)、[`35514e1`](https://github.com/li88iioo/MediaFlux/commit/35514e1b459c142be6a093370bc2ea1f6b7ac079)）。
- 修复首次发布附件上传中断后无法安全续传的问题：先准备并校验同候选草稿附件，再提升镜像标签和公开 Release；已公开且完整的同候选版本幂等保留，未知或不一致的发布状态拒绝接管（[`790f939`](https://github.com/li88iioo/MediaFlux/commit/790f939c3369754e7697dc5f2564e998060bfe90)）。
- 修复本地发布失败后的安全恢复，保留最后一份媒体副本与重试能力；RSS 处理仍按预算提交，但待处理统计覆盖完整积压队列（[`98afda4`](https://github.com/li88iioo/MediaFlux/commit/98afda4f08592da079b966a20a91a1283ac560fc)）。
- 修复分享转存受理、执行认领与完成交接的所有权竞态；取消、恢复或新任务已接管后，旧回调不再覆盖当前结果或重复提交云端写入（[`618896d`](https://github.com/li88iioo/MediaFlux/commit/618896d45009c16aa391b429e427b7fa90e7917d)）。
- 原子取消尚未执行的下载并及时释放准入占用；统一即时、启动及批量恢复的准入投影，避免旧代次、并行恢复或遗留状态覆盖有效任务（[`a5cae38`](https://github.com/li88iioo/MediaFlux/commit/a5cae380c315e581a4acc67b713657a443dd1db2)、[`69096bd`](https://github.com/li88iioo/MediaFlux/commit/69096bd8e7d583ea54f8ced07044bce7e4341ff0)、[`146aba6`](https://github.com/li88iioo/MediaFlux/commit/146aba661afb5ba217b95d48816026880c598f32)、[`0fc92da`](https://github.com/li88iioo/MediaFlux/commit/0fc92daba77101c2eca6bcf3f258e27d9ffd3a09)）。
- 保持下载重试、HTTP 种子别名与后处理任务身份一致；为资源认领和 STRM 刷新增加持久所有权约束，拒绝过期执行者释放或覆盖新任务（[`b43b23f`](https://github.com/li88iioo/MediaFlux/commit/b43b23f08ca1e8bfcf0ba77c2e168cce2d7a1df8)、[`813bc38`](https://github.com/li88iioo/MediaFlux/commit/813bc38851eb549f4b0762d84d6a286cf90884f5)）。
- 历史 STRM 清理在删除前持久化恢复证据；保留元数据完成结果与索引扫描所有权，失败重试及交错执行仅清理自身租约对应的证据（[`a614fb9`](https://github.com/li88iioo/MediaFlux/commit/a614fb90a0892f44ad8ec0662d923f42f74b9b5c)、[`d9e5d4b`](https://github.com/li88iioo/MediaFlux/commit/d9e5d4bdb30c211816cce1c8272d0b340464f3f5)、[`223f7a3`](https://github.com/li88iioo/MediaFlux/commit/223f7a358053aa420d7943f6e807ecd2881b6ed9)、[`102fac3`](https://github.com/li88iioo/MediaFlux/commit/102fac316c13c4e8077f1fbcb6507449dfb58b1a)）。
- RSS 的 HTTP 种子链接按 BT 资源处理，并保留可用回退地址；HTTP 传输继续使用受校验的固定地址、主机身份与隔离生命周期（[`8531720`](https://github.com/li88iioo/MediaFlux/commit/853172082e624f2f1a8bdce694e95cfaf439ff05)、[`92c17a1`](https://github.com/li88iioo/MediaFlux/commit/92c17a172a9c965cad12606672ae8a2b08065d70)）。
- 修复 RSS 目录选择双弹窗的层级和窄屏布局、订阅表单按钮与反馈跳动，以及迟到的刮削响应污染新编辑会话的问题（[`8531720`](https://github.com/li88iioo/MediaFlux/commit/853172082e624f2f1a8bdce694e95cfaf439ff05)、[`5783e89`](https://github.com/li88iioo/MediaFlux/commit/5783e89d50cc789cb4223aa11133b4f5f7e3ab5d)、[`a6c7646`](https://github.com/li88iioo/MediaFlux/commit/a6c7646464c75cceaabfd27df6ee06ac89d0f5de)）。
- 修复 BTBtla 正常零结果页面被误报为站点不可用，以及 Mikan 原始超时/连接异常未尝试已注册备站的问题；保留挑战页拒绝、安全异常和取消语义，不延长总超时预算（[`99aa076`](https://github.com/li88iioo/MediaFlux/commit/99aa0763b6539d083621ea632cf2a71570a3e9e7)）。

- 修复动态 HTTP 种子先提交 qB、再补充光鸭目标时丢失已校验内容的问题；复用原种子且不重复提交 qB，已有 qB 内容身份不一致、取消或竞争认领时拒绝不安全补写（[`68a946a`](https://github.com/li88iioo/MediaFlux/commit/68a946acbfd729ab89e08b7f206e887e3f58a5c4)、[`710f53d`](https://github.com/li88iioo/MediaFlux/commit/710f53d06cf37a496d41480578fa194f2466668c)）。

### 升级说明
- 从 v0.1.11 升级的完整数据库跨度为 **schema20→29**，不是仅 28→29。首次启动会先创建迁移前备份，再连续迁移；升级前仍应保留完整数据目录和可用备份。
- Agent 已切换到新的 Kernel：旧 Agent 对话不会自动出现在新历史列表中，旧 Agent 待确认操作请重新发起并确认。旧表或备份保留不代表旧会话可在新界面续接，系统不会自动执行旧待确认操作；这不等于所有传统 Telegram 确认票据统一失效。
- 旧整理操作没有业务前像时，只能明确回退已知文件位置与名称，历史媒体身份需人工核验。云端状态不可读或补偿无法确认时停止自动写入，不猜测成功。
- 回退旧版本前必须停止服务，并按离线恢复流程恢复升级前数据库；不要直接让 schema20 程序打开 schema29 数据库。

### 已知限制
- 资源索引仍受上游限流、JavaScript 验证和慢响应影响。Mikan 网络回退修复不代表热门大页面已恢复；1lou 新 HTTPS 搜索入口仍待核验，本版不放宽 HTTPS 安全限制或宣称所有站点恢复。

## [0.1.11] - 2026-09-03

### Added
- 整理规划器现可按独立媒体组动态并行执行识别与媒体探测，并通过有序单写阶段统一处理冲突、移动、STRM 与通知；单个大目录及多个来源目录均可共享空闲 Worker，同时保留停止、快照校验和确定性提交边界（[`71f7c54`](https://github.com/li88iioo/MediaFlux/commit/71f7c54)、[`288224b`](https://github.com/li88iioo/MediaFlux/commit/288224b)）。
- Media Agent 新增统一 Provider 能力网关、服务端实时读取、一次性人工确认和受控写入执行，光鸭、qBittorrent、媒体服务器、资源下载与订阅动作收敛到同一计划/票据/审计模型（[`d36ddbe`](https://github.com/li88iioo/MediaFlux/commit/d36ddbe)、[`f66ba0c`](https://github.com/li88iioo/MediaFlux/commit/f66ba0c)、[`f2b812c`](https://github.com/li88iioo/MediaFlux/commit/f2b812c)、[`f9bc28c`](https://github.com/li88iioo/MediaFlux/commit/f9bc28c)、[`40a9fe2`](https://github.com/li88iioo/MediaFlux/commit/40a9fe2)、[`670b84c`](https://github.com/li88iioo/MediaFlux/commit/670b84c)）。
- 剧集识别新增绝对集号自动换季与 TMDB 季界刷新重算，支持被发布组错误标成单季的跨季长篇动画，并补齐短尾越界集号的保守识别与人工确认边界（[`2e6f8c0`](https://github.com/li88iioo/MediaFlux/commit/2e6f8c0)、[`ca150ec`](https://github.com/li88iioo/MediaFlux/commit/ca150ec)）。
- 媒体订阅支持按周检查周期，并继续沿用统一资源检索、下载请求与整理联动链路（[`84909c6`](https://github.com/li88iioo/MediaFlux/commit/84909c6)）。

### Changed
- Agent 的资源摄取、确认后动作、订阅与下载流程统一到单一执行链路，移除残留旧工具入口，并加强真实用户意图、上下文续接、Provider/RSS 实时状态与失效计划处理；配套确认契约测试已同步收口（[`3a4f444`](https://github.com/li88iioo/MediaFlux/commit/3a4f444)、[`886aee1`](https://github.com/li88iioo/MediaFlux/commit/886aee1)、[`43bb4a6`](https://github.com/li88iioo/MediaFlux/commit/43bb4a6)、[`6a98b5c`](https://github.com/li88iioo/MediaFlux/commit/6a98b5c)、[`de4be27`](https://github.com/li88iioo/MediaFlux/commit/de4be27)、[`d2fc3cb`](https://github.com/li88iioo/MediaFlux/commit/d2fc3cb)）。
- RSS 的 qB/光鸭下载认领、幂等、完成跟踪与本地整理联动改用统一下载请求生命周期，旧专用协调表在数据库升级时保守迁移后退休（[`aac8b5b`](https://github.com/li88iioo/MediaFlux/commit/aac8b5b)）。
- 运行时权威路径、Telegram 通知、STRM 媒体库刷新交接、TMDB 并发缓存和静态资源版本统一收口；客户端关闭、发现缓存和媒体刷新状态均改为有界、可恢复实现（[`998118e`](https://github.com/li88iioo/MediaFlux/commit/998118e)、[`9ba155b`](https://github.com/li88iioo/MediaFlux/commit/9ba155b)、[`3bc3bfd`](https://github.com/li88iioo/MediaFlux/commit/3bc3bfd)）。
- 资源检索把同一剧集的单集结果聚合为剧集卡并延迟加载海报；订阅、下载和整理页刷新保留稳定占位，媒体卡元数据避免重复显示年份（[`ed0bbc6`](https://github.com/li88iioo/MediaFlux/commit/ed0bbc6)、[`f5ebf4a`](https://github.com/li88iioo/MediaFlux/commit/f5ebf4a)、[`368dbb1`](https://github.com/li88iioo/MediaFlux/commit/368dbb1)）。
- Agent 人工确认卡统一视觉层级、状态提示与移动端布局；README 与维护文档同步到当前功能和部署契约（[`3e88347`](https://github.com/li88iioo/MediaFlux/commit/3e88347)、[`03bd551`](https://github.com/li88iioo/MediaFlux/commit/03bd551)）。

### Fixed
- 修复整理候选完成后汇总卡不更新、旧确认状态覆盖新状态、人工确认终态重复或过早结束输入提示，以及 Telegram 分享转存与普通网页链接分流错误（[`025979a`](https://github.com/li88iioo/MediaFlux/commit/025979a)、[`316fc3f`](https://github.com/li88iioo/MediaFlux/commit/316fc3f)、[`9eb5162`](https://github.com/li88iioo/MediaFlux/commit/9eb5162)）。
- 修复升级与发布冒烟中的预期 ready 重试噪声、pytest 收集边界和 STRM 等待者隔离，保持普通 `main` 验证与正式标签多架构发布契约一致（[`339e833`](https://github.com/li88iioo/MediaFlux/commit/339e833)、[`b617ba2`](https://github.com/li88iioo/MediaFlux/commit/b617ba2)、[`0c140aa`](https://github.com/li88iioo/MediaFlux/commit/0c140aa)）。
- 移除已并入正式业务页面的残留工具 UI，并修复整理页加载闪变与旧入口误导（[`a06c773`](https://github.com/li88iioo/MediaFlux/commit/a06c773)）。
- 统一媒体探索、资源站搜索与 Agent LLM 的未配置默认值，修复 Agent 状态、页面守卫和真实执行路径不一致，以及目标配置已满足时仍要求确认的问题（[`cd911b8`](https://github.com/li88iioo/MediaFlux/commit/cd911b8)）。
- 修复并行整理部分来源失败时成功来源不再执行 STRM/媒体库后处理的问题；任务现保留成功结果并以部分完成收口，同时避免把内部异常暴露到公开状态（[`cd911b8`](https://github.com/li88iioo/MediaFlux/commit/cd911b8)）。
- 修复旧 RSS claim 合并到既有统一下载请求时丢失后端完成态、可能重复提交下载的问题，并确保光鸭整理预览始终释放客户端资源（[`cd911b8`](https://github.com/li88iioo/MediaFlux/commit/cd911b8)）。
- 修正 Docker 构建信息的时间戳、平台和包类型来源，使正式镜像元数据可复现且与发布文档、系列标签说明一致（[`4a7aa0e`](https://github.com/li88iioo/MediaFlux/commit/4a7aa0e)）。

## [0.1.10] - 2026-08-30

### Added
- 新增按来源目录启用的成人内容整理链路：仅处理显式指定的 NSFW 来源，支持番号清洗、MetaTube 多来源候选归并、同番号分段文件、Telegram/Web 人工确认，以及无元数据时“清洗标题后入库”的安全兜底；归档位置继续复用媒体库页面配置的真实分类目录（[`d7f12ab`](https://github.com/li88iioo/MediaFlux/commit/d7f12ab)）。
- 新增统一 Telegram 通知中心与线程快照，整理、STRM、下载、RSS、Agent 等长任务可共享可恢复的消息身份、修订号和投递结果，并等待卡片更新完成后再结束输入状态（[`bb3f99c`](https://github.com/li88iioo/MediaFlux/commit/bb3f99c)、[`a7ca872`](https://github.com/li88iioo/MediaFlux/commit/a7ca872)）。

### Changed
- Telegram 媒体通知统一为紧凑、分段且信息完整的富文本布局，恢复入库媒体、文件、STRM 与媒体库刷新明细，同时减少重复终态与链路噪声（[`8763dd2`](https://github.com/li88iioo/MediaFlux/commit/8763dd2)、[`bb3f99c`](https://github.com/li88iioo/MediaFlux/commit/bb3f99c)）。
- 运行时生命周期统一采用关闭门控、在途任务排空和有界缓存；Web 刷新保留旧数据并呈现部分失败，整理轮询改为可见性感知重试，订阅媒体库映射改为批量读取，Docker 非 root 数据目录仅在首次或显式请求时递归迁移权限；后续可靠性收敛进一步补齐数据库隔离、异步资源回收、任务恢复、媒体反代与下载边界以及刷新态稳定性（[`cb4957f`](https://github.com/li88iioo/MediaFlux/commit/cb4957f)、[`0b9bd05`](https://github.com/li88iioo/MediaFlux/commit/0b9bd05)、[`b20da18`](https://github.com/li88iioo/MediaFlux/commit/b20da18)、[`c604b4a`](https://github.com/li88iioo/MediaFlux/commit/c604b4a)、[`c3c8a8d`](https://github.com/li88iioo/MediaFlux/commit/c3c8a8d)、[`5f2a987`](https://github.com/li88iioo/MediaFlux/commit/5f2a987)）。
- 资源检索补齐 BTBTLA 新旧页面解析与原生翻页、Nyaa 镜像翻页识别和 1LOU 超时降级；下线 AnimeTosho，并在读取旧配置时安全忽略残留站点 ID（[`b667719`](https://github.com/li88iioo/MediaFlux/commit/b667719)）。
- Docker 工作流在普通 `main` 提交仅执行完整测试与 amd64 冒烟验证，多架构构建、镜像发布和 GitHub Release 仅由正式版本标签触发，减少无标签构建的重复资源消耗（[`74a71ae`](https://github.com/li88iioo/MediaFlux/commit/74a71ae)）。

### Fixed
- 修复整理联动 STRM 在变化目标合并时把布尔值当作可迭代对象，导致 `'bool' object is not iterable`；同时加强发布名清洗与队列合并边界（[`50aaf85`](https://github.com/li88iioo/MediaFlux/commit/50aaf85)）。
- 修复 Telegram 终态编辑失败时重复补发、投递结果未知时盲目重放、旧 revision 覆盖新状态，以及输入状态早于候选卡更新消失的问题（[`9a41d6f`](https://github.com/li88iioo/MediaFlux/commit/9a41d6f)、[`0636477`](https://github.com/li88iioo/MediaFlux/commit/0636477)、[`0f2de1d`](https://github.com/li88iioo/MediaFlux/commit/0f2de1d)、[`cb4957f`](https://github.com/li88iioo/MediaFlux/commit/cb4957f)）。
- 修复本地媒体移动提交后收尾异常可能错误恢复 qB、配置文件与 STRM 退役状态可能分裂、发现/索引/反代客户端关机泄漏、持久缓存无界增长，以及 Chromium 首次打开目录菜单时被自身 resize/scroll 立即关闭的问题（[`cb4957f`](https://github.com/li88iioo/MediaFlux/commit/cb4957f)）。
- 发布流水线现拒绝用不同提交覆盖既有精确版本镜像或 GitHub Release，保持正式版本标签与制品不可变（[`cb4957f`](https://github.com/li88iioo/MediaFlux/commit/cb4957f)）。
- 修复 Python 3.13/部分文件系统快速替换 SQLite 数据库时 inode 被复用，导致连接误用旧 WAL 协商缓存并使发布测试失败的问题；文件代际现同时校验纳秒级 ctime（[`74a71ae`](https://github.com/li88iioo/MediaFlux/commit/74a71ae)）。

## [0.1.9] - 2026-08-29

### Added
- 新增统一媒体库映射工作台，可在同一页面为 STRM 子目录与本地归档分类绑定 Jellyfin/Emby 媒体库、容器路径和服务器可见路径，并通过受限目录浏览器选择挂载目录（[`d0ee96f`](https://github.com/li88iioo/MediaFlux/commit/d0ee96f)）。
- 本地手动整理补齐目录级识别、外部候选线索、季集编号模式持久化、媒体参数探测及多版本替换计划；预览与执行复用同一编号规则，并在来源或既有目标变化时安全拒绝或回滚（[`d0ee96f`](https://github.com/li88iioo/MediaFlux/commit/d0ee96f)）。

### Changed
- Agent Web 与 Telegram 统一采用面向用户的自然语言结果投影，推荐查询支持年份、地区与类型约束，并减少内部检查状态、原始工具结构和无效后续提示对会话的干扰（[`0a39e1e`](https://github.com/li88iioo/MediaFlux/commit/0a39e1e)、[`483437a`](https://github.com/li88iioo/MediaFlux/commit/483437a)、[`8d1eee1`](https://github.com/li88iioo/MediaFlux/commit/8d1eee1)）。
- Agent Web 工作区移除重复的常用任务与欢迎卡，改为稳定的空会话输入态，并收敛标题、阴影、按钮和继续会话交互，使首次会话与历史会话保持一致（[`6c69b3e`](https://github.com/li88iioo/MediaFlux/commit/6c69b3e)、[`7f7e46e`](https://github.com/li88iioo/MediaFlux/commit/7f7e46e)）。

### Fixed
- 修复包含站点包装、集号和发布组信息的剧集文件名清洗不完整，导致标题或季集位置识别偏差的问题（[`021e1f1`](https://github.com/li88iioo/MediaFlux/commit/021e1f1)）。
- 修复统一媒体库映射并发保存时数据库绑定与 `user.env` 可能互相覆盖的问题；保存操作现跨线程/进程串行，配置冲突会回滚绑定并返回明确状态，同时显式释放媒体服务器探测连接（[`b14b867`](https://github.com/li88iioo/MediaFlux/commit/b14b867)）。
- 修复非全屏桌面窗口、iPad 与窄屏下固定保存栏、侧边栏退出入口及设置双栏可能被窗口边界裁切的问题，并统一共享工作台的平板响应断点（[`aca32fe`](https://github.com/li88iioo/MediaFlux/commit/aca32fe)）。
- 修复本地媒体删除快照中的纳秒时间及文件系统标识经浏览器 JSON 往返后发生整数舍入，导致 Docker/NAS 部署误报“条目在读取后发生变化”的问题（[`aca32fe`](https://github.com/li88iioo/MediaFlux/commit/aca32fe)）。
- 修复媒体反代客户端切源、取消播放或离开页面时 `ClientDisconnect` 被错误记录为 Uvicorn ASGI 异常堆栈的问题（[`aca32fe`](https://github.com/li88iioo/MediaFlux/commit/aca32fe)）。

## [0.1.8] - 2026-08-28

### Added
- Media Agent 升级为面向项目全链路的领域编排运行时：新增能力检索、媒体事实状态、统一响应契约与目标识别，可通过自然语言组合媒体检索、缺集检查、本地来源扫描、STRM 同步、媒体库刷新、反代诊断及下载分发，并对写操作统一生成可审计确认计划（[`ccc9f14`](https://github.com/li88iioo/MediaFlux/commit/ccc9f14)、[`c84825f`](https://github.com/li88iioo/MediaFlux/commit/c84825f)、[`c858c38`](https://github.com/li88iioo/MediaFlux/commit/c858c38)）。
- 新增受控的光鸭媒体工作区，支持目录检查、残留垃圾识别、媒体名称清理、批量改名和变更计划预览；所有移动、回收与改名操作均经过冻结计划、用户确认、后端复核和结果审计（[`b0e75db`](https://github.com/li88iioo/MediaFlux/commit/b0e75db)）。
- 索引检索新增规范化发布信息、分层查询计划、并发控制与质量排序，改善 Nyaa、OneLou、Pirate Bay、BTBTLA 等来源的搜索召回、镜像降级和候选资源排序（[`ade8236`](https://github.com/li88iioo/MediaFlux/commit/ade8236)）。

### Changed
- Jellyfin/Emby 精准刷新改为持久化合并队列：自动合并相邻变化路径、去重并发刷新，优先刷新 Series、Movie 或媒体库物理根，自动链路不再因定位失败隐式触发全库扫描（[`daf7659`](https://github.com/li88iioo/MediaFlux/commit/daf7659)）。
- Agent 的 Telegram/Web 进度、确认卡、操作编号与部分成功结果采用统一投影，长任务可恢复已完成检查，并允许按来源或计划项精确执行而非固定处理全部对象（[`ccc9f14`](https://github.com/li88iioo/MediaFlux/commit/ccc9f14)、[`c84825f`](https://github.com/li88iioo/MediaFlux/commit/c84825f)）。

### Fixed
- 修复本地目录浏览无法正确进入部分挂载路径、整理媒体规格统计重复，以及增量 STRM 同步跳过数量不准确的问题（[`515e3f8`](https://github.com/li88iioo/MediaFlux/commit/515e3f8)）。
- 修复 Agent 对 Telegram 状态查询、Jellyfin/Emby 反代别名、Agent 开关表达和“检查剧集更新后推送”等复合请求的误路由，并补齐确认门、限流、操作历史及结果投影的一致性（[`c858c38`](https://github.com/li88iioo/MediaFlux/commit/c858c38)）。

## [0.1.7] - 2026-08-27

### Added
- Media Agent 新增执行阶段进度事件与 Telegram 实时状态更新，并优化长回复的段落、列表及反馈识别，减少等待过程中的无响应感（[`b0209ae`](https://github.com/li88iioo/MediaFlux/commit/b0209ae)、[`0196d2b`](https://github.com/li88iioo/MediaFlux/commit/0196d2b)）。
- 下载管理新增原始种子缓存保留策略；光鸭重新提交可从 qBittorrent 5.x 导出任务种子恢复文件树，降低历史资源因本地种子缺失而无法重试的概率（[`f56e59c`](https://github.com/li88iioo/MediaFlux/commit/f56e59c)）。

### Changed
- Docker 生产部署改为开箱即用的精简 Compose：默认 host 网络、首次启动 Web 初始化、自动创建持久化目录并兼容 NAS 权限；开发配置独立维护，仍可按需启用固定 UID/GID 与 bridge 端口映射（[`04cf206`](https://github.com/li88iioo/MediaFlux/commit/04cf206)）。

### Fixed
- 修复 Telegram“全部整理”与本地手动整理流程中确认卡缺失、确认结果未闭环、任务恢复及 Agent 路由异常的问题（[`b9e9822`](https://github.com/li88iioo/MediaFlux/commit/b9e9822)、[`ab8e23d`](https://github.com/li88iioo/MediaFlux/commit/ab8e23d)、[`2d9e0b9`](https://github.com/li88iioo/MediaFlux/commit/2d9e0b9)）。
- 修复媒体标题使用 Unicode 罗马数字表达续作季数时无法正确识别的问题，并补齐目录身份缓存与识别链路回归覆盖（[`b16b7e2`](https://github.com/li88iioo/MediaFlux/commit/b16b7e2)）。
- 修复下载请求、本地整理任务、调度器和终态回写之间的并发一致性问题；qB 完成任务现以事务方式创建或复用并绑定，避免重复重置、错误重跑与状态漂移（[`f105546`](https://github.com/li88iioo/MediaFlux/commit/f105546)）。

## [0.1.6] - 2026-08-26

### Added
- 媒体反代实例新增可信代理来源配置，可按实例校验直接连接方的 IP/CIDR，并在明确授权后安全还原 `X-Forwarded-For` 中的真实客户端地址（[`0430e3d`](https://github.com/li88iioo/MediaFlux/commit/0430e3d)）。
- 新增统一的媒体库路径映射管理，可为本地媒体分类和 STRM 子目录绑定 Jellyfin/Emby 媒体库及服务器可见路径，并据此执行精准刷新（[`fedd358`](https://github.com/li88iioo/MediaFlux/commit/fedd358)）。
- Telegram 新增 Media Agent 控制面板，可直接查看并切换全局与 Telegram Agent 状态，传统整理、同步、搜索、RSS 和运行状态命令保持独立可用（[`1bff479`](https://github.com/li88iioo/MediaFlux/commit/1bff479)）。

### Changed
- 拆分媒体反代的播放信息、签名直链与重定向耗时统计，使首播延迟、缓存命中和具体慢点可独立诊断（[`8129a72`](https://github.com/li88iioo/MediaFlux/commit/8129a72)）。
- 优化索引器站点适配、镜像故障切换、请求超时与重试边界，提高 Mikan、BtBtLa 等来源失效时的检索可用性（[`b96ccc5`](https://github.com/li88iioo/MediaFlux/commit/b96ccc5)）。
- 统一整理规则、元数据设置、整理详情和日志界面的视觉细节，稳定移动端弹窗布局并移除不必要的卡片动效与侧栏滚动条干扰（[`e7aded8`](https://github.com/li88iioo/MediaFlux/commit/e7aded8)、[`6593c49`](https://github.com/li88iioo/MediaFlux/commit/6593c49)、[`e9d671d`](https://github.com/li88iioo/MediaFlux/commit/e9d671d)、[`051e06b`](https://github.com/li88iioo/MediaFlux/commit/051e06b)、[`74ae25e`](https://github.com/li88iioo/MediaFlux/commit/74ae25e)、[`ae55d10`](https://github.com/li88iioo/MediaFlux/commit/ae55d10)）。

### Fixed
- 修复媒体反代高级配置折叠区因浏览器命中旧主样式缓存而显示为散落图标和文本的问题（[`fd5ecb0`](https://github.com/li88iioo/MediaFlux/commit/fd5ecb0)）。
- 修复仪表盘可播放媒体统计偏差，以及本地媒体整理识别结果未完整持久化、详情中标题/TMDB/类型/季集信息缺失的问题（[`03be7dd`](https://github.com/li88iioo/MediaFlux/commit/03be7dd)、[`5bf3078`](https://github.com/li88iioo/MediaFlux/commit/5bf3078)）。
- 加强下载、RSS、订阅、整理、媒体代理、通知和任务队列的端到端生命周期、并发边界、失败恢复与状态一致性（[`f250ff9`](https://github.com/li88iioo/MediaFlux/commit/f250ff9)、[`2a4e179`](https://github.com/li88iioo/MediaFlux/commit/2a4e179)、[`0a86175`](https://github.com/li88iioo/MediaFlux/commit/0a86175)、[`07f8a6a`](https://github.com/li88iioo/MediaFlux/commit/07f8a6a)、[`fa244da`](https://github.com/li88iioo/MediaFlux/commit/fa244da)）。
- 修复光鸭离线任务仅视频选择、完成状态与整理触发边界，并支持清理历史记录后显式重新提交同一资源（[`c2745c1`](https://github.com/li88iioo/MediaFlux/commit/c2745c1)、[`5594d78`](https://github.com/li88iioo/MediaFlux/commit/5594d78)）。
- Agent 开关改为运行时切换，不再为了启停 Telegram Agent 重启 Bot；关闭时会阻止旧任务继续产生受控副作用（[`71281d0`](https://github.com/li88iioo/MediaFlux/commit/71281d0)）。
- 修复进程重启后 STRM 元数据持久刷新任务可能在启动初期被错误节流的问题，确保待刷新路径会立即恢复执行（[`ea56761`](https://github.com/li88iioo/MediaFlux/commit/ea56761)）。
- 修复媒体库路径映射的 STRM 目录选择器将真实子目录误判为空的问题，现在可从 `/data/strm/光鸭云盘` 逐级选择整理目录与媒体分类（[`c0eede0`](https://github.com/li88iioo/MediaFlux/commit/c0eede0)）。

## [0.1.5] - 2026-08-24

### Added
- 媒体 Agent 扩展为可持续的影视工作台：支持从已核验候选创建、暂停、恢复和删除媒体追更订阅，并覆盖 RSS、资源候选、本地媒体恢复、媒体库巡检、STRM 与媒体反代诊断等连续工作流；高风险写操作仍需明确确认（[`8213751`](https://github.com/li88iioo/MediaFlux/commit/8213751)、[`a4d2a69`](https://github.com/li88iioo/MediaFlux/commit/a4d2a69)、[`3037a9e`](https://github.com/li88iioo/MediaFlux/commit/3037a9e)、[`c676b04`](https://github.com/li88iioo/MediaFlux/commit/c676b04)、[`bb32494`](https://github.com/li88iioo/MediaFlux/commit/bb32494)）。
- Agent 新增结构化核验、持久会话上下文、跨重启候选恢复、流式步骤跟踪和离线评测门禁；自然语言“确认/取消”可直接驱动当前待确认动作（[`4527f68`](https://github.com/li88iioo/MediaFlux/commit/4527f68)、[`9154c02`](https://github.com/li88iioo/MediaFlux/commit/9154c02)、[`8477595`](https://github.com/li88iioo/MediaFlux/commit/8477595)、[`c8cc360`](https://github.com/li88iioo/MediaFlux/commit/c8cc360)、[`def6f6c`](https://github.com/li88iioo/MediaFlux/commit/def6f6c)）。

### Changed
- Agent 路由改为优先结合 LLM 规划、已验证上下文和安全证据执行，并统一 Web/Telegram 的结果呈现、后续提问与恢复语义；兼容型 LLM Provider 遇到可恢复协议错误或瞬时限流时会在预算内降级或重试（[`e5eea7a`](https://github.com/li88iioo/MediaFlux/commit/e5eea7a)、[`f5a8472`](https://github.com/li88iioo/MediaFlux/commit/f5a8472)、[`9ea3903`](https://github.com/li88iioo/MediaFlux/commit/9ea3903)、[`a5b2438`](https://github.com/li88iioo/MediaFlux/commit/a5b2438)、[`a3a5a17`](https://github.com/li88iioo/MediaFlux/commit/a3a5a17)）。
- 本地媒体整理后的 Jellyfin/Emby 刷新改为按变化路径和已绑定媒体库精确触发；无法安全定位目标库时默认跳过全库扫描，避免无关媒体库被重复刷新（[`d486f4f`](https://github.com/li88iioo/MediaFlux/commit/d486f4f)）。
- Docker 发布链路新增源码版本、标签祖先、带日期非空 CHANGELOG、非 root 运行、健康检查、Doctor、数据库升级、多架构元数据、provenance 与 SBOM 门禁，并生成可校验的发布资产；发布脚本纳入 shell 语法回归检查，amd64/arm64 候选镜像按各自 manifest digest 独立执行 smoke，避免本地镜像缓存混淆平台（[`6175a50`](https://github.com/li88iioo/MediaFlux/commit/6175a50)、[`1f3a9a3`](https://github.com/li88iioo/MediaFlux/commit/1f3a9a3)、[`1acda80`](https://github.com/li88iioo/MediaFlux/commit/1acda80)）。

### Fixed
- 修复 Agent 在自然跟进、多轮短指令、话题切换、较慢旧操作覆盖新结果、订阅单项超时和中断恢复等场景中的上下文误继承或状态丢失；存在 RSS 与媒体追更歧义时会先要求明确类别（[`4602ebf`](https://github.com/li88iioo/MediaFlux/commit/4602ebf)、[`ae3c1a5`](https://github.com/li88iioo/MediaFlux/commit/ae3c1a5)、[`3eff0c9`](https://github.com/li88iioo/MediaFlux/commit/3eff0c9)、[`7655df2`](https://github.com/li88iioo/MediaFlux/commit/7655df2)、[`826ef0a`](https://github.com/li88iioo/MediaFlux/commit/826ef0a)）。
- 修复 Jellyfin、Findroid、Yamby 与 Android ExoPlayer 等原生客户端的 302 直连、认证恢复和 `HEAD` 播放前探测兼容性，并完善 Jellyfin HLS Token 的大小写兼容（[`7f161b3`](https://github.com/li88iioo/MediaFlux/commit/7f161b3)、[`97b8ad7`](https://github.com/li88iioo/MediaFlux/commit/97b8ad7)、[`3439110`](https://github.com/li88iioo/MediaFlux/commit/3439110)、[`9e60d06`](https://github.com/li88iioo/MediaFlux/commit/9e60d06)、[`a5059f5`](https://github.com/li88iioo/MediaFlux/commit/a5059f5)）。
- 修复 Jellyfin Web 切换清晰度后黑屏或标题丢失的问题；直放来源会保持安全播放能力并避免重新落入会被浏览器跨域策略阻断的 HLS 路径（[`160587f`](https://github.com/li88iioo/MediaFlux/commit/160587f)、[`9fe7e12`](https://github.com/li88iioo/MediaFlux/commit/9fe7e12)）。
- 加强整理识别、人工确认、纠错回退与清理保护：歧义标题和高季数剧集必须获得充分证据，否则进入人工确认；任务取消后不会继续调用云盘写入或删除接口（[`2c9295e`](https://github.com/li88iioo/MediaFlux/commit/2c9295e)、[`6175a50`](https://github.com/li88iioo/MediaFlux/commit/6175a50)）。
- 修复 STRM 整理联动在连续任务、静默窗口、进程重启或初始化失败时可能遗漏变化或遗留运行锁的问题；变更会先持久化、合并，再按顺序恢复执行（[`2c9295e`](https://github.com/li88iioo/MediaFlux/commit/2c9295e)、[`dd1b534`](https://github.com/li88iioo/MediaFlux/commit/dd1b534)）。
- 数据库 schema 升级改为升级前备份和保存点内原子迁移，失败会完整回滚；恢复备份会核验真实数据库 schema，拒绝未来版本或缺少数据库载荷的完整恢复（[`924e2f8`](https://github.com/li88iioo/MediaFlux/commit/924e2f8)、[`6175a50`](https://github.com/li88iioo/MediaFlux/commit/6175a50)）。
- 确认动作与持久化整理队列增加崩溃恢复语义：中断中的动作会标记为“结果待核对”，避免重启后误报成功或重复执行；队列严格按创建顺序领取（[`6175a50`](https://github.com/li88iioo/MediaFlux/commit/6175a50)）。

### Security
- 加固媒体反代边界：规范化转发头、阻止 WebSocket 上游重定向、过滤内部直放地址与上游 Cookie，不向媒体服务器泄露 MediaFlux 登录会话，并拒绝跨服务器、目录穿越、重复编码和不安全相对跳转（[`183e249`](https://github.com/li88iioo/MediaFlux/commit/183e249)、[`b47e4b3`](https://github.com/li88iioo/MediaFlux/commit/b47e4b3)、[`6175a50`](https://github.com/li88iioo/MediaFlux/commit/6175a50)）。

## [0.1.4] - 2026-08-22

### Changed
- Jellyfin/Emby Web 的光鸭播放改为由 MediaFlux 提供同源流式中继，支持 `Range`、`If-Range`、`HEAD` 与 CDN 内部重定向；Infuse、VidHub、Fileball、Jellyfin 原生客户端等非浏览器客户端仍保持 302 直连 CDN。浏览器中继会占用 MediaFlux 所在设备的网络带宽，这是绕过上游 CDN 缺少 CORS 响应头所必需的兼容路径（[`0bec9c2`](https://github.com/li88iioo/MediaFlux/commit/0bec9c2)）。

### Fixed
- 修复 Jellyfin Web 的 HTML5 视频请求跟随光鸭 CDN 302 后，因目标 CDN 未返回 `Access-Control-Allow-Origin` 而被浏览器拦截、最终无法播放的问题；Web 播放会话现在会稳定保持同源中继策略，不依赖 `Sec-Fetch-*` 请求头（[`0bec9c2`](https://github.com/li88iioo/MediaFlux/commit/0bec9c2)）。
- 加固浏览器媒体中继的 signed URL 校验与资源释放：逐跳固定公网 DNS 地址，拒绝私网、CGNAT、链路本地、site-local、云元数据及带凭据目标，并过滤 Cookie、Authorization、媒体服务器 Token 与上游 `Set-Cookie`/`Location`（[`0bec9c2`](https://github.com/li88iioo/MediaFlux/commit/0bec9c2)）。

## [0.1.3] - 2026-08-22

### Fixed
- 修复 Jellyfin Web 经光鸭 302 直链播放时，因 PlaybackInfo 残留 HLS/转码字段而错误使用 HLS.js 跨域请求 CDN，最终被浏览器 CORS 策略拦截的问题；光鸭媒体源现在会完整清理转码元数据并继续通过带短时能力凭据的 DirectStream URL 安全跳转至 CDN（[`f89a41c`](https://github.com/li88iioo/MediaFlux/commit/f89a41c)）。

## [0.1.2] - 2026-08-22

### Added
- 本地媒体扫描支持把多层作品/季度目录展开为独立视频单元，并过滤非媒体文件、精确绑定同级字幕；单集识别异常不再阻塞同目录其他内容（[`c6b437c`](https://github.com/li88iioo/MediaFlux/commit/c6b437c)、[`bf31930`](https://github.com/li88iioo/MediaFlux/commit/bf31930)）。
- 本地媒体待确认任务接入 Telegram 原子确认流程，增强 qB 完成探测的重试、失败反馈和任务终态保护（[`7b339f1`](https://github.com/li88iioo/MediaFlux/commit/7b339f1)）。
- 新增整理后媒体规格异步补全队列；实时 `ffprobe` 失败时后台低并发重试，成功后安全重命名并触发 STRM 增量同步（[`9e46a82`](https://github.com/li88iioo/MediaFlux/commit/9e46a82)）。
- 整理与追更通知支持发送媒体封面，图片投递失败时自动降级为文本消息（[`8d826f6`](https://github.com/li88iioo/MediaFlux/commit/8d826f6)）。

### Changed
- 移除已停止维护的 Windows SMB 运行时、UNC 凭据输入和对应测试；本地媒体来源统一使用 Docker 容器绝对路径，启动时清空旧数据库中的 SMB 用户名与密码。qB 的 Windows/UNC 路径前缀映射仍保留（[`37c3ef2`](https://github.com/li88iioo/MediaFlux/commit/37c3ef2)）。
- 动画电影统一按电影类型归档，并收敛 STRM 文件命名，降低 Jellyfin/Emby 元数据识别歧义（[`dd49f9b`](https://github.com/li88iioo/MediaFlux/commit/dd49f9b)）。
- 高频网络、Telegram、302 与媒体接口日志增加限流和敏感信息脱敏；测试进程默认不再写入正式 `app.log`（[`2c015e9`](https://github.com/li88iioo/MediaFlux/commit/2c015e9)、[`37c3ef2`](https://github.com/li88iioo/MediaFlux/commit/37c3ef2)）。

### Fixed
- 修复浏览器经媒体 302 反代播放时 HTML5 视频请求缺少媒体服务器 Token、播放会话无法恢复、重复参数误判，以及普通标题含冒号或斜杠时名称丢失的问题（[`90cc553`](https://github.com/li88iioo/MediaFlux/commit/90cc553)）。
- 修复持续播放超过 15 分钟后短时授权、媒体源映射与播放许可过期的问题；活跃请求会滑动续期，并保留 12 小时绝对安全上限，视频数据继续通过 302 由终端直连云盘 CDN（[`e809255`](https://github.com/li88iioo/MediaFlux/commit/e809255)）。
- 修复人工确认整理日志仍显示跳过、错误提供批量回退操作，以及 Telegram 整理消息封面不稳定的问题（[`8d826f6`](https://github.com/li88iioo/MediaFlux/commit/8d826f6)）。
- 修复移动端弹窗、工具栏和虚拟键盘场景超出 visual viewport 或发生布局跳动的问题（[`8536281`](https://github.com/li88iioo/MediaFlux/commit/8536281)、[`49b27f7`](https://github.com/li88iioo/MediaFlux/commit/49b27f7)）。
- 探索、RSS 和全局搜索中的媒体档案改为页面内弹窗打开，避免查看详情时整页跳转和状态丢失（[`7fccf61`](https://github.com/li88iioo/MediaFlux/commit/7fccf61)）。

## [0.1.1] - 2026-08-21

### Added
- 新增本地媒体来源的多级子目录浏览、面包屑导航和整理任务详情，可查看文件映射与原子执行步骤（[`3471aac`](https://github.com/li88iioo/MediaFlux/commit/3471aac)）。
- 本地媒体手动刮削支持覆盖剧集季号与集数，并复用统一的媒体刮削与位置识别弹窗（[`ae51076`](https://github.com/li88iioo/MediaFlux/commit/ae51076)）。
- Media Agent 新增媒体追更订阅实时核对能力，可联动 TMDB、媒体库和索引器检查更新候选（[`689ed56`](https://github.com/li88iioo/MediaFlux/commit/689ed56)）。
- Docker 镜像内置 `ffprobe`，无需额外安装即可进行音视频规格探测（[`baa4a94`](https://github.com/li88iioo/MediaFlux/commit/baa4a94)）。

### Changed
- 剧集季目录改为不补零的标准形式，例如 `Season 1`；特别篇仍使用 `Specials`（[`efbb911`](https://github.com/li88iioo/MediaFlux/commit/efbb911)）。
- 重构光鸭整理、离线转存、STRM、媒体反代、分享转存、GCID 与本地媒体工作台的布局和响应式交互（[`de6d3ae`](https://github.com/li88iioo/MediaFlux/commit/de6d3ae)）。
- STRM 页面将播放地址操作改为候选发现与完整刷新流程，移除用户侧快速同步入口，并保留整理链路内部精准增量能力（[`a7290df`](https://github.com/li88iioo/MediaFlux/commit/a7290df)）。
- STRM 扫描增加并发校验与批量指纹补写，提升大规模目录同步和校准速度（[`6ed5cab`](https://github.com/li88iioo/MediaFlux/commit/6ed5cab)）。
- 优化 README 的项目标识、徽章链接和标题间距（[`f2b1a55`](https://github.com/li88iioo/MediaFlux/commit/f2b1a55)、[`70e3211`](https://github.com/li88iioo/MediaFlux/commit/70e3211)）。

### Fixed
- 修复 Telegram 富文本进度与终态消息换行被压缩的问题（[`76bb941`](https://github.com/li88iioo/MediaFlux/commit/76bb941)）。
- 修复 Telegram Bot Token 保存后直接测试时被误判为空或无效的问题（[`2a665d5`](https://github.com/li88iioo/MediaFlux/commit/2a665d5)）。
- 修复 Telegram 轮询冲突重复输出堆栈，并优化 NAS/CIFS 文件权限告警与错误提示（[`08dab05`](https://github.com/li88iioo/MediaFlux/commit/08dab05)）。
- 修复侧边栏图标加载时的布局抖动（[`1f0bc1f`](https://github.com/li88iioo/MediaFlux/commit/1f0bc1f)）。

## [0.1.0] - 2026-08-18

### 🚀 初始版本发布 (Initial Release)

MediaFlux 首个正式开源版本发布！致力于为家庭媒体中心提供一站式、全流程、安全可控的影视整理与流转编排方案。

#### 📥 下载编排与任务调度
- **多渠道任务接入**：支持 Mikan 等 RSS 自动追番订阅、Telegram Bot 快捷提交磁力/种子/分享链接，以及 Web 控制台手动推送。
- **双引擎分发**：无缝分发任务至本地 **qBittorrent** 下载或 **光鸭云盘** 离线转存。
- **全链路自动闭环**：下载完成后自动触发刮削、整理归档、STRM 生成以及 Jellyfin/Emby 媒体库刷新。

#### 🎯 TMDB 智能刮削与识别
- **高精度识别算法**：结合标题分词清洗、年份约束与拼音模糊匹配，电影使用独立 TMDB 目录，剧集标准化为 `Season NN`，特别篇进入 `Specials` 且文件使用 `S00E##` 统一命名。
- **人工复核保护**：低置信度结果自动进入人工待确认列表，拒绝误入库。
- **自定义规则与映射锁**：支持自定义正则重命名规则与 TMDB 永久映射锁，特殊命名源一次锁定、永久精准匹配。

#### 📂 本地媒体安全整理
- **事务性安全移动**：同文件系统执行毫秒级原子重命名；跨文件系统采用“先写入目标临时文件 → 校验完整性 → 确认入库 → 安全清理源文件”事务机制。
- **垃圾精准清理**：媒体入库且 qB 任务移除后，仅清理已识别的广告文档、sample 样片等垃圾文件；未知文件与外挂字幕/特效字体原地安全保留。

#### ⚡ 光鸭云盘管理与 STRM 302 直链
- **免 Key 登录**：Web 端支持手机验证码安全登录，Token 本地私密持久化并自动定时刷新。
- **302 直链零转码播放**：Jellyfin/Emby 读取本地 `.strm` 文件，MediaFlux 提供短时签名并 302 重定向至云盘 CDN 直链，视频播放不消耗本地服务器 CPU 与出口下行带宽。
- **增量防误删引擎**：基于本地 SQLite 索引增量维护 STRM，网络抖动或远端异常时自动熔断，坚决防止误删本地媒体库。

#### 🐳 容器化部署与运行时支持
- **Docker Compose**：支持容器化一键部署与多架构（`linux/amd64` + `linux/arm64`）镜像，内置高性能网络栈与非 root 安全隔离。
- **Python 源码运行**：支持标准 Python 3.11+ 生产环境直接运行。
- **Docker-Only 网络配置**：容器内部固定监听 `0.0.0.0:1258`，宿主机发布地址与端口统一由 Compose `.env` 管理，Web 设置页不再修改网络绑定或触发进程自重启。

#### 🛠️ CLI 运维与安全基线
- **内置 `mediaflux` 命令行运维工具**：支持服务状态查询、环境权限诊断 (`doctor`)、一致性数据备份/校验/恢复以及脱敏支持包导出。
- **本地运行与零遥测**：100% 独立运行在用户设备，无任何远程遥测或数据上报，所有凭据与数据库均保存在本地。
- **严格安全防护**：全局 CSRF 防护、Session 防篡改、首启绑定本地回环与生产密钥强制校验。

[Unreleased]: https://github.com/li88iioo/MediaFlux/compare/v0.1.23...HEAD
[0.1.23]: https://github.com/li88iioo/MediaFlux/compare/v0.1.22...v0.1.23
[0.1.22]: https://github.com/li88iioo/MediaFlux/compare/v0.1.21...v0.1.22
[0.1.21]: https://github.com/li88iioo/MediaFlux/compare/v0.1.20...v0.1.21
[0.1.20]: https://github.com/li88iioo/MediaFlux/compare/v0.1.19...v0.1.20
[0.1.19]: https://github.com/li88iioo/MediaFlux/compare/v0.1.18...v0.1.19
[0.1.18]: https://github.com/li88iioo/MediaFlux/compare/v0.1.17...v0.1.18
[0.1.17]: https://github.com/li88iioo/MediaFlux/compare/v0.1.16...v0.1.17
[0.1.16]: https://github.com/li88iioo/MediaFlux/compare/v0.1.15...v0.1.16
[0.1.15]: https://github.com/li88iioo/MediaFlux/compare/v0.1.14...v0.1.15
[0.1.14]: https://github.com/li88iioo/MediaFlux/compare/v0.1.13...v0.1.14
[0.1.13]: https://github.com/li88iioo/MediaFlux/compare/v0.1.12...v0.1.13
[0.1.12]: https://github.com/li88iioo/MediaFlux/compare/v0.1.11...v0.1.12
[0.1.11]: https://github.com/li88iioo/MediaFlux/compare/v0.1.10...v0.1.11
[0.1.10]: https://github.com/li88iioo/MediaFlux/compare/v0.1.9...v0.1.10
[0.1.9]: https://github.com/li88iioo/MediaFlux/compare/v0.1.8...v0.1.9
[0.1.8]: https://github.com/li88iioo/MediaFlux/compare/v0.1.7...v0.1.8
[0.1.7]: https://github.com/li88iioo/MediaFlux/compare/v0.1.6...v0.1.7
[0.1.6]: https://github.com/li88iioo/MediaFlux/compare/v0.1.5...v0.1.6
[0.1.5]: https://github.com/li88iioo/MediaFlux/compare/v0.1.4...v0.1.5
[0.1.4]: https://github.com/li88iioo/MediaFlux/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/li88iioo/MediaFlux/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/li88iioo/MediaFlux/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/li88iioo/MediaFlux/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/li88iioo/MediaFlux/releases/tag/v0.1.0
