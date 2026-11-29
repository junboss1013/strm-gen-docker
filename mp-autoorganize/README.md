# mp-autoorganize —— 115 转存影视全自动整理

一条链把「115 里刚转存进来的东西」变成「Emby 里能看、有海报、有简介的条目」。

```
115 /最近接收、/转存          ← 转存落点（inbox，strm-gen 不扫这里）
        │  组织器每 2 分钟扫一次
        ▼
MoviePilot 识别               ← 判电影还是电视剧，查 TMDB
        │
        ▼
按规范改名并 move
        ├─ /影视库/电影/片名 (年) {tmdbid=xxx}/片名.英文名.年.来源.分辨率.mp4
        └─ /影视库/电视剧/剧名 (年) {tmdbid=xxx}/Season NN/剧名 - SxxEyy.mkv
        │
        ▼
POST strm-gen /refresh        ← 触发增量同步，生成 strm
        │
        ▼
Emby 扫库 + 刮削              ← 海报、简介、演员、字幕
```

整理只做**网盘内 move**，115 服务端完成，秒级，不下载不占额外空间。

---

## 一、为什么这样设计

**1. inbox 优先；媒体库只做「类型错配」纠正。**
inbox 不在 strm-gen 的 MAPPINGS 里，搬出去只会产生「新增」，永远不会被判「删除」，是最安全的入口。
但教父资源转存插件会把资源**直接落到 `/影视库/电影` 或 `/影视库/电视剧`**，还用正则猜类型——
猜错时（例如把剧集《瓢虫少女 第一季》判成电影）资源根本不经过 inbox。
所以每轮还会巡检两个媒体库的一级目录（`guard`）：用少量样本文件调 MoviePilot 预览，
**只要 TMDB 给出的目标库与源库不一致，就判定「放错库」并自动搬到正确的库**。
同库但只是命名不规范的只写日志报告、不自动动，避免误伤按旧模板整理的存量。

**2. 两跳确认，不抢跑。**
文件第一次出现只记快照；下一轮大小和修改时间都没变、且静置超过 `settle_seconds`，才动手。避免整理到转存到一半的文件。

**3. 只交明确文件，不交整个目录。**
MoviePilot 整理目录时会把 `Subs/ita.srt`、`Subs/fin.srt` 当成独立电影去识别，产出 `Ita (2024)`、`Fin. (2026)` 这种幽灵条目，甚至跨电影目录搬文件。所以组织器先自己列出「视频 + 与视频同名的字幕」，用 `fileitems` 列表提交，Subs 目录不进去。

**4. 识别必须收敛。**
预览结果如果落到两个以上媒体目录，直接拒绝，进待处理。宁可不整理，也不搬错。

**5. 识别失败不动文件。**
短剧、网大、自压资源在 TMDB 上可能没有条目。这类留在原地进 pending，隔 1h / 6h / 24h / 7d 重试，不会硬猜名字。

**6. 刮削前置到「重命名」这一步。**
TV 命名模板带 `{% if tmdbid %} {tmdbid={{tmdbid}}}{% endif %}`，整理出的剧集目录名形如
`奇迹少女 (2015) {tmdbid=65334}`。strm-gen 照抄这个目录名，Emby 扫到 `{tmdbid=}`
会直接按 ID 拉元数据，不用靠片名猜——**刮削所需的身份在重命名时就已经固化进路径**。
电影模板本来就这么做，剧集模板补齐后两条链路一致。

**7. 大合集分批提交，且「504 不等于失败」。**
一次把 156 集交给 MoviePilot `/transfer/manual`，nginx 会在 600 秒掐断返回
`504 Gateway Time-out`，但**后端往往仍在继续搬**。所以整理按 `apply_batch_size`
（默认 10 个文件/批）分批提交，每批超时 `apply_timeout`（默认 600s）；
最后不盲信 HTTP 响应，而是拿预览阶段得到的预期目标路径去 115 上逐个复核落盘
（`verify()`）。只要目标文件都在，即便连接被掐断也判定成功；真的没搬完才进
pending 下轮续搬。实测 156 集合集被 504 掐断后，后端仍把 156 个文件全部搬到了
`奇迹少女 (2015) {tmdbid=65334}/Season 01~06`，源目录残留 0 个视频。

