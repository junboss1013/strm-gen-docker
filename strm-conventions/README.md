# 115 影视规范化方案（MoviePilot + strm-gen）

把 115 网盘里「能播但命名一塌糊涂」的影视，整理成 Emby 标准结构，并让 strm-gen 和 Emby 自动跟上。

```
/影视库/电视剧/剧名 (年份)/Season 01/剧名 - S01E01.mkv
```

实测覆盖的三种烂结构都能处理：

| 原结构 | 处理结果 |
|---|---|
| `Season 01/Release.Group.S01.1080p/xxx.S01E01.mkv` | 正常识别 |
| `Season 02/[ANi] 番剧 Season 2 - 178 [1080P].mp4/`（目录名带扩展名） | 正常识别 |
| `Season 01/【广告】剧名[全60集].../60 个文件 + 2 个广告 .MKV/.DOC` | 60 集入库，广告文件自动跳过 |

---

## 一、文件说明

| 文件 | 作用 |
|---|---|
| `config.example.json` | 配置模板（不含凭证），首次部署复制成 `config.json` |
| `config.json` | API 地址、账号、115 路径约定。**含明文密码，`chmod 600`，不入库** |
| `secrets.env` | `rebuild_strm.sh` 用的 webhook token / Emby key，**不入库** |
| `organize115.py` | 主工具：列剧、预览、整理 |
| `restore_config.py` | 把目录配置和命名模板写回 MoviePilot（重建后恢复用） |
| `rebuild_strm.sh` | 整理后的收尾：重建 strm + 可选清理僵尸 Series |

部署位置：`/vol1/1000/docker/moviepilot/strm-conventions/`

首次部署（两个本地文件都不进仓库，已被 `.gitignore` 忽略）：

```bash
cp config.example.json config.json && chmod 600 config.json   # 填 MoviePilot 账号密码
cat > secrets.env <<'EOF'
STRM_WEBHOOK_TOKEN=你的webhook令牌
EMBY_API_KEY=你的Emby密钥
EOF
chmod 600 secrets.env
```

`rebuild_strm.sh` 会优先读 `secrets.env`，也接受直接 `export` 这两个变量；
缺 `STRM_WEBHOOK_TOKEN` 会直接报错退出，缺 `EMBY_API_KEY` 则跳过僵尸清理。

---

## 二、一次性配置

```bash
cd /vol1/1000/docker/moviepilot/strm-conventions
chmod 600 config.json
python3 restore_config.py --check   # 先看现状
python3 restore_config.py --apply   # 写入
docker restart moviepilot-v3
```

`--apply` 会落两处持久化位置：

| 配置 | 落点 | 存活范围 |
|---|---|---|
| 目录配置「115电视剧」 | postgres 数据卷 `systemconfig.Directories` | 容器重建、重启都不丢；删库会丢 |
| `TV_RENAME_FORMAT` | `/vol1/1000/docker/moviepilot/config/app.env`（宿主 bind mount） | 容器重建不丢；换配置目录会丢 |

命名模板：

```
{{title}}{% if year %} ({{year}}){% endif %}/Season {{(season|string).zfill(2)}}/{{title}} - {{season_episode}}{{fileExt}}
```

> ⚠ 不要加 `{{episode_title}}`。TMDB 中文集名大量缺失，真实执行时会被填成「第 1 集」，
> 比不带标题更难看。单集标题交给 Emby 自己刮削显示。

---

## 三、日常用法

```bash
./organize115.py list                          # 看有哪些剧、各多少集
./organize115.py preview --show "在我们当中"     # 只读预览，确认识别对不对
./organize115.py apply   --show "在我们当中"     # 真实整理
./organize115.py apply   --all                 # 全部整理（会二次确认）
```

整理只做**网盘内 move**，115 服务端操作，秒级完成，不下载不占额外空间。

预览输出示例：

```
✓ 在我们当中 Among Us (2026)  →  10 成功 / 0 跳过
     /影视库/电视剧/在我们当中 (2026)/Season 01/在我们当中 - S01E01.mkv
```

