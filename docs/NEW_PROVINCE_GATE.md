# 三个新省的公共命令行门禁

本文件记录黑龙江、吉林、天津的公共命令门禁。GATE-4 仅为吉林开放第 3 步前台有界抽样。黑龙江和天津处于 adapting 阶段。吉林使用各次批准的精确任务和请求预算。

GATE-1-r2 在 `e6183b8a4f7142295b1229c04924f7fd21b3ebac` 上修正只读路径、发布目录代码提交号来源及规格提交检查；当轮未实现 GATE-2。

GATE-2 在 `78e97176798dfec4df7473993498abf48984f99e` 上继续实现下述侦察工具，并修正无 `.git` 的归档目录中真实 checkout 测试应明确 skip 的问题。

- 基线分支：`merge/five-provinces`。
- 基线提交：`0494e6c402220526cafe39afb23a9b4a67452901`。
- 实现分支：`province/new-provinces-base`。
- 工作目录：`/Users/yunyu/Desktop/PMOS项目/worktree/new-provinces`。
- 基线实测：离线共 950 项，成功 887、跳过 63；fleet 共 944 项，成功 933、跳过 10、失败 1。fleet 唯一失败是 `test_chrome_cgroup.SupervisorEnvWhitelistTests.test_supervisor_script_whitelists_env_for_both_xvfb_and_chrome` 中 macOS 自动增加 `__CF_USER_TEXT_ENCODING`，在改动前已复现。

本分支不创建三个新省的 `provinces/<id>/`，不改各省适配分支、规格、fleet 或部署。各省在合入本门禁后再创建自己的 `province.json`。测试省份、捕获记录和候选规格全部在临时目录中生成。本次未访问站点、登录服务器或连接真实浏览器，离线通过不代表线上验收。

## 两道锁和拒绝顺序

`cli.py` 中的常量固定为：

```python
ADAPTING_PROVINCES = frozenset({"heilongjiang", "tianjin"})
SAMPLING_PROVINCES = frozenset({"jilin"})
```

CLI 先根据固定名单确定省份阶段，再核对该省 `province.json` 的 `release.mode`。两个阶段分别要求 `adapting` 和 `sampling`。`PMOS_DATA` 只选择实例位置。

| 静态名单包含省 ID | 配置声明对应阶段 | 结果 |
| --- | --- | --- |
| 是 | 是 | 进入新省命令白名单；只读命令直接分派，其余本阶段命令先审批检查、记账再分派 |
| 是 | 否，包括字段缺失、大小写不同或配置不可读 | 拒绝，`adapting_release_mode_required` 或 `sampling_release_mode_required` |
| 否 | 是 | 拒绝，`adapting_province_not_allowed` 或 `sampling_province_not_allowed` |
| 否 | 否 | 保持旧发行版代码路径及其白名单 |

门禁在参数解析完成之后、旧省分派和原发行版白名单之前执行。参数本身不合法时，argparse 仍先拒绝。新省配置不存在时通常不会注册省份解析器；即使在测试中强行注册，也无法通过第二道锁。

## 当前允许的命令

| 命令 | `--approval` | 行为 |
| --- | --- | --- |
| `check` | 不需要 | 本地校验省配置和数据集规格 |
| `datasets` | 不需要 | 读取规格，可带原有的 `--status`、`--scopes` |
| `status`、`status --mail` | 不需要 | 读取本地实例摘要；`--mail` 只输出 JSON，不发邮件 |
| `health` | 不需要 | 沿用 fleet 所需的只读健康摘要和 `--unit-state` |
| `capture --approval "<用户原话>"` | 必须非空、不能全为空白 | 只附加已有浏览器页面，录下页面自己发出的请求 |
| `candidate` | 不需要 | adapting 阶段离线从已有 capture 生成候选规格 |
| `menu-tree --approval "<用户原话>"` | 必须非空 | 从已加载菜单/路由/组件读取树，ObserveGate 拒绝所有业务发送 |
| `menu-observe --menus <ID或路由列表> --max-business-requests <N> --approval "<用户原话>"` | 必须非空 | 有预算地逐菜单观察并保存截图、控件和请求结构 |
| `sample-session` | 必须非空 | 仅吉林 sampling 阶段，前台执行明确的任务清单和业务请求预算 |

`check`、`datasets`、`status`、`status --mail`、`health` 五种只读调用在两道锁检查后直接调用原处理器。门禁不为它们创建实例目录、不写 `operations.jsonl`、不调用 Git 或取得代码提交号；原处理器行为与旧省相同。实例缺失时，health 仍输出 `instance_exists: false`，供 fleet 判断 `instance_missing`。没有 `.git` 和 `RELEASE.json` 的源码副本也能执行这些只读命令。

`capture`、`candidate`、`menu-tree`、`menu-observe` 和 `sample-session` 都先持久化操作意图，再执行动作。抽样与三个侦察命令共用实例文件锁和阻断检查。离线 candidate 单独执行。

新省其余已注册命令统一拒绝，错误为 `adapting_command_disabled:<命令>` 或 `sampling_command_disabled:<命令>`。包括 `run`、`start`、`stop`、`pause`、`resume`、`stop-all`、`sample`、`enable`、`accept`、`try-report`、`collect-one`、全部 `probe-*`、`read-dictionary`、`ack`、`release-*`、`reopen-*`、`review-*`、预算变更、cutover、`backfill`、`extend-scope`、`prioritize`、`import-legacy-manifest` 等。

顶层 `new-province` 对所有省仍走原发行版拒绝；不因为静态常量或配置而获得权限。menu-tree/menu-observe 只存在于三个新省解析器；五省和 testland 在 argparse 层直接拒绝。

### capture 的被动边界

原来的 `_browser()` 会根据配置创建或准备工作页、重置框架，不能作为新省被动采录的初始化入口。新省 `_capture()` 使用单独的 `_capture_observer()`：

1. 在操作日志持久化后，启动 Playwright 驱动并连接已运行浏览器的本地 CDP。
2. 只用现有 `select_page()` 选择唯一的同源页面，可按 `page_url_contains` 缩小范围。没有页面或存在歧义即退出，不新建页面。
3. 挂接现有 `Recorder` 的响应监听；不使用 `work_page`、不点击菜单、不导航、不刷新、不重置框架，也不创建 worker、保活或自动重试。
4. 按指定时长或人工中断结束，仅停止驱动连接，保留浏览器。初始化失败同样断开驱动。

该采录只观察人工操作和页面本身的活动。有预算的自动菜单观察由下文 menu-observe 执行。`--approval` 必须是该次 capture 的真实用户原话；选项本身不能证明原话真实，也不构成采录以外动作的授权。不得将含真实凭据、企业名称、人员、机组标识或原始数据的捕获文件提交 Git。

