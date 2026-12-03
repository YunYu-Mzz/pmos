# 黑龙江 PMOS 适配方案与执行状态

本文件保留第 0 步方案，并记录后续实际查询的进度。第 0 步归档结论为：GATE-1、GATE-2 均已合入，已建立 `province.json`；该步骤没有访问网站、创建数据集规格或启动服务。后续用户已授权全站侦察、实际选择条件后查询、自动登录和本省侦察代码修复，当前执行状态如下，不能再按第 0 步停点理解。

## 实际查询返工状态

2026-11-23 的实际查询主图册收录 144 项，113 项有记录，31 项在当次条件下为空。另有 72 项明确无权限。原缺独立查询结果的 15 项及综合披露的 76 项已按用户要求标为空并跳过。HL065、HL066 的 22 份逐月查询响应已完成离线回放。逐条状态、查询限制和规模依据见 [inventory.json](../provinces/heilongjiang/inventory.json) 和 [HEILONGJIANG_SCALE.md](HEILONGJIANG_SCALE.md)。

《黑龙江指标实际查询截图总览144项月报更新版.docx》第 55 页收录 HL066 的 8 月非空结果。SHA256 为 `8f9fcbefb029a1e75d1814b66a04146d08ce27abe6b01cd937965455a9d9bd3f`。《黑龙江门户月报查询结果补册.docx》共 3 页，SHA256 为 `8e3e9d4ee533b9b73660d10a37d171d294cd7f1961419e65ff9fa4f5a1ecc383`。两册均存于 mzz 的 `/home/mzz/pmos-data/heilongjiang/evidence/HL-1-goal/monthly-2026-1123/`，Mac 副本位置见私有汇报。

### 11 月 24 日正式试运行与上线范围

试运行累计 46/60 笔。HL019 和 HL021 的 2026-11-20 日表已存档，分别为 22 行和 1 行，两个原件均与摸底样本 SHA-256 一致。HL236 目录快照完成 3 页、48 行，页序和总数与摸底一致。HL065 的 11 月统计周期尚未结束，暂缓该月，全年排程包含已结束月份。

本版启用 144 份规格，按年度补采并安排每日任务。范围见 [full_year_scope.json](../provinces/heilongjiang/full_year_scope.json)。综合披露采目录列表，附件下载保持关闭。

这 33 项只采页面默认选项，全部选项待公共支持完成后补采。HL002、HL004、HL005、HL006、HL007、HL008、HL009、HL014、HL022、HL024、HL025、HL030、HL034、HL040、HL041、HL042、HL044、HL045、HL046、HL047、HL048、HL049、HL050、HL051、HL052、HL053、HL060、HL061、HL062、HL063、HL287、HL288、HL289、HL290。

### 11 月 20 日历史状态

以下表格和台账保留 2026-11-20 的核对口径，以供追溯当时的限流停点和查询进度。

| 阶段 | 当前结果 | 未完成事项 |
|---|---|---|
| 第1步全站侦察 | 门户78条与综合披露273个末级，共351条结构；216份历史尝试回执通过SHA核对，50项明确无权限并跳过，其中5项由留存报表文档原图确认 | **147条待取数或验证**（综合披露131条、门户16条）：136条未显式查询，11条曾尝试但未验证。导航入口HL078、异常跳过的HL134及18条历史异常或流程单列。已有首页证据的23个披露目录按当次总数和页长还缺约52页、862条目录记录 |
| 第2步分类与顺序 | 134个样本菜单覆盖137次已绑定查询，分15批离线适配。106个菜单有非空样本，包括35个数值菜单、5个文本或计划菜单和66个披露目录。另有28个菜单只有当次空结果证据 | 历史选项、级联依赖、最早可用日期、独立来源及全省年度合计待核 |
| 第3步逐批适配 | 106个非空菜单均有当次已加载表格的完整截图证据；HL102已用两张原图逐格核对首页。79个披露目录首页与门户40个非空样本已有离线回放；披露目录的566条源行和572个附件引用已逐项核对，79个首页的分页覆盖与原台账一致 | 正式采集规格、采集验收和已验证附件原件均为0。稳定页面定位、HL022与HL030时点映射、披露真实翻页、详情和其他条件仍待验证 |
| 第4步试运行与全年采集 | enabled=0，尚未启动常驻采集或全年backfill | 先完成数据、边界和采集契约验收，再形成试运行计划 |
| 第5步发布与fleet | 沿用本省独立侦察目录和现有fleet自动登录，未修改公共门禁、fleet或其他省 | 正式r1、worker、每日任务尚未启用；公共需求由总监工在province/new-provinces-base统一处理 |
| 第6步收尾 | 最近一次Python 3.12全套共1132项，1030通过、102环境跳过、0失败。另有3项在隔离的本地Edge通过 | 全站查询证据与年度合计仍待完成，未push、未rebase |

累计业务发送1063条、响应1063条，结果已知1059条、历史unknown 4条；未发送取消93条、未归属响应0条。原批准上限1500次、当时余437次，均留作历史台账。本次目标更新不再以1500次为累计上限，单菜单最多10次和命令预算照旧，业务串行、前一响应结束后间隔1秒。能继续的单菜单异常记账留待集中复核；已有的站点限流类阻断仍需确认原因及恢复范围。

旧回执按原状态计17条未验证，其中HL078的5次操作均是入口检查；其下318个节点和273个末级已单独核对。另有5个链接报表显示无权限，现仅有10个门户零发送和HL264查询前阻断仍按曾尝试未验证统计。保留351条结构、旧回执及历史发送台账。原归档复核SHA256 `0b0335252da483d4c77979aaf2342988f5acd018ab134d14897eeee439997809`。

### HL134恢复处置

用户新回复「允许」批准：重新确认登录有效、归档两个SHA、跳过HL134且不重试、仅解除对应页面未知阻断后继续。首次check-only无法确认会话，现有fleet自动登录成功；随后17:01:41的check-only明确返回logged_in。该次唯一已发业务请求是HTTP200、业务码0、finished，没有新增网络unknown；页面读取失败的原因仍未证明。17:01:56完成归档和清理，未修改公共ObserveGate，也未改写历史unknown。

归档block SHA256 `fe7d945e268e1d02c0d5fc11dee2359f346c8bfef84b67c9204188c392bb2e9f`；处置前observe SHA256 `5f56fa3155f7d8ecdfbb2f5a3892deb443e6026d2ad7d9960c6e1663cf6b5476`（6596013字节）。最新固定observe前缀SHA256 `224e665e41f91d7cba18b1c634b5e2f22f5aec986712b3d61439322502172e16`（7947671字节）。

### HL264新阻断

17:29:08，HL264唯一已发业务请求返回HTTP200、业务5030、data=null，门禁登记observation_rate_limited。未执行此菜单的查询按钮，也没有保存结果图。错误正文未留存，不能只凭5030码确认属于此前已核对的微服务异常例外，也未证明是真实限流。原block保持；只读诊断在ensure_unblocked处被拒，尚未连接浏览器，没有绕过门禁、重发HL264或继续下一个菜单。

当前block SHA256 `85f85787ff57643dd42c4c305a2ef20853801c82ef06655a2851c78566e6ba52`；本次恢复后新增64份成功查询，53份非空披露目录、11份当前条件真实空，新增业务发送203条（包括重新进入综合披露的10条初始化和本次失败请求）。历史unknown仍4条。

已发送附件HTTP200而原件未确认的历史例外维持原处置：先登记两个SHA、跳过失败附件、不重试；HL080的原生XHR证实返回4016业务错误JSON，未得到PDF。明确无权限且data=null的菜单不留内容和截图。真实412、429、登录页、验证码、访问频繁仍停止；认证异常、服务异常、页面异常和真实空结果分开记录。两个AGENTS、CLI放行名单、ObserveGate和其他省均未改。

2026-11-22 23:47（北京时间）在mzz只读确认原阻断和观察日志SHA均未变。台账仍为1063次业务发送，无待执行查询计划。HL264回执没有响应快照、结果图或查询动作。恢复前需用对应到2026-11-20 17:29:08同一请求的既有错误记录，或站点运维核查结果，确认停因和可恢复范围。现有材料只能证明门禁分类，不能区分真实限流与服务异常。

用当次发布 `e560ae656984` 的源码复核了分类：业务码 `5030` 不在限流业务码集合，响应体和页面都还有文字判断；泛化提示与明确限流文字可产生同一个停止标签。台账的停止事件比完成响应事件早 1 毫秒，原文字未存，无法靠事件顺序区分。保留原阻断，未重试。

### 实际查询文档

以下文档均已完成最终渲染的逐页视觉检查，嵌入原PNG字节SHA与源图一致。双端存档的文档已核对SHA一致。原图、原始数据和真实标识仅留私有目录。

《黑龙江实际查询数据阶段总览860.docx》：73页，130张不同原PNG。SHA256 `ea4e59ad92d0c6f6fc972e4ebf7fbe27a69efc0a3abe94a21d9d67f81be46f5f`。mzz：`/home/mzz/pmos-data/heilongjiang/evidence/rework-20261120/actual-data-samples/stage-860-ea4e59ad92d0/黑龙江实际查询数据阶段总览860.docx`。文件0600、目录0700。

《黑龙江HL054与HL065完整数据截图860.docx》：60页，115张不同原PNG。SHA256 `99a5c37c6a7dc602aa8bb2d9717c9d295e30e288a70b800ad82446f740c3f599`。mzz：`/home/mzz/pmos-data/heilongjiang/evidence/rework-20261120/actual-data-samples/complete-tables-860-99a5c37c6a7d/黑龙江HL054与HL065完整数据截图860.docx`。文件0600、目录0700。

《黑龙江综合披露实际查询补册1050.docx》：41页，79张不同原PNG。SHA256 `6ff779169550dee3e355e123add438805728b61d67d1addeea2b6577a75d42cb`。mzz：`/home/mzz/pmos-data/heilongjiang/evidence/rework-20261120/actual-data-samples/record-query-1050-6ff779169550/黑龙江综合披露实际查询补册1050.docx`。文件0600、目录0700。

《黑龙江综合披露实际查询补册1063.docx》：5页，8张不同原PNG。SHA256 `e986aa03a593782669b11173b5afd7431a2e24893c8b06f2a0af7b38eb89f8de`。mzz：`/home/mzz/pmos-data/heilongjiang/evidence/rework-20261120/actual-data-samples/record-query-1063-e986aa03a593/黑龙江综合披露实际查询补册1063.docx`。文件0600、目录0700。

《黑龙江综合披露实际查询补册930.docx》：21页，32张不同原PNG。SHA256 `42385c64d2ed5feca919f6774058f6a3b3dc9f2f2524c620b4ace9004ca5e5cf`。mzz：`/home/mzz/pmos-data/heilongjiang/evidence/rework-20261120/actual-data-samples/record-query-930-42385c64d2ed/黑龙江综合披露实际查询补册930.docx`。文件0600、目录0700。

《黑龙江数值查询分段截图补册.docx》共76页，收录25个有值菜单的244处原图引用和201张不同原PNG，对应已加载的4434个数据格和2247个表头格。SHA256为 `a93a88ddbe18d3a3dbe7e3dd36645bc15362ea89a6c5d418d7f6df5e446f4f6c`。mzz位置为 `/home/mzz/pmos-data/heilongjiang/evidence/rework-20261120/actual-data-samples/segments-1063-a93a88ddbe18/黑龙江数值查询分段截图补册.docx`，文件权限0600、目录权限0700。逐菜单页码见inventory.json。

《黑龙江月报查询截图补册.docx》共2页，收录HL065和HL066在11月20日显式查询11月后的两张全页原PNG。文件0600，存于Mac私有交付目录，位置见私有汇报。SHA256 `eb2778aca1c80d78b7a76f953653bfd7f685d719ab36199b024daea1d0c08004`。

860阶段总览覆盖70个菜单，另册以113张固定窗口分段图覆盖HL054的5838格和HL065的3325格。HL065页面与原生快照仅有30个日列，缺少另一日列的原因待核，不能称完整自然月。旧79页默认页文档继续撤回数据验收资格；16页实际查询扩展样例保留。

### 解析器与规模依据

冻结860阶段的71份查询逐一绑定查询意图、业务请求和对应原件，排除查询后消息或认证响应；山西或辽宁现有纯JSON记录解析器全部回放，覆盖70菜单、962行，含17份空。没有据此宣称复用山西fetch模板、辽宁FineReport流程、安徽导出或冀北带身份绑定的整套传输。既有回放结果不扩张为后来新增样本已验收。

冻结台账中随后增加的64份查询均已绑定意图与请求，其中8份通过山西解析器回放，56份通过辽宁解析器回放。共431条目录源记录，含11份空查询，保留750个原有零值或零数字符串。两组冻结回放共135份查询、134个菜单、1393条源记录、28份空。月报复核另从历史台账核实2份11月空查询。目录正文、附件和正式采集验收待核。

HL023的[离线回放契约](../provinces/heilongjiang/offline-replay/hl023.json)约束五个源字段和有限数值的`VALUE`。用已绑定的2373字节HTTP原件跑`pmos replay liaoning`，20行与原生快照和100个界面数据格逐格一致，保留8个零数字符串。证据SHA256 `9c88fa765831cd7ebb89d0795d553abfd9526c863a5fbf10032965b68fc36bca`。该页面本次没有日期、选项、分页或导出控件。单位、字段口径、快照采集频率和供定时采集使用的可靠页面定位仍待核，契约不进入`datasets/`。

HL023优先核对运行时的定位和响应归属。冻结菜单树中完整路径唯一，但该条目没有路由，树节点也尚未与实查回执的页面身份对应。同次命令在显式查询前已发出一个同方法、同路径且响应体相同的请求。重新进入时需要证明能唯一定位同源报表，并将响应绑到实际点击。用合成样本复核时，通用JSON校验接受了无关字段和非数值`VALUE`，也把缺失`data`判为空，现有严格离线回放拒绝这三种异常。运行规格就绪核对SHA256 `66c688eebc5ba752a7c85e7fa522bb3706fffc3ee52cc1e968119041731cdb15`。

HL057、HL058、HL059使用本省纯函数和[逐小时离线契约](../provinces/heilongjiang/offline-replay/hourly.json)核对所选日01:00至23:00加次日00:00。每项24条，合计72条、312个界面数据格和6张结果原图核对通过，保留源行顺序。每项只验证一个日期，未确定时区、单位、可靠页面定位或可查起始日，`HL059`的`ID`仅验证为有限数值字符串，不推断业务含义。用当前模块重跑的SHA256 `1b8ca24c8d039d1d09ffe41dad468c6605d75b2d94325f9564f2aac5d8c848c9`。

[96点曲线契约](../provinces/heilongjiang/offline-replay/quarter_hour.json)只接收已绑定到菜单和查询的单行原件。22个菜单、23次查询共2208个时点，逐点对应00:15至24:00的原生表和界面，保留538个零、21个负数及数字字符串和JSON数值的区别。样本界面单位为MW或元/MWh，响应没有单位、日期、选项或时区回显。HL022、HL030仅有按位置比对的证据，未纳入此曲线契约。回放SHA256 `e2822765ac09699bbec991a7eeaf34a7cf9825b7902b9d80a8cb423439e243ec`。

