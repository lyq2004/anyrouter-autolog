# AnyRouter 新版签到迁移

## 现场确认（2026-11-30，Asia/Shanghai）

在真实可见浏览器打开 [个人资料](https://anyrouter.top/profile)，点击 **每日签到 → 立即签到** 一次。实际请求为 `POST /api/user/checkin`，使用 `Authorization: Bearer …`。服务器返回 `success: true`、`checkin_date: 2026-11-30`、`quota_awarded: 12500000`。页面显示“已签到 / 今天 +$25”；刷新后确认余额净增加 **$25**，已用额度不变。修复文件不包含账号标识、原始余额或调查浏览器数据。

上午曾观察到签到关闭和旧接口 404，但网站随后更新；当前必须点击按钮，登录或查询余额本身不算签到。

## 为什么旧 Action 失效

- 新版签到路径是 `/api/user/checkin`，不再是 `/api/user/sign_in`。
- 旧 `session` Cookie 与 `new-api-user` 头不能完成新版管理接口鉴权。新页面先用 HttpOnly 刷新 Cookie 获取短期 Bearer，再执行签到。
- `new_api_refresh` 会轮换，`new_api_has_session` 只是标记；不能把固定刷新 Cookie、固定 JWT 或聊天 API Key 当作永久签到凭据。
- 原脚本还有早退返回二元组、宽松 JSON/HTML 误判和部分账号失败仍返回退出码 0 的问题，本次同步修复。

## 本地修复的行为

默认 AnyRouter 采用正常 **headful Chromium**、全新非持久化会话：进入 `/sign-in`，填写当前实际表单的用户名和密码，提交后以同源 `POST /api/user/login` 的 200 与布尔成功作为登录回执，进入 `/profile` 后再读取今日签到状态。

- 今日已签：必须 GET 成功，`checked_in_today` 为布尔 true，且有今日正额度记录；不再次点击，不计本轮新增奖励。
- 尚未签到：点击真实“立即签到”一次，严格验证同源 POST 的 HTTP 200、布尔成功、今日日期和正额度，再刷新核验今日记录与余额。
- 签到记录可能短暂落后于 POST 回执：此时只做有界次数的只读重读（最多 6 次、每次前等待 5 秒；首次状态读取最多 3 次，仅重试超时（包含响应正文读取）与临时 500/502/503/504；单个确认阶段含等待、导航、响应正文的总预算为 90 秒），绝不会再次点击。
- POST 超时或结果不确定：进行有界只读状态恢复（最多 6 次，单个确认阶段总预算 90 秒）；不重复点击，不把恢复确认冒认成本轮新增奖励。
- 403、验证码、MFA、登录失败、未知响应等：失败退出，不盲目重试或绕过防护。HTTP 403 表示请求被拒绝，可能是限流、WAF 或出口 IP/账号策略；HTTP 429 明确表示请求过多。脚本会报告 HTTP 状态，不从 403 武断推断密码错误或具体防护策略。同源浏览器账号按登录开始时间至少间隔 60 秒；一旦同源登录页面、登录 API、资料读取或签到响应返回 403/429，本轮该源后续账号跳过登录且仍计为失败，其它源继续。此间隔是保守节流策略，不保证解除站点封禁。

不保存/发布浏览器账号状态、Cookie、JWT、HAR 或登录截图；不在 Actions cache/artifacts/git 中保存刷新凭据。其它 legacy provider 保留原 Cookie/API User 通道。

## 部署到你的 GitHub 仓库

### 1. 将本地改动提交并推送

本次修复以本地 `main` 分支提交的形式交付；远程是否已更新请用 `git log`/`git status` 核对。GitHub Secret 与远程 Action 仍需你本人操作，交付过程没有写入任何 Secret。

### 2. 更新实际生效的 `ANYROUTER_ACCOUNTS` Secret

工作流使用 `production` environment。优先检查该环境的同名 Secret；如环境与仓库级都有同名项，环境项会覆盖仓库级项。

新版 AnyRouter 示例（全部是占位符）：

```json
[
  {
    "name": "AnyRouter 账号1",
    "provider": "anyrouter",
    "username": "你的用户名或邮箱",
    "password": "你的登录密码"
  }
]
```

新版不需要 `cookies` 或 `api_user`。密码只放 Secret，不提交到仓库，也不交给在线配置生成器。当前浏览器现场确认账号有密码登录能力，但没有获取或提交你的密码；GitHub 托管 runner 的真实密码登录仍需你更新 Secret 后验证。若仅使用第三方 OAuth 或需要交互验证，本版本不会自动绕过。

混合旧平台时，保留旧平台对象的 `provider`、`cookies`、`api_user`；不要把旧 Cookie 对象当作新版 AnyRouter 配置。

### 3. 清理旧的 `PROVIDERS` 覆盖

默认 AnyRouter 已内置新版配置。仅用官方域名时可删除不必要的旧 AnyRouter 覆盖；如果需要保留，使用：

```json
{
  "anyrouter": {
    "domain": "https://anyrouter.top",
    "checkin_mode": "browser",
    "login_path": "/sign-in",
    "sign_in_path": "/api/user/checkin",
    "checkin_page": "/profile",
    "checkin_timezone": "Asia/Shanghai"
  }
}
```

仅覆盖内置 provider 的域名时，其它默认字段会保留。不要设置 `sign_in_path: null` 来伪造新平台的签到成功。`Asia/Shanghai` 是当前业务日假设，可按实际服务端日切规则覆写；HTTP `Date` 的 GMT 是报文时区，不单独证明业务时区。Windows 通过新增 `tzdata` 依赖解析 IANA 时区，不使用 runner 本地 UTC 日期。

### 4. 手动运行一次并检查

在 Actions 选择自动签到工作流并 Run workflow。安全合成回归步骤不接收账号/通知 Secrets。正常新签到应有受验证的今日奖励；同日再运行只应确认已签且不新增奖励。任一账号失败或因同源封禁跳过会让整个 Action 非零退出；其它源继续处理。每日计划与串行并发组避免不必要的重复登录。不要连续手动重跑整个账号列表来处理 403/429，应先等待站点限制解除。

计划已由每 6 小时改为每天一次（UTC 01:00）：签到每天只需一次，而新版每个账号都要真实登录，频率越高越容易触发服务端 403 限流。首次部署还应验证下一业务日能重新登录、完成新的签到。GitHub IP 的防护限制、验证码、账号策略或后续页面变化仍可能使无人值守运行失败，不能仅凭本地页面或合成测试承诺远程 Action 已恢复。

## 2026-12-03：连续手动运行的失败修复

第一次账号 2–5 在签到后校验失败、第二次确认今日已签，是首次操作很可能已提交而状态读取失败的证据，不是密码失败的证据。旧代码把异常捕获放在重读循环外，第一次超时就会直接退出，后续次数根本不执行。本次将超时和临时 5xx 的处理放回循环内；无效 JSON、鉴权拒绝与其它明确错误不会反复重试。签到 POST 依旧最多提交一次。

新浏览器上下文禁用 Service Worker，并通过请求路由禁用浏览器 HTTP 缓存；同源用户信息和签到 GET 带 `Cache-Control: no-cache`，保留应用自身鉴权头，不提取或保存 token。缓存影响只是预防性处理，截图本身不能证明服务端或浏览器缓存是根因。失败日志区分 HTTP 状态、读取超时、合法状态尚未出现今日记录与无效响应/导航，不打印异常原文或响应正文。

当前本地回归与隔离模拟测试不能代替 GitHub runner 的真实验证；修复仍可能被站点的 WAF/IP 策略拒绝。

## 安全本地验证

```bash
uv sync --locked --default-index https://pypi.org/simple
uv run --locked --default-index https://pypi.org/simple playwright install chromium
uv run --locked --default-index https://pypi.org/simple pytest -p no:cacheprovider -o addopts= -q tests/test_checkin_regressions.py tests/test_config_migration.py tests/test_browser_checkin.py tests/test_checkin_cli.py
```

以上为合成测试，不发真实登录、签到或通知请求。现有通知测试可能读取本地环境/调用真实服务，未纳入这组验证。真实账号运行需你自行配置 Secret，避免在终端打印账号 JSON。

## 回退与边界

回退前检查工作树，撤销本次补丁和依赖锁变更即可还原本地代码；这不会撤销已经真实领取的 $25。回退旧版本也不会恢复新版站点已经废弃的旧接口。仅 Cookie 模式仍适用于 legacy provider，而不是新版 AnyRouter。
