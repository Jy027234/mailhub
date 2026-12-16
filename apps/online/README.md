# MailHub 线上试点接入

邀请制工作台支持平台登录、凭邀请注册与入企、动态验证码和组织切换。基础部署可翻页、搜索当前用户已同步的邮件头。同步组件支持自助绑定、正文和附件查看、下载原件。模型组件支持主题简报、自定义分组和新邮件草稿。两项都启用后可以就单封邮件提问、起草回复或转发说明，使用个人记忆、项目跟踪和日程提醒。发送、组织共享和 ParseCore 识别默认关闭。Windows 工作台的 SQLite、密钥和个人数据不会自动迁入。不要将本机工作台、数据库或内部 MailHub API 的端口映射到公网。

首次上线请按[试点验收单](PILOT.md)逐项验证。配套 Core 代码在 [codex/mailhub-pilot](https://github.com/Jy027234/zhiziagent-platform-core/tree/codex/mailhub-pilot)。

## 部署前

1. 使用带有邀请制示例的 Platform Core，在 Core 管理端依照 `examples/invited_product/mailhub.json` 注册 `mailhub`，换成实际受信任的域名，保留 `grant_mode=explicit`。开通组织模块后，给受邀成员单独授权。内置的 `mail` 模块不能代替 `mailhub`。使用逐请求核对当前角色、成员及模块授权的 Core 版本。上线前在目标环境复验撤权生效时间。
2. 为试点准备独立的 MailHub PostgreSQL 数据库。使用迁移账号执行 `packages/mailhub/scripts/apply_migrations.py`，数据库地址由受控环境变量 `MAILHUB_DATABASE_URL` 提供。先预览迁移，已有库先备份。迁移和运行使用同一构建版本的 SQL 文件。
3. 为线上服务单独创建无继承、无表所有权、无超级权限、无 BYPASSRLS 的登录角色。保留租户行级隔离策略。除连接及目标 schema 使用权，给该角色以下读取权限。运行账号不得拥有表写入权限。切换到该角色的连接串后再启动服务。

```sql
GRANT SELECT ON mail_connections TO online_reader;
GRANT SELECT (message_id, tenant_id, connection_id, subject, sender_address,
              received_at, is_read, attachment_count, recipient_addresses)
ON mail_messages TO online_reader;
```

## 构建和运行

从 MailHub 仓库根目录执行。需要 Docker Compose、BuildKit 及经过核验的 Core SDK 0.1.2 源码。构建默认查找同级仓库的 `zhiziagent-platform-core/sdk`，也可用 `MAILHUB_CORE_SDK_DIR` 指定 SDK 目录。只挂入 SDK 目录，避免带入平台运行数据。构建时会访问 Python 包源。

| 变量 | 配置 |
| --- | --- |
| `MAILHUB_CORE_URL` | 容器可访问、证书受信任的 Core HTTPS 源站，不含路径或凭据 |
| `MAILHUB_PUBLIC_ORIGIN` | 浏览器访问 MailHub 的 HTTPS 源站，须与实际 Origin 一致 |
| `MAILHUB_PILOT_TENANTS` | 逗号分隔的受邀组织 ID，个人空间也要显式列入，不支持通配符 |
| `MAILHUB_DATABASE_URL` | 受限角色的 `postgresql+asyncpg://` 连接串，由部署环境注入，远程数据库使用经过验证的 TLS |
| `MAILHUB_ONLINE_PORT` | 可选，本机监听端口默认 8190 |

不要在仓库、镜像或日志中保存令牌与数据库密码。Compose 会将运行变量传给容器，限制 Docker 管理权限。配置完成后执行以下命令。

```powershell
docker build -t mailhub-api:online-base packages/mailhub
docker compose -f apps/online/compose.yaml config --quiet
docker compose -f apps/online/compose.yaml build online
docker compose -f apps/online/compose.yaml up -d --no-build --pull never --wait
```

Compose 仅绑定回环地址。为 MailHub 使用独立域名，在 HTTPS 反向代理转发 `/`、`/workspace/`、`/static/` 和下列业务接口，保留原始 Origin、Cookie 和自定义请求头。在入口限制请求大小和频率，禁用缓存，避免记录密码、Cookie、邀请 URL、Core 内部邀请路径和邮件信息。保活与就绪探针留在内部。停止试点可执行 `docker compose -f apps/online/compose.yaml down`，外部数据库不受影响。

| GET 路径 | 预期结果 |
| --- | --- |
| `/healthz` | 进程存活返回 200 |
| `/readyz` | Core 就绪、两张表的必要列可读、行级隔离生效且角色无写权限时返回 200 |
| `/v1/account` | 浏览器当前登录人、组织、试点空间列表和模块准入状态 |
| `/v1/session` | 经 Core 校验的用户 ID、当前租户 ID 及角色 |
| `/v1/mail/connections` | 额外检查 `mail.read` 或覆盖它的权限，仅返回本人的连接 ID、邮箱地址、服务商和状态 |
| `/v1/mail/messages` | 相同读取权限，按接收时间倒序，每页 50 封。支持 page、connection_id、q（主题或发件人）及 locate（目标邮件 UUID 所在页） |
| `/v1/mail/messages/{id}` 与 `/v1/mail/messages/{id}/original` | 仅登录会话，按需只读获取在线绑定邮件的正文、附件节选或完整 EML |

首页使用 `POST /v1/auth/login`、`/v1/auth/invite`、`/v1/auth/switch` 和 `/v1/auth/logout`。新用户在登录页选择“凭邀请加入”，粘贴 Core HTTPS 邀请链接或邀请码。加入组织后需管理员单独授予产品权限。退出仅销毁本次 MailHub 会话。浏览器使用 Secure、HttpOnly、SameSite=Strict 的会话 Cookie，平台令牌仅驻留服务进程。会话寿命取 Core 期限和 8 小时的较小值，最多 1024 个会话。试点使用单进程单副本，重启需重新登录。

浏览器写请求必须来自受信源站，使用 JSON 并带 `X-MailHub-Client: workspace`。切换、退出和邮件请求还需使用当前会话的 `X-MailHub-Session`。原有只读接口也支持独立的 Core 用户 Bearer，不与 Cookie 混用。每次读取前向 Core 核验用户身份。401 表示身份无效，403 表示未授权，409 表示会话或数据变更，428 需补充动态验证码，503 表示依赖不可用。

## 绑定邮箱与增量收件

基础部署可保持只读。开通用户绑定时，保留原有只读连接，另在同一个数据库创建独立的 `mailhub_sync` 登录角色，设为 NOINHERIT、NOSUPERUSER、NOBYPASSRLS，不授表所有权或其他角色。由管理员安全设置其口令，赋予目标库连接和 schema 使用权。完成 23 项基础迁移后，用表所有者执行以下命令。脚本可重复执行，升级也要重跑 sync.sql 以补齐读取邮件详情所需的列权限。不要让在线进程使用迁移角色。

```powershell
psql -v ON_ERROR_STOP=1 -f apps/online/sync.sql
psql -v ON_ERROR_STOP=1 -f apps/online/assistant.sql
psql -v ON_ERROR_STOP=1 -f apps/online/offline.sql
psql -v ON_ERROR_STOP=1 -f apps/online/shared.sql
psql -v ON_ERROR_STOP=1 -f apps/online/outbox.sql
```

设置 `MAILHUB_SYNC_SECRET_FILE` 指向仓库以外的受保护 JSON 文件。生成一个新的 32 字节随机密钥，使用标准 Base64 编码并安全备份。使用密码管理工具保存凭据。以下占位值不能直接使用。

```json
{
  "database_url": "postgresql+asyncpg://mailhub_sync:ENCODED_PASSWORD@HOST/DB",
  "encryption_key": "BASE64_OF_RANDOM_32_BYTES",
  "netease_domains": ["company.example"]
}
```

将 `netease_domains` 改为已确认使用网易企业邮的域名，或填空数组。企业域名固定连接 `imap.qiye.163.com:993`，个人邮箱按 MailHub 内置域名规则解析。网页不接收任意主机或端口。实际服务商还须启用 IMAP 并支持授权码。

构建、启动和停止均在基础配置后增加 `-f apps/online/compose.sync.yaml`。有 `mail.read` 及 `mail.connect` 权限的用户登录后在邮件页选择「绑定邮箱」，填写邮箱和 IMAP 授权码。绑定及重新授权使用 `POST /v1/mail/bind`，同步与解绑使用 `POST /v1/mail/sync` 和 `POST /v1/mail/disconnect`。

- 只读收件箱，以 UIDVALIDITY 和 UID 去重，每轮最多拉取 500 封尚未同步的邮件头，优先最新邮件。服务器可见范围变化后可补查历史。远端删除、旗标和已读状态不做镜像，收件人、附件数量及已读信息未知时不推断。
- 每轮结束后等待 5 分钟再检查，按组织与用户合并多次登录，最多并行处理四个用户。默认仅登录会话有效时运行。若报告总数高于 IMAP 可见数，请在服务商处核实客户端收取范围。已同步的邮件头总数也可能因历史留存而不同。
- 个人可在「我的邮箱」中开启或撤销 7 天离线同步（`GET/POST /v1/offline`）。仅保存授权编号、组织、用户及有效期，不保存用户会话。授权期间退出、切换组织或服务重启不影响后台收件。仅用户另外开启项目跟踪时才会自动分析新增主题。向同租户 Core 连接的 `POST /integration-connections/{connection_id}/mailhub-access` 复核用户、授权和 mail.read、mail.connect。需要部署带此接口的 Core，批准 agentctl.token.exchange 和 model_gateway.complete。复核失败停止该轮，授权过期或撤销后无会话时停止工作。
- 邮件详情通过 IMAP PEEK 获取，邮件上限 25 MiB，HTML 转纯文本，不执行脚本或加载远程图片。解析子进程限时 12 秒，Linux 地址空间上限 512 MiB。正文和附件文本分别最多 10 万字符。按需开通 [ParseCore 识别](OCR.md)后可对单个 PNG、JPEG 和 PDF 提取文字。原件含未经处理的附件，下载后应谨慎打开。正文、附件和单封问答不写入工作台数据库。

## 发信与提醒

在同步配置中将指定组织 ID 放入 `sending_tenants` 数组，只有具备 `mail.read` 与 `mail.execute` 的用户能发送。普通成员默认没有执行权限。建议单独配置最小权限角色。使用已绑定的个人邮箱，支持单收件人纯文本邮件、回复原发件人、转发正文。转发不附带原附件。SMTP 授权与 IMAP 使用同一份授权码，需在邮箱服务商处开通 SMTP。

点击「预览邮件」时服务端固定信封与内容，有效期 5 分钟。只有在当前会话点击「确认发送」才会尝试投递。每个预览最多提交一次。数据库保存本人的操作编号、连接、动作、时间和结果，不存正文及收件人。页面展示近期 30 条记录。服务器接受不等于已送达，结果未知时核对邮箱，服务不会自动重试。撤回试点权限时从配置移除组织并重建容器，在 Core 撤销用户执行权限。

项目提醒可以导出为 ICS 文件，包含事项名称、到期时间和提前 24 小时的提醒。用户导入自己的日历应用后，由日历应用决定是否显示通知。导出是一次性的，工作台后续修改、删除不会同步到已导出的日历。
- 网络错误在复核权限后重试一次，仍失败留到下一轮。授权失败需重新授权。解绑清除保存的授权码，历史邮件头仍在库内但不再展示。重新激活或 UIDVALIDITY 换代会重新建立邮件投影。
- 邮件头和同步计数保存在 PostgreSQL，依赖访问控制与数据库及备份加密。授权码和个人助手状态分别用 HKDF 派生密钥及 AES-GCM 加密，绑定组织和用户。丢失密钥会导致无法解密，恢复时须使用配套密钥。停用功能时撤下对应 Compose 叠加配置并重建容器，数据库记录保留。

## Agentctl、Frontdesk 和项目跟踪

默认关闭。依照 Core 的 `docs/invited-product-integration.md` 在目标组织批准产品连接、模型使用权和 `model_gateway.complete`。同步和模型同时启用时，需选择获准处理邮件正文及附件的模型。按下列格式将真实配置保存在仓库外的受保护 JSON 文件中，确保容器内非特权用户可读取所挂载的 secret。配置修改后重建容器。

```json
{"url":"https://agentctl.example.org","tenants":{"TENANT_ID":{"connection_id":"CONNECTION_ID","service_token":"SERVICE_TOKEN"}}}
```

设置 `MAILHUB_AGENTCTL_SECRET_FILE` 为该文件的绝对路径，`MAILHUB_AGENTCTL_RELEASE_DIR` 为已校验的 Agentctl 0.3.0b8 发布目录。构建与启动均叠加 `-f apps/online/compose.yaml -f apps/online/compose.agentctl.yaml`。构建按固定 SHA-256 校验 wheel。不要把 token 放进构建参数。

用户主动点击后，`POST /v1/mail/digest` 和 `/v1/mail/organize` 仅使用本页最多 50 封主题。整理允许提供筛选要求，分组只接受实际选中且不重复的邮件编号。新邮件草稿使用 `/v1/mail/compose`。单封问答、回复与转发说明使用 `/v1/mail/consult`，提交问题、邮件主题、正文前 6000 字及前 5 个可提取文字的附件各 2000 字。规则处理无法保证去除全部敏感信息，启用前需确认组织允许向模型提供这些内容。不得在入口日志中记录搜索参数、问题或邮件内容。模型请求超时 85 秒，建议反向代理为详情咨询预留至少 150 秒。已签发的短期凭据可能持续有效至过期，返回结果前会再次检查授权。

完整试点构建与启动使用三个配置文件。先构建基础镜像，再执行以下命令。

```powershell
docker compose -f apps/online/compose.yaml -f apps/online/compose.sync.yaml -f apps/online/compose.agentctl.yaml config --quiet
docker compose -f apps/online/compose.yaml -f apps/online/compose.sync.yaml -f apps/online/compose.agentctl.yaml up -d --build --pull never --wait
```

浏览器通过 `GET /v1/assistant` 获取个人状态。通过 `POST /v1/assistant` 提问、添加或删除记忆、清空对话、整理项目、开启或暂停跟踪。Frontdesk 只读作答，当前用户最近 50 封邮件的主题、问题及相关对话、记忆和项目信息经规则处理后可能发给模型，仍可能包含敏感信息。保存记忆需本人主动添加。最多保留 50 条记忆、20 轮聊天和 50 个项目。清空对话保留记忆及项目。

项目跟踪默认关闭，开启后按主题线索合并进展、待核对事项和来源。仅处理最新 50 封中的新增主题，最多记住 1000 个已处理编号。短期大量来信可能超出分析窗口。模型解读须核对原件，来源校验仅验证引用对应可见记录。没有明确待办时允许为空。来源失效后隐藏相关项目及对话，后续保存时移除相应状态。

项目交叉复核由两次独立的 Frontdesk 调用分别分析进展和风险，使用同一组最多 50 封来源主题。个人日程按浏览器本地时间录入，转成 UTC 加密保存，最多 100 条。工作台提示 24 小时内到期和已逾期事项，不向第三方推送。

组织共享默认关闭。只有在同步配置 JSON 的 `sharing_tenants` 数组内列出组织 ID 才启用。用户确认预览后，同组织获准读取 MailHub 邮件的成员能看到该项目名、摘要和待办。快照独立加密，不含原件、来源 ID、日程或记忆。每人最多 20 个，每组织最多 100 个。作者可撤回，重新共享同一项目会覆盖并续期。来源变更或解绑不撤销已发布快照。7 天后停止展示，过期密文仍在库内，部署方需安排留存清理。

## 回归

安装 MailHub 的 dev、postgres 依赖与 Core SDK 后运行 `python -m pytest -q apps/online/test_online.py`。跨库测试另需安装 Core 开发依赖，使用 Core 源码与对应邀请示例。测试进程在内存中启动 Core，直接写入合成组织及模块授权记录。测试覆盖注册、邀请、二次验证、切换、退出和撤权。安装 `packages/mailhub/ui` 锁定的 Playwright 依赖及 Chrome 后，设置 `MAILHUB_CHECK_BROWSER=1` 可增加真实浏览器交互检查，使用 ASGI 测试传输和替代模型结果，无需发布监听端口。

在本机准备一次性 PostgreSQL 库 `mailhub_online_check`，按上文完成迁移与角色授权。将 `MAILHUB_CHECK_OWNER_URL` 和 `MAILHUB_CHECK_URL` 分别设为该测试库的管理员和只读连接串，限定主机 `127.0.0.1`。测试会写入合成连接记录，结束后丢弃该临时库。未提供只读连接串时跨库测试跳过。

另需安装 cryptography 46.0.7。验证绑定、加密、换代和完整网页流程时，配置 `MAILHUB_CHECK_SYNC_URL` 指向同一临时库的 `mailhub_sync` 角色。以下示例使用本机安装器已验证的 b8 依赖目录。

```powershell
$env:PYTHONPATH = "apps/online;packages/mailhub/src;../zhiziagent-platform-core/sdk/src;../zhiziagent-platform-core/src;local-host/data/runtime/agentctl-0.3.0b8"
python -m pytest -q apps/online
```
