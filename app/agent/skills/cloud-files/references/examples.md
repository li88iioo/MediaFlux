# 光鸭 SDK 场景示例

每节独立使用。Python 片段执行时先 `import json, mf`；片段中的 `file_id`、`log_id`、`candidate` 等输入须取自当前任务的真实查询结果，所在节说明来源。名称、路径、季集按用户任务调整。跨命令变量不保留，需先从 `/work` 中保存的 JSON 重新加载；写后的跟踪编号来自实际执行回执，不能从示例猜造。

## 01 连接、容量与账号权益

“光鸭连得上吗？会员还剩多久，本月还能上传多少？”在同一脚本分别读取：

```python
print(mf.cloud.connection())
print(mf.cloud.account())
```

`cloud.account()` 的 `storage`、`membership`、`upload_traffic`、`high_speed_download_traffic` 和 `capabilities` 分别提供已查到的容量、会员、非秒传上传流量、高速下载流量和权益。字节数为 `None` 时报告未知，明确返回的 `0` 是零。收到 `partial` 时保留已经查到的分组，并查看各组的 `status`。连接诊断无需遍历目录。

## 02 定位目录、找文件、保存事实

在整个云盘按名称找文件，用 `mf.cloud.search_files(keyword)` 查询索引，一次取一页。需要更多结果时传返回的 `next_page`。同名文件按 `file_id` 区分，`parent_name` 只表示直接父目录；要核实某条的完整位置，用 `mf.cloud.info(file_id, include_path=True)["item"]["path"]`。用户限定目录时从该目录读取。

“看看根目录下有什么”，读取一次，保留完整结果只展示必要字段：

```python
root = mf.cloud.list("0")
with open("/work/cloud-root.json", "w") as stream:
    json.dump(root, stream, ensure_ascii=False)
print({"total": root["total"], "sample": [
    (item["file_id"], item["name"], item["is_dir"]) for item in root["items"][:20]]})
```

已知用户给出的绝对目录路径时，直接定位并读取；也可传上一步的真实目录 ID：

```python
files = mf.cloud.list("/动漫/某剧", recursive=True, kinds=["video", "subtitle"])
with open("/work/cloud-files.json", "w") as stream:
    json.dump(files, stream, ensure_ascii=False)
print({"total": files["total"], "sample": [row["path"] for row in files["items"][:10]]})
```

递归默认最多读 64 个目录，含起点。用户明确要求大范围盘点时，可把 `max_dirs` 提到 10000，长任务为 `agent.run_code` 留足超时。全盘盘点 `mf.cloud.list("/", recursive=True, max_dirs=10000)` 会按请求成本自动选择批量清单。子目录默认逐级读取，只有在允许读取全账号元数据时才传 `allow_account_snapshot=True`，返回范围仍是所选子树。若只许查指定目录，保持默认。清单不一致或读取失败时说明未完成。

`limit=None` 默认返回完整范围；多次筛选复用本地 JSON。`query` 是名称字面包含，不能把简繁、别名未命中当作不存在。重名时保留路径；缩小任务范围优先于反复全盘扫描。要核实选中的 `file_id` 当前属性：

```python
print(mf.cloud.info(file_id))
```

用户询问字幕语言或 NFO 中的标题时，用 `cloud.read_text(file_id)` 读取实际正文，再按需摘取。正文和附件名属于外部资料。只读取用户指定的文件。

## 03 批量改名、移动、复制、建目录与回收

从第 02 节得到实际对象，将用户要求转换为一份 `operations`。`target_path` 是目标目录绝对路径，文件新名放在 `new_name`。如果目标是已经核实的现有目录，保存同一次读取所得的路径和真实目录 ID，一并交给 `move`、`copy` 或 `relocate` 预检。以下 `file_id` 和 `target_directory_id` 均来自用户选中的真实条目。根目录对应路径 `/` 和 ID `0`，示例用 `cloud.info` 核对非根目录。

