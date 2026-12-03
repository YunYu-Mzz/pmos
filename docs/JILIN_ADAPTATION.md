# 吉林 PMOS 适配：JL-2 分类与逐批实现

本节以 2026-11-20 的 JL-2 任务和用户对全部批次的授权为准。覆盖门户 89 个、综合查询 129 个数据候选，共 218 个。导航容器、非数据动作与 346 条静态路由不生成规格；别名入口保留独立编号，全年量不重复相加。

所有规格先保持 `candidate`。已有原件回放、页面核对与正式 attempt 是不同事实；公共 `sample` 门禁未开放，不填写虚构 attempt，不升级为 sampled/verified。

fleet 只读检查在 2026-11-20 15:20:11 返回 `unknown_session / dashboard_shell`，未确认登录有效。停止网站动作，继续离线工作；不运行 login-only、不重开侦察阶段已经跳过的请求。本阶段业务基线 874，请求增量 0；基线 SHA 存于私有 JL-2 回执。

## 传输、解析复用与周期

公告和成员列表采用 `component`，保留页面自带加密和菜单绑定；复用山西 PageHelper 容器解析。吉林现货实际为 `data.records/current/size`，新增省内纯解析器，不套用仅接受 `data.list` 的解析器。页面脚本只操作已加载的原生菜单、日期、分页和按钮；未核实的端点、组件方法或权限继续列为候选缺口。

日表按 324 天、月表按 11 个月估算；“周”菜单若页面实际为日查询，保留日查询锚点并标注周期语义待验。公告与市场主体是一次列表/当前快照，不乘 324。默认“全部”返回多选项行的，不再乘 96 时段、节点或机组数。真实选项与菜单标识只留私有证据，规格只用结构和 SHA。

## 大表优化与请求估算

日表默认包含北京时间当天。常驻按站点当次回包结算 `saved` 或 `empty`，日切时新增待采账期，已结算的任务延续原状态。对已证实发布过程中会增长的表，用 `lag_days: 1` 将常规采集推迟至次日零点，已入队的当日任务也按这个日期门槛等待。

如果在闭日前已采到部分数据，保留原件并走正式隔离审核。隔离回执将有资格的账期交给闭日后的 03:15 批次，按整天重采一次。默认结果已收全且页数符合历史证据的账期可用于取证。取证改约须提供准确的原账期。

后续页在已报告仍有数据时突然返回 `total=0`，只有正式 HTTP 200 回包完整、业务码成功、页码和页长正确，且前页原件及来源逐一核对通过时，才登记隔离。隔离保留已计费请求和异常原件，闭日后纳入每日整天重采。JL254 的 `2026-11-26` 核证提前放行需两天的正式默认结果均为 147 页、29,376 行。JL262 仍等核证日闭合。

回复 38 的大表核证要求默认的去重行数等于站点 `total`。逐选项按整行及出现次数核对，回执记录选项跨页重复的次数。原生 `point` 能与返回行对应时，逐项对照站点 `total` 与默认的对应分组行数。默认跨页重复仍转待复核，选项去重后出现默认没有的行则按选项补采。已因跨页重复进入待复核的大表可用 `stage-paged-option-proof` 重放已留存的原件和台账，再经正式发行准入。

按目前已测页大小，对能估算的非重复入口，样本密度外推为 **12,894,210 次**、纯 1 秒间隔 **149.24 天**。按每个页面已经出现的最大分页选项计算的条件情景为 **1,593,985 次 / 18.45 天**；不是全年实采结果，不含响应耗时、目录导航、鉴权、静态资源和附件下载。未测量项目另列。

吉林大表界面已出现 `[10,50,100,200]`，JL296 非空 200 行已测；其余菜单的 200 行不能只因有选项就宣称已通过。吉林尚无已核实 XLSX 导出按钮或调用证据，山西按天一次 XLSX 导出的实现仅作优化参考。登录恢复前无法继续核实导出和更大容量，因此目前不能承诺几天内补齐全年。

| 指标 | 样本总行/日 | 已测页大小 | 当前请求/日 | 已出现最大选项 | 最大选项情景/日 | 情景是否非空实测 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| JL253 机组状态 | 7,008 | 10 | 701 | 200 | 36 | 待补证 |
| JL254 日前市场断面约束及阻塞情况 | 26,592 | 10 | 2,660 | 200 | 133 | 待补证 |
| JL255 实际运行输电断面约束情况 | 25,536 | 10 | 2,554 | 200 | 128 | 待补证 |
| JL262 节点分配因子 | 3,144 | 10 | 315 | 200 | 16 | 待补证 |
| JL287 实时市场断面约束及阻塞情况 | 21,600 | 10 | 2,160 | 200 | 108 | 待补证 |
| JL291 日前市场阻塞价格 | 55,584 | 10 | 5,559 | 200 | 278 | 待补证 |
| JL292 实时市场阻塞价格 | 55,392 | 10 | 5,540 | 200 | 277 | 待补证 |
| JL293 日前市场电能量价格 | 55,584 | 10 | 5,559 | 200 | 278 | 待补证 |
| JL294 实时市场电能量价格 | 55,392 | 10 | 5,540 | 200 | 277 | 待补证 |
| JL296 日前市场母线节点价格 | 55,584 | 200 | 278 | 200 | 278 | 是 |
| JL297 实时市场母线节点价格 | 55,392 | 10 | 5,540 | 200 | 277 | 待补证 |

## 适配队列

同类先分批，每批 5～10 项。首批以两个细则为先，并纳入同一解析链的结算公告；空样本、别名和异常也完整保留。批内及逐项总表按 JL 数值排序；不沿用遍历完成顺序。

| 批次 | 类别 | 指标 | 数量 |
| --- | --- | --- | ---: |
| JL2-B01 | 两个细则与结算公告 | JL562, JL563, JL557, JL559, JL560, JL561, JL564, JL569 | 8 |
| JL2-B02 | 现货日表 | JL232, JL233, JL234, JL235, JL237, JL238, JL239, JL240, JL241, JL242 | 10 |
| JL2-B03 | 现货日表 | JL243, JL244, JL245, JL246, JL247, JL248, JL249, JL250, JL251, JL252 | 10 |
| JL2-B04 | 现货日表 | JL260, JL261, JL265, JL266, JL273, JL274, JL275, JL280, JL281 | 9 |
| JL2-B05 | 现货日表 | JL285, JL288, JL289, JL298, JL299, JL475, JL500, JL516, JL558 | 9 |
| JL2-B06 | 现货大表与节点因子 | JL253, JL254, JL255, JL262, JL287, JL291 | 6 |
| JL2-B07 | 现货大表与节点因子 | JL292, JL293, JL294, JL296, JL297, JL551 | 6 |
| JL2-B08 | 月度与快照表 | JL263, JL264, JL282, JL284, JL295, JL300, JL320 | 7 |
| JL2-B09 | 综合查询公告与附件 | JL449, JL450, JL451, JL452, JL454, JL455, JL457, JL458, JL459, JL460 | 10 |
| JL2-B10 | 综合查询公告与附件 | JL461, JL463, JL464, JL465, JL466, JL467, JL468, JL471, JL472 | 9 |
| JL2-B11 | 综合查询公告与附件 | JL473, JL474, JL476, JL477, JL478, JL479, JL483, JL484, JL485 | 9 |
| JL2-B12 | 综合查询公告与附件 | JL487, JL488, JL490, JL494, JL515, JL519, JL523, JL525, JL526 | 9 |
| JL2-B13 | 综合查询公告与附件 | JL527, JL529, JL530, JL531, JL532, JL534, JL535, JL536, JL537 | 9 |
| JL2-B14 | 综合查询公告与附件 | JL538, JL539, JL540, JL541, JL554, JL565, JL566, JL568, JL570 | 9 |
| JL2-B15 | 综合查询公告与附件 | JL572, JL573, JL574, JL576, JL579, JL581, JL582, JL584, JL585 | 9 |
| JL2-B16 | 成员与机构快照 | JL588, JL589, JL591, JL592, JL593, JL594, JL595, JL596, JL597 | 9 |
| JL2-B17 | 抽样为空的菜单 | JL225, JL226, JL227, JL236, JL256, JL257, JL258, JL259, JL267 | 9 |
| JL2-B18 | 抽样为空的菜单 | JL268, JL269, JL270, JL271, JL272, JL276, JL277, JL278 | 8 |
| JL2-B19 | 抽样为空的菜单 | JL279, JL283, JL286, JL290, JL304, JL306, JL307, JL318 | 8 |
| JL2-B20 | 抽样为空的菜单 | JL456, JL496, JL520, JL521, JL552, JL567, JL577, JL578 | 8 |
| JL2-B21 | 门户和综合查询别名 | JL480, JL481, JL486, JL491, JL492, JL493, JL495, JL497, JL498 | 9 |
| JL2-B22 | 门户和综合查询别名 | JL499, JL501, JL502, JL504, JL505, JL506, JL507, JL508, JL509 | 9 |
| JL2-B23 | 门户和综合查询别名 | JL510, JL511, JL512, JL513, JL514, JL517, JL518, JL543, JL544 | 9 |
| JL2-B24 | 门户和综合查询别名 | JL545, JL546, JL547, JL548, JL549, JL550, JL553, JL555 | 8 |
| JL2-B25 | 异常与未验证候选 | JL228, JL231, JL301, JL303, JL305, JL312 | 6 |
| JL2-B26 | 异常与未验证候选 | JL313, JL314, JL315, JL316, JL317, JL319 | 6 |

## 逐项分类与成本

完整结构在 `provinces/jilin/adaptation_plan.json`。下面逐项列出周期、分页、格式、复用和条件请求数；别名成本为其源入口成本，合计时排除别名。

| 指标 | 批次 | 传输 / 解析 | 周期 / scopes | 分页 / 格式 | 条件请求数 / 间隔天 | 别名 / 缺口 |
| --- | --- | --- | --- | --- | --- | --- |
| JL225 获取披露信息 | JL2-B17 | component / pagehelper | snapshot / 原生默认全部 | 20 / json | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL226 延期披露公示 | JL2-B17 | component / pagehelper | snapshot / 原生默认全部 | 10 / json | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL227 临时信息 | JL2-B17 | component / pagehelper | snapshot / 原生默认全部 | 10 / json | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL228 自主信息披露 | JL2-B25 | component / unresolved | snapshot / 原生默认全部 | 待测 / json | 待测 | candidate；补边界与正式 attempt |
| JL231 系统负荷预测（日） | JL2-B25 | component / unresolved | snapshot / 原生默认全部 | 待测 / json | 待测 | candidate；补边界与正式 attempt |
| JL232 联络线预计划 | JL2-B02 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL233 新能源预测总出力（风电光伏) | JL2-B02 | component / mybatis | day / 原生默认全部 | 10 / json | 6,480 / 0.0750 | candidate；补边界与正式 attempt |
| JL234 省内关键断面可用容量 | JL2-B02 | component / mybatis | day / 原生默认全部 | 10 / json | 3,888 / 0.0450 | candidate；补边界与正式 attempt |
| JL235 日前市场正负备用 | JL2-B02 | component / mybatis | day / 原生默认全部 | 10 / json | 6,480 / 0.0750 | candidate；补边界与正式 attempt |
| JL236 发电机组检修总容量 | JL2-B17 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL237 必开必停机组名单 | JL2-B02 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL238 发电总出力信息 | JL2-B02 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL239 非市场化机组发电总出力信息 | JL2-B02 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL240 发输变电设备检修计划信息 | JL2-B02 | component / mybatis | day / 原生默认全部 | 10 / json | 972 / 0.0112 | candidate；补边界与正式 attempt |
| JL241 省间联络线输电情况 | JL2-B02 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL242 系统实际负荷信息 | JL2-B02 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL243 水电（含抽蓄）总出力信息 | JL2-B03 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL244 新能源总出力信息 | JL2-B03 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL245 重要通道实际输电情况 | JL2-B03 | component / mybatis | day / 原生默认全部 | 10 / json | 43,740 / 0.5062 | candidate；补边界与正式 attempt |
| JL246 发电总出力预测信息 | JL2-B03 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL247 非市场化机组总出力预测信息 | JL2-B03 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL248 电力电量供需平衡预测信息 | JL2-B03 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL249 日前市场成交均价及电量 | JL2-B03 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL250 调频辅助服务需求总量 | JL2-B03 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL251 重要线路与变压器平均潮流 | JL2-B03 | component / mybatis | day / 原生默认全部 | 10 / json | 5,832 / 0.0675 | candidate；补边界与正式 attempt |
| JL252 系统备用信息 | JL2-B03 | component / mybatis | day / 原生默认全部 | 10 / json | 6,480 / 0.0750 | candidate；补边界与正式 attempt |
| JL253 机组状态 | JL2-B06 | component / mybatis | day / 原生默认全部 | 10 / json | 227,124 / 2.6287 | candidate；补边界与正式 attempt |
| JL254 日前市场断面约束及阻塞情况 | JL2-B06 | component / mybatis | day / 原生默认全部 | 10 / json | 861,840 / 9.9750 | candidate；补边界与正式 attempt |
| JL255 实际运行输电断面约束情况 | JL2-B06 | component / mybatis | day / 原生默认全部 | 10 / json | 827,496 / 9.5775 | candidate；补边界与正式 attempt |
| JL256 获利回收费用 | JL2-B17 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL257 限高限低考核费用 | JL2-B17 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL258 发电能力变更考核费用 | JL2-B17 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL259 机组必开必停补偿费用 | JL2-B17 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL260 开停机不满最小约束时间机组名单 | JL2-B04 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL261 日前现货市场申报出清信息 | JL2-B04 | component / mybatis | day / 原生默认全部 | 10 / json | 28,188 / 0.3262 | candidate；补边界与正式 attempt |
| JL262 节点分配因子 | JL2-B06 | component / mybatis | day / 原生默认全部 | 10 / json | 102,060 / 1.1812 | candidate；补边界与正式 attempt |
| JL263 系统负荷预测（月） | JL2-B08 | component / mybatis | month / 原生默认全部 | 10 / json | 11 / 0.0001 | candidate；补边界与正式 attempt |
| JL264 上月系统负荷月实际最大负荷 | JL2-B08 | component / mybatis | month / 原生默认全部 | 10 / json | 11 / 0.0001 | candidate；补边界与正式 attempt |
| JL265 系统负荷预测（周） | JL2-B04 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL266 具备参与调频市场的机组名单 | JL2-B04 | component / mybatis | day / 原生默认全部 | 10 / json | 4,212 / 0.0487 | candidate；补边界与正式 attempt |
| JL267 调频申报范围 | JL2-B17 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL268 机组启动补偿费用 | JL2-B18 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL269 调频补偿费用 | JL2-B18 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL270 新能源超额获利回收费用 | JL2-B18 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL271 新能源场站短期功率预测 | JL2-B18 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL272 新能源场站超短期功率预测 | JL2-B18 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL273 新能源总出力预测（周） | JL2-B04 | component / mybatis | day / 原生默认全部 | 10 / json | 6,480 / 0.0750 | candidate；补边界与正式 attempt |
| JL274 实时省间联络线输电曲线预测 | JL2-B04 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL275 调频申报信息 | JL2-B04 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL276 日前发电计划24点 | JL2-B18 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL277 实时发电计划24点 | JL2-B18 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL278 日前发电预计划 | JL2-B18 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL279 日前调频出清结果 | JL2-B19 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL280 日前水电（含抽蓄）总出力预测 | JL2-B04 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL281 周前水电（含抽蓄）总出力预测 | JL2-B04 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL282 中长期安全校核及原因 | JL2-B08 | component / mybatis | snapshot / 原生默认全部 | 10 / json | 75 / 0.0009 | candidate；补边界与正式 attempt |
| JL283 实时市场发电计划 | JL2-B19 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL284 现货披露价格 | JL2-B08 | component / mybatis | day / 原生默认全部 | 10 / json | 972 / 0.0112 | candidate；补边界与正式 attempt |
| JL285 调频市场平均中标价格 | JL2-B05 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | candidate；补边界与正式 attempt |
| JL286 实时调频出清结果 | JL2-B19 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL287 实时市场断面约束及阻塞情况 | JL2-B06 | component / mybatis | day / 原生默认全部 | 10 / json | 699,840 / 8.1000 | candidate；补边界与正式 attempt |
| JL288 市场干预披露 | JL2-B05 | component / mybatis | day / 原生默认全部 | 10 / json | 648 / 0.0075 | candidate；补边界与正式 attempt |
| JL289 机组非停披露 | JL2-B05 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL290 重要线路停运披露 | JL2-B19 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL291 日前市场阻塞价格 | JL2-B06 | component / mybatis | day / 原生默认全部 | 10 / json | 1,801,116 / 20.8462 | candidate；补边界与正式 attempt |
| JL292 实时市场阻塞价格 | JL2-B07 | component / mybatis | day / 原生默认全部 | 10 / json | 1,794,960 / 20.7750 | candidate；补边界与正式 attempt |
| JL293 日前市场电能量价格 | JL2-B07 | component / mybatis | day / 原生默认全部 | 10 / json | 1,801,116 / 20.8462 | candidate；补边界与正式 attempt |
| JL294 实时市场电能量价格 | JL2-B07 | component / mybatis | day / 原生默认全部 | 10 / json | 1,794,960 / 20.7750 | candidate；补边界与正式 attempt |
| JL295 电网负荷总体情况 | JL2-B08 | component / mybatis | month / 原生默认全部 | 10 / json | 11 / 0.0001 | candidate；补边界与正式 attempt |
| JL296 日前市场母线节点价格 | JL2-B07 | component / mybatis | day / 原生默认全部 | 200 / json | 90,072 / 1.0425 | candidate；补边界与正式 attempt |
| JL297 实时市场母线节点价格 | JL2-B07 | component / mybatis | day / 原生默认全部 | 10 / json | 1,794,960 / 20.7750 | candidate；补边界与正式 attempt |
| JL298 辅助服务费分摊 | JL2-B05 | component / mybatis | day / 原生默认全部 | 10 / json | 972 / 0.0112 | candidate；补边界与正式 attempt |
| JL299 实时现货市场申报、出清信息 | JL2-B05 | component / mybatis | day / 原生默认全部 | 10 / json | 28,188 / 0.3262 | candidate；补边界与正式 attempt |
| JL300 气象数据 | JL2-B08 | component / mybatis | snapshot / 原生默认全部 | 10 / json | 7 / 0.0001 | candidate；补边界与正式 attempt |
| JL301 一屏可视 | JL2-B25 | component / unresolved | snapshot / 原生默认全部 | 待测 / json | 待测 | candidate；补边界与正式 attempt |
| JL303 市场主体公开信息 | JL2-B25 | component / unresolved | snapshot / 原生默认全部 | 待测 / json | 待测 | candidate；补边界与正式 attempt |
| JL304 基础运营信息 | JL2-B19 | component / pagehelper | month / 原生默认全部 | 20 / json | 11 / 0.0001 | candidate；补边界与正式 attempt |
| JL305 实时信息 | JL2-B25 | component / unresolved | snapshot / 原生默认全部 | 待测 / json | 待测 | candidate；补边界与正式 attempt |
| JL306 定期报告 | JL2-B19 | component / pagehelper | snapshot / 原生默认全部 | 10 / json | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL307 临时信息 | JL2-B19 | component / pagehelper | snapshot / 原生默认全部 | 10 / json | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL312 交易电量完成情况 | JL2-B25 | component / unresolved | snapshot / 原生默认全部 | 待测 / json | 待测 | candidate；补边界与正式 attempt |
| JL313 公开企业基本信息 | JL2-B26 | component / unresolved | snapshot / 原生默认全部 | 待测 / json | 待测 | candidate；补边界与正式 attempt |
| JL314 配售电企业补充信息 | JL2-B26 | component / unresolved | snapshot / 原生默认全部 | 待测 / json | 待测 | candidate；补边界与正式 attempt |
| JL315 从业人员情况 | JL2-B26 | component / unresolved | snapshot / 原生默认全部 | 待测 / json | 待测 | candidate；补边界与正式 attempt |
| JL316 关联企业信息 | JL2-B26 | component / unresolved | snapshot / 原生默认全部 | 待测 / json | 待测 | candidate；补边界与正式 attempt |
| JL317 新能源弃电信息披露 | JL2-B26 | component / unresolved | snapshot / 原生默认全部 | 待测 / json | 待测 | candidate；补边界与正式 attempt |
| JL318 电力用户历史用电信息 | JL2-B19 | component / pagehelper | month / 原生默认全部 | 10 / json | 11 / 0.0001 | candidate；补边界与正式 attempt |
| JL319 售电公司综合信息 | JL2-B26 | component / unresolved | snapshot / 原生默认全部 | 待测 / json | 待测 | candidate；补边界与正式 attempt |
| JL320 注册公示 | JL2-B08 | component / pagehelper | snapshot / 原生默认全部 | 6 / json | 48 / 0.0005 | candidate；补边界与正式 attempt |
| JL449 电力市场相关法律法规、政策文件 | JL2-B09 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL450 电力市场规则或细则 | JL2-B09 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL451 政府定价信息 | JL2-B09 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL452 交易收费标准 | JL2-B09 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL454 负荷预测方法和流程 | JL2-B09 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL455 辅助服务需求计算方法 | JL2-B09 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL456 辅助服务调用原则 | JL2-B20 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL457 电网安全校核规范 | JL2-B09 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL458 市场经营主体注册流程 | JL2-B09 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL459 争议解决流程 | JL2-B09 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL460 电力市场服务指南 | JL2-B09 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL461 数据通信格式规范 | JL2-B10 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL463 发电机组装机及发电总体情况 | JL2-B10 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL464 全社会及分产业用电量信息 | JL2-B10 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL465 年度供需实际情况 | JL2-B10 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL466 输变电设备建设、投产规模 | JL2-B10 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL467 电源送出工程建设、投产计划 | JL2-B10 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL468 电网主要网络通道示意图 | JL2-B10 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL471 发输变电设备投产、退役计划（年） | JL2-B10 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL472 发输变电设备投产、退役计划（月） | JL2-B10 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL473 发输变电设备检修计划（年） | JL2-B11 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL474 发输变电设备检修计划（月） | JL2-B11 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL475 发输变电设备检修计划（日） | JL2-B05 | component / mybatis | day / 原生默认全部 | 10 / json | 972 / 0.0112 | candidate；补边界与正式 attempt |
| JL476 省内关键输电断面可用容量（年） | JL2-B11 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL477 省内关键输电断面可用容量（月） | JL2-B11 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL478 省内关键输电断面可用容量（周） | JL2-B11 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL479 新增必开必停机组名单 | JL2-B11 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL480 必开必停机组名单及总容量 | JL2-B21 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | JL237 |
| JL481 开停机不满最小约束时间机组名单 | JL2-B21 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | JL260 |
| JL483 市场出清模块算法及运行参数 | JL2-B11 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL484 价格限值 | JL2-B11 | component / publication | snapshot / 原生默认全部 | 20 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL485 约束松弛惩罚因子 | JL2-B11 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL486 节点分配因子 | JL2-B21 | component / mybatis | day / 原生默认全部 | 10 / json | 102,060 / 1.1812 | JL262 |
| JL487 节点分配因子确定方法 | JL2-B12 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL488 节点及分区划分依据和详细数据 | JL2-B12 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL490 年度电力电量供需预测 | JL2-B12 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL491 系统负荷预测（月） | JL2-B21 | component / mybatis | month / 原生默认全部 | 10 / json | 11 / 0.0001 | JL263 |
| JL492 系统负荷预测（周） | JL2-B21 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | JL265 |
| JL493 系统负荷预测（日） | JL2-B21 | component / unresolved | snapshot / 原生默认全部 | 待测 / json | 待测 | JL231 |
| JL494 电力电量供需平衡预测（月） | JL2-B12 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL495 电力电量供需平衡预测（日） | JL2-B21 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | JL248 |
| JL496 省间联络线输电曲线预测 | JL2-B20 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL497 发电总出力预测 | JL2-B21 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | JL246 |
| JL498 非市场机组总出力预测 | JL2-B21 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | JL247 |
| JL499 新能源总出力预测（周） | JL2-B22 | component / mybatis | day / 原生默认全部 | 10 / json | 6,480 / 0.0750 | JL273 |
| JL500 新能源总出力预测（日） | JL2-B05 | component / mybatis | day / 原生默认全部 | 10 / json | 6,480 / 0.0750 | candidate；补边界与正式 attempt |
| JL501 水电（含抽蓄）总出力预测（周） | JL2-B22 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | JL281 |
| JL502 水电（含抽蓄）总出力预测（日） | JL2-B22 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | JL280 |
| JL504 机组状态 | JL2-B22 | component / mybatis | day / 原生默认全部 | 10 / json | 227,124 / 2.6287 | JL253 |
| JL505 发电总出力 | JL2-B22 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | JL238 |
| JL506 非市场机组总出力 | JL2-B22 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | JL239 |
| JL507 新能源总出力 | JL2-B22 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | JL244 |
| JL508 水电（含抽蓄）总出力 | JL2-B22 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | JL243 |
| JL509 实际负荷 | JL2-B22 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | JL242 |
| JL510 系统备用信息 | JL2-B23 | component / mybatis | day / 原生默认全部 | 10 / json | 6,480 / 0.0750 | JL252 |
| JL511 重要通道实际输电情况 | JL2-B23 | component / mybatis | day / 原生默认全部 | 10 / json | 43,740 / 0.5062 | JL245 |
| JL512 实际运行输电断面约束情况 | JL2-B23 | component / mybatis | day / 原生默认全部 | 10 / json | 827,496 / 9.5775 | JL255 |
| JL513 省间联络线输电情况 | JL2-B23 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | JL241 |
| JL514 重要线路与变压器平均潮流 | JL2-B23 | component / mybatis | day / 原生默认全部 | 10 / json | 5,832 / 0.0675 | JL251 |
| JL515 发输变电设备检修计划执行情况（月） | JL2-B12 | component / publication | snapshot / 原生默认全部 | 100 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL516 发输变电设备检修计划执行情况（日） | JL2-B05 | component / mybatis | day / 原生默认全部 | 10 / json | 972 / 0.0112 | candidate；补边界与正式 attempt |
| JL517 重要线路实际停运情况 | JL2-B23 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | JL290 |
| JL518 发电机组非停情况 | JL2-B23 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | JL289 |
| JL519 电网负荷总体情况 | JL2-B12 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL520 省间联络线输电容量分配结果 | JL2-B20 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL521 省间联络线输电容量预留 | JL2-B20 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL523 电力市场运行情况 | JL2-B12 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL525 市场信息披露报告（季） | JL2-B12 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL526 市场信息披露报告（月） | JL2-B12 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL527 电网代理购电信息 | JL2-B13 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL529 退市市场经营主体名单 | JL2-B13 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL530 发电机组转商情况 | JL2-B13 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL531 到期未取得电力业务许可证主体名单 | JL2-B13 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL532 市场主体注册注销变更公示 | JL2-B13 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL534 交易日历 | JL2-B13 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL535 交易公告 | JL2-B13 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL536 交易总体情况（交易） | JL2-B13 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL537 交易总体情况（调度） | JL2-B13 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL538 售电公司履约保障凭证情况 | JL2-B14 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL539 中长期交易申报及成交情况 | JL2-B14 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL540 绿电交易申报及成交情况 | JL2-B14 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL541 中长期交易安全校核及原因 | JL2-B14 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL543 日前市场阻塞价格 | JL2-B23 | component / mybatis | day / 原生默认全部 | 10 / json | 1,801,116 / 20.8462 | JL291 |
| JL544 实时市场阻塞价格 | JL2-B23 | component / mybatis | day / 原生默认全部 | 10 / json | 1,794,960 / 20.7750 | JL292 |
| JL545 日前市场电能量价格 | JL2-B24 | component / mybatis | day / 原生默认全部 | 10 / json | 1,801,116 / 20.8462 | JL293 |
| JL546 实时市场电能量价格 | JL2-B24 | component / mybatis | day / 原生默认全部 | 10 / json | 1,794,960 / 20.7750 | JL294 |
| JL547 日前市场母线节点价格 | JL2-B24 | component / mybatis | day / 原生默认全部 | 200 / json | 90,072 / 1.0425 | JL296 |
| JL548 实时市场母线节点价格 | JL2-B24 | component / mybatis | day / 原生默认全部 | 10 / json | 1,794,960 / 20.7750 | JL297 |
| JL549 日前现货市场申报、出清信息 | JL2-B24 | component / mybatis | day / 原生默认全部 | 10 / json | 28,188 / 0.3262 | JL261 |
| JL550 实时现货市场申报、出清信息 | JL2-B24 | component / mybatis | day / 原生默认全部 | 10 / json | 28,188 / 0.3262 | JL299 |
| JL551 日前、实时市场各时段出清的断面约束及阻塞情况 | JL2-B07 | component / mybatis | day / 原生默认全部 | 10 / json | 886,464 / 10.2600 | candidate；补边界与正式 attempt |
| JL552 平衡市场交易电量、价格 | JL2-B20 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL553 辅助服务需求总量 | JL2-B24 | component / mybatis | day / 原生默认全部 | 10 / json | 3,240 / 0.0375 | JL250 |
| JL554 辅助服务市场主体情况 | JL2-B14 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL555 辅助服务市场申报、出清信息 | JL2-B24 | component / mybatis | day / 原生默认全部 | 10 / json | 324 / 0.0037 | JL275 |
| JL557 结算总体情况及分类构成情况（月） | JL2-B01 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL558 结算总体情况及分类构成情况（日） | JL2-B05 | component / mybatis | day / 原生默认全部 | 20 / json | 324 / 0.0037 | candidate；补边界与正式 attempt |
| JL559 售电公司结算总体情况 | JL2-B01 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL560 绿电交易结算情况 | JL2-B01 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL561 偏差考核情况 | JL2-B01 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL562 电力并网运行管理考核和返还明细 | JL2-B01 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL563 电力辅助服务考核、补偿和分摊明细 | JL2-B01 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL564 不平衡资金构成、分摊和分享情况 | JL2-B01 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL565 市场经营主体电费违约总体情况 | JL2-B14 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL566 需求响应执行情况 | JL2-B14 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL567 再调度费用及明细 | JL2-B20 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL568 现货市场运行情况 | JL2-B14 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL569 省间交易结算情况 | JL2-B01 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL570 到户均价 | JL2-B14 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL572 市场经营主体电力交易信用信息 | JL2-B15 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL573 售电公司违约情况 | JL2-B15 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL574 违规行为通报及市场干预情况 | JL2-B15 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL576 市场暂停、中止、重新启动情况（交易） | JL2-B15 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL577 市场暂停、中止、重新启动情况（调度） | JL2-B20 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL578 市场干预情况原始日志（交易） | JL2-B20 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL579 市场干预情况原始日志（调度） | JL2-B15 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL581 其他信息公众 | JL2-B15 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL582 其他信息公开 | JL2-B15 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL584 结算相关信息 | JL2-B15 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL585 公开信息 | JL2-B15 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL588 交易机构基本信息 | JL2-B16 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL589 交易机构经审计的收支总体情况 | JL2-B16 | component / publication | snapshot / 原生默认全部 | 1000 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL591 基本信息 | JL2-B16 | component / publication | snapshot / 原生默认全部 | 20 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL592 关联信息 | JL2-B16 | component / publication | snapshot / 原生默认全部 | 20 / json+pdf_or_document | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL593 电力业务许可证 | JL2-B16 | component / licence | snapshot / 原生默认全部 | 20 / json | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL594 发电企业信息 | JL2-B16 | component / members | snapshot / 原生默认全部 | 20 / json | 21 / 0.0002 | candidate；补边界与正式 attempt |
| JL595 售电公司信息 | JL2-B16 | component / members | snapshot / 原生默认全部 | 20 / json | 9 / 0.0001 | candidate；补边界与正式 attempt |
| JL596 电力用户信息 | JL2-B16 | component / members | snapshot / 原生默认全部 | 20 / json | 1 / 0.0000 | candidate；补边界与正式 attempt |
| JL597 新型主体信息 | JL2-B16 | component / members | snapshot / 原生默认全部 | 20 / json | 1 / 0.0000 | candidate；补边界与正式 attempt |

