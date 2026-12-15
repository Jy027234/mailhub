# 恢复旧版发件箱和筛选任务

邮箱范围由邮箱地址、IMAP 主机和端口确定。更换授权码后重新连接同一邮箱即可继续使用。升级后，有明确范围的筛选任务和可由这些任务核实来源的历史转发会自动恢复。其余来源不明的旧记录仍保存在加密库中，工作台不会显示或发送它们。

仅限有权管理原数据库的本机用户操作。先用工作台成功连接原邮箱，核实主机和端口，停止 MailHub 服务并备份原配置、数据库和 SQLite 配套文件。详见[升级与排错](../local-host/INSTALL.md#升级与排错)。在新的 PowerShell 会话从仓库根目录执行下列命令，使用原安装的 Python。若原先使用系统 Python，将最后一行换成 `python`。

```powershell
Set-Location .\local-host
& .\scripts\load_env.ps1 -ValidateHostSecrets
& .\data\runtime\workspace\venv\Scripts\python.exe
```

在 Python 交互窗口读取当前地址下尚未归属的记录类型、ID 和创建时间。先确认打印的数据库路径与备份对应。

```python
from local_host.config import HostSettings
from local_host.screening_store import ScreeningStore
settings = HostSettings.from_env()
print(settings.database_path.resolve(strict=True))
store = ScreeningStore(settings.database_path, settings.encryption_secret)
print(list(store.legacy_inventory()))
```

对照原安装记录、备份和操作时间，逐条确认 ID 所属的原始连接。仅凭同名邮箱无法确认时请保留隔离。将下方示例替换成核实的类型（`job` 或 `outbox`）、ID、邮箱地址、IMAP 主机和端口，再执行。先恢复筛选任务并重启，关联转发可随之恢复，剩余记录如需处理请重新停服。

```python
store.restore_legacy("outbox", "已核实的记录ID", email_address="user@example.test", imap_host="imap.example.test", imap_port=993)
exit()
```

恢复命令只为指定的未归属记录写入范围，不会投递邮件或改变投递状态。若报错请核对当前连接、记录 ID 和备份。关闭 PowerShell，重启工作台查看记录。若误操作，停服后恢复完整备份。