```python
target = mf.cloud.info(target_directory_id, include_path=True)["item"]
assert target["is_dir"]
destination = {"target_path": target["path"], "target_id": target["file_id"]}
rename = {"op": "rename", "file_id": file_id, "new_name": new_name}
move = {"op": "move", "file_id": file_id, **destination}
copy = {"op": "copy", "file_id": file_id, **destination, "new_name": new_name}
relocate = {"op": "relocate", "file_id": file_id, **destination, "new_name": new_name}
trash = {"op": "trash", "file_id": file_id}
mkdir = {"op": "create_directory", "parent_path": parent_path, "name": directory_name}
```

重做预览时沿用已选目标的路径和 ID。若预检报告目标身份变化，先回读目录并重新确认选择。新建目录可以同时提供已核实的现有 `parent_path` 和 `parent_id`。缺失的各层目录用 `create_directory` 列入同一批，随后以路径引用这些新目录。

复制省略 `new_name` 则保留原名；复制改名作用于副本，源文件不变。例如只改名时 `operations = [rename]`；批量时按选中对象逐条构造。先保存完整操作，再作为本脚本最后一个调用提交：

```python
with open("/work/cloud-operations.json", "w") as stream:
    json.dump(operations, stream, ensure_ascii=False)
mf.cloud.change(operations)
```

确认后另开命令，用实际回执中的 `operation_ref` 检查逐项结果，必要时回读文件。复制任务仍在运行就继续跟踪这个编号：

```python
print(mf.cloud.operation(operation_ref))
```

`trash` 移入回收站。若要求连空父目录一起处理，先核实目录全部成员，再用第 05 节的“回收空目录本身”；不能只凭选中的一个视频就删除整个父目录。目录内批处理也可用 `cloud.change` 的 `batch_files`，实际字段和容量通过 `help(mf.cloud.change)` 查询。

## 04 清洗名称、剧集编号与字幕

“去掉这些文件名里的码率”——`selected_file_ids` 来自第 02 节明确选中的真实对象：

```python
preview = mf.cloud.preview_names(selected_file_ids, mode="remove_bitrate")
with open("/work/cloud-name-preview.json", "w") as stream:
    json.dump(preview, stream, ensure_ascii=False)
print({"stats": preview["stats"], "conflicts": preview["conflicts"]})
```

原样文本替换用 `mode="replace_text", find=old_text, replace=new_text`；单目录媒体名称清理用 `mode="media_hygiene"`。核对 `entries` 的改名前后路径与 `conflicts` 后，把所选完整 `operations` 交第 03 节；冲突被排除不表示整批全成功。

“把这部剧的绝对集号映射到季集并带上字幕”——先对真实作品目录 `directory_id` 盘点：

```python
inventory = mf.cloud.episodes(directory_id)
with open("/work/cloud-episodes.json", "w") as stream:
    json.dump(inventory, stream, ensure_ascii=False)
print(inventory["groups"])
```

核实作品身份后，`tmdb_id` 使用该剧真实 TMDB ID，`target_season` 使用待核对的目标季。逐集资料与本地库存是不同查询，不用 `library.episodes` 寻找 TMDB 集名：

```python
season = mf.media.episodes(tmdb_id, target_season)
with open("/work/tmdb-season.json", "w") as stream:
    json.dump(season, stream, ensure_ascii=False)
print({"source_complete": season["source_complete"], "identity_complete": season["identity_complete"],
       "total": season["total"], "episodes": [(e["episode_number"], e["id"]) for e in season["episodes"]]})
```

核验逐集身份时检查 `identity_complete`。它表示本季非空且每集都有唯一 ID。用实际集号建立映射，核对每个文件，保留缺号。含剧场版、网络版或特典时读取 `mf.media.episodes(tmdb_id, 0)`，按真实标题、日期和来源证据核对 S00 的实际集号。未匹配项保留原名并说明未知。独立电影身份也不证明它不在特别篇列表中。空列表只说明本次该季未返回条目，来源错误不能当成空列表。

