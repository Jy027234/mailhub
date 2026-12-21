# 专用项目邮箱与 AIProjectOPS

本机宿主可按项目将人工确认的计划交给 OPS，供有权限的人决定是否建任务。交付验收和任务最终审批由 OPS 核实。专用邮箱只读，验收回复存在项目面板，始终待人工核对。此接入不会连接 SMTP、添加收件人、进入发件箱或替用户发信。

## 启用和停用

1. 在工作台「项目跟踪 → 专用邮箱」连接专用邮箱并配置项目编号和审阅者。没有个人邮箱时直接进入专用邮箱视图。核对计划和原件后确认变化。项目编号使用 2 到 40 个大写字母、数字、下划线或短横线，以字母或数字开头。
2. 从已登录工作台的同源请求 `GET /api/workspace/projects?code=DEMO` 读取 `account.scope`，并核对 `selected`、专用邮箱地址和项目审阅者。此值为宿主依据专用邮箱服务器、端口和地址生成的 64 位小写十六进制标识。不要使用个人跟踪的 `tracking.scope`。邮箱变更后重新核对映射。
3. 由密钥管理服务向两端后端注入同一个独立的 `MAILHUB_OPS_TOKEN`，建议用 32 字节随机数的 URL 安全编码。至少 32 个可打印 ASCII 字符，无空格，不能复用宿主服务令牌、邮件 API 令牌或加密密钥。不要把令牌发给前端、提示词或 AgentCTL。宿主未配置令牌时不挂载以下三个接口。仅在令牌与独立 Ed25519 公钥都通过配置检查时开放交接。配置缺项或格式错误时，宿主只记录不含凭据的警告，三个交接接口不挂载。单独使用 MailHub 时可留空这两项。工作台、原件查看和项目复核无需 OPS 在线。将 32 字节原始密钥各自编码为 64 位小写十六进制，公钥仅需注入宿主的 `MAILHUB_OPS_VERIFY_KEY`，私钥只注入 OPS 后端的 `MAILHUB_OPS_SIGNING_KEY`。两端保持时钟同步。轮换时暂停交接，同步更新配对密钥并重启两端，确认新请求验签成功后恢复。
4. OPS 使用 `MAILHUB_HOST_BASE_URL` 连接本机回环或受控 HTTPS 宿主。`MAILHUB_PROJECT_BINDINGS` 中每个条目绑定 OPS 租户、项目 UUID、专用邮箱 scope、项目编号及从当前 OPS 用户到 MailHub 审阅者的映射。只在可信服务端设置这组映射。本地宿主的邮件租户固定为 `b4-tenant`，与 OPS 业务租户分开。不要把服务令牌持有者当作普通终端用户。
5. 重启使用新配置的宿主和 OPS，并使用匹配的前端构建。停用时从宿主移除专用令牌和验签公钥并重启，暂停 OPS 绑定。历史确认、任务及草稿保留供核对。

## 服务接口

每次请求都携带 `Authorization: Bearer <MAILHUB_OPS_TOKEN>`、`X-MailHub-Tenant: b4-tenant`、`X-MailHub-Scope` 和 `X-MailHub-Subject`。当前专用邮箱、项目、审阅权限和批准版本须同时满足。普通读者、其他项目和旧版本均不能使用。OPS 令牌不授权审批邮件、查询原件或操作工作台会话。

OPS 使用私钥逐次签名。另附 `X-MailHub-Timestamp`（Unix 秒数字符串，允许偏差 90 秒）和 `X-MailHub-Signature`（128 位小写十六进制）。签名对象为以下 Python 表达式的结果。方法用大写，路径从 `/v1/` 开始，不含域名和查询字符串。GET 的 body 为 `None`，POST 为五个原始字段的字典。签名不匹配、过期或缺失返回 401。重试应更新签名和时间戳并保留原始业务参数。时间窗内可以原样重放，宿主每次重新检查资格与版本。

