# WxMemSync

PC 微信 4.x 聊天记录增量同步与 AI 长期记忆仓库工具（基于「留痕 WeChatMsg」`wx4/` 引擎）。

## 核心特性
- **只读微信本体 + 永久留存**：通过临时快照（含 `-wal` / `-shm`）增量解密白名单必需库，捕捉 `local_id` 水位线增量与撤回修订（保留原话 + `[已撤回]` 标记），微信端清理对话不删除记忆库。
- **双层存储架构**：
  - 权威事实库 `archive.db`（SQLite + FTS5）：支持 1–2 字中文短词自动回退精准匹配、合并转发递归展开与 `<= 64 KB` 文本/配置文件全文抽取，供本地 AI Agent / CLI / stdio MCP Server 毫秒级检索。
  - 只读投影层（Obsidian 按月分片 Markdown）：按 `30` 分钟对话静默分段（`#### HH:MM`），自动附加 Windows `READONLY` 只读属性，主记忆区（私聊 + 星标群 + 文件传输助手）与普通群聊分层渲染。
- **跨机无冲突同步**：基于设备独占的不可变小分段事件流（`_wechat_events/devices/<device_id>/YYYY-MM/seg_*.jsonl`）与跨机 `stable_dir` 确定性仲裁，配合 Syncthing 实现多台 Windows 电脑无缝合并。
- **托盘常驻 + 本地控制台**：普通用户权限静默运行（不弹 UAC），支持四色托盘状态机、按需 UAC/手动粘贴密钥恢复、Syncthing `127.0.0.1` API 监控、手动扫描清理孤儿媒体与一键移动硬盘冷备份。

## 默认独立运行目录（v1.1+）
- **Obsidian 仓库与同步区**：`D:\WxMemVault`（独立新建，不触碰原有 `D:\ObsidianVault`）
- **本机私有数据目录**：`D:\WxMemSyncData`（严禁同步）

## 快速使用

```powershell
# 1. 构建绿色便携包（输出至 dist\WxMemSync_Portable\）
.\.venv\Scripts\python.exe scripts\build_portable.py

# 2. 运行 CLI
.\.venv\Scripts\python.exe -m wxmemsync.mcp_server.cli --bootstrap D:\WxMemSyncData\local_bootstrap.json status
.\.venv\Scripts\python.exe -m wxmemsync.mcp_server.cli --bootstrap D:\WxMemSyncData\local_bootstrap.json search "关键词"

# 3. 启动系统托盘（启动即同步，随后按周期后台静默同步）
.\.venv\Scripts\pythonw.exe -m wxmemsync.service.tray --bootstrap D:\WxMemSyncData\local_bootstrap.json

# 4. 启动 stdio MCP Server
.\.venv\Scripts\python.exe -m wxmemsync.mcp_server.server --bootstrap D:\WxMemSyncData\local_bootstrap.json
```

## 文档
- 完整技术架构规范：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 换机冷拷贝、云中继与 MCP 接入指南：[docs/MIGRATION_GUIDE.md](docs/MIGRATION_GUIDE.md)