---

## 四、整理之后必须跑收尾

**这一步不能省。** 整理改了路径，strm-gen 下一轮会认为旧文件全没了：

```
[PRUNE] /media/每日更新/电视剧 待删 68/88（77%）超过阈值 50%，本轮跳过
```

安全阀拦住的结果是**新旧两套并存**——8 集的剧变成 16 个文件。

```bash
./rebuild_strm.sh                 # 停同步 → 备份 /out → 清清单 → 起服务重建
./rebuild_strm.sh --purge-dead    # 顺带清理 Emby 里路径已失效的僵尸 Series
```

脚本会打印 `[OK] ... : NN strm` 和 `[DONE] 共 NN 个 strm`，拿这个数字和 115 上的集数对账。

---

## 五、踩过的坑

**1. 115 存储的根在 `/115` 这一层**
配置里写 `/影视库/电视剧` 是对的；写成 `/115/影视库/电视剧` 会得到空列表。

**2. 没有目录配置就整理不了**
报错 `未找到有效的媒体库目录`。必须先在「设定 → 目录」里有一条 115 的配置
（`restore_config.py` 就是干这个的）。

**3. 删除 115 目录必须带 fileid**
只传 path 调 `/storage/delete` 返回 `success: false`，带上 `fileid` 才能删掉。

**4. Emby 删条目会连目录一起删**
`DELETE /emby/Items/{id}` 之后，磁盘上对应的目录也没了。删之前确认路径下真的没有要留的东西。

**5. 整理前先停 strm-gen**
不停的话，整理过程中 strm-gen 可能刚好在跑同步，读到半新半旧的目录树，
生成一批指向中间状态的 strm，后面还要多清一轮。

**6. `PRUNE_MAX_PERCENT` 是双刃剑**
默认 50%。日常它拦住误删是对的；但成批整理时它会把整轮跳过。
`rebuild_strm.sh` 用的是「清空清单」而不是「放宽阈值」来绕过——
清空后没有「上一轮记录」，就不存在「批量删除」，比重建阈值安全。

---

## 六、全自动（已上线）

早期结论是「不建议开全自动」，那针对的是**直接开 MoviePilot 目录监控 + 事后跑
`rebuild_strm.sh`** 这套老方案：改了媒体库路径会撞 PRUNE 安全阀、两个系统时序对不齐、
识别错了还会把文件搬到找不回来的地方。

现在换了一套做法，**增量全自动已上线**，见
[`../mp-autoorganize/README.md`](../mp-autoorganize/README.md)：

| 老方案的风险 | 现在的处理 |
|---|---|
| 改媒体库路径 → 撞 `PRUNE_MAX_PERCENT=50`、新旧 strm 并存 | 只盯 inbox（`/最近接收`、`/转存`），搬出去只产生「新增」，不判「删除」 |
| 识别错就移错位置，115 move 不留副本 | 识别结果必须收敛到同一部片子；分裂直接拒绝进 pending，文件留原地 |
| 转存到一半就被整理 | 两跳确认：大小/时间不变且静置 180s 才动手 |
| 时序对不齐、`rebuild_strm.sh` 要人工收尾 | 整理完自动 POST strm-gen `/refresh`，随后自动触发 Emby 扫库刮削 |
| 批量占比大就撞安全阀 | 每轮最多处理 3 个条目，且只增不删 |
| `Subs/` 字幕被当成独立电影 | 按「视频 + 同名字幕」文件列表提交，不递归收字幕目录 |

识别失败不会删文件、不会硬猜名字，按 1h / 6h / 24h / 7d 退避重试。

**分工**：`mp-autoorganize/` 负责「新转存进来的东西」的增量自动化；
`strm-conventions/` 这套工具保留给**存量治理**（一次性整理已有的烂命名剧、
重建 strm、恢复目录配置与模板）。存量治理仍建议一部一部来，因为动的是媒体库，
会触发 PRUNE。