已有持久任务且用户明确了作品和季号，可把已同意的只读检查一次交给宿主。这里的 `tmdb_id`、`allowed_seasons` 和 `allowed_check_ids` 来自已经核对的用户范围，排除等待用户选择的项目。已知本轮刚声明的检查项时可省去 `task()`。普通盘点无需建任务。

```python
task = mf.session.task()["data"]["task"]
ids = []
for item in task["obligations"]:
    check = item["acceptance"]
    if (item["id"] not in allowed_check_ids or item["state"] != "pending"
            or check["kind"] != "scoped_read" or check["method"] != "media.episodes"):
        continue
    args = check["arguments"]
    if args["tmdb_id"] == tmdb_id and args["season"] in allowed_seasons:
        ids.append(item["id"])
if ids:
    step = mf.session.advance_reads(ids)["data"]
    task = step["task"]
    print(step["stop_reason"], step["completed_stages"], step["linked_ids"])
    # 仅在后续映射需要逐集数据时回读，每个本次关联的快照只取一次。
    seasons = [mf.session.result(h)["data"] for h in dict.fromkeys(step["result_handles"].values())]
print(task["remaining_obligation_ids"], task["pending_read_groups"])
```

每次最多选 16 项，默认最多发起 8 次新查询。遇到 `scope_end` 先核对下一步的用户范围，`read_limit` 只补仍缺的已授权项。遇到 `capacity` 先保留已核验结果，再拆分剩余项，勿原样重查。遇到 `blocked` 或 `confirmation_pending` 保留原问题或确认卡。其他方法按 `pending_read_groups` 补齐 `unread`，再用 `mf.session.checkpoint_task([], blockers, use_ready=True)` 关联证据并保留未解决的问题。

`unmet` 表示已有读取未满足声明条件，先查原回执、数据范围及错误原因。用户要求刷新或写后回查时按要求重新读取。

`source_path` 必须来自盘点结果的对应组。以下仅示范**用户明确要求把源 19 映射为 S02E06**；其它季集从用户或核实资料取得，不按文件数量推算 TMDB 季偏移。`title` 使用核实的作品标题：

```python
preview = mf.cloud.preview_episodes(directory_id, title=title, groups=[{
    "source_path": source_path,
    "source_episode_start": 19, "source_episode_end": 19,
    "target_season": 2, "target_episode_start": 6, "expected_count": 1,
}])
with open("/work/cloud-episode-preview.json", "w") as stream:
    json.dump(preview, stream, ensure_ascii=False)
print({"videos": preview["video_count"], "subtitles": preview["subtitle_count"],
       "subtitle_skips": preview["subtitle_skips"]})
```

同目录有多季或多版本时，按盘点事实补 `source_season` 或 `name_contains`；核对后把完整 `preview["operations"]` 交第 03 节。此处完成文件命名；用户要的是**纠正日志并入库**时直接走第 06 节。
多组已核实的映射放进同一 `groups`，一次预览后提交完整 operations。盘点 groups 中的 `positions` 是观察结果，不能原样当映射输入；准确字段见 `help(mf.cloud.preview_episodes)`。只要季集编号时不额外抓取或解析整部剧的外文单集标题；发布格式教学用于用户要求记住解析规则，不用于一次改名。

## 05 清理残留与空目录

“清理这个目录下面的残留和空目录”：`directory_id` 是已定位的任务目录，先仅预览该范围，来源目录本身保留：

```python
preview = mf.cloud.preview_cleanup(source_ids=[directory_id], include_empty=True)
with open("/work/cloud-cleanup-preview.json", "w") as stream:
    json.dump(preview, stream, ensure_ascii=False)
print({"stats": preview["stats"], "total_candidates": preview["total"],
       "sample": [(row["file_id"], row["root"]["name"], row["file_count"])
                  for row in preview["candidates"][:10]]})
```