## JL-2 批次实现与核对记录

分类提交先于代码。每批记录完整测试数、原件 SHA、配对截图、核对范围和缺口。后续边界采样必须来自新发布目录并走原 ObserveGate；未登录期间保持 0 个新增业务请求。

### JL2-B01 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`99027a30ec429578b510ce901ab59f197b9a1bd93cee1ffcf16aa60ebd1c809f`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL557 结算总体情况及分类构成情况（月） | component / publication_page | candidate | `e71c35bd9522958b7e122ec7f02c8b55ad916ccf2dc98fdf93c1a798a619632f` | `4eac2db31ad3abc3d5b45622c036b24e3aff34bfb96f9d158a8e1d8ee5341023`, `481b3a6cc4f8c8ac8c84585868b3f8f1d540bfb9779ffea6506f9996897f30f9` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL559 售电公司结算总体情况 | component / publication_page | candidate | `2b9319d104252815e96b08d82956e19eb366fa4121b59b5d1bfcf98070752ecb` | `134f83077d3fe7788ddb785703ee4f531ca051b0df3c38329bbfcc1a43a196df`, `07c4173c46d1ddce79ec10684d6da14c7f564c69389547f9b91f919cc946c997` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL560 绿电交易结算情况 | component / publication_page | candidate | `95721136e619cd5de2f15406b4535104608aa5de7f0a7cf80e4fb8c4eb57f879` | `18379fae825bd4c3d53f6161ca67ef883e9e30e33988e76e8d95cde0f571bafa`, `baa4836601b2d8b6cfd8476a7899b46c19cfac92bbcf6c60bb068c44ca0cf980` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL561 偏差考核情况 | component / publication_page | candidate | `d32cb4760c60e0c136ecb40d5d17c1821f219dbaf404923ece9e424e852d76a1` | `99a6d6e0820982568853a8e5709858c26219e5bf04039fa85dc0f595edf6b9fb`, `6daf179432a2b7f5eec63ae1511fe596a056da05441f2bb0b58085aefe323bd3` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL562 电力并网运行管理考核和返还明细 | component / publication_page | candidate | `c506fdc7a1ee05d11134d04c621cad8a8e2341a3ce56a1aa66dfe3a10f37b573` | `97f7d72bcfa51a07e6976789f95203360d4bebcecd1a8b795014c2790fafb8d2`, `c8d407edcd49aaca8704357e9d4c2756dc7a68da0e4a05b49d85b8f420811b14` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL563 电力辅助服务考核、补偿和分摊明细 | component / publication_page | candidate | `bd3f93c8e5f34cd40e4d4f58ec46647e390ccbef4fb3cb8a8fb05642d5c24378` | `b7bd8e63a0aec799492125ea9ceedf0d6e876a9df20f6a2b74fb537177dbbd30`, `fc6fc4c50116c967e416760955f91ccc5cf345a61cb003b6620050191c2eb9c1` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL564 不平衡资金构成、分摊和分享情况 | component / publication_page | candidate | `b01fef53d83a849a35aea2a985fd9a0f553840dcca6a82c14e8ec1b1e3b53bff` | `3c17eb925d79b51d897228380d3aa3630498ebc0bd1631246d8a240c58463ac5`, `947e456751f69600e2ea3d3932482d72c2116119f94ef46502b4d13d67bbf7f7` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL569 省间交易结算情况 | component / publication_page | candidate | `c434d3a292dee36952c3ce50271eb959ac98862ffbd2ff989589b520f930bab6` | `bcba34333b5d346d69087e0bc346e201bcb29f8590d8aefdd2988ebb07bab953`, `323000ec36806b8b2b85dd04c37835583fbc8c7fba8db9fac9bc077cbd04c5ea` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B02 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`f1b947d2ee170e1842550d42b3e55faaba15004df9738302f14a54d0621b17c6`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL232 联络线预计划 | component / mybatis_page | candidate | `f881bd55d6f357c354f99e3ba07a54b44a4e93c58a86babc9ae946db5a1a4ca9`, `317008d9f18a8301398d0d727341327291e5b3cb737b512608ba7071a37eb920`, `e865effaaa2dba199fe3291e72af1c8460bd4b431db5704e6c40aff841898498` | `913abef7d123acaf81dbce0607ecb3987c1540e959c2f67716b2b897fd03b89d`, `65e2a95c99a2299770f2fc1835c7a3821b86bd891cad622e584c31d3e5557693` | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL233 新能源预测总出力（风电光伏) | component / mybatis_page | candidate | `0fa611448e1e01fc03795771293942a49936658a373a16e10072f5a7bd76008a`, `05e06226b76b70279dffcb9c19fd9d45f5252168c538de01bb6a3125817d6cd9`, `bb7042f90cf61bd361fa6cc8b4f0b7a66a78f9805e0e403accf0d571399685c0` | `0fa20fd8a2e1c39a79c35a8ff8f345f15311c9ec3a2f3b0c9c32749a73ddc4dd`, `b4d20c0879a1cc318e0ccac2cddaec9a431d0b6e046ee14187dfa4d97a28b16a` | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL234 省内关键断面可用容量 | component / mybatis_page | candidate | `200c736e1b5cb6bffb6a7638532a6fdf6224dac717504a0725097c0547bbc3bb`, `f2241cf206984146b9d0cd1b830aa4bbec4d0be73977101b7868d99771e859a7`, `a36d4b40695d4ff23940e85ea62c2ccb21110a59abe670e1da5ff65fb52d21d1` | `8d74f53b7fbc0f22721af7bc88ecee6348eaab1d61ea185e89b8829b3b180cd4`, `ba2607b3a8078592848364fa0e19380b260fae861f2056e232611ab01f488419` | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL235 日前市场正负备用 | component / mybatis_page | candidate | `030229bc87d36b92d30435a113f4a20278423ea6932e864cef26bff25606c88a`, `69227c590959008fa41407818e81c15733d1eebbccf9a95da03a49a7d9cb4cad`, `568690ba85829aa6d6e2a7d76ba95c62df80553e8d5d995d880f745cd1ccc0c9` | `f9e54f26aaddce6d1ac08d07e64dcd0f50aef762edaa646dd3bd93aa6bbc793a`, `7e5ae16158ed3d3ffad67ca058b5edd2bf4505d0a00accf9f6f669d0c089833a` | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL237 必开必停机组名单 | component / mybatis_page | candidate | `ddda97b92ab9f207d69b679dfac97422989132d4b95317e6f25249ef8de7c3b4`, `2f9ae0511d207a7e4d3d3e333f777b8af1ac1d3dd97ee912327b6fb55d5729ed` | `48e2623d45a5d76c88da6b5b9f670df00f4deb33fe1691d012e2e06814c23550`, `35a0eea669792f0cc6caebc1a60d123cea4d5da6296a7daa5b7db5d4d1bb4712` | 2份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL238 发电总出力信息 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `5e8fd1ef5354348e41cf3030bdce13beee8659437bc9710ce168b871da943fce`, `1fc1b50380bc6dec717556638609deeaf98ef11a2e64b78e011e67be4d1b7455` | `33967d50aa9ed8b4a8b01201059cd7b712ed82956f685ea649a3f142f07a3cd9`, `d8e7589318803ba09a56622664f24104d1b2684399e1f4cd0159dd83673d7955` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL239 非市场化机组发电总出力信息 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `c47fc157b227d1d06f609d742840984844a2b9b36a1c981680e1b1dde6468e39`, `34142bd34a2e091b17d3ebf48279004eb540e034f2a9ff2ad307369ccf0dd703` | `e557b48a97cb2dfcc4677e2c1336ba81f0dcc984d8b198291e4ba327438d169d`, `d8e7589318803ba09a56622664f24104d1b2684399e1f4cd0159dd83673d7955` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL240 发输变电设备检修计划信息 | component / mybatis_page | candidate | `660e16b652254df992bf554e92c8d788c58177015916d7c7145f9ac18c0a31af`, `618d42498573bc4c8d77cc06fd2f52e2680be8a8cd799247fd9d6214c4f1fdaa`, `b80f54ccadaa4a2f8130e70e364c84e36764122768dc023504ecbff6b0f361f3` | `775ac46a82a9f52bafeb912a93fe21a4e4d76216d855ff8b0e642e1d8f93b4a4`, `c3e76f6d9eefedcc7a0ea8b507a3b064a3b83ef51c1643b6d52aacbbed23f24a` | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL241 省间联络线输电情况 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `0786e414c167632b0614e6677eee764f9c26fc7a10e4c9923abe31a225ed976b`, `189860a51806b8c144a345ea281164b8a670e1cba49d206ddc2bff49c240c28b` | `d2befab355b020c7fbbdb1332bc6f53ba678cdb5475df86f6be84ac5fde6b43a`, `4003cbcb4e3a0748bbd546c182219c69948624bc37ab6bb29c44919f3e4266c1` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL242 系统实际负荷信息 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `aacbebbf15e8b5cdf0cd8ef6481d216bb59bd50a9866fa814ea6d5afa37ed6fa`, `c0becc352810eae3f476118d7ec76a4b994219d36654ab20686d31c8bf7a9f4c` | `416c5c2f2c81b808b87423ecfdd0199b04ef7a3ae873ec750721f1364db4e23a`, `95d5d7152868078400dfa83bff28b1421c52211b692489a92bc775d96415fe7a` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B03 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`393c501efa9ec01793fec959bcf2fec71e7c714f3c309a3b01647a4c4c16c7ce`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL243 水电（含抽蓄）总出力信息 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `6d94916481800c33e50b0280e863ee6e053ced79edc79664785d30ea21b22689`, `724c16d0c3d6ad8f3675bbdb307a0e511e6feda4fc6c41e7c817259a738e13ed` | `1bc8de7722969c356d70a4609acabd8b1656c7417ad48f218b3ad6bae62e77b8`, `d8e7589318803ba09a56622664f24104d1b2684399e1f4cd0159dd83673d7955` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL244 新能源总出力信息 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `559661e3eb8c845ea802681043e64c0dfa8fc23e438b84aa0042606625ab9f32`, `71117135bc1aeff3234d2c6e01ed679212c9340947c328ae8b361de889b0db2d` | `dcb717d409f65c3632c91d3969dd715bb433c8cf5757c579c59e31b6d8e0cbae`, `d8e7589318803ba09a56622664f24104d1b2684399e1f4cd0159dd83673d7955` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL245 重要通道实际输电情况 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `d0e8a0b8e66a8a829e1dca9c9b252f7ae2c1f31cfe42463b4580b45e705457c9`, `0dafe17f1e57b1f42ec9630c0736b8ffc5c524038742f633b63cc921eae64cbb` | `6c7d74f913b319542799bedefc12d26376d28509cc5dfefb8e24200d339ac7f5`, `4003cbcb4e3a0748bbd546c182219c69948624bc37ab6bb29c44919f3e4266c1` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL246 发电总出力预测信息 | component / mybatis_page | candidate | `817a0db7f165dca4beec27b4eaf6bb9f4120b5408176c54c48bc9bf7d06a921d`, `f9c902ecb3a1591aaef81f29f8eff985e05fd1d2d8840a8455f655e4457cb293`, `73d8748f18768985d7e2aa8bc54f66adc30e1ae5ebb84eb51ee4c19b98eb30fb` | `8a54f901b62d1eee075873f66695694cfaa9827f0f279c220bf3e753b607d40b`, `2fb9886d1d543ceef2711cfa57e81c187bd5b169e214c8cca43c58f529b8ac2d` | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL247 非市场化机组总出力预测信息 | component / mybatis_page | candidate | `292b2bbf14a5cab36f8047624da73fa21c537690d584bef2a6048b274ed6e045`, `d3bfdb8272223089cfd8c696645d69357a9b20b6e717dff3bbdde904abb2e4e0`, `3cda8fb28ffd74b30daa55a532ddd49cff1bcb35b396a35e71b89baee6b652f0` | `a8b1f3b7365932d19db3e791a9bc38d35b8ce914a629d38dc254bd9ae8d95415`, `4279bef30f94691217e76c1dcc2195ef98d6e4630ada1c32309fc617972e13b9` | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL248 电力电量供需平衡预测信息 | component / mybatis_page | candidate | `c16fad88e08acc8cba03f5d7a24de53ddd02088ef7359fc3c675e498fe08ffa5`, `69ab164de6fd70c143571b2d6018bfd5490cd582b102a8e46356d991257286e3`, `0b7a22be5f4a88d7d04ec09c97cd4b82ca943866f5007a4f86c2fc88c74738b8` | `b9099d74f7ec03d136afe76cab484e63c9c8fc9d5561301d0c31057c3518b7b1`, `808e72132775be84fc42cedec40acafd64585a607ce4ee2a3e5d51a3374c537c` | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL249 日前市场成交均价及电量 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `05ce0e9d230337b3c56f631030cb75408553cf90519586ca0d53f6a29e843698` | `ae3b615fc575187a439f123641dbb25b03b7217dd3a2997b342dbf05d8fee74d`, `e86a2f603633a925ffd012873651f44a6c990a732b63ff59939fe2a3ac4eb7b2` | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL250 调频辅助服务需求总量 | component / mybatis_page | candidate | `5fc276dd4355f0c58a3881a65273fb4b7e2a93514be88968ce58361d6f1fa674`, `533a4571d3bd24d10669a2865b19cff71db1df821129b874b83acfd90cc6e2ba`, `6ffc3b3efef2039be31f4cbaf76ffc28ad207f72e661e89754812cdafca6d389` | `76162c557ffed2c9eeba74793a04c35eabeb55c8c17264e9c8b91efd554cb3db`, `55c8f7c431f56507b4a678c3baae5218de73b0fa42f8ab8746c70e411101013f` | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL251 重要线路与变压器平均潮流 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `f28f9b2e3b21b1fb872dbcc99f82e05d4567e5414e9b43f0452aa5e9fdee56ef`, `cda49d2b8a1ce85ff1f57e725cfac95a6aac8e84a17d944db590675ec945c3cd` | `448a957296942cdb7bf457a591018389b6b406171de3dfffbcde2d764d73afc3`, `3cc94f4a55e4e7a9ffa8c2e4640a5b9da29a1cebf74aa46a36e4306e527cecdf` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL252 系统备用信息 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `ede464e3052177fd8fba445d4c242716d7f0613b2c062e36d4c420077bcbc2ce`, `f8bea7746c24dd6db5cc38a448d89acf96049a074b3686ba5c08c40cb2ed29b5` | `9b60803eb7476969e134a8acdf4a5eb0305f9988255391e3e356c6cc145c4187`, `900808f243fb5e1cab64ee0fb3694b009a7098259a03d25c804e7d5ff44f3352` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B04 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`b6b299492ebfb2c24d3e146d43515ee8aa3b582e34f9fc1c9f32459f67707e81`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL260 开停机不满最小约束时间机组名单 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `547c3622f711c67aa37d7839b8da813664786fa9a62781fd47f8d4d0f9601f51` | `c5b41eac403f353ba908c904cd56909b125c0237cc9465702eb7ff09a269773d`, `977f6a4fe88912fbbe075e15bdc4ec7fff87183f6c9f097f13bb064efe396105` | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL261 日前现货市场申报出清信息 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `6bcc01edf6df9044b6e713ddf565bd02a2be8bf816f8eb3e2b96336b89689108`, `6853b592680a94e0bd9520cc0185a12727b78b7fd710f59bc815ca6d39f5fcef` | `26824e58473cf14217f55b5c91c8ddf815b63cf1ccdaf35bbf2fdaf3f03bcce2`, `4fb0788d7be03552810d0b08f0333395b6a05618ee367e030211094c8d67f56f` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL265 系统负荷预测（周） | component / mybatis_page | candidate | `eb4160554005972c0c49c584c3bb760628bb5ee50cf75fb9139f1258cece1e59`, `8fe22ab64321fc36ff3c90674ef73c5d628c95f8158beff05e06836fcc966da8`, `1f6e5156e9ff60d953c43d6ac0f76f1346499cf9f6b2da71fd8edd00c3bcd7f4` | `2862f70265b7caf207abb8e90e72797ab7c1853077c29306a77be724e5f7c67f`, `052c082cd8fccce2333ce09f517e6d31392697fe45ae30369a63d246739e4566` | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL266 具备参与调频市场的机组名单 | component / mybatis_page | candidate | `6f21232a77e58c07827b12e3cb81d7c8739454907dc17d2c5eda5bc35a3c0d86`, `599c414ec41ebc9e3d2f2983fa55859cec9eb1fa7def5463a7c122bfec1f878c`, `b7e83f60faf1a8d39a086dbfafe810d1d5f7c265bebc8b1eee889f01643cf209` | `9fc58b13a95ea9fdf30648cf892d4e5a567f0e5b14262d9606eb37b4b843cd23`, `2da4881dcb854acb532a81a70116a8eee4a96ee24efc77897b62b6292192a8f1` | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL273 新能源总出力预测（周） | component / mybatis_page | candidate | `0fa611448e1e01fc03795771293942a49936658a373a16e10072f5a7bd76008a`, `05e06226b76b70279dffcb9c19fd9d45f5252168c538de01bb6a3125817d6cd9`, `bb7042f90cf61bd361fa6cc8b4f0b7a66a78f9805e0e403accf0d571399685c0` | `507a5a42a6c7790644cfc19507a6aa8d8144c4e022c38bf831829df65f7bd1c3`, `b4d20c0879a1cc318e0ccac2cddaec9a431d0b6e046ee14187dfa4d97a28b16a` | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL274 实时省间联络线输电曲线预测 | component / mybatis_page | candidate | `a36d035c51297b2cdfffab9e4375e27e113fdaf40187fe4fa7cb5727dfd71fd2`, `43b2337ce9ee473958ef83993bf6f5f6a6833d49eb2db794f2ec004302f82bd2`, `da7ab147f37958c319d890d3b231d0f3e4c465b3c313482cb01f36f8f355206d`, `59e18c9dc11f58b567907ecec8b1f1e305e9e86c6160b59f8b2f4145c40e92e0` | `7161a90a7f4038bd15d7bce263c8516145d0f1fc16dd4a4a3ce5f0184104b50f`, `3af1d57c151f10de7a668c4a4ae7ecf795e358c033710d5bbd2306bb6ff7b3ac` | 4份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL275 调频申报信息 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `11aff6b783231e895d808f3a5b1fb33e6db8647dd02ba96fb7b04e34f8980f80`, `8c1920b16077fa3c01fc6d969a08945a0b7076112ed828e55ef15c92acbfe058` | `28012f880cfdae87bf68e61c9ec2a045619fca7b77f516346b6acd6801618176`, `cf380cdc3857fd6670a67404d7c4f4b22577406a6293f907d84d6be6577d0fc4` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL280 日前水电（含抽蓄）总出力预测 | component / mybatis_page | candidate | `a36027f250893974a47a8458e980fe472e943eb660070f890f3dc5f2af615932`, `7c633aa2b193b2dff7d214d93828ca73596644ac2af2aa84db5473d06a9eda1a`, `69b25c66fba2af9e5942f0c8ae92b4602f0a9e34c93351bfb3175a55d3dc7647` | `0e33ba9ae841b2ac1cdd345f76632bea73299338539a40d596ba70ec68228a07`, `4c098d02d016caf3311cdd041be4138dcb2a3f24a0e08eef5381b37d07644a9f` | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL281 周前水电（含抽蓄）总出力预测 | component / mybatis_page | candidate | `d9b292556eab7f6cde10ec7f8e1b39b6f0e35d159fe8a236028f83f16afb6bbf`, `be04a67abc2b40671eb3c5317080a9e3c1e47f3a4845791bb5a9aed0c29ac1a6`, `b4e93b922dd2cd9b422d28c29a43edf4a526853361730ef9c2fe1f9f7936690e`, `ee98c1657f5db12d3085d2b1f37f0437e31687bf0905d1981f942dd2effd6cf8` | `9ed884989eb821428dbb264e8984d0b52b8360c85eacf4843d230111814069fa`, `68aca52d46b53769b94516713a981cbfbc6b0306b06a17d7fb95fae7da16d42f` | 4份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B05 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`92a1f7e140353ce5543ee9453076e092513ceb59c5d234b83441e47a7fc14da8`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL285 调频市场平均中标价格 | component / mybatis_page | candidate | `1dddf45f5737753cbf9998e4357fe0d80b951f9b88e18285718eae58807901c4`, `31d94b71b82a53ae00601e3554b37ef5c9da4d3075ae90b8c59aca8451857a7a`, `001237e3b2a18e260cbf28953db7e5e5555c5e8b12f0ccecd0b9390393939605`, `da7733d602359dcbe01fe8bb26af271d0798b625e53b082852a435d925b838f0`, `0005b51ecb687f6454f4107c309dbe29e474522b2e5fb6bdefe5c6c731040381`, `ebb3eebceb5f738019ef53278548b2548d7ea9083f5cd802bd44cb61c2cb4e83`, `3b88ddb39f827a94e90c2013fafe1cbc3640e7261ebe65d77e7100156c00a321` | `862376f3f94ecdd20da0c3f9fb5c448e89dc62362f29524303c286897df21e96`, `3afced6ab3363622c31bdcf648bb363889320c6d5a6b0f092b72c1e3f6d8e14a` | 7份解码、2份已映射页面一致；1组旧页面行数不一致，不用于验收；单位/业务合计和全部边界未验收 |
| JL288 市场干预披露 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `57fcce24192761f2d18e006be548456ffcd978194a174649c656f1d0465a3275`, `74cd16af158d2243d2e1ff68ff1d4431195d8593d66bbb079e536635edc2a18c` | `efde4c8b05052e30d2a7dc9e890d8d3bfc70011014ac6b66aca4eff3103ce720`, `9f8741ea4c1db2341318bcafea5a6f4d46c242efd804dd83ee25e62a611eb88a` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL289 机组非停披露 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `e4ffbd8bab4b21cd3067c6bb5a6915fdcd4e5f0a0d72ba14a2b7badbfbb7cf90` | `e63b4dedf111c0ede774763cfc78e5752063f8f55a492853adbeddea50da1986`, `9f8741ea4c1db2341318bcafea5a6f4d46c242efd804dd83ee25e62a611eb88a` | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL298 辅助服务费分摊 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `2e4ee1272dec28ee870bb9393175e63ded1fd36d10c7957cd6161d6341629491` | `c265443ab7de6b494293d029f4e44db058dc113f437757befa042a88251b739a`, `3519c562ffa3ecab2fad0b8b542176fa732f39661efb3d7a4fecc4c29e439175` | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL299 实时现货市场申报、出清信息 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `f04628a57242fa671deb97a824d2e4be0e0837129842a2b12155810f58fac62a`, `c9c76e79e9041f8342a10f28f382d541e983a757a80704ec3bf6e5dc087e5c2a` | `f97e7e29c0aeffceff7620ba1f1a019889f11c8a38f7542198f6df214f8d25d8`, `37bc40f164c5833b4d8eaa59991ec3d40a48da5fbd613959ed23f7e9575ea765` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL475 发输变电设备检修计划（日） | component / mybatis_page | candidate | `660e16b652254df992bf554e92c8d788c58177015916d7c7145f9ac18c0a31af` | `8df6ce251bda8524e25cdc362e4bbfacd6038af95de4d8939fca787a25792776`, `5a602641d7c5fd62d7b358e30aa56c333de36a68c513d4db4e762b2e8dc1be37` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL500 新能源总出力预测（日） | component / mybatis_page | candidate | `0fa611448e1e01fc03795771293942a49936658a373a16e10072f5a7bd76008a` | `a1c05f0b260d9509148bcc9a29292227c505def71e89b102797038345a4e3b2c`, `64e36172213899bcf9a0ed949fb0836c7abfe53805097115ba44317dcab6d56a` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL516 发输变电设备检修计划执行情况（日） | component / mybatis_page | candidate | `660e16b652254df992bf554e92c8d788c58177015916d7c7145f9ac18c0a31af` | `2008366878d14bb07a891202e3bbcb8f08576923d162e91fd61d0cfb3e186e96`, `5f990dfaeada2b0d4be10f51c0935e65ceff248c67318f893c57b4a28ac7739a` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL558 结算总体情况及分类构成情况（日） | component / mybatis_page | candidate | `be19645391511d441e81aa381c84c7195c331644b251be96872cd8b788389b88`, `4ac78609f472f47b8e0b830f446e50d2df8e511ba93cd621baa8a6dc04d1eeb3`, `5ebcb5c96cce8a3b5006402ee955a9609aefacf66d008dc82062a4da4c42e373` | `4595a6c8e8c80e6b51d5d942dc367804ec4c2caa0e44346f574d6d865749d7e1`, `9878d159d37e37c70fbaa7b3cbf55143448a20810f2149a128f7b8b3f145af63` | 3份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B06 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`07f854644d70173788e5765a184ed7934aa7755966ab0bec3b7ce82e73c6777b`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL253 机组状态 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `33a90259463cf67f5e797f7cccf39db4eea298a3b849512a6347abfec751c18f`, `04053f0d355e49e127357f7e10f21937dde5481bc57a7972149ab5b7b2ebc929` | `e5fa8993ba7befaf5b197d4e2dc0f476c046ad4fac5d28f04f1fbb246ac4ba80`, `165f119e9d628bb35d9dc05a46f33d1ac5fc13dc2d8ba1e46f5938ff52bff832` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL254 日前市场断面约束及阻塞情况 | component / mybatis_page | candidate | `0c80e35b705cd1f916f359a9dbd384f636de43804e73f717210ebfe5995b24f1`, `d3c3404fba28c843580f31fc8027a3b635ed7d1a108794160d53d094a8b47aa5`, `8343e89475dc94c43dbb824a11bca57410db7f0365d1cacf73e4520fc6ab3744`, `f67619cc49c4680414182080d06ae98702b710c24b04dd6bbc4813b193d2a27b` | `e4bee55b94f952ab50c092f16de29e91c2d32fe15340a53f42afab3c9a9c05d6`, `67f91dcbb6dc444ca2a98706464f9f4e581058e17f91debb8a3846a82bbb5195` | 4份解码、4份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL255 实际运行输电断面约束情况 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `8b4452d1ad2ec8c89d50368bd479e5f1bf126fd34a81a92e286687f8c03f6f19`, `38b3e0753066920913494ce865e0205f825acc07562ba14312769c589a462f4b` | `dea727752adfd7776f5e95a8bc2dc0d8077843981e17ef73cc22d2cc3b277fa5`, `bd6799da35abaf5fe5f25bbb77ea15d91cbb593c1a711c387e8b45585e382210` | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL262 节点分配因子 | component / mybatis_page | candidate | `62791028a30ad7d4e92d4cc5b34eac450ac0d170da431a8746335021092d3235`, `2ef33be785ae9ebb1929b7754456fe930f76e4c2b520468909c9599ccfe2b78a`, `667ad07ddf4c2ef41a8ae9c72862b0de5301fbccaeb29bc6b3c5d4fd4317cc49`, `2cee05d396d316f50111a18e6a171137665ea1d2bf882a74876fbb8854116671` | `8667c94e2f0ce57977d8e579ffd8ce08b4ecda47bb073173ccb4e5a2379e2553`, `207c58d527fb156c66cfafe80ca0c3b2b16f9ceb9e7ae9d7a43aec0f64620d21` | 4份解码、4份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL287 实时市场断面约束及阻塞情况 | component / mybatis_page | candidate | `858836f50be8a32336525717a345ed64208e4e2395eca777e06512e250a9b32f`, `a651736a7e2792ad0040b78f219e01b378120bb5e6b1ad1dd74ec6b6f513578d`, `59c676dce5e141d495f8cbd403f71e296c6a381746b3d3d6431010e68ac74ed0`, `cb9bbfb9b60fa3776fe44cbf72a440655a6000fdf07756dadb68361ae19d8221`, `8485d5c7aa7cc2cc708f5b0787a30fb79cd47c9048dcf204bcf255dc7cf78c97`, `61f24f675a42049d8a7e0b95d9ee4525f3e80153d6cddf5b4516a9baf7b0aa17` | `768bb46b3482849914466a92b7704b4ee0862bcd8d1e387f49b8973767093c7e`, `d6c76e8f6a3e555223f0b612de126dab95aa8e472aaac2026a483f79572479d6` | 6份解码、4份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL291 日前市场阻塞价格 | component / mybatis_page | candidate | `45ef3376f3d9c8d64d1646cf49bed93cb276619f1102c7376329b8ff09201acd`, `16cb93ae6224843d898748864600d562251d793066766fb2abb4cc6dd9e6816c`, `c7e76805b606adee66f98dbd3df06607ab78ed7edeedff0c54bf9d655a284737`, `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `d7845f2394cdeffd1eb205766f4b0cc182552272a9b45a7309c5e42107e88e9c` | `8199a2c4e387ff526dd32e32135c7356c227edbbba72c683a553c69f00c3e09b`, `c608c8c62b350db1a208d5d12e694919a79a0588d7f9e844372bddc200661205` | 5份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B07 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`909943b1eab43b6878d4018b7afe9a50cd00225c8245d6b2b61900d72a90c0ca`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL292 实时市场阻塞价格 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `0403ce9780d75e363e5fdf0301d97102d9e02668c1a080ea6bddafe4ba36d1f2` | `6478722f10e94fe1202e2db2982d85108f8f2efa3976f4caa1a16f2fdb4e0cf8`, `c994ca6435be32675c1dd652bfec8a5cee479e7df1b5cb76dfaa2dac74ab4143` | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL293 日前市场电能量价格 | component / mybatis_page | candidate | `092dfb2351a00b14909fe67b8281989f1cd2090ecf3d75ee67876b21f8759ab6`, `d0a672796134417a40be0950c8c72ce16bab251dd3ec668381dcedc45b2d4796`, `f92d51cfc9e6d7cf1dc885f0f3c8254aa0313fb7171898989fcb4d9ff24aad82`, `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `563737d46126fdf5d2f3f653a67ffb52c210d1fb008f6c527e900db91cdf765a`, `b88e6ccfec0e555ca4b2c1a7f6ba26aab3e293dca308c6367417c37f4ebda3ad` | 4份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL294 实时市场电能量价格 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `e33789fc2ea4f32324b9339f84e1ca29045046741a56bd28de12c740e96048a8` | `ae0aa63a567e242db5ca276628385686b40c2a6ef590248d466efff8e3112671`, `4ad09f0ae6b37c68720a45c21ab325680a863d0a4b332554e1cbd4940a145e09` | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL296 日前市场母线节点价格 | component / mybatis_page | candidate | `8d62232060a81ec3602a9997ff05d4ee16643a1d0ed571690abd3701d4b9d1b0`, `635cbce82e6fc95926d09f8ff69c0e072f3a0f320f3a60eb386cb7d8e4cd1b49`, `526ccf2ad4fa8cfb5194c71b70d8353a42dfcb2db35cad6f2f75591f4d2ab0b9`, `48a0a11e7069fdd82399371e3eeae9797f79f8a79cfc29c11626332089687354` | `7d3ff300344868042b5d7a4c504b7ed5d34e627b1f80c71da7098bac0bbdfdce`, `ebb4205d01576d6c4a2621a1f8f53e115f20d9f025e136dd8e7d4bc7c82c474f` | 4份解码、4份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL297 实时市场母线节点价格 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `ac30bb58508ca46936d1987503e1c5830d55a99b801c3e81df043bc8ec32a4c6` | `5e89f16c48f81c1731add195f57b220f87600ac16ace4b77e22840032cf5adc2`, `745f791ef5c219000092e9400447dbd86f61f5cc0169701336bfb8493a79d7c1` | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL551 日前、实时市场各时段出清的断面约束及阻塞情况 | component / mybatis_page | candidate | `8b922c7c44c14573ee41e87bc3454428660bf87f7e37e9fc90102469d678e0e7` | `4312b8826abee0e60dc4396c2e3fe78fc9062d89bb837a9e81dd4ef07f874812`, `2a8404b2d67b2d2cfc26d0a81803d037777c4ae911ebf8cf3ae3b4d45fffbb58` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B08 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`9b569f761629a8d0c85b547d9dee6214604cf2dd847c45dfce7b2074d5f27078`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL263 系统负荷预测（月） | component / mybatis_page | candidate | `383e73d1a4788d911c7f6bfb12d757d9d657523dcb6b3eca2bcbdfa73ff8bc36`, `66e63af0f5fcac1d848938722bca4c7339d5dfd1eec7ff35a766f166b530f36f` | `9e8acf9a5235fe99cd80bde7b7ea99189d887ccacb88b4641348e8621ff08ceb`, `f062b1406bbd3b9f7cbec6ab8db39729be9bfceba20430f6a69e6f8d53426300` | 2份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL264 上月系统负荷月实际最大负荷 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `dd5863624d29dbaf97bf424557f7931dae5b29e16e6ba208da76793960e96fba` | `466706e64b9ea3f483ec13e917e24d1d7dc31513fbed341dff79d1f25e923426`, `9b0db7e690517d57da9e4928965065dfcbf76b1f2209adf07135cd828fc1b09f` | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL282 中长期安全校核及原因 | component / mybatis_page | candidate | `112a09cb2fd28ff0a9803f70597f48bce59f716c1253dab007bc082be901fa07`, `5366652ffe6b0cc1a3969f7c12ba6a5baf826b739eb368d1b3ce1978e506538c` | `10bdf46366f3ff16b995cfcca0118ba033d67af7c7a64158d619049b65274b64`, `ea9ac32c4e85efc98a43c35cee41fc2d2270980f61b8f53f01495010770b7a95` | 2份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL284 现货披露价格 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `35fb0e85ddba991d730091ec18a8a6d67aefc3d16b0a178f296500fd558631fa` | `0aecd1d2dd449bb33db7c452ea29a272e0eda2f4871a8e56485a8a05a7a15f10`, `e4b9e59a69e186e111e1fa9e862f4e84871f9621248aaa68795fc4709305dec2` | 2份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL295 电网负荷总体情况 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `5c9990e1684238145d17b6b1da35482e046f796bc5e4f3ab6764e02b9588ab47` | `fe17fb3fbb8981498d228331143a02fb1bdbf088f9f0eee3b136f5b368c63ef8`, `7e440ca0d2d714abac4049940369d3d0ad31e4d608da202f572543a08c0f78ec` | 2份解码、0份已映射页面一致；1组旧页面行数不一致，不用于验收；单位/业务合计和全部边界未验收 |
| JL300 气象数据 | component / mybatis_page | candidate | `1368f252c03a226d9d8840e379c5e4fc10ae3269733c2dc6c58bc8f1b4885d40` | `7ff67c7967a941f8df581732e04eaafa66ff7114d9ecf28aeee61a817649845f`, `fefea9f0e05281e0a7a44f9a5729a8eabcef707bcb6cf246f52b359a32f0f3f1` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL320 注册公示 | component / pagehelper_page | candidate | `9306aa9ab51e6e236a155bf3c765563f6ffbb351934d4d29e0264797a9e682ac` | `ace3d33249cfaa6403d4694515529d25f22ee8a7c56b97a22bae3372bd95e08d` | 1份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |

