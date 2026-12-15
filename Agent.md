# MSR Audio Collector — Agent / 开发者说明

> 面向维护者与 AI Agent 的项目说明。本文档合并了原 `Agent.md` 的目标规划与 `Agent_Pending.md` 的实现修订，是单一事实来源；不再维护单独的 `Agent_Pending.md`。用户安装、按键和发布版使用说明见 `README.md`，功能或接口变化时请在同一提交中同步文档与测试。

## 1. 项目定位

非官方、粉丝制作的塞壬唱片（Monster Siren Records）音频收集工具：从 `https://monster-siren.hypergryph.com/` 拉取专辑与歌曲目录，在终端 TUI 中浏览、筛选、勾选专辑或单曲，再把官网 **WAV 原档**下载到本地。

- 核心链路：`专辑名/歌曲名 → 专辑 cid → 歌曲 cid → sourceUrl → 下载与校验 → 写入标签并原子发布`。
- 当前只下载 WAV 原档，不转码、不调用 FFmpeg 或 FLAC，也不硬编码本机工具路径；格式转换保留为后续方向。
- 只在新 WAV 下载完成后自动写入标签；不修改已有音频、不嵌入封面、不改编码。重新给旧文件补标签属于未来可选项。

## 2. 技术栈与目录

| 范畴 | 选型 |
| --- | --- |
| 语言/运行时 | Python 3.14（开发环境 3.14.3 Native，Windows x64） |
| TUI | `prompt-toolkit` 的 `Application`、`FormattedTextControl` 自绘布局，`wcwidth` 计算中文显示宽度；未使用 Textual/Rich |
| 网络 | `requests`；本地元数据索引，无数据库服务 |
| 音频标签 | 延迟导入 `mutagen.wave.WAVE`，写 WAV 内的 ID3v2.3 |
| 测试 | 标准库 `unittest`，全离线 |
| 发布 | Windows PowerShell + `requirements-build.txt` 固定 PyInstaller 6.20.0，`build.ps1` 生成 onedir 便携版和 zip |

仓库应只需保留源码、测试、默认索引、依赖清单、构建脚本和正式文档：

- `msr.py`：核心脚本，包含 CLI、API 客户端、索引构建、下载管理与标签写入、prompt-toolkit TUI。
- `tests/test_msr.py`：离线测试，当前 **55 项**。
- `data/index.json`：随仓库提供的真实索引快照（2026-12-15：306 张专辑 / 944 首歌曲，schema_version 1）。
- `requirements.txt`：`requests`、`prompt-toolkit`、`wcwidth`、`mutagen`。
- `requirements-build.txt`：固定 PyInstaller；`build.ps1`：测试、打包、烟测与压缩。
- `README.md`：面向用户；`Agent.md`：本开发说明；`LICENSE`；`.gitignore`。

生成物与本机状态不入库：`build/`、`dist/`、`__pycache__/`、`*.pyc`、`downloads/`、`data/settings.json`、索引原子写临时文件 `data/.*.tmp.*`、下载断点 `*.part`、日志、测试/覆盖率缓存、IDE/OS 临时文件。`.gitignore` 负责覆盖这些内容；不要提交本机音频或工具目录。

## 3. 官网 API（2026-12-15 实测）

官网：`https://monster-siren.hypergryph.com/`，API 前缀 `/api`。自定义 User-Agent 可用；JSON 统一为 `{"code":0,"msg":"","data":...}`。

| 用途 | 请求 | 说明 |
| --- | --- | --- |
| 全部专辑 | `GET /api/albums` | `data` 为数组，含 `cid/name/artistes/coverUrl` 等；服务顺序为新品在前，索引保留该顺序 |
| 全部歌曲 | `GET /api/songs` | 列表在 `data.list`，含 `cid/name/albumCid/artists`；顺序不是专辑官方曲序 |
| 单曲最新信息 | `GET /api/song/<歌曲 cid>` | `data.sourceUrl` 是当前 WAV 地址，`artists` 为艺人列表 |
| 专辑详情 | `GET /api/album/<专辑 cid>/detail` | `data.songs` 为官方曲目顺序，另有 `intro/artistes/artists` 等 |

必须遵守的接口事实：

