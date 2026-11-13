# 冀北 PMOS 采集适配

基线为五省合并分支 `merge/five-provinces` 的 `442b439a`。冀北使用原站市场 PHBJB。此版接入公共 Province、DatasetSpec、页面调用、响应校验及归档引擎。CLI 仅提供菜单检查与留存原件回放；旧系统仍拥有浏览器、队列和保活。

| 范围 | 此分支的能力 |
|---|---|
| JB001–JB182 | 按菜单 GUID 对照本地 dataset_catalog、adapter_registry 和 menu_bindings。固定清单含 176 个公告、4 个主体列表、1 个首页聚合、1 个独立主体服务。149 项具有留存接口路径。来源文件 SHA 在 inventory.json 中。 |
| 141 个普通菜单 | 从清单生成 138 个公告、3 个主体列表的**第一页候选**规格。原生 chAside 解密并复核菜单、市场、组件和 infoCode；预检不导航，实际执行时重验菜单再调用一次 handleNodeClick。共用传输按请求归属页面、接口和原生参数放行；响应只认被放行的请求。未匹配的 SDK 封装或表单不改走其他请求。 |
| 公告后续页 | 已保存前页的工作身份、原件/回执、原生绑定和总数与未请求的连续后继页一致时，构造页面原有 handleCurrent 调用。无父页、跨菜单/查询条件、缺失绑定或路由冲突均不构造。不会遍历日期播种任务。 |
| 列表附件 | 按父列表 SHA、公告 GUID、菜单与 fileId 重算旧身份，核对回执、字节数、文件摘要与容器。对快照内未消费的精确引用可构造 fileDownload 调用；要求页面上已打开且唯一的原生详情。请求守卫检查 GET 的 fileId。没有打开详情、恢复会话、超时重发或新建队列的入口。 |
| 特殊来源及限制 | JB091 保留后续验证的内联公告归属；JB159 按独立主体服务列表处理，限既有主体类型、20 条分页和业务成功码 0/200。两者都不生成普通菜单规格。JB001 首页聚合仅登记；30 项缺网站配置、历史保护及无证路线均不据此启用。 |

**资格**：以上是代码与离线样本验证。首屏、附件控件和分页分别有契约，不等于所有菜单、全部附件内容、主体详情或历史日期都采齐。附件重放只验证容器；列表更新时间不解释为统计日或首次发布时间。历史 review 只看到导出中的引用，不能证明其他快照中没有消费记录，不能导入派发。原 owner 的窗口清理、完整队列/跨批次去重及保活交接尚未在线验收。5 秒是冀北留存的响应结束后参考间隔，本分支不下发策略。

在本 worktree 的 `pmos/` 目录使用 Python 3.11+：

```sh
python3 -m pmos jibei check
python3 -m pmos jibei datasets
python3 -m pmos jibei review-work /controlled/rows.json --sha256 <已登记的快照SHA> --original-root /controlled/jibei --account-alias offline-reference
python3 tools/test_offline.py
node --test tests/test_jibei_menu.mjs
```

`review-work` 接受旧 work 表的冻结 JSON 数组，以及该导出引用的原件根。它不打开数据库，默认仅输出计数；加 `--records` 可看旧身份摘要、结果和阻断原因。缺失父文件、SHA 漂移或不支持的工作类型保留为未验证。不可把旧生产目录当作一个新的可执行实例。

2026-11-06 离线比对：旧工程的 `tests/fixtures/file_recovery_once/rows.json`，SHA-256 为 `6488ed234852463b11c2cf31e75deb54f4f984117f41aa84970aa3611734286b`。4 条旧记录中，JB048/JB052 共 2 页公告、1 个已保存附件容器通过核对，另 1 个仍是 pending 的已列附件引用。未复制真实原件或原始参数。公共 Engine 另用脱敏响应完成一次归档和消费防重放测试；JS 用本地对象验证页面动作，没有连接浏览器。
