> 本文件是保留的历史规格格式参考。当前435个定义均无统一运行时线上资格；CLI已禁用所有线上和启用动作。最新适配约束以ADAPTING.md和ACCEPTANCE.md为准。

# 报表规格格式（`provinces/<省>/datasets/<id>.json`）

文件名必须与 `id` 相同。未知字段会被拒绝，避免拼写错误被静默忽略。

## 通用字段

```json
{
  "id": "queryRqxtfhyc",
  "name": "日前系统负荷预测",
  "status": "enabled",
  "period": {"kind": "day", "start": "2026-01-01", "end": "today", "lag_days": 0},
  "request": {"transport": "fetch", "...": "见下文"},
  "response": {"kind": "xlsx"},
  "keepalive": true,
  "scopes": [],
  "source": {"legacy": "...", "evidence_sha256": "..."},
  "history": [{"at": "...", "event": "sample_ok", "period": "2026-10-11", "sha256": "..."}]
}
```

| 字段 | 取值 |
|---|---|
| `id` | 字母开头，可含字母、数字、下划线，最多 64 字符；迁移报表保留旧 id |
| `status` | `candidate` `sampled` `verified` `enabled` `denied` `quarantined` `retired` |
| `period.kind` | `day`（`2026-10-11`）、`month`（`2026-10`）、`year`（`2026`）、`snapshot`（无统计期，按采样日记一次） |
| `period.start` / `end` | 同类周期值；`end` 可为 `today` |
| `period.lag_days` | 网站晚发布时向前顺延的天数 |
| `period.complete_only` | 月/年报表只采已结束的周期 |
| `response.kind` | `json`、`xlsx`、`xls`、`excel`（两者皆可）、`pdf`、`binary`、`document`（按文件内容识别 pdf/docx/doc/xlsx/xls/png/jpg/zip，不信任文件名） |
| `response.data_field` | JSON 中数据字段名，默认 `data`，可写嵌套路径如 `data.objectList`；为空数组/空对象时记为“已核实为空” |
| `keepalive` | 只有 `enabled` 的有日期报表可以设为 `true` |

## 范围（`scopes`）：同一周期的多个筛选条件

有些报表同一天要按多个筛选值各取一次（断面、机组、申报单位、数据类型等）。这时用 `scopes` 列出全部组合：

```json
"scopes": [
  {"分类": "机组实际出力", "节点名称": "临涣厂#1机"},
  {"分类": "机组实际出力", "节点名称": "临涣厂#2机"}
]
```

- 任务按（报表, 周期, 范围）建立，范围的键是这组取值的稳定哈希（`s` + 15 位十六进制），原件归档在 `original/<报表>/<周期>/<范围键>/`，manifest 里记录 `scope_values`。
- `ui` 传输会把每个范围值自动变成同名标签的下拉选择；`fetch`/`component` 用 `{scope[标签]}` 占位符引用，例如 `"strName": "{scope[strName]}"`。
- 带范围的报表不会因为某个范围连续为空而暂停整个报表（某个机组某天无数据是正常的）。
- 保活报表不能带范围。
- 查看范围键：`python -m pmos <省> datasets --scopes`；对指定范围取样：`sample <报表> <周期> --scope <键>`。

已交接的黑龙江日表从默认查询扩到明确选项时，保留原 `request`，并设 `keep_unscoped_legacy: true`。旧的空范围键 `""` 仍可派发和读取，用原模板。新选项的 `scoped_request` 可覆盖整个 `prepare`、`match_request_body`；在绑定脚本的 `prepareOptionValue` 和目标请求匹配中使用同一 `{scope[字段]}`。选项规格需要不同的解码校验时，保留原 `source.decoder_contract`，另填 `source.scoped_decoder_contract`。

在正式常驻停止后运行 `python -m pmos heilongjiang backfill-scopes --datasets HL002,HL042,HL046,HL051,HL052,HL060 --dry-run` 查看缺多少任务。去掉 `--dry-run` 并加 `--approval '用户审批原话'` 才写入。命令只补年度窗口内缺少的选项任务，同一事务记录审批和规格摘要。之后每日只播种经回执批准的选项；默认和逐选项原件分别入账，可用 `status` 的 `tasks_by_scope` 核对。

按日取名单的表，只有确认请求日期、完整 HTTP 200 名单和目标实发为零，才能以 `option_not_listed` 推迟一个选项任务。当天空名单仍记 `option_list_empty`。同一选项连续 30 个不同日期缺项后暂停该选项。`review-attempt <尝试号> --decision retry --approval '用户审批原话'` 可放回一个已核证的日期；该选项成功结算后恢复其余待采日期。

黑龙江登记的七张按日取名单表会自动复查 `option_list_empty`：以各表最新应采日为上界，含最近 3 天，至少间隔 6 小时，每表每天最多 4 次。每次只用一个延期组合进页取名单，目标查询始终拦截。名单仍空时保留原延期和回执，同表同日共用新证据；新名单齐全且均非空时，仅本组空名单延期回到正常队列。需要人工复核的 `option_not_listed` 不自动重开。单表暂停、站点保护和请求节流继续优先。`status` 的 `option_list_retries` 显示窗口外日期、次数和下一次最早时间。