## 审批与操作日志

三个新省的 capture、menu-tree、menu-observe 和吉林的 sample-session 都要求 `--approval`。缺选项时由 argparse 拒绝，只有空白的原话以 `approval_required` 拒绝。操作日志逐字保存通过校验的原话。

`candidate` 不需要审批，其操作日志的 `approval` 为 JSON `null`。五种只读调用不写操作日志。

只读调用的顺序为：两道锁通过 → 命令在只读允许集合内 → `Province.load()` 校验 → 原处理器。

五种需记账命令先核对阶段和命令许可，再校验原话及省配置，取得代码提交号并持久化操作日志。`sample-session` 还会先核对任务清单、实例锁和阻断，再在锁内持久化操作日志并启动抽样。

日志位于 `<该省实例目录>/operations.jsonl`，实例目录沿用 `Province.instance()`。每次记账追加一行 JSON，字段如下。

- `at`：带 `Z` 的 UTC 时间；
- `province`、`command`：目标省和命令；
- `arguments`：只投影该允许命令的已审查参数；
- `approval`：侦察或抽样的用户原话，candidate 为 `null`；
- `code_sha`：Git HEAD 或发布元数据中取得的完整提交 SHA；
- `code_sha_source`：`"git"` 或 `"release"`。

操作日志投影 capture 的 minutes，candidate 的 index/id/name/period/start/date_field/transport/file，menu-observe 的 menus/max_business_requests，以及 sample-session 的 tasks_sha256/account_alias/max_business_requests。抽样以摘要关联私有任务清单。menu-tree 无额外目标参数。

提交号按以下顺序取得：

1. 以 `git -C <REPO> rev-parse --is-inside-work-tree` 检查是否处于 Git 工作区；处于工作区时，用 `git -C <REPO> rev-parse HEAD`，来源记为 `git`，即使同时存在 RELEASE.json 也优先使用 Git。
2. 不在 Git 工作区，或者部署环境没有 Git 可执行程序时，读取 `REPO / "RELEASE.json"` 的 `commit`，来源记为 `release`。发布包是 fleet 对 `pmos/` 做 git archive 后，在根上加入 RELEASE.json 和 SHA256SUMS；REPO 正好是此根目录。
3. RELEASE.json 顶层须为对象、commit 须为字符串。两种来源的提交号都使用 `fleet/fleet/release_package.py` 的同一正则 `r"[0-9a-f]{40}(?:[0-9a-f]{24})?"` 全匹配，即 40 或 64 位小写十六进制。已经确认在 Git 工作区时，HEAD 获取失败或不合法会拒绝；仓库探测超时等不能判明结果的错误也拒绝。
4. 两种来源都不可用、元数据缺失或格式错误，则拒绝，不执行动作、不先建实例目录。

用追加模式打开操作日志，写入完整 JSON 后依次 `flush()`、`os.fsync()` 和关闭文件，再执行命令。无法确认提交号或持久化日志时返回 `adapting_operation_log_failed`。

## 规格进入 Git 前的检查

`candidate` 会把捕获请求的 body/query 转成候选规格。现有凭据脱敏不会自动识别真实的机组名、企业名或主体 ID，生成成功后必须再检查规格，才能提交到会同步至 GitHub 公开镜像的仓库。

- 提交前逐项确认 `request.body` 和 `request.query` 中没有真实主体名称、机组名称、企业名称或 ID；同时检查 scopes、名称、source 和其他引用字段，不能把真实值换个字段留在 Git 中。
- 按“选项”构成的维度应放入 `scopes`，提交版本使用脱敏标识。真实选项值及其映射可只放在省实例数据目录中，不能把真实 ID 直接写进将要提交的 scopes。
- 无法安全脱敏的候选规格或主体映射只在数据目录保存；各省分支验收时要逐项核对此条。捕获文件和真实原文也不进入 Git。

## 五省原路径与基线差异说明

安徽、冀北、辽宁、陕西、山西保持原解析器和原发行版白名单。`cli.py` 中从 `elif args.target == "new-province" or ...` 到 `offline_release_live_actions_disabled` 的完整代码块逐字保留。五省使用原有配置时不进入新省分派；若有人给静态名单以外的省擅自写 `release.mode: adapting`，只满足第二道锁，公共门禁拒绝。

白名单证据明确使用下面实际执行的命令。切片从首行的 8 个前导空格开始，排除下一条 `elif args.target == "provinces":` 的整行，保留原有换行；直接对 Git blob 的原始 bytes 计算，不 strip、不做文本换行转换。上轮只给哈希而未附命令的证据，以这里的命令、字节长度和输出为准。

```sh
cd /Users/yunyu/Desktop/PMOS项目/worktree/new-provinces
python3 -B - <<'PY'
import hashlib
import subprocess
revisions = ('0494e6c402220526cafe39afb23a9b4a67452901', 'e6183b8a4f7142295b1229c04924f7fd21b3ebac', 'HEAD')
start = b'        elif args.target == "new-province" or getattr(args, "command", None) not in ('
end = b'        elif args.target == "provinces":'
blocks = []
for revision in revisions:
    content = subprocess.check_output(['git', 'show', f'{revision}:pmos/pmos/cli.py'])
    first = content.index(start)
    block = content[first:content.index(end, first)]
    blocks.append(block)
    print(revision, len(block), hashlib.sha256(block).hexdigest())
assert len(set(blocks)) == 1
PY
```

输出的三行字节长度均为 `1151`，SHA-256 均为 `5ef7e04527bfe53c3216cf9327c03433a5173188ad9ad2f3c0e4defacd023186`。`HEAD` 在提交前指向 GATE-1，在提交后指向 r2；提交后再执行同一命令核对最终 Git blob。`git diff` 中该原白名单代码块没有改动。

冀北只有其专属 `check`、`datasets`、`review-work` 解析器；适配命令在 argparse 层以 `invalid choice` 拒绝，不能为了统一错误码扩展冀北解析器。

任务中的测试预期有一处与实测基线冲突：`try-report`、`accept`、`backfill`、`ack` **已在基线旧白名单内**。因此除冀北外，旧省及临时 `testland` 可能进入各自处理器，其处理器会继续核对数据集、handoff 或批准；它们不会统一报 `offline_release_live_actions_disabled`。为遵守“原白名单不改、五省行为不变”，测试保留实测基线：

- 五省加临时 `testland`，逐省核对 capture/candidate/sample/enable/run/start 的原拒绝行为；冀北仍为 argparse 拒绝。
- 对旧白名单内的 try-report/accept/backfill/ack，用立即抛出固定本地错误的替身核对原分派位置；不运行真实动作，不写操作日志或实例状态。
- 对新省逐个枚举所有已注册命令，证明以上四个旧白名单入口也被新省门禁拒绝。测试同时核对命令枚举完整，新增子命令不能悄然漏测。