[长表契约](../provinces/heilongjiang/offline-replay/large_tables.json)回放HL054、HL055、HL056、HL065已绑定的非空原件。638行及9667个有源字段的界面格逐格一致。HL055和HL056另有378个空白格没有对应源字段。HL054是12个两小时时点。HL065的10月原件有95行，源年月与查询条件一致，日字段到`D30`。长表契约覆盖已绑定的非空原件。11月的当次空结果由单独的月报复核记录。前三项的日期来自当次页面条件，四项的单位均待核。回放SHA256 `cfe4f804e625efda5d4061739e1eb7df0cdb5d371f302cff60c08debe0007bde`。

41份非空查询的完整原生数组按JSON数值语义均与HTTP一致，核对14086个源字段。HL020、HL022、HL030的1632处旧差异仅为小数和整数的数值表示；字符串、布尔、null、字段与数组顺序保持区别。直接时点字段7212个，差异0；HL022和HL030另1536个按序候选值一致，但缺少组件列绑定，不把按序一致当作绑定已证实。

[短表与计划契约](../provinces/heilongjiang/offline-replay/small_tables.json)绑定八份非空查询，复核58行、259个有源字段的界面格和16张原始结果图。HL019的22个界面序号不进源数据；HL033保留重复行和跨日结束；HL034只显示2列，原件另有4个元数据字段。HL029、HL032的容量与限值随原文本保留。三个标量样本的选项与源`NAME`对应，但标签尚不能当稳定身份。回放SHA256 `a52d49b5852afdd4c3f405ddb638648fa183b3db4815360b732d68a1de43d115`。

[位置宽表契约](../provinces/heilongjiang/offline-replay/positional_curves.json)为HL022、HL030保留16行`h01`至`h96`的1536个原始精度数值、原行序和HL022的一条重复记录。不将源槽位换算成时钟；两份样本里每个字段都有至少一个同值序列，无法仅凭页面值确认列绑定。回放SHA256 `b2ad0d586437eb320628c9b1e34007db3c5863bccb4d07e57f13951860a1ce20`。

目前137次已绑定查询的响应体按次共723,458字节、1393行，涉及139次查询阶段业务发送及529次整命令业务发送。按SHA去重为106份、716,277字节。新增核实的2份空响应各42字节，沿用已有原件SHA。原135次实测与条件模型SHA256 `7ca85f96bc9fa8400aecb4cda7192b6b08a96a4ca29f2d9676d5972411e5e16d`。

按2026年1月1日至11月22日估算，若40个已有非空样本的门户菜单各采一个已见组合，并用HL065在11月20日查得的空响应计入11月，情景为12,400次显式查询、232,756条源记录和65,855,645字节。其他周期仍沿用主样本，选项独立性和全年可用性待核。各范围的条件估算见规模说明。

待现场结构条目136条，排为7批计划；失败和异常菜单不在自动重试队列。旧70候选及默认页年度模型仍withdrawn，全省年度请求、行数和原件字节合计仍未知。

### 披露目录日期与附件元数据补证

对79份已留存披露目录再做离线元数据核对：566条记录、572个附件引用和572个不同附件id，540条带附件、19条有多个附件。附件对象只有id/name，没有大小；42条有非空文本，未发现HTML表格标记，仍无已验证的指标附件原件，不以目录JSON估PDF体积。

界面日期列确认为更新时间，566个日期均与原件毫秒值对应。3条标题含2026的记录更早更新，涉及HL225、HL236、HL237，其中1条fyear明确为2026；不能按2026更新时间直接排除年度候选。47个目录的服务器总数与界面一致且当前条件记录已看全，另9个是业务成功且页面明确空、原件总数缺失的情况，保留null；这56项不证明其他历史条件已查全。258条落在2026更新窗口，不是年度指标数据量。详细逐菜单计数及元数据限制见规模说明。

补证SHA256 `14bb8ace52b50552fb2a42104278abba74845b2b3641d9e74ad9688f78af0481`。本轮只读原件，无网站请求或浏览器连接，HL264当前阻断原样保留。

79次成功回放的目录查询对应79个不同菜单。56个目录在当前条件下已看全，剩余23个只取了首页，按当时每页20条计算还差52页、862条目录记录。79次命令实发237次业务请求，查询动作阶段81次、之前156次。437次剩余额度能否覆盖未查菜单和后续分页，取决于页面附带请求和正文、附件的实际开销，条件估算见规模说明。

披露目录的离线契约复核分别处理66份非空列表、4份源总数明示为0的空列表、9份源总数缺失但同次界面明确为空的响应。566条记录与20种行字段集合通过校验，业务失败及权限拒绝不作为空。复核SHA256 `62603f06e9960cd6fa33e91e41d2a6827124e060deac086114ff40d93a2d6b33`。下一步仍需验证翻页、目录正文和指标附件原件。

[目录首页契约](../provinces/heilongjiang/offline-replay/disclosure.json)按HL编号冻结允许的字段集合，只用于已绑定原件的结构回放。黑龙江解析函数复用现有纯记录校验；79份原件及566条记录回放一致。9份无总数的空响应另核对原始回执、菜单、页码、页长和界面空态，源总数继续为未知。23个缺页目录中22个接口却标无下一页；按总数和页长复算52页、862条，未执行实际翻页。首屏矩阵SHA256 `5792f85b0c41e53a95193a133244cb90efc59ce477a483c57ad297e0b5dd1aa6`，用当前模块重跑的SHA256 `f6d00eaceca77e33c04a0092f716f9f0325e741d4528c5b85e100d602cd96a69`。

79个首页的566条目录记录中，`content`精确空串523条、仅排版1条、标题镜像11条、非标题正文31条。17个菜单有可读文字；42条可读文字中18条有附件引用、24条没有。只看31条非标题正文，则是8条有引用、23条没有。已核到9条计划检修时段、5条指向外部详情的交易预告，以及HL179正文里两处履约担保最低标准。16条正文有落款日期，均不能凭此确认首次发布或指标统计期。现有目录截图不等于正文详情证据，也没有确认成交、实测、结算数值或附件原件。

本省[正文离线分类](../pmos/adapters/heilongjiang_disclosure_body.py)依次校验已绑定原件的正文形态，保留源字符串，只输出形态和解码后字节数。79个首页、566条回放通过，回放SHA256 `3a517c83f70844cc2f9c23fbad54d84c3b7d88b721cbd484adb217c177980fc8`，正文审计SHA256 `cfd3eb9c8e284811d4a73f9cc764899e204279510dae6aa99e03c5c324aace04`。未新增网站请求、结果图或正式采集规格，旧Word原样保留。

扫查批次先核对各菜单的API结果和界面，有数据时保留一张结果全图，真实空记录所查条件，无权限登记后跳过。披露目录先登记实查条数，附件另行计量。黑龙江的原生附件归档用实际内容识别二进制格式，HTTP 200中的业务错误和仅有成功状态的JSON都记录为未获得附件。

### 截图索引与后续核对

后续普通表格可用黑龙江私有单次查询计划的 `single_result_image: true` 取一张代表性全页 PNG。显式点击后的业务发送和完成响应逐一核对。非空结果要求只有一份响应与原生表、当前筛选和分页视图相符，而且同一接口没有后发响应覆盖它。真实空要求单份成功响应和页面明确空态。截图前后核对界面稳定，图片绑定到对应请求序号和响应 SHA。分页与详情取证沿用各自流程。

普通查询也可使用私有批量计划 `pmos-menu-query-batch/1`，将2至20份查询计划按 `--menus` 的真实菜单编号顺序写进 `plans`。每项使用独立尝试编号并留一张结果全图。仍按同一标签页、一个业务请求在途、响应后间隔1秒执行。命令预算为每批项数乘以10，每个菜单最多10次。门禁停止时保留已完成回执，后续菜单留在待查队列。另开详情、附件和翻页仍走单项计划。

用 135 份已绑定的历史查询复算源表匹配，135 份均通过，其中 28 份在当次条件下为空。HL054、HL055、HL056、HL065、HL230 的查询窗口各有三份业务响应，最终表格均只匹配到原已核实的响应。HL088 前三条标题额外显示 `[置顶]`，三条同源记录均有 `topDate`，逐行核对后可以匹配。此次是留存证据的离线回放。截图和待取数状态仍以各菜单的实际查询回执为准。复算 SHA256 `ad14d875b1b8b6cf669def021e09c451c8e2869c90893a0a4ffaf50a2d3f83f0`。

10 个曾尝试但查询阶段零发送的门户菜单也已核对：HL001 应在当前控件中填齐开始和结束时间，另外 9 个须先确认可用下拉选项；两类交互已用本地夹具验证。这 10 项都不能视为当次空，线上恢复后再实查。

HL103、HL107、HL108、HL115、HL133 的历史报表文档 HTTP 200，但可见原图均显示业务 40302 无接口访问权限。导航业务码 0 只确认取得带相对报表链接的元信息。5 项从待查转为权限跳过，原图只用于历史核对，不入 Word；其他同模板菜单仍按各自证据判断。黑龙江页面侦察现将这种可见的 JSON 文档拒绝归入已有的权限停止分类，摘要只记业务码和证据类型，限流、登录和其他省的规则不变。复核 SHA256 `f2a9a86d3bb4c75f048bd3237759b0efeeed83c72303258b5ed6cf97dd924d71`。

8页配套 Word《黑龙江实际查询截图索引修订版.docx》按菜单编号指向实际查询的原册与页码，标明已加载表格的覆盖范围和当次空结果。7册原始证据共292页，均原样保留。新版第5页指向A册第72页：HL102两张原图各自覆盖首页20行两列和两个非空表头，40个数据格与回执匹配。仍缺8页、156个记录位置。Word SHA256 `bcfb671388c66edcced8b362018a663bba661319eda2434efbf51a1fd484edc1`，核对SHA256 `4c893003be12f84da5a22dc6beabb3bd36edb02c8a53c8bfa9abf859a7207dab`。

剩余菜单的 Word 改用页面速览，每个菜单一张全图，标明菜单路径和当次结果状态。能查询的页面先选条件、实际执行查询，等结果加载后再选一张代表图；当次为空照实记录，无权限的跳过。长表与翻页的数据完整性继续以已绑定的原始响应、查询条件和分页记录核实，不要求在速览里逐格铺图；已有的详细截图册仍可查阅。

私有《黑龙江待查指标页面速览.docx》已有7张能核对菜单路径的历史门户全图，每页一张，共7页，均标为尚未实查或查询结果待核。该册只用于辨认页面，这7项仍计入当前147个待取数或验证菜单。Word SHA256 `646764fda71c4814f65039d1f5fb69598d6dae65999d7edb8fe3961791094086`，私有位置及核对记录见信箱汇报。

