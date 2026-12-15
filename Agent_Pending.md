# Agent_Pending — 对 Agent.md 的补充与修订

按 Agent.md 的要求，把实现期间发现、推翻或补全原规划的内容记录在这里；未修改 Agent.md 原文。

## 对原规划的关键修正

1. **专辑详情接口路径不是 `/api/album/<cid>/data`**。实测该地址及 `/api/album/<cid>` 返回 404；实际可用的是 `GET /api/album/<cid>/detail`，返回 `data.songs`（按官方曲目顺序）。`GET /api/song/<cid>` 仍如原文所述，但 `/api/album/<cid>/data` 的示例不可作为实现依据。
2. **不需要也不应该枚举 cid**。全量目录可从 `GET /api/albums`（306 张专辑的 cid/name/artistes/coverUrl）和 `GET /api/songs`（944 首歌的 cid/name/albumCid/artists）取得，再按 albumCid 请求专辑详情。2026-12-15 实测：专辑 cid 全是 4 位纯数字字符串，歌曲 cid 全是 6 位纯数字字符串，**存在前导零**（如歌曲 `048754`、专辑 `0227`），必须始终作为字符串保存/比较，不能 `int()` 往返，也不能根据数字范围猜测或遍历 cid；应以官网返回为准。
3. **`sourceUrl` 带轮换签名，不能写入索引长期缓存**。签名参数会变化；每次下载尝试都重新请求 `/api/song/<调选歌曲 cid>` 获取最新 `sourceUrl`。索引只缓存专辑/曲目静态元数据（名称、艺人、简介、belong、封面 URL）。
4. **`/api/songs` 顺序不是专辑官方曲序**。官方顺序取自 `/api/album/<cid>/detail` 的 `songs`；文件名两位数前缀和单集内顺序以详情为准。详情失败时回退到 `/api/songs` 的相对顺序并发出警告；专辑详情里没有的歌曲按 `/api/songs` 的 albumCid 归入对应专辑，`albumCid` 找不到专辑的孤儿歌曲归入合成的“未归类专辑”（cid 使用原 `albumCid`，缺失时用 `unassigned-<歌曲cid>`）。同专辑同名曲必须保留序号区分（如专辑 4508 的两首“意难平”）。
5. **艺人字段不统一**：`/api/albums` 用 `artistes`，`/api/songs` 曲目用 `artists`，专辑详情内曲目用 `artistes`，`/api/song/<cid>` 用 `artists`；专辑详情没有直接的专辑艺人字段。实现以 `/api/albums` 的 `artistes` 为专辑艺人并回退到详情的 `artistes`/`artists`，曲目艺人以详情的 `artistes`/`artists` 优先、缺失时回退 `/api/songs` 的 `artists`，统一规范化成 `Song.artists` / `Album.artists`，并去重空值。专辑名称可能带首尾空格（`/api/albums` 与详情可能有差异），索引内 `strip()`；显示和目录命名用规范化后的名称。
6. **TUI 没有使用 Textual/Rich**。界面用 `prompt-toolkit` + 自绘 `FormattedTextControl` 布局（`wcwidth` 计算中文宽度），`requirements.txt` 声明 `requests`、`prompt-toolkit`、`wcwidth`、`mutagen`。这是对原“TUI 选择/保存目录”需求的实现选型补充，不改变需求。
7. **索引适合单个 JSON 快照**（`data/index.json`，schema_version 1；`data/settings.json` 保存下载目录与 TUI 主题）。写入先写同目录临时文件、fsync 后 `os.replace` 原子替换，不提供跨进程文件锁。原“简单数据库/索引”无需 SQLite；`update` 只由用户显式运行命令或在 TUI 按 `u` 触发，没有自动更新定时器、没有启动时联网更新。设置目录 `download_dir` 校验/规范化后持久化，`--out` 为本次覆盖；`theme` 保存主题 ID，`--theme` 为本次覆盖。
8. **只拉 WAV 原档，不转换格式**，未调用 FFmpeg 9.0.1 或 FLAC 1.5.0；已确认安装路径但不在脚本里硬编码。转换格式仍留作后续方向。原规划里“简单的元数据编辑”曾一度被误列为未实现：补做的自动标签只在新 WAV 下载完成时写入 ID3 文本标签和备注，不改音频编码、不嵌入封面、不编辑已有 WAV；自动重命名、专辑批量下载、手动目录/筛选/断点续传/取消均已实现。