---

## 二、部署

```bash
cd /vol1/1000/docker/moviepilot/mp-autoorganize
chmod 600 config.json
docker compose up -d
docker logs -f mp-autoorganize
```

容器用 `python:3.11-alpine`，只跑标准库，不用构建镜像。`network_mode: host`，直接访问 `127.0.0.1:3000`（MoviePilot）和 `127.0.0.1:5679`（strm-gen webhook）。

**当前已全自动启用**：`config.json` 里 `"apply": true`，容器 `restart: unless-stopped`，
开机自启、每 2 分钟扫一次 inbox，识别成功即真搬、真刷 strm。

需要临时回到「只预览不动文件」时，把 `apply` 改回 `false` 后
`docker restart mp-autoorganize`；也可以随时看计划与历史：

```bash
docker exec mp-autoorganize python3 /app/organizer.py preview
docker exec mp-autoorganize python3 /app/organizer.py status
```

---

## 三、命令

| 命令 | 作用 |
|---|---|
| `organizer.py scan` | 只列 inbox 里的候选，不识别 |
| `organizer.py preview` | 走识别，打印计划，不移动 |
| `organizer.py run --once` | 跑一轮（是否真动由 `apply` 决定） |
| `organizer.py run --once --yes` | 本轮强制真动 |
| `organizer.py run --once --only "名字"` | 只处理指定条目 |
| `organizer.py daemon` | 常驻（容器默认就是这个） |
| `organizer.py adopt "/影视库/电影/某片 (2026)"` | 治理存量：整理指定路径，默认只预览，加 `--yes` 真动 |
| `organizer.py guard` | 巡检媒体库一级目录，只预览并报告；加 `--yes` 真纠正放错库的资源 |
| `organizer.py status` | 看历史、待处理、统计 |

---

## 四、配置

**首次部署**：仓库里只有脱敏的 `config.example.json`。先复制再填真实值：

```bash
cp config.example.json config.json
chmod 600 config.json
# 填入 MoviePilot 账号密码、strm-gen webhook token
```

`config.json` 已被 `.gitignore` 忽略，不会提交。示例里 `apply` 为 `false`（只预览），
确认识别结果没问题后再改成 `true`。

```json
{
  "moviepilot": { "api": "http://127.0.0.1:3000/api/v1", "username": "...", "password": "..." },
  "storage": "u115",
  "target_storage": "u115",
  "inbox": ["/最近接收", "/转存"],
  "settle_seconds": 180,
  "min_size_mb": 30,
  "scan_depth": 2,
  "max_items_per_tick": 3,
  "tick_seconds": 120,
  "scrape": true,
  "guard_enabled": true,
  "junk_cleanup_enabled": true,
  "junk_max_mb": 5,
  "apply": true,
  "strm_webhook": { "url": "http://127.0.0.1:5679/refresh", "token": "..." }
}
```

| 项 | 说明 |
|---|---|
| `inbox` | 转存落点。`/最近接收` 是 115 默认收件箱，`/转存` 是手动投放区 |
| `settle_seconds` | 静置多久才动手，默认 180 秒 |
| `min_size_mb` | 小于这个体积的文件忽略，挡样片和花絮 |
| `max_items_per_tick` | 每轮最多处理几个，防止一次涌入打满 MoviePilot |
| `tick_seconds` | 扫描间隔 |
| `apply_batch_size` | 真实整理时每批提交几个文件，默认 10。避免大合集被 nginx 600s 网关超时掐断 |
| `apply_timeout` | 单批整理请求超时，默认 600 秒 |
| `guard_enabled` | 是否巡检媒体库一级目录（接住插件直接落库的转存） |
| `guard_max_per_tick` | 每轮最多自动纠正几个「放错库」的目录，默认 1 |
| `guard_preview_timeout` | 巡检样本预览超时，默认 240 秒 |
| `scrape` | 真实整理时让 MoviePilot 前置刮削、把 nfo/图片写回 115（当前 `true`） |
| `junk_cleanup_enabled` | 是否自动清理「只有广告/引流文件、无真实视频」的坏目录，默认 `true`（1.1.14） |
| `junk_max_mb` | 单文件体积低于此值的视频视为引流广告，默认 5 MB（1.1.14） |
| `apply` | 总开关。`true` 真搬，`false` 只预览（当前为 `true`） |