1. **专辑详情路径是 `/detail`**。早期规划写的 `/api/album/<cid>/data` 实测 404，不能作为实现依据。
2. **不枚举、不猜测 cid**。全量目录直接取 `/api/albums` 与 `/api/songs`。cid 全是数字字符串：专辑 4 位、歌曲 6 位，且存在前导零（如歌曲 `048754`、专辑 `0227`）；必须始终按字符串保存、比较和拼 URL，不能 `int()` 往返，也不能按范围遍历。
3. **`sourceUrl` 带轮换签名，禁止长期缓存**。每次下载尝试都重新请求 `/api/song/<歌曲 cid>` 获取最新地址；索引只存静态元数据。源地址位于 `res01.hycdn.cn/.../*.wav`，支持 `Range`，示例：`232214` 约 70 MB，`697672` 为 58,547,290 字节。
4. **以专辑详情定顺序**。曲序、文件名的两位数序号和 `TRCK` 取 `/api/album/<cid>/detail` 的 `songs`。详情失败则回退 `/api/songs` 的相对顺序并警告；详情里缺失但列表有 `albumCid` 的歌曲归回原专辑；无法匹配专辑的孤儿歌曲进入合成“未归类专辑”（cid 保留原 `albumCid`，缺失用 `unassigned-<歌曲 cid>`）。同专辑同名曲用序号保留（如专辑 `4508` 的两首“意难平”）。
5. **艺人字段名不统一**：`/api/albums` 与详情优先用 `artistes`，`/api/songs` 与 `/api/song/<cid>` 用 `artists`；详情缺专辑艺人时回退。实现统一为 `Album.artists` / `Song.artists`，去重空值；多位艺人用 `/` 连接。专辑名可能带首尾空格，索引与命名前 `strip()`，专辑艺人回退曲目艺人。

实测快照：`/api/albums` 306 张、`/api/songs` 944 首，全部专辑详情成功且 cid 无重复；当时 `belong` 均为 `arknights`。示例：专辑“午夜钟敲十三下”cid `7754`，单曲 `697679`、`232214`；注意 `/api/song/7754` 无效（把专辑 cid 当成歌曲 cid）。专辑“大地之盐”cid `0227`，两首 58,547,290 字节的 WAV 命名为 `01 - 大地之盐.wav`、`02 - 大地之盐 (Instrumental).wav`。

## 4. 索引、设置与下载

### 索引与设置

- `data/index.json` 是单个 JSON 快照（schema_version 1），足够容纳当前规模，无需 SQLite。写入先写同目录临时文件、fsync、再 `os.replace`，避免半截索引；不提供跨进程文件锁。读取会校验结构。
- `data/settings.json` 保存 `download_dir` 与 `theme`；目录校验/规范化后持久化。`--out` 只覆盖本次下载目录，`--theme` 覆盖本次主题并实际启动对应外观。
- 只在用户运行 `update` 或 TUI 按 `u` 时手动更新（后台线程约 4 并发）；启动、浏览、下载不自动联网更新索引。更新失败或取消保留旧索引。

### 下载、续传与命名

- 核心为单文件 `msr.py`；任务编排在 `plan_downloads` / `download_one` / `DownloadManager`。
- 默认保存到 `downloads\<清洗后的专辑名>\<两位数序号> - <清洗后的歌名>.wav`；同名专辑目录冲突加 ` [cid]`。清洗 Windows 非法字符、控制字符、首尾点/空格、保留设备名并限制长度。cid 永远按字符串。
- 先写 `<文件名>.wav.part`。续传使用 HTTP `Range`，校验 Content-Range 起点；服务端忽略 Range 返回 200 时回退全量；416 或分段无效时丢弃可疑 `.part` 重下；429/5xx 等临时失败退避并刷新 `sourceUrl`。HTML 假响应、截断或字节不足不可发布为 WAV。取消或网络失败保留 `.part` 供下次同路径续传；异常巨大的 part 会按分段规则重置。`requests.iter_content(262144)` 遇到服务端提前断流可能整块抛 IncompleteRead：已收完的旧块保留，若一块也未完整收到则 part 可能为 0 字节并从头下载，属可接受边界。
- 完整字节数通过且 `RIFF/WAVE` 头有效后，先在 `.part` 写标签，再原子改名为最终 `.wav`。已有有效 WAV 直接跳过（包括没有标签的旧原档）；已有损坏 WAV 不覆盖。
- 取消由用户请求触发；默认并发数由 CLI `--jobs` 控制（默认 2），并发调度不改变每任务状态机。

### 自动元数据标签

`DownloadTask` 带有标题、专辑、艺人、cid、`belong`、曲序等计划字段；写入入口为 `write_wav_metadata(path, task)`，缺少必要 CID/标题时抛 `AudioMetadataError`。

- 通过 `mutagen.wave.WAVE` 写入 **ID3v2.3**；中文用 UTF-16（encoding=1）。`TIT2` 歌名，`TALB` 专辑名，`TPE1` 曲目艺人（为空回退专辑艺人），`TPE2` 专辑艺人（非空才写），`TRCK` 为当前序号/总数（有值时）。多位艺人以 `/` 连接。
- 唯一一条 `COMM`，lang=`zho`、desc 为空，由 `build_metadata_comment(task)` 生成；每项一行：`belong: <归属>`（归属为空则省略）、`Song CID <歌曲 cid>`、`Album CID <专辑 cid>`、`Metadata Version: <METADATA_VERSION=1>`、`Powered by MSR-Audio-Collector v<APP_VERSION>`。不写 TXXX、音频源 URL、封面或歌词。
- 只在发布最终 WAV 前处理新下载；失败则任务 failed、不重试、不发布未标记 WAV，并清理 `.part`。标签只增加元数据块，不改动原音频采样数据。完成/跳过任务的 `done_bytes` 按最终磁盘文件大小（含 ID3 chunk）计。

