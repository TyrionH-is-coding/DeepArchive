# Windows 运维手册

在项目根目录的 PowerShell 中运行示例。盘符和 ID 均应按本机实际情况替换。请先确认 `doctor` 报告的资料库路径、UUID、剩余空间、OCR 引擎和依赖版本。命令可追加 `--json` 获取 UTF-8 结果。代码目录与资料、导出、备份目录互不包含，资料保存在本机非同步目录。

```powershell
$da = '.\.venv\Scripts\deeparchive.exe'
& $da doctor --json
& $da status
& $da acceptance --json
& $da report --open
```

## 看馆藏、找缺口

- 离线书架位于库根 `shelf/index.html`。在页内输入书名、ISBN、出版社、册次或征订号，检查版本和证据后用本地链接打开。静态书架无需 Python 服务。迁移或修复后用 `& $da shelf rebuild --shortcuts` 更新相对链接与中文名入口。
- 当前报告是 `reports/latest/index.html`。`objects.csv` 按唯一对象列原件，`targets.csv` 按资料列出版物。`missing.csv` 看缺件、缺卷或待核，`review.csv` 看冲突，`tasks.csv` 看错误、状态和下次检查时间。`survey.csv` 和 `publishers.csv` 区分已试入口和已取得目录。`reports/runs` 保留历史报告。
- `acceptance.json` 与同名 Markdown 分别给出软件、首批实收、普查、当期待执行、全国资料、恢复和 Git 的证据与限制。只有确认的应收版本进入对应范围分母。一个目录 PDF 无法代替其中任何一本书。
- `state/progress.json` 是活动进度，`state/handoff.md` 是最近交接，`logs/collection.log` 供定位失败。报告含私有信息，请勿推送。采集同时可以只读查询。运行中生成的视图可能随时更新，请在本轮结束后重算最终数字。

```powershell
& $da search '七年级 数学 上册' --has-pdf --offline
& $da search --term 2026-autumn --kind student --counted --no-has-pdf
& $da search --kind teacher --status incomplete --json
& $da search --region '示例市' --status unconfirmed --limit 10
& $da open --id '资料或文件ID' --offline --check
& $da open --id '资料或文件ID' --offline
```

`open` 用登记 ID，验证文件路径、字节与可读性。`--check` 只检查。多卷只拼同版进度，分章即使全有也不能充当整册原件。文件在本机并不代表与该学期该版本相符。

## 复核与撤销

`& $da serve` 打开本机管理页，按 Ctrl+C 关闭。只做离线操作可加 `--offline`。管理页中的复核与 CLI 共用决定记录。读程序只使用 [只读接口](api.md)，不要向浏览器外的应用提供管理凭据。

```powershell
& $da review list --limit 20
& $da review show '复核ID' --json
& $da review decide '复核ID' --action defer --reason '缺版权页，待补证'
& $da review list --state deferred
& $da review decide '复核ID' --action confirm --target '书目ID' --edition '第2版' --reason '示例版权页第3页与官方书目相符'
& $da review decide '另一复核ID' --action reject --reason '学制不同'
& $da review decide '改配复核ID' --action reassign --target '正确书目ID' --reason '版权页证明是另一分册'
& $da review decide '入口复核ID' --action source --source 'https://press.example/open/' --reason '主管单位提供新入口'
& $da review undo '决定ID' --reason '重新检查版次'
```

先看对象、来源、页序、冲突字段及人工决定。没有原件的资料线索不能直接通过原件核验。校订仅填写有证据的字段。撤销需要决定 ID，存在后续改动时先核对最新记录。新增来源仍受路径许可限制，下一次联网时复查。受损对象不能靠人工确认变成合格原件。

## 中断、限额与续跑

```powershell
.\scripts\Run.ps1 -Profile national -Term 2026-autumn -NoOpen
$LASTEXITCODE
.\scripts\Run.ps1 -Offline -NoOpen
.\scripts\Run.ps1 -MaxFiles 15 -MaxMiB 600 -NoOpen
& $da retry --id '任务ID'
& $da retry --source '来源ID'
.\scripts\Run.ps1 -NoOpen
```

常规启动自动读收件箱并按期处理目标。每批 50 个任务或 15 分钟汇总，默认跨批继续。`-MaxFiles`、`-MaxMiB` 只影响本次。离线模式仍可导入、核对和生成本地视图，首次安装需已有依赖缓存。暂停可用管理页或 Ctrl+C。重新开机、断电或换网络后按同一入口继续。不要删除 `staging` 下的分片、检查点或锁。程序核对文件、范围响应与版本后决定续传或重下。

