# 按需识别附件文字

默认关闭。部署方须先确认组织允许将指定附件交给内部 ParseCore 处理。用户在邮件详情点击识别时，MailHub 经 IMAP 只读获取原件，按详情中的附件序号提取单个文件。打开邮件、下载原件、后台收件和问答都不会触发 OCR。识别结果仅供核对，重要信息须查阅原件。

## 开启与关闭

1. 在受控内网部署专用 ParseCore，使用同步模式。按 ParseCore 的配置文件调整以下设置，确保安装本地 RapidOCR、图片和 PDF 解析器，并通过受保护的运行环境注入专用密钥。

   ```toml
   [runtime]
   execution_mode = "inline"
   api_key_env = "PARSECORE_API_KEY"

   [providers.ocr]
   enabled = true
   provider = "rapidocr"
   ```

2. 将 HTTPS 入口限制为 MailHub 可访问的 `POST /v1/parse`，使用 MailHub 运行环境信任的证书。禁用代理缓存、请求体和密钥日志，限制网络出口，关闭外部模型、外部索引和非必要缓存。在 ParseCore 侧设置资源、并发和处理时间上限，隔离存储并落实清理周期。同步处理也可能留下任务记录、解析文本、缓存或临时文件。即使 MailHub 超时，服务端作业也可能继续运行。
3. 按[在线版部署说明](README.md)启用邮箱绑定，将下列字段合并到仓库外 `MAILHUB_SYNC_SECRET_FILE` 指向的 JSON，保留已有数据库和加密配置。替换示例中的占位值，组织须已列入 `MAILHUB_PILOT_TENANTS`。密钥与上一步的 `PARSECORE_API_KEY` 相同。仅回环地址允许 HTTP，容器内的回环地址指向容器自身。

   ```json
   {
     "ocr_tenants": ["TENANT_ID"],
     "parsecore": {
       "url": "https://parsecore.example.org",
       "api_key": "REPLACE_WITH_PRIVATE_KEY"
     }
   }
   ```

4. 重建在线容器，用受邀测试账号和合成附件确认识别结果。核对未开放组织无法使用，停用 ParseCore 时仍能打开邮件和下载原件。关闭功能时一并移除 `parsecore` 和 `ocr_tenants` 并重建容器。已有服务端记录按 ParseCore 留存规则处理。

## 接口与边界

浏览器使用当前登录会话、同源校验头和空 JSON 对象调用 `POST /v1/mail/messages/{message_id}/attachments/{index}/ocr`。附件编号从 1 开始。只有获准组织的用户拥有 `mail.read` 或覆盖权限，且邮件属于本人的有效绑定时才可调用。上传前、返回结果前均复核会话和邮箱连接版本。

- 原邮件上限 25 MiB，解码后的单个 PNG、JPEG 或 PDF 上限 8 MiB，MIME 类型和文件头须匹配。只发送选定文件、随机文件名和文档编号、组织与用户的哈希配额标识及 `enable_ocr=true`。附件内容本身可能包含个人信息和元数据。
- 使用 `X-API-Key` 鉴权。单进程最多同时处理两项，ParseCore 请求限时 30 秒，响应上限 4 MiB。拒绝重定向、压缩响应和文件名不匹配的结果，不自动重试或改走异步上传。
- 返回 `index`、`status`、`text`。按页拼接文本和表格，最多 10 万字符。`extracted` 表示提取到文字，`partial` 表示部分页面空白或 OCR 报告异常，`truncated` 表示超长截断，`unreadable` 表示没有可读文字。结果不写入 MailHub 数据库。
- 服务繁忙会返回 429，超过附件或同步处理上限返回 413，格式不支持返回 415，服务异常或超时返回 502 或 504。原件不会被修改。
