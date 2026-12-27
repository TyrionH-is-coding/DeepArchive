# 在本机查询资料

```powershell
.\.venv\Scripts\deeparchive.exe serve --offline --no-open
```

默认监听 `http://127.0.0.1:8765`。端口占用时指定 `--port 8766`，用同一端口调用。只读客户端从当前库的 `state\reader.token` 读取令牌，用请求头 `Authorization: Bearer <令牌>`。不要把令牌放在 URL、日志、网页、模型提示或 Git 中。客户端应直连本机，禁用代理和重定向。接口拒绝非本机 Host 和跨站请求。

打开另一 PowerShell 运行示例。示例只打印查询结果，使用虚构书名时空结果是正常情况。

```powershell
.\.venv\Scripts\python.exe .\examples\query.py '星野 数学' --term 2030-autumn --after 0
```

[机器可读定义](../schemas/openapi.json) 使用 OpenAPI 3.1。以下端点只接受 GET，请求文本与响应为 UTF-8。

| 端点 | 用途 |
| --- | --- |
| `/v1/search` | 获取 `total`、`items`、`message` 与下一页 `cursor`。每页默认 30 条，最多 200 条 |
| `/v1/items/{id}` | 用上一步的资料 UUID 取得版本信息、适用证据、文件摘要、疑点和检查时间 |
| `/v1/items/{id}/relations` | `relations` 是出版物关系，`parts` 是文件与分卷。一项可涉及多份材料，关系证据和确认状态分列 |
| `/v1/coverage` | 返回当前筛选范围内的应收分母、各环节数量、快照时间、未查范围及按类型拆分的计数。默认使用当前学期 |
| `/v1/changes?after=0&limit=100` | 返回严格大于 `after` 的事件和最后已返回序号 `cursor`。最多取 500 条。空页保留输入序号 |

## 检索行为

`q` 按空格拆词，所有词都须命中。可同时传 `term、region、stage、grade、subject、publisher、kind、scope、system、isbn、edition、variant、volume、course、status、has_pdf、counted`。字段筛选按规范值匹配。`term` 例如 `2030-autumn`，布尔量传 `true` 或 `false`。参数不允许重复。找不到指定版别时返回 200、空数组和明确提示。只要有可读本地 PDF，`has_pdf` 就可能为真，包括节选。整册应结合 `verified_pdf`、`versions`、`missing_parts` 和 `files[].role` 判断。

```text
GET /v1/search?q=数学&stage=小学&grade=三年级&kind=student&has_pdf=true&limit=10
GET /v1/coverage?term=2030-autumn&region=示例区
```

- `items[].id` 是资料 ID。`files[].id` 是对象 ID，尚未取得时可为空。只读 API 不返回原件字节、正文、绝对路径或下载直链。需要查阅时在本机运行 `deeparchive open --id 文件ID`。管理操作和 PDF 预览只在受保护的管理会话中提供。
- 搜索游标绑定库、筛选和事件序号。继续时保持筛选不变，原样回传 `cursor`。值为 `null` 表示最后一页。收到 410 则丢弃旧搜索游标，从第一页重新取。
- 消费者按库分别记录增量进度。全量导入时先记下 `coverage.changes`，按资料 ID 做幂等更新，再从该序号回放变更。`ref` 可能指资料、对象、决定、任务或来源，应结合 `kind` 判断。无法直接映射到资料时重新拉取受影响范围。只有更新结果已经持久化才保存游标。重放后以 `seq` 去重，空页停止。若恢复旧库导致序号回退，应重新建立全量快照。
- `national_rate=null` 表示无法给出全国比例。先看 `confidence` 和 `unresolved`，不能以 0% 或本库文件总数代替分母。

错误体为 `{"error":"说明"}`。400 通常是参数、ID 格式或范围有误，401 为只读令牌无效，403 为 Host、来源或管理权限问题，404 为条目或端点不存在，405 为操作不支持，410 为过期游标。请勿对认证或权限错误反复重试。
