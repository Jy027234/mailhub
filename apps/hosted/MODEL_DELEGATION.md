# 托管版按用户调用模型

托管版支持通过 Platform Core 为每次模型请求签发 Agentctl 用户短期凭据。桌面版不需要 Core SDK。已有的托管配置省略 `model.mode` 时仍使用原来的 OpenAI 兼容网关。启用委托后，所有已配置租户都使用委托模式。

## 部署

1. 在 Core 为每个试点企业开通 `mailhub`，给获准成员授予应用访问权、`mail.read` 和 `mail.connect`。发信权限另行管理。
2. 为每个企业创建独立的 `mailhub` 产品连接，适配器为 `mailhub-backend`。服务账号需要 `agentctl.token.exchange`，连接的作用域及操作白名单均需包含 `model_gateway.complete`。在 Agentctl 为相应企业、产品、适配器、用户和模型授予调用权限。
3. 使用包含 `zhiziagent-core-sdk==0.1.2` 的托管镜像。保留 `local-host/agentctl.lock.json` 锁定的嵌入式前台依赖。独立 Agentctl 服务需支持委托用户校验与撤权，验证过的接口为 b8 的 `POST /model-gateway/complete`。
4. 修改挂载到 `MAILHUB_HOSTED_CONFIG` 的私有 JSON。以下只列相关字段，其余字段保持原值。替换示例域名、各租户 ID、连接 ID、服务凭据和模型名。配置文件不做环境变量替换，凭据应由部署系统写入只读密钥挂载。

```json
{
  "core": "https://core.mailhub.internal",
  "tenants": {
    "tenant-a": {
      "connection_id": "connection-a",
      "service_token": "<tenant-a-service-token>"
    },
    "tenant-b": {
      "connection_id": "connection-b",
      "service_token": "<tenant-b-service-token>"
    }
  },
  "model": {
    "mode": "agentctl",
    "base_url": "https://agentctl.example.com",
    "model": "approved-model"
  }
}
```

`model.base_url` 为 Agentctl 服务根路径，客户端自动追加 `/model-gateway/complete`。托管入口要求两个服务均使用 HTTPS 和受信任证书。当前出站策略只允许公网上可路由的地址，另为 `core.mailhub.internal:443` 保留私网例外。内网部署可通过该受信任入口的独立路径转发到 Agentctl，保留请求路径后缀和 `X-Agentctl-Key`，禁止记录凭据和请求体。无需增加公开的 MailHub 模型代理端口。

### 使用内网代理

在独立测试网络先确认代理容器可以解析 `agentctl:8080`，且它是已通过委托主体检查的目标实例。仅在内部 `core.mailhub.internal` 的 TLS `server` 块中包含 [nginx-agentctl.inc](nginx-agentctl.inc)，保留原 Core 和解析服务的位置配置。片段使用 Docker 内置 DNS，其他运行环境需要相应的受信解析器。该文件不会由工作区镜像自动加载。

托管配置的 `core` 保持 `https://core.mailhub.internal`，`model.base_url` 设为 `https://core.mailhub.internal/agentctl`。片段仅转发 `POST /agentctl/model-gateway/complete`，后端收到 `/model-gateway/complete`。它传递模型短期凭据，移除 Cookie、服务凭据和浏览器授权头。不要把此片段放进公网入口，也不要扩大工作区的私网访问范围。

切换前检查 `nginx -t`，验证缺少凭据返回 401，其他 Agentctl 路径返回 404，拒绝错误主体，原 Core 身份路由保持可用。验证两名测试用户成功后再安排正式变更。回退时先暂停试点的模型操作，再还原代理和托管配置，禁止默默回退到共享密钥。

## 权限和失败行为

- 只能从服务端已验证的工作区获得用户和租户。后台任务需在线有效会话，或用户明确同意离线运行且 Core 仍确认其访问权。
- 每次调用及重试均向 Core 的 `/integration-connections/{connection_id}/agentctl-token` 申请新凭据。只发送连接凭据、主体、操作、作用域和跟踪 ID。模型消息只发往 Agentctl。模型请求携带用户短期凭据，顶层及 `product_context` 的调用人、租户、产品、适配器、操作和跟踪 ID 一致。
- 委托配置不接受 `api_key` 或 `model.tenant_id`，不同租户不能共享连接或服务凭据。配置错误、权限缺失、换证失败或模型服务异常时，不使用静态密钥、旧模型配置或服务身份重试。原有本地规则降级保持不变。
- 委托模式只允许浏览器读取模型配置和发起健康检查。原有工作区自定义网关与用途分配保留在本地存储中但不生效。回退到历史部署配置前请复核这些配置，避免重新启用过期网关。

## 验收

使用两名合成成员登录同一企业，分别调用 `POST /api/workspace/gateway/check`，检查返回的 `status` 为 `ready`。仅凭 HTTP 200 无法判断模型是否可用。核对 Agentctl 审计中的两名调用人及各自的委托凭据。撤销其中一人的应用授权，确认该成员请求返回 403、无签发和模型调用，另一成员仍正常。恢复授权后用原会话重试。离线同意在临时停权后仍保留，如需撤销同意应单独关闭。

仓库根目录下将 `apps/hosted`、`local-host`、`packages/mailhub/src` 加入 Python 搜索路径，使用上述 SDK 和锁定的前台依赖执行 `python -m pytest -q apps/hosted`。测试使用合成 HTTP 响应，无需实际邮箱。

### 隔离环境收发验收

1. 在实际运行工作区的网络中解析测试邮箱的 IMAP、SMTP 域名，检查所有返回地址符合出站策略，并验证 TLS 主机名。若代理 DNS 返回 `198.18.0.0/15` 等非公网地址，先配置可信解析。不要放宽出站校验、关闭 TLS 验证或把一次解析的 IP 固化到部署配置。
2. 仅给发信测试用户授予 `mail.execute`。用专用测试邮箱自发自收一封带随机标记的纯文本信，确认另一用户看不到账号和草稿。发送前记录该草稿的完整 Message-ID 和一次性发送状态，禁止发送结果不明时自动重发。
3. 分别检查 SMTP 接受状态、已发送副本和收件箱。对收件箱使用只读选择，按完整 Message-ID 搜索，保留尖括号。部分服务商按主题或去掉尖括号搜索会返回空。校验 UIDVALIDITY，仅用 BODY.PEEK 读取匹配的信件，核对信头、正文及随机标记。报告只留去标识化结果。
4. 登出后立即结束隔离服务，确认工作区清理和服务退出均完成。收回临时权限，不改动其他用户授权或原有邮件。
