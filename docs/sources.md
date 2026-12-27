# 来源、目录与补录

在项目根目录打开 PowerShell。以下站名、路径和出版物均为示例，`.example` 域名不可用于真实采集。生产入口见 [sources.toml](../config/sources.toml)。访问结果保存在本机数据库，不修改版本控制下的配置。

```powershell
$da = '.\.venv\Scripts\deeparchive.exe'
& $da doctor
& $da sources list --json
& $da plan --profile national --term 2026-autumn
```

## 先决定证据能证明什么

1. 核实发布单位、公告年份、适用学段和辖区。记录原始公告与附件地址、是否准用、是否仅列本地编写的版本。全国可选、地区实际选用、校级征订、出版社在售分别登记。站点可访问只说明检索入口有效。
2. 只有公开、允许留存且页面明确提供下载的文件才能设为 `direct_file`。产品页用 `metadata_only`，在线阅读用 `viewer_only`。已有合法副本用 `local_import`。不采集受保护的阅读器接口、令牌、账号、验证码或支付凭据。
3. 公告页与文件地址各自验证。`allow` 中每项是主机与路径前缀，含外部文件域时须核准具体栏目。按页面提供的相对链接解析，重定向每跳复核。超范围的线索单独保留。不要为消除报警放宽到无关目录。
4. 更新程序后回看 `reports/latest/sources.csv`、`survey.csv`、`publishers.csv` 和 `pdf-tasks.csv`。同一来源有成功页面和受限附件时，两种记录可以并存。旧学期页面不能自动证明新学期适用。

## 增补省份和出版社

[辖区表](../config/jurisdictions.csv) 每个辖区一行。`code` 唯一且保持稳定，`region` 用规范名称，`agency` 为主管机构，`entry` 为可公开浏览的官方目录栏目，`evidence` 是官方入口依据，`delegation` 未核实填 `unknown`。默认国家、31 个省级行政区和新疆生产建设兵团各查两个学段。变更网址时保留原区划代码。调度会记录义教和普通高中两组检索证据，合并通知可以共用请求。

省级文件明确委托地市发布后，将 [delegations.csv](../templates/delegations.csv) 复制到资料库的 `inbox`。`parent` 必须和省级 `region` 相同，`region` 写受托地区，`agency`、`entry`、`basis` 分别写市级主管单位、官方入口、委托原文及定位。省级页面检测到委托依据后才展开子任务，子任务保留上级 ID。需要人工确认委托边界时先登记独立市级来源。

维护长期规则时使用 [辖区选用依据](../config/delegations.csv)。`term` 和 `source_id` 指向本学期的上级公告，`trigger` 写能证明下级职责的短语。只有同辖区、同学期的公告快照实际包含该短语才展开。下级共用入口，但每个学段各有任务、证据和复查时间。选用职责与附件取得情况分开核查。

[出版社表](../config/publishers.csv) 的 `name` 为规范名称，`aliases` 用 `|` 隔开可证实的别称。`entry` 优先填教材下载区，`evidence` 填厂牌或主管机构的验证页面。历史名称发生变化时保留书内原名。新目录里的未知单位自动进入补查队列，官网未核实时地址留空并说明原因。不要把适用教材版本的简称当成联合出版者。

旧目录曾以简称登记、没有独立入口且本次配置明确给出全称时，统计和检索任务按全称归并。`publishers.csv` 的 `aliases` 保存旧名和原行索引，`basis` 保留最初发现依据，`website_basis` 记录官网查证页面。名称相似或多人合编本身不足以归并。更换入口会保留旧检查记录并重新安排实际访问，新地址不会沿用过去的成功结果。

可单独登记一个本机来源。ID 不可与配置重复。直接附件应指定 `--kind`，索引页面由解析器根据每条链接分类。

```powershell
& $da sources add --id DEMO-01 --url 'https://press.example/books/' --level publisher --agency '示例出版社' --access direct_file --allow 'press.example/books/' --allow 'cdn.example/open/books/' --adapter index --term 2030-autumn
& $da discover --term 2030-autumn
```

