# HL236 一次目录扫描草案的离线证据

2026-11-26。尝试 14、15、16 各有一笔正式列表请求，`POST /px-settlement-infpubquery/ipDisclosureApply/getDataJykstzgk`，HTTP 200，均已结算。逐页核对归档字节 SHA-256，列表行的 `infoCode` 全部匹配规格中的栏目摘要。原生请求分页字段为 `pageInfo.pageNum` 和 `pageInfo.pageSize`。

| 尝试 | 页号 | 页长 | 源总数 | 行数 | 原件 SHA-256 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| 14 | 1 | 20 | 48 | 20 | `7a5af9371a912b35bb901a0bbdc00129d51c7b0f2e2ab64b4ae916d9d9e9f40b` |
| 15 | 2 | 20 | 48 | 20 | `91e2526b25d0102cff95889621a63c4632eabf81c84c5cd9efb0be17eef4bce8` |
| 16 | 3 | 20 | 48 | 8 | `236514822861e7bedd502e38918a1e076f20227852aedd5cbf8010cf7bf09ae6` |

源字段为 `data.pageNum`、`data.pageSize`、`data.total`、`data.list`。三页都通过现有解码器，末页从响应分页得到。48 个 `guid` 都是非空字符串且各不相同。首代次按每页 20 行、最多三页、`guid` 标识、`attachment` 引用、`visible_interval_days=0` 起草。三页跑两遍需要 6 笔目标请求，另计导航和准备请求。

`operateDate` 的 48 个原始值均为无时区的日期时间字符串。按原始三页的顺序逐对比较，45 处降序、1 处升序、1 处相等。解析为时间后计数相同。两处跨页相邻日期均为降序。唯一并列处的 `guid` 按文本为升序，整组三页的 `guid` 单独比较有 26 处升序、21 处降序。旧页不能证明主排序或并列决胜键。须从原生排序模型和两遍独立分页补证这两项。草案的 `order` 留空。

公共扫描器从同一已标记组件实例读取 `model` 四个点分路径。当前页面脚本会用 `queryParam.pageInfo.pageNum` 和 `queryParam.pageInfo.pageSize` 与可见 `ElPagination` 核对后调用原生查询。需现场复核响应稳定后这两个模型值与活动分页器一致。`total` 和 `rows` 的 owner 路径待核。可在同一挂载上检查 `ElPagination.total` 与唯一可见 `ElTable.store.states.data`，按原件复核当前页总数和 `guid` 顺序，再登记实际 owner 路径或只读适配字段。

草案位于 HL236 规格的 `source.directory_scan_draft`。通过上述现场核对后，补齐 `order` 和 `model`、更新本证据的摘要，再转为正式 `directory_scans`。旧尝试是普通目录采集，仅供比对。附件控件由 GATE-51 后续核查，附件批次另行登记。
