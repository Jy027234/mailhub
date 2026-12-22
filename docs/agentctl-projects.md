# 用 Agentctl 查询 MailHub 项目

本机宿主现锁定 [0.3.0b10+e7.1](../local-host/agentctl.lock.json)。[OPS 项目交接](ops-project-handoff.md)使用独立的服务鉴权，下面的 Agentctl 查询清单不授予转单或起草权限。

本次适配按本机 Agentctl Core 0.3.0b6 验证。项目清单位于 [deployment/agentctl.capabilities.yaml](../deployment/agentctl.capabilities.yaml)，使用 `agentctl.product_capabilities.v1`。随清单部署同目录的 [Python 处理器](../deployment/mailhub_agentctl_handlers.py)。已存在的邮件处理函数仍可供原有绑定调用，新清单只注册下表两项。

| 能力 | 参数 | 返回内容 |
| --- | --- | --- |
| `mailhub.projects.list` | 无 | 调用者能查看的项目编号、名称和是否有审阅权限 |
| `mailhub.projects.report` | `code` 为大写项目编号，`period` 选 `day`、`week` 或 `all`，默认 `week` | 已确认的进展、负责人、计划日期、风险和覆盖情况 |

报告按北京时间统计。若 `coverage.incomplete` 为真，应向用户保留覆盖不完整提示。即使调用者有审阅权限，处理器也会剔除待审事项、历史记录、证据原文和邮件标识。审批请在 MailHub 工作台完成。当前调用契约中的执行许可无法单独证明具体变更已经过人工审批。项目清单不提供发信、配置、原件或审批操作。

## 连接和授权

- 在可信的 Agentctl 运行进程中设置 `MAILHUB_HOST_BASE_URL`，本机宿主通常为 `http://127.0.0.1:8090`。远端连接须使用 HTTPS。项目调用直接访问配置的宿主，禁用代理和重定向。
- 经运行环境的密钥管理机制注入与宿主匹配的 `MAILHUB_HOST_SERVICE_TOKEN`。此服务令牌至少 32 个字符，独立于原有邮件 API 的 `MAILHUB_API_AUTH_TOKEN`。请勿将服务令牌写入清单、提示或客户端。
- 在运行配置的 `product_integration.capability_manifests` 中登记清单路径。仅向获准的调用者授予 `mailhub.projects.read`。Frontdesk 调用还需要 `frontdesk.message`，在 `read_assist` 和 `continuous_assist` 下还需要 `frontdesk.action`。
- Agentctl 在处理器执行前检查作用域。处理器只接受治理层写入的 `metadata.tenant_id` 和 `metadata.actor_user_id`，分别映射到 `X-MailHub-Tenant` 和 `X-MailHub-Subject`。本机仅支持 `b4-tenant`，项目配置中的读者或审阅者名单还须包含该用户。禁止直接对外暴露处理器或让调用方自行构造治理元数据。
- 两项查询均要求 `trace_id` 和 `idempotency_key`，转发为 `X-Trace-Id` 和 `Idempotency-Key` 并返回调用证据。重复查询不会产生写入，结果以宿主当前已确认状态为准。

## 离线验收

在仓库根目录使用匹配版本的 `agentctl` 和 pytest。以下命令不会切换现有运行配置。

```powershell
agentctl integration validate --manifest deployment/agentctl.capabilities.yaml --tenant b4-tenant --json
python -m pytest -q -s deployment/tests
```

集成测试只在临时目录创建配置和 SQLite 库，并用临时服务令牌访问回环地址的模拟宿主。它调用真实 CLI，依次校验清单、执行两次隔离登记、运行 doctor，并分别对项目列表和报告运行确定性 smoke。没有安装 CLI 时，pytest 会跳过该集成测试，此时不能视为已验证 Agentctl 接入。源码版运行时和未配置模型会触发 doctor 警告。

这组检查不调用真实大模型、邮箱或已部署的宿主。正式接入仍须在目标环境单独核对身份、项目名单、密钥和模型选择效果。真实模型选择测试 `selection-smoke` 可能计费，未包含在离线验收中。