`candidates` 为非空残留的分页展示。需要隔离时，把明确选中的真实 ID 放进 `quarantine_ids` 再预览。`operations` 只包含本批隔离与当前已核实为空的子目录，核对后按第 03 节提交确认。

`stats.planned_empty_count` 是本批要回收的空目录数。`stats.remaining_empty_count` 包含本批容量之外的空目录和可能随后变空的祖先，其中 `stats.deferred_empty_count` 是等待复扫的祖先数。向用户说明本批范围和待复扫数量。用 `cloud.operation(operation_ref)` 核对本批终态与逐项结果后，按预览 `sources` 中的同一组 ID 重新扫描。下一批使用新的 `operations` 和确认卡，隔离选择只取本轮重新核对过的 ID。要清完整个范围，以最后一次复扫中是否仍有可执行的空目录为准，并说明保留的项目。

只清理一个媒体目录时明确传入其 `source_ids`。省略时会扫描配置的整理和离线来源。

“回收这个已空的媒体目录本身”：先 `cloud.list(directory_id)` 核实为空，再精确提交目录自身，执行器仍会检查空目录条件：

```python
mf.cloud.change([{"op": "trash", "file_id": directory_id, "require_empty": True}])
```

如果还有视频、字幕或其他文件，先报告剩余成员；不扩大清理来源来绕过。回收后以原 `operation_ref` 和回收站记录核验，而不是只看目录消失。

## 06 日志纠偏入库与单文件刮削

“把待确认的杀手旅店 19 改为 S02E06 再整理入库”——定位原日志：

```python
page = mf.activity.organize_logs(origin="guangya", status="manual", keyword="杀手旅店")
with open("/work/cloud-organize-logs.json", "w") as stream:
    json.dump(page, stream, ensure_ascii=False)
print(page)
```

按标题、路径选定 `log_id`；查跳过或失败条目时改用对应状态。列表有 `has_more` 时按 `next_offset` 继续；未找到不能以第一页断言不存在。

```python
detail = mf.activity.organize_detail(log_id)
with open("/work/cloud-organize-detail.json", "w") as stream:
    json.dump(detail, stream, ensure_ascii=False)
print(detail)
```

核实原日志的文件、媒体身份和可用操作。`tmdb_id` 来自核实后的日志身份或候选；下面季集来自本例用户明确指令：

```python
mf.activity.reorganize(log_id, tmdb_id=tmdb_id, media_type="tv", season=2, episode=6)
```

一次完整预览覆盖改名、移动、原日志/待确认状态更新及配置的 STRM 联动，无需先改父目录。确认执行后新命令核对原记录：

```python
print(mf.activity.timeline("organize", log_id))
print(mf.activity.organize_detail(log_id))
```

没有对应日志、只有目录或单文件时，选真实 `file_id`；已知目标及搜索词 `query` 后一次查询可同时取得文件事实和候选：

```python
found = mf.cloud.search_media(file_id, query=query)
with open("/work/cloud-media-candidates.json", "w") as stream:
    json.dump(found, stream, ensure_ascii=False)
print(found["candidates"])
```

若只想检查文件而不搜索，用 `cloud.inspect_media(file_id)`。选择匹配身份的 `candidate`，不默认取列表第一项；TMDB 和 MetaTube 都使用候选原有身份：

```python
mf.cloud.scrape(file_id, media_type=candidate["media_type"],
                provider=candidate["provider"], external_id=candidate["external_id"],
                tmdb_id=candidate["tmdb_id"])
```

需要纠正剧集时附加核实的 `season` / `episode`。刮削回执的 `data.operation_ref` 用 `cloud.operation` 跟踪；最终再核验第 11 节的入库阶段。AI 推断不自动保存为人工学习规则。

### 大批待确认组共同选择与逐项选择

当前批量确认仅支持光鸭整理。已有批次可按 `batch_id` 查询，也可按 `task_id/source/reason/q` 筛选；SDK 的 `page_size` 可取 1–1000：

