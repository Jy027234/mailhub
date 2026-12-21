# Windows 本机工作台安装与升级

以下命令在 MailHub 仓库根目录的 PowerShell 中执行。工作台使用本机 SQLite，无需另启 PostgreSQL 或 MailHub API。请在当前 Windows 用户独享、可写的目录安装，保留完整的 `local-host`、`packages/mailhub` 和 `apps/bff`。

## 首次安装

准备 Python 3.11 或以上版本（带 `venv`、`ensurepip` 和 `py.exe` 或 `python.exe`）、Node.js 24.x 和 npm。若要使用本机 ParseCore，建议直接安装 Windows x64 Python 3.13。在线安装需能访问 pip 和 npm 包源。本版 Agentctl 使用私有 Beta 包。首次安装准备与 [版本锁](agentctl.lock.json) 匹配的 wheel，目录参数见下方示例。

```powershell
.\local-host\scripts\install_workspace.ps1 -AgentctlReleaseDirectory 'D:\media\agentctl'
.\local-host\scripts\start_product.ps1
```

安装器先检查环境与私有发布包，在 `local-host/data/runtime/workspace/venv` 安装 Python 依赖，重装锁文件中的前端依赖并构建页面。通过检查后创建 `workspace/ready`。启动器据此选择专属 Python，无需激活 venv。未通过安装器切换的旧环境继续使用 PATH 中的 Python。

首次安装会在没有 `local-host/.env` 和旧库时生成独立随机的服务令牌和加密密钥。请安全备份 `.env` 与数据库，禁止提交、分享或用示例文件覆盖。已有配置一律保留。如果缺少 `.env` 但 `local-host/data` 顶层存在数据库文件，或当前会话已有宿主数据库路径或加密密钥，安装会停止。先恢复原配置。自定义数据库位置或从别处迁移时，也应先恢复对应的 `.env`。