### JL2-B09 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`b3fbcaa65d2c7dcd35cd015838f190fdd014ae08937b0c3d40e5bd68deabbdbe`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL449 电力市场相关法律法规、政策文件 | component / publication_page | candidate | `b9c01dc8e494e3d477c770c0a009533905b7c7174ac8e2f54a6c9a5f8d0d1c0b` | `2a2be90dc2c0b556d8efa591dfd732297d99e38935b526b42b61f26562167899`, `b6dc125833da28f0323a7ad20d905521f54dcee53a240ee51226ddc944bf1500` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL450 电力市场规则或细则 | component / publication_page | candidate | `e408cbf81030a4be4c4fa764dec2f539466b77a9cb9d0e810e474d92c8902199` | `51c4c8b4acf3f139d2ce213d9404d0969d34d95c96e8d96bfdc3ad470d811057`, `d2c7faa3e489be8ca5c0f5bfa6253f86af63fae1b6b81586439e5a2285c56352` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL451 政府定价信息 | component / publication_page | candidate | `fb97a5e65a307f2d3337ae1887b3bfdb3bc24131d8e7e0da2103ec11772ede77` | `9fa1d87b8b302f16b71452ce4ded7bf60692396487bea5ac12f153bcacecaf09`, `7048205d0b4d2c1cfefc4a19d9be8cae3e2939eab8c1f566420b6729bcc478cf` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL452 交易收费标准 | component / publication_page | candidate | `577509002d842b33810bc3ed53e1114d6769f0fd258cececd74bf9d49f233cdf` | `8a4a251baf9d77c3be41c22ff377e3d50570b9e9f1fb358099b8ea3eedac8787`, `9ac6befe16c8ed2b8632178514fd2028056e5fb76dd4df50f9e47085eb8fc9ec` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL454 负荷预测方法和流程 | component / publication_page | candidate | 无已绑定数据原件 | `17d37ad21cccfec3b5ea06d28fff353ef2916c5b0303638d9e71ff33a1bcc061`, `1f2e5af77db3f876e43cdd5b15a0f2bae594fa46ce87c04534d9bec0aa5981e3` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL455 辅助服务需求计算方法 | component / publication_page | candidate | `365237acfd33a0c9004b2b739902bdcb65bbe9f64a1caa64c4d51873cca5aa53` | `6c946f4f758b0999b266ed9912774e6f6b69789f6082e216cdc488afb8a02466`, `7d80341989212e4458c7463aae4c30e9df5173b0a6ca8332b1b909604872f907` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL457 电网安全校核规范 | component / publication_page | candidate | `3d9ec05ee9292a91b3d29307bd2f7461ce78a8b24f89a7fdd903801169174b64` | `66b605939e18062759fd834dc6225d3f748afe6b3072da3579b3a7b777102988`, `7f5f6b421acedc5f8aa60f0b6af51695b8639e5a3d0489467784072bedf7dbb8` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL458 市场经营主体注册流程 | component / publication_page | candidate | `105919748432523f448f2572700f629c8d9fe843293c968c950f809037bb11a4` | `551a61539c4ea6d48323fb528a50f3de01b888c258d70a26c12b2ca24c812de8`, `ecbd46bfbdc750a2d452b8876509c8bde57c894dfbfd6bfe205b48c1ed51c730` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL459 争议解决流程 | component / publication_page | candidate | `b766c7692e37c274a45d554f9f1fe9aabb2b8c7077cb54c19e2507e8518d7cf1` | `ee3a28a04a3ff3028d140f8408f497c0721517f7d3236e38db5da7b4de0aa219`, `0f9cca76e697f90fc2d0b5b4d195e192e8daffab7ea1a481ff48f149dc746925` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL460 电力市场服务指南 | component / publication_page | candidate | `32903eae6f0098e35d1cdbe1066ce8a025f2c27166913ed512504dc214c83128` | `042a09f89fa6043c80ed6ea6d6f99456204625476c43d293bd0c48878b172462`, `ad9768fad8ad9dfaa657e8211eeabc6f540c469cd5b85b89db881b9c97b45bda` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B10 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`0d6fb61c19bf068edf899e0e7a00918411f106e17db427d6da445fe99278dbd5`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL461 数据通信格式规范 | component / publication_page | candidate | `257e4f2b4985d21eb078ed52f4731290479ae363920d194c29014b1b0c895c90` | `5234311a98e1ebc47538bd8146f088390499a55fa9dbc32b6d033a4ed6389d40`, `9a169d77690a8647d2bf93f442f7333d717b3d6ed41b192c7c9dc1b89fd0958e` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL463 发电机组装机及发电总体情况 | component / publication_page | candidate | 无已绑定数据原件 | `a8b9ecdaa53c5c5f056302c5f9d5b0945358269f7bf5fc6cc8c2333d259b0197`, `731ec65e79599b3376c365d4653c251e8c18e72206efad391dd503044daca0e9` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL464 全社会及分产业用电量信息 | component / publication_page | candidate | `fa61869d5062d60d4f1d67850342fd5b01a0f140df0b37f591420ad6aa71ab50` | `a59f6ae637af9050c3470c1e9f48c0b3b667355720fca09fc6c495218bbff2ee`, `308bc58bd1c9043d075df9ead012dadf31861e98012c0c4fe3c63e4c28933806` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL465 年度供需实际情况 | component / publication_page | candidate | `e3c0bb609ba417d3ebf35889c70659bd505a52d5ba9aedc8b3e5158de6b589d0` | `c06ac8888ab9bb7a4d9fcaa8bf1877e909747924eb6ed547321ff19e96766ba9`, `74c7f3ab14efd4bb386c81f9674927548a017b1dc9ddff22099b3a7448d4d573` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL466 输变电设备建设、投产规模 | component / publication_page | candidate | `1f0983252af07f2b3c24922723e68c605d256c84a9af9882fe6f52e09cb0238f` | `ec9e94ca423e543e1404cfa81e98d0accb74141865c31c229bf87148d6aae42c`, `29767daa355b85b779ea3e9e8c27979365ce6612b818e7f78cc0a6661f2c932b` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL467 电源送出工程建设、投产计划 | component / publication_page | candidate | `ee571617b0273daea6a634c81fd640eacbffdb5ecfa8c8ce9310775b0dd143dc` | `b547efa615fc886517f04b66a6bd24eb34772d2a3a1b6169b517d72877886778`, `d3cc9aca7da31234d93aac8af7f2325dc4e1b770b02a4d5865ab5e5edc9dc0d9` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL468 电网主要网络通道示意图 | component / publication_page | candidate | `e4cfb3b2957b322978789affc5b906f5b2be1b8c02f9b523ac8b42d6a40d905e` | `921d1890a65cc3cc632807e1f8d79472a1ec52f55b4a8ad264ae9695b3534b9e`, `2eb570ea027818d4b80d4ddedf36531a33cf6c672801ba1f22074094f301b627` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL471 发输变电设备投产、退役计划（年） | component / publication_page | candidate | `ff46bc9e85fbc572169bfb7a9cc055934ba9ffad591cb7ccc55d2966ace75b19` | `0d844d6a5438479909556a0a67ead212e4e53e059fba354cb87f4064d0d5a9b2`, `852ad0d9571180d0c71375d24f08835aa2dc388c02c607fa1a9ef232e6a397a2` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL472 发输变电设备投产、退役计划（月） | component / publication_page | candidate | `8da2657665466c096e768d16fe4aed6d457074cf76ca7d51f08c723a066c1ca3` | `10d24f8d9f6349f038d0e56e245bd073a1f275806e3bd20b8f9b7bb17d2035ba`, `22a0d55bcdf83916bbf54a7f2c552cf62d7edfec03b3869b6eebc155dd0603df` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B11 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`2cbbb36de51ef9b1c5747a531142f82c6e36823f27f22730d992f7eb7eae177e`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL473 发输变电设备检修计划（年） | component / publication_page | candidate | `151d57bbd8ab1ac6289220557347b1c44187fd0957c2224b5b2111f818174e7f` | `8cc8f68c6733f29a8e720747066ce4861971fa59378f5f3d42b340c9a9c9a462`, `8dd77b2bc635d199f13ffe811d0aaa50e2330a8a308b7f7dafb111852a11675a` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL474 发输变电设备检修计划（月） | component / publication_page | candidate | `6fd34390d8cef02218e7f1309b0664b5ae5073497791d44c22baaa8152fb1135` | `388c23f83105d910fe59ee46a0a64d7b40f3db93f6c881fad9757890eb4aa7a1`, `5100b369b937febde549cc686a0a94d8708bd77b226ae85a9fab9d134b81bb4d` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL476 省内关键输电断面可用容量（年） | component / publication_page | candidate | `418206bd8e16c08c304f2cf32c94223ccc23cfc2f07846c4e4fd1d09fa2c271f` | `e76a1cf2c6388abde28f0c06a82f47af3d5b5d075c4c65144e92ca8b28cbc6fb`, `705730587eb467a2f969ac30796fa8e510b3caf9a92ab9a30183e88d90b29061` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL477 省内关键输电断面可用容量（月） | component / publication_page | candidate | `c059f291a7f307e65d0fb9cd199ae5467159d7b2c9cf5abe7eb8ad087c2e783b` | `66aa243b20254355ec581b363971b79efa560df56af9b2553f26617be7d6d4ab`, `449d9d76d44ee2273c53e5f21866fee172a7cb72f24ac9a6f012ce40e71f4d9d` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL478 省内关键输电断面可用容量（周） | component / publication_page | candidate | `03d854e594c6fb7a1f3af4e800f1d44a52d6361f1210028cf44d2ae564fb8706` | `a0e03b48d4cecca3bdec3b0addb3386999edbd6e479f18365b9d3b5ee7944a33`, `653d845922093048226bc19f453486f859503cc1bf05a131941479e021cb0855` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL479 新增必开必停机组名单 | component / publication_page | candidate | `66d40d42c762793410b8ec9b738a7e6833554a3d85e1fb5764584728cb1ed934` | `841a31c8ba013d6fee33f643a5abee62d294175b76a158b89591ca652d052153`, `84c43f9522964bc0d6a4e4fd115446c925856851e6516289e892f38c90fbf491` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL483 市场出清模块算法及运行参数 | component / publication_page | candidate | `ec13d537fcd7af5cbb9af1867c83dccfd0647ada7907513285512c8a722c429d` | `e12e5f11e546aae7046f1aa234908a8c17e6b1d847c60ce96f596dbb47d8e309`, `e18651daedc45beb955f697f45fcc2dcec5476da97f300e99e88555f664890b5` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL484 价格限值 | component / publication_page | candidate | `ac29c48ae618ce7e64816b0d988ecd74fa63991dd3189ae8686d1741ef4e140d`, `70160e73825af6197a3bb46a05934660cb9de7b16513768d408c1a5997ebb9ba`, `6fed85d4506fe368146b4f42c3f555ed1983e756e0ffaf9deeff0c37a83eee8d` | `5e9d2fc54a5aed0f92f2f3de343215a05dbad7a34c1a6c53030cd0f70cc93d26`, `6216165ac91eb871868cc5db3f18bcafe66872081c4ce0767b6b6c68badf8b7d` | 3份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL485 约束松弛惩罚因子 | component / publication_page | candidate | `25c073772c40d90276a8b29c73dda91a0b684511d161504f03bb254728bc09b6` | `08e9f6e31b95b1f357ba7609b26f6880b2c236cfa1989e4fa41c2a80a3898b23`, `64e305090458a361255655af772e6bd36ef521cdcf83811c46ad7e58036a3268` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B12 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`b52f02fb1606985b5e774c73a4e5e244ffb3d2ec8454d94d1269cceabb518823`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL487 节点分配因子确定方法 | component / publication_page | candidate | `ff020c0a145f6bdbb0a9933192cf3e334194de0c9e693c30f3b921032c5d2552` | `e47a20abf9f8d491b1b95c9cf7c063300e2bcf9ef258dc667f7017aac1a2bbb5`, `d3a18eb9f55b40df5656e5602c70b9d9e25b3fa3e02c4c62b33b531a6908a7e1` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL488 节点及分区划分依据和详细数据 | component / publication_page | candidate | `56c85924ab5dbe7064e6eb41b1773af52f73a211847ae64eb7781b4794d61424` | `a14a1c0c785c4f4012195f80c033f0f394460bf82dc9dfb1b57fa29f95996634`, `a4b983eaa66cdd3744ef29f3cae863fc82e5c0c7b71f5ef952c26f562d65eb85` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL490 年度电力电量供需预测 | component / publication_page | candidate | `d6b52e5eb6d34620089934bc73b728d45945532965036b6841613951bf14146b` | `d23b38c31e4ec7fd78f6a68fac488aec6325b4d33986bce486ce40d55c966c00`, `8bc1c3a33b7aa987ae9c81195c79db59609507ffcce156f68bfc4f60e61f259e` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL494 电力电量供需平衡预测（月） | component / publication_page | candidate | `b0f60a53a9c80d9b17e667cef363b94c7a63fdc917f9d320723b5d99d7ca1a23` | `9603f2f266009a523c20d67a6179c9fcbe3aa946f6768d990c666a24e8de7058`, `a6d085d4e891946b598021b283247fa6255bf2f09a90d8f732f2d07de334668b` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL515 发输变电设备检修计划执行情况（月） | component / publication_page | candidate | `74c5f634036d836ab294961b1fdaafa67db06ccc9f13fa25f9d83b1500ee7862`, `66fc3d88a019968c3933073c64a028cb3f628f1cc29231d185f74c31c326ba92`, `82f29924f0e986b84d03afa47b826b8cc1e2921b48d26ed5e1574a5fc1e71467` | `664fe1565e4218e6f0be4f47d86934bc333918a75d5adf86d66e5055c41c9782`, `1f39ab8f303cd0542d009c1c7e99a03aec004444773849a6fae6fc551085ad6d` | 3份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL519 电网负荷总体情况 | component / publication_page | candidate | `0658d6f2d94dcffc50a74a97f69fea2323cc40b84a427ec75675253113b91576`, `d8ccf29ae6d23710a8556f58cdf3447ba130a58180043756ed3fbb600fc8422a` | `1261a6d335b1214965183219889c5fe335877831554a375a0c0a1884869a6cb5`, `2994cda3ea57fccfd267d86b2f871e503c786abcae868c02f59bb7559b37affa` | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL523 电力市场运行情况 | component / publication_page | candidate | 无已绑定数据原件 | `c9f2f4f64c2a2ab32429fec8695783e7316e858979bdb220802e2e0b922af882`, `6257949dcec6b14b2d2350cc782f23b8dbacf77515934bcb5d28fb22f98c7b4f` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL525 市场信息披露报告（季） | component / publication_page | candidate | `aca86904bd2f6a60317aea98f30a0ce34a85d001d769d060e3973c39977b41d5` | `192f2e8dc914a801656eb10922a57058ef7eb34722dc5c01af62604cdd0a1898`, `d3a092201dc7a54c20b946985372428c08080852dd75795ff19d38f6ba6eac24` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL526 市场信息披露报告（月） | component / publication_page | candidate | `5ad725763c57b2b48eaeabd9f56d8181c955b55fda3dcbbb8e14de4bf1d7e8af` | `6f1aaa6390a0ad8710805097e5667f61d3a8a0d134504a608f4563755d50ab3a`, `477a39a3d2db8672d58213dd4470354e3545571a74ddb4f9804480c7ced54f9e` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B13 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`4b3645ca6f338009cd8a595f568247e521954be4329467e7c9b393ff82c04ffd`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL527 电网代理购电信息 | component / publication_page | candidate | `0ea8bee27f7cbf5b9d0657464c3257d9bb806b943514d0d7cdf3a2cc8e7b0618` | `d14a4aaea9ec8276e1e8e6f14ee3c01e69e1dfcf11a46b0c521e892ffe58176d`, `a216d790884089efbd50ac6143da8478ba9b763f560b9d762aedcd58f68645a5` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL529 退市市场经营主体名单 | component / publication_page | candidate | `6a19bfb8e9a2f8035d6df36dee62d6ae17dd6779398154f96c90bb89e2917d42` | `5caff6e861461b5d6780a2305d2316b397b421b91cfb49ce2bb494e89dfd0296`, `0bbd8f825626b18f4d73c0da5b383057d072e8168e2bdfab84478ca9eb359b40` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL530 发电机组转商情况 | component / publication_page | candidate | `ef1935c5cfebf0bdd68f0db4322b9594bdec8fc9f8a458b47c079ecfbfdac101` | `73936be2ebed74fdaab56f633f67f1aca3b4d94cd8889e7c61adb8985ee137f0`, `c602493e59eaf1d91c37527b274f8a276e69f4626517227ea1c8457692f480e3` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL531 到期未取得电力业务许可证主体名单 | component / publication_page | candidate | `addc075b9cfe05229c85fc7e634eaff7b7e41b9849e36833cc8971b8a4d53798` | `80ec14c940b5a7dc71b94c619a19457c7e95a8874940d3061f2180b10eae6e95`, `d7856667729dc752242b41146130cdd5ac0f1a9cd6e71987d9526dd73b7a51c0` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL532 市场主体注册注销变更公示 | component / publication_page | candidate | `8213f2b638742ead746e5e21591f3091894f64753df7018ddbfadb5805253b73` | `cb218705d9c05d55d44203bbe4f4a0502479ae58c243e7eaba2e885508b26631`, `f07547d4ebce39f99d1a831c15c519ffec0f213cd5f144b05a50b0d9fff01e1b` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL534 交易日历 | component / publication_page | candidate | `1f6ae4808300c0d2bf72c4f3e1f2bddb7b61bcf28723e1408fd9249e716adf51` | `9defc6ca0d7d60584ce69ce37b69f8c35295b64b496a53017a95077c999219d3`, `cd1c0847c2d5db3441372567a6db66f8c0e901f4b93ad2ea2a40f0e12b846bcf` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL535 交易公告 | component / publication_page | candidate | `998a3a6f2845d80890742cecedaecc10ef3b949ee19b07a5c7746cc74030f327` | `56ab404810e1c9415a6afd04a737a7607aab3b7afb09aa5ce94d11747331a671`, `64a525764457095bd4beb2d0eb3ce48cb3596b194f2d10668421b6b5f349fe6e` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL536 交易总体情况（交易） | component / publication_page | candidate | `8d2851d0c02f62f5c7a34e7332c6a1378497738a84da474274f63009ecaba6ea` | `0a165a6d0b5950c1c92c93349e39b0b840c599e9766a83fcc372eca389d4e622`, `9ede31b7f7a969c285d3f3a34fa1e66db13f984edf018810f90d9ab76390efe9` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL537 交易总体情况（调度） | component / publication_page | candidate | `d681f1b007a4376780b66dc194f74caa943d546b272b22c382e5b7e52c9b72f4` | `ef1fe1bd934cd0bd32d3f28eb2f4b9a1370cef87a13f0c36efd01c2b439b8536`, `0dd2ad5bff5f69d757c5bce99e98279e6bb263d430c817498685578c4a6386d6` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B14 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`647c318decc94b9e7bb47404f89d4b3c4f20e05c4c6cb8ca6322f4b5bb0f6cbb`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL538 售电公司履约保障凭证情况 | component / publication_page | candidate | `3962a3b9eff90dfc61fbdf3041178e065dd12c6371ddfbe7bd3acb1b99559cb7` | `e328e8f1110971b2953ce03e0c312d34f7e5657f933623553ca8088ea55049aa`, `b1a4bf08a0214102b58b80fbba78ba6a8f158be3f28361341a26e382f0a80539` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL539 中长期交易申报及成交情况 | component / publication_page | candidate | `36603b7442f109535302754a68c33c41379a4db76f837a10494e9bb4063a8fc0` | `472a9e057c386403070d1ef03d802a195d8137403cdbd099333407634dea3611`, `a1a69b04988a338b8d840dfd5dcb163886f160612bee3e692d76b9927b9eaf01` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL540 绿电交易申报及成交情况 | component / publication_page | candidate | `cb59e495d8c7f0d65a83fde90894dd4f6978df937a79ba27886c87bf32966a1d` | `bc4d657c4b06695866a5261285d7b9ed402c2798f32d8dcff22b46025c799a87`, `29c275adb31de575c4ab298e1e0813825d14af2febea308c9a91a1f7561c3dbd` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL541 中长期交易安全校核及原因 | component / publication_page | candidate | `4a77276a7445b6390c609d865ee41d68498047f5c1bdcfae3d0abc6dcfea38dd` | `08dc8a35220c2d6c52ef30a8b89dbc87da96cb26b122c97bca4df99e2f1f8288`, `e6f37ac676acae850f3e000b7b53e53c3c705b6a02b27711705a92bd63d9b258` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL554 辅助服务市场主体情况 | component / publication_page | candidate | `1b6aa270fab21cedb790e310da86faf8181dd0fa550efe65f3046dcb3b7f12db` | `d9c00063bee5520ccdad93c804bbdb4ac74c224efee917bb5f72a0354af7a8b5`, `3516573458a6c7da8d0b8a743218aaaea53cb8a9713160c79110e5828f54a8d2` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL565 市场经营主体电费违约总体情况 | component / publication_page | candidate | `15c7e8b319a4d30b86cfb286d6131d4a7c26350b6afcdcc6152f00cf7d6b1b93` | `ad38d539df84ae2a6e57ff98dc2090ba98a686123a4e9016610e90bec7599940`, `10bfc219077b62ea9bc6d8a3ee9e8e3a544c72abc5f60603a5e0e816127d8957` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL566 需求响应执行情况 | component / publication_page | candidate | `180fcf1094da3b74f1f77562fb1e3725a16ac0159b39e2ddba5b549ad6942001` | `640e38bceec9f86436695b457217cd3a182d009232f7da7a829738ae5d9eac38`, `436b170a5b822142edc6c4cc16416ae3ae22510b55bbfbb297da7c3802907996` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL568 现货市场运行情况 | component / publication_page | candidate | `3b6bbc1d507dcf93e823b8618f25cd8d0dbca2b802b3f9141134afa6d3324a24` | `94549e521bb4d68da4a141ce4a756c86080a5b06eb173c0e9ea4b9da1c49c88a`, `245fc541e80d55b581f31f4fd6a3587e5ccaf53df911a04e18ce96df6bdd14e7` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL570 到户均价 | component / publication_page | candidate | `dc90a818e5b0cad371c9885d88d63f62adbfe84dd02929a96d998c3ed0366087` | `57d1d92c88725b7ef9b96e783d94422b78bb15b643426807109d8061b64abc2f`, `2d93d05aaea2fb9b2bf3ddaa9164e43489857c119ea05b6f52af41217e40e9f5` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B15 实现与回放

