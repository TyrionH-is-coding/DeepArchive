# 从逐册书目找到可保存的原件

先打开资料库下的 `reports\latest\discovery.html`。页面完全离线，支持筛选出版社和科目、查版本冲突、定位本机文件。点击外部出处需要网络。简报和可复算明细在同一目录。每个学期先冻结一次原有范围，之后的每轮都对比同一个基线。

## 启用和续跑

使用现有 Windows 资料库。先用 `doctor` 核实目录与 UUID。浏览目录需要本机 Microsoft Edge，Playwright 由锁文件安装。浏览器使用隔离的临时上下文，不读取个人资料。未初始化的资料库先运行一次 `.\scripts\Run.ps1 -NoOpen`，已有库不必重建。运行命令前关闭其他正在写库的程序。

```powershell
$da = '.\.venv\Scripts\deeparchive.exe'
& $da doctor
& $da investigate --phase freeze --offline
& $da investigate --phase full --open
```

`freeze` 核对当前报告与索引，记录目标 ID、库中对象、人工决定、报表校验值与一致性索引备份。两者不一致时先查明原因，必要时用 `report` 更新最新报告。旧基线不会被同学期的下一轮覆盖。`full` 可自行冻结，先独立采集五组目录，再检查公开文件、各学制和学科，进入全国队列并复核本地原件。没有配套 CSV 也能执行。学期默认使用库的当前值。

后续运行 `.\scripts\Run.ps1 -Profile national -NoOpen` 即可。程序在本次运行中复查到期的已启用动态目录，继续未完成的普通来源和文件任务。它不会自行安装定时任务。当前周期清空到期队列后，若仍有外部阻塞或版本缺口，退出码仍可能为 2。先查看 `acceptance.md` 和 `run-summary.md`。单独阶段返回成功只表示该步执行完毕，仍需看逐页状态和失败原因。

## 可选的逐册清单

清单放在仓库外。先看预览，再提交。第二次提交同一份清单不会再建书目或下载任务。示例使用 Windows 下载目录中的同名文件。收到外部提供的预期 SHA-256 时，请将其与 `Get-FileHash` 的输出核对，再用于 `--sha256`。

```powershell
$csv = Join-Path $HOME 'Downloads\DeepArchive-PEP-25.csv'
$sha = (Get-FileHash -LiteralPath $csv -Algorithm SHA256).Hash
& $da investigate --phase seed --seed $csv --sha256 $sha --offline --json
& $da investigate --phase seed --seed $csv --sha256 $sha --apply --offline
& $da investigate --phase reconcile --offline --open
```

UTF-8 CSV 支持 BOM。必填列为 `title_raw,kind,source_ref,seed_id,reader_url,stage,subject,volume,publisher,import_as,affects_denominator`。使用 `student_textbook`、`candidate_only` 和 `false`。种子编号是 `PEP-` 加阅读页平台标识。保留原始 `filed` 参数与 `subject`。`pdf_url` 留空，`edition_match` 留空或填 `unverified`。核价来源使用 `price_source,price_appendix,price_pdf_page,price_row`。其余列随原始观察保留。清单中的网址不会自动成为新的下载白名单。

## 按阶段检查

| 命令参数 | 用途 |
| --- | --- |
| `investigate --phase focus --site pep --list-only` | 从出版社主页进入五组目录，按学制、科目、页码和可见内容判断翻页。先翻完再筛年级，合并同址封面与阅读按钮 |
| `investigate --phase focus --site smartedu` | 按可见学段、科目、版本和年级选择，区分首次 HTTP 状态、筛选结果、点书后状态。加 `--list-only` 可跳过点击阅读器 |
| `investigate --phase public` | 检查已登记的公开附件、下载区和政府目录。`--refresh` 可提前复查普通页面，已受限页面按登记日期保留 |
| `investigate --phase expand` | 继续全部可见学制、科目和出版社分支。可选 `--site pep`、`smartedu`、`wenxuan` 或 `products` |
| `investigate --phase products` | 单独检查人教社产品资料及其明确提供的附件。产品书号只贡献版本线索 |
| `investigate --phase merge --trace 批次编号 --offline` | 重新合并已完成且校验通过的本机采集批次。产品资料加 `--site products`。合并后再运行离线对账 |
| `investigate --phase audit --offline` | 重新检查全部 PDF 的长度、哈希、文件结构、封面、前后页和中间抽页，尽量复用同一原件上的 OCR 证据 |
| `investigate --phase reconcile --offline --open` | 用已有观察、原件与人工记录重做匹配和报告。可加 `--fresh` 重新读全部字节 |