长期维护的来源写入配置。使用 `id, agency, level, region, term, url, extra, title, adapter, access, allow, days`。`extra` 为已核实的并列入口，`days` 为常规复查间隔。学期不明用 `unknown`，历史资料用实际年份或 `historical`。新增公开目录时先核查原文和逻辑行数，再给特定来源设定独立核定的范围和预期。不要根据解析器自己的输出反填预期。

## 切换学期与补查

```powershell
& $da plan --term 2027-spring
.\scripts\Run.ps1 -Term 2027-spring -NoOpen
& $da search --term 2026-autumn --counted --no-has-pdf
& $da resolve --term 2027-spring
```

新学期重新生成目录任务和检索词。先增补该学期的正式通知及附件，保留过去的固定学期来源。检查 `reports/latest` 的增补、退出、换版与不确定项，分母不全时不要把未出现的旧版判为停用。`-CatalogOnly` 仅排查目录，正文任务保留到下次常规运行。

把可复核的搜索结果逐行写入 `inbox/search-results.csv`，沿用[模板](../templates/search-results.csv)。填写 `term,source_id,title,url`。指定来源必须已登记且允许该路径。未给学期时参与当前学期检索。外部检索只提供线索，仍需核查原始网页、实际文件与版权页。

发现 404、验证页或改版时，先看 `tasks.csv` 中的地址、错误和下查时间。保留旧快照、旧原件与人工判断。公开文件移到新栏目时核验新入口，更新允许路径及 `extra` 或另建来源。修正解析器时使用虚构样本回归，表头突变、空表和行数骤降都要复核。`& $da retry --source DEMO-01` 只重新排队，下次 `run` 执行。需登录或仅可在线阅读的线索保留原限制。

## 本地补录

可将副本放入 `inbox`，或直接指向有权使用的目录。程序只读输入。使用 [catalog.csv](../templates/catalog.csv) 的列名，可另存为 XLSX 或每行一个平面对象的 UTF-8 JSONL。保留前导零，Excel 中的 ISBN 和代码列设置为文本。最小示例为

```csv
title_raw,kind,source_ref,term,region,grade,volume,publisher,counted,relative_path,role,part,total,version
示例算术,student,示例选书表第2页第8行,2030-autumn,示例市,三年级,上册,示例出版社,0,书籍/示例上册.pdf,full,1,1,示例第1版
```

必填 `title_raw,kind,source_ref`。常用类型有 `student,teacher,standard,plan,exercise,exam,catalog`。`relative_path` 相对导入根目录，留空可以只补书目。卷号必须在 1 到 `total` 之间，同版分卷使用相同版本标识，样章用 `sample`，章节用 `chapter`。`counted` 默认 0。有权威范围证据、确认应纳入时才填 1。学校、出版社及平台线索独立于正式目录。不要把原始来源和判断写在同一字段。

```powershell
& $da ingest --from 'D:\待整理教材' --dry-run --json
& $da ingest --from 'D:\待整理教材'
& $da run --offline
& $da report --open
```

逐行错误见输出及正式导入后的 `exports/import-errors.jsonl`。修正后重新导入。重复文件按 SHA-256 复用，保留不同来源。无模板的本地 PDF 需进一步确认身份。先行下载清单固定放在 `inbox/bootstrap/manifest.jsonl`，其中 `relative_path` 特别以库根为起点，仍须位于收件箱。成功项复算长度和哈希，失败项只按已登记策略安排重试。

## 从零增加一个静态下载区适配器

假设网站把标题放进 `h3`，链接只写“下载”，且只有 `section.open` 属于公开教材栏目。先在 `config/sources.toml` 定义来源，下面仅用于说明。

```toml
[[source]]
id = "DEMO-LEARN"
agency = "示例出版社"
level = "publisher"
region = "示例市"
term = "2030-autumn"
url = "https://press.example/books/index.html"
extra = []
title = "示例教材下载"
adapter = "learning"
access = "direct_file"
allow = ["press.example/books/"]
days = 7
```

在 `src/deeparchive/sources.py` 的 `extract` 中，保留 URL 与文件类型检查。在创建 `detail` 之后插入以下分支，并将原有的首个 `if p["adapter"] == "teaching_sets"` 改为 `elif`。此处不直接写库或发请求。