完整离线测试 1086 项，1017 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`73bf9aeb6cc3749b8f78dff7c183d10e5e0a3ed542628206cbc6d3869d7f2d1d`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL572 市场经营主体电力交易信用信息 | component / publication_page | candidate | `8ecaf6564aecb2b2a8e14d0a0fd44e434b62dac9edfd63b60141f6e368ea5352` | `d77c0d31708abf3d9e8f9032877a15e818c1360e5611d6f9a003fdbb31d643ce`, `df46085296131131cdc0831d7692d56b778a2e5372dc66ea8e124a14c4bd52f3` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL573 售电公司违约情况 | component / publication_page | candidate | `abcdc225111bfd1d54bdc17036b445e807b44826292b15728e419cb6801c3b34` | `63941918d3bea440ba8bbb4670abfafae9737e360edde888e5d74627ee3e73d6`, `14976e17586f0aaa53ab73aa6afcfa4d34a2762dedec3e09c894c0592431ef9e` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL574 违规行为通报及市场干预情况 | component / publication_page | candidate | `bfa1ad24e6fa87b6cf3f8799d81f6deea0c41c57c2f7b65f0906fce1ec73c04b` | `6133f32d64d6e6a4aeb391dc67472bd5ed070328eb79838e5f23d12cbe05d19c`, `d82de984ba83a6ac8d6574fb28b5c4f3595429f4cc441ac5a5f6340d59fe32dd` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL576 市场暂停、中止、重新启动情况（交易） | component / publication_page | candidate | `5963d5c38c16a0695b13b8618577d8c4a570854fbc826e8048771a94162d6ea7` | `00f23cdd7b59d676672502461899e4df03dbda17aa30c07bf5644cd61d2be262`, `71e4a2e44a7b463e0519cd99dae7b10e01bc0ac80ce5b57fd6a391b520279d59` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL579 市场干预情况原始日志（调度） | component / publication_page | candidate | `2a283cda6947b9ad96b61c0a7e8bf8afa7e4e99c30980835a4545747e04f12e0` | `c8cc10bf28f09610ba5c75da270eddc7486b3d8e8d00c92cdd846edbf3673a48`, `50d636ec22a65cd9f1b07860fbcec4f296400d5643a64db6f88dae96e2acc349` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL581 其他信息公众 | component / publication_page | candidate | `0e20b4f1b21f670c3d98acea4fae11968c4079961e894e9bb95f8d92a063d3fa` | `d96f301d4b96eb801bfdc3c9ced02afad03da3f6ccc22d1ea622aca9390c702f`, `1756fdc9f5c4581aede824f7dd9b20a27562730bc42f4263eb17cd964df3fe71` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL582 其他信息公开 | component / publication_page | candidate | `b155837fdffba80a4b652b4f61ab481f23cacc8e07679577352c0562efa63eeb` | `410be5fa2c22116326b0a3d494f5cba27b73708e20d52bb14a5198ee79f7e1e7`, `9f2c66280550908bbad4f38698a506782736bee688f9ad37f9ab82efd0132351` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL584 结算相关信息 | component / publication_page | candidate | `6db6deeddd5e70b7881425dbe9baee8c569487d6b0ce02a176a396195e2ea4a9` | `9dcbdb31a44c5ede7438d2053d57838bd5e956d642ad4012bf4db1625898b7c4`, `5773de993194280302de77d3b027f4c07b8700af221f578042ed762d361510e6` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL585 公开信息 | component / publication_page | candidate | `2b26e352fe0e3ae5e163ef1fa483a0896122f0e41b4d2cd8dea07e770ff6e8a1` | `148383d4b12ea1bf62c9c12db76f3051ecb281e0f0223e94ebf1d52835082a7d`, `3eecf3506c7fb21a534a90db7074ba53df6679a42707870581fc0f70a6faaaa1` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B16 实现与回放

