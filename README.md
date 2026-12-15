# MSR Audio Collector

从[塞壬唱片 Monster Siren 官网](https://monster-siren.hypergryph.com/)拉取专辑 / 歌曲目录，在终端TUI里勾选专辑或单曲，并把 **WAV 原档**下载到本地。

## 环境

- Windows + Python 3.14（开发环境：Python 3.14.3）；Linux / macOS 的理论兼容性未做实测。
- 依赖 `requests`、`prompt-toolkit`、`wcwidth`、`mutagen`（用于写入 WAV 内的 ID3 标签）

```powershell
git clone https://github.com/Kar1nNya/MSR-Audio-Collector.git
cd MSR-Audio-Collector
python -m pip install -r requirements.txt
```

## 快速开始

仓库内已经带有一份真实生成的元数据索引 `data/index.json`（2026-12-15 的数据：306 张专辑 / 944 首歌曲），后续可以手动更新

```powershell
cd MSR-Audio-Collector

# 1) 从[Release](https://github.com/Kar1nNya/MSR-Audio-Collector/releases)下载最新发行版

# 2) 启动 TUI（首次没有索引时可先在界面里按 u，或先运行下一行）

# 3) 在本地索引中搜索（不联网）

# 4) 指定本次的下载目录 / 并发数
```

- 元数据索引：`data/index.json`；下载目录与主题设置：`data/settings.json`；默认下载目录：`downloads\`。
- 索引只在 TUI 按 `u` 时更新，启动、选择、下载都不会自动刷新索引。

## TUI 操作

| 按键 | 作用 |
| --- | --- |
| `↑`/`↓`、`k`/`j`、`PgUp`/`PgDn`、`Home`/`End` | 在专辑或曲目列表中移动 |
| `Tab`、左右方向键 | 在专辑面板和曲目面板间切换焦点 |
| `Space` | 焦点在专辑：勾选/取消整张专辑；焦点在曲目：勾选/取消单曲 |
| `a` | 焦点在专辑：全选/取消当前筛选结果中的全部歌曲；焦点在曲目：全选/取消当前专辑曲目 |
| `c` | 清空全部已勾选歌曲 |
| `/` | 筛选当前面板，空格分隔多个关键词（专辑名、艺人、曲名、专辑内曲名） |
| `Esc` | 在浏览状态清除筛选；关闭弹窗 / 退出下载结果页前先看下面说明 |
| `d` | 修改下载保存目录（已存在目录则复用，不存在会创建） |
| `t` | 切换主题并保存：蓝色 → 红色 → 粉色 → 橙色 → 白色 → 绿色 → 蓝色 |
| `i` | 查看项目信息：sub-zero 风格 `MSR` ASCII 字标、右侧英文名称、主题色底版本徽标、作者与免责声明（非官方粉丝作品、仅供学习用途请在 24 小时内删除、无关联及音乐版权声明）；`Esc`、`Enter`、`i` 或 `q` 关闭 |
| `u` | 手动从官网更新元数据索引（已有索引失败时保留旧索引） |
| `?` 或 `h` | 打开按键帮助 |
| `Enter` | 打开下载确认框；在确认框内再按一次 `Enter` 开始下载；在已结束的下载结果页按 `Enter` 返回 |
| `Esc` | 在确认框取消本次下载；在更新时请求取消更新；在下载进行中请求取消（已完成的文件保留，未完成文件保留 `.part`，结果页按 `Enter`/`Esc`/`q` 返回） |
| `Ctrl+C` | 空闲时退出；下载/更新中请求取消当前任务 |
| `q` | 浏览状态退出；在已结束的下载结果页返回 |

下载界面会显示总进度、每首歌曲进度 / 速度 / 大小和成功、跳过、失败、取消、重试数量；失败的歌曲会明确显示原因。

## 主题外观

内置六套配色：**蓝色（默认）、红色、粉色、橙色、白色、绿色**。TUI 内按 `t` 立即切换并写入 `data/settings.json` 的 `theme` 字段，下次启动自动沿用；切换不会改动已保存的下载目录。成功、警告、失败、已勾选等状态色保持固定，便于辨认下载状态。

也可以在本次启动时临时指定主题（优先级：`--theme` > 已保存设置 > 默认蓝色；命令行覆盖不会改写已保存值）：

```powershell
python msr.py --theme pink
python msr.py --theme 粉色
```

`--theme` 接受 `blue` / `red` / `pink` / `orange` / `white` / `green`，也接受 `蓝色` / `红色` / `粉色` / `橙色` / `白色` / `绿色`（英文不区分大小写）。

### 启动画面

启动 TUI 时会先在终端展示一帧完全居中的启动画：字标直接复用 `i` 信息弹窗里的 sub-zero 风格 `MSR`（`INFO_ART`，5 行纯 ASCII），下方是 `MONSTER SIREN RECORDS  /  AUDIO COLLECTOR` 与版本号。窄屏（至少 36 列、8 行）保留同一字标并改用短副标题 `MSR AUDIO COLLECTOR`；再小则降级为应用名和版本，不会把字标裁成半截。

启动画的**整屏底色与当前 TUI 主题的背景色相同**，字标、副标题和版本使用对应的主题强调色；它遵循与 TUI 相同的主题优先级（`--theme` > 已保存设置 > 默认蓝色），所以粉色界面从启动第一帧起就是粉色主题的深色底。启动画至少展示 0.8 秒（包含启动初始化耗时），随后恢复光标并交给 TUI；退出后仍回到原来的终端内容，不依赖外部字体或联网。

## 下载行为

- 保存结构：`<保存目录>\<专辑名>\<两位数官方曲目序号> - <歌名>.wav`。
- 专辑内顺序来自官网专辑详情接口，不是 `/api/songs` 的返回顺序；专辑内有同名曲目时靠序号区分。
- 文件名会替换 Windows 非法字符、压缩多余空格、限制长度；重名专辑会附加 ` [cid]` 防止目录合并。
- 音频地址带有时效签名：**每次尝试下载前实时请求歌曲详情**，不把签名 URL 写入索引。
- 下载先写入 `<文件名>.wav.part`，通过临时文件的 `Range` 请求续传；收到完整字节数并校验到 `RIFF/WAVE` 头后，在 `.part` 中写入 ID3 标签，最后才原子改名为 `.wav`。写入标签失败时该次任务显示失败，清理 `.part`，不会留下或覆盖成未标记的 `.wav`。
- 已存在且有效的 `.wav` 会跳过（状态显示“跳过”）；已存在但无效的文件不会被覆盖，会显示失败。下载到一半失败/取消后再次下载相同歌曲会尝试续传。
- 默认并发 2，最多 8。请控制并发、尊重官网服务条款与版权；脚本不会绕过验证码、登录、付费墙或风控，仅供个人备份公开可获取的音频。

### 自动写入音频标签

新完成的下载会自动写入标准的 **ID3v2.3 标签**（UTF-16，位于 WAV 的 `id3 ` chunk），不重新编码，音频采样数据保持不变：

| 标签 | 内容 |
| --- | --- |
| `TIT2` | 歌名 |
| `TALB` | 专辑名 |
| `TPE1` | 曲目艺人，多位艺人以 ` / ` 连接；缺失时回退到专辑艺人 |
| `TPE2` | 专辑艺人（有数据时） |
| `TRCK` | 官方专辑内曲序，如 `1/12` |
| `COMM` | 一条 `zho` 备注，记录来源、CID 和元数据格式版本 |

`COMM` 备注示例（`belong` 为空时省略第一行；不写入带签名的音频下载 URL）：

```text
belong: arknights
Song CID: 697672
Album CID: 0227
Metadata Version: 1
Powered by MSR-Audio-Collector v0.1.0
```

`METADATA_VERSION` 与 `TOOL_CREDIT` 在 `msr.py` 顶部定义，便于以后调整备注格式；标识版本来自 `APP_VERSION`。标签写入只针对**新下载完成**的文件，已存在的 WAV（包括升级前下载、没有标签的旧文件）会按原规则跳过，不会被自动修改或补写标签。

## 命令行

```text
python msr.py                    启动 TUI
python msr.py update             从官网手动更新 data/index.json
python msr.py list [-s TEXT] [--songs]
                                 在本地索引中搜索专辑，--songs 同时显示曲目与 cid
python msr.py --out DIR --jobs N --theme pink
                                 启动 TUI；--theme 可填英文主题名或中文颜色名
```

`list` 只读本地索引；索引不存在或损坏时会提示先运行 `update`。

## 构建 Windows exe

仓库提供 PowerShell 构建脚本 [build.ps1](build.ps1)，在 Windows x64、Python 3.14 下使用 PyInstaller 6.20.0 以目录模式（onedir）打出带控制台的便携版本；打包依赖单独固定在 [requirements-build.txt](requirements-build.txt)。运行依赖不包含 FFmpeg、libFLAC 或编译工具链。

```powershell
python -m pip install -r requirements-build.txt
pwsh -File .\build.ps1
```

脚本会先跑离线测试，再打包并烟测最终 exe；`-InstallDependencies` 可让脚本自行安装构建依赖，`-SkipTests` 跳过打包前的测试，`-NoZip` 不生成压缩包。输出：

- `dist\MSR-Audio-Collector.exe`：启动入口，必须与同目录的 `_internal\`、`data\` 一起分发，不能只复制 exe。
- `dist\_internal\`：PyInstaller 解出的 Python 运行时和依赖库；构建时自动刷新，不要手动删除。
- `dist\data\index.json`：随包携带的目录快照，首次运行不需要先 `update`；目录或下载状态仍写到 exe 同级的 `dist\data`、`dist\downloads`。
- `dist\MSR-Audio-Collector-v0.1.0-windows-x64.zip`：便携包，含 exe、`_internal\`、默认索引、README 和 LICENSE，不含你的设置或下载文件；请完整解压后运行。

可重复构建；脚本会清理 `build\pyinstaller` 中间目录并重新生成 exe、`_internal\`、默认索引和压缩包，但不会递归清理 `dist\data` 或 `dist\downloads`，因此保留便携目录中已有的设置与音频。`build\`、`dist\` 是生成物，不提交到仓库。

**版本信息与签名：** exe 内嵌了 Windows 版本资源，可在“属性 → 详细信息”看到 `CompanyName=Karinnn`、产品名、文件版本、版权与粉丝作品声明；脚本会在烟测阶段校验这些字段。但这些只是文件元数据，**不是数字签名，也不能阻止 Windows SmartScreen 的“未知发布者”提示**。当前构建的 Authenticode 状态是 `NotSigned`；仓库不包含受信任的代码签名证书，无法伪造已验证发布者。若需要正式发布并减少系统拦截，需要自行购买/申请代码签名证书，并在构建后用 `signtool` 对 exe（重新压缩 zip 之前）签名和加时间戳；自签名证书在未手动信任它的电脑上仍会被视为不可信。确认 exe 来自可信构建时，可点 SmartScreen 的“更多信息 → 仍要运行”；不要为此关闭系统安全保护。

**启动速度与排障：** 发布版已从 PyInstaller `--onefile` 改为 `--onedir`：单文件模式每次启动都要先把运行库解压到 `%TEMP%` 下的 `_MEI*`，空白约 1.3～1.7 秒，无法及时展示启动画；目录模式直接复用 `_internal\`，本机源码启动从进程启动到启动画约 0.26 秒，打包版冷/热启动受磁盘缓存与系统扫描影响。若移动发行版，请完整解压并保留 exe 同级的 `_internal\` 与 `data\`；只复制 exe 会因缺少运行库而无法启动。若一闪而过，请在该目录的 PowerShell 中运行 `.\MSR-Audio-Collector.exe --help` 查看错误。仓库的构建产物已通过 rc/zip CRC 检查，并在解压副本上用真实伪终端验证：启动画使用当前主题底色与信息弹窗的同一字标，随后能进入 TUI、打开 `i` 信息页并正常退出。

**平台说明：** 当前只构建和实测了 Windows x64 版本。源代码使用 `pathlib`、`requests`、`prompt-toolkit` 和 `mutagen`，没有发现 Windows 专属 API，理论上可在 Linux 安装 Python 3.14 和 `requirements.txt` 后尝试运行源码；但尚未在 Linux 上实际运行测试，也没有 Linux 二进制包，因此目前不把 Linux 列为已验证支持平台。Windows exe 不能在 Linux 上直接运行。

## 元数据索引

构建步骤：`/api/albums` + `/api/songs` 获取专辑与歌曲基础数据，再并发请求每张专辑的 `/api/album/<albumCid>/detail` 获取官方曲目顺序、简介等；单张详情失败会回退使用歌曲列表并给出警告，索引写入采用临时文件替换避免半截文件。

索引里的 `cid` 全部按字符串保存：专辑 cid 是 4 位数字字符串（如 `0227`），歌曲 cid 是 6 位数字字符串（如 `048754`），前导零有意义。完整接口调查与对 `Agent.md` 的修订记录见 [Agent_Pending.md](Agent_Pending.md)。

## 测试

测试不需要外网：使用本地 `ThreadingHTTPServer` 模拟音频、HTTP Range、截断续传、503 重试、HTML 假响应等；覆盖索引构建、文件命名、下载状态机、TUI 状态/渲染及真实 prompt_toolkit 无头按键流程。

```powershell
python -m unittest discover -s tests -v
```

本次交付实测：55 个用例全部通过（含元数据标签写入/读回/失败清理、六套主题配色解析、切换持久化、保存失败降级、真实 prompt_toolkit 无头运行中主题即时生效、`i` 信息弹窗的内容/尺寸/按键关闭/无头交互、启动画复用同一份 MSR 字标/各尺寸居中/主题底色与 TUI 根样式一致/终端恢复，以及源码与 PyInstaller 冻结根目录解析）；另外真实执行了全量索引构建（306 专辑 / 944 首），此前的冒烟下载 `697672` 的 58,547,290 字节 WAV 经 `ffprobe` 确认为有效 WAV（时长 201.95 秒）。冒烟下载的临时文件已清理，没有把整首音频留在仓库。

补做自动标签后的真实联网验证：用当前脚本重新下载歌曲 `514597`（`Falling Down into Dreamland`）到临时目录，36,865,546 字节的成品自动带 ID3v2.3 标签及上述 `COMM` 备注；`ffprobe` 正确读出标题、专辑、曲目/专辑艺人、曲序和备注，音频流仍为 `pcm_s24le` / 48 kHz / 双声道 / 128 秒。成品与升级前下载的同曲 WAV 的 `data` 块 SHA-256 完全一致，原有 WAV 未被改写，临时成品已清理。

## 尚未实现 / 后续方向

- 其他格式或 WAV→FLAC 转换、FFmpeg 调用（工具路径保留给后续版本）。
- 回溯修改已有 WAV 的标签、手动编辑标签、封面嵌入、歌词下载、MV 下载。
- 官网接口不是正式公开的稳定 SDK；如字段、路径或签名策略变化，需要调整 `MsrClient` 和索引解析后重新运行测试。