```python
if p["adapter"] == "learning":
    if p["title"] not in title:
        raise ValueError("栏目标题变化")
    box = a.find_parent("section", class_="open")
    if not box or extension != "pdf" or plain(a) != "下载":
        continue
    label = plain(box.find("h3"))
    if not in_scope(label):
        continue
    detail.update(section=title, anchor=plain(a))
    kind = classify(label, "other")
```

添加离线 pytest 用例。测试只传入内存中的页面，既检查相对地址，也检查外部和非公开条目被排除。

```python
from deeparchive.sources import extract


def test_learning():
    policy = dict(
        adapter="learning", agency="示例出版社", title="示例教材下载", allow=["press.example/books/"]
    )
    html = """<meta charset="utf-8"><title>示例教材下载</title>
      <section class="open"><h3>小学算术教师用书</h3>
      <a href="a.pdf">下载</a><a href="https://outside.example/b.pdf">下载</a></section>
      <a href="c.pdf">下载</a>"""
    result = extract(policy, "https://press.example/books/index.html", html.encode())
    assert [(x["url"], x["kind"]) for x in result["links"]] == [
        ("https://press.example/books/a.pdf", "teacher")
    ]
```

运行 `uv run --locked pytest -q`。补测变更标题、没有链接、重复链接和验证码，再用获准的真实来源替换示例。采集器统一处理调度、文件签名、隔离与证据，适配器不得自动确认版本。

## 选用公示与跨学期附件

- 区县公示提供 DOCX 或 XLSX 时，选用表可在 `adoption` 来源中设 `selection = true`。通过区县入口查到的选用附件也会进入此流程。原公告、文件题名和表头的学期必须能相互核对，跨期或不明确的公示保留待审。表中可选的推荐项会继续作为补源线索，`counted=0`。
- 合并的年级、学段和出版社可以按原表合并范围继承。空白的独立单元格保持为空。Excel 的行号取自工作表位置，末尾只有样式的空行不生成书目。Word 的定位以表号和行号为准，`p1` 是无固定分页格式的占位，不是打印页码。
- 公示价格表和教辅表使用 `bulletin` 与 `html_table = true`。版本列可能表示配套教材的版别，出版单位取独立的出版社列。征订数、教师用书数和定价不作为册次或独立教参出版依据。列顺序冲突时，只有至少三行且所有可比行都支持才会交换版别和价格的解释，原值保存在清单。
- 看到登录或验证码提示时使用 `metadata_only` 与 `access_note` 说明限制。只读页面登记为 `viewer_only`。程序不会从阅读器脚本提取文件地址。可将有权留存的原始 PDF 按书目 ID 补录到收件箱。

- 区县按学科公布的公示可启用 `subject_listing = true`，逐学段重复表头的公示用 `stage_listings = true`。这两种表使用 `bulletin` 并保留题名依据。未写独立题名时以科目和册次组合供检索。公告日期不等于使用学期，缺少明确期别时设 `unassigned_term = true`。
- 教材价格表在出版单位标题下列出单册价格时，在 `adoption` 上配置 `grouped_prices = true` 和 `provisional = true`。分组仅在当前工作表有效，无法解释的新标题会中止沿用旧出版社。组标题单独排除，单册保留组名及原行定位、适用学制、定价、开本和配套介质。
- 教辅 Excel 可配置 `auxiliary_register = true`，按合并的序号核对组内题名行数，分开保存学科、适用版本、出版者和适用年级区间。对于只推荐学科和出版社的 PDF 另设 `supplement_scopes = true`，仅处理题名含“教辅材料推荐选用目录”的附件。无单册题名的行仅保存适用范围，不生成虚构书目。缺页眉的续表需复核。
- 一次采集内，指向同一地址的多条来源与重定向共用三次请求上限。如某入口稍晚取得可用文件，程序可为早先失败的入口补回相同 URL 的来源记录。复用前仍须核对最终地址在该入口许可范围内、复查时间有效且本机文件哈希一致。受限入口不适用。