完整离线测试 1087 项，1018 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`8d26e6b7ec3ffa0467633e72a30be6309d5e2a4dfe069da8010c053309140ad0`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL588 交易机构基本信息 | component / publication_page | candidate | `0aaa8916370acbc928b39047c25391a9ae3944d8ef4e7ef586abe3d77e16f44f` | `47a4bf15ba3ce0d00481cc08a6760efd97afac764347682ef3ef2c1e801aef1d`, `4a22796e9cf59f34a5f18936a23789bc6403ec076d641cb96164ebc3823c0483` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL589 交易机构经审计的收支总体情况 | component / publication_page | candidate | `cb1bec673af8bed203ae647bbc1f91ef509af347fc067f42be985716fc428c1c` | `b18cb31308895d77af26aa17515fde3f41171f2118a8f80c3e0c52f9054901a2`, `b348ee6cc88a615c5475d88a1072ad3d09ef51eb4d84f20584a0d7cf8188e82a` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL591 基本信息 | component / publication_page | candidate | `37f2984132670fb0905094b1aeaf6f641059d6b20f7c27809cc4f706fd3b7892` | `3d651849a6483518f501c1ba3a4c8953b4d2102ccaad110c8999df001ce6b071`, `e3512cafed2b00d2eb1412a2a4c6af3d0290ce3dd2b652a6a510a29fe0e3002f` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL592 关联信息 | component / publication_page | candidate | `39810cbf3e7c25fb5f1f1a20cbbb7711b7ad613f48e06d60ea524f30e6f444d1` | `482096fe85d1b230844a2fcf1f41d18aa63fbb9817e3dac07ee95471fbabee4e`, `830fa27b2da4c04369bac9b754c64d969bc4fcb4cdc90442179511ee21381473` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL593 电力业务许可证 | component / publication_page | candidate | `0ce13deeab1fa2d29ba02aced024a4e270c4c1348796a4a6d362f49f884b9ef0` | 缺配对截图 / 别名复用 | 1份解码、0份已映射页面一致；1组旧页面行数不一致，不用于验收；单位/业务合计和全部边界未验收 |
| JL594 发电企业信息 | component / member_page | candidate | `5d7924fbf087ec7886d374dfaef7fb4c3f67fb9dbcf21c1df99d208a7d31154a` | `937f3e24d539faa39b1493f68840b9afff509e52c956925562f47d2abe620f2d`, `c05911816e7e87a1bcd1f01bd47038e7712f90a273f0f7f9d52c91a7e5dd3861` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL595 售电公司信息 | component / member_page | candidate | `864bf3798f46d2a165b81143017eaaec359985d1fad0b965868a3c0786073f9f` | `bbeeff9be22f5442c2ac88a0250cbcaab7e342ef81748c2168ee187d1ec58fcb`, `78bf56a6efd698ad681eef6de582d17e4987635d6c71cfba3e1af6c6795a834a` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL596 电力用户信息 | component / member_page | candidate | `ba2e1432c128f47570b0ad58d54c7e7e4f32fa07bdd298c0791791c05c299b70` | `fce8a8f67a7bb63e070ee45a118ae79777641767929984777fcad4a70f48a3c5`, `6654af680e29088445041d1e1449caa11a7465b4404f03efce3bdea8dbc7a919` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL597 新型主体信息 | component / member_page | candidate | `081f24052392d6d8f684f39f0e3feca0db1a216d2ed82cff910f9475085a32b3` | `981f28d5aab86e4c21363af8652c7ea3c452fdccb391b186dc79f4d8ce767196`, `a407438268f6e1d430d67eef058bc764bbb8392ac4639bda058b9c65e3959b7e` | 1份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B17 实现与回放

完整离线测试 1087 项，1018 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`544f76a2e901d34a7d29727d1587d200cd429f43f726310bd720d585b52e701b`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL225 获取披露信息 | component / pagehelper_page | candidate | `2bb9384428190efed5ca22bdc224528ce1fc5384c6f586706857407b09039f5f` | `adbb0eb3301f391c8a2538ff2d4977667a0ead454ff4411101fac6bb53715e36`, `a12085a0afbe189730b7ef43db868d4e4e6dfb64fd86d515f65e4775f9f33e73` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL226 延期披露公示 | component / pagehelper_page | candidate | `49ccd307c2bc2f51331897c76ec909ad4360e66726f6373a8547e59fe311fa00` | `e95d6257cc7fcad7059f68ac4df6308482869d3267c431754640aa00e5c7323b`, `15af14659213d2b6c5c80b722823d0c50a5a570f9f837abe1992773964cc2d85` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL227 临时信息 | component / pagehelper_page | candidate | `49ccd307c2bc2f51331897c76ec909ad4360e66726f6373a8547e59fe311fa00` | `59696fa7ea6d9213e948eb9a594ff73c9c13a951fa798f83c71bf9ed3de4fee0` | 1份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL236 发电机组检修总容量 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `bea44cd3326bddd8aeb7ee3510c0507cd7b8612ba30a755814de2948a434b76c`, `a4e845ea0c75ad8b9ba7bfbba0c0c6f090da1b2b5a372a89e3cdbe6c7a97039b` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL256 获利回收费用 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `7cd705a76b5bdacf08068eb04544bf7aa97f79e658cff0eaee7161501d6befcc`, `68d71e18b470f5e294fa730a4b92b6ecdf7980876f53d2d1f1422c06bc9a5853` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL257 限高限低考核费用 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `15cea0d08664c4e1d51363ecc37ff3dc73e4aa0e805ded0461e0de44cffc1790`, `68d71e18b470f5e294fa730a4b92b6ecdf7980876f53d2d1f1422c06bc9a5853` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL258 发电能力变更考核费用 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `632779444c4602718cb9e396fa034a23b7095c7e978bea9191b8341c51a12e73`, `68d71e18b470f5e294fa730a4b92b6ecdf7980876f53d2d1f1422c06bc9a5853` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL259 机组必开必停补偿费用 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `9062d0cd4a04909cff8055da184d8134649f3868ef6176b69aabf69704f2d413`, `68d71e18b470f5e294fa730a4b92b6ecdf7980876f53d2d1f1422c06bc9a5853` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL267 调频申报范围 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `5d17e7de6d83665d98e950f37530ff27e0033c45f741399eadbd08503d4303c9`, `94b9a3f35b3a4ec5584621bbf8cfaa0faee25e75ab88ffbcc229522757ea0d14` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B18 实现与回放

完整离线测试 1087 项，1018 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`d4b6ded7aefface063583ffcff4dd1edf0070138a358e6f7d20c7d36d3bab0b6`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL268 机组启动补偿费用 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `fa17b2703bad9d57eecc1bc8683f5849d137b5201510f0f4e887265d582d60a4`, `befbf546d6aabb700faff72544e7c0303d64f77caddadd8358c47da0b2506236` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL269 调频补偿费用 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `3b122144ba5f89ecc4368c77f2233263b9326dae06742ec68e552a247903ce9d`, `4134ddf3ac196c64ef0d8be92dcf7105fa78f644bd62c1effbc0cc80649faf0b` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL270 新能源超额获利回收费用 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `ae7a67638a66df782e03fe5983e6b11e7d8d46c7133ec0fedc5622f23af4e4c1`, `acf95ece6937413884f93cf1497263d7eeb8dcaaf9769bef3a6cedcc92a1bfd6` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL271 新能源场站短期功率预测 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `41b20d6dda5dea9b5889a80a56e4ae4121a935f37c5a08e1842cd9c8754e975b`, `11823c0d755e39e3a5ff3240eb2374f6b57ff96e43a6479c337d55d712849904` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL272 新能源场站超短期功率预测 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `8b5bb7887ca1c428a710e5917aaf11411196ab2719ae1c9a503f2c3b0c083354`, `11823c0d755e39e3a5ff3240eb2374f6b57ff96e43a6479c337d55d712849904` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL276 日前发电计划24点 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `03804f50e1d69f70e10b9730eec9d4accc9a07bfda0ed347c445ea9ffbfb793d`, `f1428d5120428c126e192364b27144720c35460bdb52a240aaea64800920912a` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL277 实时发电计划24点 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `d7b217cbab42e85240808529f8f5584a1da734c4a5ac00b3f9e78d7f352a08c2`, `f1428d5120428c126e192364b27144720c35460bdb52a240aaea64800920912a` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL278 日前发电预计划 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `e56a98a9977fa9e7c072f32c6780905496ba903c1a1456d8d818c947bafa6017`, `1a1e871eb22ea1993d53310850180a3cbd56c04fe1c58c7906db94187c7a3a6f` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B19 实现与回放

完整离线测试 1088 项，1019 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`29f090d1d2f99bd97acbd8e4db78a7c2bf3593d5181454a17bd95436f28e1fce`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL279 日前调频出清结果 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `172ab9818e5860c8528e5cec93e42439e71b1b8dd5f39acf4188f28c9f0c554a`, `c87724b3d37a727cecb8380d0f06fe6c2ce2f8b2eebcb21efcd9b313a27378d7` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL283 实时市场发电计划 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `f00758d7703054766a4d78aa6d8b2b66e23ec7266dd5139827509d43ffbf7b5a`, `209a36f0e72fe95d7c32a0b3d21714242d655682a270c63fc610b8e83b79fd14` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL286 实时调频出清结果 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `a74c69d5ec6f0ae5638fdfc1405f827cac1254593375e207b1c70bc9a3be6c48`, `c87724b3d37a727cecb8380d0f06fe6c2ce2f8b2eebcb21efcd9b313a27378d7` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL290 重要线路停运披露 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `01d8a73a3f06a37fe7d4a077944e7ca2d805f9e8a358a22197a6bd58683e1e41`, `9f8741ea4c1db2341318bcafea5a6f4d46c242efd804dd83ee25e62a611eb88a` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL304 基础运营信息 | component / pagehelper_page | candidate | `2bb9384428190efed5ca22bdc224528ce1fc5384c6f586706857407b09039f5f` | `a7279c1f093f45ffaf4cb6eeeb4bd9c633a110ab6f24e042ac2ca35291912734`, `e5118029cb4a83e75c5812e4718b7fda77f72bdc186006d635bb07afb260ac36` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL306 定期报告 | component / pagehelper_page | candidate | `49ccd307c2bc2f51331897c76ec909ad4360e66726f6373a8547e59fe311fa00` | `1f68ef8cabf98bf9338c38d25d32c16aa41171373dfb709c16b4543ee42c81b7` | 1份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL307 临时信息 | component / pagehelper_page | candidate | `49ccd307c2bc2f51331897c76ec909ad4360e66726f6373a8547e59fe311fa00` | `f87f725a03f3dc4d169938c18afffcfdb4dfe2a1838f247338a5a5a7dfbbd43c` | 1份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL318 电力用户历史用电信息 | component / pagehelper_page | candidate | `d7d3ec26268ebe5374412e693fa5dc20b4b4dd7728d65e4deef0ff46fbfe2770` | `cb4d8ffa6168480bb1bd9140380a5dd942cbcc669cf9424cf5a4310d5c13c268`, `8f08de7a0079c8f0bb9a88e84305c1cfd9d4fd1c39cce6f80543b3e9879532db` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B20 实现与回放

完整离线测试 1088 项，1019 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`6b0e31116cf191c5d3fbf76414031b36d578cb431b0942124588c53d8f3631f9`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL456 辅助服务调用原则 | component / publication_page | candidate | 无已绑定数据原件 | `b3f0c77bdd7c6562381acbd90f98fa93fcf86a5beddb1c34c500f0f6ccb5dcbf`, `4adc0949fb6967e526b085581c75e5a42fe7d055a4d68838d4e05e844938e75f` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL496 省间联络线输电曲线预测 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | `2bd6722e05141b6e820deebbad51e18ce52d1836b1299c04431802ba4666c106`, `28efc422fbb6dcc0db39646e61689fe4ed7e16cf86f0e9e487b7e8e155fd26da` | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL520 省间联络线输电容量分配结果 | component / publication_page | candidate | 无已绑定数据原件 | `401ade480d2518d687c52298832148e5e56e066a1faab2f45a7c0013c921e8d3`, `4adc0949fb6967e526b085581c75e5a42fe7d055a4d68838d4e05e844938e75f` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL521 省间联络线输电容量预留 | component / publication_page | candidate | 无已绑定数据原件 | `22fc5d653254e9e4ad4ded30a8f654f0eaf23ed680b7ee612259e99bdfa71905`, `4adc0949fb6967e526b085581c75e5a42fe7d055a4d68838d4e05e844938e75f` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL552 平衡市场交易电量、价格 | component / publication_page | candidate | 无已绑定数据原件 | `ff4b2f190978cf230ad01893e4c85b0b096c4ce616f3a16f8a90edb7ddfe5c29`, `4adc0949fb6967e526b085581c75e5a42fe7d055a4d68838d4e05e844938e75f` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL567 再调度费用及明细 | component / publication_page | candidate | 无已绑定数据原件 | `a4006cba08ce70b8ca64846ef2e38eaef73555307c2be25b6b77b33f43deae58`, `4adc0949fb6967e526b085581c75e5a42fe7d055a4d68838d4e05e844938e75f` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL577 市场暂停、中止、重新启动情况（调度） | component / publication_page | candidate | 无已绑定数据原件 | `0578026a144c325b010e313c400beec72f5be7fbee58a14d7f7ea3d71e002cd2`, `4adc0949fb6967e526b085581c75e5a42fe7d055a4d68838d4e05e844938e75f` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL578 市场干预情况原始日志（交易） | component / publication_page | candidate | 无已绑定数据原件 | `78bddd4cf21d2f7dc247d6a7b3737c04659709aba19b048350918c1822f71a3a`, `4adc0949fb6967e526b085581c75e5a42fe7d055a4d68838d4e05e844938e75f` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |

### JL2-B21 实现与回放

完整离线测试 1088 项，1019 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`1519f74076ab001cb4ee07a82a9ea2cd2ce17d96fe1fbd6e53f40fc85b30d6ca`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL480 必开必停机组名单及总容量 | component / mybatis_page | candidate | `ddda97b92ab9f207d69b679dfac97422989132d4b95317e6f25249ef8de7c3b4`, `2f9ae0511d207a7e4d3d3e333f777b8af1ac1d3dd97ee912327b6fb55d5729ed` | 缺配对截图 / 别名复用 | 2份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL481 开停机不满最小约束时间机组名单 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `547c3622f711c67aa37d7839b8da813664786fa9a62781fd47f8d4d0f9601f51` | 缺配对截图 / 别名复用 | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL486 节点分配因子 | component / mybatis_page | candidate | `62791028a30ad7d4e92d4cc5b34eac450ac0d170da431a8746335021092d3235`, `2ef33be785ae9ebb1929b7754456fe930f76e4c2b520468909c9599ccfe2b78a`, `667ad07ddf4c2ef41a8ae9c72862b0de5301fbccaeb29bc6b3c5d4fd4317cc49`, `2cee05d396d316f50111a18e6a171137665ea1d2bf882a74876fbb8854116671` | 缺配对截图 / 别名复用 | 4份解码、4份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL491 系统负荷预测（月） | component / mybatis_page | candidate | `383e73d1a4788d911c7f6bfb12d757d9d657523dcb6b3eca2bcbdfa73ff8bc36`, `66e63af0f5fcac1d848938722bca4c7339d5dfd1eec7ff35a766f166b530f36f` | 缺配对截图 / 别名复用 | 2份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL492 系统负荷预测（周） | component / mybatis_page | candidate | `eb4160554005972c0c49c584c3bb760628bb5ee50cf75fb9139f1258cece1e59`, `8fe22ab64321fc36ff3c90674ef73c5d628c95f8158beff05e06836fcc966da8`, `1f6e5156e9ff60d953c43d6ac0f76f1346499cf9f6b2da71fd8edd00c3bcd7f4` | 缺配对截图 / 别名复用 | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL493 系统负荷预测（日） | component / unreviewed | candidate | 无已绑定数据原件 | 缺配对截图 / 别名复用 | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL495 电力电量供需平衡预测（日） | component / mybatis_page | candidate | `c16fad88e08acc8cba03f5d7a24de53ddd02088ef7359fc3c675e498fe08ffa5`, `69ab164de6fd70c143571b2d6018bfd5490cd582b102a8e46356d991257286e3`, `0b7a22be5f4a88d7d04ec09c97cd4b82ca943866f5007a4f86c2fc88c74738b8` | 缺配对截图 / 别名复用 | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL497 发电总出力预测 | component / mybatis_page | candidate | `817a0db7f165dca4beec27b4eaf6bb9f4120b5408176c54c48bc9bf7d06a921d`, `f9c902ecb3a1591aaef81f29f8eff985e05fd1d2d8840a8455f655e4457cb293`, `73d8748f18768985d7e2aa8bc54f66adc30e1ae5ebb84eb51ee4c19b98eb30fb` | 缺配对截图 / 别名复用 | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL498 非市场机组总出力预测 | component / mybatis_page | candidate | `292b2bbf14a5cab36f8047624da73fa21c537690d584bef2a6048b274ed6e045`, `d3bfdb8272223089cfd8c696645d69357a9b20b6e717dff3bbdde904abb2e4e0`, `3cda8fb28ffd74b30daa55a532ddd49cff1bcb35b396a35e71b89baee6b652f0` | 缺配对截图 / 别名复用 | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B22 实现与回放

