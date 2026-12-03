# 综合披露共享目录归属

共享端点的目标请求可能使用密文，目录树选中、按钮点击和首包并不能证明响应属于该栏目。规格记录的是 `SHA256(canonical({"menuId": 栏目值}))`，值取自与规格菜单路径和身份摘要一致的留存菜单树、查询回执；HL081、HL082 还与稳定读的组件 `viewId` 和查询模型 `menuId` 值摘要交叉核对。逐表配置路径取自同菜单的 SHA 校验通过的配置响应与留存请求日志。`response.column_sha256` 是每行 `informationId` 的 canonical 值摘要，需与实际发前证明同时成立。历史响应没有足够证据时不登记 `response`。

试点 HL081、HL082 的 `directoryOwnership.adapter` 是省内和原生发送器的接口约定；规格登记本身不代表页面已经提供这个接口。只有经审查的原生调用链可以实现它。适配器所需接口：

- `readQueryModel()`：读取当前原生查询的 `queryParam.data`；不能用菜单树值填模型或把之前的快照当成发送模型。
- `prepareConfiguration({period, page, size})`：等本次原生配置请求结算并实际应用到同一挂载，返回 `{url, body, settled: true, mount, isCurrent}`。`body` 是配置请求的原始字节，`isCurrent()` 复核这一份配置仍在用。每一页独立核验，不复用旧证明。此阶段不发目标，不补发无依据的配置请求。
- `invoke({period, page, size, sendTarget})`：使用原生查询和序列化，在进入浏览器路由前把同一次序列化使用的 `queryModel`、最终 `url`、`body` 交给 `sendTarget`；只有其回调确认后才允许 `send` 透传这些字节。不能回放已发请求、捕获第一份密文冒充证明、重新生成密文或猜测接口。

绑定脚本最多等待 10 秒，要求模型 `data.menuId` 跟上组件 `viewId`、菜单摘要正确、配置仍有效、界面无加载遮罩。`ownership_begin` 之后持续核对同一挂载、栏目模型和配置；两个回调之间及 `ownership_request` 确认后再次验证。最终检查与原生发送在同一个 JavaScript 调用步；之后的在途结算仍由公共门禁按已绑定的 URL、字节和响应规则负责。任何缺证、变更或拒绝均不启用普通查询作为后备。

HL081、HL082 缺少可审查的实际发送器配套，当前保持暂停。其余共享目录只登记摘要，不绑定页面发送器或解除暂停。运行时不要以更换日期或任务身份的方式重发已消耗首页；正式试点需要合法的未消费采集身份。
