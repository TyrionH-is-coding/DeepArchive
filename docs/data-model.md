# 本地数据与统计

## 保留哪些证据

SQLite 数据库位于 `db/archive.sqlite3`。外键保护业务关系，写入者持有本库互斥锁，读操作使用独立连接。编号 SQL 位于 [migrations](../migrations)。升级前通过 SQLite 在线备份接口生成一致性副本。不要在运行时单独复制主数据库文件。

| 层次 | 主记录与约束 |
| --- | --- |
| 来源 | `source` 是稳定入口。`snapshot` 保存原始 URL、落地 URL、访问时间、发布信息、验证器、解析结果和前一快照。字节变化形成新版本 |
| 目录 | `catalog` 按快照、学期、类型、范围建表。`catalog_row` 以表和定位符区分原始单元格、页序、工作表、跨页和待核原因。真实的连续册次可展开，同一原行保留多条指向 |
| 书目 | `edition` 用规范化出版字段的指纹去重。`target` 以版次记录、类型和范围区分资料。`target_evidence` 单独连接每条选用或出版证据，保留学期、地区、层级、征订号、准用号和是否计数 |
| 文件 | `candidate` 表示来源入口。`asset` 以 SHA-256 唯一保存字节，另有稳定对象 UUID。`acquisition` 记录候选、快照、角色、分卷和容器成员。`asset_link` 记录多对多书目归属、证据和人工选择 |
| 关系 | `relation` 以起点、终点和类型去重。一本教师书可覆盖多册。教师配套、练习、前后版、包含关系可分别记录。无证据时保持未知 |
| 工作 | `run`、`job`、`run_file` 和 `discovery_attempt` 分别记录周期、任务、传输和检索证据。任务键包含动作、学期、业务引用和来源。每批计数见 `manifests/<运行ID>-batch-<序号>.json` 和 `batch.closed` 事件 |
| 核查 | `assessment`、`review`、`decision` 保留规则结果、冲突、操作者、决定前后状态与撤销指向。`change_event.seq` 是回放序号 |
| 保存 | `backup_set` 标注索引、完整副本及独立盘核验。`integrity_scan` 记录巡检。`manifests` 逐批保存新对象清单，可在严重故障时重建基础字节索引 |

书名、学段、学制、年级、学科、册次、模块、课程类别、系列、出版社、编者、课标年份和修订年、版次、印次、印刷学期、ISBN、特殊版与语种分别保存。地区实际使用学期来自证据行。未知属性为 null。ISBN 需通过校验位检查，不能由征订号推断。五四与六三、普通与大字、A 与 B、上册与全一册、必修与选择性必修都要分别核对。时间戳持久化使用 UTC，中文界面采用上海时区。

## 判断一份材料

- `access` 表示入口和本地状态，取 `missing、located、restricted、local`。网络端失效时已有可读文件仍可显示本地。
- `technical` 记录对象技术检查，书目层 `check` 可为 `pending、passed、review、failed`。`match` 区分 `unmatched、candidate、confirmed、rejected`。人工决定不能让损坏文件通过检查。
- `full、part、companion` 分别用于全文、分卷、独立配套文件。`sample、chapter、excerpt、entry、catalog、errata` 单独保留。`sections` 只统计同一可见单元目录中已经取得及尚缺的章节，即使全部单元可读，也不自动推断为整册。
- 分卷只在相同 `version` 内组合。预期卷号从 1 到声明的总卷数，使用书目和候选要求中较大的数。派生文件不补原始 PDF。缺附盘时 `set_complete` 保持假。出版物身份通过，仍可能没有足够的逐页完整性参照。

## 复算数字

`objects.csv` 按唯一对象统计容量，不含收件箱副本、缓存和独立备份。受技术异常影响的对象、已排除记录和可读 PDF 分开报告。学生书、教参和课标先按通过核验的书目统计。其余可读 PDF 包括目录、课程方案、章节、样章和待核原件。多卷一册、多来源指向同一字节时，册数与文件数不能相加当作对象总数。