真实联网冒烟：歌曲 `514597`（`Falling Down into Dreamland`，专辑“星星不愿入睡OST”cid `0226`）下载到临时目录后为 36,865,546 字节；读回 ID3v2.3：`TIT2`、`TALB`、`TPE1/TPE2=塞壬唱片-MSR`、`TRCK=1/6` 和上述备注；`ffprobe` 识别为 `pcm_s24le`、48000 Hz、双声道、128.000 秒。升级前未标记原档与新品去除 ID3 后的 RIFF `data` 块 SHA-256 都是 `d5d880bd225ce1d877cc93368fc30e62aec9daa04060aee967491cbaa049e8fd`；原档未被改写，临时成品已清理。另一个冒烟下载 `697672`（58,547,290 字节）经 `ffprobe` 为 WAV、时长 201.951 s、约 2.32 Mbps，临时文件亦已清理。

## 5. TUI 约定

- 启动不联网，只读本地索引与设置。`u` 手动更新索引，`d` 设置并记住下载目录，`/` 筛选；`Space` 按焦点勾选整张专辑或单曲；批量操作、确认、结果/错误页等完整键位以 `README.md` 为准。`Ctrl+C` 下载中仅请求取消、空闲时退出；失败任务的原因保留在结果页。
- 顶栏只保留“`▸ MSR Audio Collector` + 索引统计”以及第二行“索引更新时间 / 手动更新提示”；不再显示“塞壬唱片音频采集”“仅下载 WAV 原档”。下载界面可保留“下载”后缀。底栏有 `i 信息`，72 列宽可完整显示两行帮助。
- 六套主题：`blue`（默认）、`red`、`pink`、`orange`、`white`、`green`。TUI `t` 循环切换、立即生效并保存到 settings；`--theme` 接受英文 ID 或中文颜色名，本次覆盖设置。`DynamicStyle` 实现即时切换，`Style` 按规范化主题 ID 缓存。成功/警告/失败/已选状态色保持固定以便识别。
- 按 `i`/`I` 打开 **信息模态**：左侧是 sub-zero 风格 5 行 ASCII 字标（品牌缩写 **MSR**，不是示例图的 `MAC`，最大 34 显示列）；右侧两行 `Monster Siren Records` / `Audio Collector`，第三行版本使用 `modal.badge`（当前主题 `accent` 底色 + `on_accent` 反色粗体）。下方居中为 `INFO_TAGLINE`：“把属于塞壬唱片的音律，更便捷的存入你的本地曲库。”、作者 `Karinnn`，以及 `INFO_DISCLAIMER`：“本工具是非官方粉丝作品，”“仅供学习用途，请在24小时内删除，”“与 HyperGryph、上海鹰角网络科技有限公司无关”“音乐版权归上海鹰角网络科技有限公司和艺术家们所有。”`INFO_ART`、`INFO_WORDMARK`、`INFO_TAGLINE`、`INFO_AUTHOR`、`INFO_DISCLAIMER` 为常量。`Esc`/`Enter`/`i`/`q` 只关闭信息页，不退出程序；信息态忽略列表导航，72×20 最小支持尺寸应完整显示。
- **启动画**（进入 prompt-toolkit 前的 ANSI 备用屏）：直接复用信息模态的 `INFO_ART`，不存在另一套 `STARTUP_ART`。宽屏用长副标题 `STARTUP_TAGLINE = "MONSTER SIREN RECORDS  /  AUDIO COLLECTOR"`；36 列起用紧凑 `STARTUP_COMPACT_TAGLINE = "MSR AUDIO COLLECTOR"`；再小则回退应用名和版本，确保不溢出。版本字样式为 dim。`_paint_startup_splash(theme)` 以当前主题 `bg` 的真实 24-bit ANSI 背景（`48;2;r;g;b`）铺满屏幕，字标用 `accent`，副标题用 `accent_light` 粗体，六个主题都要与对应 TUI 根样式背景一致。进入备用屏并隐藏光标、清屏绘制；至少展示 `STARTUP_SPLASH_SECONDS = 0.8` 秒（含绘制后的初始化时间），再恢复屏幕/光标并启动 TUI。初始化和退出失败路径必须清理/恢复。

## 6. 测试、构建与发布

### 测试

```powershell
python -X utf8 -m unittest discover -s tests -v
```