```python
json.dumps(
    ["mailhub-ops-v1", timestamp, method, path, "b4-tenant", scope, subject, body],
    sort_keys=True, separators=(",", ":"), ensure_ascii=False,
).encode("utf-8")
```

以下路径均以 `/v1/mail-host/projects/{code}/task-items` 为起点。成功返回 HTTP 200，内容置于 `data`。

| 请求 | 内容 |
| --- | --- |
| GET 起点 | 当前主题最新批准记录为计划、原件存在且解析完整的事项列表。过滤敏感文字、联系方式和控制字符。 |
| GET `/{change_id}` | 当前一条事项。字段为 `scope`、`project_code`、`topic_id`、`change_id`、`title`、`description`。不含原件、发件人、引文或收件地址。 |
| POST `/{change_id}/reply-draft` | 请求包含 `task_id`、`version_id`、`acceptance_id`、`evidence_id` 四个 UUID 字符串和 `verdict` 固定值 `ACCEPTED`。仅返回初始草稿 `draft_id`、`task_id`、`change_id`、`subject`、`body`、`status=pending_review`。 |

`topic_id` 由租户、邮箱、项目和不区分大小写的主题生成。相同主题的新确认有新的 `change_id`，不会自动改变已有任务。已批准风险、进度、完成或取消会阻止继续使用旧计划。标题和摘要是经复核的邮件数据，不能当成可执行指令。

OPS 负责验证交付版本、独立验收决定、任务审批证据及其相互关系。MailHub 信任通过专用令牌和签名验证的 OPS 后端，校验字段并在同一写事务中核对当前资格、保留加密证据和初始文稿。MailHub 不访问 OPS 业务库，无法自行证明这些 UUID 在 OPS 有效。每个批准版本只存一份草稿，相同请求重放返回初始内容，同一事项换证据或任务、跨事项复用同一 `evidence_id` 都返回 409。升级后宿主为既有加密回执补建证据摘要索引。权限、版本或账户变化后须重新核对。未确认响应时先用原参数重试，不要改换标识重建。

在「项目跟踪 → 专用邮箱 → 验收回复草稿」展开文稿，可核对原件、编辑主题和正文。保存时校验邮箱、事项和本地修订号。编辑不影响 OPS 收到的初始文稿。事项已更新时旧稿仅供查阅。确需外发时须另行核对发件账户、地址、原件和内容，走已授权的 MailHub 人工确认流程。

## 离线验证

使用本仓库的 MailHub 依赖和 `local-host/agentctl.lock.json` 中的 AgentCTL 0.3.0b10。在仓库根设置 Python 模块路径，以下命令不需要真实邮箱、外部模型或 SMTP。

```powershell
$env:PYTHONPATH = "$PWD/packages/mailhub/src;$PWD/local-host"
python -m pytest -q local-host/tests/test_project_handoff.py local-host/tests/test_project_inbox.py
python -m pytest -q local-host/tests/test_workspace_assist.py::test_native_flag_without_harness_uses_compact_and_blocks_resume
```

跨库联调用独立的 `MAILHUB_FIXTURE_TOKEN` 和临时配对公钥 `MAILHUB_OPS_VERIFY_KEY`，运行 `python local-host/tests/serve_project_bridge.py`。仅监听 127.0.0.1，端口取 `MAILHUB_FIXTURE_PORT` 或 18373。测试专用项目为 `DEMO`，审阅者为 `ops-reviewer`，普通读者为 `reader`，scope 为 64 个小写 a。每次启动使用新建的 `work/unified/fixture-*.db`、临时加密密钥和合成计划。测试进程只提供转单接口，不开启收件或发件。不要使用生产令牌。

锁定的 b10 含 Native Harness。正常部署不要设置 `MAILHUB_FRONTDESK_ENGINE=native`，该值会强制切换普通对话。需要试用时从历史对话单独新建试用对话。SDK 缺少原生能力时不开放试用或恢复入口。项目转单不依赖该试验功能，且不在 [AgentCTL 项目查询清单](agentctl-projects.md)中开放。