完整离线测试 1088 项，1019 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`1df35474a512f63d34b424db2c22070aca8ef4c3204a5608e75bc5fed186c076`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL499 新能源总出力预测（周） | component / mybatis_page | candidate | `0fa611448e1e01fc03795771293942a49936658a373a16e10072f5a7bd76008a`, `05e06226b76b70279dffcb9c19fd9d45f5252168c538de01bb6a3125817d6cd9`, `bb7042f90cf61bd361fa6cc8b4f0b7a66a78f9805e0e403accf0d571399685c0` | 缺配对截图 / 别名复用 | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL501 水电（含抽蓄）总出力预测（周） | component / mybatis_page | candidate | `d9b292556eab7f6cde10ec7f8e1b39b6f0e35d159fe8a236028f83f16afb6bbf`, `be04a67abc2b40671eb3c5317080a9e3c1e47f3a4845791bb5a9aed0c29ac1a6`, `b4e93b922dd2cd9b422d28c29a43edf4a526853361730ef9c2fe1f9f7936690e`, `ee98c1657f5db12d3085d2b1f37f0437e31687bf0905d1981f942dd2effd6cf8` | 缺配对截图 / 别名复用 | 4份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL502 水电（含抽蓄）总出力预测（日） | component / mybatis_page | candidate | `a36027f250893974a47a8458e980fe472e943eb660070f890f3dc5f2af615932`, `7c633aa2b193b2dff7d214d93828ca73596644ac2af2aa84db5473d06a9eda1a`, `69b25c66fba2af9e5942f0c8ae92b4602f0a9e34c93351bfb3175a55d3dc7647` | 缺配对截图 / 别名复用 | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL504 机组状态 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `33a90259463cf67f5e797f7cccf39db4eea298a3b849512a6347abfec751c18f`, `04053f0d355e49e127357f7e10f21937dde5481bc57a7972149ab5b7b2ebc929` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL505 发电总出力 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `5e8fd1ef5354348e41cf3030bdce13beee8659437bc9710ce168b871da943fce`, `1fc1b50380bc6dec717556638609deeaf98ef11a2e64b78e011e67be4d1b7455` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL506 非市场机组总出力 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `c47fc157b227d1d06f609d742840984844a2b9b36a1c981680e1b1dde6468e39`, `34142bd34a2e091b17d3ebf48279004eb540e034f2a9ff2ad307369ccf0dd703` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL507 新能源总出力 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `559661e3eb8c845ea802681043e64c0dfa8fc23e438b84aa0042606625ab9f32`, `71117135bc1aeff3234d2c6e01ed679212c9340947c328ae8b361de889b0db2d` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL508 水电（含抽蓄）总出力 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `6d94916481800c33e50b0280e863ee6e053ced79edc79664785d30ea21b22689`, `724c16d0c3d6ad8f3675bbdb307a0e511e6feda4fc6c41e7c817259a738e13ed` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL509 实际负荷 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `aacbebbf15e8b5cdf0cd8ef6481d216bb59bd50a9866fa814ea6d5afa37ed6fa`, `c0becc352810eae3f476118d7ec76a4b994219d36654ab20686d31c8bf7a9f4c` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B23 实现与回放