```python
page = mf.activity.organize_confirmations(batch_id=batch_id)
with open("/work/organize-confirmations.json", "w") as stream:
    json.dump(page, stream, ensure_ascii=False)
print({"total": page["total"], "pages": page["pages"], "counts": page["counts"],
       "selection_truncated": page["selection_truncated"], "items": page["items"]})
```

`items` 只是本页；按 `page=2,3,...` 读取其余页面。`confirmation_ids` 包含当前筛选全部匹配项，最多 1000；`selection_truncated=True` 时缩小筛选范围，不能声称已选全部。用户已指定范围内的多组剧集有同一作品歧义时，先读 `mf.activity.organize_choice_groups(ids)`。`ids` 只能来自用户指定范围，不能擅自加入其他页或其他批次。保留返回的原 `groups` 和 `ungrouped_ids`。对每个共同问题列出涉及目录、文件数、候选年份和 TMDB ID，一次问清。未入组的记录单独核实。

用户明确选择后，从原问题取出对应的 `group` 和用户选定的 `tmdb_id`。每组按自己的下标选取，保留原快照。候选或记录变化时重新核对，不能用新快照直接覆盖旧答案。

```python
pos = next(i for i, candidate in enumerate(group["candidates"]) if candidate["tmdb_id"] == tmdb_id)
entries = [{"confirmation_id": m["confirmation_id"], "candidate_index": m["candidate_indices"][pos],
            "selection_snapshot": m["selection_snapshot"]} for m in group["members"]]
mf.activity.confirm_organize(entries)
```

需要只读模型建议且 `review_enabled=True` 时可单独排队。

```python
print(mf.activity.review_organize_confirmations(page["confirmation_ids"]))
```

这只把复核持久排队，不确认或整理文件。后续用原 `confirmation_ids` 读取 `review_status/suggestion`，结合各条文件与候选核对。每条选择来自该条 `candidates[].index`；下面 `token_a/token_b` 和候选序号均来自已核对记录：

```python
entries = [{"confirmation_id": token_a, "candidate_index": index_a},
           {"confirmation_id": token_b, "candidate_index": index_b}]
with open("/work/organize-choices.json", "w") as stream:
    json.dump(entries, stream, ensure_ascii=False)
mf.activity.confirm_organize(entries)
```

这一次调用冻结全部选择、文件和来源规则，生成一张确认卡；每组可以选不同候选。确认后逐项进入原队列，`data.accepted/failed/items` 是受理结果。另开命令按原 confirmation_ids 查进度；大于一页继续分页：

```python
with open("/work/organize-choices.json") as stream:
    entries = json.load(stream)
progress = mf.activity.organize_confirmations(confirmation_ids=[entry["confirmation_id"] for entry in entries], status="all")
print(progress)
```

`queued/running` 尚未完成，逐条核对终态及 `error`；复核建议、入队数均不证明入库。执行来源保留为 Agent，不自动学习为人工偏好。

### 跳过待确认组

用户回复 Telegram 批次卡说「全部跳过」时，使用所回复卡片绑定的批次。即使消息显示第 2/3 页，「全部」也指这一批所有仍待确认的组。把写调用放在脚本最后，交给用户一次确认：

```python
mf.activity.skip_organize_confirmations()  # 当前 TG 回复已绑定批次
```

用户直接指定批次时传 `batch_id`，指定几组时传这些组的 `confirmation_ids`。用户说「只跳过本页」时，先核对该页的组 ID；无法确定页内成员就请用户指定。没有批次引用且范围不清时，先问要跳过哪批。确认后的回执给出逐组结果。跳过只结束本次待确认，源文件保留原位，以后重新扫描仍会尝试识别。

## 07 配置来源整理、停止与定时

“看看配置的整理来源和目标”，只读预览：

