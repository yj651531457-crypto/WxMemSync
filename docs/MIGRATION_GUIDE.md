# WxMemSync 换机迁移、云中继与 AI 接入指南

## 1. 移动硬盘冷拷贝换机流程（零流量首对齐）

当你添置新电脑或更换主力 Windows 电脑时，推荐通过移动硬盘完成首次同步，免去局域网/公网数 GB 媒体的漫长传输：

1. **在一号机（PC-A）导出冷备份**：
   - 打开托盘「配置面板 -> 4. 诊断、清理与冷备份」，选择移动硬盘目录（例如 `E:\WxBackup`），勾选「附带便携程序源码」，点击 **开始冷备份**。
   - 也可以运行：`WxMemSync_CLI.bat backup E:\WxBackup --portable-dir .`。
   - 备份包自动仅包含：`_wechat_events/`、`微信聊天/_media/`、`.stignore` 与干净程序目录（**不含**生成态 `.md` 与任何本机私钥）。
2. **拷贝到二号机（PC-B）内置硬盘**：
   - 将移动硬盘里的 `WxMemVault\` 拷贝至二号机大容量目录（如 `D:\WxMemVault\`）；
   - 将便携程序包 `WxMemSync_Portable\` 拷贝至二号机工具目录（如 `D:\Tools\WxMemSync_Portable\`）。
3. **启动防撞号自动引导**：
   - 在二号机双击 `启动WxMemSync.vbs`。
   - 程序自动检测硬件指纹（`MachineGuid`）变化，生成全新的 `device_id`，不会与一号机撞号，并自动打开本地 Web 配置面板；确认好二号机的私有目录与 `D:\WxMemVault` 路径后保存。
4. **本地秒级重建 + Syncthing 零流量对齐**：
   - 几秒内二号机即可从 `_wechat_events/` 重建本地 `archive.db` 与全部按月分片只读 `.md`。
   - 在二号机 Syncthing 绑定 `D:\WxMemVault` 与一号机互加设备；Syncthing 校验指纹后将跳过全部存量文件，仅同步之后产生的新增不可变分段。
5. **在二号机接力采集新消息**：
   - 登录同一主力微信号后，右键托盘点击 **刷新微信密钥（需管理员）** 完成一次性提权取密钥，此后即可普通权限自动接力增量同步。

---

## 2. Syncthing 防误删与 24/7 加密云中继配置

### 2.1 开启 Syncthing 回收站版本控制（强烈建议）
在每台电脑的 Syncthing Web UI（`http://127.0.0.1:8384`）中：
- 进入共享文件夹设置 -> **文件版本控制（File Versioning）** -> 选择 **回收站文件版本控制（Trash Can File Versioning）**，保留天数设为 `30` 天以上，防止单机误操作清空 `_wechat_events/` 通过同步扩散。

### 2.2 接入免费云主机做 24/7 加密中继（可选）
若两台电脑经常不同时开机，可部署一台微型 Linux 云主机作为第 3 台 Syncthing 节点：
1. 在 PC-A 与 PC-B 上将该云节点标记为 **不受信任（Untrusted）** 并设置高强度加密密码，云端硬盘仅存储不可读密文。
2. 若云主机带宽/硬盘有限，可在云节点的同步忽略配置中仅同步 `_wechat_events/`（文字事件流每年通常仅数十 MB），让 `_media/` 仅在 PC-A 与 PC-B 同时在线时直连互传。

---

## 3. 挂载到 Antigravity / WorkBuddy 作为长期记忆 MCP

将便携包中的 `WxMemSync_MCP.bat`（或直接调用 `.venv\Scripts\python.exe -m wxmemsync.mcp_server.server`）配置为 **stdio MCP Server**：

```json
{
  "mcpServers": {
    "wxmemsync": {
      "command": "D:\\Tools\\WxMemSync_Portable\\WxMemSync_MCP.bat",
      "args": ["--bootstrap", "D:\\WxMemSyncData\\local_bootstrap.json"]
    }
  }
}
```

### 可用 MCP 工具一览
- `list_sessions`：浏览/搜索会话列表（默认仅主记忆区：`私聊 + 星标重要群 + 文件传输助手`）。
- `search_messages`：关键词检索（支持 1–2 字中文短词、时间区间、发送者、纯文件过滤；支持检索 `<= 64 KB` 文本/配置文件正文）。
- `get_message_context`：围绕命中 `id` 拉取前后连续 N 条对话上下文。
- `get_session_timeline`：按时间正序分页阅读某段日期的完整对话。
- `get_file_record`：读取某条文件消息的本地磁盘路径与完整抽取的小文件内容。
- `get_sync_status`：查询当前账号锁、各设备分段同步状态、密钥覆盖率与 Syncthing 健康度。