验证命令均使用 `/Users/yunyu/.local/bin/python3.12 -B`：在 worktree 运行 `pmos/tools/test_offline.py`，随后在 `fleet/` 运行 `-m unittest discover -s tests`。

| 套件 | 基线总数 / 成功 / 跳过 / 失败 | GATE-1 总数 / 成功 / 跳过 / 失败 | GATE-1-r2 总数 / 成功 / 跳过 / 失败 |
| --- | --- | --- | --- |
| pmos 离线 | 950 / 887 / 63 / 0 | 975 / 912 / 63 / 0 | 984 / 921 / 63 / 0 |
| fleet | 944 / 933 / 10 / 1 | 944 / 933 / 10 / 1 | 944 / 933 / 10 / 1 |

`tests/test_new_province_gate.py` 第一轮共 25 项，r2 新增 9 项、合计 34 项，全部通过。r2 覆盖真实无 `.git` 副本的三省五种只读调用、不创建实例或日志、已有日志内容及 mtime 保持、Git 优先及真实 checkout、RELEASE.json 的 40/64 位提交号、Git 程序缺失、两个来源缺失或元数据格式错误、Git HEAD 失败不可用 RELEASE 掩盖。fleet 失败与上面记录的基线同一项、同一环境变量，未改 fleet 以消除它。没有新增跳过或回归失败。

## 第 3 步有界抽样，仅吉林

吉林分支合入 GATE-4 后，将 `pmos/provinces/jilin/province.json` 的 `release.mode` 改为 `sampling`。固定登记表 `pmos/pmos/sampling_decoders.py` 将 `jilin` 映射到 `pmos.adapters.jilin`。抽样启动时才加载模块，缺失时报 `sampling_decoder_unavailable:jilin`。

将该次批准的数据集、周期、维度和页码逐项写入私有 JSON。示例中的数据集、周期和页码需替换为当次批准值。

```json
{
  "version": 1,
  "tasks": [
    {"dataset": "approved_dataset_id", "period": "2026-11-19", "dimensions": {}, "page": 1},
    {"dataset": "approved_dataset_id", "period": "2026-11-19", "dimensions": {}, "page": 2}
  ]
}
```

每项都须显式提供四个字段。无维度传 `{}`，有维度则填写规格声明的完整维度对象。分页规格填写明确页码，非分页规格传 `null`。使用 `candidate` 或 `sampled` 的原生 component 规格，执行前由监工打开这些规格对应的页面。现有选择和组件绑定决定可采视图，缺少或无法唯一确认的现有框架会结束会话。省内侦察和抽样使用同一个 `PMOS_DATA` 实例根。部署时将此路径设在发布包之外，指向已有的省实例根。

```sh
# 在吉林分支合入后，从 pmos/ 执行。三个值由省监工按该次批准填写。
sample_tasks=/private/pmos-jilin/approved-sample.json
sample_budget=REPLACE_WITH_APPROVED_POSITIVE_INTEGER
sample_approval='替换为该次用户原话'
sample_sha=$(python3 -B -c 'import hashlib,sys; print(hashlib.file_digest(open(sys.argv[1],"rb"),"sha256").hexdigest())' "$sample_tasks")
python3 -B -m pmos jilin sample-session --tasks "$sample_tasks" --tasks-sha256 "$sample_sha" \
  --account-alias '<现有实例的稳定非密账号别名>' --max-business-requests "$sample_budget" --approval "$sample_approval"
```

- `sample-session` 在前台顺序处理清单，附加已有页面，复用原生组件调用。省实例锁与 capture、menu-tree、menu-observe 共用。已有 `state/block.json` 会拒绝启动。若实例路径落在发布包内，命令以 `sampling_instance_inside_release` 拒绝启动。会话只执行明确列出的身份，无自动翻页、播种、常驻 worker 或保活。
- 发送前在 SQLite 的同一事务中记业务请求并扣账。字典等同源伴随业务请求计入同一预算。每次只允许一个业务请求在途，间隔从上一业务响应结束开始，取 `policy.response_interval_seconds`。静态资源、后台和换票独立计数。浏览器业务重定向可能跳过路由回调，因此在发出下一跳前拦截。活动的同源 service worker 无法保证逐条拦截，存在时抽样会话退出。
- 样本处理完、预算耗尽、安全信号、故障或 SIGINT/SIGTERM 都会结束会话。额度耗尽后保留最后已发请求的结果。HTTP 401/403/412/429、登录页、验证码、限流、业务未登录或无权限及已发送但结果未知都会持久阻断。发送前结束记 `not_sent`，证据完整时不持久阻断。启动时检查已消费身份和未决请求，拒绝自动重发。
- 返回的 `completed_all` 表示清单中的每项结果都已保存。预算耗尽且清单未跑完时，返回 `ok: false`、`completed_all: false`、`reason: observation_budget_exhausted`，CLI 退出码为 2。若最后一项恰好用完预算且结果保存成功，`ok` 和 `completed_all` 均为 `true`，原因仍是 `observation_budget_exhausted`。
- 通过解码的原件和解析记录保存在实例 `samples/`。`ledger.sqlite3` 记录会话、实际业务请求、正式 `official_attempt_id` 和是否已消费。`evidence/sample_requests.jsonl` 保存请求结构。明确选中的连续首页组交给 `decode_pages` 校验，其余选择按页解码。
- 规格由发布包提供。每个样本的状态和备注原子写入实例 `samples/lifecycle/attempt_<official_attempt_id>.json`，其中包含状态、尝试 ID、身份摘要和原件 SHA-256。非空成功样本提供从 `candidate` 升到 `sampled` 的证据。空样本单独留档。各省在离线分支核对账本与原件后，把合格的升级状态和备注写入规格并提交。线上 `datasets` 仍显示发布包的状态，去重以账本为准。
- 吉林的 `enable`、`run`、`start`、`backfill`、`sample`、`accept`、`try-report`、预算变更和解除保护都由阶段门禁拒绝。

在 `pmos/` 使用下列只读脚本列出实例或离线副本里的生命周期证据。输出按 `official_attempt_id` 排序，可以直接对照样本清单和规格备注。

```sh
python3 -B tools/list_sample_lifecycle.py /private/pmos-data/jilin
```

## GATE-2 菜单侦察的实际做法

### 命令和附加边界

```sh
python -m pmos heilongjiang menu-tree --approval "<该次读取菜单的用户原话>"
python -m pmos heilongjiang menu-observe --menus "<已加载菜单ID1>,<已加载菜单ID2>" --max-business-requests <已批准正整数N> --approval "<该批侦察的用户原话>"
```