```python
preview = mf.cloud.preview_organize(max_files=20)
with open("/work/cloud-organize-preview.json", "w") as stream:
    json.dump(preview, stream, ensure_ascii=False)
print({"ok": preview["ok"], "status": preview["status"], "summary": preview["summary"],
       "sources": preview.get("data", {}).get("sources", [])})
```

从 `data.sources[].id` 选用户指定来源得到 `source_ids`；这些是整理来源。`max_files` 仅限制预览，执行会处理所选来源全部内容。只改一个媒体请用第 06 节。要求执行所选来源时：

```python
mf.cloud.organize(source_ids=source_ids)
```

确认执行后，以回执 `data.run_id` 为 `run_id`，另开命令查询：

```python
print(mf.cloud.organize_status(run_id))
```

用户要求停止该次整理才调用以下写操作；已完成的移动保留，`stopping` 后仍须查同一运行直到停止：

```python
mf.cloud.stop_organize(run_id)
```

查看定时策略，再按用户要求仅更新指定字段（例如停用未来定时整理）：

```python
print(mf.cloud.organize_schedule())
```

```python
mf.cloud.set_organize_schedule(enabled=False)
```

保存定时策略不启动整理，也不中断当前任务。其他字段如 `cron`、`notify_enabled` 查实时帮助；按回执核实配置保存与运行时生效状态。

## 08 分享创建、撤销与转存

“把选中的文件分享 7 天”——`selected_file_ids` 来自第 02 节，`share_title` 来自用户要求：

```python
mf.cloud.share(selected_file_ids, title=share_title, expires_days=7)
```

执行回执顶层 `share_url` / `access_code` 只交给当前用户，结合 `status` / `verified` 判断是否核实。结果未知先查已有分享，不再创建一次：

```python
shares = mf.cloud.shares()
with open("/work/cloud-shares.json", "w") as stream:
    json.dump(shares, stream, ensure_ascii=False)
print({"total": len(shares["items"]), "sample": shares["items"][:10]})
```

用户要求撤销时，`selected_share_ids` 取选中记录的 `share_id`，这是管理记录 ID，不能用公开链接中的 ID 替代。创建与撤销各最多 100 项：

```python
mf.cloud.revoke_share(selected_share_ids)
```

确认执行后重新读取 `cloud.shares()` 核对；撤销分享不删除原文件。

“看看这个分享，转存其中指定文件”——`share_url` 是用户提供的光鸭分享：

```python
share = mf.cloud.inspect_share(share_url)
with open("/work/cloud-share-inspection.json", "w") as stream:
    json.dump(share, stream, ensure_ascii=False)
print(share)
```

选择顶层 `files` 中实际的 `id` 形成 `selected_share_file_ids`，并核对当前配置的转存目标；它们不是自己云盘里的 `file_id`。用户要求转存时：

```python
mf.cloud.transfer_share(share_url, selected_share_file_ids)
```

执行回执顶层 `request_id` 用第 10 节时间线跟踪。转存受理、转存完成和入库分开说明；不把分享链接交给普通磁力下载接口。

## 09 回收站恢复与清空

“查查刚回收的文件”，完整读取后按任务筛选，保留真实 `file_id` 与原 `parent_id`：

```python
recycle = mf.cloud.recycle()
with open("/work/cloud-recycle.json", "w") as stream:
    json.dump(recycle, stream, ensure_ascii=False)
print({"total": len(recycle["items"]), "sample": recycle["items"][:10]})
```

要恢复的 `selected_file_ids` 从这份回收站结果选取，最多 200 项：

```python
mf.cloud.restore(selected_file_ids)
```

执行回执 `status/task_id/verified` 判断受理情况；有原生 `task_id` 时，另开命令查该任务，再回读 `cloud.info(file_id)` 和回收站核实恢复结果：

```python
print(mf.cloud.task(task_id))
```

**仅用户明确要求永久清空整个回收站**时用下列操作，由执行器展示高风险确认；不是清空当前筛选结果，执行期间新进入回收站的对象也可能被删除：

