# MailHub 本机工作台与参考宿主

[安装、升级与离线部署](INSTALL.md) · [工作台操作与数据边界](../docs/workspace-upgrade.md) · [用 WorkBuddy 和微信查询线上工作台](../apps/workbuddy/README.md)

个人邮箱可自动发现和跟踪项目。企业项目也可配置独立的只读专用邮箱。在右侧打开「项目跟踪」即可配置收件、项目归属、确认和周报。参见[项目邮箱试点指南](../docs/project-inbox.md)和[Agentctl 接入说明](../docs/agentctl-projects.md)。

## Frontdesk 个人助理

[功能和记忆管理说明](../docs/frontdesk-personal-assistant.md)中列出了实际能力及边界。工作台与云端共用 [Agentctl 版本锁](agentctl.lock.json)。本次私有 Beta 包随内部发布介质分发，首次安装按 [安装说明](INSTALL.md) 提供 wheel 目录。全局 CLI 与其他产品的运行环境保持原样。更新本地代码后，重启本机服务才能应用 Python 端变更。

独立运行参考宿主的基础邮件接口可以不装 Agentctl，此时不开放个人助理入口。桌面启动器仍会验证所需版本。在仓库根目录直接启动 Python 或运行测试时，先在同一 PowerShell 会话中执行以下命令。

~~~powershell
$env:PYTHONPATH = "$PWD/local-host;$PWD/packages/mailhub/src;$PWD"
. ./local-host/scripts/install_frontdesk.ps1 -ReleaseDirectory 'D:\media\agentctl'
python -m pytest --asyncio-mode=auto local-host/tests/test_frontdesk.py
~~~

可选的资料来源默认均为空。按需配置主机环境变量后重启，在“我的助理 → 项目参考”中按需搜集，也可以勾选当前项目的每日订阅。应只放入允许当前本机用户及所选模型处理的内容。

- MAILHUB_KNOWLEDGE_DIR 指向单独准备的知识目录。读取首层 UTF-8 的 .md、.txt、.csv 和 .tsv，单文件不超过 128 KB。启用本机 ParseCore 后也可提取指定目录中的 PDF、DOCX、表格和图片，单文件不超过 25 MiB。不要指向整个文档目录或存放账号的目录。
- MAILHUB_RESEARCH_FEEDS 为每行一个的固定公开 HTTPS 页面或信息源，最多 4 个，禁止携带凭证、查询参数和重定向。只读取静态内容，适合短公告。单次交替选择最多 8 份本机及网络材料，模型提取可核对的项目参考。可直接粘贴不超过 500 字的补充材料。

## 自适应记忆

