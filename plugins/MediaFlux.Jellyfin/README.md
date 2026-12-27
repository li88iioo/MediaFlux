# MediaFlux Jellyfin 插件

版本 **0.1.9**（程序集 / manifest **0.1.9.0**）。已验证 **Jellyfin 12.2 / 12.3 / 12.4，.NET 10**。编译 API 基线为 `12.2.0`，manifest 最低 ABI 为 `12.2.0.0`。未来版本仍需独立验证。

插件默认关闭，仅拦截用户明确发起的 Jellyfin `DELETE /Items/{itemId}`、`DELETE /Items?ids=...`。扫描发现 STRM 消失、清库或定时任务不会触发 MF 云端删除；插件关闭或请求完全不涉及映射内 STRM 时，继续原生删除行为。

## 配置

安装与在线更新见 [用户指南](../../docs/jellyfin-plugin.md)。仓库地址：

```text
https://github.com/li88iioo/MediaFlux/releases/download/manifest/manifest.json
```

在管理员插件配置页：

1. 保持关闭，保存 MF URL、用户名、密码并测试连接。连接使用登录会话和 CSRF，HTTPS 使用系统证书验证。
2. 点击“同步 MF 范围”，统一读取 MF 的 Jellyfin 映射和媒体库，不再支持手动映射。
3. 核对范围后启用。MF URL / 用户名变化后必须重新同步。旧手动配置首次升级会停用并清空旧范围，保留连接凭据，重新同步后才能启用；旧 MF 同步配置保留。
4. 仍需由真实 Jellyfin 用户发起纳管删除。API key 不能绕过用户可见性和 `CanDelete`，整批请求在云端写入前统一校验。

## 删除协议与范围

每次删除在同一已登录 MF 会话中先请求 `GET api/jellyfin/delete-capabilities`，必须返回 `scope_version: 1`，且 `kinds` 包含全部 `movie / episode / season / series`；所选范围包含文件夹时，还必须支持 `folder`。能力不缓存；接口不存在、鉴权失败、返回格式或版本 / kind 不匹配均不发送删除 POST。

通过握手并再次复核本地状态后，调用原有 `POST api/jellyfin/delete`，固定使用 `mapping_mode=mf`，发送路径、指纹及范围：

```json
{
  "paths": ["/jellyfin/strm/Film/Film.strm"],
  "fingerprints": {"/jellyfin/strm/Film/Film.strm": "sha256:<STRM原始字节哈希>"},
  "mapping_mode": "mf",
  "scopes": [{"kind":"movie","root":"/jellyfin/strm/Film","paths":["/jellyfin/strm/Film/Film.strm"]}]
}
```

插件不发送手动 `mappings` 字段。所有路径都是 Jellyfin 文件系统路径，顶层 `paths` 与完整 `fingerprints` 对应所有 scopes 的 STRM 并集。

| kind | root | 授权范围 |
| --- | --- | --- |
| `episode` | `null` | 仅自身 STRM；本地原生删除还可移除同目录、同名且明确归属的伴随文件，不扩大到父目录 |
| `movie` | 独立直接父目录，或 `null` | 只有原生 `GetDeletePaths()` 已删除独立直接父目录时才授权目录；原生文件级删除传 `null`，仅自身 STRM 与明确伴随文件 |
| `season` / `series` | 原生所选季 / 剧目录 | 枚举全部纳管 STRM，核对每个文件对应的电影 / 单集及全部原生递归删除对象的当前用户权限 |
| `folder` | 明确选中的原生文件夹 | 校验完整目录和全部已入库媒体，不能使用映射根、来源根或归档根 |

Jellyfin 在所选电影／单集中明确记录的 `AdditionalParts` 可一并授权；每个分片必须已入库、归属一致、对用户可见且可删除，并位于原生删除范围内。不会只按 CD1/CD2 文件名猜测归属。父目录与子媒体同时勾选时，由完整目录统一认领成员，不受勾选顺序影响。Windows UNC 正反斜杠和原生文件枚举使用统一路径比较。