| 退出码 | 含义和处理 |
| --- | --- |
| 0 | 该命令按范围完成。离线处理完成仍应另查联网欠项 |
| 1 | 未预期异常。保存日志，修复后用原库续跑 |
| 2 | 仍有缺口、部分失败、中断或验收尚未全通过。查看报告和错误分类 |
| 3 | 路径、参数、依赖或隔离检查不合格。先检查 `doctor` 和命令帮助 |
| 4 | 暂停。检查另一个写入者、可用空间、下载预算和检查点 |

每库只允许一个写入者。已有 `serve` 时优先在管理页启动与暂停。若提示已有写入者，等待它完成。盘符未接入或 UUID 不同，先核实原盘。磁盘空间不足时先处理本人的其他文件或按下节迁移，程序不会自行换盘。遇到验证码、付费、仅预览或无权访问时保留线索。429、临时故障和失效项分别按报告时间复查。

## 检查压缩包

程序保留最初下载的压缩包和独立的子文件记录。ZIP 最多检查三层。Windows 上的 RAR、7z 使用系统目录提供的可选读取组件 `archiveint.dll`，仅读取清单和普通 PDF 字节。图片、音频等其他内容继续保存在包内。未安装或不兼容时保留原包，并在任务表把 `unpack` 记为受阻。无需自行从网站下载 DLL。

RAR、7z 在独立 Python 进程读取，限时 90 秒，监测工作集上限 768 MiB，每包最多检查 1,500 项，声明展开量限制为 4 GiB 与包大小 250 倍的较小值。临时文件只用程序生成的编号，逐块检查磁盘余量。父进程重新核对成员清单、长度、文件类型和路径，再走普通文件校验。独立进程与资源限制不能替代系统安全更新。

在 `manifests/members-<原包 SHA-256>.json` 可以核对成员名、位置和处理结果。路径异常、加密项、链接和程序文件不提取，留下隔离记录。遇到受限包可在出版方提供公开单册后从收件箱补录。不要运行包内程序或把其他格式改名为 PDF。

## 安装 OCR 与配置

默认值见 [defaults.toml](../config/defaults.toml)。需调整时在本库新建 `state/options.toml`，只写要覆盖的项。以下为部分默认值。

```toml
[storage]
reserve_gib = 5.0
reserve_fraction = 0.05

[verify]
ocr = true
sample_percent = 5
ocr_seconds = 90
ocr_mib = 768

[ai]
enabled = false
command = []
```