完整离线测试 1088 项，1019 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`67a1c2430f1ac52702825a9bfecfff4f4afef30179a211f5164e31e4cb7223f3`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL510 系统备用信息 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `ede464e3052177fd8fba445d4c242716d7f0613b2c062e36d4c420077bcbc2ce`, `f8bea7746c24dd6db5cc38a448d89acf96049a074b3686ba5c08c40cb2ed29b5` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL511 重要通道实际输电情况 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `d0e8a0b8e66a8a829e1dca9c9b252f7ae2c1f31cfe42463b4580b45e705457c9`, `0dafe17f1e57b1f42ec9630c0736b8ffc5c524038742f633b63cc921eae64cbb` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL512 实际运行输电断面约束情况 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `8b4452d1ad2ec8c89d50368bd479e5f1bf126fd34a81a92e286687f8c03f6f19`, `38b3e0753066920913494ce865e0205f825acc07562ba14312769c589a462f4b` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL513 省间联络线输电情况 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `0786e414c167632b0614e6677eee764f9c26fc7a10e4c9923abe31a225ed976b`, `189860a51806b8c144a345ea281164b8a670e1cba49d206ddc2bff49c240c28b` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL514 重要线路与变压器平均潮流 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `f28f9b2e3b21b1fb872dbcc99f82e05d4567e5414e9b43f0452aa5e9fdee56ef`, `cda49d2b8a1ce85ff1f57e725cfac95a6aac8e84a17d944db590675ec945c3cd` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL517 重要线路实际停运情况 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | 缺配对截图 / 别名复用 | 1份解码、0份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL518 发电机组非停情况 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `e4ffbd8bab4b21cd3067c6bb5a6915fdcd4e5f0a0d72ba14a2b7badbfbb7cf90` | 缺配对截图 / 别名复用 | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL543 日前市场阻塞价格 | component / mybatis_page | candidate | `45ef3376f3d9c8d64d1646cf49bed93cb276619f1102c7376329b8ff09201acd`, `16cb93ae6224843d898748864600d562251d793066766fb2abb4cc6dd9e6816c`, `c7e76805b606adee66f98dbd3df06607ab78ed7edeedff0c54bf9d655a284737`, `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `d7845f2394cdeffd1eb205766f4b0cc182552272a9b45a7309c5e42107e88e9c` | 缺配对截图 / 别名复用 | 5份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL544 实时市场阻塞价格 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `0403ce9780d75e363e5fdf0301d97102d9e02668c1a080ea6bddafe4ba36d1f2` | 缺配对截图 / 别名复用 | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B24 实现与回放

完整离线测试 1088 项，1019 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`06ee0ae9d1dd521d7efa38f87a98e11d61f9412ff49f474f92d9a8d845cdae3c`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL545 日前市场电能量价格 | component / mybatis_page | candidate | `092dfb2351a00b14909fe67b8281989f1cd2090ecf3d75ee67876b21f8759ab6`, `d0a672796134417a40be0950c8c72ce16bab251dd3ec668381dcedc45b2d4796`, `f92d51cfc9e6d7cf1dc885f0f3c8254aa0313fb7171898989fcb4d9ff24aad82`, `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737` | 缺配对截图 / 别名复用 | 4份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL546 实时市场电能量价格 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `e33789fc2ea4f32324b9339f84e1ca29045046741a56bd28de12c740e96048a8` | 缺配对截图 / 别名复用 | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL547 日前市场母线节点价格 | component / mybatis_page | candidate | `8d62232060a81ec3602a9997ff05d4ee16643a1d0ed571690abd3701d4b9d1b0`, `635cbce82e6fc95926d09f8ff69c0e072f3a0f320f3a60eb386cb7d8e4cd1b49`, `526ccf2ad4fa8cfb5194c71b70d8353a42dfcb2db35cad6f2f75591f4d2ab0b9`, `48a0a11e7069fdd82399371e3eeae9797f79f8a79cfc29c11626332089687354` | 缺配对截图 / 别名复用 | 4份解码、4份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL548 实时市场母线节点价格 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `ac30bb58508ca46936d1987503e1c5830d55a99b801c3e81df043bc8ec32a4c6` | 缺配对截图 / 别名复用 | 2份解码、1份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL549 日前现货市场申报、出清信息 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `6bcc01edf6df9044b6e713ddf565bd02a2be8bf816f8eb3e2b96336b89689108`, `6853b592680a94e0bd9520cc0185a12727b78b7fd710f59bc815ca6d39f5fcef` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL550 实时现货市场申报、出清信息 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `f04628a57242fa671deb97a824d2e4be0e0837129842a2b12155810f58fac62a`, `c9c76e79e9041f8342a10f28f382d541e983a757a80704ec3bf6e5dc087e5c2a` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL553 辅助服务需求总量 | component / mybatis_page | candidate | `5fc276dd4355f0c58a3881a65273fb4b7e2a93514be88968ce58361d6f1fa674`, `533a4571d3bd24d10669a2865b19cff71db1df821129b874b83acfd90cc6e2ba`, `6ffc3b3efef2039be31f4cbaf76ffc28ad207f72e661e89754812cdafca6d389` | 缺配对截图 / 别名复用 | 3份解码、3份已映射页面一致；单位/业务合计和全部边界未验收 |
| JL555 辅助服务市场申报、出清信息 | component / mybatis_page | candidate | `b8a6aefd629414cb7a4fec277fece0423ad88a502e76690bd5330b4dbf9a4737`, `11aff6b783231e895d808f3a5b1fb33e6db8647dd02ba96fb7b04e34f8980f80`, `8c1920b16077fa3c01fc6d969a08945a0b7076112ed828e55ef15c92acbfe058` | 缺配对截图 / 别名复用 | 3份解码、2份已映射页面一致；单位/业务合计和全部边界未验收 |

### JL2-B25 实现与回放

完整离线测试 1088 项，1019 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`b82dbd3f8122913d744efaed4396d2547a4bd1da29ee5c091ba1022f1f1914cf`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL228 自主信息披露 | component / unreviewed | candidate | 无已绑定数据原件 | `c7b6032d43ff1a9eb16aeeb58ab7773ad4665d76717e60150506c983ac3dfa93` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL231 系统负荷预测（日） | component / unreviewed | candidate | 无已绑定数据原件 | 缺配对截图 / 别名复用 | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL301 一屏可视 | component / unreviewed | candidate | 无已绑定数据原件 | 缺配对截图 / 别名复用 | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL303 市场主体公开信息 | component / unreviewed | candidate | 无已绑定数据原件 | `ffbada075c65d3d763afd7450f43ec1c6fc1534dde91fb2454990f129669eabe` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL305 实时信息 | component / unreviewed | candidate | 无已绑定数据原件 | `9d11c148929a66d5d976a81e292a38fd95cadf16d33606f17bc121e3bbd89a91`, `13cd0c8876cf6cc672e506f304e47ac0110b6a7adf6d8b1dbad5f4dfca83327e` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL312 交易电量完成情况 | component / unreviewed | candidate | 无已绑定数据原件 | `91c4a446f72342ce301cafb47c1315495bb9e8ddec9120eb392efa017a1446fe` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |

### JL2-B26 实现与回放

完整离线测试 1088 项，1019 通过、69 跳过、0 失败。回放使用既有原件，只读按 SHA 校验；解析结果存 mzz 私有 `evidence/jl2_20261120/replays/`。新增业务请求 0，正式 attempt 不可用，全部保持 candidate。回执 SHA：`16e5f9d8ce7102a4c7ddb739e8b0d59df8740972e962dd4b964de8ae49c39162`。

| 指标 | 传输 / 解析 | 状态 | 原件 SHA | 截图 SHA | 核对结果与问题 |
| --- | --- | --- | --- | --- | --- |
| JL313 公开企业基本信息 | component / unreviewed | candidate | 无已绑定数据原件 | `fb6f51b7667d6d0a3c00364120d317a0c967002bafa15cf663d6bf193b43bc4d` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL314 配售电企业补充信息 | component / unreviewed | candidate | 无已绑定数据原件 | `76d5e29abe800bffbea3db3eaedc18da50db4571a6367ac99e1cb87e34f6f6b8` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL315 从业人员情况 | component / unreviewed | candidate | 无已绑定数据原件 | `b7b3ab75145349b4a44405b1592756942546461591128a0e10a20c4b321241a3` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL316 关联企业信息 | component / unreviewed | candidate | 无已绑定数据原件 | `bedf64c63e2778e2682c3bbcacaf221a108a784b3b4367047912375133c75c25` | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL317 新能源弃电信息披露 | component / unreviewed | candidate | 无已绑定数据原件 | 缺配对截图 / 别名复用 | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |
| JL319 售电公司综合信息 | component / unreviewed | candidate | 无已绑定数据原件 | 缺配对截图 / 别名复用 | 0份解码、0份已映射页面一致；缺可绑定表格；单位/业务合计和全部边界未验收 |

## JL-2 最终离线交付与未验收范围

2026-11-20 已完成分类先行提交和 26 批规格提交，218 个数据候选各有有效 DatasetSpec。195 项回放了 215 份去重网络原件，共 369 次指标/原件引用，全部通过原始字段与首末行保留核对；271 组已映射页面比较一致。23 项没有可绑定的网络行原件，清单如下：JL228, JL231, JL301, JL303, JL305, JL312, JL313, JL314, JL315, JL316, JL317, JL319, JL454, JL456, JL463, JL493, JL520, JL521, JL523, JL552, JL567, JL577, JL578。不把旧空字典、辅助配置或页面快照伪装成网络数据原件。

全部状态仍为 `candidate`，sampled/verified/enabled 均为 0；`official_attempt_id` 均为 null，没有启用采集。所有页面绑定脚本均标注尚待线上验证；13 项未观察到业务响应形态的候选直接拒绝调度。空样本规格显式禁止未经审查接受首次非空结构。公共解码路由尚不包含吉林，本次只提供省内离线入口，未改公共 CLI、Engine、spec 或 transport 来绕过门禁。

完整离线测试：1094 项，1023 通过、71 跳过、0 失败；采用指定 Python 3.12。含 PDF 依赖的运行时另跑吉林专项 39 项，39 通过、0 跳过。全套 71 个跳过中含本机缺 PDF 依赖的两项，这两项已在上述运行时实际通过。每个批次提交前均跑完整离线套件，详细数字见各批记录。

两个细则已下载原件另做纯离线 PDF 回放：27 份、85 页、全部原件 SHA 匹配；保存每页的原始网格、表头、单元格位置、空字符串、合并单元格 null、零值、负值与说明函文本。25 份月度报表有 6316 个编号行（其中 2025-10 原件自身两行编号 145，原样保留）；24 份编号连续，另外两份追补为四列表。当前不把跨月变化的 44/45/46 列自动映射为统一业务字段，不宣称业务合计验收通过。附件引用、下载文件和正式 attempt 分别记账。

### 线上计数与异常

本阶段 check-only 返回 unknown_session/dashboard_shell 后，网站动作始终暂停，业务请求 0/1500、单指标最大 0/10。结束只读复核累计仍为 874，observe、screenshots、operations 三个文件 SHA 与阶段基线一致，block 不存在。没有新业务异常，因此“业务异常三 SHA 表”无新增行；会话检查本身不伪装成业务异常或已登录。

| 项目 | 时间 | 结果 | block SHA | observe SHA | operations SHA |
| --- | --- | --- | --- | --- | --- |
| 会话前置检查（非业务请求） | 2026-11-20 15:20:11+08:00 | unknown_session / dashboard_shell；线上停止 | 不存在 | `4b738cd2128ccbbe3cf65852c0ccbfbb439e9f800a0bb1677eaac2dd92647b64` | `7d223ea5106094775cabc79982dac002147237995023b7eb8477741c273d5ed2` |

JL285、JL295 各有一组旧页面行数不一致，均排除验收；JL593 存在辅助权限拒绝，网络 2 行与当时错误页表格不绑定，继续缺证。原侦察六处被覆盖截图等历史问题仍按 JL-1 清单保留，本阶段未将其升级为通过。

### 成本的两种可审核口径

分类表保守保留 5 个尚有语义歧义的入口（JL475、JL496、JL500、JL516、JL551）为独立成本，已确认别名不重复计数：已测容量情景 12,894,210 次 / 149.24 天；各页面已出现最大容量的条件情景 1,593,985 次 / 18.45 天。若把这 5 项都证明可复用已有源入口，最大容量情景降到 698,773 次 / 8.09 天。两种均不含响应、导航、鉴权和附件下载耗时，也不是实采全年总数。

吉林现货已出现最大 200 行；仅 JL296 200 非空有原件。山西有按天 XLSX 导出，吉林尚未获得相同导出的真实按钮/函数/响应证据。不能通过猜 1000 或直连新接口压成本；“几天内”目标目前受最大 200 行和可能重复入口的语义证明限制。

### 仍需后续条件

1. 用户本人恢复吉林登录，fleet check-only 确认 logged_in，再按现有授权补缺日期、末页、非默认选项和最早非空日期；不重开旧异常。
2. 公共 owner 审核有界 sample、吉林解码路由，以及前置菜单/原生日期事件的一次请求绑定；现有脚本采用已加载页面，不能宣称可独立完成全站调度。
3. 原生详情/附件下载尚缺吉林组件方法和请求端点的成套证据。本轮已做附件元数据和原有 PDF 解析，不填虚构 download 规格，不直接构造受限请求。
4. 单位、字段语义和业务合计仍须逐字段验收；`period.start` 暂按用户目标窗起点声明并明确未证明最早非空，不能作为网站历史可用起点证据。

本阶段仅修改吉林路径、本省纯解析器、吉林测试和本文件。JL-1 已有公共改动需一并审阅：`pmos/pmos/recon.py`（业务响应归档、可见 frame、稳定结果等待）和 `pmos/pmos/browser/inspection.py`（真实 Element 树、GUID 定位与展开）；涉及 f0461fb7、57fd9015、52227468、96714108、ea0cc36d。本阶段未再次修改这两个文件，也没有修改 ObserveGate、transport、CLI、Engine、spec 或其他省。

完成范围为全部候选规格、解析器、离线回放与缺口记录；线上补证、正式状态升级和生产启用仍未完成。未 push、未合并公共分支。机器可读汇总见 `provinces/jilin/adaptation_coverage.json`。

## JL-0 / JL-1 历史记录

# 吉林 PMOS 适配方案与发布目录部署

本文件记录吉林（省 ID `jilin`、菜单编号前缀 `JL`）接入统一 PMOS 的准备。GATE-2 合并和文档提交 `b457a0a9540099fef7b940e1a243b24aef3fd1e8` 已验收。本轮按信箱任务 `JL-1-1` 将发布格式定为 `private_files: {}`，新增中文提交 C 后，用 C 在本机直接校验、打包并部署到 mzz 的新发布目录，只创建空数据根、执行只读检查；实际执行结果写入该轮信箱汇报。此次部署不包含站点访问、CDP 连接或浏览器/VNC/单元操作，不运行 menu-tree、menu-observe、capture、fleet login，不 push；菜单侦察仍待后续授权。

站点地址是用户按国网惯例给出的待核对值；登录后的第一步由用户在浏览器中核对页面实际地址。吉林自己的数据目录固定为 mzz 的 `/home/mzz/pmos-data/jilin/`（用户表述的 `~/pmos-data/jilin/`），不进 Git。

## 工作区和边界

- 基线仓库是 `/Users/yunyu/Desktop/sd_crawler-merge` 的 `merge/five-provinces`，基线提交 SHA 为 `0494e6c402220526cafe39afb23a9b4a67452901`（提交：`fleet VNC：陕西 VNC 声明可选 password_file，单元改用 -rfbauth`）。
- 已按用户指定建立 `/Users/yunyu/Desktop/PMOS项目/worktree/jilin`，分支为 `province/jilin-adapt`。基线目录保持只读，没有在里面提交。
- 第 0 步首个文档提交为 `ac2dbd59da7117e55521b7f6c3e66bae9181b92f`，第 0 步验收终点为 `cf3a2d1ae7621f4af84e46b0b5d965df7510b200`。GATE-1 公共提交 `78e97176798dfec4df7473993498abf48984f99e` 已由合并提交 `1a8d4d64607ed6faceabe90f069823e3b3cb2134` 合入，配置提交为 `36c57425baf56c5055ff0b12294e565c1e8e4f59`，登录口径提交为 `804ed2d32b4d74d3dc0eaff509c6d8a1089bc5ba`。GATE-2 已验收公共提交 `7522fb066df89537e3d64866262272f24e1dcdec` 已用 `--no-ff` 无冲突合入于 `6464d81a0c86709fac82215daef4d840c7b2bacf`，其后文档提交 `b457a0a9540099fef7b940e1a243b24aef3fd1e8` 已验收。本轮只新增格式结论的中文文档提交，不 amend、不 rebase、不新合分支。
- 本分支允许的路径只有 `pmos/provinces/jilin/`、`pmos/pmos/adapters/jilin.py`、`pmos/docs/JILIN_ADAPTATION.md` 和吉林自己的 `pmos/tests/test_jilin_*.py`。本轮信箱要求相对 GATE-2 合并提交只改吉林目录或本文件；本轮实际只修订本文件。公共门禁、ObserveGate 和测试来自已批准的公共分支合并，本分支不另改公共代码或测试，不建数据集规格；AGENTS 和 province.json 保持已验收内容。
- 黑龙江、天津的目录、规格、文档、worktree 和端口不在本分支范围内；根仓库 `/Users/yunyu/Desktop/sd_crawler` 的已有未提交改动没有触碰、切分支、stash 或提交。全程不 push。

## 先读资料后的架构理解

PMOS 把省份差异放在 `provinces/<id>/province.json`、`datasets/*.json`、页面脚本和省份 decoder 中，共用 `Province`、`DatasetSpec`、`Engine`、`Ledger`、`Archive`、节流和故障分类。规格声明周期、范围、请求传输（`fetch`、`component`、`native`、`ui` 或 FineReport 适配路径）、响应形态和来源证据；它们只描述已核实的请求与校验，不自行生成签名或加密参数。`Engine` 在发送前建立 attempt 和任务身份，响应结束后按省份策略节流；`Ledger` 保留 pending、saved、empty、denied、failed、unknown 等事实，禁止把未知结果自动当成可重发；`Archive` 以原始字节 SHA256、回执和 manifest 存档；解析器把原字段、零值、负值、空值和缺值留在受控结构中。

浏览器路径是 Python Playwright 启动后通过 `pmos/pmos/browser/attach.py` 的 `chromium.connect_over_cdp` 连接已经运行的 Chrome；连接必须是回环 CDP，profile 只用于进程归属核对，PMOS 不读取 profile。组件和 native 传输调用页面自己的函数，由页面完成 token、签名和换票；`fetch` 只在页面先出现同一路径的模板后按声明字段替换。FineReport 有独立的页面表单队列、阶段校验和 96 点/分页校验，不能把一次 UI 操作简单算成一次网站请求。

`Province` 只根据已有 `province.json` 注册省份。`province_ids()` 会遍历所有含 `province.json` 的目录；第 0 步因此没有创建吉林配置。公共 GATE-1 合入后已创建吉林配置，CLI 注册后先经过三省常量和 `release.mode` 两道锁，再按已合入公共门禁的当前命令范围分派，不继承旧白名单的执行权限。

`pmos/provinces/jilin/province.json` 已明确写入：`id: "jilin"`、`name: "吉林"`、待登录后核对的 `origin: "https://pmos.jl.sgcc.com.cn"`、`release.mode: "adapting"`、业务响应结束间隔 `policy.response_interval_seconds: 5`、超时 `request_timeout_seconds: 45`；浏览器为回环 CDP `http://127.0.0.1:9232`、profile 路径字符串 `~/pmos-browser/jilin`、`request_gate: true`、`page_url_contains: null`。`browser.note` 现注明浏览器、VNC 和登录全由 fleet 负责，当前由用户手动登录，已接好的 `--login-only` 由用户和 fleet 会话决定解锁。网络为明确的 `network.mode: "direct"`，保留用户直连原话。`session.keepalive_dataset` 和 `probe` 均为 `null`、采集顺序为空；配置中策略的默认数值不构成保活、探测、预算或运行授权。

主线声明 Python 3.11+。`pmos/pmos/legacy.py` 和 `pmos/pmos/recovery/catalog.py` 的相关函数调用 `hashlib.file_digest`，在 Python 3.10 上执行这些函数会失败。吉林后续直接使用总监工已安装的共用 Python 3.15.2 虚拟环境和 Playwright 1.63.0，通过 CDP 附加系统 Chrome，不另装或升级包。

## 第 1～6 步计划

依据只读工作流 `/Users/yunyu/Desktop/sd_crawler/docs/新省份适配工作流_Codex.md` 和已验收意见编排。每一步完成后提交并停下来汇报，收到下一步指令后再推进；本轮授权发布目录部署和只读核对，不提前生成现场清单、截图、规格或服务文件。

第 1 步开始前要记住：`candidate` 从录到的请求生成规格时，body 和 query 可能保留真实的机组名、企业名或 ID。规格进 Git 前必须逐项检查 `request.body`、`request.query`、`scopes`、`name`、`source` 及其他引用字段；真实选项值和映射只放数据目录，提交的 `scopes` 使用脱敏标识。详见 `NEW_PROVINCE_GATE.md`「规格进入 Git 前的检查」，不能只靠现有凭据脱敏判断可提交。

| 步骤 | 计划产物和边界 | 进入条件 |
| --- | --- | --- |
| 第 1 步：侦察全站，逐个打开菜单 | 通过 CDP 附加 fleet 起好的吉林浏览器，先用 menu-tree 读取当前已加载菜单树，再用实际菜单 ID 分批观察，首批只开 1 个菜单；后续再整理 JL 编号清单。每个菜单记录路径和 ID、页面类型、统计周期、筛选条件和已加载下拉选项、分页与导出按钮；未加载选项单列待交互核实、页面自己发出的业务请求的方法、路径和参数名（不记真实参数值）。每个菜单截两张 PNG 原图 `landing_full.png`、`landing_area.png`，登记截图清单；生成结构清单 `pmos/provinces/jilin/inventory.json`（照冀北格式）、`pmos/provinces/jilin/inventory_summary.md` 和数据目录内的 `evidence/指标截图总览.docx`（每个菜单一页）。按 2026-11-19 用户已定的口径记账和计数；配置已明确直连，运行配置继续明确写出直连。 | 公共 GATE-1 已在 `1a8d4d64607ed6faceabe90f069823e3b3cb2134` 以 `--no-ff` 合入；GATE-2-r2 已在 `6464d81a0c86709fac82215daef4d840c7b2bacf` 用 `--no-ff` 合入，现场前还须完成发布包验收和路径检查；fleet 已经起好吉林的浏览器和 VNC（显示 `:5` / CDP `9232` / VNC `5905`）；当前由用户本人在 VNC 的唯一吉林标签页里登录、核对实际站点，并在 PMOS 侦察挂接前用 `fleet login jilin --check-only` 确认已登录；本次侦察范围和预算已获用户批准，执行时带非空 `--approval` 并先记操作日志。 |
| 第 2 步：分类，定适配顺序 | 给要采的每个指标确定传输方式、可复用解析器及不能复用的原因，写清周期、选项组合（`scopes`）、分页和返回格式；按 2026-01-01 至执行当天估算业务数据请求数和按规定业务请求间隔所需天数，静态资源和登录换票另列估计数。按相同页面类型分批，每批 5～10 个，写入本文件的适配队列。 | 第 1 步清单、截图文档和异常报告已交付；用户已看过并明确哪些指标要采、哪些暂缓；请求量按 2026-11-19 用户已定口径分别估算业务请求与静态资源、登录换票。 |
| 第 3 步：逐批适配 | 每个指标依次：① 写 `candidate` 规格、必要的页面脚本/纯解析器和脱敏夹具，逐项检查提交字段并跑离线测试；② 报告抽样日期、选项和请求数，用户同意后通过另行审查的有界抽样入口带原话 `--approval` 抽样一次，按 SHA256 存档；③ 在同一天、同一选项的结果页截整页和数据区域两张 PNG，关联 attempt 编号，核对行数、第一行和最后一行、合计、单位、字段含义、空值与 0，并写入规格 `history`；④ 对无数据日期、分页（如有）和非默认选项补边界抽样，每次先批准再请求并截图；⑤ 核实最早有数据的日期，确定 `period.start`，核对一致才改为 `sampled` 或 `verified`，不一致保持 `candidate` 并记原因。每批更新截图文档和逐指标状态表后提交汇报。 | 用户已指定当前批次的 5～10 个指标；公共分支已按 `NEW_PROVINCE_GATE.md`「第 3 步抽样放行建议，须另审」完成并审查有界抽样通路、请求预算和停止机制，再合入吉林；当前 `sample` 仍关闭。每次线上抽样前候选的离线测试通过，日期/选项/真实业务请求数已获用户批准并有非空 `--approval`；既有失败或未知结果未获批准不得重发。 |
| 第 4 步：小额度试运行，然后采全年 | 先给出小额度试运行计划，用户同意后执行；汇报成功/空/失败/未知分布、存档数、浏览器/驱动/Python 内存和平均请求耗时，核对长时间使用是否需要换页。再获用户同意后改为 `enabled`；先用 `backfill --dry-run` 给出 2026-01-01 至执行当天的补采计划，获批后补采；接入每日新任务和保活，核实“停采约 1 小时就掉登录”在吉林是否成立。 | 所有要采的指标已达到 `verified`，样本、边界、截图和离线证据齐全；公共分支已单独审查第 4 步的 `enable`、`run`、`backfill`、`accept`、`start` 等权限；用户批准试运行计划，并分别批准启用、补采、每日任务和保活范围。 |
| 第 5 步：常驻运行，接入 fleet，发布 r1 | 由监工在公共代码中准备服务与 fleet 健康检查、告警、每日摘要接入，服务写 `UMask=0077`、数据目录权限 `0700`；浏览器/VNC 的启动脚本和 systemd 单元由 fleet-design 会话提供，本分支不写；登录全由 fleet 负责，当前用户在 VNC 手动登录，已接好的 `--login-only` 仍锁着，解锁由用户和 fleet 会话决定；本省适配不碰登录、滑块和验证码，只用 `fleet login jilin --check-only` 查看登录状态；运行配置写明直连；制作、校验 r1 发布包和 `SHA256SUMS`，部署前先交用户看。 | 第 4 步试运行和采集/保活行为已验收；总监工已审查所需公共代码；真实主机清单改动先说明，服务安装及 r1 部署均按用户后续授权执行。 |
| 第 6 步：收尾、全量回归和合并审查 | 补齐本文件的范围、逐指标状态、截图文档位置与 SHA、已知问题、维护命令和人工介入条件；跑全部测试，包括其他省；中文提交后在合并前停下来，由 Claude 审查；推 GitHub 公开镜像前扫描截图、真实 ID、企业/人名和原始数据。 | 第 5 步 r1 和运行证据已交付，已知问题逐项明确；全量测试和公开镜像扫描结果可审阅；Claude 审查后再按授权合并，推送另按用户批准执行；本次 GATE-2 本地准备不向主线合并或 push。 |

第 1 步截图固定存入 `/home/mzz/pmos-data/jilin/evidence/screenshots/<JL编号>/landing_full.png` 和 `landing_area.png`，保留 PNG 原图、不压缩、不进 Git。统一登记到 `/home/mzz/pmos-data/jilin/evidence/screenshots.jsonl`，记录菜单编号、菜单路径、截图时间、窗口大小、文件名、SHA256，以及页面显示的日期和筛选值。实际筛选值、下拉选项和原始页面证据保留在数据目录；Git 中的 inventory 只写脱敏结构和参数名。

第 3 步每次抽样和边界抽样都保存同日期、同选项的两张 PNG 原图，存入 `/home/mzz/pmos-data/jilin/evidence/screenshots/<指标ID>/`，文件名为 `<日期>_<选项>_result_full.png` 和对应的 `_area.png`；登记到同一 `screenshots.jsonl` 并关联 attempt 编号。每批状态表逐项列出状态、抽样日期、截图文件、核对结果和问题。截图文档保存为 `/home/mzz/pmos-data/jilin/evidence/指标截图总览.docx`，每个菜单一页，附菜单路径和截图 SHA；参考 `liaoning/maintenance/build_metric_screenshot_document.py`，每批完成后更新，不把文档或截图提交 Git。

## 命令行放行方案

以公共分支 `province/new-provinces-base` 已合入的 `pmos/docs/NEW_PROVINCE_GATE.md` 为准。本节记录 GATE-2-r2 的实际范围；本分支不细化或实现公共门禁。

1. 放行须过两道锁：代码常量 `{heilongjiang, jilin, tianjin}`，加上 `province.json` 的 `release.mode: "adapting"`。两道都满足才放行，判断写在门禁代码里，不能只靠本省配置、环境变量或命令行参数开启。
2. 只读放行 `check`、`datasets`、`status`、`status --mail`、`health`。这些调用不需要审批，不写操作日志、不为缺失实例创建目录，也不为门禁取得代码提交号；`status --mail` 只输出 JSON，不发邮件。
3. `capture` 必须带非空的 `--approval` 用户原话，先持久化操作意图再连接已运行浏览器，只被动记录页面自己发出的请求；不点击菜单、不导航、不刷新、不重置框架、不创建 worker、保活或自动重试。有预算的自动菜单侦察使用 `menu-observe`；本轮不运行任何页面命令。
4. `candidate` 离线从已有 capture 生成规格，不联网、不需要审批；进入处理器前仍须持久化操作日志，`approval` 记为 `null`。capture、candidate、menu-tree、menu-observe 均在日志 `flush`、`fsync` 成功后才动作，日志或代码提交号获取失败即拒绝。三个页面命令共用实例排他锁和人工阻断检查，不能换 PMOS_DATA 绕过；candidate 不占页面锁。候选规格须按上文逐项检查后才能进入 Git。
5. `menu-tree`、`menu-observe` 和独立的 `ObserveGate` 已随 GATE-2-r2 合入，两个菜单命令都要求非空用户原话。menu-tree 只读当前已加载 DOM、组件和路由，零业务发送；menu-observe 先被动核对树，再按明确菜单和正整数业务预算顺序观察。原 `RequestGate` 保持独立。`sample` 仍关闭，第 3 步须按 `NEW_PROVINCE_GATE.md`「第 3 步抽样放行建议，须另审」另审有界采样通路，不能靠放开常驻 `run` 执行抽样。
6. 其余已注册的新省命令统一报 `adapting_command_disabled:<命令>`，包括 `try-report`、`run`、`sample`、`enable`、`accept`、`start`、`backfill` 等；顶层 `new-province` 保持原发行版拒绝，没有解析器的命令由 argparse 拒绝。五省（`anhui`、`jibei`、`liaoning`、`shaanxi`、`shanxi`）和 `testland` 的原解析器和白名单保持原样，公共测试逐省核对原拒绝及分派行为；冀北的适配命令在 argparse 层被拒，不为统一错误码扩展解析器。
7. 侦察的分类、间隔和预算以 2026-11-19 总监工验收的 GATE-2-r2 为准：business 包括所有同源 xhr/fetch，以及同源任意资源类型的非 GET/HEAD 请求，排除精确匹配的 background/auth 路径；一次一个、按上次响应结束到下次发出等待吉林规定的 5 秒，并在发送前记账扣额。static、auth、background、other 分别逐条计数，不占业务预算或间隔；后台普通业务失败只记账，401/403/412/429 等安全信号仍停止。计数规则不替代具体用户原话和预算批准。
8. 公共 GATE-1 和 GATE-2 已合入，吉林 `province.json` 已明确 `policy.response_interval_seconds: 5`、`request_timeout_seconds: 45` 和 `release.mode: "adapting"`；本轮不改配置，也不自行增加后台路径。门禁测试仍由公共分支负责，本轮只验证发布包和部署后的只读路径，不新增门禁测试。

## 第 1 步：在 mzz 上怎么跑

本节保留现场执行方案。本轮 JL-1-1 仅授权部署和只读核对，读树与菜单侦察仍不执行。命令中的提交 C、日期、原话、菜单 ID 和预算 N 都是占位符，必须在监工核对后替换，不沿用旧省或此前其他动作的批准。

### 前置条件：三件事齐了才跑 menu-tree

1. fleet 先问用户，取得启动批准后在 mzz 起好吉林浏览器和 VNC：单元 `pmos-jilin-browser` / `pmos-jilin-vnc`，显示 `:5`、CDP `9232`、VNC `5905`（Mac 转发 `15905`）。吉林 profile 为 `~/pmos-browser/jilin`，不占其他省资源。
2. 用户在 VNC 手动登录；首次 Chrome 是空白页，由用户在地址栏输入吉林站点。监工用 `fleet login jilin --check-only` 确认输出 `logged_in`。check-only 会另开临时页访问 dashboard，绝不能与侦察同时运行；检查结束后确认浏览器只剩一个吉林站点标签页，同一浏览器不跑其他自动化。
3. 用户给出本次读菜单树的原话，监工逐字写入任务文件，再原样作为 `--approval`。仅有公共门禁通过、服务已启动或历史“同意”都不足以开始读树。

### 部署方式和发布根

本轮按任务使用格式结论修订后的本省分支提交 C，用 `git archive` 只取其 `pmos/` 子树，并去掉外层 `pmos/` 前缀。发布根就是 PMOS 的 `REPO`，根下直接有 `pmos/` Python 包、`provinces/`、`docs/`、`RELEASE.json` 和 `SHA256SUMS`；不再多嵌套一层项目目录。

在档案根补齐 `RELEASE.json` 和 `SHA256SUMS`，按 `fleet/fleet/release_package.py` 的 `release_metadata()` 校验：

| 字段 | 内容 |
| --- | --- |
| schema | `"pmos-release/1"` |
| province | `"jilin"` |
| commit | `<本次提交C的完整40位SHA>` |
| built_at | C 提交的含时区时间，用同一值确定目录日期 |
| file_count | 载荷文件数，整数，不含 RELEASE.json、SHA256SUMS |
| sums_sha256 | SHA256SUMS 原字节的 SHA256 |
| private_files | 一律写空对象 `{}`，本轮没有私有文件输入 |

`SHA256SUMS` 对所有载荷文件按 UTF-8 路径字节排序，每行是 `SHA256`、两个空格、相对路径和换行；不包含两个元数据文件。只用已提交 Git 对象，不加入凭据或任何私有输入。

**发布格式结论：`RELEASE.json` 的 `private_files` 一律写空对象 `{}`。**这与 `fleet/fleet/release_package.py` 的 `release_metadata()` 要求一致。必须用实际包文件读出的 `{相对路径: bytes}` 直接调用 `validate_contents(contents, "jilin", C)` 通过，不在内存里改字段后代替原包通过，不修改 fleet 绕过校验。只有直接校验通过的包才打成 tar、计算 SHA256 并复制。

目标新目录为 `/home/mzz/pmos-releases/jilin-<YYYYMMDD>-<C前12位>/`，名称按 `release_package.directory_name()` 从元数据的省、built_at 日期和 C 前 12 位计算。必须创建新目录，目标已存在（包括链接）就停止，不覆盖旧目录或留下同名半成品。发布目录及其中目录权限 `0700`；数据目录权限 `0700`。全部命令先设 `umask 077`，所有运行使用共用 Python `/home/mzz/.venvs/pmos-py315/bin/python`，不安装或升级包。

实例根固定 `PMOS_DATA=/home/mzz/pmos-data`，吉林实例是 `/home/mzz/pmos-data/jilin/`，各条命令保持一致，不能把发布根当实例根。本轮只建空的 `/home/mzz/pmos-data` 根（不存在时 `mkdir -m 700`），不建 jilin 子目录。首次运行页面命令前先做下列只读检查；初次尚无实例时 health 应为 `instance_exists: false`，两条检查不应创建吉林实例或操作日志。需要实例时由后续获批动作在 `umask 077` 下创建并核对权限，不为只读检查提前造一个实例。

```sh
cd "/home/mzz/pmos-releases/jilin-<YYYYMMDD>-<C前12位>" && umask 077 && PMOS_DATA=/home/mzz/pmos-data /home/mzz/.venvs/pmos-py315/bin/python -B -m pmos jilin check
cd "/home/mzz/pmos-releases/jilin-<YYYYMMDD>-<C前12位>" && umask 077 && PMOS_DATA=/home/mzz/pmos-data /home/mzz/.venvs/pmos-py315/bin/python -B -m pmos jilin health
```

核对 check 的 ok 和数据集数，health 的 `code_root` 必须指向所选发布目录，`release.commit` 为 C，`instance_exists` 与当前没有实例的阶段一致。只读命令本身不查询代码提交号来源；本机演练另在导出包内离线调用 `_adapting_code_revision()`，明确核对 `(C, "release")`，避免把 check 成功当作来源已经核实。

### 读菜单树与第一批侦察

三项前提齐全、包和路径检查完成后，读当前已加载菜单树：

```sh
cd "/home/mzz/pmos-releases/jilin-<YYYYMMDD>-<C前12位>" && umask 077 && PMOS_DATA=/home/mzz/pmos-data /home/mzz/.venvs/pmos-py315/bin/python -B -m pmos jilin menu-tree --approval "<用户读菜单树的原话>"
```

查看 `/home/mzz/pmos-data/jilin/evidence/menu_tree.json`：schema 为 `pmos-menu-tree/1`，覆盖范围仅为 `currently_loaded_dom_and_routes_only`；逐项核对菜单 ID/路由、路径、来源、层级、frame 和 `truncated`。正常完成时 `business` 和 `business_seen` 必须都为 0。未加载、隐藏权限或需要远程才能拿到的菜单不能算已覆盖；truncated、缺菜单和其他 partial 单列。

树产生且页面实际情况经过监工审阅后，监工再提出业务请求预算 N，由用户明确批准；不能预填 N、按菜单数猜次数、自动补预算或复用其他批准。总监工已定第一批只开 **1 个菜单**，选择树中已加载且能唯一打开的实际页面节点：

```sh
cd "/home/mzz/pmos-releases/jilin-<YYYYMMDD>-<C前12位>" && umask 077 && PMOS_DATA=/home/mzz/pmos-data /home/mzz/.venvs/pmos-py315/bin/python -B -m pmos jilin menu-observe --menus "<1个吉林菜单ID>" --max-business-requests "<用户批准的N>" --approval "<该批用户原话>"
```

预算 N 是整批已放行的 business 请求总数，发送前扣额，不因失败退还；business 同时最多一个在途，响应结束至下次发送至少 5 秒。第 N 次后停止新业务准入，等待已发请求结束，后续业务记 not_sent；取得部分页面也不自动重开或增加预算。background、auth、static、other 逐条登记和分类计数，不占 N。命令结束后原页面定时器和 service worker 仍归浏览器 owner，不能把侦察退出当作浏览器全站网络静默。

每批结束向监工汇报：

- `operations.jsonl` 中的批准原话、代码 SHA 和 `code_sha_source`。
- 实际打开及未打开的菜单，业务预算剩余或耗尽状态。
- business、static、auth、background、other 五类请求计数，以及 blocked 数；已发、not_sent、unknown 分开。
- PNG 文件路径和 SHA，以及 screenshots.jsonl 等清单的 SHA。
- 周期、筛选控件和已有选项、分页及导出线索；哪些控件需交互加载，哪些未找到数据区。
- partial 和 unknown 逐项单列，不冒充全站覆盖或完成验收；本轮工具不替代后续脱敏 inventory 和截图文档整理。

### 故障处理、截图和 Git 边界

故障后只报告原因、最后在途或未明请求，以及已经写下的文件；若有持久阻断，报告 `/home/mzz/pmos-data/jilin/state/block.json` 的路径。被动模式发现尚未发送的业务尝试时会 abort，报告 `observation_tree_business_attempt`、not_sent、零业务发送且无 block；不能据此要求清除不存在的阻断。安全信号、已发未明和证据故障等按公共门禁保留 block，后续页面命令拒绝。任何情况都不自行删 block、换 PMOS_DATA、重试、重登或补预算。

截图、menu_tree.json、observe.jsonl、screenshots.jsonl 只放 `/home/mzz/pmos-data/jilin/evidence/`，不进 Git；截图目录为 `screenshots/<菜单键>/`，正常保存 `landing_full.png` 和 `landing_area.png` 原字节，找不到数据区则明确标记并不制造替代裁剪。菜单 ID 不适合作目录时由工具用稳定摘要名，清单保留菜单 ID/路径与实际文件名。证据目录权限 `0700`，私有文件权限 `0600`，截图和清单登记 SHA。操作日志和 block 也只在同一个实例目录中保留。

将来进入 Git 的 `inventory.json` 只写脱敏结构、周期和参数名，不写真正的选项值、主体名称或 ID；真实选项和映射继续仅放数据目录。候选规格仍逐项检查 request.body、request.query、scopes、name、source 等字段。

## 分支纪律和公共分支同步

CLI 门禁、ObserveGate、门禁测试和其他公共代码由公共分支处理，需要时报给监工；吉林只修改本省允许路径。GATE-1 合并提交为 `1a8d4d64607ed6faceabe90f069823e3b3cb2134`，GATE-2-r2 已无冲突合入于 `6464d81a0c86709fac82215daef4d840c7b2bacf`。fleet 的三省浏览器/VNC 和登录入口已在 `44d2b43335dcdda538ee261b55985d0346b2939c` 接好并合入 `merge/five-provinces`，尚未进入吉林分支，仍待公共分支后续合入；吉林本轮不合 merge/five-provinces，也不写启动脚本或 systemd 单元。后续公共部署准备好后，仍在吉林 worktree 用 `git merge --no-ff province/new-provinces-base` 同步，不 rebase。公共路径冲突交监工审查，不用本省副本覆盖公共实现；不修改黑龙江、天津或其他省份来消除冲突。每次提交说明均用中文。

## 冀北的“先列菜单、再生成候选规格”方法

冀北不是先凭标题写规格。`pmos/pmos/migration/jibei.py` 的 `build_inventory()` 读取受控的 `config/dataset_catalog.json`、`config/adapter_registry.json` 和 `state/menu_bindings.json`，核对同一站点、市场、182 个菜单 GUID、源码绑定和 SHA，生成不含凭据的 `pmos/provinces/jibei/inventory.json` 菜单清单。清单把菜单分成公告、主体列表、首页聚合和独立主体服务，保留历史状态、路径、组件、infoCode 和页大小；不把没有证据的菜单伪装成规格。

随后 `first_page_specs()` 只从清单中选择有明确历史资格、路径和 infoCode 的普通公告/主体列表，按实际 infoCode 和页面组件计算路径与 tab，绑定第一页的页码/页大小、市场和菜单 GUID，生成 `candidate` 的 `DatasetSpec`。特殊 JB091/JB159 等不强塞进普通候选；后续页只有在父页已验证、连续、绑定未漂移时才构造。吉林沿用“先清单、后候选”的原则：第 1 步固定 JL 菜单清单和页面绑定，第 2 步按用户范围分类排队，第 3 步才逐批写候选规格。

## mzz 共用环境及只读核对

总监工已按用户原话“给mzz装最新的python”“把爬虫要的环境都装好”准备好三省共用环境。此前于 2026-11-19 11:26:39（北京时间）通过 `ssh mzz` 只读核对解释器版本、包元数据、路径、Chrome 版本和 umask；当时没有安装包、启动 Playwright 驱动、连接 CDP 或访问站点。本轮部署时只读复核 Python 与 Playwright 版本，不安装或升级包。

| 项目 | 结果 |
| --- | --- |
| Python 解释器 | `/home/mzz/.local/bin/python3.15`，实测 Python 3.15.2 |
| 三省共用虚拟环境 | `/home/mzz/.venvs/pmos-py315/bin/python`，实测 Python 3.15.2，`sys.prefix` 为 `/home/mzz/.venvs/pmos-py315` |
| Playwright | 1.63.0，必须保持此版本 |
| 原件解析和截图文档依赖 | olefile 0.47、xlrd 2.0.2、pdfplumber 0.11.10、Pillow 13.0.0、python-docx 1.2.0，均在共用虚拟环境内 |
| 系统浏览器 | `/usr/bin/google-chrome`，实测 Google Chrome 158.0.8127.36；PMOS 通过 CDP 连接 |
| 默认 umask | 实测 `0002`；新建文件可能同组可写，fleet 的安全检查会拒绝 |
| mzz 离线验证 | 用户提供的总监工结果：PMOS 离线测试 950 个通过；本轮没有在 mzz 复跑测试 |
| 主机资源参考 | 初次只读核对为 `jetson-orin`、`aarch64`、8 核、15 GiB 内存，约 13 GiB available；本轮未更改主机配置 |

`pmos/pmos/browser/driver_memory.cjs` 只认可已经审过的驱动 SHA；未经审查升级 Playwright 会报 `unreviewed_playwright_driver`，版本也固定检查 1.63.0。吉林使用上述共用虚拟环境，不自己安装或升级任何包，不执行 `playwright install`，也不需要安装系统 Node；Python Playwright 使用其随包驱动，通过 CDP 连接系统 Chrome 158。

吉林后续由 fleet/公共代码生成的服务单元必须写 `UMask=0077`，部署文件必须明确创建并核对数据目录权限 `0700`，不能依赖登录 shell 的默认 umask 或人工记忆；本分支不写启动脚本或 systemd 单元。本轮只创建获批的新发布目录及空数据根，统一 `umask 077`，核对目录 `0700`、文件 `0600`，不改既有服务文件或其他省份。

初次只读核对时，mzz 的 11 个 Chrome 进程合计约 1.21 GiB RSS，Xvfb 约 84 MiB RSS。这是陕西当时的观察值，不是吉林保证值；给吉林独立 Chrome、Playwright 随包驱动、Xvfb、VNC 预留约 1.5～2 GiB，资源预算仍需在第 1 步前由总监工结合三省加陕西的 cgroup 和实际增长确认。15 GiB 总内存下，三省新会话的初始预留合计约 4.5～6 GiB；页面堆增长、FineReport 和大附件会改变峰值，不能用一次 RSS 读数替代运行时准入。

## 浏览器和 VNC

用户原话：“这个mzz网络可以直接连接三个省份不用配置代理”。mzz 直连吉林站点，不配置代理。`province.json` 已明确写出直连，后续运行配置继续明确写出直连，不靠默认值。

浏览器、VNC 和登录全由 fleet 负责。当前由用户在 VNC 里手动登录；用户已有“要自动登陆”的要求，fleet 的 `--login-only` 已接好但锁着，目前调用会在重启浏览器之前以 `sms_unconfigured` 拒绝。解锁要等短信能转进飞书、`~/Desktop/滑块` 加上三省站点，再由用户和 fleet 会话决定。本省适配不碰登录、滑块和验证码，只用 `fleet login jilin --check-only` 查看是否已登录；本轮信箱任务没有执行该命令。

资源和登录行为以 `merge/five-provinces` 中 `44d2b43335dcdda538ee261b55985d0346b2939c` 的 `fleet/docs/NEW_PROVINCES.md` 为准。`JL-0-r4` 已通过 `git show` 只读核对该文件；它尚未进入本分支，后续由公共分支合入，再由吉林以 `--no-ff` 同步。本分支不修改 fleet、不写启动脚本或 systemd 单元。

- 资源固定为显示 `:5`、CDP `9232`、VNC `5905`（Mac 本地转发端口 `15905`），profile `~/pmos-browser/jilin`；浏览器单元为 `pmos-jilin-browser`，VNC 单元为 `pmos-jilin-vnc`。吉林采集数据目录仍为 `/home/mzz/pmos-data/jilin/`。这些值写入私有 fleet 主机清单和吉林运行配置，端口/目录冲突在启动前拒绝；服务单元的 `UMask=0077` 由公共实现保证。
- 用户通过 SSH 隧道把 Mac 回环端口 `15905` 转发到 mzz 的 `127.0.0.1:5905`，VNC 客户端连接本机 `127.0.0.1:15905`，避开冀北在 Mac 使用的 `5901` 一段端口；用户亲自在 VNC 中输入账号、完成短信/证书和验证码，PMOS 不处理这些内容。
- 第一次手动登录时，fleet 起的浏览器单元没有起始页，Chrome 起来是空白页；用户要自己在 VNC 的 Chrome 地址栏输入站点地址 `https://pmos.jl.sgcc.com.cn`。登录后核对实际地址，再用 `fleet login jilin --check-only` 确认；`logged_in` 才算确认，`unknown_session` 不能直接当作登录已过期。
- `--check-only` 会临时打开后台页载入 dashboard 后关闭；应在 PMOS 侦察挂接前按相应授权执行，不与侦察并行，以免临时页请求混入侦察计数。本省适配只查看检查结果，登录、滑块和验证码的实现及后续解锁均交 fleet。
- `fleet browser start` 必须核对 CDP 监听归属、profile 参数、Xvfb 显示、父子进程和 cgroup；`pmos` 只用 Playwright `connect_over_cdp` 附加，不自行启动第二个 Chrome。浏览器里只保留一个吉林站点标签页。
- 第 1 步侦察只附加 fleet 已经起好的浏览器；公共门禁和 `GATE-2` 观察模式已合入并通过测试、fleet 登录状态检查已确认后，才按本次 `--approval` 执行。共用 Python/Playwright 环境已就绪，吉林不安装或升级包。

直连被拒、超时，或返回 401、403、412、429 时，照硬性规则立即停下来报告，不自行换线路；跳回登录页、出现验证码或“访问频繁”也立即停止，失败或结果不明不自动重发。本轮不测试站点可达性。

## 复用判断（均为猜测，待第 1 步核实）

下面只记录可能的复用方向，不写入任何吉林规格，也不表示已证明吉林页面相同：

| 可能复用 | 猜测依据 | 第 1 步要核实的证据 |
| --- | --- | --- |
| 辽宁 FineReport：`pmos/pmos/finereport.py`、`pmos/pmos/browser/finereport.py` | 吉林和辽宁同属东北、用户称为国网新一代交易平台，可能有相同 `spotgoods`/FineReport 表单、映射和 96 点网格 | 菜单打开后的 iframe 路由、映射接口、FR 阶段、控件名、分页和会话结束答复；核实后才决定是否复用 `finereport` 校验 |
| 辽宁 component 写法 | 组件规格能让页面自己算 token/签名，适合国网 Vue 页面和菜单点开后的查询 | Vue 组件名、唯一 `viewId`/infoCode、原生方法和伴随请求集合；不能因字段名相似就套用 |
| 山西 `fetch` | 若吉林导出端点由页面先发出稳定模板，可能只需按页面模板回放 | 同一路径的页面请求、必要 headers 的来源、周期字段和模板寿命；不把 fetch 当作绕过页面签名 |
| 安徽 `ui` 导出 | 若吉林只有人工筛选、查询、导出按钮，UI 传输可能比猜 API 安全 | 菜单层级、字段标签、查询/导出按钮和每步伴随请求；按 11-19 用户定的口径记账、计数 |
| 冀北菜单清单、公告分页和候选生成 | 冀北已证明先固化菜单 GUID/组件/infoCode，再生成第一页候选；吉林有 `JL` 前缀，可能适用同一清单模型 | 登录后菜单树、分页字段、总数/页码、公告附件字段、菜单变更和页面绑定；通过 SHA 固定脱敏清单后才生成候选 |

## 本地命令验证（JL-0-gate）

以下为已验收的 `JL-0-gate` 验证记录：当时在本 worktree 的 `pmos/` 下，用 `/Users/yunyu/.local/bin/python3.12 -B -m pmos` 实际执行以下 12 条调用。`PMOS_DATA` 指向 `TemporaryDirectory` 创建的空临时目录；表中的 `fixture`、日期和“本地拒绝路径验证”只用于走到拒绝门禁，不是线上身份或用户批准。

| 命令参数 | 退出码 | 输出摘要和结论 |
| --- | --- | --- |
| `jilin check` | 0 | `ok: true`，datasets/enabled 均为 0，keepalive_dataset 为 null |
| `jilin datasets` | 0 | `[]`，没有任何数据集规格 |
| `jilin status` | 0 | `exists: false`，tasks/attempts 为空 |
| `jilin status --mail` | 0 | 本地 JSON，文件数和请求数为 0，没有发邮件 |
| `jilin health` | 0 | `schema: "pmos-health/1"`，`instance_exists: false`，缺实例字段列入 unavailable |
| `jilin capture` | 2 | argparse 拒绝：缺少必填 `--approval` |
| `jilin capture --approval "   "` | 2 | `approval_required` |
| `jilin try-report fixture 2026-11-19 --approval "本地拒绝路径验证" --wait 0` | 2 | `adapting_command_disabled:try-report` |
| `jilin run` | 2 | `adapting_command_disabled:run` |
| `jilin sample fixture 2026-11-19 --wait 0` | 2 | `adapting_command_disabled:sample` |
| `liaoning capture` | 2 | `offline_release_live_actions_disabled` |
| `jibei capture` | 2 | argparse 的 `invalid choice`，只允许 check/datasets/review-work |

每条调用后均检查临时根目录为空；五条只读调用后和全部 12 条调用后又核对：`$PMOS_DATA/jilin` 不存在，没有 `operations.jsonl`，worktree 中也没有 `pmos/var/jilin`。退出上下文后临时目录已删除。`Province.load()` 和 `browser_config()` 本地加载成功，`policy.extra` 为空，datasets 为 0；缺少 `datasets/` 不影响 check，无需建空目录。

`status` 的 `release: "offline_only"` 是共享原处理器的固定展示值，未据此改公共代码；实际新省门禁已读取本省 `release.mode: "adapting"`。当前没有运行实例，status 的展示和 `--mail` 的“正常”不能当作吉林已上线或健康验收。有效审批的 capture、candidate 均未执行，也没有连接浏览器。

## 测试记录（已验收 JL-0-gate2）

以下为已验收的 JL-0-gate2 历史测试记录：2026-11-19 在吉林 worktree 复跑两组测试，使用 `/Users/yunyu/.local/bin/python3.12`（3.12.13）。当时 GATE-2-r2 已合入，吉林既有配置不变；fleet 的 `44d2b433` 尚未合入本分支。JL-1-1 只修订文档格式结论，代码和测试不变，不重复这两套历史测试；本轮验证是发布包直接校验、远端 SHA256/清单/权限，以及部署后的指定只读命令，实际结果写入本轮信箱汇报。

```sh
# 工作目录：/Users/yunyu/Desktop/PMOS项目/worktree/jilin
/Users/yunyu/.local/bin/python3.12 -B pmos/tools/test_offline.py

# 工作目录：/Users/yunyu/Desktop/PMOS项目/worktree/jilin/fleet
/Users/yunyu/.local/bin/python3.12 -B -m unittest discover -s tests
```

| 测试 | 总数 | 通过 | 跳过 | 失败 | 错误 | 运行时间 |
| --- | --- | --- | --- | --- | --- | --- |
| PMOS 离线 | 1034 | 967 | 67 | 0 | 0 | 29.150 秒 |
| fleet | 944 | 933 | 10 | 1 | 0 | 66.982 秒 |

原始汇总分别为 `Ran 1034 tests / OK (skipped=67)`（退出码 0）和 `Ran 944 tests / FAILED (failures=1, skipped=10)`（退出码 1）。`unittest` 的总数包含跳过项，表中通过数分别是 1034−67=967、944−10−1=933。

fleet 唯一失败是 `fleet/tests/test_chrome_cgroup.py` 中 `SupervisorEnvWhitelistTests.test_supervisor_script_whitelists_env_for_both_xvfb_and_chrome`：Mac 的 `__CF_USER_TEXT_ENCODING` 出现在 Chrome 环境白名单之外。这一失败在基线和初次第 0 步测试中已经存在，本轮未修改该代码、测试或环境来规避失败。

PMOS 结果与已验收 GATE-2-r2 的 1034 / 967 / 67 / 0 一致；相对 GATE-1-r2 增加 50 项公共测试，其中四项真浏览器夹具在完整离线入口按 opt-in 规则跳过。本轮没有启动夹具浏览器，没有因吉林 province.json 引入遍历省份或其他公共测试失败。fleet 数字和唯一失败均与基线相同。本分支没有自行新增或修改测试文件，也没有改其他省份；公共门禁测试仍由公共分支负责。

本轮文档提交后使用该 C 按固定空对象格式构包，直接调用 fleet.validate_contents；部署时核对本机与 mzz 的 tar SHA256、逐文件校验和、目录/文件权限，再按任务执行只读检查。任一意外都在当前步骤停止并汇报，不修复、重试或绕过。部署和只读授权不包含现场侦察。

## 当前状态与后续进入条件

1. 架构和冀北流程已经按本地资料核对：先固定菜单/请求证据，再生成候选规格；共用 Engine/Ledger/Archive，页面签名只由 component/native/ui/FineReport 页面函数完成。
2. 六步计划已对齐指定工作流：全站侦察和截图 → 分类分批 → 逐批候选/抽样/截图核对 → 小额度试运行与全年补采 → 服务/fleet/r1 → 收尾、全量测试和 Claude 合并审查。复用方向仍标为“待第 1 步核实”，本轮不写规格。
3. 公共 GATE-1 和 GATE-2-r2 均已通过 `--no-ff` 合入，吉林配置保持 adapting、5 秒间隔和直连。原 12 条 CLI 验证和全量离线测试属于已验收历史记录；本轮验证发布包及部署后的只读路径。以 `NEW_PROVINCE_GATE.md` 为准，menu-tree/menu-observe 已具备公共门禁，但实际动作仍须专门原话和预算；`sample` 仍关闭，抽样按第 3 步建议另审。
4. mzz 共用 Python 3.15.2、Playwright 1.63.0 和解析依赖已安装，吉林只复用，不装或升级。发布格式已定为 private_files 空对象，包必须直接校验通过；本轮仅部署与只读核对。浏览器、VNC 和登录全由 fleet 负责，当前手动登录，`--login-only` 已接好但锁着，解锁由用户和 fleet 会话决定。侦察前仍由 fleet 取得启动批准、起好浏览器/VNC，监工完成登录检查且只剩一个吉林站点页，并取得此次读树原话；首批一个菜单及预算在读树后另行审阅和批准。
5. 侦察按已验收 GATE-2-r2 的五类分类、串行和响应结束间隔执行；菜单意图、业务扣额和证据均先持久化。partial、not_sent、unknown 和 block 分别报告，不删 block、不换根、不重试、不重登、不补预算。截图和真实值只留实例数据目录。资源仍按吉林 1.5～2 GiB 预留，由总监工核算三省加陕西总预算。本轮部署或只读核对出现意外即停止，否则完成指定核对后写信箱汇报并停止，不推进菜单侦察，不 push。

## JL-2b 线上补证（2026-11-20）

17:47:17 check-only logged_in；新副本 `bcfa56dc94e2-jl2b-175310` 实际1096文件字节校验通过。以原业务累计874重新记本阶段，当前 309 次，单指标最大 10 次，全部原 ObserveGate、1秒、最大并发1。

| 指标 | 已发 | 最大页容量非空 | 目标窗起点已证 | 最早已见非空 | 导出 | 状态 |
| --- | ---: | --- | --- | --- | --- | --- |
| JL232 联络线预计划 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL233 新能源预测总出力（风电光伏) | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL234 省内关键断面可用容量 | 5 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL235 日前市场正负备用 | 5 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL236 发电机组检修总容量 | 5 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL237 必开必停机组名单 | 5 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL238 发电总出力信息 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL239 非市场化机组发电总出力信息 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL240 发输变电设备检修计划信息 | 3 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL241 省间联络线输电情况 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL242 系统实际负荷信息 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL243 水电（含抽蓄）总出力信息 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL244 新能源总出力信息 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL245 重要通道实际输电情况 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL246 发电总出力预测信息 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL247 非市场化机组总出力预测信息 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL248 电力电量供需平衡预测信息 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL249 日前市场成交均价及电量 | 4 | 待证 | 未证明 | 2026-10-01 | 未见按钮 | candidate |
| JL250 调频辅助服务需求总量 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL251 重要线路与变压器平均潮流 | 5 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL252 系统备用信息 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL253 机组状态 | 7 | 200 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL254 日前市场断面约束及阻塞情况 | 6 | 200 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL255 实际运行输电断面约束情况 | 8 | 200 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL256 获利回收费用 | 4 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL257 限高限低考核费用 | 4 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL258 发电能力变更考核费用 | 4 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL259 机组必开必停补偿费用 | 4 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL260 开停机不满最小约束时间机组名单 | 4 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL261 日前现货市场申报出清信息 | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL262 节点分配因子 | 4 | 200 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL263 系统负荷预测（月） | 4 | 待证 | 是 | 2026-01 | 未见按钮 | candidate |
| JL264 上月系统负荷月实际最大负荷 | 4 | 待证 | 是 | 2026-01 | 未见按钮 | candidate |
| JL265 系统负荷预测（周） | 7 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL266 具备参与调频市场的机组名单 | 5 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL267 调频申报范围 | 4 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL287 实时市场断面约束及阻塞情况 | 8 | 200 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL291 日前市场阻塞价格 | 5 | 200 | 未证明 | 待查 | 未见按钮 | candidate |
| JL292 实时市场阻塞价格 | 5 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL293 日前市场电能量价格 | 4 | 200 | 未证明 | 待查 | 未见按钮 | candidate |
| JL294 实时市场电能量价格 | 5 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL296 日前市场母线节点价格 | 5 | 200 | 未证明 | 待查 | 未见按钮 | candidate |
| JL297 实时市场母线节点价格 | 8 | 200 | 未证明 | 2026-10-01 | 未见按钮 | candidate |
| JL454 负荷预测方法和流程 | 1 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL456 辅助服务调用原则 | 2 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL463 发电机组装机及发电总体情况 | 1 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL475 发输变电设备检修计划（日） | 2 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL496 省间联络线输电曲线预测 | 4 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL500 新能源总出力预测（日） | 4 | 待证 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL516 发输变电设备检修计划执行情况（日） | 2 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL520 省间联络线输电容量分配结果 | 2 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL521 省间联络线输电容量预留 | 2 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL523 电力市场运行情况 | 2 | 待证 | 未证明 | 待查 | 待查 | candidate |
| JL551 日前、实时市场各时段出清的断面约束及阻塞情况 | 7 | 200 | 是 | 2026-01-01 | 未见按钮 | candidate |
| JL552 平衡市场交易电量、价格 | 2 | 待证 | 未证明 | 待查 | 待查 | candidate |
| JL558 结算总体情况及分类构成情况（日） | 4 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL567 再调度费用及明细 | 2 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL577 市场暂停、中止、重新启动情况（调度） | 2 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |
| JL578 市场干预情况原始日志（交易） | 2 | 待证 | 未证明 | 待查 | 未见按钮 | candidate |

各结果的历史记录区分已绑定请求、只见界面、空查询、末页和选项未证。原件和真实选项留私有数据目录。正式 sample 门禁及 attempt 仍缺，因此不升级状态。
