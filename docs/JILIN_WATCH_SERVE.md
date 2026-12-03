# 吉林披露监听：监听子进程协议 jilin-watch/1（草案第 2 版，2026-12-01）

第 2 版吸收了吉林监工和 fleet 重构会话的评审意见。最终字段名以 fleet 4d 方案信为准；吉林侧的 `watch-serve` 由吉林监工派吉林 Codex 按吉林规矩写、测、发版。

## 为什么要一个子进程

- 吉林查一张日报，要走吉林分支（province/jilin-adapt）独有的一整套：菜单导航、组件绑定、页身份、门禁，也就是 `JilinNavigation`、`ProductionGate`、`ProductionTransport`、`ProductionEngine.request` 的组装。
- 监听主线（disclosure/watch）的 pmos 没有这些。也不能把吉林分支并进来，否则会改动其他省共用的 transport/engine。
- 所以照冀北的做法分层：
  - **监听进程**（disclosure/watch 的 pmos）：排程、分级、存原件、记自己的账本、写状态，履行 4d 借用契约。
  - **吉林侧常驻子进程**：在吉林发布目录里、用吉林分支的 pmos 跑，复用吉林采集组装查询的代码，保证查的是同一个东西。
- 用户 12-01 的决定：
  - “等新版fleet出来，那个有做合并”；之后在选择卡上选了“请 fleet 加吉林，我先离线准备”和“山西试点跑通就上吉林”；
  - 指标：“全部日报先分级”；
  - 请求间隔：“通知这三个监控都去掉请求间隔，采集才需要请求间隔”。吉林的风险另见下面“请求间隔”一节。

## 启动

```
cd <吉林发布目录>            # ~/pmos-releases/jilin-current 解析出的目录
PMOS_DATA=/home/mzz/pmos-data/jilin-prod \
  ~/.venvs/pmos-py315/bin/python -B -m pmos jilin watch-serve \
    --approval "<用户原话>" --response-interval <秒> --out-dir <监听数据目录>/observe-out
```

- 命令叫 `watch-serve`，账本记 `kind="watch"`。不要用 `observe`：吉林账本里的 observe 是 disclosure_trial 的单轮观测，同一个身份只能用一次，是另一回事。
- 子进程由监听进程拉起，和监听在同一个 systemd 单元的 cgroup 里（`KillMode=control-group`）。监听崩了，子进程会一起被收走，锁不会被孤儿进程占着。

子进程启动时依次做：

1. 生产实例的 `state/block.json` 存在 → 不启动，回 `{"ready": false, "refused": "blocked:<reason>"}`。
2. 确认采集已经断开 CDP（采集的 status 是 `lent`）。非阻塞拿 `province_owner("jilin")` 和生产实例的 `.worker.lock`。拿不到 → `{"ready": false, "refused": "worker_lock_held"}`。绝不等待、绝不抢。
3. 挂接 CDP 9232 上本站唯一的工作页，也就是采集那一页。不新开顶层页，不关页。然后组装门禁、导航、传输对象。
4. 只读核对登录。没登录 → `{"ready": false, "refused": "auth_expired"}`。
5. 成功 → stdout 输出一行：`{"schema": "jilin-watch/1", "ready": true, "pid": N, "release": "<发布目录名>", "commit": "<12hex>"}`。

## 请求和答复

stdin 和 stdout 都是 JSON Lines：一行请求，一行答复，严格串行，监听收到答复之前不会发下一条。诊断信息只写 stderr。

### look：查一张日报某一天的第 1 页

```
{"op": "look", "id": "<监听的 attempt 编号>", "dataset": "JL242", "period": "2026-12-02", "page": 1}
→
{"id": "...", "outcome": "success|empty|failed|unknown", "sent": true,
 "http_status": 200, "business_status": "200", "category": "local|network|site_data|permission|auth|rate_limit|unknown",
 "reason": "...", "started_at": ..., "finished_at": ..., "attempt_id": 123,
 "body_path": "<sha256>.json", "body_sha256": "...", "extension": ".json",
 "leaf_default": {"sent": true, "period": "2026-12-01"},
 "decoded": {"total": 96, "records": 96, "period_echo": "2026-12-02"}}
```