黑龙江 `candidate-run --inspect-navigation` 按 `--datasets` 顺序核查启用的目录快照规格（`source.decoder_contract.profile: directory`、`period.kind: snapshot`）。核查只进菜单，拦截目标请求，每轮请求上限 150。综合披露目录保留组件检查；走门户报表框架的目录只确认导航。使用 `--require-ready-portal` 时，整轮所选菜单须在同一个已打开入口的就绪树中。

## 占位符

字符串里可使用以下占位符（以周期 `2026-10` 为例；按日报表时 start 与 end 相同）：

| 占位符 | 示例值 |
|---|---|
| `{period}` | `2026-10` |
| `{date}` | `2026-10-01` |
| `{date_compact}` | `20261001` |
| `{start}` / `{end}` | `2026-10-01` / `2026-10-31` |
| `{start_compact}` / `{end_compact}` | `20261001` / `20261031` |
| `{month}` | `2026-10` |
| `{month_compact}` | `202610` |
| `{year}` | `2026` |

## 传输方式

### `fetch`：重放页面请求模板（山西）

```json
"request": {
  "transport": "fetch",
  "method": "POST",
  "path": "/px-phbsx-retail-shop/infoPub/exportShadowPrice",
  "body": {"strName": "龙小线+龙轩线", "infoDate": "{date}"},
  "template": "/px-phbsx-retail-shop/infoPub/exportShadowPrice"
}
```

- 网关请求头（X-Token、CurrentRoute、ClientTag 等）取自页面自己发出的同一路径请求，只保存在内存。每次浏览器会话中需要人或页面先触发一次该请求（例如点一次导出），之后才能用新的请求体重放。
- `template` 默认就是 `path`。
- `query` 用于 GET 请求的查询参数。
- 可选 `max_template_age`（秒）：要求模板足够新。
- 模板还没出现时，该报表**等待**而不是阻断整省：其他报表照常采集，状态显示 `waiting_templates` 和缺哪些模板；在页面上点一次该报表的“导出”即可。
- 可选 `bootstrap`：模板没出现时改用的页面调用（`component`/`native`/`ui`），由页面自己发出同一个请求，原件照常保存，同时页面的这次请求成为模板，之后的周期回到快速重放。山西信息披露页共用同一个页面模板，`exportData()` 用页面自己的令牌把 `queryConfig.data` 发到 `exportUrl`：

  ```json
  "bootstrap": {"transport": "component", "frame": "/pxf-phbsx-infomation/riqiantongtiaofuhe",
                "open_url": "/pxf-phbsx-infomation/#/pxf-phbsx-infomation/riqiantongtiaofuhe",
                "component": "*", "match": {"exportUrl": "/px-phbsx-retail-shop/infoGrid/rqtdxtfhycExcel"},
                "set": {"date": "{date}", "queryConfig.data": {"date": "{date}"}},
                "call": "exportData", "path": "/px-phbsx-retail-shop/infoGrid/rqtdxtfhycExcel"}
  ```

  页面驱动失败（找不到组件等）只暂停该报表（`bootstrap_<原因>`）；保活报表的续期引导失败后不再重试，只等待模板。

### `component`：调用页面组件（辽宁、两省公告）

```json
"request": {
  "transport": "component",
  "method": "POST",
  "path": "/px-dif-settlement-infpubquery/pdblnReportController/pdblnReport017",
  "frame": "/pdbln/report/PdblnReport017",
  "open_url": "/pxf-dif-settlement-outnetpub/#/pxf-dif-settlement-outnetpub/pdbln/report/PdblnReport017",
  "component": "pdblnReport017",
  "call": "initData",
  "set": {"queryParam.date": "{date}", "queryParam.name": "风电"}
}
```

- 在 URL 含 `frame` 的 iframe 里查找名为 `component` 的 Vue 组件（不区分大小写），按 `set` 设置参数后调用 `call` 方法，读取它触发的、路径为 `path` 的网络响应。令牌和签名都由网站前端自己计算。
- 报表 iframe 未打开时，用 `open_url` 在页面内插入一个隐藏的同源 iframe，或用 `menu` 逐级点击左侧菜单。同一个前端应用只保留一个隐藏 iframe，换报表时改它的路由（每个应用实例都会在后台轮询网站）。打开报表时网站可能自动查询一次，这次查询计入同一次尝试。
- `match`：同名组件有多个实例时（例如每个公告栏目一个），按字段值选定唯一一个，如 `{"viewId": "<栏目 guid>"}`。`"component": "*"` 表示不限组件名、只按 `match` 找（如山西页面按 `{"queryUrl": "<查询路径>"}`）。
- `args`：调用方法时传入的参数列表。
- `set` 按书写顺序执行，可以先整体替换对象（`"queryParam": {...}`）再改其中字段。

### `native`：调用页面自带的前端函数（公告附件）

```json
"download": {
  "transport": "native",
  "frame": "/pxf-settlement-outnetpub/",
  "module": "63a1", "export": "a",
  "args": ["{attachment[id]}", null],
  "path": "/px-settlement-infpubmeex/fileService/download",
  "method": "GET"
}
```

- 通过页面的 webpack 运行时取到模块 `module` 的导出函数 `export` 并调用，读取它触发的 `path` 响应。附件下载前的 SSO 换票和签名由网站自己完成。
- 模块编号随网站版本可能变化；找不到时报 `native_module_missing`（本地故障，整省挂起等人工处理），不会误存文件。
- `component` 和 `native` 调用期间，页面自己的“另存为”链接点击和 `window.open` 被拦截，文件不会落到浏览器下载目录，也不会弹出新标签页；原件取自网络响应。