以后可直接双击仓库根目录的 `启动MailHub.cmd`。启动时会重新校验 Agentctl 和构建页面，请保留 Node.js 与 npm。需要避免自动打开浏览器时使用 `.\local-host\scripts\start_product.ps1 -NoOpen`。首次进入工作台后在设置中连接邮箱和配置模型，见[使用说明](README.md#使用邮件工作台)。

## 处理密钥配置错误

安装和启动时，非空进程环境变量优先于 `.env`。修改文件后请在新的 PowerShell 会话中重试，并确认系统或用户环境变量没有覆盖文件。若 `MAILHUB_HOST_SERVICE_TOKEN` 或 `HOST_ENCRYPTION_SECRET` 缺失、过短或使用公开示例值，脚本会停止并指出变量名，保留已有文件。

- 已有数据库时，恢复与数据库配套的原始私密配置。若原库使用了公开示例密钥，先离线备份并安排数据迁移。直接换密钥会导致旧数据无法解密。
- 仅首次使用且确认没有旧数据时，可分别运行两次 `python -c "import secrets; print(secrets.token_urlsafe(32))"`，将两个不同的结果分别填入上述变量。仅使用本机工作台时可让安装器自行创建新配置，无需复制 `.env.example`。

## 选择附件解析方式

安装器默认查找与 MailHub 同级的 `JXZTtool` Git 仓库。能读取指定提交且具备 64 位 Python 3.13 时，自动安装本机 ParseCore。未找到源码或缺少对应 Python 时，会提示并保留原有解析配置。未配置其他解析器时可使用基础解析。可用 `-SkipParseCore` 跳过安装，这不会禁用已安装的解析器。

若仓库位于其他位置，可指定本地路径。只从固定提交导出构建文件，忽略工作区改动。

```powershell
.\local-host\scripts\install_workspace.ps1 -SourceRepository 'D:\sources\JXZTtool'
```

单独补装时使用 `.\local-host\scripts\install_parsecore.ps1 -SourceRepository 'D:\sources\JXZTtool'`。安装完成后重启。若未显式设置 `MAILHUB_PARSECORE_URL` 或 `MAILHUB_PARSECORE_PYTHON`，启动器会自动使用已安装的 `parsecore-7f8a83c`。在 `.env` 中设 `MAILHUB_PARSECORE_DISABLED=1` 可关闭自动选择。

## 使用离线材料

从 [Agent 私有发布页](https://github.com/Jy027234/Agent/releases/tag/v0.3.0b10) 下载 `agentctl_core-0.3.0b10-py3-none-any.whl`，放入传给 `-AgentctlReleaseDirectory` 的目录。安装脚本按仓库锁定的 SHA-256 校验，缓存至 `local-host/data/runtime/release-<版本>`。后续启动使用本机缓存。缺少文件或摘要不符会停止安装。

连接邮箱并配置模型后，在「历史对话」中点「新建试用对话」使用 b10 原生多轮工具。支持邮件与项目查证、记忆和待审草稿。需要完整的整理、提醒及导航功能时点「新对话」回到普通模式。试用中的记忆和草稿会保存到本账号，邮件仍由本人确认发送。仅隔离测试可设置 `MAILHUB_FRONTDESK_ENGINE=native` 强制切换所有符合条件的对话。

试用对话会显示查询进度。起草时，临时正文会随生成更新，只有保存并回读成功的草稿才可供审核。需要改方向时，在输入框写下补充要求，点击「停止并修改方向」，核对合并后的内容再发送。进入保存流程后请等待回执，再修改已保存的草稿。

直连网关默认请求 OpenAI 兼容 SSE。若网关不接受流式请求或用量选项，启动前设置 `MAILHUB_NATIVE_STREAM=0`，使用完整响应。网关直接返回普通 JSON 也可正常使用。平台委托调用保持原协议。模型请求失败时不会为切换协议自动重发。

升级前保留 b9 宿主、安装包、配置、数据和回执，按原请求核对未决动作。不要让 b9 续写 b10 试用会话或通过重新派发核对写入。回退前先保存新增记录和对应的 b10 运行环境。


升级前备份宿主、版本锁、旧版安装包和工作台数据（包括检查点与动作回执）。保留旧版目录。回退时使用验证过的宿主与 SDK 组合，避免用旧宿主续写不兼容的会话。

ParseCore 可使用现有本地 Git 仓库，或由可信发布方在有源码的机器导出如下 ZIP。通过独立可信渠道提供 SHA-256。接收方不要用待验文件自行生成期望值。

```powershell
$commit = '7f8a83c83fafd3dba9f682fd2e9fccf74c5898ad'
git --no-replace-objects -C 'D:\sources\JXZTtool' archive --format=zip -o 'D:\media\parsecore.zip' $commit pyproject.toml README.md src/parsecore
Get-FileHash -LiteralPath 'D:\media\parsecore.zip' -Algorithm SHA256
```

完全断网安装还需准备和目标机器平台、Python 版本匹配的 wheel 目录，以及同一前端锁文件生成的 npm 缓存。可在相同的 Windows x64、Python 3.13 和 Node.js 环境准备。以下命令中的 `npm ci` 会重建准备机的 `node_modules`。

```powershell
Push-Location .\local-host
py -3.13 -m pip wheel --wheel-dir D:\media\wheels -r requirements.txt 'hatchling>=1.26,<2' editables
py -3.13 -m pip download --dest D:\media\wheels --only-binary=:all: --require-hashes -r scripts\parsecore-requirements.txt
Pop-Location
Push-Location .\packages\mailhub\ui
npm.cmd ci --include=dev --no-audit --no-fund --cache D:\media\npm
Pop-Location
```

在目标机器运行下列命令。若不需要 ParseCore，可将最后两行参数替换为 `-SkipParseCore`。

```powershell
.\local-host\scripts\install_workspace.ps1 `
    -AgentctlReleaseDirectory 'D:\media\agentctl' `
    -WheelDirectory 'D:\media\wheels' -NpmCache 'D:\media\npm' `
    -SourceArchive 'D:\media\parsecore.zip' `
    -ArchiveSha256 '替换为可信发布方提供的64位十六进制摘要'
```

### 目标机不安装开发工具

此方式仅限已获授权的发布材料。目标机需 Windows PowerShell 和带 venv、ensurepip 的 Python 3.11+。使用本机 ParseCore 时需 Windows x64 Python 3.13。安装和启动均无需 Git、GitHub CLI、Node.js 或 npm。

发布方在可信的同版本干净检出上按上文准备 Agentctl、wheel 和可选的 ParseCore 归档。在准备机完成 npm ci 后执行以下命令。

~~~powershell
Push-Location .\packages\mailhub\ui
npm.cmd run build:app
Pop-Location
python -I -B .\local-host\scripts\verify_web.py
~~~

交付完整同版本源码与构建好的 `local-host/local_host/web_dist` 目录。不要携带准备机的 `.env`、数据、凭据、venv 或 node_modules。通过独立可信渠道交付构建摘要并核验发布包来源。前端摘要只覆盖前端目录，不能证明其余源码或 wheel 的来源。升级时完整替换前端目录，避免混入旧资源。

目标机在仓库根目录执行以下命令。用发布方给出的摘要替换占位文字。此模式默认跳过 ParseCore 安装，需要时追加上文的 `-SourceArchive` 和 `-ArchiveSha256`。

~~~powershell
.\local-host\scripts\install_workspace.ps1 -AgentctlReleaseDirectory 'D:\media\agentctl' -WheelDirectory 'D:\media\wheels' -PrebuiltWebSha256 '替换为可信的64位前端摘要'
.\local-host\scripts\check_workspace.ps1
.\local-host\scripts\start_product.ps1
~~~

安装、独立自检和启动时都会校验预构建目录。启动器直接复用前端。若改为源码构建，按首次安装流程重跑安装器。

### 安装自检

直接从仓库运行的开发环境可用 `check_workspace.ps1 -SourceCheckout` 校验本机前端资源和源码导入。此模式使用系统 Python，不验证安装器创建的独立环境。正式安装请运行不带该参数的自检。

运行 `.\local-host\scripts\check_workspace.ps1` 可离线检查工作台环境、前端入口和引用资源、Agentctl 发布包校验和及运行时版本、已安装的本机 ParseCore 和依赖。追加 `-RequireParseCore` 可将缺少本机解析器视为错误。自检不启动服务、不读取邮箱或数据库，也不检查远端解析服务。未安装可选解析器时保留基础解析。若报告已安装的解析器不完整，按上文补装。

## 升级与排错

1. 确认本机 8090 端口的服务归属，停止本次要升级的 MailHub 服务。仅关闭浏览器不会停止后台进程。安装器检测到端口占用会退出，脚本不会结束进程。
2. 停服后备份 `local-host/.env`、`local-host/data/local_host.db` 和同名 SQLite 配套文件。使用自定义库时按实际路径备份。保留原版本代码以便回退。
3. 更新代码，按首次安装的方式重跑安装命令，离线安装需为新版本准备匹配的材料。确认安装和前端构建成功，再运行启动器。现有服务若被复用，启动器会提示重启，后端与配置变更需重启才生效。
4. 若 pip 或 npm 报缺包，按第一条错误核对包名、版本、Python 架构及缓存来源。若私有包校验冲突，先保留冲突文件并核对可信发布，不要跳过校验。ParseCore 安装中断时可单独重跑解析器安装命令。启动失败查看 `local-host/data/product.stderr.log`。需要回退时停服，恢复匹配的代码、配置及数据库备份，再使用对应版本依赖。