磁盘底线取两项较大值。OCR 优先使用 Windows 简体中文光学字符识别，亦可使用已在 PATH 上带 `chi_sim` 的 Tesseract。可在 Windows 语言选项中添加简体中文和光学字符识别组件。若需命令行安装，先参照 [Microsoft 语言组件说明](https://learn.microsoft.com/en-us/windows-hardware/manufacture/desktop/features-on-demand-language-fod) 核实系统支持项。以下查询和安装需相应系统权限，安装会更改 Windows，项目启动不执行这些命令。

```powershell
Get-WindowsCapability -Online -Name 'Language.OCR~~~zh-CN~0.0.1.0'
# 确认需要安装且具备管理员权限后，单独执行下一行
Add-WindowsCapability -Online -Name 'Language.OCR~~~zh-CN~0.0.1.0'
```

安装后重新运行 `doctor`、`retry --ocr` 和 `run`。没有引擎时对扫描件保留原件并安排复核。识别出的 ISBN 必须复核校验位，表格仍需核对列对齐。

本机 CPU 辅助建议默认关闭。仅在明确需要且自行检查过程序后才把 `[ai]` 的 `enabled` 设为 `true`，`command` 设为本机绝对路径及参数组成的数组。程序从标准输入读取 UTF-8 JSON 对象，键是从 1 开始的页序字符串，值是抽取文本。标准输出须符合 [ai.json](../schemas/ai.json)，引用必须逐字来自指定页。超时 30 秒或无效输出会忽略。禁传 URL。离线模式停用此功能。环境变量无法隔离任意第三方程序，必须使用可信的离线程序。建议不能直接更改配对结果。

## 备份、校验和修复

**索引不能还原正文。** 正常采集生成数据库快照。`backup` 默认存于库内 `backups/index`。首次完整备份应指定另一块物理磁盘上的空目录。下次使用同一目标，只补新增字节，按批次保留清单和索引。分区盘符不同不能证明物理盘独立。

```powershell
& $da backup
& $da backup --full --to 'E:\资料备份'
& $da backup verify --from 'E:\资料备份'
& $da verify --all --no-repair
& $da verify --all
```

`backup verify` 只核验备份，`verify --all` 检查主库并记录结果，默认尝试从已登记且校验正确的完整副本恢复。`--no-repair` 只巡检。备份盘离线、备份损坏或原件新增后，应按对象重算受保护数量。索引、原件和页面快照以备份清单为准。尚未导入的收件箱、外部原文件、本机偏好与临时下载请另行保管。

## 恢复或迁移到新盘

暂停采集和本机管理服务。先做完整备份并核验，再向空目录恢复。全量恢复强制验库、逐对象复核并重建本地视图。可用 `--id` 指定批次。下面各步应在上一步成功后继续。

```powershell
& $da restore --from 'E:\资料备份' --to 'D:\恢复的新库' --verify
& $da doctor --home 'D:\恢复的新库'
& $da status --home 'D:\恢复的新库'
& $da open --home 'D:\恢复的新库' --id '已有资料ID' --check --offline
& $da init --home 'D:\恢复的新库'
& $da doctor
```

核对标识、计数、哈希、人工决定和离线打开后，最后的 `init` 才将新库登记为默认位置。保留旧库与备份。服务令牌按新库生成，请同步更新本机调用方。仅有索引时可显式使用 `restore --index-only` 将元数据恢复到空目录。若数据库丢失但尚有原件和批次清单，用 `reindex --from 'D:\旧库' --to 'D:\重建索引'` 建立基础文件索引，不能由此推断全部书目和人工决定已经恢复。

显式 `--home` 或脚本 `-DataRoot` 优先。首次可使用 `DEEPARCHIVE_HOME`。已登记位置与环境变量冲突时显式指定原库。登记文件在 `%LOCALAPPDATA%\DeepArchive\settings.toml`。应用封装可能使不同终端看到不同的本地应用数据。若资料库在 `%USERPROFILE%\DeepArchiveData`，还会在该库 `state/native-home.toml` 保存备用定位。先用 `doctor` 比对两边的实际路径和 UUID。不要通过手工删除定位文件切换到空库。

## 可选定时任务与移除

默认不注册任何任务。以下只预览。日常任务默认 10 点，夜间任务默认 1 点，夜间必须指定传输预算。核对项目、资料库、工作目录和时间，只有本人要执行时才去掉对应命令的 `-WhatIf`。任务跟随当前用户，错过时间可补跑，已有实例时跳过，不主动唤醒电脑。迁移项目或资料库前先核对任务的绝对路径。

```powershell
.\scripts\Install-Task.ps1 -At '10:00' -WhatIf
.\scripts\Install-Task.ps1 -Night -MaxMiB 800 -At '01:00' -WhatIf
.\scripts\Remove-Task.ps1 -WhatIf
.\scripts\Remove-Task.ps1 -Night -WhatIf
```

移除脚本核对当前项目和账户，只注销对应任务并保留资料。升级时重新执行 `uv sync --locked --python 3.12`，再运行 `.\scripts\Verify.ps1`。加 `-Real` 才会在登记的正式库记录本机验证和离线阅读证据。隔离样本的恢复演练无法代替真实原件的独立盘备份。

## 自动索引快照和历史清单

从第 003 号数据库迁移对应的程序版本起，库内新建的自动索引集将一致性副本压缩为 `archive.sqlite3.gz`。每份清单记录原始长度、压缩字节及解压后数据库的哈希。校验会在本地临时目录按清单长度展开副本并检查数据库完整性，需预留一份未压缩索引的临时空间。恢复时用原来的 `backup verify` 和 `restore --index-only` 命令。显式指定目标的快照与含原件完整备份仍使用普通 SQLite 文件。程序兼容原有未压缩快照，不会改写旧备份。

最新的 `reports/latest/inventory.jsonl` 可直接导入。新运行的历史目录保存相同内容的 `inventory.jsonl.gz`，在历史报告中点相应文件名即可找到。用支持 gzip 的本地工具打开即可。每份书目和来源证据都可能含个人文件路径，请保留在本机。

发现 PDF 可见正文与文字层不符时，先查看原页。大量异常控制字符会触发本机 OCR 抽检，记录 `illegible_text_pages` 和 `ocr_pages`，不会修改 PDF。识别结果须与封面、版记或目录交叉核对。练习册的目录如果指向本文件以外的后续内容，也会产生节选复核。
