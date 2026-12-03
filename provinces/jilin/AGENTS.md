硬性规则：
- 账号：不读、不打印、不提交账号密码、cookie、token、浏览器 profile。登录一律由用户本人在浏览器里完成，你不输入密码，也不处理验证码。
- 网站访问：
  - 浏览器里只保留一个该站点的标签页，不要多开。
  - 每次只发一个请求。两个请求之间的间隔至少是该省 province.json 里写的值，没写就按 5 秒。
  - 每发一个请求前，先把这次请求记进台账或操作日志。
  - 遇到以下情况立刻停下来报告：401、403、412、429、跳回登录页、出现验证码、出现"访问频繁"之类的提示。
  - 失败或说不清结果的请求，不许自动重发，必须先问用户。
- 加密和签名：不去逆向推算加密参数、签名或请求头，一律调用页面自带的组件或函数（component / native 方式）。
- 原始文件：网站返回的原件按 SHA256 存到数据目录，不进 Git。测试夹具要脱敏，并且注明是夹具。
- 公开仓库：Git 里不放截图、真实机组 ID、企业名称、人名或任何原始数据。这个仓库会同步到 GitHub 公开镜像。
- 其他省：不改其他省的代码、规格和行为；不放开命令行里对其他省的限制。
- 审批：需要用户批准的动作，要带上用户原话的 --approval，原话会写进台账。
- 补充（mzz）：陕西在 mzz 上的浏览器、代理、显示、VNC、目录和 systemd 单元一律不碰。黑龙江、天津分到的端口和目录也不占用。

## 工作约定

- 本分支只改 pmos/provinces/jilin/、pmos/pmos/adapters/jilin.py、pmos/docs/JILIN_ADAPTATION.md、pmos/tests/test_jilin_*.py。
- 公共代码一律不改，需要时报给监工。
- 公共门禁合进来之前，不做任何网站动作。
- mzz 上用共用虚拟环境 /home/mzz/.venvs/pmos-py315，不装、不升级包。
- 服务单元写 UMask=0077，数据目录权限 0700；浏览器/VNC 的启动脚本和 systemd 单元由 fleet-design 会话在公共代码中提供，本分支不写。
- 吉林的资源：显示 :5、CDP 9232、VNC 5905（Mac 本地转发 15905），profile ~/pmos-browser/jilin，数据目录 /home/mzz/pmos-data/jilin/。
- mzz 直连吉林站点，不配置代理。
- 浏览器、VNC 和登录全由 fleet 负责；当前由用户在 VNC 里手动登录，fleet 的 --login-only 已接好但锁着（sms_unconfigured），解锁由用户和 fleet 会话决定。
- 本省适配不碰登录、滑块和验证码，只用 fleet login jilin --check-only 查看登录状态；检查在 PMOS 侦察挂接前按相应授权执行。
- 第一次手动登录时，fleet 浏览器单元没有起始页，Chrome 起来是空白页，用户要在 VNC 的 Chrome 地址栏输入站点地址。
- 以后每次提交说明都用中文。
- candidate 从捕获请求生成规格时，body 和 query 可能带真实机组名、企业名或 ID；规格进 Git 前必须逐项检查 request.body、request.query、scopes、name、source 及其他引用字段，真实选项值和映射只放数据目录，提交的 scopes 使用脱敏标识，详见 pmos/docs/NEW_PROVINCE_GATE.md「规格进入 Git 前的检查」。