```python
mf.cloud.clear_recycle()
```

受理后按原任务核验；永久清空不支持恢复。只想处理少数文件时不能用此方法代替选择性删除。

## 10 光鸭下载与入库跟踪

只有用户接受按规则自动选择时，才省略选集提交：

```python
mf.downloads.submit(url, target="guangya")
```

用户要求先看清单、只下部分或排除指定文件时，先只读解析。记录是真实索引，`selected` 是规则默认值，`locked` 表示光鸭不允许选中。先将用户的要求对应到文件名和索引，匹配不明确时先核对。

```python
manifest = mf.cloud.resolve_offline(url)
print(manifest)
```

将用户同意下载的文件索引放入 `selected_indexes`。排除指定文件时，按用户要求从清单中算出剩余选集。可以手选未被光鸭锁定的文件，协议启停与链接级排除规则仍适用。若清单不可验证、命中项不明确或剩余选集为空，到此停止并说明原因。手选或排除时必须同时提交真实索引和同次解析的 `manifest_digest`，请勿改用省略选集的提交。

```python
mf.downloads.submit(
    url, target="guangya", file_indexes=selected_indexes, manifest_digest=manifest["manifest_digest"],
)
```

确认卡只列出选中的文件及光鸭接收目录。清单变化时重新解析并核对选择。选集随原下载请求保存，失败重试仍复验同一清单与索引。

用户提交 `.torrent` 时，从当前会话提供的种子引用取得 `artifact_id`。解析和提交使用同一个 `artifact_id`。

```python
manifest = mf.cloud.resolve_offline(artifact_id=artifact_id)
print(manifest)
```

核对文件并得到非空 `selected_indexes` 后提交。用户接受按规则自动选择时，可以同时省略索引和摘要。

```python
mf.downloads.submit(
    artifact_id=artifact_id, target="guangya",
    file_indexes=selected_indexes, manifest_digest=manifest["manifest_digest"],
)
```

确认执行后，使用回执顶层 `request_id` 跟踪，不通过全盘任务列表猜关联：

```python
progress = mf.activity.timeline("download", request_id)
print(progress)
```

`data.title` 是已补全的名称；`data.stages` 是下载、整理等各阶段，`data.gaps` 是未复核范围。这是持久快照；`task_bound=False` 只表示未记录绑定，不能说“云盘没有任务”。问下载到哪里，先看 `data.destination_evidence.guangya.receiving` 的接收目录、`data.organize_evidence.files` 的归档记录。要核实当前完整路径时只检查相应 ID；已回收或已经失去关联的原暂存目录不能靠全盘搜索重建。没有编号可按片名用 `activity.search(片名)` 取 download 项的 id。只有已确认可重试的失败才走 `downloads.retry(request_id, target="guangya")`。

用户要看云盘离线队列时才读完整任务列表：

```python
tasks = mf.cloud.offline_tasks()
with open("/work/cloud-offline-tasks.json", "w") as stream:
    json.dump(tasks, stream, ensure_ascii=False)
print({"total": len(tasks["items"]), "sample": tasks["items"][:10]})
```

原生任务、下载请求、整理运行是不同编号。离线下载完成尚未证明入库；详情继续用原下载请求时间线，缺哪一阶段再处理哪一阶段。

用户明确要求清理离线列表时，从 `tasks["items"]` 选择已结束记录的真实 `id`，用 `cloud.delete_offline_tasks(task_ids)` 生成确认卡。它保留云盘文件和原下载历史。运行中、终态不明或仍在被 MediaFlux 跟踪的任务会被拒绝。用户要取消下载时，不可用清理记录代替取消。受理后可用 `cloud.offline_tasks()` 核对。

## 11 STRM 与媒体库验收