吉林和天津分别换成 `jilin`、`tianjin`。菜单列表不接受空项、重复项、带 query 值或绝对 URL 的输入；预算必须显式提供正整数。所有示例里的原话、菜单和预算都是占位符，实施前由省监工核对具体批准。

三个页面命令使用相同的 `_observation_page()`：只连接已运行浏览器的本地 CDP，选择唯一的已有同源页。不导航到站点、不创建工作页或标签页、不刷新、不重置框架。menu-observe 的打开动作来自页面已加载的 `$router.push` 或菜单 DOM 的原生 click，不构造业务接口。需要新标签页、跨源路由或无法唯一匹配的菜单停止交人工；观察期间临时阻止 window.open 和面向其他 target 的程序化 anchor.click，结束时恢复原函数。

菜单 ID/路由中的 query 值不进入证据。原路由带 query 时标 `route_requires_click`，只使用唯一的原生菜单点击保留页面自己的参数处理，不把删掉参数的路径硬推给 router；匹配到多个菜单则停止。目录节点保留在菜单树中，批次应选择实际报表或公告等页面节点，无法唯一打开的节点交人工。

实例目录的 `observation.lock` 使用非阻塞排他文件锁。capture/menu-tree/menu-observe 任一持锁时，其余两个拒绝，直到当前命令退出释放。必须统一使用同一个实例目录；不同 PMOS_DATA 根或其他工具的跨 root 所有权仍需监工协调，不能换目录躲开锁。

### menu-tree：只读已加载菜单，零业务发送

在任何 DOM/组件检查之前装上独立 ObserveGate 的 passive 模式，业务预算为 0。读取 DOM 菜单项、页面已有的 menus/menuList/menuTree/routes 等组件字段及前端已加载路由表；不展开菜单、不点击下拉、不调用请求函数、不导入站点脚本或签名实现。

输出 `evidence/menu_tree.json`，schema 为 `pmos-menu-tree/1`，含省份、时间、菜单 ID/路由、路径、层级、来源及 frame 索引。DOM 和路由数据合并去重。coverage 明确是 `currently_loaded_dom_and_routes_only`；超过当前读取上限有 truncated 标识。未加载、隐藏权限或远程才能取得的目录不据此宣称已覆盖。

`business` 表示已放行的业务请求，`business_seen` 包括被拦截的尝试；正常 menu-tree 两者均为 0。一旦发现挂载组件或未声明为后台的页面定时器产生业务请求，即在发出前 abort，记 `business_aborted`、`outcome=not_sent`，命令以 `observation_tree_business_attempt` 失败，**不写 state/block.json**。这是已知未发送的本地失败，不需要清除持久阻断。menu-observe 启动时的被动核对采用相同规则，失败后不打开菜单、不截图，也不报告成功。

观察到在装闸前已经发出的业务响应仍记为 untracked/unknown 并持久阻断，不能把它当作零请求证明。background、auth、static、other 仍按下面规则分别计数；HTTP 401/403/412/429、登录页、验证码等真实站点信号继续持久阻断。

### menu-observe：逐菜单观察和证据

必须先有本省 menu_tree.json。启动后在 passive 闸门下再次读取已加载树并核对目标菜单，验证通过后才切为有预算观察。未找到、歧义、重复、非本地路由或无效菜单树均拒绝。

每个菜单严格顺序执行：

1. 选定菜单，将带菜单 ID/路径/路由及“即将打开”的 `menu_open_intent` 追加到 observe.jsonl，并 fsync 成功。
2. 用已加载路由或唯一原生菜单 DOM 在同一页打开。没有自动重试、替代接口或新页回退。
3. 等业务队列及响应结束，再观察短时安静窗口；检查登录、验证码、限流等停止信号。
4. 从现有 DOM/组件读取页面类型、日/月/年/无日期控件的周期线索、筛选控件及其已有选项、分页和导出线索。没有选项的 Element 下拉标“需交互加载”，不点开它取数；线索不等同于业务语义验收。
5. 保存整页 `landing_full.png` 与已识别数据区 `landing_area.png`。只尝试明确的表格/图表/数据容器；缺少数据区则记录“未找到数据区”，不制造替代裁剪。
6. 截图原字节 fsync 后登记 SHA-256、时间、viewport、菜单 ID/路径、截图时邻近读取到的日期和筛选值；追加 menu_observed。预算结束的当前菜单标“预算用完”；安全故障中断时记 menu_interrupted 和原因，不再读取或点击其他菜单。

菜单 ID 可安全作目录名时直接使用；含斜杠、路由符号等字符则采用稳定 `menu_<摘要>` 目录，截图登记仍保留原菜单 ID/路径和实际文件名。

### ObserveGate 分类、序列和预算

按 2026-11-19 总监工验收口径实现：一次一个、省间隔和业务预算约束所有站点同源 xhr/fetch，以及同源非 GET/HEAD 的任意资源类型请求；background、auth 和直接拦截的 telemetry 路径除外。表单 POST（document）、sendBeacon/ping 不能通过资源类型绕过业务闸门。其他源和 service worker 请求仍按 other 处理。

- business：逐个挂起，在放行前持久化菜单、序号、方法、path、query/body 参数名和类型。共享串行锁从放行一直持有到 response.finished；下一次从前一次响应结束算起，等待 province.json 的 policy.response_interval_seconds，未写则 5 秒。并发数不超过 1。
- static：同源 GET/HEAD 且 resource_type 在 GATE_STATIC_TYPES 中，立即放行，逐次登记、计数。
- auth：同源 GATE_AUTH_PATHS，立即放行，逐次登记、计数；不读取或保存认证响应正文及凭据。
- background：同源 `platform.NATIVE_BACKGROUND_PATHS` 或该省明确配置的额外后台路径，立即放行，不获取业务串行锁、不等业务间隔、不占预算。每次在 observe.jsonl 分别登记 request/response、计数，响应只保存 HTTP 状态及可识别业务码，不保存正文或 token。4000/40302、其他业务失败、普通 HTTP 失败和后台响应读取失败均不触发 stop；HTTP 401/403/412/429 仍立即持久阻断。background 优先于 auth，重叠的 `/px-common-authcenter/sso/token` 计为 background。
- telemetry：同源前端错误上报，公共路径起步只有 `/px-gateway/exception/sendError`，另可由该省 `observe.telemetry_paths` 增补。逐次计数，记 `request/category=telemetry/outcome=not_sent/reason=page_telemetry_suppressed`，立即 abort，不发给站点、不占预算、不等间隔、不因上报本身停止或写 block。即使上报被拦后又触发同类上报，仍按同一规则处理。telemetry 优先于后台/认证配置；真实 HTTP 401/403/412/429 或登录页等安全信号仍停止。
- other：其他源、service worker 或其他非业务类别，照常放行，逐次登记方法、无 query 值的 path 和计数。通过 request 事件补计未经过 route 回调的 service worker，并按请求对象去重。