## 实测数据与接口细节（2026-12-15，Asia/Shanghai）

- 官网：`https://monster-siren.hypergryph.com/`；API 前缀 `/api`。自定义 User-Agent 可用；JSON 统一 `{"code":0,"msg":"","data":...}`；`/api/songs` 的列表在 `data.list`，`/api/albums` 在 `data`（数组），详情在 `data`。
- 全量：306 专辑、944 首歌，专辑详情全部成功、无重复 cid；`belong` 均为 `arknights`。`data/index.json` 的 updated_at 为 `2026-12-15T20:22:02+08:00` 的快照。`/api/albums` 是新品在前，脚本保留此服务顺序，不做额外排序。
- 实例：专辑 `午夜钟敲十三下` cid `7754`；歌曲 `697679` 与 `232214`（后者为 `午夜钟敲十三下 (Instrumental)`），`/api/song/7754` 是无效请求（把专辑 cid 当歌曲 cid）。
- 实例：专辑 `大地之盐` cid `0227`，两首同名歌曲 `697672`（大地之盐，58,547,290 字节）与 `514590`（大地之盐 (Instrumental)，同大小）；脚本命名为 `01 - 大地之盐.wav` / `02 - 大地之盐 (Instrumental).wav`。
- 真实冒烟下载了 `697672`：完成耗时约 4.1 秒、58,547,290 字节，`ffprobe` 确认 `format_name=wav`、`duration=201.951208`、`bit_rate=2319264`；下载后临时文件已清理。全量索引构建约 2.2 秒，默认开 4 线程更新。
- 自动标签真实联网冒烟：通过当前 `plan_downloads` / `download_one` 重新下载 `Falling Down into Dreamland`（歌曲 cid `514597`，专辑 `星星不愿入睡OST` cid `0226`）到临时目录，最终文件 36,865,546 字节；mutagen 读回 ID3v2.3、`TIT2` 歌名、`TALB` 专辑、`TPE1`/`TPE2` 为塞壬唱片-MSR、`TRCK=1/6`，`COMM` 的 lang=zho/desc 为空，备注为 belong arknights / Song CID 514597 / Album CID 0226 / Metadata Version 1 / Powered by MSR-Audio-Collector v0.1.0。`ffprobe` 读出全部文本标签，音频 `pcm_s24le`、48000 Hz、2 声道、128.000 秒。与升级前保留的未标记官方 WAV 对比，RIFF `data` 块 SHA-256 两者均为 `d5d880bd225ce1d877cc93368fc30e62aec9daa04060aee967491cbaa049e8fd`；旧文件仍无标签未被修改，临时成品已自动清理。
- `/api/song/<cid>.data.sourceUrl` 指向 `res01.hycdn.cn/... .wav`，带轮换签名，支持 `Range`（示例 `232214` 大小 70,109,746 字节）。

## 实现/测试补充