门户有17次空查询，涉及16个菜单。每次均已绑定查询动作、成功空响应和结果原图。HL065、HL066在11月20日查询11月时为空，HL066的10月查询也为空。两菜单2026年1月至11月共22个组合，已核实4个，1月至9月的18个组合待查。全站30次空查询涉及29个菜单，其中28个菜单只有空证据。门户有5项在未选择下拉时为空，3项没有已加载选项，2项各有一个可选项，已选条件的结果待查。月报复核SHA256 `f6c1a4f74acb802e7d987788cdcc22d30851b898ffe5029c64ca78fec2879d51`。79份披露目录回执也已核对原生分页器页长选项。23个缺页目录若支持所示的大页长、且保留原筛选和总数，有望用23份新列表响应补齐；实际重入与改页长成本未核，仍保留按20条一页估计的52页缺口。门户测得的请求耗时与1秒间隔见[规模说明](HEILONGJIANG_SCALE.md#已取数菜单的条件工作量估算)。

HL002、HL065、HL066各有两份历史回执显示相同的本页控件路径。三个菜单的查询按钮路径相同，HL065和HL066连同日期控件和表格的布局签名也相同。适配时需要先建立菜单身份。另复核11项的49张结果图和表头图，单位字样只定位到页面通用说明或单元格内容，未核到与结果列绑定的单位。最早可用期仍待验证。定位与单位核对SHA256 `a348248f4c28798638abbc8d77c5e796b7a820903ce1498cf2683f02916b6c72`。

离线回执与原图显示，HL236的页码栏列出1至3，响应也报告3页；HL153的页码栏列出1、2，但响应把页数和下一页编号填0，并标记没有下一页。两项均只绑定过首页，使用的原生查询请求路径也不同；尚未验证翻页动作、后续页记录身份、排序或每页请求成本。界面更新时间不能代替发布日期或业务统计期，HL088和HL236的首页均有较早记录后再出现窗口内记录，不能遇到旧日期就停止。门户样本的[条件工作量估算](HEILONGJIANG_SCALE.md#已取数菜单的条件工作量估算)和[目录分页预算](HEILONGJIANG_SCALE.md#综合披露分页缺口正文线索和剩余额度)分别核算，均不代表全省全年总量。

本省[披露目录行与附件引用投影](../pmos/adapters/heilongjiang_disclosure_occurrences.py)保留原值、字段类型和页面内顺序，未生成跨页记录标识、业务统计期或下载任务。79份绑定首页、566条源行与572个附件引用通过严格回放，SHA256 `3aaedb6b12cb4d38b1f4d8a3e2ade35da232f10afae8f849ef15cc9d8b22baff`；来源映射和正文仍留私有证据。351条结构对账见[规模说明](HEILONGJIANG_SCALE.md#当前实际查询结果)；历史异常不能据此转为无权限、真实空结果或永久不可采。

## 第 0 步方案留档

| 项目 | 本步结论 |
|---|---|
| 省份 | 黑龙江 |
| 省 ID | `heilongjiang` |
| 菜单编号前缀 | `HL`；具体数量和菜单内容待第 1 步登录后逐项核实 |
| 站点候选地址 | `https://pmos.hl.sgcc.com.cn`；这是用户给出的地址，必须由用户登录后在页面和浏览器地址栏再次核对 |
| 机器 | `mzz`（SSH 别名 `mzz`） |
| 数据目录 | `/home/mzz/pmos-data/heilongjiang/`，只放在 mzz，不进 Git |
| 代码基线 | `merge/five-provinces` |
| 基线提交 | `0494e6c402220526cafe39afb23a9b4a67452901` |
| GATE-1 合并提交 | `7d0f1c82`；公共分支提交 `78e97176` |
| GATE-2 合并提交 | `8088ec85`；公共分支提交 `7522fb06` |
| 省配置 | 已建立 `pmos/provinces/heilongjiang/province.json`（HL-0-gate 提交 `5f9279b6`；`a36a58f7` 已被 amend） |
| 本省分支 | `province/heilongjiang-adapt` |
| 本省 worktree | `/Users/yunyu/Desktop/PMOS项目/worktree/heilongjiang` |

代码基线目录 `/Users/yunyu/Desktop/sd_crawler-merge` 保持只读。根工作区 `/Users/yunyu/Desktop/sd_crawler` 有其他人的未提交改动，本步没有切分支、stash、提交或写入它。吉林和天津的 worktree、目录和分支没有触碰。

## 本步的文件边界

本省分支只允许改下面的路径：

- `pmos/provinces/heilongjiang/`
- `pmos/pmos/adapters/heilongjiang.py`
- `pmos/docs/HEILONGJIANG_ADAPTATION.md`
- 文件名带 `heilongjiang` 的本省测试文件

第 0 步已交付的本省文件包括 `pmos/provinces/heilongjiang/AGENTS.md`、本文档和 `province.json`；本次 gate2 只增量修改本文档，`AGENTS.md` 未动。`province_ids()` 会扫描 `province.json` 并自动注册 CLI 子命令，因此 `release.mode` 必须和公共门禁的静态省份名单同时满足。`cli.py`、Engine、fleet、公共工具、其他省份目录和截图文档工具都没有改。

## 第 0 步合入状态与本地只读验证

GATE-1 和 GATE-2 均已合入：GATE-1 合并提交为 `7d0f1c82`（公共提交 `78e97176`），GATE-2 合并提交为 `8088ec85`（公共提交 `7522fb06`）。黑龙江 `province.json` 已建立，`release.mode` 严格为 `adapting`，browser 的 CDP `9231` 与 fleet 资源表一致。

HL-0-gate 的本地只读验证结论如下：`check`、`datasets`、`status`、`status --mail`、`health` 五条命令均成功；临时 `PMOS_DATA` 保持为空，没有实例目录和 `operations.jsonl`，默认 `pmos/var/heilongjiang` 仍不存在；不带 `PMOS_DATA` 的 `check` 和 `health` 也没有创建默认实例。缺少 `--approval` 的 `capture` 被 argparse 拒绝，空白审批返回 `approval_required` 且未连接浏览器；`try-report`、`run`、`sample` 返回 `adapting_command_disabled:<命令>`；`new-province` 和辽宁对照组仍返回 `offline_release_live_actions_disabled`。

`status` 输出中的 `release: offline_only` 是公共 `cli.py` 的 `cmd_status` 对所有省写死的显示，不代表门禁状态；门禁实际看 `province.json` 的 `release.mode`，并同时检查代码中的静态省份名单。

## 我理解的 PMOS 架构

PMOS 把省份差异放在 `provinces/<id>/province.json`、`datasets/*.json`、页面脚本和省份 adapter 中，共用 `Province`、`DatasetSpec`、Engine、Ledger、Archive、节流和错误分类。`Province.load()` 读取站点 origin、浏览器附加信息、会话策略和请求间隔；`DatasetSpec` 保存业务周期、维度、分页、请求传输方式、响应形态和历史状态。状态通常从 `candidate` 到 `sampled`、`verified`，最后才由人决定是否 `enabled`，状态变更会写入规格历史。

传输方式有明确含义：

- `fetch` 只重放页面已经产生的请求模板，模板中的认证头只在内存中使用；
- `component` 在页面 iframe 中找 Vue 组件，设置字段并调用页面方法，让页面自己计算 token、签名和请求头；
- `native` 调用页面 webpack 模块导出的下载或查询函数，签名和换票仍由页面完成；
- `ui` 以用户操作方式定位菜单、填写表单、点击查询或导出，页面触发的多条请求归于同一个受控操作；
- `finereport` 是辽宁已有的多阶段报表通道，页面自带 FineReport 流程和 `pmos/pmos/finereport.py` 的离线形态校验必须分别证明，不能因为页面看起来相似就直接复用。

一次操作先在 Ledger 中持久化 attempt，再通过浏览器 transport 发请求。响应结束后按省份策略等待，校验 HTTP 和业务状态、媒体类型、结构、分页、字段和空值；原始字节按 SHA256 归档到数据目录，坏响应进 quarantine，台账保留已发、失败、未知和空结果。任何已经发出的业务身份都不能自动重发。审批原话、请求用途、发送前知识、HTTP/业务状态、响应结束时间和原件摘要都应进入操作账本，不能把一次 UI 点击简化成一次 HTTP 请求。

因此，黑龙江的规格必须等真实页面观察后再写。第 0 步只确定目录、边界和工具接口，不猜接口路径、菜单 GUID、组件名、业务码、日期字段、单位、默认筛选或保活报表。

## 第 1～6 步计划

### 第 1 步：侦察全站，列出所有指标并截图

这一阶段先做全站盘点，不写候选规格、不发采集任务。下面的原话、菜单 ID、预算 N 都是占位符，实际执行前由监工替换为用户给出的批准内容。

#### 前提

三件事全部完成后才开始：

- **a. fleet 浏览器和 VNC 已就绪。** fleet 在 mzz 上启动黑龙江浏览器和 VNC，启动前会先询问用户。使用单元 `pmos-heilongjiang-browser`、显示 `:4`、CDP `9231`、VNC `5904`；本省不启动或停止这些单元。
- **b. 用户已在 VNC 手动登录。** 浏览器启动后是空白页，用户要在 VNC 里的地址栏自己输入站点地址。登录后，监工在 Mac 的 `~/Desktop/sd_crawler-merge/fleet` 下运行：

  ```sh
  python3 -B -m fleet login heilongjiang --check-only
  ```

  输出 `logged_in` 才算登录成功。`--check-only` 会另开一个临时标签页并载入一次 `#/dashboard`，所以只能在 PMOS 侦察命令还没有挂上浏览器时运行；侦察期间不运行它。
- **c. 用户给出读菜单树的原话。** 这段原话用于 `--approval "<用户读菜单树的原话>"`，必须逐字保留并先写入操作账本。

#### 发布目录

mzz 上一律运行打好的发布包，不使用 Git 工作区。先在 Mac 上从本省分支的提交 `<C>` 打包：

```sh
git archive --format=tar <C> -- pmos/ > /tmp/pmos-heilongjiang-<C前12位>.tar
mkdir -p /tmp/pmos-heilongjiang-package
tar -xf /tmp/pmos-heilongjiang-<C前12位>.tar --strip-components=1 -C /tmp/pmos-heilongjiang-package
```

按 `fleet/fleet/release_package.py` 的 `build()` 规则生成根目录的 `SHA256SUMS` 和 `RELEASE.json`，再用 `fleet.release_package.validate_contents(contents, "heilongjiang", <C>)` 校验。`RELEASE.json` 必须包含：

```json
{
  "schema": "pmos-release/1",
  "province": "heilongjiang",
  "commit": "<40位完整SHA>",
  "built_at": "<提交时间%cI>",
  "file_count": <文件数>,
  "sums_sha256": "<SHA256SUMS的SHA256>",
  "private_files": {}
}
```

门禁从 `RELEASE.json` 读取提交号，操作账本的来源记为 `release`。发布目录命名为 `/home/mzz/pmos-releases/heilongjiang-<YYYYMMDD>-<C前12位>/`，日期取提交日期，命名遵循 fleet 的 `directory_name`。目录必须新建，已存在就停止，不能覆盖。拷贝完成后在 mzz 上执行 `sha256sum -c SHA256SUMS`，校验通过后目录只读、不再改动。向 mzz 拷文件前，监工必须先在监工对话告知用户；本省不自行拷贝。

#### 在 mzz 上运行

每条命令都使用下面的前缀并先设置 umask：

```sh
ssh mzz 'umask 077 && mkdir -p -m 700 /home/mzz/pmos-data && cd /home/mzz/pmos-releases/heilongjiang-<日期>-<sha12> && PMOS_DATA=/home/mzz/pmos-data /home/mzz/.venvs/pmos-py315/bin/python -B -m pmos heilongjiang <命令>'
```

实例目录是 `/home/mzz/pmos-data/heilongjiang`，权限必须为 0700；每次跑完用下面的命令核对：

```sh
ssh mzz 'stat -c "%a %U" /home/mzz/pmos-data/heilongjiang'
```

先运行只读检查：

```sh
ssh mzz 'umask 077 && mkdir -p -m 700 /home/mzz/pmos-data && cd /home/mzz/pmos-releases/heilongjiang-<日期>-<sha12> && PMOS_DATA=/home/mzz/pmos-data /home/mzz/.venvs/pmos-py315/bin/python -B -m pmos heilongjiang check'
ssh mzz 'umask 077 && mkdir -p -m 700 /home/mzz/pmos-data && cd /home/mzz/pmos-releases/heilongjiang-<日期>-<sha12> && PMOS_DATA=/home/mzz/pmos-data /home/mzz/.venvs/pmos-py315/bin/python -B -m pmos heilongjiang health'
```

再用用户原话读取已加载的菜单树：

```sh
ssh mzz 'umask 077 && mkdir -p -m 700 /home/mzz/pmos-data && cd /home/mzz/pmos-releases/heilongjiang-<日期>-<sha12> && PMOS_DATA=/home/mzz/pmos-data /home/mzz/.venvs/pmos-py315/bin/python -B -m pmos heilongjiang menu-tree --approval "<用户读菜单树的原话>"'
```

跑完核对 `evidence/menu_tree.json`：`coverage`、`truncated`、菜单 ID 和路由都要记录，`business`、`business_seen` 必须都是 0。第一批 `menu-observe` 只开 1 个菜单；监工看过 `menu_tree.json` 和页面情况并取得用户批准后，才运行：

```sh
ssh mzz 'umask 077 && mkdir -p -m 700 /home/mzz/pmos-data && cd /home/mzz/pmos-releases/heilongjiang-<日期>-<sha12> && PMOS_DATA=/home/mzz/pmos-data /home/mzz/.venvs/pmos-py315/bin/python -B -m pmos heilongjiang menu-observe --menus "<菜单ID>" --max-business-requests <N> --approval "<用户该批原话>"'
```

`N` 是这次放行的业务请求总数，不是菜单数。每批结束交给监工：

- `operations.jsonl` 中的批准原话、代码 SHA 和 `release` 来源；
- 已打开和未打开的菜单；
- business、static、auth、background、other 五类请求计数及 blocked 数；
- 预算剩余或已用完；
- PNG 和 `screenshots.jsonl` 的 SHA；
- 周期和控件线索；需交互加载、未找到数据区的情况；
- partial 和 unknown，单独列出。

故障时只报告原因、最后在途或结果不明的请求和 `state/block.json` 路径；不删 block、不换 `PMOS_DATA`、不重试、不重登。截图、`menu_tree.json`、`observe.jsonl` 一律留在 mzz 数据目录，不进 Git。

侦察工具、截图文档工具、RequestGate/ObserveGate 和对应测试均由总监工在公共分支 `province/new-provinces-base` 统一做，本省只按上述命令使用并提需求。

### 第 2 步：分类，确定适配顺序

用户选定指标后，逐项写分类和适配队列。每个要采的指标必须确定：

- 传输方式：`fetch`、`component`、`native`、`ui` 或 `finereport`；
- 能复用哪个现有解析器：山西 fetch、辽宁帆软、安徽界面导出或冀北公告分页；
- 不能复用时写清原因，不因为标题或字段名相似就复用；
- 数据形态：周期、scopes 组合数、分页方式和返回格式；
- 2026-01-01 至今全年要发的请求数，按实际观察到的业务请求、周期数、scope 组合和页数计算，不能用猜测填数。

按页面类型分批，每批 5～10 个指标，写入本省适配队列。每批列出预计请求数、按规定间隔逐个发送所需天数，并汇报总批数、全年请求总数和完成全年采集所需的日历时间。无法从观察结果确定的请求数标为待核实，不伪造精确数字。

### 第 3 步：逐批适配

每个指标严格按下面顺序执行：

1. 写 `pmos/provinces/heilongjiang/datasets/<id>.json`，初始状态为 `candidate`；页面脚本放在 `pmos/provinces/heilongjiang/scripts/`。确实需要新解析器时写成纯函数，配脱敏夹具，覆盖有数据、空、0、负数、null、缺字段、HTTP 200 但业务报错、分页和重复行。
2. 先跑离线测试，确认候选规格、解析器、归档和身份校验没有网站依赖。
3. 把抽样计划先报给用户：查哪一天、哪个选项、要发几个业务数据请求。用户同意后才执行，命令带用户原话的 `--approval`，原话和请求计划先写台账再动作。抽样期间业务 XHR/fetch 请求逐个发送并保持规定间隔；页面需要的静态资源和登录换票照 RequestGate 放行，但每一个都要逐条记账和计数。
4. 抽样后在页面上查同一天、同一选项，截两张结果图，关联 attempt 编号；核对行数、首行、末行、合计、单位、空值和 0 是否区分，结论写进规格 `history`。
5. 做边界抽样：一个没有数据的日期、一个分页情况、一个非默认选项；另外确认最早有数据的日期，写进 `period.start`。
6. 证据一致时把状态改为 `sampled` 或 `verified`，并保留原件 SHA、截图 SHA、attempt、查询条件和响应摘要。空、失败、业务拒绝和结构变化按故障规则记录，不自动重试。
7. 每批完成后更新截图文档和本文档的状态表；截图文档生成工具由总监工在公共分支统一做，本省只提供脱敏截图索引和版式需求。

candidate 从录到的请求生成规格时，`request.body`、`request.query`、scopes、名称、source 和其他引用字段里可能带真实机组名、企业名或主体 ID。每个规格进 Git 前都要逐项查干净；真实选项值和映射只放在数据目录。详见 `NEW_PROVINCE_GATE.md`「规格进入 Git 前的检查」。

### 第 4 步：小额度试运行，然后采全年

先编制约 50 个请求的小额度试运行计划，包含指标、周期、scope、页码、预算、预计原件和停止条件，先给用户审阅。试运行结束后汇报结果分布、存档数、内存、平均耗时，并参照辽宁、安徽的设置检查是否需要 `page_recycle`。

用户同意后才把通过的规格改为 `enabled`，先用 `backfill 2026-01-01 至今 --dry-run` 展示计划，再执行全年补采。每日新任务和保活另行打开并记账，核实本省是否也存在“停采约 1 小时登录就过期”；确认前不照搬其他省的保活间隔或会话假设。任何扩大预算、启用、backfill、保活或持续运行都要有对应的用户批准和台账记录。

### 第 5 步：常驻运行，接入 fleet

写 systemd 用户单元，部署文件明确写 `UMask=0077`，数据目录和运行目录权限明确为 0700，不依赖操作员记忆。网络方式明确写为直连，不留空、不靠默认值。涉及公共 fleet 的主机清单示例、健康检查、飞书告警和每日摘要，由总监工在公共分支统一做，本省只提需求。`~/.config/pmos-fleet/hosts.json` 不进 Git，修改前先告诉用户。

登录全由 fleet 负责。现在是用户在 VNC 里手动登录。fleet 的 `--login-only` 已经接好，但先锁着，现在会返回 `sms_unconfigured`。解锁要等两件事：短信转进飞书，`~/Desktop/滑块` 里加上三省站点。解不解锁由用户和 fleet 会话决定。本省适配不碰登录、滑块和验证码，只用 `fleet login heilongjiang --check-only` 看有没有登上。

第一个发布版本定为 `r1`：复制发布目录、逐文件校验、生成 `SHA256SUMS`，部署前把版本摘要、文件清单和校验结果给用户看。fleet 的浏览器启动和 VNC 公共能力均由总监工在公共分支统一做，本省只提需求。

### 第 6 步：收尾

`HEILONGJIANG_ADAPTATION.md` 最终写完整：适配范围、指标状态表、截图文档位置和 SHA、已知问题、维护命令、请求预算、原件归档位置和需要人工介入的情况。跑全部测试，包括其他省的测试；离线通过、抽样通过和线上持续运行分别报告，不能混为一个状态。

合并前停下来交给 Claude 审查。推公开镜像前做一次公开性扫描，确认没有截图、真实机组 ID、企业名称、人名、账号、token、cookie 或任何原始数据。审查、公开镜像和 fleet 公共代码都由总监工在公共分支统一处理，本省只提供本省文档和脱敏清单。

## 命令行放行方案

以总监工在公共分支 `province/new-provinces-base` 上的 `pmos/docs/NEW_PROVINCE_GATE.md` 为准，本节只是摘要；本省不在这里复制公共门禁细节，也不修改 `cli.py`。

- 两道锁：代码里写死的名单只含 `heilongjiang`、`jilin`、`tianjin`，再加上 `province.json` 的 `release.mode = adapting`；两道都满足才放行。原有白名单一字不改。
- 新省默认全拒，只放 `check`、`datasets`、`status`、`health`（fleet 巡检要用），以及当前阶段经公共方案明确放行的命令。有了 `province.json` 后，旧白名单会自动让 `try-report`、`collect-one`、`accept`、`backfill`、`ack` 等命令进入解析路径，公共门禁仍会对新省关闭它们。
- 每个放行命令都必须带用户原话的 `--approval`，先把原话、命令、代码 SHA 和意图记入台账，再执行动作。
- 五省和 `testland` 调用这些命令仍然被拒；冀北只断言“被拒、没有动作”，不改变其现有目录和行为。
- “一次一个、间隔不小于规定值”只管站点同源的业务数据请求（XHR/fetch）；静态资源（JS、CSS、图片、字体）和登录换票照 RequestGate 放行，不受“一次一个、间隔”限制，但每一个都要记账、计数。
- 侦察的观察模式由公共分支在现有 RequestGate 上扩展，以公共 `NEW_PROVINCE_GATE.md` 为准。门禁测试使用公共分支确定的文件名并放在公共分支；fleet 扩展同样放在公共分支。公共代码、侦察工具、截图文档工具和 fleet 由总监工统一做，本省只提需求；登录按本文件第 5 步的 fleet 口径处理。
- 公共分支更新后，本分支用 `git merge --no-ff province/new-provinces-base` 合进来，不 rebase，不 push；冲突只按公共方案解决，不能借合并修改其他省或放宽本省规则。

## mzz 只读环境核对

以下是总监工 11-19 已完成的环境现状，依据用户原话“给mzz装最新的python”“把爬虫要的环境都装好”。本省没有再次登录、安装、启动、停止或修改 mzz，也没有访问任何站点。

### 端口、显示和资源边界

黑龙江使用显示 `:4`、CDP `9231`、VNC `5904`、profile `/home/mzz/pmos-browser/heilongjiang` 和数据目录 `/home/mzz/pmos-data/heilongjiang/`，网络方式为直连。`5901` 是冀北在 Mac 上使用的 VNC 端口，fleet 有防冀北端口检查，SSH 转发时也会撞，因此黑龙江改用 `5904`；用户在 Mac 上转发时使用本地端口 `15904`，例如 `ssh -N -L 15904:127.0.0.1:5904 mzz`。吉林、天津的端口以总监工的公共资源表为准，本省不占用。陕西各单元归 fleet-design 会话管，本省不碰也不复核。陕西既有浏览器、目录和 systemd 单元不在本省范围内。

黑龙江浏览器单元为 `pmos-heilongjiang-browser`，VNC 单元为 `pmos-heilongjiang-vnc`；第 4 步才会有的 PMOS worker 单元名为 `pmos-heilongjiang`。`province.json` 的 `cdp_url` 为 `http://127.0.0.1:9231`，与这里的 CDP 端口一致。浏览器起来是空白页，第一次手动登录时，用户在 VNC 里的地址栏自己输入站点地址。

mzz 是 Jetson Orin `aarch64`，8 核，内存约 15 GiB。三省浏览器、CDP、VNC 和数据目录必须使用各自声明的端口、显示和路径；网络方式明确写为直连。部署前由公共 fleet 方案做冲突检查，运行时按 cgroup 和主机内存采样，不以静态估算代替实测。

### Python、Playwright 和浏览器连接

总监工已经安装：

- Python `3.15.2`：`/home/mzz/.local/bin/python3.15`；
- 三省共用虚拟环境：`/home/mzz/.venvs/pmos-py315/bin/python`；
- 虚拟环境中的依赖：Playwright `1.63.0`、`olefile`、`xlrd 2.0.2`、`pdfplumber`、Pillow、`python-docx`。

Playwright 必须保持 `1.63.0`。`driver_memory.cjs` 只认审过的驱动 SHA，升级会报 `unreviewed_playwright_driver`；不运行 `playwright install`。PMOS 通过 CDP 连接系统里的 Chrome `158`，不下载或启动 Playwright 自带 Chromium。黑龙江走 `pmos/pmos/browser/attach.py` 的 `connect_over_cdp`，代码和驱动版本按总监工的公共审查结果固定。

mzz 默认 umask 是 `0002`。本省服务单元必须在部署文件中明确写 `UMask=0077`，黑龙江数据目录和运行目录必须是 0700，确保权限不依赖登录 shell 或操作员当前 umask。

### 浏览器、VNC、fleet 和网络

黑龙江的浏览器和 VNC 由 fleet-design 会话接入 fleet，使用显示 `:4`、CDP `9231`、VNC `5904`、profile `/home/mzz/pmos-browser/heilongjiang` 和数据目录 `/home/mzz/pmos-data/heilongjiang/`。网络方式为直连，配置时明确写明直连，不留空、不靠默认值。PMOS 通过 CDP `9231` 附加 fleet 已就绪的浏览器，本省不写、不改 fleet，也不自己启动浏览器。登录全由 fleet 负责，目前由用户在 VNC 里手动登录；本省只用 `fleet login heilongjiang --check-only` 检查是否已登录。fleet 的公共改动、公共 unit、hosts 示例和私有 `~/.config/pmos-fleet/hosts.json` 管理均由总监工负责，hosts 文件不进 Git，改之前先通知用户。

## 复用判断（均标为“待第 1 步核实”）

下面只写可能复用的部件，不写入任何黑龙江规格：

- **辽宁 component 和 FineReport：待第 1 步核实。** 如果页面组件、iframe、请求归属和页面自带 token 流程一致，可复用 `component` transport 的调用框架；只有真实响应确认同样的 `htmlTag`、分页和时间格后，才可复用 `pmos/pmos/finereport.py` 的离线校验函数。
- **冀北菜单清单和候选生成：待第 1 步核实。** `migration/jibei.py` 先核对非敏感菜单清单和来源 SHA，再由 `first_page_specs()` 生成普通菜单第一页候选；冀北 182 个菜单中有 141 个普通菜单，最终生成 138 个公告和 3 个主体列表候选。黑龙江可复用“先 inventory、后 candidate”的顺序和分页身份思想，但 GUID、市场 ID、组件和路径必须重新观察。
- **山西 fetch：待第 1 步核实。** 如果请求模板只改变日期或维度且认证头由页面模板提供，可复用 fetch 的请求绑定和响应验证；不能复制山西 endpoint、header 或字段。
- **安徽 UI 导出：待第 1 步核实。** 如果来源是表单填写、查询和导出，可复用 UI 传输的菜单定位、字段校验和 Blob 归档；一次 UI 操作触发的每条请求仍需逐条记账。
- **冀北公告分页：待第 1 步核实。** 如果黑龙江是公告列表，可复用父列表身份、连续页、附件 fileId 和停止条件的思路；列表和附件仍需分开证明。

## 离线测试和第 0 步状态

本次返工仍只允许本地离线测试，不访问网站、不连接 mzz、不启动浏览器、不修改公共代码。测试命令：

```sh
cd /Users/yunyu/Desktop/PMOS项目/worktree/heilongjiang/pmos
/Users/yunyu/.local/bin/python3.12 -B tools/test_offline.py
```

本轮实测：使用 `/Users/yunyu/.local/bin/python3.12`（Python 3.12.13）在 `pmos/` 目录运行 `-B tools/test_offline.py`，结果为 `984` 项总计、`921` 个通过、`63` 个跳过、`0` 个失败。此前基线为 `950` 项总计、`887` 个通过、`63` 个跳过、`0` 个失败；新增项目来自公共 GATE-1 测试。本轮不改 fleet。fleet 全量测试基线为 `944` 项运行、`10` 项跳过、`1` 项失败，唯一失败是 macOS 的 `__CF_USER_TEXT_ENCODING` 环境变量导致的 `test_chrome_cgroup`。

## 第 0 步停点与待用户决定

本省第 0 步等待以下事项到位：

1. GATE-1 和 GATE-2 都已合入：GATE-1 合并提交 `7d0f1c82`，GATE-2 合并提交 `8088ec85`；
2. fleet 浏览器和 VNC 就绪；
3. 用户在 VNC 里手动登录并核对 origin；
4. 用户给出读菜单树的原话，并决定第一批侦察范围和业务预算 `N`。

在这些事项到位前，不访问黑龙江站点，不在 mzz 上做任何动作。

## HL-2 适配队列与分类（2026-11-23）
纳入 144 项，其中 inventory 登记有数据 113 项、当次为空 31 项。下列队列先处理数值、计划与月报，再处理综合披露目录和其他分页结构。附件归档使用目录已绑定记录，放在列表验收之后。
传输选用页面原生组件（`component`）。现有山西 fetch、安徽界面导出、辽宁帆软协议及陕西 PDF 流程没有同形态传输依据。山西、辽宁的纯 JSON 解析已有历史回放，本省沿用辽宁行校验并为时点、分页和空响应增加约束。冀北的公告分页及 `documents.py` 提供附件账本模式，目录结构用黑龙江自己的字段与分页规则。
去重对照包括 HL079 / HL349。两入口曾同页、同页长且得到相同的 2,182 条共享目录及相同原件 SHA，HL079 保留目录规格，HL349 按用户归类排除。HL349 的独立指标身份未证实。共享目录后来的默认表有 2,189 条，80 条页长只在该默认视图证实。其他披露目录即便共享接口和组件，仍按各自节点和筛选区分。HL014 与 HL041、HL024 / HL025 / HL062 / HL063 有同字节样本，原件从不同端点返回。HL022 与 HL030、HL055 与 HL056 仅有部分行重合。当前范围内确认的采集别名为 0。
数字只算 2026-01-01 至 11-23 的固定条件主查询或列表分页。日表按 327 天，月表按 11 个月，快照按一次。目录以当时页长、总数及已证实的较大页长计算。空目录总数缺失时只计一笔已观察条件。每个查询约占一个 1 秒间隔，时长不含响应、初始化或解析。没有找到可证明范围等价的全选或导出。下拉组合是当次已加载数量，乘积只用于估算，未证明独立、稳定或完整。
既有规模表针对 41 项门户代表条件和 88 个披露目录条件，估算 12,807 次主查询或分页，约 0.148 天间隔及 72.0 MB JSON。若门户已见选项均可独立枚举，条件模型升至 1,089,618 次（约 12.61 天）。HL022、HL024、HL025、HL030、HL062、HL063 是主要成本来源。另有 395 个附件引用，原件下载、详情请求及附件体积待核。
大表采用同次查询返回的整表。已证实 HL288 每页 50 条、HL289 每页 1,000 条可分别完整覆盖当前条件。HL079 对原绑定条件仍按 10 条每页估计 219 页，默认视图最大页长及末页还须复核。
批次 | 分类 | 指标 | 条件主请求 | 间隔天数
---|---|---|---:|---:
HL2-B01 | 日表96点曲线 | HL002, HL004, HL014, HL020, HL021, HL024, HL025 | 2,289 | 0.0265
HL2-B02 | 日表96点曲线 | HL031, HL040, HL041, HL042, HL044, HL045, HL046 | 2,289 | 0.0265
HL2-B03 | 日表96点曲线 | HL047, HL048, HL049, HL050, HL051, HL052, HL062, HL063 | 2,616 | 0.0303
HL2-B04 | 短表与计划日表 | HL019, HL029, HL032, HL033, HL034, HL053, HL060, HL061 | 2,616 | 0.0303
HL2-B05 | 长表与逐小时日表 | HL022, HL030, HL054, HL055, HL056, HL057, HL058, HL059 | 2,616 | 0.0303
HL2-B06 | 门户月表 | HL015, HL017, HL018, HL065, HL066 | 55 | 0.0006
HL2-B07 | 门户空日表与待核结构日表 | HL005, HL006, HL007, HL008, HL009 | 1,635 | 0.0189
HL2-B08 | 门户空日表与待核结构日表 | HL010, HL012, HL013, HL016, HL037, HL064 | 1,962 | 0.0227
HL2-B09 | 综合披露记录目录 | HL082, HL083, HL084, HL085, HL087, HL089, HL090, HL091, HL179 | 9 | 0.0001
HL2-B10 | 综合披露记录目录 | HL220, HL221, HL222, HL226, HL227, HL228, HL229, HL230, HL232 | 9 | 0.0001
HL2-B11 | 综合披露记录目录 | HL234, HL235, HL241, HL242, HL243, HL244, HL245, HL246, HL247 | 9 | 0.0001
HL2-B12 | 综合披露记录目录 | HL248, HL249, HL250, HL251, HL252, HL253, HL254, HL255, HL256 | 9 | 0.0001
HL2-B13 | 综合披露记录目录 | HL257, HL258, HL259, HL260, HL261, HL262, HL263, HL282, HL285 | 9 | 0.0001
HL2-B14 | 综合披露记录目录 | HL080, HL081, HL088, HL102, HL153, HL181, HL185, HL212, HL213 | 30 | 0.0003
HL2-B15 | 综合披露记录目录 | HL214, HL215, HL216, HL217, HL218, HL219, HL223, HL224, HL225 | 24 | 0.0003
HL2-B16 | 综合披露记录目录 | HL236, HL237, HL238, HL239, HL240, HL096, HL098, HL174, HL175 | 25 | 0.0003
HL2-B17 | 综合披露记录目录 | HL176, HL177, HL178, HL180, HL182, HL183, HL184, HL231, HL233, HL283 | 10 | 0.0001
HL2-B18 | 门户快照、公告、共享目录和名册 | HL023, HL073, HL079, HL284, HL287, HL288, HL289, HL290 | 226 | 0.0026

覆盖这 144 项的逐项条件模型合计 16,438 次主请求，纯间隔约 0.190 天。若所有已加载下拉能独立组合，未知条件仍按一组，则为 1,093,249 次，约 12.65 天。两个模型都不含附件及额外业务请求，完整年度范围仍待核。

指标 | 传输 / 解析器 | 周期 | 下拉或范围 | 页长 | 格式 | 主请求 / 秒
---|---|---|---|---|---|---:
HL002 | component / 本省96点曲线 | day | 5 | 未发现分页 | JSON | 327
HL004 | component / 本省96点曲线 | day | 1 | 未发现分页 | JSON | 327
HL014 | component / 本省96点曲线 | day | 1 | 未发现分页 | JSON | 327
HL020 | component / 本省96点曲线 | day | 无下拉 | 未发现分页 | JSON | 327
HL021 | component / 本省96点曲线 | day | 无下拉 | 未发现分页 | JSON | 327
HL024 | component / 本省96点曲线 | day | 705 | 未发现分页 | JSON | 327
HL025 | component / 本省96点曲线 | day | 705 | 未发现分页 | JSON | 327
HL031 | component / 本省96点曲线 | day | 无下拉 | 未发现分页 | JSON | 327
HL040 | component / 本省96点曲线 | day | 1 | 未发现分页 | JSON | 327
HL041 | component / 本省96点曲线 | day | 1 | 未发现分页 | JSON | 327
HL042 | component / 本省96点曲线 | day | 3 | 未发现分页 | JSON | 327
HL044 | component / 本省96点曲线 | day | 1 | 未发现分页 | JSON | 327
HL045 | component / 本省96点曲线 | day | 1 | 未发现分页 | JSON | 327
HL046 | component / 本省96点曲线 | day | 2 | 未发现分页 | JSON | 327
HL047 | component / 本省96点曲线 | day | 1 | 未发现分页 | JSON | 327
HL048 | component / 本省96点曲线 | day | 1 | 未发现分页 | JSON | 327
HL049 | component / 本省96点曲线 | day | 1 | 未发现分页 | JSON | 327
HL050 | component / 本省96点曲线 | day | 1 | 未发现分页 | JSON | 327
HL051 | component / 本省96点曲线 | day | 2 | 未发现分页 | JSON | 327
HL052 | component / 本省96点曲线 | day | 18 | 未发现分页 | JSON | 327
HL062 | component / 本省96点曲线 | day | 705 | 未发现分页 | JSON | 327
HL063 | component / 本省96点曲线 | day | 705 | 未发现分页 | JSON | 327
HL019 | component / 本省短表 | day | 无下拉 | 未发现分页 | JSON | 327
HL029 | component / 本省短表 | day | 无下拉 | 未发现分页 | JSON | 327
HL032 | component / 本省短表 | day | 无下拉 | 未发现分页 | JSON | 327
HL033 | component / 本省短表 | day | 无下拉 | 未发现分页 | JSON | 327
HL034 | component / 本省短表 | day | 1 | 未发现分页 | JSON | 327
HL053 | component / 本省短表 | day | 1 | 未发现分页 | JSON | 327
HL060 | component / 本省短表 | day | 3 | 未发现分页 | JSON | 327
HL061 | component / 本省短表 | day | 1 | 未发现分页 | JSON | 327
HL022 | component / 本省保留位置宽表 | day | 113×2 | 未发现分页 | JSON | 327
HL030 | component / 本省保留位置宽表 | day | 113×2 | 未发现分页 | JSON | 327
HL054 | component / 本省长表 | day | 无下拉 | 未发现分页 | JSON | 327
HL055 | component / 本省长表 | day | 无下拉 | 未发现分页 | JSON | 327
HL056 | component / 本省长表 | day | 无下拉 | 未发现分页 | JSON | 327
HL057 | component / 本省逐小时表 | day | 无下拉 | 未发现分页 | JSON | 327
HL058 | component / 本省逐小时表 | day | 无下拉 | 未发现分页 | JSON | 327
HL059 | component / 本省逐小时表 | day | 无下拉 | 未发现分页 | JSON | 327
HL015 | component / 本省平表（复用辽宁结构校验） | month | 无下拉 | 未发现分页 | JSON | 11
HL017 | component / 本省平表（复用辽宁结构校验） | month | 无下拉 | 未发现分页 | JSON | 11
HL018 | component / 本省平表（复用辽宁结构校验） | month | 无下拉 | 未发现分页 | JSON | 11
HL065 | component / 本省月报 | month | 无下拉 | 未发现分页 | JSON | 11
HL066 | component / 本省月报 | month | 无下拉 | 未发现分页 | JSON | 11
HL005 | component / 本省平表（复用辽宁结构校验） | day | 0 | 未发现分页 | JSON | 327
HL006 | component / 本省平表（复用辽宁结构校验） | day | 1 | 未发现分页 | JSON | 327
HL007 | component / 本省平表（复用辽宁结构校验） | day | 0 | 未发现分页 | JSON | 327
HL008 | component / 本省平表（复用辽宁结构校验） | day | 0 | 未发现分页 | JSON | 327
HL009 | component / 本省平表（复用辽宁结构校验） | day | 1 | 未发现分页 | JSON | 327
HL010 | component / 本省平表（复用辽宁结构校验） | day | 无下拉 | 未发现分页 | JSON | 327
HL012 | component / 本省平表（复用辽宁结构校验） | day | 无下拉 | 未发现分页 | JSON | 327
HL013 | component / 本省平表（复用辽宁结构校验） | day | 无下拉 | 未发现分页 | JSON | 327
HL016 | component / 本省平表（复用辽宁结构校验） | day | 无下拉 | 未发现分页 | JSON | 327
HL037 | component / 本省平表（复用辽宁结构校验） | day | 无下拉 | 未发现分页 | JSON | 327
HL064 | component / 本省平表（复用辽宁结构校验） | day | 无下拉 | 未发现分页 | JSON | 327
HL082 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL083 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL084 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL085 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL087 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL089 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL090 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL091 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL179 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL220 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL221 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL222 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL226 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL227 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL228 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL229 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL230 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL232 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL234 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL235 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL241 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL242 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL243 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL244 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL245 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL246 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL247 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL248 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL249 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL250 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL251 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL252 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL253 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL254 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL255 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL256 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL257 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL258 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL259 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL260 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL261 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL262 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL263 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL282 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL285 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL080 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 4
HL081 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 2
HL088 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 3
HL102 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 9
HL153 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 2
HL181 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 4
HL185 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 2
HL212 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 2
HL213 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 2
HL214 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 2
HL215 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 2
HL216 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 5
HL217 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 2
HL218 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 2
HL219 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 2
HL223 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 3
HL224 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 4
HL225 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 2
HL236 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 3
HL237 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 2
HL238 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 11
HL239 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 2
HL240 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 3
HL096 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL098 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL174 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL175 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL176 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL177 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL178 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL180 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL182 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL183 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL184 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL231 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL233 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL283 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL023 | component / 本省平表（复用辽宁结构校验） | snapshot | 无下拉 | 未发现分页 | JSON | 1
HL073 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 10 | JSON | 1
HL079 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 10 | JSON | 219
HL284 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL287 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1
HL288 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 50 | JSON | 1
HL289 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 1000 | JSON | 1
HL290 | component / 本省目录分页（复用辽宁行校验） | snapshot | 当前条件 1；历史筛选未知 | 20 | JSON | 1

### 未纳入的 207 项

原因 | 数量 | 菜单编号
---|---:|---
按用户决定标为空或无权限，停止采集 | 91 | HL001, HL003, HL026, HL027, HL028, HL035, HL036, HL038, HL039, HL043, HL068, HL069, HL071, HL075, HL265, HL266, HL267, HL268, HL269, HL270, HL271, HL272, HL273, HL274, HL275, HL276, HL277, HL278, HL279, HL280, HL281, HL292, HL293, HL294, HL295, HL296, HL297, HL298, HL299, HL300, HL301, HL302, HL303, HL304, HL305, HL306, HL307, HL308, HL309, HL310, HL311, HL312, HL313, HL314, HL315, HL316, HL317, HL318, HL319, HL320, HL321, HL322, HL323, HL324, HL325, HL326, HL327, HL328, HL329, HL330, HL331, HL332, HL333, HL334, HL335, HL336, HL337, HL338, HL339, HL340, HL341, HL342, HL343, HL344, HL345, HL346, HL347, HL348, HL349, HL350, HL351
历史异常，缺独立查询证据 | 8 | HL011, HL067, HL070, HL113, HL134, HL135, HL173, HL264
导航、范围外或无独立指标 | 5 | HL072, HL074, HL076, HL077, HL078
实例明确拒绝 | 72 | HL086, HL092, HL093, HL094, HL095, HL097, HL099, HL101, HL103, HL104, HL105, HL106, HL107, HL108, HL109, HL110, HL111, HL112, HL114, HL115, HL116, HL117, HL118, HL120, HL122, HL128, HL130, HL132, HL133, HL141, HL144, HL145, HL146, HL147, HL148, HL149, HL150, HL151, HL152, HL154, HL155, HL156, HL157, HL158, HL159, HL160, HL161, HL162, HL163, HL165, HL166, HL167, HL168, HL169, HL170, HL171, HL172, HL186, HL187, HL199, HL200, HL201, HL202, HL203, HL204, HL205, HL206, HL207, HL209, HL210, HL211, HL286
附件异常且缺独立列表证据 | 2 | HL100, HL119
上游服务异常 | 29 | HL121, HL123, HL124, HL125, HL126, HL127, HL129, HL131, HL136, HL137, HL138, HL139, HL140, HL142, HL143, HL164, HL188, HL189, HL190, HL191, HL192, HL193, HL194, HL195, HL196, HL197, HL198, HL208, HL291


## HL-2 分批验证状态

待绑定的候选保留 `candidate`。表中 SHA256 指查询原件和绑定截图，截图可在私有图册或查询回执定位。行比较保留源字段和行序，含空值、0、负数和重复行。业务单位、界面合计、缺页及全年覆盖另列补证。每项的采集范围和边界见规格 `source.open_evidence`。

HL-2 初版规格记录已由下文的 HL-2b 绑定更新。公共正式抽样和采集入口等待按省接入。日、月 `period.start` 暂为用户指定补采窗口的起点，最早有数据的日期未证实。综合披露附件使用目录记录的引用，下载绑定和原件仍待验。

### HL2-B01 日表96点曲线

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL002 | component / quarter_hour | candidate | — | `65bd0aeb319eb27982093ad6cec8edd8d32a44f178ea641034b81ed580cb1156` | `77db71ddc29b34db0f79ad494ba1f04d39fc6eab7f19f112bbf97e2fa094979f` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL004 | component / quarter_hour | candidate | — | `6adca835a4e09dc3219039172982619a9185ec7daf60935c73d02f993d0671d1` | `a935eb6e1d99b76a2674a37f454b7ad482439157f12389a0d3feb9361c2c31ed` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL014 | component / quarter_hour | candidate | — | `d8403102da3d3ba90d1527ef18f4870c8250f5688e1cc64d0d5ae177c1dfe4dd` | `0b89575259c18b794f9b407b0e954f4edd6582ac55efe130c9b5867d885819a1` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL020 | component / quarter_hour | candidate | — | `2cae3e1a72944e8d514a978e23c7138f724a303a5a3c69e7b5eee596f837b550` | `2cb4eef85835e0d41a89a5c28f2e0951061d2e9cde127d6fdcdf661e1771c038` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL021 | component / quarter_hour | candidate | — | `56c3a12d1f75173054492e660df9157f8df27ef7cd23f83a8a11220a18e83d5b` | `1fb1797b060a73da0dfb1f12bd278288b5e812b7e60628df0e957f91dd729533` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL024 | component / quarter_hour | candidate | — | `8fed60bfbc747a9e35b2d5a259c9ee5921578040d06e60a16b12c45c1f2a844f` | `d95860d0a4f6d03638d54a95c49f13082c0a06b0a9503a73372ebc81e6ec0515` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL025 | component / quarter_hour | candidate | — | `8fed60bfbc747a9e35b2d5a259c9ee5921578040d06e60a16b12c45c1f2a844f` | `16cf9b1ae736f34997d883d4d3f54e5b12288a940fffa0fda2dbc1465cb3da28` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核

### HL2-B02 日表96点曲线

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL031 | component / quarter_hour | candidate | — | `3bb9cde5580f469ef73ca5097178b74b599200e075afb2fc250c59fa15b3e2b8` | `d5a78e8a38fcfc2fdf5268f122e669c55a387ae16a6bbf9e30ca9f89f9e4308a` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL040 | component / quarter_hour | candidate | — | `f396b3d0115747d3ed015448453b38c303757b62e2502aae22124f6402572ed0` | `879ce6025547b051cc78d34f0bf5ba8fecbf828d7023ebbd13891610cf1ecaf1` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL041 | component / quarter_hour | candidate | — | `d8403102da3d3ba90d1527ef18f4870c8250f5688e1cc64d0d5ae177c1dfe4dd` | `18f78ae6c3071b028a3735f3879236fc34dcd2b53cecd62b840834589b15475e` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL042 | component / quarter_hour | candidate | — | `1a95719e363a687e13c636777deb454f0c119f5f22c54f1c798130f8beaa5c80` | `04ba38fff9890ea802e9113623267e727aeb45fc75650efd5c3ac8691fdad35b` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL044 | component / quarter_hour | candidate | — | `30dcfaa4ba94783a0171d520275f1d26dd5003ba108cae821acd58885345624d` | `4ef9552faad2ba29423a3de4d31788dd0b95759dc4919e5c73375fa9d13cb003` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL045 | component / quarter_hour | candidate | — | `3a44ecb41ce9faa1a5a5f8e8427e6e1dd3f33dacb819fd563e9f034fe3117afa` | `d27cd567601646d1f5ebec59dde252aa184a860e81dd22d929cdcb5008054d38` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL046 | component / quarter_hour | candidate | — | `fc50650eacbe73329c53d70de952c30dfc26fd8903d265d1805c93cddd729dc9` | `c46ca3764b77b1476ad631cfbbecac4ab751b57ff84f6aa03f8ab5e24ffc1ff6` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核

### HL2-B03 日表96点曲线

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL047 | component / quarter_hour | candidate | — | `d0175dde1fe52a88cd240e37a1cee1fa6985c6612449fa2863c4cff08c56a8b0` | `5fe4d670896c84c390ad7a20c060b62d51896fb462e33a48ffe1eb33078d1280` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL048 | component / quarter_hour | candidate | — | `638863bc2d02e6c8a39b899657a1455d704795f14d31ed8ae30e74423152da99` | `79918f51535e5cebff2c0332881cfc4cf6c1464198e935975b1171ec8d096a7b` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL049 | component / quarter_hour | candidate | — | `0a87ae91d5844788e9ad46d2d06c20371fe1b58639a124fd98b5de10311fa8d1` | `96ee2e4403b58f8990df6eb1abdaabddd359b859defb75e3adfbd5aa2f86d6cc` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL050 | component / quarter_hour | candidate | — | `09fca81e198db6bc95f5ee2980cf654f580a6053c488b4be62fade142a4ee530` | `ae83eba96a2f3269eca8459e8b387a5a87c89e1dc4c812bee11aaf1a371f0a0e` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL051 | component / quarter_hour | candidate | — | `03a211512e20ad3cd815ac957b758a1498c9c2d7b36a61bdf5a22092399afeda` | `44070e6a506bebdcf240f45ed1fdce30c42696232379d59f726686b2da05b54c` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL052 | component / quarter_hour | candidate | — | `3a152b542ed0950be5b4b8a7dfcd43cd9c1709a65c388a69c4f29a472cb737a7` | `0e4158618fe636b9ab086451cfecc73df547e7f0e82a6eb1e915f3f97406015b` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL062 | component / quarter_hour | candidate | — | `8fed60bfbc747a9e35b2d5a259c9ee5921578040d06e60a16b12c45c1f2a844f` | `ab0e5fa15d36bfd29615008426d974e35a59f0527edfe6fce76166e767d5dfd5` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL063 | component / quarter_hour | candidate | — | `8fed60bfbc747a9e35b2d5a259c9ee5921578040d06e60a16b12c45c1f2a844f` | `b7207d38a962086dff36f862c07dd6c2d8c4fa2cce578d2da68611d5393fa3c9` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核

### HL2-B04 短表与计划日表

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL019 | component / small_tables | candidate | — | `a0d3344a849f8cdc818485022eca17939c33919cdc6bff5a6c082dabe776a229` | `c8fe25ed3151f1c4322858ecc43f72b83e35fc98be49505f991829313e87fb0f` | 22 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL029 | component / small_tables | candidate | — | `b5c83bdde661d2816a6a7a086195c022c8c3db72ba70b0226e47bcf3be8dcb5c` | `4a69572fc5851a9108241f02e24308039bb6c7f3a0b09ca9184aa7deb854ffda` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL032 | component / small_tables | candidate | — | `8d91cf19286c87648b61050bc96a9687d939c1b991b83b1d1f874a7bc197ebbc` | `9eeca791a3afbbc18258ec20474904dde3de3167c1f45d385b4f66218ec0d6cf` | 24 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL033 | component / small_tables | candidate | — | `b59d541585c1af272e6f7efef7c6e7ac20eec6036860c92f55e2e14c0f85211e` | `0cd7c5022ce6b9ad781a04c95ba6b5aab7e906dc5b77efec55ce48adc8a2ac75` | 7 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL034 | component / small_tables | candidate | — | `8532631ba74c36ed2ccdfe38be691df6976ab37dfb3cb3976898a2eab87a74ed` | `6815418680654982bba3c4db8f95589f7dbe78709b9bd784c8702dc51392ab02` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL053 | component / small_tables | candidate | — | `751c577b9b210a00a192bb104042db674551a9fb83d2058e7618c00962daad40` | `b79eef4d2ec61bf02d48aaf5fe81db69f8faa7dacbe5d6e48d3d4d8861a87714` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL060 | component / small_tables | candidate | — | `9241b87904ce067522da7d7f7a748babed0a8ed8b0e6c021da1a8f3073f141b8` | `0698022f64f3c7ac546467c406a743698eecc88b55aab2ffed3c701e28b3d509` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL061 | component / small_tables | candidate | — | `0a3e1e0edcce91fae4a05818f24861a8b2e05ca7b6d971424dfc38896cdb176d` | `51536d881cf1a00bea65207e6e11e893ae8f31e8688903f75acb76d939b76210` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核

### HL2-B05 长表与逐小时日表

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL022 | component / positional_curves | candidate | — | `c7f74cc91af9c689a5b7c072ae0afc940f93bc8eae4b6861673f9ad35f5e643f` | `5f87c686294f5e03cccefaceecb25fd10728c0cb06361606f97e998ca0152a55` | 15 行、2 张原图，原生表逐行一致，日期请求体及最早期待核，时点映射待核
HL030 | component / positional_curves | candidate | — | `9535c3816f92fb4373ab58787b16b13b6251e3caf7fda9b57fe4344df78eb767` | `f28452e833081b233496a87e699f8ef63a7b29487f8b3f4d575a973e28b4a177` | 1 行、2 张原图，原生表逐行一致，日期请求体及最早期待核，时点映射待核
HL054 | component / large_tables | candidate | — | `8c1e7a437501226660b6f814ff83d84d3a4aadc37203ae196462506ebf8f1c5c` | `72ad17f713df942ed11318751def3247d8108e1180c470c50cd772fcf07edf9a` | 417 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL055 | component / large_tables | candidate | — | `8e856b07a5650092939fb55cbc0b039bfd65e157befcddecfc08b1ebf5a05d1c` | `aa9fbcc56461eb3a180e66c332ece0cbd6a5d967cdb998d7d81fb0e3b257237e` | 57 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL056 | component / large_tables | candidate | — | `3ede125bc3a2641b18cd1dd59359cd9974031deb32cd04f62e79dec782a19b4c` | `7ff1dca93f1041097e91066a377f6574c43db4e99941220bcf11b56e7aee397c` | 69 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL057 | component / hourly | candidate | — | `fb9447a2eae18346cb8a58d7f5817cda998445980157281a8cca61ff2fe664c8` | `6ad83286afc8d33d972673595f797eb670cc8e3c53d0b5dca922d8b9a5aefb08` | 24 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL058 | component / hourly | candidate | — | `b5957e7e4325f222b145fba9523bea61fca28d0fefdeaea64752fc810d3215f4` | `e6f3a5e405b48be3137e052dd4188a1be4d1713466b24670cb2d93ff7f8f7b4d` | 24 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL059 | component / hourly | candidate | — | `6e9fa9f1ab68ae97b340075173db37d2ac1c4906611a6d453d64f4dd9f000c96` | `25cd5273e989237f82518239555522f23d32c7a4b161c4127940df75ef11f98b` | 24 行、2 张原图，原生表逐行一致，日期请求体及最早期待核

### HL2-B06 门户月表

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL015 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `ccc4efa1186b91044a2f0af363f87fb3b9773629a08dd46c9d91feddc21676c4` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核
HL017 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `dc05b3e50ec71fa3bb6ac82559ba87bf9d006b1b7934f048af19e636f21b4629` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核
HL018 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `a621e03b8cf2004d6a2baa8e76c850f8427b1da7149afc4ac1343818e130a9f1` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核
HL065 | component / monthly | candidate | — | `0716daadfd2d517fcaf65fa9880d5d5abdbe855bb0150c3e748b1c1262bb42f8` | `e1d9f8ae6a3ac363c2c45eeac2e30fba41205d73c5a14f9b3d1819edcc851488` | 95 行、2 张原图，原生表逐行一致，日期请求体及最早期待核
HL066 | component / monthly | candidate | — | `1f9b346d7235e66ac93abbaad936018c1824ea8c03aac96cfe29f08b90b87f3b` | `4208444866bd29ed39fd3f8865638c0505c6632cc7db304f47f658f8b90b6e68` | 95 行、2 张原图，原生表逐行一致，日期请求体及最早期待核

### HL2-B07 门户空日表与待核结构日表

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL005 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `6a43475b2ba14aa5a1e597f51f9d8cc35672bf8eba59baf7b600d3ba1cee7b48` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核
HL006 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `6434f8c97f65f9f18664ae346bca978d9911a7081cdd7ee009d7351d36dd4350` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核
HL007 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `e5625288de2310f52be9c647b04bb4fdb2eb3c9b73616304bb31f2d766b0288d` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核
HL008 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `b94138cfce259df8ef87d6ae86f367693c565c662c17e87a017cdd85f4f78869` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核
HL009 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `97349fc653391e601fa804dbf43ee9dac3a73d88a96d076927b302d576e7dfd6` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核

### HL2-B08 门户空日表与待核结构日表

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL010 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `2a4e24a26946e13c95ff0474fe4ef954f76b9553392e8dff4507c0cc353abfbe` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核
HL012 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `42ac1cb3efe19cd375ca0866bad03161a0477270b261609dcb79cdf0249709e1` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核
HL013 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `cda6d2fd1ac10a23c0ae1a189321869b829c4e412d1951f2e43deee191704dd9` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核
HL016 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `cd208d8f2d6a3c4477638badac9cf3d552161493e6f74f279dcd780e1591772d` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核
HL037 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `1dd70541634815f4b711bf328d0c08c41413f90596564523c782b59d0e253512` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核
HL064 | component / flat | candidate | — | `ea24e6b71120c0e66f25bd3bd6645a3383ed089a8a198e26a8d4d99517ab0755` | `93d4aa7e464d1609cc5cdb610d4b26de6be4e4bd549ce19732fffffd2d36d37b` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，日期请求体及最早期待核

### HL2-B09 综合披露记录目录

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL082 | component / directory | candidate | — | `832fafe062f7757a81dff1242392542ce5616f5fecdcd8fb4c70e8e86b0e593b` | `a6fc21901033352191f978c3e847f9defccff321c36bebf13172b83f4caab674` | 5 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL083 | component / directory | candidate | — | `9ec2a1f1d9da3d499aa8c9bc921d30cda282dbdc28029566423eddafad8358c4` | `c3adbf6209e853ed22296d3be6a06cb4459f5a4901d67fb500cf21ffc192c6e4` | 7 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL084 | component / directory | candidate | — | `c69cecfe1762752ee30d85c88058603bc5c6da19ae730dbcfb9a28bfc50dadef` | `5e25197e385ec04ffe27cb01dd820d9c32ebe85d56cebda2e7204e105ef13ac9` | 5 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL085 | component / directory | candidate | — | `abc4d5acaae413e6bcc94248858b6c040403733a845b7eb574d0c07395a0ed56` | `d6cbea589d12dba0dd1b7000df0d3a25676e7ee38a80516ec57496f75239a814` | 4 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL087 | component / directory | candidate | — | `3b26790abd725b224719f99667cc23ff646b968a349fe706e8d0ef6cb18eb9d6` | `ea3589b4b49bceb46b8df9b9b5f383a119c19ea7abc012475c954a25c0423e43` | 5 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL089 | component / directory | candidate | — | `164216b2922c9c9b18f748c9599cf3cec61d34edf906648076d1ecb99f4c0df3` | `8b8023493e0849609c44db7a4e3033dc4ba9bea5c91f772c414fcfafab1bc937` | 5 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL090 | component / directory | candidate | — | `436f58a8040506f28f659d2da472870ca85535061fdf4b22cf972afa7a964cf0` | `d442202f768adb358ebd0806a28107c8103152428e366dfb9730e0def6788921` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL091 | component / directory | candidate | — | `272bfc1f5deb9174a116abfe61cc2c093c970659e2d8ea469472cab77ab9c33e` | `db478b0457cc10356d3450763775f1ea4df5083a4c3dd49ea49adfb27fe491cd` | 3 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL179 | component / directory | candidate | — | `4202803127f209bec2f5303645b4b9ed01aa6ce4712caeee0a2b7091c0a1ed79` | `6daf88451a5f8e60f79bd810c00351f7cc8dd511dd2d598553d59fdbd447dd79` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核

### HL2-B10 综合披露记录目录

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL220 | component / directory | candidate | — | `f8ccff78bb5fe05aa47fa651c3eda08f5c42b23f41c574dc5667021b1e3b58e3` | `311fb73e6808f5ed5d9bd445a882ba4d52690b139edd7bc615b7ef66a438bc74` | 5 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL221 | component / directory | candidate | — | `ecf1fe8d6a5ad156f58d39dd467f871b953139a350773962cb74e70a2474f43a` | `6a6270b62fcfef84f24578e89c93a0e8a9df3a25a2265cfffda84aa06d50a4bf` | 11 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL222 | component / directory | candidate | — | `5f7716cf72a229e8153275ea263b00cd14b0cfe477fcf7cfabf411518624f15c` | `63e6258715ca612324cf38f5de7b2ac1be4c1ab6ae1907b3a593d89e1004f928` | 3 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL226 | component / directory | candidate | — | `8db7abc7a461ab0a38a96c14076a22de8955c5fe98e73573b9ed0ec6cc710292` | `ddf5f7637ccb608bf525d492afaec468f5fa5a6f8ce2b318379d527e7877ac55` | 3 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL227 | component / directory | candidate | — | `624b0bc096a9786b0b20950698b5308b24950c45bcb14f3d005a056e49aa6aac` | `9222e7acb2e3f85664725428dd2c4ef83bd6277b06861d0a42a840260762ebe0` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL228 | component / directory | candidate | — | `2b1ff4c28888d63f4e2fad644a4ca7f3a7abafdfcb42e389cce5d3b07a7d44af` | `8646c781098edc4be60049511b0dedb505eef715038d27f5abaa032653010944` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL229 | component / directory | candidate | — | `dbf2beb12803340ea4d5db6a83c352efecf61a3a6a58bfcb301c50743de5e471` | `4a07785db9ff6df5d87d66254bd78de2d2edc1ac0b6b2b28f2cf6c2a8c170c15` | 11 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL230 | component / directory | candidate | — | `9a7701a1eca0e31d7869e329299f3ed88752cc81efb83b823f3e9931103030d3` | `989b95b47e9cb660b16d84d098c1606ee9c8d2d16e51dbc249378183e56423bb` | 6 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL232 | component / directory | candidate | — | `5a22b4841c23c529de1fc44293a2b06b9a2979565212a800d8561195be426acc` | `f4ca472b06ac9f8cfed2cc64f07642ec84d9e3f199baa558348650c8f2df3f01` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核

### HL2-B11 综合披露记录目录

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL234 | component / directory | candidate | — | `42a2b1e9c328604bc8edaa05f6cef01f5eba9fda1a925ad3efe1e4a80f5c93cd` | `a9059cc0a0f81aff658b0e9be58bb93a9f20a4e5416fe35c201d9ab23699870d` | 3 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL235 | component / directory | candidate | — | `96268c0a6948f7d04adfb860ab8edf890488bef578e8b3e57769cd78eca855fd` | `25b68f16a2b595ba7d480355e8051e3afdab171673f713db5900e8499106ce0d` | 2 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL241 | component / directory | candidate | — | `e1257771e8132867334ea50bd1bd6aa4e9fbdabe6c32b7a897bc9c6b24a2863b` | `750aa340b58134b8745473c1b3f54970a906f47d73e71617d2019135481aa74f` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL242 | component / directory | candidate | — | `01e0fe904792beb3232f49b07b0f7a50aef846f01bd5dcf8b9ca78e4305e37c9` | `f082ed5416e190c708c69d9968b7af3a52c860256598e788168a74c47d50ee6b` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL243 | component / directory | candidate | — | `190ca78bbe8a190da371fa082df03cb70f220f6988ecc5d23c7ea8d092a44924` | `e7eed543cc7bcd713716647b7e3b85cb94ac49af5b8c901f1b945c1c5f69bfa0` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL244 | component / directory | candidate | — | `ae46b6f31ff3c66789a8d942d749d798f0218d1e5a3623c9fe9f7b1ab7cc25cc` | `7a7e28b5e03db8a262f5e0ac37bc9c2e2a05f740d5a72d402b95f55f005f808c` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL245 | component / directory | candidate | — | `89f0860e5e354454b810f97bc35313dfa88393d1199ccc8658c6b2c9031412d4` | `7e3dc44ab50ba1cac45669273c1dfe44389cf14e3af1c49e1886f8a65674457b` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL246 | component / directory | candidate | — | `b081d58dec9585217995b490f03dee276542b911822dd67b8c7803409390c3af` | `71cded53e5dfe632014f8abb11004299b83b8f9feb16fe15b30734ae2f8f2209` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL247 | component / directory | candidate | — | `b1c8d8cbd0f08eaf0e8b7ac5acc36715b8038358c68aab25784bc004b537c7ff` | `e4aa8f556e3af56b38ed7b6ad8257c7bd7946e909cd8815563ecfc50c1350cb3` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核

### HL2-B12 综合披露记录目录

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL248 | component / directory | candidate | — | `d87bfcd78842147fc8d3810d0409696e4004244046c03b973564c68d7b0189f6` | `ae30cb41ccc790b3a39ded210544d9325fbe4a3562f0a539979cd0222ea9cf29` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL249 | component / directory | candidate | — | `02c0ea4af4afca9aee8133d38bcef109fc1300ff91693ebec95c1257fe749164` | `3bba435eca492bc6a599706e5d37cbe46ee0d450ace513b6ed59828687a5290b` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL250 | component / directory | candidate | — | `d39f49483b97b2c341923de4d0805a070abf12b04461a4ca312c89517ae660ae` | `6ee25d0addf1ffb0827ac4a59cee2d091a1f94ced82748b6033d2eaaa0749cdd` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL251 | component / directory | candidate | — | `5213c7750883d279e2c90569612f4637d43d1a33f2f9eddf94a2be03d3e272d0` | `887cae7e2a5d983b3db050337eaa74ff5b0c22c5ec394a1e20a77bc12dc1458f` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL252 | component / directory | candidate | — | `c0ea81082462dc24fcbbbc0bd14a2a8b291ac0e8c42fe93f4504daafe0e4beeb` | `cf6e318194c261274e30b863a9a6ae61ab86c94b98cfada14e6bce6bfe498aed` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL253 | component / directory | candidate | — | `b375fb0d18efded6abf7f566f349c8175a2b663a8c9f4b2cdcf095e75f9e34d3` | `9404741b8362c2f4dfb4874ff17781a3967c3aa29107434e942643967774f525` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL254 | component / directory | candidate | — | `1e68be1026465c5227079d1f5e308c81a3fb506a09d1031409be2233f0387420` | `3aa1957d77a2d8dbfca45be109463a6fb8b726b150a5056d3151c3d2fed378eb` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL255 | component / directory | candidate | — | `744442a9dd4b0db52108d382fff8c6f879bd8143709357b2032a3b935f030a58` | `22692374af45d88711f308065228391e8a42b9945034fd2f18222848b6b7ce12` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL256 | component / directory | candidate | — | `281682d4d811c602304bc7b0e25cb35f59f681321e403ca7edd73893a7dab695` | `d1639dfd4692445b8a3bc73a32b4cd5e4d1f68fb9f7bb4848eaa3d68d11c7cdd` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核

### HL2-B13 综合披露记录目录

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL257 | component / directory | candidate | — | `74238b60d49a5decefd4e5ff637f34212b80afe3db7c8ec85a59e972a5a3cb07` | `21dffe6409efd3871e33ff67ab9a4d2f4322b4bcc045c27c3205186a0d3666d6` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL258 | component / directory | candidate | — | `dc544c13b2d5bc40e7aac16bfffa533a2db52e8bb761f55811454aea09673b13` | `ce21c19909cedf2d67f594fe45ae8803a0fb990574e2c87b84ae7a98da036a94` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL259 | component / directory | candidate | — | `94b9848c883322e515f5c7ac4448f039531972a4372ab3d5442d8eedbb24d243` | `3b94d8c4838ac6f816b8b7d8969307c080e343a12becccdb43eb18ca220b83b3` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL260 | component / directory | candidate | — | `f588291bde7702ac95d231916bb582ca9a06ba51708a596a487021322737a8d7` | `f1ae001eb45a6b10bb28b10321c8665c36133622dffef9b6b9151185db2af0c1` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL261 | component / directory | candidate | — | `cf38d6d36656dd722eb33ceb7ea53151a53c95eec96fff11d14ee348396057cc` | `589ec08c7d47029e3aa8278898a9012372e7147ded0e66bf1008a1a16e468724` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL262 | component / directory | candidate | — | `d5dccbbc14738da866e670332ab9d8e52ce2f661e28004432c10f21400208c96` | `8a8488e6132e4a99f6acdb7d29c6ec11aa9bf802979f316dcca13a51b35db1d7` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL263 | component / directory | candidate | — | `3169c8540783b6de99d1c8d7f41ad3da5e46fcd27f84de3c757ee37687f4dbc0` | `b4f1d3c5e9ab7be22fe5475c70aa12507847a35116d27039008fe05f1159dff3` | 1 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL282 | component / directory | candidate | — | `2f76df13a7a4abfd860374607b88f79a2f012050ae3bc8f0c8a4c7210065d84e` | `71223ca4d85eab48b569c703d8a73b6458cbfbdb84d51fa76f0c6217e15322e1` | 1 行、1 张原图，原图和源行数已核，列表范围和分页待核
HL285 | component / directory | candidate | — | `b0b1aa879d62c95009791b72f8d922ea530db4827d649e15613437b24ef5f7ae` | `78d636eb3941bbc1058c679d2a80a6ca33225c00239ad424269c137103bdbb45` | 1 行、1 张原图，原图和源行数已核，列表范围和分页待核

### HL2-B14 综合披露记录目录

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL080 | component / directory | candidate | — | `c7d12fdf24404deae9f4e1af03c946aafbdd7ae71816e82dfb3206ae9b63b4c4` | `ee5dac0462cedbe6b50c5fd43f82d73e53be6654e996c47dd6174a7ff902d290` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL081 | component / directory | candidate | — | `1a80e3770c117e5bdbe68072f15135f529078b457122bf25e53f92fd0daa579c` | `1e7f74edc7c8365dee37d9ed80ab4728f3fc2ed1f56a5171f46abc9172e57ee4` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL088 | component / directory | candidate | — | `ac71e5081efabf2a10fc3ac08fb466f913a4935747d6dc1980c803e7baf1dde8` | `bd7f150c4a15f4af5746f9a39246136a2bf333527fff883b0d3b02c93e553a44` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL102 | component / directory | candidate | — | `e0c3005b5bf87256cf9e922d0eebfc09467a92f296b79fa5e858d5ede7148d38` | `c81ecb88fc28c5b660ddf16916a49306f065e74156fea00026e0b259d2914faf` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL153 | component / directory | candidate | — | `a61614cdf519cd87cebd43ec45f6dca986707f2af1c73de858e31678a4caf7cd` | `fe9bd45617d3a94828dcf1c11f5621365e73bd68c9b03b41b4bbf5e108bd8b84` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL181 | component / directory | candidate | — | `490936a390eb805c1e24f8ccb9bf3689412f4e0d3c23e72c12457b1a07e4f140` | `1ceb427a519d28babb5f7cf0ec1abce8e76c144039f02a9c2f5892b38e83d43c` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL185 | component / directory | candidate | — | `6b74fde6cb33f3e63c8b72365e0bdddc46752274c07b322043f07be778f1e7fc` | `9ec63694c54461ecab60b076aec7a9aa5b20d511f607edf7875943df9b0550df` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL212 | component / directory | candidate | — | `161d9dcf0edeb04f081028377877f27604b6934f181dc7c49c605dac1d967970` | `5f79b126a6ab889918f904a8ea3d10c4f06659a3c8d5667ccbff99115fd35ed8` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL213 | component / directory | candidate | — | `e9b9da5147c440917fabea737903631bad54c2ed0e39816dada6ac4a6eb6b228` | `fa5e548c66852a8568637a170c15cdbcf5d8d2b85c6f2ce11b4c45712e54b7f4` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核

### HL2-B15 综合披露记录目录

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL214 | component / directory | candidate | — | `856136d42a7088a769abacca2e0941a2830be4fb165fb1f4d88734e1fcc6a5ea` | `6ca6e6ee919a0093527c4de827c5ea862dd50c424264a660c6f78a659b18070e` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL215 | component / directory | candidate | — | `acaaeacdae64f7aed5741140cb3dee3c0a362885fafb060d1196f6103992f4e8` | `08a5317e028b6a21c2d90c0192d1f0241f05f0600753ca274e6b461149624e93` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL216 | component / directory | candidate | — | `d1a4beba1c2562a621ae21ba22e037e0245a2305a42af6792af483db6ae0d837` | `1b093be563a6dd94e319acec0fda9abfe94d97f381205823637862b0525a2b97` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL217 | component / directory | candidate | — | `2f47ff950c8f3ae3adb4e852acfa082d374a4a61b5f44cdfed6db6fc512c9e56` | `9f201aeb95c87b6816652b939fd6d23dc1ab21b5292587e64794f64ea521c43f` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL218 | component / directory | candidate | — | `419f3e68ce054082f63e873679e19ef56d00165a8cd01f78549f26d57e5432bd` | `15a7fd7286d29a6c8430a7c60031bf726ee5803c2e0464a122f9c397f7615a38` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL219 | component / directory | candidate | — | `7b4855b0ca5f2ca4eed3755c1920b31245ae331bad1844ceb3fa1e7b0d18b8d6` | `d3ad06bcbbae774ad89c090ad5ef0ceb80acbf5913f363db98ac0fd23c45ca7d` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL223 | component / directory | candidate | — | `9326f1e336e26b14474a6289025e7c490e8e888f7c42c2ed3340ba9ca2b33e52` | `26890e527329d3d29bd7359d3c206856dc56f7480148cb740117e552c13532af` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL224 | component / directory | candidate | — | `cd27e72a22b8488aa23afb918e325eb394ed63a12d8e7eb6fd1e125224bb7bcb` | `1b6c448ea84ab279405fa9fadd0a1198bd74b181ba282231a8176ed855528e82` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL225 | component / directory | candidate | — | `a8c188646c74af4c2344e4a19d06fb76de5ab6d5e1ed506fea87c054ff1370f4` | `7b60de0f89a99d5c227993045e53c3fff72c953b7ab2d8ba7e49c8d517d2086e` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核

### HL2-B16 综合披露记录目录

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL236 | component / directory | candidate | — | `88a7b5f216a7dc3d905e9f6a43dc9cbfa52c3cb2f45f59d65c30396cf75aed68` | `5fad9307e3ff2ccd00d24f0f5d5fa0c59a820857bffe924052ef7c48849ca24d` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL237 | component / directory | candidate | — | `4584024a6576166143ee18bee0b7951d4f3477a5649a8af824b8527514e21ac9` | `4a6ef8635147fdfabbc8abeff7af0bd5e6351d07596279d398af11297364af6c` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL238 | component / directory | candidate | — | `b14aa42b512d6d132476cd87a9eafa0b9054c407cb0c380fc66069a353901795` | `163c6e2924aa87b37289d3eb48339fc8a317110db8d6606d96ff8b5877183872` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL239 | component / directory | candidate | — | `2b102ec578e9cc241240c77a1e1d74f10aeb6d1f1d409dc0cb318ab11fe47c77` | `878d4da1adacbe362550c734f2c830e2461911240085102fffb23ef58d786078` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL240 | component / directory | candidate | — | `2d503e88bd428d883fdd7f20329c975dc9060e522c1ed8c0a6bf4601d90136d8` | `bd655a87b56a9990512b4d9f904cc3fc7aa05ddd47180f83afc4662012c672d5` | 20 行、2 张原图，原图和源行数已核，列表范围和分页待核
HL096 | component / directory | candidate | — | `709d127065d1f649cbbd05d9cd5defcfb3f2db96970953e1a2be30940aa3c701` | `3d276b8e28855027f6472acb7dfabb5a58905a265e076d8efe9b578200bcd728` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核
HL098 | component / directory | candidate | — | `5ecdaa252c2aaa7ba4b2a249714893fbe076314f17b0bab682a072bad02fb202` | `2921feeaac9de2eb8e061b51a9ffadeff8df14afcbebe0bb2de3700dc70f8a84` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核
HL174 | component / directory | candidate | — | `5ecdaa252c2aaa7ba4b2a249714893fbe076314f17b0bab682a072bad02fb202` | `3a89ebc4a11078773cb95ba10277edbd7ea0d2413d980457d53f8a89035f5fce` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核
HL175 | component / directory | candidate | — | `5ecdaa252c2aaa7ba4b2a249714893fbe076314f17b0bab682a072bad02fb202` | `28bdf3e71dcda75ef570db90e504f5770669edbeb57828ac4e210785c06fabd5` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核

### HL2-B17 综合披露记录目录

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL176 | component / directory | candidate | — | `5ecdaa252c2aaa7ba4b2a249714893fbe076314f17b0bab682a072bad02fb202` | `f9a9edde19e904677a00799e44e4cffb237fe935d548fa5c6526c36c2b31430d` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核
HL177 | component / directory | candidate | — | `5ecdaa252c2aaa7ba4b2a249714893fbe076314f17b0bab682a072bad02fb202` | `22f18ce4dfeedb34f5a8b4b4e979f94aee79b47546a3d1478efb3ed4796f54aa` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核
HL178 | component / directory | candidate | — | `709d127065d1f649cbbd05d9cd5defcfb3f2db96970953e1a2be30940aa3c701` | `bbb6e4f44866445d8a20ea573906e961a68daa947ad3cc9c244f10c53bfb08ae` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核
HL180 | component / directory | candidate | — | `5ecdaa252c2aaa7ba4b2a249714893fbe076314f17b0bab682a072bad02fb202` | `4728e4891a71f9e0b6112a0ab828de8461a09462c1c9f270758d15a7cbf4aae2` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核
HL182 | component / directory | candidate | — | `5ecdaa252c2aaa7ba4b2a249714893fbe076314f17b0bab682a072bad02fb202` | `71aabb8abfd387a5ca17b7e4588e3739671029e7239c0a98b16c0eb98ae4aafb` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核
HL183 | component / directory | candidate | — | `5ecdaa252c2aaa7ba4b2a249714893fbe076314f17b0bab682a072bad02fb202` | `d3496655d0800bffd2fa5e24eeb5a7b4ff66e0a743163e5f8d622f2912331d76` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核
HL184 | component / directory | candidate | — | `5ecdaa252c2aaa7ba4b2a249714893fbe076314f17b0bab682a072bad02fb202` | `4b4de57a3feb440cae33e4984c77c21eba70e0c2bf2a6eb132d99b872d8c7b8c` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核
HL231 | component / directory | candidate | — | `709d127065d1f649cbbd05d9cd5defcfb3f2db96970953e1a2be30940aa3c701` | `4b11a1afd00699a62bf68cd8a7e7d772c299c0bb29705f75a40d00074c8861ab` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核
HL233 | component / directory | candidate | — | `709d127065d1f649cbbd05d9cd5defcfb3f2db96970953e1a2be30940aa3c701` | `efdd8697a162d65f8082f64bbd85c4ccca80185e249dabc8339ab91e9de86eb1` | 0 行、2 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核
HL283 | component / directory | candidate | — | `709d127065d1f649cbbd05d9cd5defcfb3f2db96970953e1a2be30940aa3c701` | `9d508820f73cece105c08bd49aadda38709b48612c09930ef83529d1d8cd489f` | 0 行、1 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核

### HL2-B18 门户快照、公告、共享目录和名册

指标 | 传输 / 解析 | 状态 | alias_of | 原件 SHA256 | 截图 SHA256 | 回放结论及缺口
---|---|---|---|---|---|---
HL023 | component / flat | candidate | — | `312b1d0ba8cb6e97b69fbab0e57ce2094c76fe6b510c4f287506b9e697f0cc15` | `83320636ea9e151780fdf2ae10708bba5ff3665a7db716ad2dd1c31f1752f191` | 20 行、2 张原图，原生表逐行一致
HL073 | component / directory | candidate | — | `49ccd307c2bc2f51331897c76ec909ad4360e66726f6373a8547e59fe311fa00` | `9d6e92d3899643697c1adb337315090cc141aea1ed845168b81d6d11ba2e73d2` | 0 行、1 张原图，原图和源行数已核，当次为空，缺同接口非空字段，列表范围和分页待核
HL079 | component / directory | candidate | — | `ab0125a73d08087182347e8d4a5167f541488302ad0a2187687a95f4f2405187` | `5cc6236ed85e241fcf59b7e4879bab082c460a624cf7055a9e61461a074da0b7` | 10 行、2 张原图，原生表内容差异待核，列表范围和分页待核，HL349 已排除
HL284 | component / directory | candidate | — | `3ae4c83c436c1dd6e43ddfeef65a6ee52299734ea1c4b08786867b0921f97f96` | `42bf93577b5d683ed0cb12b3bbad2af39aab2f5b222058a15cd6be314438e73e` | 1 行、1 张原图，原图和源行数已核，列表范围和分页待核
HL287 | component / directory | candidate | — | `2bb9384428190efed5ca22bdc224528ce1fc5384c6f586706857407b09039f5f` | `9803be4d6d3b4083152a9994c82f42f912cb8f521dce8d61216b0ba1aa858708` | 0 行、1 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核
HL288 | component / directory | candidate | — | `95ca4b4aaff491506fa5c0079e5849c7c2f2322d3d491c07e9096bb6b5cfb17e` | `8f7075b51dc828680037857755355eddab6b78441f78af43d3e2da9a4536165c` | 20 行、1 张原图，原生表内容差异待核，列表范围和分页待核
HL289 | component / directory | candidate | — | `3fc904877eeb51589a2683cf31bedbc2750de868360f24f812344d4b6d21aa0b` | `3959e72fbf9391f71f9decde1f5a519f7121c6b22e26b76902231ef95d632979` | 20 行、1 张原图，原生表内容差异待核，列表范围和分页待核
HL290 | component / directory | candidate | — | `2bb9384428190efed5ca22bdc224528ce1fc5384c6f586706857407b09039f5f` | `4677bdc62c6a9a02f8dd56dce23d432aa1270cc4a7d8f9b23a3d434e30ebd42b` | 0 行、1 张原图，原生表逐行一致，当次为空，缺同接口非空字段，列表范围和分页待核

旧首页的三处原生表差异分别属于 HL079、HL288、HL289。HL288 和 HL289 另复核了已登记的较大页长原件和两张原图，分别回放 35 行和 804 行，当前条件已覆盖源端总数。规格的附加历史保留新旧两组证据。HL079 的独立范围和末页继续待核。

HL065 和 HL066 的已见条件在 2026 年 1 至 11 月共 22 份查询原件全部复核，8 次有数据，14 次当次为空。逐行核对了源端年月，保留 HL065 缺少的日列及重复行。全套月报及名册补充回执 SHA256 `3850207e616f2dad2a163b17f623d82635ceb700ff94215d1b6bbfea6aed2fa4`。


## HL-2b 规格绑定与离线核对

`candidate` 保留至正式抽样。门户报表通过权限菜单及已出现的 iframe 路由定位，综合披露通过原生目录选择及组件身份定位。已核对的原件和截图 SHA 随每份规格登记。历史业务台账 1,854 次，本轮业务请求 0。2026-11-23 23:25 起等用户明确通知站点恢复，当前只用留存证据。

日表和月表的参数名来自绑定查询的请求结构，候选格式来自日期控件。线上请求体格式和标签来源待线上确认。日表和月表的留存原件均为不分页的数组。 84 项目录保留附件引用的字段契约，附件下载仍需核对原生点击与原件，暂不配置下载入口。综合披露继续沿用留存证据中的页大小，HL288、HL289 分别采用已验证的 50 和 1,000。页码与页大小视图、响应可能有差异，具体见规格。

指标 | 菜单路径 | 接口 | 日期字段和候选格式 | 页大小
---|---|---|---|---
| HL002 | 省内现货披露 → 电力电量供需平衡预测（日） | `/px-dif-settlement-infpubquery/pdbljReportController/dbljReportSql003` | mdate / YYYY-MM-DD（待线上确认） | 不分页 |
| HL004 | 省内现货披露 → 发电总出力预测 | `/px-dif-settlement-infpubquery/pdbljReportController/dbljReportSql005` | mdate / YYYY-MM-DD（待线上确认） | 不分页 |
| HL014 | 省内现货披露 → 省间联络线输电曲线预测日内 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport015` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL020 | 省内现货披露 → 分省可再生能源发电能力预测 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport021` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL021 | 省内现货披露 → 省系统负荷预测 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport022` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL024 | 省内现货披露 → 日前节点电能量价格 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport025` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL025 | 省内现货披露 → 日前节点阻塞分量价格 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport026` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL031 | 省内现货披露 → 系统负荷预测（日） | `/px-dif-settlement-infpubquery/pdbljReportController/dbljReportSql001` | mdate / YYYY-MM-DD（待线上确认） | 不分页 |
| HL040 | 省内现货披露 → 调度计划处_非市场机组总出力预测 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport040` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL041 | 省内现货披露 → 调度计划处_省间联络线输电曲线预测 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport041` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL042 | 省内现货披露 → 调度计划处_新能源总出力预测 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport042` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL044 | 省内现货披露 → 调度计划处_非市场机组总出力 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport044` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL045 | 省内现货披露 → 调度计划处_水电总出力 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport045` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL046 | 省内现货披露 → 调度计划处_各类辅助服务需求总量 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport046` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL047 | 省内现货披露 → 调度计划处_实际负荷 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport047` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL048 | 省内现货披露 → 调度计划处_省间联络线输电情况 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport048` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL049 | 省内现货披露 → 调度计划处_新能源总出力 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport049` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL050 | 省内现货披露 → 调度计划处_系统备用信息 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport050` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL051 | 省内现货披露 → 调度计划处_重要通道实际输电情况 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport051` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL052 | 省内现货披露 → 调度计划处_重要线路与变压器平均潮流 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport052` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL062 | 省内现货披露 → 日前出清母线节点电价 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport062` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL063 | 省内现货披露 → 实时出清母线节点电价 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport063` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL019 | 省内现货披露 → 输变电设备检修计划 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport020` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL029 | 省内现货披露 → 调度计划处_具备参与辅助服务市场的机组台数及容量 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport030` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL032 | 省内现货披露 → 调度计划处_必开必停机组名单及总容量 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport032` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL033 | 省内现货披露 → 调度计划处_发输变电设备检修计划 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport033` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL034 | 省内现货披露 → 调度计划处_开停机不满最小约束时间机组名单 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport034` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL053 | 省内现货披露 → 现货处_发电侧平均报价 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport053` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL060 | 省内现货披露 → 现货处_现货市场各类电源台数 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport060` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL061 | 省内现货披露 → 调频市场各类电源容量及台数 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport061` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL022 | 省内现货披露 → 日内通道可用容量 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport023` | date、mdate / YYYY-MM-DD（待线上确认） | 不分页 |
| HL030 | 省内现货披露 → 日前通道可用容量 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport031` | date、mdate / YYYY-MM-DD（待线上确认） | 不分页 |
| HL054 | 省内现货披露 → 现货处_节点分配因子 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport054` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL055 | 省内现货披露 → 现货处_日前出清断面约束阻塞情况 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport055` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL056 | 省内现货披露 → 现货处_实时出清断面约束阻塞情况 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport056` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL057 | 省内现货披露 → 现货处_调频辅助服务各时段出清详情 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport057` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL058 | 省内现货披露 → 现货处_调频辅助服务申报总电量及平均价格 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport058` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL059 | 省内现货披露 → 现货处_调频辅助服务需求总量 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport059` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL015 | 省内现货披露 → 并网发电厂执行情况 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport016` | date / YYYY-MM（待线上确认） | 不分页 |
| HL017 | 省内现货披露 → 容量电价管理平台月前申报出力 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport018` | date / YYYY-MM（待线上确认） | 不分页 |
| HL018 | 省内现货披露 → 容量电价管理平台月考核结果 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport019` | date / YYYY-MM（待线上确认） | 不分页 |
| HL065 | 省内现货披露 → 容量电价管理平台月前申报出力-地调 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport065` | date / YYYY-MM（待线上确认） | 不分页 |
| HL066 | 省内现货披露 → 容量电价管理平台月考核结果-地调 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport066` | date / YYYY-MM（待线上确认） | 不分页 |
| HL005 | 省内现货披露 → 日前出清电量详情 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport006` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL006 | 省内现货披露 → 日前平均出清电价 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport007` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL007 | 省内现货披露 → 实时出清电量详情 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport008` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL008 | 省内现货披露 → 实时发电计划全天 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport009` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL009 | 省内现货披露 → 实时平均出清电价 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport010` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL010 | 省内现货披露 → 旋备申报信息 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport011` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL012 | 省内现货披露 → 旋备出清信息 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport013` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL013 | 省内现货披露 → 调峰出清信息 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport014` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL016 | 省内现货披露 → 人工干预日志 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport017` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL037 | 省内现货披露 → 调度计划处_机组状态 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport037` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL064 | 省内现货披露 → 机组综合调频性能排序 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport064` | date / YYYY-MM-DD（待线上确认） | 不分页 |
| HL082 | 综合披露 → 政策规则 → 政府定价信息 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL083 | 综合披露 → 政策规则 → 交易收费标准 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL084 | 综合披露 → 标准规范 → 负荷预测方法和流程 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL085 | 综合披露 → 标准规范 → 辅助服务需求计算方法 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL087 | 综合披露 → 标准规范 → 电网安全校核规范 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL089 | 综合披露 → 标准规范 → 争议解决流程 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL090 | 综合披露 → 标准规范 → 电力市场服务指南 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL091 | 综合披露 → 标准规范 → 数据通讯格式规范 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL179 | 综合披露 → 市场运营 → 中长期交易组织及出清 → 通知 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL220 | 综合披露 → 市场运营 → 结算信息 → 需求响应执行情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL221 | 综合披露 → 市场运营 → 结算信息 → 再调度费用及明细 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL222 | 综合披露 → 市场运营 → 电力市场运行情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL226 | 综合披露 → 市场运营 → 合规运作 → 市场经营主体电力交易信用信息 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL227 | 综合披露 → 市场运营 → 合规运作 → 售电公司违约情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL228 | 综合披露 → 市场运营 → 合规运作 → 违规行为通报及市场干预情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL229 | 综合披露 → 市场运营 → 市场干预 → 市场暂停、中止、重新启动情况（交易） | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL230 | 综合披露 → 市场运营 → 市场干预 → 市场暂停、中止、重新启动情况（调度） | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL232 | 综合披露 → 市场运营 → 市场干预 → 市场干预情况原始日志（调度） | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL234 | 综合披露 → 市场运营 → 其他信息 → 市场结构情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL235 | 综合披露 → 市场运营 → 其他信息 → 现货市场第三方校验报告 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL241 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 必开必停机组名单及总容量 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL242 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 发输变电设备检修计划 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL243 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 开停机不满最小约束时间机组名单 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL244 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 价格限值 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL245 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 节点分配因子 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL246 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 系统负荷预测 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL247 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 电力电量供需平衡预测 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL248 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 省间联络线输电曲线预测 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL249 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 发电总出力预测 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL250 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 非市场机组总出力预测 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL251 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 新能源总出力预测 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL252 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 水电含抽蓄总出力预测 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL253 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 机组状态 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL254 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 发电总出力 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL255 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 非市场机组总出力 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL256 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 新能源总出力 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL257 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 水电含抽蓄总出力 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL258 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 实际负荷 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL259 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 系统备用信息 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL260 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 重要通道实际输电情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL261 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 实际运行输电断面约束情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL262 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 省间联络线输电情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL263 | 综合披露 → 市场运营 → 现货披露 → 省内现货 → 重要线路与变压器平均潮流 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL282 | 综合披露 → 成员信息 → 交易机构信息 → 交易机构基本信息 | `/px-settlement-infpubquery/ipDisclosureApply/getDataJY` | 快照 | 20 |
| HL285 | 综合披露 → 成员信息 → 电网企业信息 → 关联信息 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL080 | 综合披露 → 政策规则 → 电力市场相关法律法规、政策文件 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL081 | 综合披露 → 政策规则 → 电力市场规则及细则 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL088 | 综合披露 → 标准规范 → 市场经营主体注册流程 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL102 | 综合披露 → 供需与约束 → 约束信息 → 发输变电设备检修计划（月） | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL153 | 综合披露 → 市场运营 → 主体注册及商业运营管理 → 退市市场经营主体名单 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL181 | 综合披露 → 市场运营 → 中长期交易组织及出清 → 月度交易计划 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL185 | 综合披露 → 市场运营 → 中长期交易组织及出清 → 售电公司履约保障凭证情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL212 | 综合披露 → 市场运营 → 结算信息 → 结算总体情况及分类构成情况（月） | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL213 | 综合披露 → 市场运营 → 结算信息 → 售电公司结算总体情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL214 | 综合披露 → 市场运营 → 结算信息 → 绿电交易结算情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL215 | 综合披露 → 市场运营 → 结算信息 → 偏差考核情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL216 | 综合披露 → 市场运营 → 结算信息 → 电力并网运行管理考核和返还明细 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL217 | 综合披露 → 市场运营 → 结算信息 → 电力辅助服务考核、补偿和分摊明细 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL218 | 综合披露 → 市场运营 → 结算信息 → 不平衡资金构成、分摊和分享情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL219 | 综合披露 → 市场运营 → 结算信息 → 市场经营主体电费违约总体情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL223 | 综合披露 → 市场运营 → 市场信息披露报告 → 市场信息披露报告（季） | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL224 | 综合披露 → 市场运营 → 市场信息披露报告 → 市场信息披露报告（月） | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL225 | 综合披露 → 市场运营 → 电网代理购电信息 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL236 | 综合披露 → 市场运营 → 其他信息 → 电力市场通知公告公开 | `/px-settlement-infpubquery/ipDisclosureApply/getDataJykstzgk` | 快照 | 20 |
| HL237 | 综合披露 → 市场运营 → 其他信息 → 电力市场通知公告公众 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL238 | 综合披露 → 市场运营 → 其他信息 → 调度通知公众 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL239 | 综合披露 → 市场运营 → 其他信息 → 调度通知公开 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL240 | 综合披露 → 市场运营 → 交易执行及结算信息 → 两个细则考核总体及各电厂考核明细 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL096 | 综合披露 → 电网概况 → 电网主要网络通道示意图 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL098 | 综合披露 → 电网概况 → 发用电情况 → 全社会以及分产业用电量信息 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL174 | 综合披露 → 市场运营 → 中长期交易组织及出清 → 月度交易公告 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL175 | 综合披露 → 市场运营 → 中长期交易组织及出清 → 年度跨区跨省电力电量交换情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL176 | 综合披露 → 市场运营 → 中长期交易组织及出清 → 发电权交易组织情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL177 | 综合披露 → 市场运营 → 中长期交易组织及出清 → 跨区跨省电力电量交换情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL178 | 综合披露 → 市场运营 → 中长期交易组织及出清 → 中长期结算曲线分时段中长期交易结算电量及结算电价 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL180 | 综合披露 → 市场运营 → 中长期交易组织及出清 → 月内交易公告 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL182 | 综合披露 → 市场运营 → 中长期交易组织及出清 → 现货出清电价电量 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL183 | 综合披露 → 市场运营 → 中长期交易组织及出清 → 交易安全校核及原因说明 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL184 | 综合披露 → 市场运营 → 中长期交易组织及出清 → 中长期交易成交总体情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL231 | 综合披露 → 市场运营 → 市场干预 → 市场干预情况原始日志（交易） | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL233 | 综合披露 → 市场运营 → 市场干预 → 争议解决结果 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL283 | 综合披露 → 成员信息 → 交易机构信息 → 交易机构经审计的收支总体情况 | `/px-settlement-infpubquery/ipDisclosureApply/getData` | 快照 | 20 |
| HL023 | 省内现货披露 → 价格限值 | `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport024` | 快照 | 不分页 |
| HL073 | 信息披露 → 临时信息 | `/px-settlement-infpubquery/ipPowergridInfoPubl/queryByTemp` | 快照 | 20 |
| HL079 | 综合披露 → 首页 | `/px-settlement-infpubquery/ipDisclosureApply/getLatest` | 快照 | 10 |
| HL284 | 综合披露 → 成员信息 → 电网企业信息 → 基本信息 | `/px-settlement-infpubquery/ipDisclosureApply/getDataJY` | 快照 | 20 |
| HL287 | 综合披露 → 成员信息 → 发电企业信息 | `/px-settlement-infpubquery/ipMembersDisclosureNew/queryMembersDisApply` | 快照 | 20 |
| HL288 | 综合披露 → 成员信息 → 售电公司信息 | `/px-settlement-infpubquery/ipMembersDisclosureNew/queryMembersDisApply` | 快照 | 50 |
| HL289 | 综合披露 → 成员信息 → 电力用户信息 | `/px-settlement-infpubquery/ipMembersDisclosureNew/queryMembersDisApply` | 快照 | 1000 |
| HL290 | 综合披露 → 成员信息 → 新型主体信息 | `/px-settlement-infpubquery/ipMembersDisclosureNew/queryMembersDisApply` | 快照 | 20 |
