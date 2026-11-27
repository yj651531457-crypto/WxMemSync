# WxMemSync

PC 微信 4.x 聊天记录增量同步与 AI 长期记忆仓库工具（基于「留痕 WeChatMsg」`wx4/` 引擎）。

## 核心特性
- **只读微信本体**：通过临时快照（含 `-wal` / `-shm`）增量解密必需数据库，永久保留历史记忆。
- **双层存储架构**：
  - 权威事实库 `archive.db`（SQLite + FTS5）：供本地 AI Agent / CLI / stdio MCP Server 毫秒级精准检索。
  - 只读投影层（Obsidian 按月分片 Markdown）：按 `30` 分钟对话静默分段，自动附加 Windows `READONLY` 属性，供人工浏览与 RAG 索引。
- **跨机无冲突同步**：基于设备隔离的不可变小分段事件流（`_wechat_events/devices/<device_id>/YYYY-MM/seg_*.jsonl`）与全局 `msg_uid` 单调并集，配合 Syncthing 实现多台 Windows 电脑无缝合并。
- **隐私与零外网约束**：程序自身不发起外网连接（Web UI 与 Syncthing API 均限定 `127.0.0.1`），密钥、明文库与 `archive.db` 严格隔离于本机私有目录。

## 默认独立运行目录（v1.1+）
- **Obsidian 仓库与同步区**：`D:\WxMemVault`（独立新建，不触碰原有 `D:\ObsidianVault`）
- **本机私有数据目录**：`D:\WxMemSyncData`（严禁同步）

## 文档与路线图
- 详细架构规范见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- **Phase 1**：核心增量同步引擎、事件流、SQLite 合并、按月只读 MD 渲染与主区媒体导出
- **Phase 2**：系统托盘常驻、按需 UAC 刷新密钥、本地 Web 控制台与 Syncthing REST API 联动
- **Phase 3**：CLI & stdio MCP Server 检索接口与绿色免安装便携包打包