---

## 五、踩过的坑

**1. 电影模板里的 `{tmdbid=...}` 是有用的**
目录名带 tmdbid，Emby 能精确匹配，不用靠文件名猜。别为了好看删掉。

**2. `Subs/` 目录是雷**
见「为什么这样设计」第 3 条。这是实测踩出来的：一个 YTS 电影被识别成 6 个文件，其中 4 个是 ita/fin/dan/eng 字幕，被搬去 4 个不同的「电影」目录。

**3. 整理完源目录不一定消失**
MoviePilot 只搬选中的文件，`.txt`、`.jpg`、`Subs/` 会留在原地。组织器会清掉「只剩 txt/jpg」的空壳；**带字幕的壳故意保留**，宁可堆一点也不误删。

**4. 识别失败是常态，不是故障**
短剧、网大、自压资源 TMDB 上查不到。`status` 里能看到原因，处置办法见下节。

**5. MoviePilot 的 token 会过期**
组织器遇到 401 自动重新登录，不用管。

**6. `adopt` 会触发 PRUNE**
治理媒体库里已有目录时，旧路径消失会让 strm-gen 判删除。单部占比低于 50% 时它会正常删旧建新；如果你一次 `adopt` 掉半个库，会被安全阀跳过，然后新旧并存。**治理存量要一部一部来。**

**7. `504 Gateway Time-out` 不代表整理失败**
MoviePilot 前面的 nginx 默认 600 秒读超时。大合集真实 move 超过 600 秒时，
客户端拿到 504，但 MoviePilot 后端可能已经把文件全搬完了。所以现在按批复核落盘，
**以 115 上目标文件是否存在为准，不盲信 HTTP 响应**（见设计原则第 7 条）。
遇到 504 先看 `status` 和 115 目录，别急着重跑，重复提交会让已搬走的文件报「源不存在」。

**8. 发布组引流包：整目录只有广告 mkv，preview 永远识别不出正片（1.1.14）**
微信转存的「全xx集」引流包，目录里往往只有一两个几百 KB 的 `.mkv`，文件名是
`【更多高清剧集下载请访问 www.DDHDTV.com】…`，真实剧集根本没转存成功。这种目录
- 走 inbox：`min_size_mb` 会挡掉，不会整理；
- 走 guard 巡检（插件直接落库）：preview 识别不出正片，旧逻辑只判 `ok` 跳过，永久残留。

1.1.14 加了 `is_junk_video()`：视频文件名命中推广语（`更多高清/打包下载/广告/预告…`）
**或**体积 < `junk_max_mb`（默认 5MB）即判为引流垃圾。`_shell_only()` 不再把这类文件
当正片，整棵树只有垃圾时判为空壳；`guard_verdict()` 增加 `junk` 判定，巡检到就直接删并
触发 strm-gen 同步清 Emby。**安全边界**：树里只要有一个真实视频（体积正常、无推广语）
就保留；未知扩展名（rar/zip 等）也保留，避免误删。
实测：苍兰诀引流包（2 个 636KB 广告 mkv + 36 个假 strm）已从 115 和 Emby 清除，
同名的 36 集真资源（带 `{tmdbid=130368}`）保留且可播。

**9. 电影没走通 + 同一批文件两次入库（1.1.15）**
现象①：教父插件转存电影到 `/影视库/电影` 后，电影一直停在「不规范目录名」，不像电视剧
那样被自动重命名入库。根因是 `guard_verdict()` 把「同库但换目录名」一律判 `suspect`（只报告
不动）——电视剧靠插件 settlement 链自动整理，电影没有这条链，全卡在这里。
1.1.15 区分两种情况：目标带 `{tmdbid=}` 且目标规范目录尚未建立 → 判 `fix` 自动补齐整理
（电影链路）；目标目录已存在 → 判 `ok` 跳过（遗留源目录，防止重复入库）。目标不带 tmdbid
的存量仍保持 `suspect` 只报告，不误伤。新增 `suspect_auto_fix`（默认 true）可关。