额外后台路径仅由 `heilongjiang`、`jilin`、`tianjin` 的侦察门禁读取，五省不读取此字段。province.json 可选配置如下，省略时为空列表：

```json
{"observe": {"background_paths": ["/some/additional/background/path"], "telemetry_paths": ["/some/additional/error/report"]}}
```

`observe` 必须是对象，`background_paths`、`telemetry_paths` 必须是列表，元素为以 `/` 开头的路径字符串；拒绝非字符串、绝对 URL、`//host`、query、fragment、反斜杠及空白字符，分别报 `observation_background_paths_invalid`、`observation_telemetry_paths_invalid`。两者均可省略，默认为空，仅三个 ADAPTING 省读取，五省不读取。门禁开启事件为 `observe_armed`，其中两项配置及 `native_background_paths`、`native_telemetry_paths` 分别记录本省额外和公共路径，便于审计。仅按同源精确 path 匹配，不根据方法、响应业务码或宽泛前缀推断。

预算 N 是整次 menu-observe 的**已放行业务请求总数**，不是菜单数或点击数。进入 route.continue_ 前消费 1；进入发送后不因失败或超时退款。第 N 次放行后即关闭新业务准入，等待该次结束，之后的业务请求全部 abort 并记 not_sent，当前菜单记“预算用完”，不打开下一菜单。static/auth/background/telemetry/other 独立计数，不消耗业务 N，也不等业务间隔。正常预算耗尽、被动模式已拦截的业务尝试均不留安全故障 block；如果响应或页面还有安全故障，人工 block 优先。

### GATE-3：发送前取消与异常

排队、等间隔或准备记账时，请求可能已被页面的 AbortController/XHR 超时取消。ObserveGate 监听 `requestfailed`，只取消仍在发送前等待的对应 handler；退出时卸载监听并清理映射。未调用 route.continue_ 的 CancelledError 记 `business_aborted/outcome=not_sent/reason=page_cancelled_before_send`；其他发送前异常记 `request_failed_before_send`。两者均尽力 abort、释放串行锁，不调用 stop、不写 block、不消耗业务预算，后续请求继续按原有间隔排队。若请求对象已无法读取，仍保留序号、菜单、原因和 not_sent 记录，不抄录异常文本或数据值。

abort 本身因请求已取消而失败，不升级为安全事故。等待清理超时若只涉及发送前任务，同样取消并记 not_sent；已经发送或其他结果未知仍按安全停止处理。证据日志写入失败是明确例外，仍以 `observation_evidence_write_failed` 停止并持久阻断。

从调用 route.continue_ 开始，请求就可能已经到达站点；即使 continue 的 await 没有返回，也保守按已进入发送处理。此后取消、异常、响应超时或未明结果仍记 `business_response/outcome=unknown`，停止并持久阻断，不能当成未发送重新放行。修复只消除未发送请求的误判，不自动清除已有 block、不重放该请求。

请求日志只保存参数名和类型，例如 `body.fields.station.type = "string"`；不保存参数真实值、请求头、Cookie、token 或响应正文。业务响应只保存 HTTP 状态、可识别业务码和 data_shape。JSON Unicode 转义先在 RAM 解码后检查限流文案，解码后的文本也不落盘。表单编码和非 JSON 请求体同样只保存结构或 opaque 类型。

### 停止和未知结果

下列情况立即关闭业务准入，排队业务全部 abort，并在 `<实例>/state/block.json` 留固定原因、category=observation、keepalive_allowed=false 的人工阻断标记：

- HTTP 401、403、412、429；
- 页面回到配置 browser.login_routes 或默认 #/outNet、#/login、/login、/signin，或者出现登录表单；
- 验证码、滑块或拒绝的新页尝试；
- 业务响应或页面出现“访问频繁”“请求过于频繁”“稍后再试”等；
- business 响应中已识别未登录/无权限业务码，其他明确失败或未知业务码；background 的业务失败只记录；
- 已进入发送的业务请求超时、网络失败、响应没有可靠结束，或页面结果未知、证据写入失败、防弹窗保护无法可靠恢复。未发送请求的取消/异常按上节记 not_sent，不因此停止。

正在进行的请求不重发，结果未明记 unknown。没有自动重放、刷新、重登、补预算、清 block 或更换实例的恢复路径。后续 capture/menu-tree/menu-observe 一律拒绝该 block；只读 health/status 仍可报告。磁盘无法保存阻断时输出 evidence_error 并保持本进程停止，不能据此宣称阻断已经可靠落盘。

### 总监工决定

1. 命令结束、驱动断开以后，原页面的定时器和 service worker 由浏览器自己的 owner 管，ObserveGate 不负责。侦察期间，同一个省的浏览器上不跑任何其他自动化，由各省监工保证。命令退出不能证明浏览器全站网络静默；出现故障由监工确认原 owner 停发安排。
2. 每批 menu-observe 的菜单数和预算 N，由各省监工按用户给的原话定；**第一批只开 1 个菜单**。不能沿用旧省授权、按菜单数猜次数或自动扩大预算。

### 文件格式及 Git 边界

实例目录下：

| 文件 | 内容 |
| --- | --- |
| operations.jsonl | 审批原话、命令、安全参数、代码 SHA 及 git/release 来源；动作前 fsync |
| observation.lock | 侦察与抽样共享的实例排他锁 |
| evidence/menu_tree.json | 当前已加载菜单树、层级、路由、覆盖边界和零业务计数 |
| evidence/observe.jsonl | 闸门开启、菜单意图、分类请求/响应、业务结构、unknown/not_sent、菜单摘要和停止原因；逐条 fsync |
| evidence/screenshots/<菜单键>/landing_full.png | Playwright 返回的整页 PNG 原字节 |
| evidence/screenshots/<菜单键>/landing_area.png | 已识别数据区域的 PNG 原字节；找不到不生成 |
| evidence/screenshots.jsonl | 菜单、截图时间、viewport、文件路径、SHA-256、显示日期和筛选值 |
| state/block.json | 需要人工审阅的持久阻断；不自动清除 |

截图及 JSON 原子写入，私有文件权限 0600、证据目录 0700。下拉真实值、主体选项、截图、捕获文件和观察原件**只在实例数据目录**，不能进入 Git。Git 仅放公共代码、中文规则、假对象和明确合成的本地 HTML/测试数据。候选规格的提交前检查继续遵守上文 body/query/scopes 脱敏要求。