以学期和选定范围内 `counted=1` 的证据对应的唯一目标集合为 D。学校征订、出版社在售和未定范围只作线索。地区分别统计时可重复出现同一书目，跨地区合并后按目标去重。

| 字段 | 对 D 计数的条件 |
| --- | --- |
| `located` | 有未否决的资料入口。仅有目录行不算 |
| `arrived` | 同一版本全部必需卷技术可读 |
| `original_pdf` | 每卷都有可读原始 PDF，包含身份待核 |
| `verified` | 逐卷确认匹配且没有阻断异常 |
| `verified_pdf` | 逐卷达到核验条件并有原始 PDF |

各项除以 D 得到已核目录范围内比例。空分母显示不适用，未查全国家和地方范围时全国比例为空。教师配套率以已证明存在独立教参的学生册次为分母。`paired` 表示对应关系及教师书均已确认，`unknown` 表示证据不足，`none` 须有不单独出版的证据。配套练习不替代教师书。

## 私有导出

```powershell
$da = '.\.venv\Scripts\deeparchive.exe'
& $da export --term 2030-autumn --kind student --to 'D:\书目导出'
& $da export --after 150 --to 'D:\变化清单'
& $da export --with-files --id '资料ID' --to 'D:\离线选读'
```

导出目标须是新目录。`inventory.jsonl` 每行带 `schema_version` 和 `record`。`item` 行含证据、文件、版本、待办与关系，其他行的 `value` 保存相关审计记录。参照 [单行 schema](../schemas/inventory.json)。历史与增量以稳定 ID、事件序号去重。CSV 使用 UTF-8 BOM，数字型长代码和前导零加零宽字符，可能触发公式的字段加引号前缀。程序读原值优先使用 JSONL。

匿名摘要仅在显式执行 `export --public-summary` 时生成到仓库 `public/coverage-summary.json`。它限于版本、日期、学期、类型及地区计数和分母是否完整。生成不会触发上传。切勿提交私有导出、报告或原始数据。

## 核对公示表及版本

`reports/latest/catalogs.csv` 按学期、辖区、层级、目录类型、表标题和来源哈希归并。相同附件从多处取得时，`provenance` 保留每个来源和快照 ID。逻辑行 `observed` 等于 `parsed`、`pending`、`excluded` 之和。缺少独立表数依据时 `expected` 留空。解析结果互相矛盾时保留较少的已解析数和较多的待核数，标注 `partial`。在 `inventory.jsonl` 按目录 ID 和行定位符回查单元格。选用通知与目录齐全是两个独立判断。

必修、选择性必修和选修分别比较课程类型及完整模块编号。出版社标明的旧版和新版分别保留。旧规则产生的自动近似配对在发现课程冲突后退出候选，原关联、排除理由和变更记录保留。自动清理不会覆盖人工复核。版权页列出多次版次时需按本次印刷核对，不以最早版次代填。

## 检索范围和表格证据

第 003 号迁移增加 `search_scope`。同一周期的多个目标可能检索同一批来源，新的 `job.checkpoint` 与 `discovery_attempt.evidence` 以 `rounds[].source_set` 引用有序的来源 ID 列表。命中项、时间、检索范围与失败原因仍逐条记录。读取单条记录可调用 `storage.expand_evidence(v, raw)`，该函数会复核来源列表指纹，同时兼容旧记录的内联 `sources`。查询接口和 JSONL 清单继续返回完整列表。

同一单元格并列编写机构与出版单位时，将原始单元格保留在目录行，另记 `credited_unit`，不推定该机构就是主编。两家单位仅以空白相隔时保留 `unresolved_credit`，防止跨期同名线索因标点清理被错配。已复核的出版社登记纠正使用 `publisher.corrected` 事件，须匹配原行依据。独立来源或网站优先保留。