现象②：一批剧集（百花杀 37 集）21:26 已入库成功，21:38 又被「二次整理」提交，因目标同名
+ 覆盖模式 `never` 导致 37 条「入库失败」告警（文件其实没坏）。根因是 MoviePilot 的
`AI_AGENT_RETRY_TRANSFER=True` 把已入库文件当失败项重试，且二次提交的源路径是规范目录、
与首次成功记录（发布组原名）路径不同，内置的同路径成功保护失效。
根治三件套（本次已在线上落地）：
- MoviePilot `app.env` 设 `AI_AGENT_RETRY_TRANSFER='False'`（关掉有误判的自动重试）；
- 115 相关目录 `Directories.overwrite_mode` 由 `never` 改 `latest`（同名二次提交判为「已最新」
  而非失败，对所有触发源兜底）；
- 整理器 `guard_verdict` 的「目标目录已存在→ok」幂等（防止 guard 自己重复搬）。

实测：4 部电影（好想去你的世界爱你 / 奇迹少女 / 年轻的心 / 附带伤亡）自动补齐整理到
带 `{tmdbid=}` 规范目录，落盘 1/1、清理空壳源目录；Emby 有带 tmdbid 条目 + 海报；公网直链
`206 + MKV/MP4 文件头`。电视剧遗留源目录全部判 `ok`（不再重复入库），失败告警停在修复前。

> 已知限制：OpenList（Alist）目录缓存 TTL 较长，115 上已删的旧目录在 strm-gen 的 Alist web
> 通道里会短暂残留（幽灵 strm / Emby 旧条目），等缓存过期自愈。查 115 真实目录以 MoviePilot
> `/storage/list`（open 通道）为准；`refresh=True` 无权限（403）。

---

## 六、识别失败怎么办

`organizer.py status` 会列出 pending，带失败原因和下次重试时间。

三种处置：

1. **改文件名再转存**：把 `古玩局中局＆骨中骨.S1E1.mp4` 改成 `剧名.S01E01.mp4`，尽量贴近 TMDB 的正式中文名或英文名。
2. **在 MoviePilot 里加识别词**：设定 → 识别词，把「＆」这类符号映射成空格。
3. **人工放进去**：MoviePilot 后台「手动整理」里选这个文件，手动指定 TMDB ID。

失败条目不会被删除，也不会被搬走。

---

## 七、和 strm-conventions 的关系

| 目录 | 负责 |
|---|---|
| `strm-conventions/` | 存量治理工具：`organize115.py`（批量整理已有剧）、`rebuild_strm.sh`（整理后重建 strm）、`restore_config.py`（恢复目录配置与模板） |
| `mp-autoorganize/` | 增量自动化：盯着 inbox，新东西进来就整理、刷 strm、让 Emby 刮削 |

两者共用同一套 MoviePilot 目录配置和命名模板。目录配置在 postgres 的 `systemconfig.Directories`，模板在 `config/app.env`，容器重建都不丢。

---

## 八、上线状态（2026-11-29）

**已全自动运行**，四段链路各自的职责与现状：

| 环节 | 谁做 | 触发方式 | 状态 |
|---|---|---|---|
| ① 115 转存落 inbox | 115 / MoviePilot 原生 | 转存动作 | 已有 |
| ② 扫描 → 识别 → 按电影/电视剧规范改名并 move | `mp-autoorganize` 常驻容器 | 每 120s 扫 `/最近接收`、`/转存`，并巡检两个媒体库一级目录 | **已启用** `apply=true` |
| ③ 生成 strm | strm-gen 1.1.11 | 整理完成 POST `/refresh`（另有每 2h cron 兜底） | **已启用** |
| ④ Emby 入库 + 刮削 | strm-gen 触发 Emby 扫库 | 同步结束自动 SCAN（另有每 3h cron 兜底） | **已启用** |