### `prepare`：调用前的准备步骤（`component` / `native`）

```json
"prepare": [
  {"component": "chHeader", "call": "setConfig", "await": true,
   "unless": {"component": "chHeader", "equals": {"marketHeader": "PHBSX"}}},
  {"wait": {"component": "chHeader", "equals": {"marketHeader": "PHBSX"}}},
  {"component": "chHeader", "emit": "sendDataToMain", "payload": {"viewId": "..."},
   "unless": {"component": "operationOrganizationQuery", "match": {"viewId": "..."}}},
  {"wait": {"component": "operationOrganizationQuery", "match": {"viewId": "..."}}},
  {"sleep": 0.5},
  {"script": "open_column_menu", "args": {"source": "...", "guid": "..."}}
]
```

| 步骤 | 作用 |
|---|---|
| `{component, match?, set?, emit?, payload?, bus?, call?, args?, await?}` | 在组件上设字段、在事件总线（默认 `$EventBus`）上发事件、调用方法（`await` 时等待其完成） |
| `{wait: 条件}` | 等到条件成立（超时报 `prepare_wait_timeout`） |
| `{sleep: 秒}` | 固定等待，最多 5 秒 |
| `{script: 名称, args?}` | 运行省份目录 `provinces/<省>/scripts/<名称>.js` 中的页面脚本 |
| `unless: 条件` | 条件已成立时跳过该步，避免每页都重新初始化 |

条件写作 `{component, match?, equals?}`：恰好找到一个匹配的组件且 `equals` 中字段全部相等。

**页面脚本**是声明式步骤表达不了时的唯一出口（例如辽宁要在加密的菜单树里找到栏目节点再打开）。每个文件是一个异步函数表达式 `async args => {...}`，出错时 `throw new Error('简短代码')`，该代码会成为故障原因。脚本随省份配置一起审阅，规格只按名称引用；`pmos <省> check` 会检查被引用的脚本是否存在。

## 公告与附件（`documents`）

三省的信息披露栏目共用同一套后台：列表接口返回 `{guid, title, operateDate, attachment: "[{id,name}]", fyear, fmonth, fday, marketId}`，附件经 `fileService/download` 下载。一个栏目写成一个规格：`request` 是分页的列表请求，`documents` 描述如何从记录里取出附件、如何下载：

```json
"period": {"kind": "snapshot"},
"request": {"transport": "component", "...": "列表请求", "pagination": {"page": "queryParam.pageInfo.pageNum", "size": "queryParam.pageInfo.pageSize", "page_size": 20, "records": "data.list", "total": "data.total"}},
"response": {"kind": "json"},
"documents": {
  "fields": {"id": "guid", "title": "title", "published": "operateDate"},
  "published_format": "epoch_ms",
  "expect": {"marketId": "PDBLN"},
  "filter": {"publishType": "公开"},
  "attachments": {"path": "attachment", "json_string": true, "id": "id", "name": "name"},
  "period": [
    {"title_regex": "(20\\d{2})年\\s*(1[0-2]|0?[1-9])月", "kind": "month"},
    {"fields": {"year": "fyear", "month": "fmonth", "day": "fday"}}
  ],
  "stop_at_known": true,
  "download": {"transport": "native", "...": "见上"},
  "download_response": {"kind": "document"}
}
```

- **列表任务**：每天一个（`snapshot` 周期），逐页取列表，每页原件归档为 `p0001`、`p0002`……；列表按发布时间倒序，`stop_at_known` 时遇到一整页都是已知记录就停止，不再翻旧页。
- `period.daily: true`：交接之后也每天列一次，文档栏目和普通名录都适用。不写时，交接后 `snapshot` 规格只播种一次。
- `business_year: 2026`：只下这一年的文件。年份取 `fyear`，其次 `businessYear`，再其次标题里第一个年份，不看发布日期。标题写了别的年份就不取；`fyear` 不符时，标题和文件名都只写这一年、`businessYear` 不矛盾也算。没写年份的不取，除非 `undated_by_published: true`：这时按发布日期算。列表页照常全部归档。
- `empty_file_settles: true`：某个文件回 0 字节时只把这个文件记成 `empty`，栏目继续。不写时整个栏目暂停。
- **附件任务**：每个附件一个任务（范围键 `f` + 文件 id 哈希），记录和附件信息存入台账 `items` 表，重启后可重建下载请求。原件归档在 `original/<栏目>/<业务周期>/<f…>/`，manifest 记录记录 id、标题、发布日期、附件名、周期来源。
- **业务周期**按 `period` 规则依次推断：标题里的“2026年9月”、记录的 fyear/fmonth/fday；都没有时记为 `pub-<发布日期>`（发布日期不是统计期）。规则 `kind` 可为 `day` `month` `year` `week` `quarter`（支持“第三季度”）和 `week_of_day`（按日期范围命名的周报，取起始日所在 ISO 周）。迁移工具里的 `TITLE_PERIODS` 是三省共用的一套规则。
- `expect` 不符说明网站数据变了，该栏目隔离；`filter` 只是筛掉不需要的记录。
- `record_only: true`：记录本身就是要取的对象（每条记录一个任务，`{record_id}` 下载详情）。
- 下载请求可用的占位符：`{attachment}`、`{attachment[id]}`、`{attachment[name]}`、`{record}`、`{record[字段]}`、`{row}`（记录按页面显示的样子，附件字段只保留这一个文件，供 `fileDownload(row)` 这类组件方法使用）、`{title}`、`{record_id}`、`{published}`、`{period}`。整串恰好是 `{名称}` 且值为对象时，传入的是对象本身。
- 适配：`sample <栏目> <日期>` 取第一页列表（有附件则 `candidate → sampled`）；`sample <栏目> <日期> --scope file` 下载最近一次样本里最新的一个附件，通过文件校验后 `sampled → verified`。

