# 光鸭云盘：查询、文件变更、整理入库、分享与回收

处理光鸭文件、分享转存、下载跟踪、整理纠偏、STRM 和可回退的历史操作。先定位用户指定范围，复用一次读取，在工作区筛选并组合整批操作。

## 按任务读取示例

详细示例在 [references/examples.md](references/examples.md)，沙箱路径 `/skills/cloud-files/references/examples.md`。只读当前任务对应的节；参数以 `help(mf.cloud.change)` 或 `mf cloud.change --help` 等实时帮助为准。

Python 片段执行前 `import json, mf`。未定义的输入变量取自所在节说明的真实查询结果；跨命令从 `/work` 重新加载，完整结果留文件、终端只打印所需摘要。

| 用户要做的事 | 示例节 |
| --- | --- |
| 连接、容量、账号权益、找文件、检查属性与读取正文 | 01、02 |
| 批量改名、移动、复制、建目录、回收文件 | 03 |
| 清洗名称、剧集编号与字幕、清理残留和空目录 | 04、05。剧集先用 `cloud.episodes` 盘点，再用 `media.episodes` 核对季集。嵌套空目录在每批完成后按同一来源复扫，按新预览逐批确认。 |
| 日志中纠正季集并入库、单文件或目录刮削 | 06 |
| 已配置来源整理、停止、定时策略 | 07 |
| 创建/撤销分享、检查/转存分享 | 08 |
| 回收站恢复或清空 | 09 |
| 光鸭离线解析、选文件下载、清理任务记录与入库进度 | 10，搜资源先读 `/skills/media-research/SKILL.md` |
| STRM 失败账本 | 已知来源编号直接用 `strm.failures(source_id=...)`，视频链接用 `action="generate"`，伴随文件用 `action="metadata"`。多来源分别查并汇报。 |
| STRM 同步、失败重试、入库验收 | 11 |
| 检查或执行有凭据的撤销 | 12 |

例如读取日志纠偏与单文件刮削示例：

```sh
sed -n '/^## 06 /,/^## 07 /p' /skills/cloud-files/references/examples.md
```

## 调查、执行与交付

1. 根目录 ID 是 `0`。文件和目录使用读取结果里的真实 `file_id`，同名时结合路径选择。只遍历任务范围；完整结果保存到 `/work`，对模型打印数量、必要路径和异常。SDK 报扫描不完整时保留未知。
2. 用户只要调查就停在只读结果。将已选文件变更组合成一份 `cloud.change` 计划。移动、复制或移动并改名到已核实的现有目录时，同时传该次读取的 `target_path` 和 `target_id`。出现身份不符时重新核对目录及用户选择，再生成预览。已有整理日志的纠偏入库用 `activity.reorganize` 一次覆盖后续整理。
3. 写调用放在脚本最后。确认卡出现后脚本已结束，确认只执行冻结计划；后续核验另开命令，从 `/work`、`/output` 或执行回执读取事实。授权由统一执行器判断。
4. 受理、运行中和结果未知均沿原编号追踪，不重复提交。部分完成时核对逐项结果，明确剩余范围。仅发现文件消失不能证明删除、移动或入库成功。
5. 文件变更、整理、STRM、媒体库可见是独立阶段。先查原链路已经联动的阶段，按需补后续动作；交付只说明实际核实的结果。
6. 按 TMDB 命名时，`media.detail` 的季总数不等于逐集映射；用 `media.episodes(tmdb_id, season)` 读取目标季，特别篇用 `season=0`。独立电影身份不能证明它不在 S00，缺对应证据就保留未知。`cloud.preview_episodes` 的帮助含完整 groups 字段，参数错误按返回的未知/必填键修正，不排列组合猜键。一次改名不调用发布格式教学，也无需为只要 SxxEyy 的任务额外整理全部单集标题。
7. 同一批次按作品和目标季合并查询。核验逐集身份时要求 `source_complete` 和 `identity_complete` 均为真，逐个比对实际季集号、单集 ID 和源文件。文件名中的多集范围不能取首集。缺少证据时汇总受影响的文件和原因，一次追问共同歧义。续审先核对已保存的范围和结果，只补缺项。写前仍需重新核验快照。
8. 已建持久任务且用户明确范围时，用 `session.advance_reads(检查项ID列表)` 连续核对目录清单、TMDB 详情和季表。按 `stop_reason` 处理未满足项，不能跳过选择或确认。可按 `result_handles` 去重回读快照。
9. 光鸭批量待确认先用 `activity.organize_choice_groups(ids)` 找共同问题。每组问一次，选定后按 TMDB ID 映射各成员下标并带上原 `selection_snapshot` 生成确认卡。未分组的单独核对。详见示例的“大批待确认组”。

## 用回执里的对应编号

| 回执或读取来源 | 后续查询 |
| --- | --- |
| `cloud.change` / `cloud.scrape` 的 `operation_ref`（`GY-...`） | `cloud.operation(operation_ref)` |
| 回收站等操作的云盘原生 `task_id` | `cloud.task(task_id)` |
| `cloud.organize` 的 `data.run_id` | `cloud.organize_status(run_id)` |
| 整理确认记录的 `confirmation_id` / 批次 `batch_id` | `activity.organize_confirmations(confirmation_ids=[confirmation_id], status="all")` / 按 `batch_id` 查询；`execution` 是实际整理回执，`log_ids` 精确关联详细日志 |
| 跳过光鸭整理待确认组 | `activity.skip_organize_confirmations` 按指定组或批次生成确认卡。回复 TG 批次卡「全部跳过」指该批跨页的全部待确认组；直接准备跳过预览。 |
| `activity.organize_logs` 的条目 `id` | `activity.organize_detail(log_id)` / `activity.timeline("organize", log_id)` |
| 下载/转存回执的 `request_id` | `activity.timeline("download", request_id)`；STRM 明细对每个不同的关联 `strm_run_id` 查一次 `strm.status(run_id)` |
| `strm.run` 的 `data.run_id` | `strm.status(run_id)` 的 `data.task` |

## 当前能力边界

光鸭已结束的离线任务记录用 `cloud.delete_offline_tasks` 清理。播放直链或画质地址导出、光鸭离线任务暂停、恢复和取消暂未开放。`downloads.pause/resume/remove` 控制 qBittorrent。历史撤销使用经 `activity.inspect_undo` 核实的凭据，回收站恢复用 `cloud.restore`。