明确独立目录授权包括其**全部已有非媒体伴生内容**，如 `1`、`1.X`、NFO、封面及其它非媒体扩展名；不会将未知非媒体扩展名一律拒绝。仍拒绝以下不确定或扩大范围的请求：

- 映射根或包含映射根的目录、虚拟 / 非文件对象、没有唯一原生目录的季 / 剧。
- 目录混放 Jellyfin 12.2 官方命名规则识别的本地视频 / 音频，或库内其它归属对象。
- 未入库、不可见、无删除权限或不属于所选作品的 STRM；电影 / 单集范围出现未选中且没有明确分片归属的 STRM。
- 符号链接、悬空链接、重解析点，以及路径经过链接。
- 多版本、关联版本和归属不明的分片；使用当前关联索引检查，不依赖旧内存版本数组。

云端目录绑定由 MF 按祖先链和既有 STRM 生成规则核对，插件不猜测云端目录。压缩 / 折叠层级无法对应的季 / 剧 / 文件夹会被 MF 拒绝；电影云端目录存在未选视频时，MF 可降为同名伴随精确删除，季 / 剧 / 文件夹则整批拒绝。插件不会自行创建另一套云端删除执行器。

## 等待和复核

只有 MF 任务 `completed` 且 `result.ok=true`，并通过成功后复核，才放行 Jellyfin 原生操作：

- 提交前（登录 / 能力握手之后）及 MF 成功后，使用同一套逻辑检查原生范围、目录快照、STRM 集合 / 原始字节哈希、可见性 / `CanDelete`、主版本与关联版本。
- 重新加载原生子项缓存，拒绝新增 / 换路径 / 换类型的原生递归删除对象。任何新增文件（包括 `1.X`、封面）、目录或 STRM 都不能扩张最初授权。
- MF 成功后允许原有文件或整个原有目录已被联动删除；不会把缺失文件当成新的删除触发器。剩余 STRM 必须仍与原 fingerprint 一致。
- 最终复核通过后，传给 Jellyfin 的批量删除 ID 去重，并合并已由所选父目录原生递归覆盖的子项。其他选中条目继续交给原生批量删除。
- MF 失败、partial、超时、失联、权限或内容变化均阻断本地删除；不会重新登录后重放云端 POST。已提交任务时先核对 MF 日志，勿盲目重试。

单次最多 1000 个 STRM，单项原生文件范围 / 递归对象检查最多 10000 条。最后一次复核与 Jellyfin 原生操作并非跨进程文件系统事务；不要在明确删除期间并发向该目录写入媒体。MF 的已完成任务也无法因本地复核拒绝而回滚。

## STRM 起播加速

Jellyfin 12.2–12.4 的 `MediaSourceManager.GetPlaybackMediaSources` 对 `.strm` 无条件执行带远程探测的 `FullRefresh`，`MediaInfoHelper` 总以 `allowMediaProbe=true` 调用。插件服务注册晚于核心服务：`StrmProbeMediaSourceManager.Decorate` 取出按类型注册的官方单例，改由包装层提供 `IMediaSourceManager`，其余成员全部委托官方实现。宿主改为工厂 / 实例注册时不接管；新版宿主若改动 `IMediaSourceManager` 导致包装类型加载失败，`PluginServiceRegistrator.TryWrap` 只放弃起播加速，不让 Jellyfin 因注册异常把整个插件标记为故障。两种情况设置接口都返回 `strm_fast_start_available=false`（按类型名判断，不加载包装类型）。