### 第 1 步怎么用

1. 省监工先确认本省已合入公共门禁，province.json 为 adapting，实例根与原 owner 对齐，用户已经在 fleet 的现有浏览器中登录且只有一个站点页。本工具不负责登录或启动浏览器。取得该次具体用户原话后先运行 menu-tree，核对 evidence/menu_tree.json 的覆盖范围、ID/路由、truncated 和 business/business_seen=0。
2. 第一批只选 1 个已加载菜单。后续每批菜单数和预算 N 由省监工逐字核对用户原话；预算按该批会真实触发的业务步骤逐条审核，不按菜单数乘一个猜测值。未知行为用严格小预算观察时，接受只取得前 N 次的部分证据，先审清已发/未发/未知事实，不能自动重开同一菜单补全或加大预算。
3. 三省各一条批次示例，所有占位符都需替换为实际已审目标和原话：

```sh
python -m pmos heilongjiang menu-observe --menus "<黑龙江菜单ID>" --max-business-requests <黑龙江已批准N> --approval "<黑龙江该批用户原话>"
python -m pmos jilin menu-observe --menus "<吉林菜单ID>" --max-business-requests <吉林已批准N> --approval "<吉林该批用户原话>"
python -m pmos tianjin menu-observe --menus "<天津菜单ID>" --max-business-requests <天津已批准N> --approval "<天津该批用户原话>"
```

4. 每批结束交省监工：操作日志的批准和 SHA、已打开与未打开菜单、六类请求计数及 blocked 数、预算剩余/耗尽、PNG 及清单 SHA、周期/控件线索、需交互加载或未找到的数据区。partial 和 unknown 明确列出，不算完成；telemetry 单独计数，不混入业务 abort 数。
5. 故障后只报告原因、最后在途/未明请求和已写文件；持久安全阻断同时报告 block 路径，停止下一批并交总监工审阅。被动业务尝试失败应明确报告 not_sent、零业务发送和无 block，不能要求清理不存在的阻断。不得自行删 block、换 root、重试或重新登录。正常预算停止也要先核对是否只获得部分页面，再确定下一份明确授权。

### 离线验证与仍需现场核对的事项

假 route/request/response 和假时钟覆盖持久化先后、一个在途、响应结束间隔、六类计数、精确预算、HTTP/业务停止、排队 abort、unknown 不重发及结构无真实值。r2 补充原生后台全部路径的成功/4000/40302、后台失败和超时不中断、后台安全 HTTP 仍阻断、自定义配置及坏配置、被动失败不写 block、menu-observe 被动核对不误报成功，以及 document/ping/beacon POST 的预算和节流。GATE-3 补发送前取消及排队/间隔/结构异常、abort 失败均不中止下一请求；已发送取消仍 unknown；telemetry 抑制、计数、配置、证据失败及安全 HTTP。合成本地菜单 HTML 与假页面覆盖树结构、零业务、挂载请求失败、截图 SHA 和意图先于点击。原 RequestGate 保持独立；原 CLI 白名单固定 SHA 的测试也在无 Git 导出目录运行。

本地真 DOM/PNG 夹具以 `PMOS_LOCAL_UI_TEST=1` opt-in。先试 Playwright 自带 Chromium，不可用时自动回退系统 Edge（`channel="msedge"`）；可用 `PMOS_LOCAL_UI_CHANNEL=msedge` 显式选择。只使用现有环境，不安装或卸载依赖：

```sh
cd /Users/yunyu/Desktop/PMOS项目/worktree/new-provinces/pmos
PMOS_LOCAL_UI_TEST=1 PYTHONPATH=.:tests /Users/yunyu/Desktop/滑块/.venv/bin/python -B -m unittest -v test_recon_fixture test_sampling_fixture
```

夹具 HTML 和 JSON 全部放在独立临时目录；新建的测试浏览器 context 设置 `offline=True`、阻止 service worker。因为 Chromium 的 `file://` 请求不进入 Playwright 路由，夹具采用保留域名 `recon-fixture.invalid`：初始页面由 route.fulfill 从磁盘提供，测试用 LocalFileGate 只把已准入 route 的 continue 目标替换为同样的本地文件响应，准入、abort 和真实 Request/Response/DOM/PNG 仍走 ObserveGate。不启动 HTTP 服务、不访问网络，不连接真实站点或生产浏览器。五项覆盖真 DOM、两个菜单四张 PNG 及 SHA、不点击下拉、原生及自定义后台定时请求 4000/40302 不影响零业务树、被动挂载失败和观察前核对失败均无持久 block；新增真实页面 AbortController 在排队间隔内取消，两个 sendError 均被抑制，随后第三个业务尝试正常放行，已取消路径及 telemetry 从未提供响应。站点的 Vue 菜单字段、登录/验证码选择器、数据区及周期语义仍需各省监工在具体批准后核对；合成夹具通过不构成三省现场通过。无 .git 的 git archive 导出目录会额外跳过需要真实 HEAD 的一项测试，并写明原因。

GATE-2 worktree 完整离线结果：1019 项，成功 954、跳过 65、失败 0；较 984 项基线新增 35 项。新增测试包括门禁 5 项、ObserveGate/文件锁 19 项、菜单取证 9 项、opt-in 真 DOM 2 项。fleet 仍为 944 项，成功 933、跳过 10，仅保留已知的 __CF_USER_TEXT_ENCODING 失败 1 项。提交后另在仓库外用 `git archive HEAD` 导出的无 Git 临时目录执行同一完整离线入口，实际数字和导出提交号记录在 GATE-2 汇报。

GATE-2-r2 worktree 完整离线结果：1034 项，成功 967、跳过 67、失败 0；较 GATE-2 新增 13 项纯离线测试和 2 项 opt-in 浏览器测试。ObserveGate/文件锁共 26 项，菜单取证 15 项，新省门禁仍 39 项。四项真浏览器夹具使用现有滑块 Python、Playwright 1.64.1 和系统 Edge 实际执行，4 项全部通过，0 跳过；完整离线入口按规则跳过这四项。fleet 为 944 项，成功 933、跳过 10，仅保留同一个 macOS 环境变量已知失败。最终提交的实际 `git archive HEAD` 完整离线结果和导出提交号另记在 GATE-2-r2 汇报。

GATE-3 worktree 完整离线结果：1048 项，成功 980、跳过 68、失败 0；较 r2 新增 13 项纯离线和 1 项 opt-in 真浏览器用例。ObserveGate/文件锁共 37 项，菜单取证 17 项，新省门禁仍 39 项。现有滑块 Python + Playwright 1.64.1 + 系统 Edge 实跑五项本地夹具，全部通过、0 跳过。最终提交的无 Git archive 与 fleet 结果见 GATE-3 汇报及忽略目录 `var/gate-3-tests/` 的最终日志。