### `ui`：模拟人工填表（安徽）

```json
"request": {
  "transport": "ui",
  "frame": "infoCode=xnyzclly_r",
  "menu": ["现货市场", "省内现货市场", "市场预测信息", "新能源总出力预测(日)"],
  "fields": [
    {"kind": "date", "placeholder": "选择日期", "value": "{date}"},
    {"kind": "select", "label": "数据类型", "value": "风电总出力预测数值"}
  ],
  "action": "export"
}
```

- 依次填写 `fields`，点击“查询”（`query_button` 可改文字），等待加载结束。
- `action: "query"` 返回查询响应；`"export"` 再点“导出”（`export_button`），保存下载的文件。
- 可选 `path`：只接受该路径的查询响应。
- 一次 ui 操作可能触发多个网站请求（切换日期自动查询、查询、导出），它们一起计为一次尝试，并共用响应后间隔。
- `menu` 按完整路径（从顶部栏目到叶子）定位左侧菜单树节点，同名标签出现在不同栏目下也不会点错；叶子已是当前项时不再点击。被悬浮菜单遮挡的栏目加 `"menu_hover_exit": true`。

文章列表页（安徽公告）用另外两种动作，配合 `documents` 使用：

- `"action": "list"`：读取当前菜单下表格的文章行（标题、发布日期两列，`columns` 可改列号），用分页框的页码输入或上一页/下一页按钮翻页，返回 `{"data": {"list": [{id, title, published, page}], "total", "page", "last"}}`。`id` 是标题+日期的哈希（页面没有记录 id）。分页写 `"pagination": {"page": "page", "records": "data.list", "total": "data.total", "last": "data.last"}`。
- `"action": "record"`（`documents.download`，需要 `record_only`）：回到记录所在页（找不到时在前 5 页里找），点标题打开文章弹窗，核对标题和日期，逐个点击附件按钮（`skip_buttons` 默认排除“预览”）保存下载；没有附件时保存正文图片；都没有时保存正文文字和表格（`body.json`）。一篇文章的多个文件作为一次尝试，分别校验、分别归档（范围键后缀 `.01`、`.02`……）。只有标题的空文章报 `record_detail_unavailable`。

## 共享目录的固定响应栏目值

黑龙江的共享 JSON 快照目录可在 `source.decoder_contract.directory_ownership` 声明 `mode: "response_pinned"`，并填写 `query_model_sha256`、`configuration_path`、`response.row_field` 和 `response.column_sha256`。模型摘要取实际页面查询模型的 `canonical({"menuId": 菜单值})`；行摘要取原字段值本身的 canonical JSON。两种摘要均保留值的类型。启动前在同省所有声明此模式的规格中查重，包括本轮采集范围以外的表。

可选加 `configuration_column: {"array_path": "data", "field": "guid"}`，让每页归属由四项现场证据接起来：导航确认菜单、frame 和挂载；该次叶导航内同 frame 的配置请求已结算为 HTTP 200、业务成功，且 `data` 数组中恰好一行的 `guid` 摘要等于 `response.column_sha256`；页面调用前的 `menuId` 模型摘要吻合；目标原始行和当前解码结果的每行 `informationId` 都等于同一栏目摘要。`array_path`、`field` 写对象的点分路径；`field` 从数组的每行开始取。比较保留原值类型，两行中唯一命中可以通过，零行或多行命中不能通过。黑龙江已知配置为空的九张表拒绝启用这项声明。若已核定配置请求体的菜单字段，仍可用 `configuration_menu_field` 做额外核验。

配置原样留在实例的 `evidence/directory_configurations/<sha256>`。归属回执登记配置端点、配置来源尝试和 run、导航编号、配置请求序号、正文 SHA 和命中行的**从零起算下标**，也登记目标序号、挂载、菜单及模型摘要。每页都重新确认菜单、frame、挂载、模型和目标行。仅同一采集身份序列（包括同一扫描轮）的紧邻下一页，才可在同一进程、同次导航和原挂载内沿用上一成功页的配置回执。新配置一出现就替代旧回执；它必须先结算并通过比对才可用于发目标。重启、重新导航、frame 或挂载变化、穿插其他操作，或上一页没成功，都不能沿用。未声明 `configuration_column` 时，`response_pinned` 仍逐次重新取得配置回执。

首页沿用原生查询。第 N 页（N ≥ 2）先在当前挂载核对分页器和页长，再触发一次原生翻页。`ownership_begin` 绑定本次动作和预期分页。只有原生 `queryData` 调用当时的同一菜单模型、页码和页长均吻合，才给这次调用打临时标记。门禁在发前核对同 frame 中浏览器观测到的请求发起栈、原方法和 URL，以及该请求不透明正文的 SHA-256。放行回执登记 `query_pager` 和 `query_page_body_sha256`。缺证或正文绑定有歧义的续页候选在发前拦截，计费为零。响应页码和页长继续由解码器核对。