- **原文**：写到 `--out-dir` 下，文件 0600，按 sha256 命名。监听读完、复制进自己的原件目录后删掉。
- **outcome**：
  - `success`：第 1 页有数据行；
  - `empty`：站点明确答“这一天没数”；
  - `failed`：没发出，或者站点明确拒绝；
  - `unknown`：发出去了但结果不明。
- **`sent=false`**：请求根本没发出，比如叶子没加载、报表视图没就绪、日期控件没出现（`jilin_native_date_picker_missing`）、选不了这一天（`jilin_date_unselectable`）。这些都不写阻断，监听按“没发出”过 10 分钟自动放回。
- 筛选核证标记 `dirty=true` 时，监听复用采集的冷进入和原生控件准备路径。门禁要求正式请求绑定目标日期及已核定的默认筛选，采集解码器核对答复的页码、页长、行数及非空行的账期。核对通过后清除该表的 `dirty`，答复加 `default_reset: true`。核对失败保留 `dirty`，如实返回 `sent` 和 `jilin_watch_default_reset_unverified`，以 `watch_gate_closed` 结束本次借用。认证、限流和权限保护沿用下述规则。
- **冷开叶子时站点自己发的那次默认查询**：吉林是“先发后核”，放行了就是一笔计费的业务请求，要记 attempt，站点也看得见。所以计入预算，在答复里单独标 `leaf_default`。它的日期如果不是目标日，怎么记由吉林 Codex 在实现里定。

### 门禁要有 watch 模式（吉林侧必须做）

现在的 ProductionGate 遇到单笔结果不明，会写全省 `block.json`，采集也跟着停。吉林历来阻断原因第一名就是 `observation_unknown_request`，共 17 次。子进程如果原样复用门禁，监听每出一笔 unknown 都会把采集拦停。所以子进程里的门禁要有 watch 模式：

- **结果不明（unknown）**：只记账，答复 `outcome=unknown`，然后冷却或退出，不写全省 block。监听这边这一单元不再重发。
- **只有保护信号才写全省 block**，同时答复 `category=auth` 或 `rate_limit`：
  - 业务 401、跳登录页、验证码 → `auth`；
  - 403、412、429、“访问频繁”一类提示 → `rate_limit`。
  - 监听和采集共用一个账号，这几种必须让两边都停。
- **业务码 5030（HTTP 200，“该服务暂不可用，请稍后再试！”）不是限流**：
  - 是站点某个服务一时不可用。吉林采集 11-27～12-01 的 5 次 observation_rate_limited 全省阻断全是它（吉林监工 12-01 核实：限流正则含“稍后再试”，误判；回复 124 已派吉林 Codex 改成 site_service_unavailable）。
  - 子进程按同一分类：`outcome=failed`、`business_status="5030"`、`reason="site_service_unavailable"`，不写全省 block。
  - 监听 2.119 起不管子进程把它归到哪一类，HTTP 200 + 5030 一律按已答复失败处理：同一单元 60 秒后再查，连续 5 次才停，停了 10 分钟后放回。
  - “访问频繁”一类，以及不带 5030 的“稍后再试”，照旧算限流。

### check：只读核对登录和页面

```
{"op": "check"}  →  {"session": "logged_in|auth_expired|unknown", "page": "ready|loading|missing", "detail": "..."}
```

收尾前，监听让子进程再跑一次 check，结果写进 status 带给采集侧。吉林空闲约 30 分钟会掉登录。

### close：收尾退出

```
{"op": "close"}  →  {"closed": true}
```

- 先确认在途请求为 0。页面停在原处，不关站点页，不动浏览器进程。然后断开 CDP，放掉 `.worker.lock` 和 `province_owner`，输出答复，退出码 0。
- 监听侧：close 有时限（`close_timeout_seconds`）。超时就对子进程组先 SIGTERM 再 SIGKILL。之后确认 `.worker.lock` 已经空闲，才写 `phase=standby`。没确认之前写 `phase=returning`、`lock_release_unconfirmed=true`。

