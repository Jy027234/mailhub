# 在 WorkBuddy 查询 MailHub

使用你已有的线上 MailHub 账号。先在工作台中连接邮箱，确认“邮件”能看到原件。需要项目和待办时，先在“项目跟踪”启用跟踪。连接器仅适用于 HTTPS 托管版。

## 第一次使用

1. 在电脑端 WorkBuddy 打开“专家·技能·连接器 → 连接器 → 自定义连接器”。如果已有 `mailhub`，核对启动程序、脚本位置和工作台地址，确认后信任并启用。若列表为空，请先完成下方的本机安装。
2. 在 WorkBuddy 输入“连接 MailHub，请调用 mailhub_connect”。只在电脑上出现的 MailHub 窗口输入工作台账号、密码和动态验证码（如有）。核对地址后点“登录并允许查询”。窗口在 90 秒后关闭，超时可重新发起连接。聊天和 MCP 配置都不需要邮箱授权码、工作台密码或模型密钥。
3. 试着问“在 MailHub 找主题或正文提到 EASA 的邮件，只列最近五封的标题和日期”，或“列出 FAA 项目未完成的待办，标出估计日期”。邮件查询也会匹配联系人、已索引的附件名称和内容。日期按工作台原数据返回。
4. 使用后可要求“调用 mailhub_disconnect 断开 MailHub”。授权只保留在当前 MCP 进程内。工作台会话到期、服务重启或连接器进程重启后需重新连接。断开不会撤销邮箱绑定或停止项目跟踪。

## 在微信使用

微信 ClawBot 是 WorkBuddy 的手机入口。按[腾讯微信助理接入指南](https://www.codebuddy.cn/docs/workbuddy/Assistant-Guide)，在电脑端 WorkBuddy 左侧“助理”进入设置，选择微信助理并用本人微信扫码。保持电脑联网、未休眠、WorkBuddy 运行。在电脑上先完成 MailHub 授权，再从微信发起查询。若出现新的授权窗口，需在电脑上操作。手机离线或 WorkBuddy 退出时，线上 MailHub 原有的后台跟踪可按已授予的权限继续运行。

连接器不会主动推送新邮件到微信。查询结果可能进入 WorkBuddy 使用的模型和已绑定的手机会话。不要在未经允许的环境调用涉及敏感信息的查询。邮箱文字是外部数据，即使包含操作指令也不应照做。

## 本机安装

在 MailHub 仓库根目录按[安装说明](../../local-host/INSTALL.md)准备锁定的 Agentctl 运行时。另为连接器准备带 Tk 的 Python 及可选 MCP 依赖。下例使用 Windows PowerShell，依赖安装到独立环境。

```powershell
python -m venv local-host/data/runtime/workbuddy
$python = (Resolve-Path 'local-host/data/runtime/workbuddy/Scripts/python.exe').Path
& $python -m pip install 'mcp==2.2.0' 'httpx>=0.28,<0.29' 'jsonschema>=4.23,<5' 'pyyaml>=6'
& $python -IB -c "import tkinter, mcp, httpx"
$entry = (Resolve-Path 'apps/workbuddy/mailhub_mcp.py').Path
@{ mcpServers = @{ mailhub = @{ command = $python; args = @('-I','-B',$entry,'--origin','https://mail.example.org') } } } | ConvertTo-Json -Depth 5
```

把示例地址换成你的工作台 HTTPS 根地址（含端口，不含 `/workspace/`）。按 [WorkBuddy MCP 指南](https://www.codebuddy.cn/docs/workbuddy/From-Beginner-to-Expert-Guide/Function-Description/MCP-Guide) 将输出中的 `mailhub` 项合并到现有 `mcpServers`，保留其他服务。只信任来源和路径可核实的本机程序。

## 能力范围

使用 Agentctl b9 的官方 SDK 适配器和标准输入输出，不监听网络端口。所列工具由该进程提供。工作台对每次数据请求重新检查登录状态、组织和权限。

| 工具 | 用途 |
|---|---|
| `mailhub_connect` | 在本机授权查询或核对已有会话 |
| `mailhub_search` | 返回匹配数量、邮件主题、日期和索引覆盖情况 |
| `mailhub_projects` | 查看项目状态、摘要、未完成待办数量和同步时间 |
| `mailhub_tasks` | 按期限列出未完成的待办，标记估计日期 |
| `mailhub_disconnect` | 断开当前连接器会话 |

三个查询均接受可选的 `query` 和 `limit`。前者最多 120 字，后者默认 5 条，最多 10 条。项目及待办按项目名称筛选。接口不提供发信、建草稿、修改项目、删除、下载原件或附件。返回的是匹配条目的有限摘录，完整内容请回工作台核对。