**上线前修掉的最后一个卡点**：strm-gen 1.1.9 及以前，movie 分支用
`os.sep in rel` 判断目录层级。MoviePilot 整理后的规范结构是
`片名 (年) {tmdbid=xxx}/片名.mp4`——视频直接放一级目录，`rel` 里没有分隔符，
于是 strm 被写进「用文件名命名」的错误目录，Emby 里多出一个假电影、真电影反而没条目。
1.1.10 改成 `if rel`，覆盖「一级目录直放 / 二级 release 目录 / 根目录直放 / 电视剧」四种情形的单测全过。

**端到端实测记录**：

- MoviePilot 整理《另一个妈妈 (2026)》→ 生成 `另一个妈妈 (2026) {tmdbid=1400837}/另一个妈妈.Other Mommy...mp4`
- strm-gen 1.1.10 生成 `/media/每日更新/电影/另一个妈妈 (2026) {tmdbid=1400837}/...strm`
- Emby 新条目 `Id=5171043`，`ProviderIds={Tmdb:1400837, Imdb:tt36586020}`，`ImageTags=[Primary, Logo]`
- 顺带清掉历史遗留的 573 个失效 strm（560 个 Emby 垃圾条目），备份在
  `/vol1/1000/docker/strm-gen/bak-1110/`，可回滚
- PRUNE 安全阀恢复为 `PRUNE_MAX_PERCENT=50`
- 常驻容器实测：`05:54` 首轮只记快照，`05:56` 第二轮自动调 MoviePilot 识别；
  inbox 里的 `古玩局中局＆骗中骗.S1E1.mp4` 因 TMDB 无匹配，按设计进 pending 冷置、
  文件未被误搬。想验证成功分支，转存一个命名规范的新剧进 `/最近接收` 即可，
  之后 `docker logs -f mp-autoorganize` 能看到「识别 → 改名 → 触发 strm 刷新」全流程

**教父插件错放 156 集的全链路实测（2026-11-29）**

专门验证「插件直接落库、不经过 inbox」的场景，每一步都在 NAS / 115 / Emby 上实测：

| 环节 | 实测证据 |
|---|---|
| 现象 | `godfather_subscribe` 用正则把 156 集《瓢虫少女 第一季》判成电影，直接落到 `/影视库/电影/瓢虫少女 第一季 ... (2015)`；115 无重命名，strm-gen 按电影映射生成 156 个无元数据 Movie |
| 前置配置 | `systemconfig.Directories` 从 4 条加到 6 条（新增 2 条类型错配纠错）；`TV_RENAME_FORMAT` 带 `{tmdbid={{tmdbid}}}`；`restore_config.py --check` 全 ✓ |
| 巡检判定 | `guard` 只读巡检 9 个一级目录，只有「瓢虫少女」判 `fix`（目标库 `/影视库/电视剧` ≠ 源库 `/影视库/电影`），其余 8 个 `suspect`/`ok` 只报告不动；156 文件全量 preview 156/156 收敛到同一剧 |
| 真实整理 | `guard --yes` 真实 move（当时仍是单批提交）。nginx 600s 返回 504，但 MoviePilot 后端把文件全搬完。落盘复核：源目录残留 **0** 个视频，目标 `/影视库/电视剧/奇迹少女 (2015) {tmdbid=65334}/Season 01~06` 共 **156** 个，20s 后复采样增量 +0 |
| 504 自愈 | 针对本次暴露的问题改为 `apply_batch_size=10` 分批提交，并以「目标是否落盘」为唯一事实来源；误判的 pending/seen/guard 状态已清理，history 补记完成 |
| 生成 strm | strm-gen 1.1.11 生成 156 个干净 strm（`奇迹少女 (2015) - SxxEyy.strm`），**0** 个带 `{tmdbid=}` 或重复剧名；PRUNE 清掉 156 个旧失效 strm，电影库假电影条目 **0** |
| Emby | Series「奇迹少女」`Id=5171405` 带 `Tmdb:65334`，`tvshow.nfo` 自动写入 `<uniqueid type="tmdb">65334</uniqueid>`，156 个 Episode 入库，假电影清零。当时的图文元数据受环境限制，**已于 2026-11-29 落地**，见下 |