公共侧传入 `pinnedPager: {page, size}`，并支持本次 `call` 上的 `Symbol.for('pmos.responsePinnedDirectory.preparePage')`。黑龙江普通绑定在当前挂载查找唯一可见的 `ElPagination`，从首页或上一页状态发出一次原生 `current-change`，由该控件的监听器更新模型。这也适用于重启后直接从第 N 页续采。续页使用 Chromium 的请求发起栈关联同步调用及可追溯的异步发送，正文仍由页面原有逻辑构造及发送。

归属证明不全时，经请求账确认未发送的尝试记 `not_sent / production_directory_ownership_pending`。若目标已经发出并收全，证据失效、错页、空页、缺字段或错栏的原件按 `production_directory_ownership_pending` 隔离。认证、限流等请求保护照常生效。原发送点模式和专用端点沿用各自原契约。

旧隔离件用 `review-directory-ownership`。要按固定栏目值接纳，规格还须登记 `column_source: {"sha256": "…", "menu_field": "…", "column_field": "…"}`，指向独立审核、同时载有菜单 ID 与栏目值的配置响应。将原始 JSON 字节留在实例的 `evidence/directory_column_sources/<sha256>`；审核来源、同一菜单和端点的回执由省内审核人确认。命令核对源文件摘要和两字段，禁止用待审原件或目录记录列表作配置证据。当前同类配置的响应也会核对这两个字段。`configuration_column` 和新的在线配置留存不能替代独立来源。复核仍要求原目标有实发与 HTTP 200 回执、原件完整且当前解码契约通过；接纳不会释放旧身份。

正式驳回的共享目录快照页可在停机时用 `recollect-directory-page` 授权一次替代。若本次占用者有正式 `not_sent` 结论，请求账证明目标零发送、零计费且无在途，且没有目标原件，可用 `recollect-directory-page <源尝试> --after-unsent <替代尝试>` 和原件摘要、审批原话再授权。每个源尝试最多再授权两次。历史尝试、请求计费和每次再授权回执都保留。

对已经实发并隔离的共享目录重采续页，用 `review-directory-ownership <替代尝试> --decision accept-recollected --source-sha256 <原件摘要> --approval <批准原话>`。常驻须已停、没有未结请求。替代尝试必须仍占用原授权；目标请求恰好一笔、HTTP 200 完整结束，菜单、配置、模型和每行栏目均可复核。命令核对原生请求页码、响应页码、页长、`total`，以及与已归档前页是否连续且没有重复记录。规格摘要变化时，只允许 `source.decoder_contract` 内 `reviewed_later_page_placeholders`、`reviewed_page_two_placeholders` 的布尔值或有无发生变化；把这些差异逆推后必须复算出原授权的完整规格摘要。回执登记逐项差异、两份规格摘要、原授权和实发请求摘要、四步归属及连续性摘要。接纳为 `accepted_page`，保留原请求、驳回记录和已经使用的授权；常驻复核并复用原件，再按正常规则采集未发送的后续页。

### 暂停目录的单页取证

黑龙江已交接、启用且逐表暂停的共享分页目录可在常驻停止、无未结请求时单独取证。例如，在已经打开且菜单树就绪的综合披露页：

```sh
python -m pmos heilongjiang candidate-run --datasets HL230 --directory-evidence \
  --require-ready-portal --max-requests 16 --approval '批准的本表本轮范围和额度'
```

每轮只选一个菜单，最多点击一次本组件的原生查询按钮，只允许放行一笔首页目标。禁止翻页、菜单自动查询、邻栏目标、附件和重定向。入口资源、同源辅助请求、当次叶菜单配置和目标都使用同一总额度（硬上限 150），放行前记入独立 SQLite 账，按省响应后间隔串行。`--require-ready-portal` 预检不到当前菜单树即零放行退出；不加该参数时，允许在全路由额度内打开已登记入口。正式账本只读，逐表暂停不解除；未结的取证账需要先核对，不能用下一轮的批准直接重发。

冷入口在进入叶选择前，通过原生树逐级展开并核对目标父链；读不到目标叶时结 `pending / candidate_directory_evidence_menu_tree_not_ready`，不发目标。入口和叶阶段共用已审的披露初始化路径清单，仅放行同源主 frame 的精确 `POST`（XHR/Fetch，例如 `changeInformationTypeIdNew`、`getRollNoticeApplyData`），逐笔计入全路由额度。回执 `entry_menu_tree` 记录冷入口就绪结果，`initialization_refusals` 列出被拦的初始化请求路径、阶段、时间和原因。

实例下 `evidence/directory_inspections/<run>/` 的 `intent.json` 是批准范围，`routes.sqlite3` 记录请求序号、费用和结算结果，`receipt.json` 把菜单、两份原件及模型串起来。配置与查询分别核对浏览器发起栈、frame 和页面文档；配置响应交还页面前固定唯一可见的组件。普通目录有 `viewId` 时以它核对登记菜单，只有缺 `viewId` 时才核对唯一可见菜单树的当前节点。发前与回读时继续核对原组件、同一菜单身份依据、模型和页码。两份原件按原字节的 SHA-256 保存。回执列出配置 `data` 各行的零基位置和候选摘要、目标各行的归属摘要与位置。原件和审批只留实例私有目录；请求正文和页内字段值不写进回执。