### 致命情况

门禁永久关闭、挂接丢失时，子进程先回一行 `{"fatal": "<reason>", "category": "..."}`，按上面的收尾顺序放锁，然后以非 0 退出。监听记事件，这次借用提前结束。

## 子进程必须守的规矩

- 不写采集的 tasks、records、original，不消费身份。同一天第 1 页可以反复看：kind="watch" 不消费身份，`engine.request` 会自动带上 `watch_authorized`。
- **记账**：在生产实例账本里记 `kind="watch"` 的 attempts，计入 `production_requests`（charged=1）。
- **预算**：`production_budget` 只有一个累计数，不是小时预算。吉林没设每小时上限。“监听每小时最多借 20%”由 4d 协调器自己算，账本不会帮着拦。
- 只查第 1 页，不翻页、不导出。大表也只看第 1 页有没有数。
- 一次一笔，不并发。结果不明的不重发。
- 掉登录不自己重登，回 `category=auth`，由 fleet 或值守处理。子进程持有 `.worker.lock` 期间 fleet check-only 会被拒（`preflight: worker_running`，12-01 16:13 实测），借用期间掉登录了由谁重登，在 4d 方案信里定。

## 请求间隔

- `--response-interval` 由监听传入，最小 0.2 秒，只在子进程内存里覆盖，不改 `provinces/jilin/province.json`（采集照旧 1 秒）。
- 用户原话是去掉监听的请求间隔，监听配置 `jilin.json` 照此写 0.2 秒。
- 吉林监工查到：采集在 1 秒间隔下，吉林也出过 4 次 `observation_rate_limited` 全省阻断：11-27 03:34、11-28 12:22、11-29 12:30、11-30 01:23。12-01 把这个风险告诉用户后（同一账号、辽宁曾被挡 27 小时、吉林一次查询约 4 秒，0.2 秒只多查约两成），用户在选择卡上仍选“照原话 0.2 秒”。所以监听传 0.2；子进程自己的默认值仍写 1 秒，只有显式传参才更快。上线后一出 403/412/429，立即停下告诉用户。

## 监听侧（disclosure/watch 2.116 起，`disclosure_watch/jilin.py`）

- **`Observer` / `JilinTransport`**：
  - 管子进程：启动、`look`、`check`、`close`；
  - look 的超时 = 请求超时 + `look_extra_seconds`，超时就杀掉进程组，按 unknown 记；
  - 子进程答复的 403/412/429 或 `rate_limit` → `rate_limited` 拦停，`auth` / 401 → `auth_expired` 拦停，任何拦停都马上结束这一段、交还浏览器。
- **规格**：从吉林发布目录只读加载 `provinces/jilin/datasets/JL*.json` 里 status=enabled、period.kind=day、没移出、没有 alias_of 的日报（12-01 是 65 张），在内存里造成监听用的最小 DatasetSpec。
- **4d 借用**：
  - 平时 `phase=standby`、`attached=false`、`pmos_lock_held=false`，只持 `.watch.lock`，不起子进程、不连 9232；
  - control.json 里有 `lend_permit`（request_id、return_by），并且 `.worker.lock` 空闲时，才起子进程；
  - 运行中，status 里有 `attached=true`、`pmos_lock_held`、`observer_pid`、`observer_start_ticks`（/proc/<pid>/stat 第 22 字段）、`lend_request_id`、`return_by`；
  - 在 return_by 前 `lend_margin_seconds` 发 close，确认放锁后写 `standby` 和 `returned_request_id`。同一个许可不会用第二次。

## 待定（4d 方案信）

1. 借用期间掉登录由谁重登、怎么重登。
2. 采集侧“已断开 CDP”的确认信号，子进程挂接前要看。
3. **unknown 的处理已定：** 子进程回送 `outcome=unknown` 后，再回送
   `fatal=watch_unknown`，不写 `block.json`、不重发，按 close 顺序结束本次借用；
   监听侧将该单元标为待审。
4. D+1 能不能选：等 watch-serve 写好后实测。选一张零点首查就有数的预测类表（例如 JL233），在 D 当天下午查 D+1。