**这次暴露并修掉的两个真问题**：

1. **1.1.11**：剧集目录名带 `{tmdbid=}` 后，1.1.9 的年份剥离正则（锚定结尾）失效，
   strm 文件名重复且把 tmdbid 混进每一集——见主仓库 README 的 v1.1.11 发布说明。
2. **大合集 504**：见设计原则第 7 条。

备份：`/vol1/1000/docker/strm-gen/bak-fullchain-20261129102201`
（160 个电影 strm + manifest + 156 条错误 Movie 记录），可回滚。

**刮削图文：当时的环境限制（已由本轮方案①解决）**

实测 NAS 宿主机 `curl https://api.themoviedb.org/...` 返回 `000`（不通），
只有 MoviePilot 容器走 `PROXY_HOST=http://192.168.0.4:7890` 才能连到 TMDB。
而「电视剧/每日更新」库的 `LibraryOptions` 是 `MetadataSavers=['Nfo']`、
`MetadataFetchers=None`、`EnableInternetProviders=None` —— **纯 nfo 驱动、不联网刮削**。
所以当时 Emby 能靠 `{tmdbid=}` 认出 `Tmdb:65334`（身份前置），但 `tvshow.nfo`
的 `<plot/>` 为空、无 `<thumb>`，分集显示「第 N 集」，`FullRefresh` 10 轮也无变化。

**2026-11-29 更新：图文已真实落地**（主仓库 v1.1.12 / v1.1.13 发布说明、
`115-前置刮削与元数据同步实操验证报告.md`）：

1. 真实整理请求体带 `scrape=True`（`organizer.py` 的 `manual()`），MoviePilot 把
   `tvshow.nfo` / `poster.jpg` / `fanart.jpg` / 分集 `.nfo` `.jpg` 写回 115；
   4 条 u115 目录配置 `scraping=True` 已持久化到 `restore_config.py`。
2. 115 CDN 对这些刮削上传的小文件返回 `403 no cookie`（视频直链 206 不受影响），
   因此 strm-gen 1.1.12 改走 MoviePilot `POST /storage/download` + `X-API-KEY`
   取实体字节，同步进 Emby 容器并纳入 manifest/PRUNE；1.1.13 修了「元数据已就位后
   漏跑 Default 刷新导致 Series 建不出来」。
3. 实测 5 部剧有主海报、简介、TMDB/IMDB/TVDB ID 与真实集名；
   `PlaybackInfo` HTTP 200 + `SupportsDirectStream=True`，新剧直链 `206`。

环境限制本身没变（NAS 直连 TMDB 不通、Emby 库仍是纯 NFO 驱动），
但图文改由 MoviePilot 前置生成、strm-gen 搬进容器，不再需要 Emby 联网刮削。
运维注意：Emby 的 `Scan media library` 若卡在同一进度，先
`DELETE /ScheduledTasks/Running/{id}` 再做定向刷新，否则刷新请求会被吞。

**遗留（不影响链路）**：

1. Emby 的 `115/电影` 库里还留有 1 条同名旧条目（`Id=5167814`），路径指向
   `/media/115/电影/另一个妈妈 (2026)/...`，无 ProviderIds、无海报。它是更早以前的
   手工/旧库残留，不属于本链路管理的 `电影/每日更新` 库。要清可在 Emby 网页里删，或：
   `curl -X DELETE 'http://127.0.0.1:2345/Items/5167814?api_key=<KEY>'`
2. inbox 里有一个 `古玩局中局＆骗中骗.S1E1.mp4`（片名带 `＆`、TMDB 查不到），
   会自动进 pending 并按 1h / 6h / 24h / 7d 退避重试，不会被删也不会被搬错。
   处置办法见第六节。

**回退到半自动**：`config.json` 把 `apply` 改回 `false`，`docker restart mp-autoorganize`。
容器会继续扫描、继续识别，只是不动文件。