- `rows_bound`：逐行 `informationId` 同值、只命中本次配置的一行 `guid`，也不与其他已登记表的行栏目摘要冲突。省内审核人应复算两份原件、规格和回执摘要，核对发前账、菜单、挂载、页码、配置行及目标所有行。通过后逐表声明 `response_pinned`、`configuration_column: {"array_path":"data","field":"guid"}` 和 `response: {"row_field":"informationId","column_sha256":"…"}`，保留审核引用；按正常手续放行时，首笔正式采集重新核验菜单、当次配置、发送模型与每行栏目。候选证据本身不能入正式账或补历史隔离件的独立来源。
- `empty_proved`：配置 `data=[]` 或有可唯一核对的配置行；本次首页目标原件明确 `total=0`、无行、页长相符；原组件仍可见，原生表空提示可见，表模型无行，分页器总数为 0。`data=[]` 的配置没有栏目值，不生成 `guid`。目标 `data=null` 在候选仍记 `empty_observed`，保留 `source_total=null` 和 UI 所见 0。两个候选结果只供逐表审核；启用下面的正式空态契约后，由正式尝试自己重取证据。
- `member_anchor_candidate`：`marketShowQueryZHC` 页以 `memberType` 为候选。可见组件原生模型、实际 `queryMembersDisApply` 请求、同次 `getByCondition` 的唯一配置行，以及目标每一行必须同值。请求与原生分页器也须同为首页和同页长。`informationId=null` 不代表栏目。先在四张成员表间验证该值是否能区分栏目并审核独立的成员契约；空页、同值跨菜单、缺字段或冲突继续暂停。

### 正式首页的两种空态

按表审核后，在 `source.decoder_contract.directory_ownership` 明确声明 `empty_listing`。只支持已登记的黑龙江综合披露 `operationOrganizationQuery` 快照，首页页码为 1，规格、原生模型、分页器的页长相同。现行规格没有此键时仍走原流程。

- `empty_listing: "configured_zero"`：首批 HL178、HL231、HL233、HL283。完整归属声明为 `{"mode":"response_pinned", "query_model_sha256":"…", "configuration_path":"/px-settlement-infpubquery/ipParameterConfiguration/getByConditionByPublishType", "empty_listing":"configured_zero", "configuration_column":{"array_path":"data","field":"guid"}, "response":{"row_field":"informationId","column_sha256":"…"}}`。`column_sha256` 从逐表审核过的唯一 `data[0].guid` 的 canonical JSON 计算。配置**原件**摘要用于核对文件，不可填成栏目摘要。当次配置数组必须只有这一行。该次首页目标明确返回整数 `pageNum=1`、登记的 `pageSize`、`total=0`，`list` 为 `[]` 或 `null`，并通过下述界面核验，结 `empty / directory_configured_empty`。若返回有行，则继续普通解码和逐行 `informationId` 校验；有后续页时，普通绑定重新核对配置并使用原生分页器。
- `empty_listing: "no_column_configured"`：仅 HL098、HL174、HL175、HL176、HL177、HL180、HL182、HL183、HL184。声明 `{"mode":"response_pinned", "query_model_sha256":"…", "configuration_path":"/px-settlement-infpubquery/ipParameterConfiguration/getByConditionByPublishType", "empty_listing":"no_column_configured"}`。同次配置必须明确返回 `data=[]`，首页目标必须明确返回 `data=null`，并通过界面核验，才结 `empty / no_column_configured`。这是本次菜单和账号未取得栏目配置的证据；源页码、页长和总数保留为 `null`，界面所见 0 单记。它不说明其他账号或未来也没有栏目。

正式门禁核对同一 frame 和页面文档。登记叶的原生点击发起唯一配置请求，绑定该菜单的可见组件。配置结清后核对同一挂载、`menuId` 模型和首页分页器。唯一的本组件原生查询按钮只点击一次。放行前从浏览器发起栈绑定这次点击和请求正文摘要，挡住默认查询和重复目标。响应收全后再核同一挂载和模型，要求表格空提示可见、表模型及显示行皆空、分页器总数为整数 0。首页的原生分页器可以在总数为 0 时隐藏。发前缺证且请求账证明目标未发，暂停该表并保留目标身份。实发后缺证的完整正文进隔离区。认证、限流和预算仍按原正式门禁处理。

配置正文和目标正文按原字节保存。正式尝试和目标 SHA 对应的归属回执含 `directory_empty`，记录空态依据、两份正文摘要、挂载和分页、界面空提示摘要和总数、源报告的分页值。已有待采快照沿用队列身份，以本次尝试和请求账的时间为实际观察时间。新批准的复查快照按实际采集日建档。崩溃后若尝试已记空但任务未结，核对原件和两笔正式请求账后可复用回执，无需再发。候选证据、旧 `verified_empty_listing` 和本次正式回执各自保留。

建议每周分批复查九张无栏目表，每表一次，以实际日期记录并另行批准范围和额度。可先对已暂停的表用 `candidate-run --directory-evidence` 做单表复查。若正式配置从 `[]` 变为有行，保留配置正文，目标发前以 `new_directory_column_requires_review` 暂停。省内审核人重新核实菜单、配置 `guid` 及逐行 `informationId`，在唯一栏目成立后改为有栏目的 `response_pinned` 声明，按正式流程采集。