当前 **55 项全通过**，不访问外网：本地 `ThreadingHTTPServer` 提供真实可解析的 PCM WAV、Range、截断续传、416、503 后刷新签名、HTML 假响应、完成/失败/取消与并发；校验写入标签后音频负载字节不变、标签注解、旧无标签文件跳过不改写、写标签失败不发布、计划字段回传与 `done_bytes`。索引覆盖回退、详情失败、孤儿、重复曲名、原子写和损坏读取；另有真实 prompt-toolkit 无头按键与渲染尺寸测试（内容完整性、六套主题样式解析、`modal.badge` 配色加粗、切换持久化、保存失败降级、运行中主题即时生效）、信息模态内容/尺寸/关闭/无头交互、旧顶栏文案移除、源码与非冻结/冻结根目录解析。启动画约 10 项：复用 `INFO_ART`、无 `STARTUP_ART`、宽/窄/极小终端布局、版本参数、按住时间、主题真彩色、六主题背景与 TUI 根样式一致、备用屏交接顺序与失败恢复。

### 构建

- `build.ps1` 先在 Windows PowerShell/PowerShell 7 运行离线测试，再用 `--onedir --console` 将 `msr.py` 打为便携目录。运行时依赖不含 FFmpeg、libFLAC 或编译工具链；PyInstaller 只是构建依赖。
- `_application_root()`：在 `sys.frozen` 为真时指向 `sys.executable` 所在目录，所以便携版读取/写入 exe 同级的 `data/index.json`、`data/settings.json`、`downloads/`，不写 `_MEI*` 临时目录。`build.ps1` 不递归删除已有的 `dist/data` 或 `dist/downloads`，保留用户设置和下载；默认索引、README、LICENSE 会刷新。
- 只交付 onedir：旧 `--onefile` 启动前要自解压约 1.3–1.7 秒，启动画也来不及及时出现；onedir 直接复用 `_internal/`。移动发行版必须连同 `_internal/` 与 `data/`。本机实测：源码 PTY 从进程到启动画约 0.26 秒、进入 TUI 约 1.08 秒；最终打包版热启动画约 0.33–0.35 秒、TUI 约 1.15–1.17 秒；zip 解压副本约 0.42–0.43 秒、TUI 约 1.25–1.26 秒。全新目录首次冷启动可能因系统扫描变慢。
- 构建时由 `APP_VERSION` 生成 PyInstaller `VSVersionInfo`：`CompanyName=Karinnn`、`ProductName=MSR Audio Collector`、`FileDescription`、`FileVersion=0.1.0.0`、`OriginalFilename`、版权/粉丝声明；烟测回读 `CompanyName` 与 `FileVersion`。这只是版本资源，不是可信发布者签名；没有可信 Authenticode 证书，`Get-AuthenticodeSignature` 为 `NotSigned`，SmartScreen 未知发布者提示不能靠脚本消除，也不要伪造成已签名。
- `build.ps1` 最终 `dist/` 含 exe、`_internal/`、`data/index.json`、README、LICENSE 与版本化 zip；zip 不包含 settings 或 downloads。发布验证：全测通过、exe 版本资源正确、zip CRC、解压副本 exe SHA-256 与 dist 一致，并在解压副本实际跑 `--help`、`list` 及 118×34 真实 ConPTY 的启动画→TUI→`i`→`q` 正常退出且无残留进程。测试虚拟环境/烟测脚本可放 ignored `build/`。

### 平台与排障

- 当前只构建和实测 Windows x64。源码只用了跨平台库且未发现 Windows 专属 API，但 Linux/macOS 未实际运行测试，不能标为已支持；Windows exe 也不能直接在 Linux 运行。
- 便携版若一闪而过，先在同目录终端执行 `.\MSR-Audio-Collector.exe --help`；只复制 exe 缺 `_internal/` 会无法启动。不要递归删除用户的 `dist/data` 或 `dist/downloads`。旧 onefile 曾因本机目录 ACL 在 `%TEMP%` 解包失败；onedir 不走这段解包逻辑，此前不完整副本已清理，仓库构建产物的 `dist/` 是唯一发布目录且不入库。

## 7. 维护约定

- 官网接口可能变化：先核对浏览器 Network 或前端 chunk，再更新 `MsrClient` / `build_index` / README / 测试与本文档。不要重新引入 cid 枚举或缓存签名 URL。
- 加入格式转换时再引入可配置 FFmpeg/FLAC 路径、可用性校验及测试；未用工具不增加依赖或失败路径。
- 下载与索引的边界测试用本地服务器，不提交或下载整曲到仓库。若规模明显增长再评估 SQLite；现在 JSON 原子快照足够。
- 提交前 `git diff --check`、全量测试；若改动构建或发布资源，再实际重建并完成 zip/解压副本烟测。同步 `README.md`、本文件与测试，保持仓库只含应追踪的源码与文档。