GATE-4 的 worktree 离线套件共 1069 项，999 通过、70 跳过。系统 Edge 实跑 7 项本地夹具，覆盖第二页到额后第三页零派发，以及业务重定向被拦截。fleet 的 944 项保留同一项 macOS 环境变量失败。最终提交的无 Git 导出结果见 GATE-4 汇报。

## 第 4 步 · 吉林首次交接和有界试运行

吉林在代码的 `PRODUCTION_PROVINCES` 和省配置的 `release.mode: production` 同时生效后进入生产阶段。切换前由吉林分支合入公共代码、完成规格晋级并提交已审核配置。公开版仍通过登记表按需载入吉林分支提供的 `pmos.adapters.jilin`。

| 权限 | 命令 |
| --- | --- |
| 只读 | `check`、`datasets`、`status`（含 `--mail`）、`health`、`backfill --dry-run` |
| 需要非空 `--approval` | `first-handoff`、`accept`、`pause`、`resume`、`stop-all`、`extend-budget`、`unlimit-budget`、`backfill`、`extend-scope`、`ack`、`release-hold`、`settle-unknown` |

其他已注册命令固定返回 `production_command_disabled:<命令>`。有状态的命令先 fsync `operations.jsonl`。抽样、侦察和生产使用浏览器宿主同一个操作系统账号下的 `~/.pmos-browser-owners/jilin.lock`，锁与代码目录、实例路径无关。首次交接另外取得抽样实例的观察锁和 worker 锁，检查已结算会话及请求，冻结包含 WAL 已提交内容的账本并登记 SHA-256。新实例保留该快照和来源标识 `new-province-sampling-ledger`，调用统一 `grant_handoff()`；失败时新目标可继续用于重试。

以下命令从吉林 Git 工作树的 `pmos/` 目录执行。各变量使用本批经确认的路径、规格、账号别名、日期、预算及用户原话。先结束抽样进程，再晋级规格并开启生产配置。

```sh
python3 -B tools/promote_sampling_specs.py jilin \
  --worktree "$JILIN_WORKTREE" --sample-instance "$JILIN_SAMPLE_INSTANCE" \
  --account-alias "$JILIN_ACCOUNT" --enable "$JILIN_TRIAL_DATASET"

export PMOS_DATA="$JILIN_PROD_ROOT"
mkdir -p "$PMOS_DATA/jilin"
python3 -m pmos jilin first-handoff --sample-instance "$JILIN_SAMPLE_INSTANCE" \
  --account-alias "$JILIN_ACCOUNT" --datasets "$JILIN_TRIAL_DATASET" \
  --trial-date "$JILIN_TRIAL_DAY" --budget "$JILIN_TRIAL_BUDGET" \
  --keepalive-dataset "$JILIN_TRIAL_DATASET" --keepalive-period "$JILIN_KEEPALIVE_PERIOD" \
  --approval "$JILIN_HANDOFF_APPROVAL"
python3 -m pmos jilin accept --approval "$JILIN_TRIAL_APPROVAL"
python3 -m pmos jilin status
python3 -m pmos jilin health --unit-state inactive
```

`--sample-instance` 指向停止的抽样实例，可重复指定，账号别名必须一致。首次交接和晋级均按身份契约规范化周期，快照按锚点核对。晋级核对正式账本、原件 SHA、空/非空及重新解码，两次不同规范周期的非空成功才晋为 verified。早期版本只在抽样当时的规格中写 `sample_ok`；可重复给 `--legacy-spec-dir` 指向这些规格所在的 `datasets/` 目录或只读副本。工具只读旧目录，要求每条 note 对上相应实例的正式账本和原件；与 `samples/lifecycle/` 同时存在时两份 note 必须一致。结果列出证据来源及用到的旧规格路径和 SHA-256。未给该参数时只认 sidecar。

先加 `--dry-run` 查看逐规格状态、attempt 和证据来源；不会修改规格或抽样实例。可重复用 `--only DATASET` 限定晋级名单，名单外标为 `skipped_not_listed`。可重复指定 `--enable DATASET`，有 `--only` 时启用项必须在名单内。由吉林分支审核后提交规格文件和生产模式配置。首次交接目标路径使用新建空目录。可在交接后按现场部署方式补实例浏览器配置。试运行使用已登录的唯一页面和目标报表 frame。保活参数必须成对提供，且引用已抽样证明的无额外维度规格和非空首屏周期。单纯短试运行可以省略这对参数。

生产模式把每个已准入的同源业务请求都记到 `production_requests`。调度、分页、伴随请求和保活共用预算与响应结束间隔；后台和认证走原有分类。试运行用完预算退出，也能在批准的试运行任务完成时退出。采集续跑跳过消费身份；分页复用带 SHA 原件的样本页，逐页按 `data.total` 校对，包含非连续样本页。页数或同周期总行数有变化时暂停核验。

从抽样交接来的日、月空页没有发前周期凭证，保留原件、抽样 attempt 和墓碑，不能用来确认该期。已有实例升级后也按该规则复用；旧版已用抽样空首页结算的任务，在下次播种时重新留为待处理。只有 `match_request_body` 有实际周期占位规则的正式查询才重取，使用现有目标的请求体验证并照常扣预算。缺 matcher 时该期为 `period_matcher_required`，其他周期可以继续；补好规格即可重新排该期。导航期间同路由的默认查询不会代替这笔重取。非空样本、快照和正式采集已收费的续跑原件照旧。

正式重取在新 attempt 与原抽样 attempt 之间登记 `sampling_empty_period_recheck`，同一身份只登记一次。再次为空则结算 `empty_after_period_recheck`；非空走正常解码。已登记后失败、未明或发送前中止需要复核，重启不会再发。`status` 和 `status --mail` 增加 `sampling_empty_period_rechecks`，含 `pending`、`held_missing_matcher`、`rechecked` 及 `empty`/`nonempty` 拆分，`unsettled_or_failed` 单列未成功完成的重取。`python3 -B -m pmos jilin status --sampling-empty-rechecks` 可只读列出规格、周期、原抽样 attempt 与新 attempt。

浏览器确认连接、TLS、网络超时或空响应且从未收到 HTTP 时，账本记 `unavailable`，保留失败事实并退回该业务预算。首次等 300 秒，随后指数递增至每次 1800 秒，单窗口最多 24 次或 12 小时。恢复收到 HTTP 后继续按原规则处理；达到上限时 `status.site_retry` 记 `exhausted`，批准的 `resume` 可开启下一窗口。HTTP 401、403、412、429、登录、验证码、已收响应头后丢失响应和在途不确定仍触发保护。登录与解除保护由人工处理。待核验的中断先用有审批的 `settle-unknown ATTEMPT` 将未决事实记为 unknown，保留已消费身份，再用 `ack BLOCK_REASON` 核对对应阻断。