- 核心脚本仅一个文件 `msr.py`；下载状态机在 `download_one` / `DownloadManager`，校验 Content-Range 起始、200 回退全量、416 丢弃可疑 part 重试、429/5xx 等可重试状态带退避并刷新签名；完整字节数 + RIFF/WAVE 头通过后，在 `.part` 写入 mutagen 标签，再原子替换成最终 `.wav`。已有有效 WAV 跳过（包括无标签旧文件）；已有无效 WAV 不覆盖。网络取消/失败保留 `.part`，下次同路径自动续传；标签写入失败不发布未标记 WAV，并清理 `.part`。
- 标签由延迟导入的 `mutagen.wave.WAVE` 写入 ID3v2.3：`TIT2` 歌名、`TALB` 专辑名、`TPE1` 曲目艺人（空则回退专辑艺人）、`TPE2` 专辑艺人（非空时）、`TRCK` 当前序号/总数（有值时）。字符串统一以 `/` 连接多位艺人，中文编码为 UTF-16（encoding=1）。唯一一条 `COMM`（lang=`zho`、desc 为空）由 `build_metadata_comment(task)` 生成：`belong: <归属>`（空则省略）、`Song CID`、`Album CID`、`Metadata Version: <METADATA_VERSION=1>`、`Powered by MSR-Audio-Collector v<APP_VERSION>`；不写 TXXX、音频源 URL、封面或歌词。`DownloadTask` 新增 `song_artists`、`album_artists`、`belong`、`track_total` 并由 `plan_downloads` 从索引/专辑顺序填充。
- `write_wav_metadata(path, task)` 校验必需 CID/标题，失败抛 `AudioMetadataError`；下载任务在发布前捕获并标记 failed，不重试。`mutagen` 读回验证 ID3v2.3、中英文字段、备注内容、data chunk 字节不变。新下载结束后的 `done_bytes`/`total_bytes` 和跳过时一致，均按最终磁盘文件大小（含 ID3 chunk）计，测试已同步。
- 保存路径默认 `downloads\<清洗后的专辑名>\<序号> - <清洗后的歌名>.wav`；同名专辑目录冲突时加 ` [cid]`；清洗 Windows 非法字符、控制字符、首尾点/空格、Windows 保留名、长度限制；所有 cid 仍按字符串。
- TUI：启动不联网；`u` 手动更新（失败保留旧索引，取消保留旧索引）；`d` 改并记住目录；`/` 筛选；空格按焦点选整张专辑或单曲；`a/c/Enter` 等见 README；`Ctrl+C` 在下载中仅请求取消、空闲退出；失败原因保留在结果页。主题为 blue（默认）/red/pink/orange/white/green 六套配色，按 `t` 循环立即生效并保存到 settings，`--theme` 可按英文 ID 或中文颜色名覆盖启动主题；用 `DynamicStyle` 实现即时切换，`Style` 按规范化主题 ID 缓存。
- TUI 顶栏只保留 `▸ MSR Audio Collector`、索引统计和第二行索引更新时间/手动更新提示，不再显示“塞壬唱片音频采集”和“仅下载 WAV 原档”文案（下载界面仍带“下载”后缀）；底栏第二行加入 `i 信息`，72 列下两行帮助完整显示。按 `i`/`I` 打开 `info` 模态：左侧为 sub-zero 风格的 5 行 ASCII 字标（内容为品牌缩写 `MSR`，不是示例图中的 `MAC`；最大 34 显示列），右侧与其垂直搭配 `Monster Siren Records` / `Audio Collector` 两行文本，版本位于第三行并采用 `modal.badge` 徽标（`accent` 主题主色填充文本背景、`on_accent` 反色粗体文字，应用蓝/红/粉/橙/白/绿六套主题）；下方居中显示 `INFO_TAGLINE="把属于塞壬唱片的音律，更便捷的存入你的本地曲库。"`、作者 `Karinnn` 和 `INFO_DISCLAIMER`：免责声明“本工具是非官方粉丝作品，”/ `modal.dim` 独立行“仅供学习用途，请在24小时内删除，” / 与 HyperGryph、上海鹰角网络科技有限公司无关 / 音乐版权归上海鹰角网络科技有限公司和艺术家们所有。`INFO_DISCLAIMER` 允许 `(label, text)` 或单独的字符串行，`_render_info_overlay` 负责布局；增加一行后 72×20 仍完整显示。`Esc`/`Enter`/`i`/`q` 关闭且不退出应用，信息态忽略列表导航。`INFO_ART`、`INFO_WORDMARK`、`INFO_TAGLINE`、`INFO_AUTHOR`、`INFO_DISCLAIMER` 为文案常量。
- 测试 `tests/test_msr.py` 共 45 项全通过（`python -X utf8 -m unittest discover -s tests -v`）：本地 HTTP 模拟服务器，使用真实可解析 PCM WAV 夹具校验新写入标签后的音频负载不变，以及标签注解、跳过不改写、失败不发布、计划字段回传；同时覆盖 fresh/skip/resume/416/503 刷新签名/HTML 假响应/截断续传/取消/并发管理/索引回退/真实 prompt_toolkit 无头按键与渲染尺寸，六套主题样式解析（含 `modal.badge` 为对应主题 `accent` 背景 + `on_accent` 文字且加粗）、切换持久化、保存失败降级和无头运行中主题即时生效，旧顶栏文案移除、`i` 信息弹窗内容/ASCII 尺寸/右侧两行英文名与徽标同排/最小尺寸完整显示/关闭按键/无头交互，以及源码与非冻结/冻结模式根目录解析。注意 requests `iter_content(262144)` 在服务端提前断流时可能整块抛 IncompleteRead；已收到的完整块会保留，测试用小 chunk_size 验证；若一块也没完整收到则 part 为 0 字节，下次从头下载，属于可接受的续传边界。
- Windows 构建：`build.ps1` 使用 `requirements-build.txt` 固定的 PyInstaller 6.20.0，先运行测试，再以 `--onefile --console` 打包 `msr.py`。`_application_root()` 在 `sys.frozen` 为真时返回 `sys.executable` 所在目录，因此便携 exe 的 `data/index.json`、`data/settings.json` 与 `downloads` 均在 exe 同级，不读写 PyInstaller 临时解包目录 `_MEI*`；PyInstaller 仍负责把延迟导入的 prompt_toolkit、mutagen 等收集进 exe。构建脚本不递归删除 `dist/data`（保留已有设置/下载），会刷新 exe、默认索引、README、LICENSE 及仅含这些发布文件的版本化 zip。当前只交付 Windows x64 构建；源代码使用跨平台库且未发现平台专属 API，但 Linux/macOS 未经实际测试，不应当作已支持平台。
- 构建元数据与启动排障：`build.ps1` 每次由 `APP_VERSION` 生成 PyInstaller `VSVersionInfo`，写入 `CompanyName=Karinnn`、`ProductName=MSR Audio Collector`、`FileDescription`、`FileVersion=0.1.0.0`、`OriginalFilename`、版权与粉丝声明，再以 `--version-file` 打包并在烟测阶段读回校验 `CompanyName` 与 `FileVersion`。这只是版本资源，不是可信发布者签名；检查当前用户与本地机器的 `My` 证书库未发现带私钥的代码签名证书，PATH 也没有 `signtool.exe`，`Get-AuthenticodeSignature` 为 `NotSigned`。SmartScreen 仍可能提示未知发布者，消除它需要外部可信 Authenticode 证书，不能靠脚本或自签名伪造。一次把构建好的 exe 交叉复制到 `D:\Project\MSR\dist` 后启动失败，stderr 为 `[PYI-…:ERROR] Could not create temporary directory!`；同一文件复制到普通临时目录或从仓库 `D:\Project\MSR-Audio-Collector\dist` 启动则正常，排查为该目标目录带受限 ACL、影响 onefile 的临时目录创建，非 PE 内容损坏。已删除不再可用的原工作区 `dist` 副本，保留仓库 `dist` 为唯一发布产物，并用临时安装到 ignored `build/smoke_deps` 的 `pywinpty` 以 118×34 真实伪终端启动仓库 exe，确认能渲染 TUI（`i 信息`、`已选 0 首`）、按 `i` 打开含 `Karinnn`/`非官方粉丝作品`的信息页、Esc 后 `q` 正常以退出码 0 结束。最终版本还通过 zip CRC 检查，解压到普通临时目录后校验 exe SHA-256 与 dist 一致，并从解压副本运行 `--help`（退出码 0）和上述真实 TUI 烟测。README 已补充版本资源/签名限制与 onefile 的 `%TEMP%` 启动排障说明。

## 建议后续维护

- 官网 Next.js 前端接口可能变更；先以浏览器 Network 或前端 chunk 校验路径，再更新 `MsrClient` / `build_index` / README 和测试。
- 若后续加入格式转换，再新增可配置 FFmpeg/FLAC 路径与验证步骤；当前不要为未使用工具增加依赖或失败路径。
- 若数据量继续变大，可再评估 SQLite；当前 306/944 的 JSON 索引足够轻量，原子写与读取校验已经覆盖。