每次独立目录采集从空的观察集合开始，输入只有站点、范围、学期与运行设置。浏览器不查询馆藏或种子清单。批次带起止记录和校验值，写入者在合并后才计算差异。页面重复、筛选未生效、验证或登录提示须查看批次警告。失败不会删除旧证据。暂时无法访问的来源保留下次复查时间，其他来源继续执行。

## 每张表回答什么

| 问题 | 文件与口径 |
| --- | --- |
| 修复有没有让旧目标得到新版原件 | `cohort.csv` 对照冻结 ID 和动态范围，`focus-cohort.csv` 解释同科目不同版本或专用范围 |
| 从页面独立找到了什么 | `pep-discovery-diff.csv`、`portal-pages.csv`、`portal-books.csv`、`portal-http.csv`、`source-inspections.csv`。平台间的记录可能同册 |
| 有哪些文件可以直接看 | `new-originals.csv` 给出本轮新增不重复整册原件的路径、校验值和证据。`edition-review.csv` 每个 PDF 一行，含范围外对象。整册按来源角色、分卷、技术状态和阻断检查判断，缺独立参照时不能保证绝无缺页 |
| 已有文件能否对上当季 | `edition-six.csv` 逐项回查冻结时的学生书候选。`pdf-gaps.csv` 给出当季未核目标、命中或排除理由和下一步。`file-leads.csv` 与 `search-sources.csv` 供追查 |
| 为何任务数和文件数不同 | `asset-reconciliation.csv` 用候选、下载或解包任务、来源、取得记录和对象哈希对账。一个哈希可对应多个入口。`pdf-recheck.csv` 追踪原未成功候选 |
| 哪些地方有当季核价证据 | `tariff-survey.csv`、`tariff-browser.csv`、`tariff-sources.csv`、`tariff-records.csv`、`tariff-matches.csv` 区分政府原表、正式转载、出版社公示与待核行。`usage-proof.csv` 单列市校证据 |

阅读入口和文件分别存放。`viewer_available`、`pdf_available` 为空代表尚不确定。可见下载按钮、客户端、临时交付地址或阅读器页码都不能证明原件已保存。发现允许留存的普通文件后先排入下载，原件落盘后再核身份与版本。同一文件以 SHA-256 去重。学校用途受限的来源只保留允许使用的线索。不会绕开登录、验证、付费或阅读器限制。

地区核价、国家审定、地方选用、学校实际使用和书内版次分开。一本书有核价或有同名产品时仍需核对出版单位、年级册次、学制、模块、课标及出版信息。征订代码和平台编号均不能代替 ISBN。不同学期保留各自的证据。

## 回看原表与版权页

复核记录存为本机 UTF-8 JSON，顶层为 `term`、`reviewer`、非空数组 `reviews`。用 `investigate --phase note --notes 文件路径 --offline` 录入，之后再运行 `investigate --phase reconcile --offline`。同批写入遵循事务，复核旧结论有分歧时保留冲突。证据记录本身不改变目标分母或当季版本决定。

- `type=edition` 需要已检查原件的 `hash`，可附关联的 `target`。`details` 至少要有 `cover`、`copyright`、`conclusion`、`action`。可补 `isbn`、`edition`、`printing`、`standard`、`region` 和 `conflict`，标明页码及局限。
- `type=price` 需要 `card_id`、`tariff_id`、`basis`。在 `details` 填原表的 `title`、`publisher`、`price`、`subject` 和对应的年级、册次或高中模块。仅当同一学期、同一出版者和册次相符时接受。
- `type=transcription` 需要 `snapshot_id`、`hash` 和 `details.rows`。逐行记录从 1 起的整数 `page`、`serial`、`title`、`publisher`、`price_field` 和十进制字符串 `price`。一份材料涉及多个省份时另写 `region` 和 `region_basis`，地区不能确定时填“待核”。保留实际列名，避免把自算价当作核定价。

新增政府栏目见 `config/price-portals.csv`。有直接原表时在 `config/sources.toml` 明确地区、适用学期、机构、适配器、范围和允许的附件路径。扫描件可保留原图。栏目首页可访问不代表已发现本季公示。请勿将实跑 CSV、浏览记录、报告、索引、复核文件或原件提交到仓库。索引备份仅用于恢复元数据，完整备份另见[运维手册](operations.md)。