用户给出 STRM 来源编号查询失败文件时，直接读取下方的失败账本。按下载或整理任务追踪同步时，先查看该任务时间线，找到关联的 STRM 运行。需诊断同步配置与本地索引时 `strm.diagnose()` 不触发全盘扫描；需补同步时从状态中取得真实来源：

```python
status = mf.strm.status()
with open("/work/cloud-strm-status.json", "w") as stream:
    json.dump(status, stream, ensure_ascii=False)
print(status)
```

`strm_source_ids` 从 `data.sources[].id` 选择，与整理来源 ID 区分。要求补同步时：

```python
mf.strm.run(source_ids=strm_source_ids)
```

确认执行后，实际回执的 `data.run_id` 为 `strm_run_id`，另开命令核验：

```python
print(mf.strm.status(strm_run_id))
```

`data.task` 是指定运行，不能用最近一次成功替代。部分失败时只读明细：

```python
failures = mf.strm.failures(status="open", source_id=strm_source_id)
with open("/work/cloud-strm-failures.json", "w") as stream:
    json.dump(failures, stream, ensure_ascii=False)
print(failures)
```

`strm_source_id` 可直接用用户指定的 STRM 来源编号。问题是“还有没解决的吗”时，按当前来源的 `matched_failures.open` 与 `retrying` 分开报告。按 `data.next_offset` 继续读完所需范围。用户要求重试时，将选定 open 记录的整数 `id` 组成 `failure_ids`：

```python
mf.strm.retry_failures(failure_ids)
```

核对回执实际重试数量并重读记录，不以排队数声称修复成功。需要更早运行时读 `strm.history`；定时策略用 `strm.schedule/set_schedule`，元数据队列用 `strm.metadata_status`。关队列和取消积压的差别见实时帮助，不从文件同步状态推断元数据已完成。

STRM 完成后，媒体库扫描受理仍不等于已入库。用 `library.libraries(server="jellyfin")` 确定目标库，必要时 `library.refresh("jellyfin", library_id)` 提交扫描。以第 06 节 S02E06 为例，`title/tmdb_id/library_name` 是该任务已核实身份与库名：

```python
audit = mf.library.audit(title, tmdb_id=tmdb_id, season=2, target_episode=6,
                         library_name=library_name, refresh=True)
with open("/work/cloud-library-audit.json", "w") as stream:
    json.dump(audit, stream, ensure_ascii=False)
print(audit)
```

结合 `data.local_inventory_complete`、`data.sources` 和目标集的库存证据交付；仅为一集入库，不要求整季齐全才算成功。电影可用 `library.presence` 核对身份存在性；`possible/indeterminate` 和来源失败保留未知，存在性检查不能替代指定库归属、版本或实际播放验收。

## 12 检查并撤销有效历史操作

“最近有没有能撤销的整理？”只读检查，跳过没有回退快照的条目，其它异常保留：

```python
offset, inspected = 0, None
while inspected is None:
    page = mf.activity.organize_logs(origin="guangya", limit=50, offset=offset)
    for item in page["items"]:
        try:
            inspected = mf.activity.inspect_undo(item["id"])
            break
        except mf.Error as error:
            if error.code != "undo_not_supported":
                raise
    if inspected is not None or not page["has_more"]:
        break
    offset = page["next_offset"]
with open("/work/undo-inspection.json", "w") as stream:
    json.dump(inspected, stream, ensure_ascii=False)
print(inspected)
```

读完全部页面仍为 `None` 才能报告没有可撤销记录。有结果时 `data.affected` 是总量，`data.changes` 只展示最多 20 项，方向为当前 `from` → 撤回后 `to`。用户明确要求撤销后另开命令加载凭据，最后一步提交：

```python
with open("/work/undo-inspection.json") as stream:
    inspected = json.load(stream)
mf.activity.undo(inspected["data"]["receipt_id"])
```

凭据仍需执行器复验时效、当前版本和归属。受理后沿原 `log_id` 查时间线，不重复消费凭据；不能借此撤回下载、通知或任意无快照的历史操作。