若一次性快照已结算，复查发现栏目后可另行批准一次当天的正式窗口。确认该表在有效播种范围内，在窗口临时启用 `period.daily: true`，核对当天新增一项待采快照，完成后恢复一次性规格。已有未消费的待采任务直接按正式流程处理。旧结算保留，不自动排复查或解除暂停。

### 旧首页证据不足时另采一次快照

没有日期筛选的一次性快照须按实际采集日记录。共享目录已经登记四步归属、旧正式首页仍有隔离件或 `empty / verified_empty_listing`，且没有同次四步或独立栏目证据时，可用同实例、同交接、同现行规格的 `rows_bound` 候选回执另开一次。常驻须停、实例无阻断和未结请求、表仍暂停，由省内审核人逐表批准：

```sh
python -m pmos heilongjiang recover-directory-snapshot OLD_ATTEMPT --date YYYY-MM-DD \
  --source-sha256 OLD_ORIGINAL_SHA --evidence-run RUN --result-sha256 RESULT_SHA \
  --approval '批准的表、日期和正式采集范围'
```

命令在 owner 和 worker 锁下复核旧消费身份、请求账、原件、任务状态及新候选的意图、结果、账本和两份正文。SQLite 同一事务保留旧件 `evidence_insufficient` 的回执和新日期的 `pending`，每表只授权一次。旧任务、原件、消费及预算保持原样。候选只作授权依据，正式采集仍须用本次原生查询及续页重新取得四步归属；只能使用新日期的正式页累计 `data.total` 和去重后的 `guid`，收齐才结算。先核对回执，再按实际暂停原因逐表释放，使用原正式常驻和预算。该授权只在指定北京时间日期内发起请求；跨日尚未发送的续页暂停复核，不换日期、不自动重发。

### 成员目录的归属和翻页契约

HL287–HL290 的候选核查允许组件缺 `viewId` 或 ElTree 停在邻栏。先核登记叶及其原生点击发起的 `POST /px-settlement-infpubquery/ipParameterConfiguration/getByCondition`，在同 frame/loader 内、交还回复前固定唯一可见的组件和 DOM 根。回复后只读该组件的 `$data.queryParam.data.memberType`（无 `$data.queryParam` 时读 `queryParam`），须等于本次唯一配置行的 `memberType`，也须等于该叶已核的候选摘要。四张摘要互异；有显式菜单字段而与登记不符时拒绝。核到同一挂载和模型后才允许一次原生首页按钮；发前验证 `POST /px-settlement-infpubquery/ipMembersDisclosureNew/queryMembersDisApply` 的 `data.memberType`、`pageInfo.pageNum` 和 `pageInfo.pageSize`，回包每行必须同值。此回执只供审核，正式规格和暂停不随候选结果改变。

今后正式启用须单独审核成员页绑定及分页，不能沿用 `informationId` 规则：每页都要有当前菜单和挂载、配置唯一匹配、模型字段 `memberType`、原生请求及逐行归属的完整回执。续页用原生分页器，只认翻到第 N 页时的请求；该请求与响应的页码和页长均要一致，`data.total` 跨页一致，记录以该表已核定的稳定行 ID 去重，页序无缺口且不同记录数等于总数才能结 `saved`。空响应没有行证据，需另审同次栏目及空态。以 20 行/页计算，HL289 的 804 行是 41 页（末页 4 行）；现行规格的 1,000 只是登记页长，正式试采前仍须核实原生可用页长、回包完整性和停窗预算。

## 正式目录扫描（默认关闭）

`production_directory_scans` 和 `production_directory_files` 是省份登记表里的表 ID 名单，默认均为空。黑龙江两份名单目前都只有 `HL236`。目录派发还要求表在正式交接范围内，规格已启用并声明 `directory_scans`。附件批另需 `directory_file` 的受审契约、交接和父扫描回执。扫描使用现有正式 worker、owner、原生组件、请求间隔和实际请求预算，常规任务优先。扫描对象是目录列表页。

用 `candidate-run --inspect-navigation --inspect-attachment-controls 0 2` 核查 HL236 的指定零基行号。具有独立端点、登记了请求和响应归属规则的表可以发出一次原生查询。若打开菜单后未观察到自动查询，待菜单身份和挂载两次核对通过、页面空闲，再点一次本表组件内唯一的可用查询按钮。发前核对实际请求的栏目值并计入全路由上限。响应原件按 SHA 存在实例 `evidence/navigation_inspections/<run>/<sha256>` 下，只作为本次核查证据。响应逐行归属通过且主表和行模型可确认后，才读取控件结构、链接路径模式、参数名、属性名及其值与附件 ID 的相等结果。回执含同源判断、`target`、`download` 属性是否存在、可读点击处理函数和预计行为。`pdf_path` 只表示链接路径以 `.pdf` 结尾。实际跳转次数和响应类型待现场验证。已知下载路由在发前拦截，附件控件全程零点击、零下载、零开窗。普通 `--inspect-navigation` 仍拦截所有目录查询。