- 开关 `StrmFastStart` 默认关闭，在调用时读取（`IMediaSourceManager` 在插件实例创建前已被解析）。
- 仅当条目是视频 `.strm`、`StrmProbeLedger` 中的指纹与当前 `.strm` 原始字节 SHA256 一致、且库内同时有音视频流时，以 `allowMediaProbe=false` 调用官方实现。播放探测与后台预探测共用同一条目的在途状态。一轮探测独立完成且文件仍为同一内容时才记录指纹。重叠的调用各自继续原生探测，随后独立成功的探测可以恢复加速。
- `StrmPreProbeService` 处理新入库的视频 `.strm`，以及已记录或正在排队且内容变化的条目。入库扫描结束后串行调用 `RefreshMetadata(FullRefresh, EnableRemoteContentProbe)`，已有有效探测结果的条目直接跳过。探测期间收到换源更新时使在途证据失效，并安排下一轮核对最终内容，即使文件又改回最初的内容。最多排队 200 个，超出部分留到首次播放。`ItemRemoved` 删除记录。
- 后台预探测遇到单个条目的媒体库查询、媒体流读取或刷新失败时，记录警告并继续处理队列。
- 指纹记录为插件配置目录下的追加式 TSV，当前每行格式为 `4<TAB>条目ID<TAB>指纹`。空指纹表示删除，`-` 表示此条目仍可响应后续更新，当前需重新核对。升级时忽略无版本及第 2、3 版记录，后续探测成功后按需重建。重复和墓碑行过多时在加载阶段重写。记录文件读取失败时，使用 Jellyfin 原生探测。探测完整成功并取得音视频流后，进程内即可缓存新指纹，持久化取决于写盘是否成功。

## 本地构建与官方 TestServer 测试

使用 .NET SDK 10.0.405：

```bash
dotnet build plugins/MediaFlux.Jellyfin/MediaFlux.Jellyfin.csproj -c Release
DOTNET_BIN=dotnet bash plugins/MediaFlux.Jellyfin/scripts/verify.sh 12.2
DOTNET_BIN=dotnet bash plugins/MediaFlux.Jellyfin/scripts/verify.sh 12.3
DOTNET_BIN=dotnet bash plugins/MediaFlux.Jellyfin/scripts/verify.sh 12.4
```

可用 `DOTNET_BIN` 指定 SDK，`JELLYFIN_VERIFY_CACHE` 指定官方源码缓存。脚本复用已下载源码，不改变生产插件 12.2.0 的编译基线。

测试在 ASP.NET TestServer 中分别加载**真实官方 12.2 / 12.3 / 12.4 `LibraryController` / `PluginsController`**，不是复制控制器；底层媒体库 / 用户存储和 MF HTTP 响应为可控测试替身。覆盖五种范围、分片归属、完整指纹、能力握手、权限 / 版本保护、文件竞态、失败不重放、配置迁移、Logo HTTP 接口，以及 STRM 起播加速的包装注册、指纹记录、预探测与设置接口。不启动生产 Jellyfin，不连接生产 MF / 云盘。

需要核验插件与 MF 的请求契约时，设置 `MEDIAFLUX_DELETE_CONTRACT_DIR` 后运行上述验证脚本，再用 MF 测试环境执行：

```bash
.venv/bin/python -B -m tests.jellyfin_plugin_contract "$MEDIAFLUX_DELETE_CONTRACT_DIR"
```

该步骤把 C# 实际发送的文件夹、分片及重叠选择请求交给 MF 的真实校验与删除规划，云盘及文件均为隔离夹具。

## 打包

整合及最终验证完成后才运行：

```bash
DOTNET_BIN=dotnet bash plugins/MediaFlux.Jellyfin/scripts/package.sh
```

发版前在 `changelog.json` 写入新版本的真实更新说明（以上一插件标签到本次提交的变更为准）；缺少当前版本说明时打包直接失败，不再以简介代替。发布清单同时用该文件修正已发布版本的说明文字，资产地址与校验值不变。

脚本校验版本、框架 / ABI、插件 ID、更新说明，生成 `artifacts/MediaFlux.Jellyfin-0.1.9.0.zip` 和 SHA256。包内 README 使用 `docs/jellyfin-plugin.md` 用户指南。