### 吉林常驻导航

生产采集和保活读取已审核规格的 `source.menu_path`、`request.frame` 和 `jilin_bind_query` 参数。在找不到当前叶子时，生产端沿用已登录的唯一同源标签页，从门户 `/#/dashboard` 或综合查询首页进入，用完整路径和当次 Element 树的 `id` 或 `guid` 识别原生叶子。综合查询先选顶部栏目。尚未加载的子树只从路径唯一的已知父节点展开，展开产生的业务请求也消耗预算。

轮询同时核对当前叶子、可见 frame 的 pathname 和去掉查询参数的完整 hash、控件、分页器、结果区或明确空态。Vue 2 栏目还核对 `chAside.viewName`、`viewCode` 及当前叶子和组件的 `viewId` 或 `infoCode`。Vue 3 共用路由的两个叶子切换时要求新的 frame 或页面代次。重复路径或多个可见目标 frame 留下可定位的前置失败。吉林抽样和正式采集的匹配主查询可用已审核规格的 `request.timeout`（有限数字，10 至 180 秒）。导航、伴随请求和保活仍用省级时限。准入转发后，用单调时钟的同一个截止时间等待转发、响应头、结束、读体和排空；用完最后一个预算也允许该在途请求在截止前完成。

导航、默认和伴随业务请求与正式采集同账。叶子默认查询保留导航事实和响应 SHA。切换页长或恢复后准备日期时，目标数据路由的自动查询记录为 `not_sent`，正式分页继续从账本游标取未收集页。页面重建时重新确认叶子和控件。登录由浏览器服务或人工处理，保护解除沿用明确阻断原因和审批的 `ack`。综合查询首页返回 `40302` 时保持阻断，该入口的栏目需等省分支完成权限核验。公告正文和附件另有资格要求。

发送序号只有一条 `business_response` 终态，含 `stage`、`source`、`http_status`、`business_status`、`headers_received`、`finish_confirmed` 和 `response_complete`。`source` 为 `request_handler`、`drain` 或 `page_guard`。声明为业务 JSON 的响应须有可解析正文和业务码；完整但非法的正文或未识别的业务码记 `stopped`，退出当前操作，便于按明确的响应异常核查。已发又未收全的响应仍是 `unknown` 并写阻断；HTTP 401/403/412/429、登录、权限和验证码保护仍生效。故障明细写结构证据，不保存正文或异常原文。

### 全年补齐、每日续排与 fleet 交接

批准的小预算试运行结束后，在同一实例追加全年阶段。以下命令从合并后的 `pmos/` 运行。已启用范围可通过统一的 `extend-scope` 审批扩充，计划 JSON 使用 `{"order":[...],"seeded":[...]}`。 `order` 包含现有范围。已有有限预算用尽时可先按批准数用 `extend-budget --add N` 续跑。

```sh
export PMOS_DATA="${JILIN_PROD_ROOT:?}"
python3 -m pmos jilin backfill --datasets "$JILIN_TRIAL_DATASET" --dry-run
python3 -m pmos jilin extend-scope --plan "$JILIN_SCOPE_PLAN" --approval "$JILIN_SCOPE_APPROVAL"
python3 -m pmos jilin unlimit-budget --phase jilin-2026-resident --approval "$JILIN_ANNUAL_APPROVAL"
exec python3 -m pmos jilin accept --approval "$JILIN_RESIDENT_APPROVAL"
```

`extend-scope` 用于确需扩大范围或调整调度顺序的场合。`unlimit-budget` 之后，统一 Engine 为已授权范围播种从 2026-01-01 起到中国时区当日的可采周期，每日跨日补排。月、年、快照及有滞后的规格仍按其周期和发布规则。部分抽样周期逐页复用墓碑，已发失败或缺合格原件的页保留核验状态。`backfill --dry-run` 对照最早已知周期，给出更早周期数、维度数和计划数据页上限。开菜单、默认查询和保活另有实时请求计数。

保活使用首次交接中登记的无额外维度规格和非空首屏周期，按 `policy.renew_after_idle_seconds` 走统一的 `keep_session()`。短试运行若省略保活参数，可由省分支在审核后的 `province.json` 的 `session` 填写 `keepalive_dataset` 和 `keepalive_period`，并为批准范围内对应 enabled 规格设置 `keepalive: true`。先核对同账号的已保留非空原件再发布配置。采集暂停期间仍可续期，`stop-all` 停止所有新业务准入。

fleet-design 的采集服务工作目录是已发布的 `pmos/`，`PMOS_DATA` 指向新实例父目录。浏览器及各模式使用同一宿主 OS 账号。采集服务运行 `python3 -m pmos jilin accept --approval "$JILIN_RESIDENT_APPROVAL"`，浏览器服务提供已登录且唯一的同源标签页。认证、验证码或未知结果停住后，按本章的审核命令处理并由 fleet 重启。有限试运行或停止操作结束后，以进程状态和台账一起判定结果。

```sh
python3 -m pmos jilin status --mail
python3 -m pmos jilin health --unit-state active
```

| 接口 | fleet 使用的字段 |
| --- | --- |
| `health` | `schema`、`province`、`release.commit`、`instance_exists`、`unit_state`、`phase`、`status_updated_at`、`worker_pid` |
| `health` | `control.collect/paused/stop_all`、`block.reason/category/http_status/at/keepalive_allowed`、`dataset_holds`、`attempts_pending`、`attempts_unknown`、`conditions`、`unavailable` |
| 两个接口 | `request_budget`、`budget_mode`、`requests_last_hour`、`business_requests.used/pending/charged_last_hour/charged_24h/unavailable_24h`、`site_retry` |
| `health` | `last_answer_at`、`last_keepalive_at`、`answers_last_24h`、`tasks`、`disk_free_bytes` |
| `status --mail` | `phase`、`status_updated_at`、`tasks`、`originals`、`bytes`、`missing_originals`、`business_last_success_at`、`keeper_last_success_at`、`blocked`、`block_reason`、`headline` |

`business_requests.pending` 统计真实在途请求，`attempts_pending` 统计未结算的 Engine 操作，切换所有权时两者都要为 0。退避时 `site_retry` 提供 `started_at`、`failures`、`retry_at`、`exhausted`、`reason` 及次数和时长上限。时间戳数值以 Unix 秒表示。健康接口会把站点退避标为单独状态。人工登录、浏览器生命周期、服务单元及日报发送归 fleet-design。