黑龙江 HL236 另有单行点击核查 `--inspect-attachment-click ROW`。当本次回执的 `--approval` 为 `可以，放行这两个请求`，才为 `/px-settlement-infpubmeex/ipMemberBrowseHistory/addOne` 和 `/px-settlement-infpubquery/ipSearchApply/readingAdd` 各留一个写入名额。必须是本次可信点击以后、调用 `window.open` 以前原生发起的同源主 frame POST XHR/Fetch，按精确 URL 核验，不跟随重定向。各自发前占用全路由额度。`attachment_file.preopen_writes.requests` 里的 `approval_ref` 指向本次候选回执的 `/approval`；写入响应只记录 HTTP、业务码和脱敏结构。详情窗口继续按完整附件引用限定一笔业务请求，最多落一份原件；`preopen_writes.outcome` 区分 `original_saved`、`open_not_called`、`opened_no_file`，文件序号与 `original.sequence` 对应。这个批准范围仅限候选核查。

下面是一条**合成示例**，用于说明字段形状。不代表任一真实页面已有这些字段或可用此页长：

```json
{
  "directory_scans": [{
    "name": "by_update",
    "generation": 1,
    "review_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "page_size": 80,
    "max_pages": 4,
    "source_page": "data.pageNum",
    "source_size": "data.pageSize",
    "wire_page_fields": ["pageInfo.pageNum", "pageInfo.pageSize"],
    "model": {"page": "pager.page", "size": "pager.size", "total": "total", "rows": "tableRows"},
    "id_fields": ["guid"],
    "order": [["operateDate", "desc", "integer"], ["guid", "asc", "text"]],
    "ignore_fields": ["displayIndex"],
    "attachment_field": "attachment",
    "set": {"query.start": "{scan_start}", "query.end": "{scan_end}", "query.order": "fixture-order"},
    "match_request_body": {"data.start": "{scan_start}", "data.end": "{scan_end}", "data.order": "fixture-order"},
    "window": {
      "basis": "update", "field": "operateDate", "row_format": "epoch_ms", "bound_format": "epoch_ms",
      "end_inclusive": true, "start": "2026-01-01", "history_end": "2027-01-01",
      "lag_days": 1, "window_days": 31, "cadence_days": 1, "overlap_days": 7, "reconcile_days": 7
    }
  }]
}
```

- `review_sha256` 指向省内受审的筛选、排序、稳定 ID、页长和请求预算证据包。它只是回执关联，填入一个 SHA 不自动证明证据成立。`set` 仅列同一原生组件上已核定的筛选/排序/固定选项模型路径。组件须能从第 1 页设档，并在活动视图中暴露实际 pager 和当前页记录，供只读取证。`model.rows` 必须与原件这一页的记录顺序一致，不能用缓存的全列表。明文请求使用精确字段匹配；已证为封装请求时可省 `wire_page_fields`，仍须在调用前核模型、回包后核实际页号/页长/总数/有序 ID，不解签名。`order` 的文本比较适用于已证明与代码顺序一致的字段；要包含稳定唯一 ID 作为决胜键，可用复合 ID。新增固定选项或不同时间口径可分别声明系列；系列中一次只产生一个待跑窗口。
- `window` 使用中国日历的半开区间。`basis` 是 `update`、`publication` 或 `business`，源响应字段可为 `date`、`epoch_ms` 或 `local_datetime`；请求边界为 `date` 或 `epoch_ms`，闭末端自动换成前一日或前一毫秒。历史按月界和 `window_days` 切分，首轮把回补截止固定在已到期日期（不超 `history_end`），完成后按步长和重叠区间追赶；`reconcile_days` 非零可轮换回看较早窗口。连续线要求从起点无缺口且只用正式完成的窗口。没有可靠原生日期条件时去掉 `window` 和日期绑定，使用 `visible_interval_days`（`0` 为本代次一次；非零定期观察），只报告当前可见范围。无分页表省去页号/页长字段；无可证源总数时仅保存所见位置，不能结算覆盖。
- 页长固定在扫描清单。`max_pages` 可在原规格上限内缩小，适合首批试点；到顶仍有缺页即标未完成。只认已受审的 `pagination.last`，有占位 `next` 的表不能把占位字段填作末页依据。多页查询两次独立收齐，逐页对比有序 ID 和内容摘要；单页仍须有确定源总数和界面对应证据。两遍一致表示本次所见一致，不证明站点有可冻结快照、历史未删改或最大页长已在现场验证。
- 保存原始字节、来源请求号、扫描 SHA、逐页位置、每条附件引用位置、版本和变更；`directory_original/` 与旧 `original/` 分开。按源字段内容 SHA 和稳定 ID 比较，回到曾见内容也记一次变化。可在 `ignore_fields` 中仅排除经核的顶层展示字段或只用于时间凭证的字段，禁止排除身份、标题、正文和附件字段。详情和原件下载不在此能力内。
- 在途扫描使用旧清单和旧档，新的页长或预算须先审查；已知漂移/缺页/截断后的恢复需新一代、更新核验回执并明确 `restart_incomplete: true`。旧失败页和回执保留，未知尝试或找不到可核原件的系列不会靠改档或开新系列重发。只读正式状态可见 `directory_scans`（最近窗口、状态、原因、页/轮、覆盖 SHA 与连续截止），没有扫描账本时不增加此项。已有启用后若页面筛选被改动，返回旧路径先走同门禁原生恢复，旧快照本身不重播。
