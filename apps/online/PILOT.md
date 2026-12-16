# MailHub 邀请制试点验收单

## 1. 确认上线范围

- 使用独立试点域名、隔离 PostgreSQL、独立 MailHub 应用密钥，每个组织独立 Core 产品连接。使用与此版本配套的 [Core 接入指南](https://github.com/Jy027234/zhiziagent-platform-core/blob/c399cc196d747940b25cd51898c761e51646ff29/docs/invited-product-integration.md)。
- 先用一个测试组织、两位成员和独立测试邮箱。第一轮关闭 SMTP、OCR、共享与退出后同步。上线前确认谁可以处理主题、正文、附件及模型输出，确定日志、备份和过期记录的保存时长。
- 记录当前镜像摘要、Core 版本、数据库备份和密钥版本。按 [README](README.md) 构建基础镜像、完成基础迁移与在线 SQL，在目标库核对读写角色。对已有库先在恢复副本上试运行。
- 入口可参考 [Nginx 配置](nginx.conf.example)。替换域名、证书、端口，执行 nginx -t。只允许受信入口访问应用，入口上游不要记录查询串、请求体、Cookie 或邀请码。容器只监听宿主回环地址。试点仅支持单副本。

## 2. 预检并启动

从仓库根目录执行。按 README 在运行环境或密钥管理器中设置变量，包括真实部署环境的两个只读 secret 文件路径。以下命令不会生成邀请、发信或调用模型。生产配置不要用不带 --quiet 的 compose config 输出到日志。

```powershell
$stack = @("-f","apps/online/compose.yaml","-f","apps/online/compose.sync.yaml","-f","apps/online/compose.agentctl.yaml")
docker compose @stack config --quiet
if ($LASTEXITCODE) { throw "Compose 配置未通过" }
docker compose @stack build online
if ($LASTEXITCODE) { throw "构建失败" }
docker compose @stack run --rm --no-deps online python pilot_check.py --full --config-only
if ($LASTEXITCODE) { throw "组织或连接配置未通过" }
docker compose @stack run --rm --no-deps online python pilot_check.py --full
if ($LASTEXITCODE) { throw "依赖、数据库或访问边界未通过" }
docker compose @stack up -d --no-build --pull never --wait
if ($LASTEXITCODE) { throw "服务未就绪" }
```

完整模式要求每个试点组织都配置模型连接。仅收件部署可省略模型叠加文件及 --full。预检验证静态资源、配置、数据库角色、Core 就绪、登录来源和匿名访问边界。它不验证公网 TLS、模型额度、真实用户的产品授权或邮箱服务商配置。

## 3. 邀请一名测试用户

1. 在 Core 注册隐藏目录、逐人授权的 mailhub 模块，开启指定组织，核实组织 ID 已列入 MAILHUB_PILOT_TENANTS。
2. 组织管理员通过 Core 邀请成员，使用可信渠道单独交付邀请和工作台 HTTPS 地址。不要把邀请放在 MailHub 页面 URL 中。
3. 用户点击「凭邀请加入」，粘贴 Core 邀请链接，核对组织和掩码账号，再设置密码或用原密码登录。首次看到待授权页面是预期行为。旧邀请再次使用应失败。
4. 管理员在 Core 为此成员单独授权 MailHub，建议设置试点到期日。用户点「重新检查权限」。仅需读信和绑定时授予 mail.read 和 mail.connect，避免为发信直接提升到管理员。
5. 对照第二名用户及非试点组织，确认看不到对方邮箱、原件、助手记忆、提醒及发送记录。撤回个人授权后原会话下次访问应被拒绝。再恢复指定测试用户权限。

## 4. 分项放行

| 功能 | 验收证据 |
| --- | --- |
| 邮件 | 绑定测试邮箱，核对 IMAP 可见范围、翻页去重、搜索、原件与未读状态。解绑后原有链接失效。 |
| AI | 用无敏感内容的测试来信做简报、分组、问答、回复草稿和项目复核，对照来源。确认 Core 令牌只用于该组织及当前用户。 |
| 日程 | 新增提醒、导出 ICS、在目标日历核对时区和提醒，再删除测试项。 |
| 离线 | 本人单独开启，退出后等待一轮同步。关闭、到期或撤权后，在没有有效登录会话时应停止处理。 |
| 发信 | 单独批准组织和 mail.execute，仅在明确获准后向受控邮箱试投。核对预览、退信、断线结果未知和重复点击。同一预览最多提交一次。 |
| OCR | 单独批准目标 ParseCore，使用合成图片检查识别、超时和附件留存。 |
| 共享 | 只共享合成项目，核对同组织可见、其他组织不可见、只有作者能撤回，7 天失效。 |

## 5. 暂停与回退

出现权限异常、重复投递或组织数据混用时，先关闭外部入口并停止在线服务。按需撤回 Core 模块、成员或服务连接权限。保留不含凭据及邮件内容的时间、操作编号和状态。已提交的 SMTP 请求无法撤回，结果未知时先核查服务商记录。禁止批量重发。

恢复上一版本的镜像与匹配配置，先验证数据库兼容性。必要时使用已验证的备份恢复到独立数据库，配套恢复加密密钥。确认原服务已停，复验授权隔离和投递记录后再切流。不要直接覆盖现库，也不要同时运行两套后台任务。
