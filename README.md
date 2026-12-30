# DeepArchive

在 Windows 上采集、核对和离线查阅中小学与普通高中资料。默认从 2026 年秋季开始，保留历史版本。全部书目、原件和复核记录存放在独立的本地资料目录。

> **GitHub 只保存程序。** 克隆仓库无法恢复教材。每次收集后的索引备份也不含正文。请在独立物理盘上做完整备份并校验。只有一份副本时，硬盘损坏可能丢失全部原件。

## 首次试用

在 Windows 上安装 [Git](https://git-scm.com/downloads/win) 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)，重新打开 PowerShell，在希望存放项目的目录运行

```powershell
git clone https://github.com/TyrionH-is-coding/DeepArchive.git
Set-Location -LiteralPath .\DeepArchive
uv sync --locked --python 3.12
uv run --locked deeparchive demo --offline
```

第一次安装依赖需要联网。演示在独立临时目录生成虚构资料，打开本地进度页，方便先试用检索和阅读。演示不会采集教材或改动个人资料库。

## 建立自己的资料库

准备开始实际采集时，在同一个项目目录中运行

```powershell
.\scripts\Run.ps1
```

首次启动会检查环境并初始化。程序读取收件箱，尝试国家、各地、出版社与平台入口，打开本机进度页。再次运行会读取同一个库和未完成任务。无需管理员、GPU、Docker、外部模型或账号。

- 首次默认位置为 `%LOCALAPPDATA%\DeepArchive\vault`。要用自己选定的本地目录，首次可运行 `.\scripts\Run.ps1 -DataRoot 'D:\DeepArchiveData'`。盘符仅为示例。已有资料库时先用 `doctor` 确认位置，切勿把新建空目录当成迁移。
- `-NoOpen` 关闭自动打开，`-Offline` 禁止采集网络请求。已安装后可直接使用 `.venv`。默认一直工作到本周期无到期可执行任务。可临时指定 `-MaxFiles 20` 或 `-MaxMiB 750`。
- 每个域名同时只处理一个请求，默认全局最多三个。磁盘预留 5 GiB 与容量 5% 中较大的一项。若暂停，请按报告处理后用原命令继续。安装脚本不会注册任务或修改执行策略。

## 主科整册书架

已有当季目录时，运行 `uv run --locked deeparchive priority --offline` 重建本地书架。打开资料库内的 `shelf/index.html`，查看现行整册、候选、历史版、其他资料和逐册缺口。阅读入口、实收 PDF、正文完整度和印次分开核实。重建索引不会删除教材。

[主科书架与 P0 至 P3 分级](docs/priority.md) · [逐册发现与核价](docs/discovery.md) · [备份与运行维护](docs/operations.md)

## 找书与查看进度

```powershell
$da = '.\.venv\Scripts\deeparchive.exe'
& $da doctor
& $da status
& $da search '七年级 数学 上册' --has-pdf
& $da report --open
& $da serve
```

检索后按 ID 执行 `& $da open --id '资料ID'`。可用 `--check` 只复算哈希和试读。`serve` 在本机提供可交互的管理界面，按 Ctrl+C 关闭。双击资料目录中的 `shelf\index.html` 能直接筛选和打开本地 PDF，无需服务器。`reports\latest\index.html` 是当前离线报告。交接和异常分别看 `state\handoff.md`、`reports\latest\acceptance.md` 与 `reports\latest\review.csv`。

**怎么看数字**　先看去重后的馆藏，再看选定学期和范围的书目。封面、样章、目录、课标、配套练习和书目线索都不会增加学生整册数。同一教材在多个地区的使用记录分别保留。缺年度国家原表或地方目录时，全国覆盖率显示“分母未确认”。版本已核验表示身份有证据、通过技术检查且未发现阻断异常。没有独立逐页参照时无法证明绝无缺页。

| 我想做什么 | 入口 |
| --- | --- |
| 用 Edge 遍历人教社与国家平台，查核价、找原件、复核旧馆藏 | [逐册发现与核对](docs/discovery.md) · `reports\latest\discovery.html` |
| 改学期、增加来源、追查失效附件或编写站点适配器 | [来源与补录](docs/sources.md) |
| 看缺卷、纠错、安装 OCR、续跑、迁移、备份、恢复 | [运维手册](docs/operations.md) |
| 核对统计、数据表、导出和增量同步 | [数据模型](docs/data-model.md) |
| 接入本机应用 | [只读 API](docs/api.md) · [OpenAPI](schemas/openapi.json) · [Python 示例](examples/query.py) |
| 开发与测试 | [维护约定](AGENTS.md) · `.\scripts\Verify.ps1` |

所有原件仅用于本机查阅。程序只采用允许留存的公开附件或经用户指定的本地文件。仅在线、需登录、验证码、付费和受限资源会保留线索。程序不访问受保护的阅读器内部接口，不对外提供分发服务。私有导出可能包含书目证据、来源参数和本机信息，请保存在库外的本地非同步目录。