在“我的助理”中查看个人画像。普通偏好自动使用，推测职责与本人明确的分工分开显示。直接在 Frontdesk 说明交接、关注方向或写作习惯即可纠正。在“管理记忆 → 学习与清除设置”中可以调整自动学习、暂停或清空。详见[个人画像与记忆](../docs/frontdesk-personal-assistant.md#查看与纠正个人画像)。

## 今日工作和提醒

开启自动跟踪后，每天或项目证据、有效记忆、待办变化时，工作台通过当前模型更新今日摘要、风险和近七天进展。点击“查看周报”阅读，下载项目报告也会附上摘要。暂停学习或停用记忆会暂停生成。每次跟进最多核对项目中选定原件及最近的共 12 封可用邮件节选。请检查草稿的收件人、事实和期限。

搜索使用 Ctrl + K，覆盖当前邮箱本机索引和项目归档中的主题、联系人、正文、可解析附件、最近 100 条发件记录和对话。未索引的正文和附件请先在全部邮件中建立索引。左右栏分隔线支持拖动、方向键调整和双击复位。

在 Frontdesk 可以直接询问邮件内容，无需提前选信。例如“对照这个客户最近两份订单，按产品型号合并数量，并注明来源”。Frontdesk 可按主题、联系人或日期定位邮件，按原件编号读取可见正文、翻页或核对附件。点击答复中的原件链接可自行复核。

项目跟踪与邮箱索引共用解析结果。对已经保存原件但缺少解析的邮件，工作台可从本地副本补取正文和可解析附件。查询不会主动同步邮箱或把附件送往外部解析服务。只有邮件标题、附件加密、需要 OCR 或内容受保护时，答复可能仍有缺口。可在「全部邮件」中检查索引进度和原件。

第三方提醒默认关闭。在本机服务的私有环境中按需设置以下值，重启后在“我的助理 → 提醒”选择已配置的渠道。令牌只填参数值，不要填写完整地址或提交到仓库。

| 环境变量 | 用途 |
| --- | --- |
| `MAILHUB_WECOM_TOKEN` | 企业微信机器人地址中的 key |
| `MAILHUB_DINGTALK_TOKEN` | 钉钉自定义机器人地址中的 access_token |
| `MAILHUB_DINGTALK_SECRET` | 钉钉启用加签时的密钥 |

项目待办推送需要本机服务运行、自动跟踪及工作台提醒开启。北京时间每天 9 点后首次发现有效提醒时发送一次，只含日期和数量。静音、停用记忆或选择“不推送”会停止推送。若发送结果不明，当天不会自动重发。第三方机器人返回成功仅代表接口接收，不能证明群成员已读。

**独立日程提醒**不依赖项目自动跟踪或摘要生成。在日历中选择“到时提醒”，或在选信对话里给出日期和时间。按北京时间在开始时触发。若宿主停机，重启后检查到期事项。仅录入日程和导入 ICS 不会自动开启提醒。未选渠道、静音或临时会话期间，提醒只在本机记录，不会在之后重新外发。机器人只收到数量。明确失败约五分钟后重试，结果不明时不自动重发。日历中的回执表示机器人是否接收。单机请只启动一个宿主进程。

**选信联动**支持把来信整理为项目进展、待办、日程或提醒和回复草稿。可展开单项比对原文并逐项应用或忽略，已处理的步骤不会再次执行。草稿单独保存，应用计划不发信。改期时核对原时间与新时间。若原日程已被修改，请重新生成建议。归属待核对的邮件可归入已有项目或新建项目，也可忽略。已有后续任务依赖来源时，撤销受限。

**今日摘要**按项目证据和待办规模分批生成，显示覆盖情况。遗漏或暂时失败的内容仍可在待办中查看。跟踪开启时后台会再试，也可以点更新摘要。手动提供且通过逐字核验的资料摘录独立保留，可在项目参考中移除。自动更新按来源和摘录去重，最多保留最近 42 条自动参考。

## 使用邮件工作台

在仓库根目录双击 `启动MailHub.cmd`。启动器构建页面、启动或复用本机服务，并生成一次性登录链接；无需手动填写服务令牌。登录失效时重新运行启动器。仅本机可访问，默认端口为 `8090`。

Windows 首次安装请按[安装指南](INSTALL.md)运行 `install_workspace.ps1`。新环境由安装器生成服务令牌与加密密钥，请勿直接使用示例值。升级前备份原有 `.env` 和数据库。工作台使用本机 SQLite，无需启动 PostgreSQL 或另一个 MailHub API 进程。下文的完整合同验证仍按原步骤运行。

1. 首次在设置中填写邮箱和 IMAP 客户端授权码。163、126、Yeah、QQ、Foxmail 和 Gmail 可自动选择服务器。企业邮箱可在设置中填写 IMAP、SMTP 主机和端口并测试连接。也可用 `.env` 中的 `MAILHUB_IMAP_HOST`、`MAILHUB_SMTP_HOST`、`MAILHUB_IMAP_PORT` 和 `MAILHUB_SMTP_PORT` 指定默认值。
2. 在“设置 → AI 服务 → 新增模型”中填写服务基础地址、模型 ID 和 API 密钥，可为配置取名。支持兼容 OpenAI Chat Completions 和 JSON 模式的服务。测试仅发送合成内容，首次配置或修改当前模型会在测试通过后启用。新增备用模型后，点击“测试并切换”才会用于后续分析。修改地址时需重新输入密钥。可以用自然语言撰写、修改草稿、发送或转发邮件。说“帮我写一封”先生成可编辑草稿，新写、修改或转发请求都先生成草稿。仅普通草稿支持单独一轮明确确认发送，含抄送、密送或需要复核的草稿请在右侧核对后点发送。缺失收件人或转发范围时会提示补充。右侧“邮件 → 全部邮件”默认只读，汇总当前 IMAP 可见的全部文件夹，无需配置 AI，可按文件夹、发件人和主题查找、分页浏览、打开原件并下载 EML。列表按文件夹计数，同一封邮件的多份副本会分别显示。列表缓存 5 分钟，点“刷新”重读服务器。若邮件范围不完整，展开详情查看各文件夹差额。“草稿与发送记录”显示工作台生成的草稿、逐封发送状态和历史记录。“项目跟踪”显示汇总、待办与日历，“更多 → 简历筛选”可查阅筛选结果。
3. 在对话框输入需求，例如“筛选居住在浦东新区，月薪 7,000–9,000 元，有成本核算经验的会计简历”。可以继续补充或调整条件，默认检查收件箱，也可在对话中指定文件夹。当前支持会计岗位、成本核算经验分析。
4. 在结果汇总与分组列表查看原文居住地、薪资和成本经验依据。点击“查看完整邮件”在右侧阅读邮件正文与附件内容，保留左侧对话；可“展开阅读”使用整个工作区。HTML 邮件默认保留原始表格、字体、颜色和内嵌图片，可切换“纯文字”；外部图片默认不加载，可在单封邮件中选择加载。原邮件脚本、表单和操作链接不可执行，附件仍展示提取文字。可下载原始 EML 邮件查看完整 MIME 内容；解析限制会明确显示。
5. 对话、任务与已分析结果自动保存。失败、中断或覆盖不完整的任务可重新检查，成功内容通过缓存复用，原任务记录保留。单封模型超时或格式错误不会伪装成功；格式问题仅作有限重试，其余未完成项单独标记。
6. 在“设置 → 界面颜色”选择雾霭蓝（默认）、海湾蓝、鸢尾紫、石墨灰、桑葚红、陶土橙、琥珀棕或森林绿，也可使用取色器或十六进制色值。工作台的背景、正文、边框、按钮和表单会一起更新。偏好保存在当前浏览器，可恢复默认。原始邮件 HTML 保留发件人的配色。
7. 项目汇总用暖色卡片和“高优先级”标签标记优先跟进项。当前跟踪报告先按未完成事项的到期日排序，日期相同的优先展示最近有往来的项目，取前两项。无期限的排在有期限的事项之后。“预计”表示推算日期。待办与日历沿用同一结果。

### 分组、阅读与对话

进入“邮件 → 全部邮件”，按时间平铺、按主题归并、按邮件引用关系查看会话或按发件人地址分组。筛选先于分组。勾选组名可跨页选取整组，最多 500 封。切换筛选条件保留所选邮件，可用“仅看已选”核对。打开一封时，左侧 Frontdesk 优先引用正在阅读的邮件，返回列表恢复多选。取消引用后可继续普通对话。

点“总结邮件”或直接提问时，工作台读取所选原件，按需向当前模型提供正文、可读附件节选及相关偏好。大组分批归纳，显示实际核对数量、附件文字覆盖和截取提示。可核对关键原件。仅浏览、勾选和手动创建草稿不触发这项模型分析。文字型 PDF、Word、Excel（XLS/XLSX）、HTML 和文本可提取，启用本机 ParseCore 后还可对图片及扫描件使用 OCR，受保护、损坏或过大的文件可能无法完整读取。

个人邮箱的单封邮件可点击“回复”“转发”创建可编辑草稿，也可以直接要求 Frontdesk 代拟。回复按 Reply-To 或 From 填写地址，转发附带移除了密送头的原件及附件。请核对收件人、正文和附件，在右侧点击“发送邮件”才会寄出。专用项目邮箱的原件可用于分析，不通过个人邮箱代发。

### 快速整理邮件

选择“更多 → 快速整理”，在对话中输入“整理近 7 天收件箱，排除营销邮件，按待回复、待跟进和仅供了解分类，汇总重点事项”。也可以在其他页面直接说“快速整理本周收到和已发送的邮件，按客户归类，列出交期”。点击示例只填入输入框，发送消息后才开始分析。

- 默认范围是近 7 天的收件箱。可以指定时间、最近几封、已发送或两者，也可以明确要求全部可见历史。日期按北京时间计算，以邮件头为准。服务器可能只开放部分历史，展开结果页的覆盖说明可查看本次读取范围。
- 模型解析要求、分批分类并生成摘要。分析使用主题、发件人信息、正文与可提取附件的节选。会过滤包含验证码、简历等敏感标记的邮件，隐藏检测到的联系方式和链接。原始邮件不会整体上传给模型。无法核对原文依据的结果不计入命中。长邮件、引用内容、图片或附件可能未覆盖，请按需核对原件。
- 选择分类或搜索主题、发件人及摘要。点击“原文依据”可对照摘录，“查看原始邮件”可阅读完整邮件或下载 EML。整理仅保存本地加密结果，不改动远端邮箱。可随时停止整理，已经完成的批次会保留。每次复用要求后重新提交会发起新一轮模型调用。
- 任务运行时可以切换对话，从历史对话的“查看这轮整理”返回。单个本机服务同时运行一轮整理。关闭服务后不会自动重启已中断的模型调用。

### 管理对话

- 在右侧切换业务时，左侧会打开该业务最近的未归档对话。选择“新对话”可从空白上下文开始。切换对话时未发送的输入仅在当前页面内保留，刷新后会丢失。
- “清屏”只隐藏已显示的消息，仍可接着提问。点击“显示之前的消息”或在“历史”中打开原对话可恢复显示。
- 在“历史”中按标题或正文搜索，点击每行右侧的“…”可重命名、置顶、归档、取消归档或删除。对话按邮箱加密保存在本机，每段保留最近 200 条消息。确认删除对话不影响原邮件、项目、发送记录和筛选任务。

### 邮箱与数据

**覆盖范围**：扫描全部服务器当前开放的 UID，并显示服务器计数、可见数量及已读取数量。网易客户端若只开放“最近 30 天”，需在网页版客户端设置中改为“全部邮件”，保存后重新筛选。分页没有 521 封上限；产品无法绕过服务商隐藏的历史邮件。历史观察到的较大计数会保留为覆盖提示，不表示这些邮件已经读取。

**发送与转发**使用当前邮箱配置的 SMTP 主机和端口，复用客户端授权码，通过 TLS 发送。撰写和回复可添加本地附件，每封最多 10 个，单个不超过 10 MiB，总计不超过 16 MiB，完整编码邮件不得超过 25 MiB。附件内容随草稿加密保存，外发前在右侧核对清单。草稿修改后请先保存，过期版本不可通过对话发送。转发以 EML 保留原件。转发可引用已保存筛选结果的分组、姓名或明确邮件主题，保留原始正文和附件。发送状态表示服务器是否接收，无法据此判断对方是否已读。工作台重启后不会自动重发。手动重试只投递尚未提交或明确失败的邮件。发送结果待核对时，请先查看邮箱中的实际记录。

**已发副本**优先保存到 `.env` 的 `HOST_OUTBOUND_FOLDERS` 指定的唯一目录。未指定时，依次按服务器的 `\Sent` 标记和完整目录名（如 `Sent Items`、`已发送`）判断。无法确定时不会写入，请确认目录名称，必要时指定单个目录并重启。重新连接邮箱可刷新目录标记。补存已发送邮件的副本不会重新投递。若写入副本时连接中断，重试只按邮件 ID 查询，避免重复写入。

**历史记录**按邮箱地址、IMAP 主机和端口分开保存。升级时，来源可核实的旧转发会自动恢复，其他旧记录保留在加密库中。参阅[恢复旧版发件箱和筛选任务](../docs/outbox-recovery.md)。

**判断与数据**：分组供人工复核，不自动录用或淘汰，不使用年龄、性别等受保护属性。筛选只读。转发先生成草稿，寄出前需要单独确认。移动邮件须在全部邮件里单独授权。不能解析的附件、过长内容及无法验证的模型引用需要核对原件。筛选模型接收必要正文与主题，联系方式等无关信息尽量移除；撰写模型接收用户提供的邮件要求和当前草稿。授权码、网关密钥、邮件草稿、发送记录、解析缓存与筛选结果加密保存在本机数据库中，`.env` 加密密钥应妥善保存。

可通过以下命令仅启动服务，不打开浏览器：

```powershell
.\scripts\start_product.ps1 -NoOpen
```

`local-host/data/MailHub.url` 是短时一次性入口，不应分享；需要再次登录时使用启动器生成新入口。

## 参考宿主用途

本目录是接入 MailHub 的**参考实现**：一个自包含宿主应用，完整实现
`docs/host-adapter-sdk.md` 记载的 `/v1/mail-host/*` HTTP 合同。它既可以直接照抄，
也可以当作"我的产品每个 Port 应该返回什么"的对照样板。

它同时承担本仓的真实邮箱验证（Gmail 只读激活 runbook A0–A2、网易企业邮箱 IMAP 切片、
受控发送闭环）。OAuth 凭据代理复用参考实现
`apps/bff/src/caplatform_bff/mailhub_credentials.py`（不复制、不分叉）。

**诚实边界（这不是生产宿主）**：

- OAuth 凭据代理是 CAPlatform 参考实现的受控本地 Beta 适配器
  （加密 SQLite），生产需替换为 Secret Manager/KMS 后端；
- identity 为单用户本地模式（有 scope 即允许）；approval 是本地确认；
- AI 使用已配置的模型网关；未配置时，以及未配置的 AV/DLP 端点，保持 fail-closed；
- 本宿主生成的所有证据都是本地合同证据，**不等于**真实 Provider 激活证据。

## 目录

| 文件 | 作用 |
| --- | --- |
| `local_host/` | 宿主实现（FastAPI） |
| `tests/test_local_host.py` | 宿主合同测试（含真实 broker 生命周期 MockTransport 演练） |
| `scripts/load_env.ps1` | 加载 `.env` |
| `scripts/run_host.ps1` | 启动宿主（127.0.0.1:8090） |
| `scripts/run_mailhub.ps1` | 启动 MailHub durable 图（127.0.0.1:8000） |
| `scripts/b4_smoke.py` | 接线预检（不接触 Provider） |
| `scripts/b4_a1.py` | A1 走查：授权 → 重放拒绝 → refresh → revoke → 第二次授权 |
| `docker-compose.yml` | 本地 PostgreSQL 16.4（端口 5433） |
| `.env.example` | 共享环境模板（宿主 + MailHub + Google OAuth） |

## 生产 Secret 后端（Vault）

设置 `HOST_VAULT_ADDR` 与 `HOST_VAULT_TOKEN` 后，宿主**只在本地库保存指针**
（`vault:secret/<prefix>/<ref>`），应用授权码本体存放在 Vault KV v2；未配置时保持原有的加密
SQLite 本地/开发后端。轮换 = 同指针原地更新并升版本；撤销 = 从 Vault **删除材料**（不只是改本地状态）。

```powershell
docker run -d --name mh-vault -p 127.0.0.1:8200:8200 `
  -e VAULT_DEV_ROOT_TOKEN_ID=mh-dev-root-token hashicorp/vault:latest
$env:HOST_VAULT_ADDR = "http://127.0.0.1:8200"; $env:HOST_VAULT_TOKEN = "mh-dev-root-token"
python scripts\vault_backend_conformance.py --json vault.json
```

15 项检查覆盖：库内无明文/无摘要（**含 WAL 伴随文件扫描**）、Vault 可读、resolve 与跨租户拒绝、
轮换同指针升版本、revoke 删除材料、撤权后 fail-closed。

## 自证：conformance kit

参考宿主会驱动自己走完 Host Port 矩阵（真实 HTTP 契约、进程内 ASGI），并用 MailHub 的
conformance kit 校验，产出可复核的 bundle：

```powershell
python scripts\emit_conformance_bundle.py --json host-conformance.json
# host   : mailhub-reference-host
# areas  : 11
# checks : 40
# result : pass
```

覆盖 11 个 Port 区域共 40 项检查（含 `AuditPort` 的递归脱敏断言）。测试见
`tests/test_host_conformance.py`。这是本地开发证据，不是生产 Provider 证据：
生产宿主的 identity/approval/Secret 后端必须替换为真实实现。

## 快速开始

```powershell
cd local-host
pip install -r requirements.txt
Copy-Item .env.example .env   # 填入 MAILHUB_HOST_SERVICE_TOKEN、HOST_ENCRYPTION_SECRET 等
docker compose up -d          # PostgreSQL

# 迁移（一次性）
cd ..\packages\mailhub
python scripts/apply_migrations.py --direction upgrade

# 启动两个进程
cd ..\local-host
pwsh -File scripts\run_host.ps1
pwsh -File scripts\run_mailhub.ps1     # 另一个终端

# 预检接线
python scripts\b4_smoke.py
```

## 配置 Google OAuth 客户端（一次性）

1. 打开 [Google Cloud Console](https://console.cloud.google.com/) → 新建/选择一个**测试专用**项目。
2. 启用 **Gmail API**。
3. **APIs & Services → OAuth consent screen**：
   - User Type 选 **External**，发布状态 **Testing**（无需 Google 审核）；
   - 将隔离 Gmail 测试账号加入 **Test users**；
   - 不需要添加任何 scope（应用只在运行时请求 `gmail.readonly`）。
4. **Credentials → Create Credentials → OAuth client ID**：
   - Application type: **Web application**；
   - Authorized redirect URIs: `http://127.0.0.1:8090/oauth/gmail/callback`；
   - 保存后把 **Client ID** 和 **Client secret** 填入 `.env`：
     - `HOST_GMAIL_ENABLED=true`
     - `HOST_GMAIL_CLIENT_ID=...` / `MAILHUB_GMAIL_CLIENT_ID=...`（两处一致）
     - `HOST_GMAIL_CLIENT_SECRET=...`（**只**进宿主，绝不进 MailHub）
     - `MAILHUB_GMAIL_ENABLED=true`
5. 重启两个进程，重跑 `b4_smoke.py`，然后执行 A1 走查：

```powershell
python scripts\b4_a1.py
```

浏览器会打开 Google 同意页（测试账号、只读 scope）。完成后按脚本提示：
点击回调页的【故意重放同一 state】链接生成拒绝证据 → 回车 → 脚本执行
refresh 与 revoke → 再开第二次授权生成 A2 活动连接。

## IMAP 应用密码路径（免 Google Cloud，先验证真实邮箱）

不需要任何 Google Cloud 项目，适合先证明"真实邮箱 → durable 同步 → 分析"
整条价值链。**该路径是 IMAP 传输的本地工程证据，不关闭 Gmail REST (M2) 激活门。**

1. 隔离 Gmail 账号打开**两步验证**（[Google 账号安全页](https://myaccount.google.com/security)）。
2. 生成**应用专用密码**（Security → 2-Step Verification → App passwords），
   记录 16 位密码（只用于本地 `.env` 或脚本交互输入，不提交）。
3. `.env` 启用 IMAP：

   ```text
   MAILHUB_IMAP_ENABLED=true
   MAILHUB_IMAP_HOST=imap.gmail.com
   MAILHUB_SMTP_HOST=smtp.gmail.com
   MAILHUB_SMTP_SEND_ENABLED=false
   ```

4. 重启两个进程 → `b4_smoke.py`（9/9，`/health/ready=ready`）→ 走查：

   ```powershell
   $env:HOST_IMAP_USERNAME = "隔离邮箱@gmail.com"
   $env:HOST_IMAP_APP_PASSWORD = "16位应用密码"
   python scripts\b4_imap.py --received-after 2026-07-01T00:00:00Z --received-before 2026-08-31T00:00:00Z
   ```

   脚本依次执行：应用密码加密入库（宿主）→ 创建/激活连接 → 有界 backfill 同步
   （幂等键重放验证）→ 增量同步 → 线程/消息投影检查 → 规则模式智能分析 →
   写入 `b4-imap-state.json` 证据。发送保持关闭（`supports_send=false`）。

## 受控发送测试（草稿→审批→outbox→SMTP 真实发信）

默认发送关闭。走一次受控发送闭环（发一封测试邮件给自己）：

1. `.env` 开启三处（并重启 host 与 mailhub）：

   ```text
   MAILHUB_OUTBOUND_ENABLED=true
   MAILHUB_SMTP_SEND_ENABLED=true
   MAILHUB_KILL_SWITCH_ENDPOINT=http://127.0.0.1:8090
   ```

2. 启动本地出站 worker（宿主拥有的调度单元，租约/防重由 MailHub durable 合同保证）：

   ```powershell
   pwsh -File scripts\run_worker.ps1
   ```

3. 执行发送测试（宿主确认 → 策略/委托 → 草稿 → 审批绑定入队 → worker 发送）：

   ```powershell
   python scripts\b4_send.py
   ```

   脚本会轮询 durable operation 到 `succeeded`，并写 `b4-send-state.json`。
   邮件到达后重跑一次增量同步即可在本地投影中看到这封测试邮件（收发闭环）。
   本地宿主的 approval 是单用户本地确认、kill-switch 恒允许——生产宿主必须
   替换为四眼审批与真实开关权威。

## AI 模型网关 + 每日自主周期（智能部分）

宿主 AI 端口默认是确定性规则直通。配置 OpenAI 兼容网关后，分析变为
**规则基线 + 模型增强**：规则先跑（注入检测是硬门，命中注入绝不调模型），
模型输出经 MailHub 自己的 AI merge 合同校验，任何网关故障自动回退规则，
分析永不中断。正文会发送到网关端点——这是宿主的**数据出境决策**，由 `.env` 记录。

```text
HOST_AI_GATEWAY_URL=https://model-router.edu-aliyun.com/v1
HOST_AI_GATEWAY_MODEL=qwen/qwen3.6-plus-2026-04-02
HOST_AI_GATEWAY_API_KEY=sk-...
```

验证模型已接通（重新分析任一邮件应返回 `mode=ai_enriched` 与模型名）：

```powershell
python scripts\b4_autonomy.py
```

自主周期 = 增量同步 → 对最新消息逐封 AI 分析 → 产出**今日候选清单**
（项目/任务/知识/跟进，全部 `requires_review=true`，绝不自动执行外部动作）。
结果写入 `b4-autonomy-state.json`。

## 日常使用闭环（每日摘要 + 审核应用 + 定时）

```powershell
# 1. 每日摘要：自主周期 + 生成 reports/daily-YYYY-MM-DD.html 报告
python scripts\b4_daily.py

# 2. 审核候选（报告里有可直接复制的命令）
python scripts\b4_apply.py --candidate <id>          # 批准并应用（写入宿主任务/知识账本）
python scripts\b4_apply.py --candidate <id> --reject # 拒绝
#    未审核直接应用会被拒绝（approval_required），重复应用幂等。

# 3. 注册每天早上 8 点的自动摘要（Windows 任务计划）
pwsh -File scripts\install_daily_task.ps1

# 4. 全量历史回填（按周窗口、有界、不推进增量游标）
python scripts\b4_backfill.py --start 2025-01-01
```

## A2 有界只读同步

A1 完成后按脚本输出的命令运行（需要 `MAILHUB_ACTIVATION_ALLOW_NETWORK=true`）：

```powershell
cd packages\mailhub
$env:MAILHUB_ACTIVATION_ALLOW_NETWORK = "true"
python scripts\run_provider_activation.py `
  --provider gmail --mode backfill --folder-ref INBOX `
  --received-after 2026-07-01T00:00:00Z --received-before 2026-08-31T00:00:00Z `
  --api-url http://127.0.0.1:8000 --tenant-id b4-tenant --subject-id b4-user `
  --connection-id <A2连接ID> `
  --evidence-root ..\local-host\provider-activation `
  --confirm-real-provider
```

然后按 runbook 采集并校验证据包（`collect_oauth_evidence.py`、
`validate_provider_evidence.py --require-real`、`validate_provider_bundle.py --require-real`）。
