# WxMemSync 技术架构设计文档（Design RFC v1.1）

| 项目属性 | 内容 |
|---|---|
| **项目名称** | `WxMemSync`（PC 微信 4.x 聊天记录增量同步与 AI 长期记忆仓库） |
| **文档版本** | `v1.1 Final Design RFC`（评审定稿版） |
| **更新日期** | `2026-11-28` |
| **目标平台** | Windows 10 / 11（64-bit），PC 微信 4.x（4.0 / 4.1 / 4.2+） |
| **底层依赖** | 开源项目「留痕 WeChatMsg」4.x 适配引擎（`wx4/` 外置源码模块） |
| **同步与消费基础设施** | Syncthing（跨机无冲突同步 + 可选加密云中继） + Obsidian（只读知识浏览与插件 RAG） + 本地 AI Agent / MCP |

> **文档说明**：本文档基于 `v1.0 Design RFC` 经多轮需求评审与边界拷打后定稿，完全自包含，可直接作为工程实现与验收依据。文中所有基线统计指标均来自目标环境脱敏汇总，所有示例会话与路径均已脱敏，不含任何真实密钥或个人聊天隐私。

---

### v1.0 -> v1.1 核心定稿修订摘要

| 维度 | v1.1 最终决策 |
|---|---|
| **账号与存储隔离** | 锁定单一主力微信号（`vault_meta.json` 强校验防串号）；本机私有目录与 Vault/同步目录均支持自定义非系统盘路径，并解耦同步区与 MD 输出路径以便未来切换网盘。 |
| **同步与迁移机制** | 跨机事件流由追加写升级为**不可变小分段文件**；新增移动硬盘**冷拷贝首同步**、便携目录克隆防撞号（`MachineGuid`）、路径缺失熔断，以及 Syncthing 本机 REST API 状态深度联动。 |
| **增量抽取与撤回** | 抽取水位线改以表内单调递增的 `local_id` 为主（兼容手机历史记录后补迁移）；新增最近 `5` 分钟滑动窗口回检，撤回消息保留已捕获原话并附加 `[已撤回]` 标记；微信端删除对话不触发记忆库删除（永久留存）。 |
| **数据范围与密钥检索** | **全面面向 AI 开放私聊、星标群及「文件传输助手」/自聊窗口**，支持 AI 检索散落在聊天与配置文件中的密码/密钥；原隐私名单收敛为默认留空的「彻底忽略名单」（仅向前生效）；旧版 `1,069` 个 MD 直接弃用，全新冷启动构建。 |
| **信息密度与排版** | 群昵称自动对齐 `contact.db` 主备注；V1 支持合并转发递归展开、链接卡片提取、收发文件本地路径记录及 `<= 64 KB` 纯文本/配置文件内容抽取；MD 增加 `30` 分钟对话静默分段（`#### HH:MM`）并自动设置 Windows `READONLY` 只读属性。 |
| **媒体、搜索与扩展** | 主区媒体过滤极小表情包，会话降级时按引用计数清理孤儿媒体；V2 图片支持 `media_pending.jsonl` 延迟补解；FTS5 `trigram` 遇 `< 3` 字中文短词自动回退 `LIKE` 精准匹配；MCP 默认仅检索主记忆区；数据库预留 V2 离线 OCR、语音 ASR 与可选识图字段。 |

---

## 1. 背景、目标与现状诊断

### 1.1 核心目标与约束
1. **核心链路**：自动、只读地从本地 PC 微信 4.x 客户端采集聊天记录，沉淀为**高信噪比、跨机一致、永久留存、可长期演进**的个人记忆仓库，同时服务两类 AI 消费场景：
   - **本地 AI Agent / CLI / MCP**：通过结构化索引实现毫秒级关键词、时间线、联系人、密码/密钥/配置文件线索及上下文窗口检索，避免直接读取超大文本文件导致上下文窗口溢出。
   - **Obsidian 人工浏览 + 知识库 RAG**：通过目录稳定、按月分片且按对话话题自然分节的只读 Markdown 笔记，支持在 Obsidian 内人工翻阅、双链引用，并兼容 ima / Smart Connections 等知识库插件的向量索引。
2. **核心检索诉求（包含密码、密钥与配置文件线索）**：用户明确要求大模型能够跨私聊、星标群及「文件传输助手」精准找回历史聊天中保存的账号密码、API 密钥、服务器配置及小型文本/配置文件，因此主记忆区默认对 AI 全面开放，并通过系统锁屏与同步层加密保障数据安全。
3. **底层依赖与零门槛迁移**：内置并封装「留痕 WeChatMsg」的 `wx4/` 适配能力，打包为**绿色免安装便携目录**。配合移动硬盘冷拷贝与 Syncthing 增量同步，换机或新增 Windows 电脑时拷贝即可运行，无需预先配置 Python 环境。
4. **运行模式与初始化策略**：启动后先完成一轮同步，随后常驻后台按固定间隔静默增量同步；日常普通权限运行不弹 UAC，全屏游戏或专注工作时不抢占焦点。本项目**不兼容/不迁移旧原型遗留的 `1,069` 个旧 `.md` 文件**，直接在全新目标目录从微信本地数据库重新构建干净仓库。

### 1.2 现状勘测基准（Baseline）
基于原型环境实测数据（脱敏汇总）：
- **旧版 Markdown 现状**：共 `1,069` 个 `.md` 文件，总大小 `51.01 MB`（私聊 `779` 个、群聊 `289` 个、索引文件 `1` 个）。
- **体积极度偏态分布**：
  - `< 20 KB`：`836` 个会话；
  - `20 KB ~ 100 KB`：`145` 个会话；
  - `100 KB ~ 512 KB`：`68` 个会话；
  - `>= 512 KB`：`20` 个头部高频会话，最大群聊单文件达 **`4.34 MB`**，最大私聊单文件达 **`3.66 MB`**。
- **分片粒度实测对比**：
  - **不拆分（一会话一文件）**：`1,069` 文件，最大单文件 **`4.34 MB`**；
  - **按年分片（`YYYY.md`）**：`1,370` 文件，最大单文件仍高达 **`4.09 MB`**；
  - **按月分片（`YYYY-MM.md`，仅生成有消息月份）**：`3,841` 文件，最大单文件降至 **`1.44 MB`**，且历史月份文件永久冻结。
- **媒体与解密基准**：存量媒体索引约 `65,706` 张图片与 `11,237` 个视频；仅解密有变化的 `11` 个分片数据库耗时约 `2` 秒。

### 1.3 原型暴露的工程痛点（已全部在 v1.1 架构中闭环解决）
1. **单文件超大 MD 反复全量重写** -> 改为按月分片 + 增量渲染 + 对话静音分节。
2. **漏判 `-wal` 导致新消息延迟或丢失** -> 改为 `.db` + `.db-wal` 双签名检测。
3. **无效全量解密与全量扫描** -> 改为必要库白名单过滤 + `local_id` 增量水位线抽取。
4. **多机并发冲突与互不为超集的覆盖丢数据** -> 改为设备独占不可变小分段事件流 + 本地单调并集合并 + `.md` 排除跨机同步。
5. **水群噪声污染 AI 记忆** -> 改为底层全留存 + Obsidian 目录分层 + MCP 默认仅检索主记忆区。
6. **权限耦合、计划任务静默罢工与 Syncthing 断联无感知** -> 改为普通权限托盘常驻 + 按需 UAC 刷新密钥 + 手动填密钥兜底 + Syncthing 本机 API 健康监测。

---

## 2. 核心架构原则与端到端数据流

### 2.1 五大核心原则
1. **只读微信本体 + 记忆永久留存**：采集与解密全程基于临时快照（含 `-wal` / `-shm`），绝对不写微信原始目录；用户在微信客户端删除对话或清理存储空间，**绝不反向删除**已归档的记忆库数据。
2. **双层分离 + 只读投影防误改**：
   - **权威事实层（`archive.db`，SQLite + FTS5）**：汇总去重后的唯一真相源，供本地 AI Agent / CLI / MCP 精准结构化查询。
   - **只读投影层（`微信聊天/**/*.md`）**：由本地 `archive.db` 单向渲染生成，自动附加 Windows `READONLY` 文件属性防止在 Obsidian 中误写批注被覆盖，且不参与跨机同步。
3. **设备写隔离 + 不可变分段 + 消息级单调并集**：每台 Windows 电脑仅在各自设备目录下生成**写完即封口的不可变 `.jsonl` 小分段文件**（天然零冲突、对 Syncthing 最友好）；每台电脑聚合全设备事件流，按全局唯一 `msg_uid` 做只增不减合并。
4. **单账号强锁 + 路径安全熔断**：同步区通过 `vault_meta.json` 强绑定唯一主力微信号（`owner_wxid`）；支持便携目录跨机防克隆撞号（`MachineGuid`）与存储目录缺失熔断。
5. **零外网 + 权限分离 + 源码外置**：主程序不发起任何外网连接（Web UI 与 Syncthing API 均严格限定 `127.0.0.1` 回环）；日常普通用户权限静默运行，密钥失效时按需 UAC 提权或手动导入兜底；`wx4/` 源码外置便于微信升级热修。

### 2.2 端到端系统架构图

```mermaid
flowchart TD
    WX["微信 4.x 本地目录 (db_storage + -wal, 只读快照)"] -->|"1. owner_wxid 校验 + 双签名检测 + 必要库增量解密"| PRIV["本机私有目录 (可自定义至 D:\WxMemSyncData\<wxid>)"]
    PRIV -->|"keys / decrypted / watermarks.json (绝不同步)"| EXT["2. local_id 水位线抽取 + 5分钟撤回回检 + 小文本文件读取"]
    EXT -->|"3a. 写入本机独占不可变分段"| EVT["同步区/_wechat_events/devices/PC-A/YYYY-MM/seg_*.jsonl"]
    EXT -->|"3b. 主区过滤后图片与封面"| MED["同步区/微信聊天/_media/ (按 MD5 内容寻址)"]

    EVT <-->|"Syncthing 同步 (可经移动硬盘首拷 / 可选加密云中继)"| OTHER["其他 Windows 电脑 (PC-B 等)"]
    MED <-->|"Syncthing 同步 (写后不可变 + 孤儿清理)"| OTHER
    META["同步区/_wechat_events/ (vault_meta.json + rules.json)"] <-->|"Syncthing 同步"| OTHER

    STAPI["本机 Syncthing REST API (127.0.0.1:8384)"] -.->|"状态/对端在线/进度监测"| TRAY["系统托盘 + 本地 Web 诊断台"]

    EVT -->|"4. 消费全设备分段并单调合并 (INSERT OR IGNORE)"| DB["本机权威事实库 (archive.db: SQLite + FTS5)"]
    META --> DB

    DB -->|"5a. 默认主记忆区毫秒级检索 (支持切全量)"| AI["CLI + stdio MCP Server (Antigravity / WorkBuddy)"]
    DB -->|"5b. 单向按月 + 30min分节渲染 (设 READONLY, .stignore 排除)"| OBS["Obsidian 视图层 (私聊 / 重要群聊 / 其他群聊)"]
```

### 2.3 双机无冲突合并与冷拷贝原理图

```mermaid
flowchart LR
    A["PC-A 主电脑 (1-10月全量)"] -->|"写 PC-A 独占分段"| EA["devices/PC-A/YYYY-MM/seg_*.jsonl"]
    EA -->|"首次: 移动硬盘冷拷贝整包至 PC-B 硬盘"| ST["Syncthing 绑定核对指纹 (零流量跳过存量, 日常仅传小分段)"]
    B["PC-B 备用机 (11月新增)"] -->|"写 PC-B 独占分段"| EB["devices/PC-B/YYYY-MM/seg_*.jsonl"]
    EB --> ST

    ST --> DBA["PC-A 本地合并 A+B -> archive.db (1-11月全量)"]
    ST --> DBB["PC-B 本地合并 A+B -> archive.db (1-11月全量)"]

    DBA --> MDA["PC-A 本地渲染只读 MD (路径与内容 100% 一致)"]
    DBB --> MDB["PC-B 本地渲染只读 MD (路径与内容 100% 一致)"]
```

**数学保证**：因 `PC-A` 永不修改 `devices/PC-B/`，`PC-B` 永不修改 `devices/PC-A/`，且单个 `seg_*.jsonl` 一旦原子落盘即永久不可变，磁盘写入集合严格不相交；合并算子与跨机 `stable_dir` 仲裁规则均满足**幂等性、交换律与结合律**，故只要 Syncthing 达成最终一致，两台电脑产出的 `archive.db`、目录名与全部 `.md` 文件在内容和路径上**100% 严格一致**。

---

## 3. 关键架构决策记录（ADR）

### ADR-1：程序形态、绿色便携与防克隆撞号
- **最终决策**：采用 **「绿色免安装便携目录（内置官方精简 Python 3.12 Embedded ~45 MB + 源码外置） + 系统托盘常驻 + 按需启动本地 Web 配置页（`127.0.0.1`） + 同核 CLI/MCP」**。
- **防克隆撞号机制**：`local_bootstrap.json` 绑定本机硬件指纹（Windows 注册表 `MachineGuid` 的 SHA-256 哈希）。当用户通过移动硬盘把整个便携目录直接拷到新电脑启动时，程序自动识别到指纹变化，立刻生成全新的 `device_id`、清空旧机 Syncthing API Key，并弹出路径确认向导，彻底杜绝两台电脑冒用同一 `device_id` 写入同一个事件目录。
- **否决 PyInstaller 单文件 EXE / 重型 GUI 框架**：避免内存读取触发杀软启发式误报、避免微信大版本更新后需要重新编译分发、保持轻量无黑框运行。

### ADR-2：双层存储、解耦路径与只读 Markdown 视图
- **最终决策**：直接将 `wx4/` 作为 Python 采集库调用，构建 `SQLite + FTS5` 权威库与单向按月分片只读 Markdown 视图的双层架构。
- **存储路径自定义与逻辑解耦**：
  1. **本机私有目录**（默认 `%LOCALAPPDATA%\WxMemSync\`）与 **Obsidian Vault 目录**均可在首次引导与 Web 控制台自由指定至大容量非系统盘（如 `D:\WxMemSyncData\`），强校验二者不可重叠或互为父子目录。
  2. **同步区（`sync_root`）与 MD 渲染输出区（`md_output_root`）逻辑解耦**：默认均位于 `<ObsidianVault>` 内（分别对应 `_wechat_events/`、`微信聊天/_media/` 与 `微信聊天/`），但配置层允许独立指向不同目录——未来若需从 Syncthing 切换为不支持 `.stignore` 的网盘（如 OneDrive、坚果云、NAS），只需将 `sync_root` 指向网盘同步目录、保持 `md_output_root` 在本地即可零代码改造平滑切换。
- **防误改只读保护**：每次原子写入 `.md` 完成后，自动为该文件设置 Windows `FILE_ATTRIBUTE_READONLY` 属性（下次需增量重写时由程序临时解除 -> 原子替换 -> 重新加锁），杜绝用户在 Obsidian 中误写批注后被自动同步覆盖。

### ADR-3：多端不可变分段同步、移动硬盘冷首拷与云中继演进
- **最终决策**：事件流采用**不可变小分段文件**（`devices/<device_id>/YYYY-MM/seg_<unix_ts>_<seq>.jsonl`），每轮仅当存在新事件时原子生成并永久冻结，消除持续追加写带来的 Syncthing 哈希重算与半截行竞态。
- **同步与隔离清单**：

| 目录 / 文件路径 | Syncthing 状态 | 归属与职责 |
|---|---|---|
| `Vault/Obsidian笔记/` 等用户手写目录 | ✅ 直接同步 | 用户日常手动编辑的笔记，保持原样 |
| `sync_root/_wechat_events/vault_meta.json` | ✅ 同步 | 绑定唯一 `owner_wxid` 账号锁与协议版本 |
| `sync_root/_wechat_events/rules.json` | ✅ 同步 | 星标群、隐藏群、忽略名单与目录手动重命名映射 |
| `sync_root/_wechat_events/devices/<device_id>/YYYY-MM/seg_*.jsonl` | ✅ 同步 | 各设备独占不可变分段事件流，写后永不修改 |
| `sync_root/微信聊天/_media/` | ✅ 同步 | 主记忆区过滤后的图片与视频封面（MD5 命名，写后不可变） |
| `md_output_root/**/*.md`（默认 `Vault/微信聊天/**/*.md`） | ❌ `.stignore` 排除 | 各机本地确定性生成并设为只读，彻底消灭 `.sync-conflict` |
| `<local_private_dir>/<wxid>/`（可自定义至 D 盘） | ❌ 严禁同步 | 密钥、Syncthing API Key、`decrypted/`、`archive.db`、水位线与游标 |

- **冷拷贝首同步与云端扩展**：支持一号机完成后经移动硬盘冷拷贝至二号机内置硬盘，Syncthing 核对指纹零流量跳过存量；同时天然兼容在用户赠送的云服务器额度上部署第 3 台 **Syncthing 加密中继节点**（开启 Syncthing 原生「不受信任设备加密」），彻底解决两台电脑不同时开机的问题。

### ADR-4：单账号强锁、`local_id` 水位线、撤回回检与密钥双轨兜底
- **单账号强锁**：采集前校验当前微信登录账号与 `vault_meta.json` 中的 `owner_wxid` 一致；若临时登录其他账号，立即暂停本机采集并置托盘黄灯，绝不污染仓库。
- **双签名 + 必要库过滤**：对白名单源库（`contact.db`、`session.db`、`message_*.db`、`message_resource.db`、以及 V2 所需的 `media_*.db`）同时比对 `.db` 与 `.db-wal` 的 `(mtime_ns, size)` 签名。
- **`local_id` 主水位线（兼容手机历史迁移）**：对每张 `Msg_<md5>` 表，改以单表内写入顺序严格单调递增的 `local_id` 作为主增量游标（`WHERE local_id > ? ORDER BY local_id ASC`），辅以表行数 / 最大 `local_id` 回退检测（应对表重建）。无论何时从手机迁移多年前的旧记录，均可自动捕获无损补齐。
- **5 分钟滑动窗口撤回回检**：每轮增量抽取后，对当前发生变更的会话额外扫描最近 `5` 分钟（`create_time >= now - 300`）内的消息；若已入库消息在源库变为撤回状态（如 `local_type = 10000`），发射 `msg_recall` 修订事件，**保留原话并打上 `[已撤回]` 标记**。
- **权限分离 + 手动导入密钥兜底**：日常普通用户权限运行；密钥失效或新增分片时托盘变红，支持「一键 UAC 提权自动刷新」与「Web 控制台手动粘贴 `raw key` / `passphrase`」双轨恢复，应对微信大版本升级导致的临时偏移失效。

### ADR-5：信噪比分层、密码/文件检索开放与媒体生命周期
- **主记忆区全面开放（`tier = 'primary'`）**：
  - 包含**全部 1 对 1 私聊**、**星标重要群**，以及**硬保护强制归入主区的「文件传输助手（`filehelper`）」和「自聊窗口（`owner_wxid`）」**，绝不被误过滤。
  - 渲染至 `微信聊天/私聊/` 与 `微信聊天/重要群聊/`，作为 MCP 默认检索域与 RAG 索引区。
- **归档与忽略边界**：
  - **普通群聊（`tier = 'archive'`）**：渲染至 `微信聊天/其他群聊/`，默认不导媒体，MCP 默认不检索（支持显式切全量）。
  - **隐藏黑名单（`tier = 'hidden'`）**：仅存 `archive.db` 备查，不渲染 MD，不导媒体。
  - **彻底忽略名单（`ignore_list`，原隐私名单重构）**：**默认完全留空**，仅供用户主动屏蔽纯广告/垃圾号；在采集阶段硬拦截，**仅向前生效**（不回溯擦除历史已同步事件与媒体）。公众号/服务号（`biz_message_*` / `gh_*`）默认忽略。
- **高价值复合消息与小配置文件深度提取**：
  - **人物实体对齐**：通过 `sender_wxid` 关联 `contact.db` 提取主备注名 `canonical_sender_name` 并入全文索引，消除同一人在私聊与多群聊间的昵称分裂。
  - **复合消息解析（V1）**：递归展开合并转发聊天记录（`appmsg_type = 19`）；提取网页/公众号文章卡片的标题、摘要与 URL；记录所有收发文件的文件名、大小及**本机微信存储路径**。
  - **小文本/配置文件内容抽取（V1）**：针对收发的轻量纯文本/配置文件（后缀匹配 `.txt`, `.md`, `.json`, `.env`, `.pem`, `.ini`, `.yaml`, `.yml`, `.conf`, `.cfg`, `.csv`, `.log` 且体积 `<= 64 KB`、可正常解码为 UTF-8/GBK 文本），在采集时自动读取正文存入消息事件与全文索引，让 AI 跨设备直接检索其中的密码、密钥与配置项；大文档（PDF/Word/Excel 等）保留文件名与本地路径，供本地 Agent 按需定位查阅。
- **主区媒体过滤、孤儿清理与延迟补解**：
  - 主记忆区导出图片与视频封面（不导大体积 `.mp4`），按最小尺寸/体积阈值（例如跳过 `< 5 KB` 或宽高均 `< 128 px` 的极小表情包/图标）过滤低价值杂图。
  - 当群聊取消星标（由 `primary` 降级为 `archive`/`hidden`）时，基于 `media_refs` 引用计数表安全删除不再被任何 `primary` 会话引用的孤儿媒体文件。
  - 缺失 `kvcomm` 缓存或未下载 `.dat` 原图导致的 V2 图片解密失败，记入 `media_pending.jsonl`，正文先落占位符，后续条件就绪自动补解并重渲染对应月份 `.md`。

### ADR-6：AI 检索策略、Syncthing 联动与 V2 扩展预留
- **FTS5 中文短词回退**：坚持使用 SQLite 原生 FTS5 `trigram` 分词器（不引入 `jieba` 保持轻量）；查询词长度 `< 3` 时自动回退为索引范围收缩后的 `LIKE '%query%'` 精准匹配。
- **MCP 默认检索域保护**：所有 MCP 检索工具默认 `tier = 'primary'`，防止普通群和隐藏水群噪声干扰严肃问答；用户有需要时可显式传参 `tier = 'all'` 检索全库。
- **Syncthing 本机 API 深度联动**：在本地配置中支持填入本机 Syncthing REST API（严格限定 `127.0.0.1`）与 API Key，在 Web 控制台实时展示 Syncthing 运行状态、对端在线/离线状态、同步百分比与 `.sync-conflict` 冲突扫描结果。
- **V2 多模态扩展字段预留**：在 `messages` 表与 `messages_fts` 索引中提前预留 `transcript`（V2 离线语音 ASR）、`ocr_text`（V2 空闲时纯本地离线截图 OCR，默认仅识别新增图片 + 可选指定联系人补扫）与 `image_caption`（V2+ 可选手动触发识图描述），未来升级零表结构迁移成本。

---

## 4. 详细模块与数据结构设计

### 4.1 三层目录布局与 `.stignore` 规范

#### A. 便携程序目录（可放于任意路径，如 `D:\Tools\WxMemSync\`，支持冷拷贝至新机）
```text
WxMemSync/
├── WxMemSync.exe               # 轻量原生无黑框启动器（调用内置 pythonw）
├── runtime/                    # 官方 Python 3.12 Windows Embeddable + 预装依赖（~45 MB）
├── src/
│   ├── wx4/                    # 「留痕」4.x 驱动层（外置源码，微信升级可单独替换）
│   ├── core/                   # 增量解密、local_id 抽取、小文本提取、分段事件流、SQLite 合并、MD 渲染、媒体管理
│   ├── service/                # 托盘状态机、Syncthing API 客户端、定时调度、本地 Web UI、提权刷新密钥入口
│   └── mcp_server/             # stdio MCP Server 与 CLI 检索入口
└── local_bootstrap.json        # 本机引导配置（绑定 machine_guid_hash、device_id、私有目录/同步区/输出区路径）
```

#### B. 本机私有隔离目录（默认 `%LOCALAPPDATA%\WxMemSync\<wxid>\`，支持自定义至如 `D:\WxMemSyncData\<wxid>\`，严禁跨机同步）
```text
<local_private_dir>/<wxid>/
├── local_secrets.json          # 本机敏感配置（如 Syncthing 本机 API Key，严禁同步）
├── wx4_keys.json               # 微信各加密数据库 AES enc_key（支持自动提取 + 手动导入）
├── wx4_img_key.txt             # V2 图片 16 字节 AES 密钥
├── watermarks.json             # 源库双签名 + 各表 local_id 抽取水位线 + 行数校验
├── event_cursors.json          # 本机已消费各设备不可变分段文件名清单
├── decrypted/                  # 仅存放白名单必要库的只读明文 SQLite 副本
├── archive.db                  # 本机合并后的权威事实库（SQLite + FTS5）
├── media_pending.jsonl         # V2 图片延迟补解队列
└── logs/
    └── wxmemsync.log           # 滚动日志（严格脱敏，不打印聊天正文、小文件内容及密钥）
```

#### C. 同步区与 Obsidian Vault 目录结构（默认同处 `<ObsidianVault>`，配置层支持分离）
```text
<ObsidianVault>/
├── .stignore
├── Obsidian笔记/               # 用户手写笔记（Syncthing 同步）
├── _wechat_events/             # Syncthing 同步区（sync_root）
│   ├── vault_meta.json         # 单主力微信号身份锁（owner_wxid）
│   ├── rules.json              # 共享分组规则（starred/hidden/ignore_list/dir_overrides）
│   └── devices/
│       ├── DESKTOP-MAIN/
│       │   └── 2026-11/
│       │       ├── seg_1795852800_001.jsonl   # 写完即封口，永久不可变
│       │       └── seg_1795854600_002.jsonl
│       └── LAPTOP-TRAVEL/
│           └── 2026-11/
│               └── seg_1795860000_001.jsonl
└── 微信聊天/
    ├── _media/                 # Syncthing 同步区（仅主区过滤后的图片与视频封面，MD5 命名）
    │   ├── image/
    │   └── video/
    ├── _聊天索引.md            # .stignore 排除（本机本地渲染，READONLY）
    ├── 私聊/                   # .stignore 排除（主记忆区，含文件传输助手，READONLY）
    │   └── <stable_dir>/
    │       ├── 2026-10.md
    │       └── 2026-11.md
    ├── 重要群聊/               # .stignore 排除（主记忆区，READONLY）
    │   └── <stable_dir>/
    │       └── 2026-11.md
    └── 其他群聊/               # .stignore 排除（归档降噪区，READONLY）
        └── <stable_dir>/
            └── 2026-11.md
```

**强制 `.stignore` 规则**（由程序启动与配置变更时自动体检/一键修复）：
```gitignore
// WxMemSync managed rules: 渲染视图由各设备本地确定性生成，严禁跨机同步
微信聊天/*.md
微信聊天/私聊
微信聊天/重要群聊
微信聊天/其他群聊
```
*(说明：`_wechat_events/` 与 `微信聊天/_media/` 保持正常同步；若未来切换网盘并将 `sync_root` 与 `md_output_root` 拆分为两个物理目录，则不依赖 `.stignore`。)*

---

### 4.2 跨机事件流与共享元数据协议（`_wechat_events/`）

所有设备分段文件均遵循**原子写后不可变**原则（写入 `.tmp -> flush + fsync -> os.replace` 为 `seg_<unix_ts>_<seq>.jsonl`），每行一条完整 UTF-8 JSON 对象。

#### 1. 账号绑定锁（`vault_meta.json`）
```json
{
  "schema_version": 2,
  "owner_wxid": "wxid_primary_owner_001",
  "created_at": "2026-11-28T00:30:00+08:00",
  "created_by_device": "DESKTOP-MAIN"
}
```

#### 2. 共享规则（`rules.json`）
```json
{
  "version": 2,
  "updated_at": "2026-11-28T00:35:00+08:00",
  "always_primary": ["filehelper"],
  "starred_groups": ["1234567890@chatroom"],
  "hidden_groups": ["9876543210@chatroom"],
  "ignore_list": [],
  "ignore_biz": true,
  "dir_overrides": {},
  "media_filter": {
    "min_file_bytes": 5120,
    "min_edge_px": 128
  },
  "small_text_file": {
    "enabled": true,
    "max_bytes": 65536,
    "extensions": [".txt", ".md", ".json", ".env", ".pem", ".ini", ".yaml", ".yml", ".conf", ".cfg", ".csv", ".log"]
  }
}
```

#### 3. 消息事件（`ev = "msg"`）
```json
{
  "v": 2,
  "ev": "msg",
  "device_id": "DESKTOP-MAIN",
  "session_wxid": "filehelper",
  "msg_uid": "svr:8472910384729103",
  "server_id": 8472910384729103,
  "create_time": 1795852800,
  "sort_seq": 1795852800001,
  "sender_wxid": "wxid_primary_owner_001",
  "sender_name": "我",
  "canonical_sender_name": "我",
  "is_sender": 1,
  "msg_type": 49,
  "kind": "file",
  "text": "[文件] prod_api_keys.env (1.2 KB)",
  "file_name": "prod_api_keys.env",
  "file_local_path": "D:\\WeChatFiles\\wxid_primary_owner_001\\msg\\file\\2026-11\\prod_api_keys.env",
  "file_content": "OPENAI_BASE_URL=https://example.internal\nSERVICE_PORT=8080\n",
  "extra": {
    "appmsg_type": 6,
    "file_size": 1228
  },
  "media_md5s": []
}
```

#### 4. 撤回状态修订事件（`ev = "msg_recall"`）
当 5 分钟滑动窗口检测到已被采集的 `msg_uid` 变为撤回状态时发射：
```json
{
  "v": 2,
  "ev": "msg_recall",
  "device_id": "DESKTOP-MAIN",
  "session_wxid": "wxid_example001",
  "msg_uid": "svr:8472910384729999",
  "observed_at": 1795852920
}
```
消费端执行 `UPDATE messages SET is_recalled = 1 WHERE session_wxid = ? AND msg_uid = ?`，**严格保留原捕获的 `text` 正文**并标记对应月份为脏以重渲染 `[已撤回]` 标识。

#### 5. 会话元数据与 `stable_dir` 跨机确定性仲裁（`ev = "session_meta"`）
```json
{
  "v": 2,
  "ev": "session_meta",
  "device_id": "DESKTOP-MAIN",
  "session_wxid": "wxid_example001",
  "display_name": "张三-客户",
  "proposed_stable_dir": "张三",
  "is_group": 0,
  "observed_at": 1795852800
}
```
**跨机 `stable_dir` 一致性算法（彻底消除多机目录分裂）**：
- 若 `rules.json` 的 `dir_overrides[session_wxid]` 存在手动指定值，以手动值为最高优先级。
- 否则，每个设备合并全部设备的 `session_meta` 事件时，按确定性键 `(first_observed_at ASC, device_id ASC)` 选出该 `session_wxid` 的**最早声明者**所提出的 `proposed_stable_dir` 作为唯一基准名；若与已有会话发生目录名碰撞，按 `session_wxid` 字典序固定为后序会话追加 `_<wxid_md5_6>`。
- 由此保证：无论两台电脑以何种顺序同步事件流、也无论何时修改备注，最终在所有电脑上计算出的 `stable_dir` **100% 严格一致**，Obsidian 双链永不断裂。

#### 6. `msg_uid` 全局确定性主键规则
- **常规消息（`server_id > 0`）**：`msg_uid = f"svr:{server_id}"`。
- **本地/系统消息（`server_id == 0` 或空）**：`msg_uid = f"loc:{create_time}:{msg_type}:{sender_wxid}:{sha1_hex_16}"`。

---

### 4.3 `archive.db` SQLite Schema（完整 DDL）

```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

-- 1. 会话主表
CREATE TABLE IF NOT EXISTS sessions (
    session_wxid       TEXT PRIMARY KEY,
    display_name       TEXT NOT NULL,
    stable_dir         TEXT NOT NULL UNIQUE,      -- 跨机确定性仲裁生成，防改备注断链
    dir_origin_ts      INTEGER NOT NULL DEFAULT 0,-- 用于跨机确定性仲裁 (min observed_at, device_id)
    dir_origin_device  TEXT NOT NULL DEFAULT '',
    is_group           INTEGER NOT NULL DEFAULT 0,
    tier               TEXT NOT NULL DEFAULT 'primary', -- 'primary' | 'archive' | 'hidden'
    last_msg_time      INTEGER NOT NULL DEFAULT 0,
    msg_count          INTEGER NOT NULL DEFAULT 0,
    meta_updated_at    INTEGER NOT NULL DEFAULT 0
);

-- 2. 消息权威事实表（单调并集，永久留存）
CREATE TABLE IF NOT EXISTS messages (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    session_wxid          TEXT NOT NULL,
    msg_uid               TEXT NOT NULL,
    server_id             INTEGER NOT NULL DEFAULT 0,
    create_time           INTEGER NOT NULL,
    sort_seq              INTEGER NOT NULL DEFAULT 0,
    sender_wxid           TEXT NOT NULL DEFAULT '',
    sender_name           TEXT NOT NULL DEFAULT '',       -- 群内当时的昵称/显示名
    canonical_sender_name TEXT NOT NULL DEFAULT '',       -- contact.db 主备注名（人物实体对齐）
    is_sender             INTEGER NOT NULL DEFAULT 0,
    msg_type              INTEGER NOT NULL,
    kind                  TEXT NOT NULL,
    text                  TEXT NOT NULL DEFAULT '',       -- 正文（含合并转发展开、链接卡片摘要等）
    is_recalled           INTEGER NOT NULL DEFAULT 0,     -- 1 表示已撤回（保留原 text）
    file_name             TEXT NOT NULL DEFAULT '',       -- 收发文件名
    file_local_path       TEXT NOT NULL DEFAULT '',       -- 源设备微信本地文件路径
    file_content          TEXT DEFAULT NULL,              -- V1 小型纯文本/配置文件（<=64KB）抽取内容
    extra_json            TEXT NOT NULL DEFAULT '{}',
    media_md5s            TEXT NOT NULL DEFAULT '[]',
    transcript            TEXT DEFAULT NULL,              -- V2 离线语音 ASR 预留字段
    ocr_text              TEXT DEFAULT NULL,              -- V2 离线本地截图 OCR 预留字段
    image_caption         TEXT DEFAULT NULL,              -- V2+ 可选识图描述预留字段
    source_device         TEXT NOT NULL,
    inserted_at           INTEGER NOT NULL,
    UNIQUE(session_wxid, msg_uid)
);

CREATE INDEX IF NOT EXISTS idx_msg_session_time
    ON messages(session_wxid, create_time, sort_seq, id);
CREATE INDEX IF NOT EXISTS idx_msg_time
    ON messages(create_time);
CREATE INDEX IF NOT EXISTS idx_msg_sender
    ON messages(sender_wxid, create_time);
CREATE INDEX IF NOT EXISTS idx_msg_file_name
    ON messages(file_name) WHERE file_name != '';

-- 3. 全文检索虚拟表（FTS5 trigram，短词由查询层自动回退 LIKE）
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text,
    file_name,
    file_content,
    transcript,
    ocr_text,
    image_caption,
    sender_name,
    canonical_sender_name,
    content='messages',
    content_rowid='id',
    tokenize='trigram'
);

-- 4. 触发器：保证 messages 与 messages_fts 自动同步
CREATE TRIGGER IF NOT EXISTS trg_msg_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(
        rowid, text, file_name, file_content,
        transcript, ocr_text, image_caption,
        sender_name, canonical_sender_name
    ) VALUES (
        new.id, new.text, new.file_name, COALESCE(new.file_content, ''),
        COALESCE(new.transcript, ''), COALESCE(new.ocr_text, ''), COALESCE(new.image_caption, ''),
        new.sender_name, new.canonical_sender_name
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_msg_au
AFTER UPDATE OF text, file_name, file_content, transcript, ocr_text, image_caption, sender_name, canonical_sender_name ON messages BEGIN
    INSERT INTO messages_fts(
        messages_fts, rowid, text, file_name, file_content,
        transcript, ocr_text, image_caption,
        sender_name, canonical_sender_name
    ) VALUES (
        'delete', old.id, old.text, old.file_name, COALESCE(old.file_content, ''),
        COALESCE(old.transcript, ''), COALESCE(old.ocr_text, ''), COALESCE(old.image_caption, ''),
        old.sender_name, old.canonical_sender_name
    );
    INSERT INTO messages_fts(
        rowid, text, file_name, file_content,
        transcript, ocr_text, image_caption,
        sender_name, canonical_sender_name
    ) VALUES (
        new.id, new.text, new.file_name, COALESCE(new.file_content, ''),
        COALESCE(new.transcript, ''), COALESCE(new.ocr_text, ''), COALESCE(new.image_caption, ''),
        new.sender_name, new.canonical_sender_name
    );
END;

-- 5. 主区媒体跨会话引用表（支撑取消星标群时的孤儿媒体安全清理）
CREATE TABLE IF NOT EXISTS media_refs (
    media_md5      TEXT NOT NULL,
    session_wxid   TEXT NOT NULL,
    rel_path       TEXT NOT NULL,
    PRIMARY KEY(media_md5, session_wxid)
);

CREATE INDEX IF NOT EXISTS idx_media_refs_session
    ON media_refs(session_wxid);

-- 6. 按月增量渲染状态表
CREATE TABLE IF NOT EXISTS render_state (
    session_wxid   TEXT NOT NULL,
    month_key      TEXT NOT NULL,          -- 'YYYY-MM'
    tier           TEXT NOT NULL,          -- 若 tier 或 stable_dir 变更，精准清理旧路径文件
    rel_path       TEXT NOT NULL,
    content_hash   TEXT NOT NULL,
    msg_count      INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL,
    PRIMARY KEY(session_wxid, month_key)
);
```

---

### 4.4 Obsidian Markdown 渲染规范

每个 `(session_wxid, month_key)` 仅当该月存在消息且内容哈希、分层或目录路径发生变化时才执行原子更新：**临时解除目标文件 `READONLY` -> 写入 `.tmp` 并 `fsync` -> `os.replace` -> 重新设置 Windows `READONLY` 属性**。

- **Frontmatter 规范**：
```yaml
---
title: 张三-客户 (2026-11)
type: wechat-chat
tier: primary
tags: [微信聊天/私聊]
wxid: wxid_example001
month: "2026-11"
message_count: 142
date_range: "2026-11-01 -> 2026-11-28"
synced_at: "2026-11-28 00:35:10"
---
```
- **只读提示头**：
  `> 本文件由 WxMemSync 自动生成并设为只读保护，请勿直接修改正文；批注请在个人笔记中使用双链引用。`
- **日期 + 30 分钟静音话题分段排版**：
  - 按日期使用 `### YYYY-MM-DD` 分组；
  - 同一天内，当相邻两条消息的时间差 **`> 1800` 秒（30 分钟）** 时，自动插入二级时间小节标题 `#### HH:MM`（当日首条消息前同步插入起始时段标题），显著提升人工翻阅体验与 Obsidian / ima / Smart Connections 的 RAG 切片完整性。
- **特殊消息呈现规范**：
  - **人物名称**：群聊中若群昵称与主备注不同，显示为 `张三 (Alex-后端)`，兼顾一眼认人与原始群语境。
  - **撤回消息**：保留已捕获原文，在消息头标注 **`[已撤回]`**（如 `14:22 张三 [已撤回]: ...`）。
  - **复合消息**：合并转发消息使用缩进引用块完整展开；网页/文章卡片渲染为 `[标题](URL)` + 摘要；收发文件标注文件名、大小与本地路径，若已抽取小文本/配置文件正文（`<= 64 KB`），使用折叠/代码块附在消息下方便于搜索与人工查看。
  - **主区媒体**：嵌入相对 wiki 链接 `![[微信聊天/_media/image/<md5>.jpg]]`；视频嵌入封面并标注时长；暂未解出的待补图片显示 `[图片待补解]` 占位。

---

### 4.5 微信 4.x 增量采集与全链路执行步骤

单轮增量同步（`run_sync_cycle()`）严格按以下 **8 步** 执行：

1. **前置安全与健康熔断检查**：
   - 检查本机私有目录、`sync_root`、`md_output_root` 及 `vault_meta.json` 是否存在且可读写；若因盘符变更或目录缺失失败，**立即中止并置托盘黄灯告警，严禁自动新建空目录**。
   - 若已配置本机 Syncthing REST API，异步刷新 Syncthing 状态与 `.sync-conflict` 扫描结果。
2. **消费全设备不可变分段（优先）**：
   - 扫描 `_wechat_events/devices/*/*/` 下所有 `seg_*.jsonl`；跳过已在 `event_cursors.json` 中记录的已消费分段文件名，按序合入本机 `archive.db`（`INSERT OR IGNORE` 处理 `msg`，应用 `msg_recall` 与 `session_meta` 的 `stable_dir` 确定性仲裁），记录受影响的 `dirty_months`。
3. **账号锁与源库双签名检查**：
   - 校验本机当前微信账号与 `vault_meta.json` 中的 `owner_wxid` 一致；不一致则跳过本机采集并置托盘黄灯提示“检测到非主力微信账号，已暂停采集”（不阻塞 Step 2 远端合并与 Step 8 渲染）。
   - 检查白名单必需库的 `(db + -wal)` 双签名；无变化则跳过 Step 4–6。
4. **只读快照与增量解密**：
   - 复制变化的源库及 `-wal` / `-shm` 至临时目录，调用 `wx4.decrypt` 解密；写页竞争失败时退避 `300ms` 重试最多 `3` 次；HMAC 校验失败或发现未知新分片时置 `key_refresh_needed = True` 并红灯提醒（支持 UAC 自动刷新或手动粘贴密钥恢复）。
5. **`local_id` 水位线增量抽取 + 5 分钟撤回回检 + 小文件读取**：
   - 遍历 `message_*.db` 中各 `Msg_<md5>` 表（跳过 `ignore_list` 与 `gh_*` 公众号，强制放行 `filehelper` 与 `owner_wxid`）。
   - 检测表最大 `local_id` 是否发生回退（若表重建则重置游标全扫去重），否则执行 `WHERE local_id > ? ORDER BY local_id ASC` 增量抓取，关联 `contact.db` 补齐 `canonical_sender_name`。
   - 对本轮活跃会话额外扫描 `create_time >= now - 300` 的最近 5 分钟消息，比对状态变化生成 `msg_recall` 修订事件。
   - 对新增文件消息定位本机微信文件目录，记录 `file_local_path`；命中 `small_text_file` 规则且 `<= 64 KB` 的纯文本/配置文件自动读取并清洗写入 `file_content`。
6. **原子写出本机不可变分段并入库**：
   - 若有新事件，原子写出一个新分段 `_wechat_events/devices/<self_device_id>/<YYYY-MM>/seg_<unix_ts>_<seq>.jsonl`；随后同事务写入本机 `archive.db`、记录该分段至 `event_cursors.json` 并推进 `watermarks.json`（先写分段 -> 再落库 -> 最后推进水位线，确保崩溃绝不丢消息）。
7. **主区媒体过滤导出、延迟补解与孤儿清理**：
   - 仅对 `primary` 层新增消息导出满足尺寸/体积阈值的图片与视频封面至 `微信聊天/_media/` 并登记 `media_refs`；暂未解出的 V2 图片记入 `media_pending.jsonl`；同步重试 `media_pending.jsonl` 中已就绪的条目。
   - 若 `rules.json` 变更导致某群从 `primary` 降级为 `archive`/`hidden`，查询 `media_refs` 找出不再被任何 `primary` 会话引用的 `media_md5`，安全删除对应孤儿媒体文件并清理引用记录。
8. **增量按月渲染只读 MD**：
   - 仅重新渲染 `dirty_months` 及因 `rules.json` / `stable_dir` 变更受影响的月份 `.md` 文件（写完加 `READONLY` 属性），并更新 `_聊天索引.md`；清理旧分层/旧路径残留文件。

---

### 4.6 AI 消费接口（CLI + stdio MCP Server）

共享同一套 Python 查询层，内置 **Token 预算保护** 与 **默认主记忆区降噪**：

| MCP 工具名 / CLI 子命令 | 核心入参 | 返回内容与保护机制 |
|---|---|---|
| `list_sessions` | `query?`, `tier="primary"`, `limit=20` | 默认返回主记忆区（私聊 + 星标群 + 文件传输助手）匹配会话；传 `tier="all"` 可查全量。返回 `wxid`、备注、`tier`、活跃时间、消息数及本地目录路径。 |
| `search_messages` | `query`, `session_wxid?`, `tier="primary"`, `start_date?`, `end_date?`, `sender?`, `only_files=false`, `limit=20` | 默认仅搜 `primary`（可传 `tier="all"` 放开）。走 FTS5 `trigram`（查询词长度 `< 3` 时自动回退 `LIKE` 精准匹配），同时命中正文、文件名、小文本文件内容及主备注/群昵称；返回命中摘要、`is_recalled`、`file_local_path` 及锚点 `id`，单次上限 `30` 条。 |
| `get_message_context` | `session_wxid`, `anchor_id`, `before=10`, `after=10` | 以命中消息为中心拉取同一会话前后连续对话，自动还原真实语境与撤回标记。 |
| `get_session_timeline` | `session_wxid`, `start_date`, `end_date`, `limit=100`, `cursor?` | 按时间正序分页读取指定时间段完整对话流，单条超长文本（如大段转发或配置文件）自动截断并提示可调用明细查看，防爆上下文窗口。 |
| `get_file_record` | `session_wxid`, `msg_uid` | 返回该文件消息的完整元信息、源设备及本机匹配后的 `file_local_path`，若为已抽取的小文本/配置文件则返回完整 `file_content`，精准服务密码/密钥/配置查询。 |
| `get_sync_status` | 无 | 返回本机账号锁状态、各设备最后事件时间、密钥状态、Syncthing 本机 API 健康摘要及总消息数。 |

---

### 4.7 系统托盘、本地 Web 控制台与 Syncthing 深度联动

- **托盘状态机（`pystray`）**：
  - 🟢 **就绪/空闲**：本地同步与 Syncthing 监测均正常；
  - 🔵 **同步中**：正在增量解密/合并/渲染；
  - 🟡 **降级/提醒**：以下任一情况触发——微信未登录、检测到非主力微信号、目标磁盘/路径缺失熔断、Syncthing 未运行/报错/出现 `.sync-conflict` 冲突文件、或存在待补解 V2 图片；
  - 🔴 **需要处理**：`wx4_keys.json` 失效或微信版本变更，点击打开指引（支持 UAC 一键刷新或跳转 Web 控制台手动粘贴密钥）。
- **托盘菜单**：`立即同步` / `刷新微信密钥（需管理员）` / `打开配置面板` / `打开 Obsidian 聊天目录` / `开机自启开关` / `退出`。
- **单实例与休眠防重入**：Windows Named Mutex 确保单实例；单线程任务队列合并并发触发请求。
- **按需本地 Web 控制台（`127.0.0.1:<随机空闲端口>` + 一次性 CSRF Token）**：
  1. **路径与环境配置页**：自定义本机私有目录、同步区、MD 输出目录；`.stignore` 一键体检修复；**Syncthing 本机 API 配置**（`http://127.0.0.1:8384` + API Key，存本机私密目录）。
  2. **会话分级与目录管理页**：按消息量/活跃度排序，一键切换群聊为「星标重要群 / 普通归档 / 隐藏黑名单」，手动管理「彻底忽略名单」，以及按需手动重命名 `stable_dir`（写入 `dir_overrides` 多端同步）。
  3. **密钥应急管理页**：显示分片密钥覆盖率 `N/N` 与 `kvcomm` 状态；提供**「手动导入/粘贴数据库密钥（raw key / passphrase）」**输入框与图文指引，作为微信大版本更新时的应急通道。
  4. **同步诊断与冷备份面板**：
     - 展示 Syncthing 实时状态（运行状态、各对端电脑在线/离线、Vault 同步完成度百分比、冲突文件告警）；
     - 展示跨机已发现设备列表、最近分段同步时间与脱敏日志；
     - 提供**「一键冷备份到移动硬盘」**按钮（将 `_wechat_events/`、`微信聊天/_media/` 与 `.stignore` 完整打包/镜像导出至用户选择的移动硬盘路径，兼顾冷备份与换机首拷）。

---

## 5. 安全、可靠性、冷拷贝迁移与云端演进方案

### 5.1 安全与防误删模型
1. **零外网硬约束**：程序自身所有网络通信严格限定在 `127.0.0.1` 回环接口（Web UI 与 Syncthing API），MCP 仅走本地 `stdio`。
2. **开放密码/密钥检索场景下的安全兜底**：
   - 因主记忆区及小文本配置文件向 AI 开放检索，本机安全依托 **Windows 系统锁屏密码 + BitLocker（推荐）**，敏感资产（密钥、`archive.db`、明文库）完全隔离在同步目录之外。
   - **Syncthing 回收站保护**：强烈建议在每台电脑的 Syncthing 文件夹设置中开启 **「回收站文件版本控制（Trash Can Versioning）」**，防止单机误删 `_wechat_events/` 通过双向同步连锁清空其他电脑的历史记录。
   - **云端传输加密**：若接入第三方云中继节点，强制启用 Syncthing 原生「不受信任设备加密（Untrusted Device Encryption）」。

### 5.2 换机 / 新增备用机标准流程（移动硬盘冷拷贝低流量首同步）
1. **一号机完成全量采集**：在主电脑（PC-A）运行 `WxMemSync` 完成全新全量采集与主区媒体导出，确认托盘绿灯。
2. **移动硬盘冷拷贝**：使用移动硬盘从 PC-A 拷贝两项内容至二号机（PC-B）的内置大容量硬盘（如 `D:\`）：
   - 便携程序目录 `WxMemSync/`；
   - Vault 同步区数据（`_wechat_events/`、`微信聊天/_media/`、`.stignore` 及个人手写笔记，**无需拷贝本地生成的 `.md` 聊天文件**）。
3. **二号机启动与防撞号引导**：在 PC-B 双击 `WxMemSync.exe`，程序检测到 `MachineGuid` 变更，自动生成全新 `device_id` 并弹出配置页；指定 PC-B 的本机私有目录与 Vault 路径，并校验 `.stignore`。
4. **本地秒级重建 + Syncthing 零流量首对齐**：
   - `WxMemSync` 立刻消费本地已拷好的 `_wechat_events/`，几秒内重建出 PC-B 的完整 `archive.db` 与全部只读按月 `.md`。
   - 在 PC-B 配置 Syncthing 绑定同一 Vault 目录并填入本机 API Key；Syncthing 核对本地文件指纹后自动跳过数 GB 存量图片与历史分段，**几乎零流量完成首次对齐**，此后仅同步极小的新增分段文件。
5. **双向无缝接力**：当 PC-B 需要登录同一主力微信号并贡献新消息时，点一次「刷新微信密钥（UAC）」即可双向增量合并。

### 5.3 未来扩展演进路线（无需架构重写）
1. **接入免费云服务器作为 24/7 Syncthing 加密中继（解决两台电脑不同时开机）**：
   - 利用云厂商赠送额度部署一台微型 Linux VPS 运行 Syncthing 作为第 3 台设备；
   - 在 PC-A 与 PC-B 上将该云节点标记为**「不受信任设备」并配置强加密密码**，云端硬盘仅存加密乱码，完全无隐私泄露风险；
   - **省流量最佳实践**：如云 VPS 出口流量有限，可将 `_wechat_events/`（年体积仅数十 MB）同步至云中继实现 24 小时随时接力文字记录，而将体积较大的 `_media/` 仅在两台电脑局域网同屏时直连互传。
2. **切换至网盘（OneDrive / 坚果云 / NAS）**：
   - 得益于 `sync_root` 与 `md_output_root` 的路径解耦设计，未来只需将 `sync_root` 迁入网盘目录、保持 `md_output_root` 在本地硬盘，即可在不改动任何核心逻辑的前提下脱离 Syncthing 运行。

---

## 6. 已定稿工程边界与风险对策矩阵

原 `v1.0` 待审阅清单与评审中发现的全部边界风险均已在 `v1.1` 中形成明确落地方案：

| 风险 / 边界场景 | v1.1 最终工程对策 |
|---|---|
| **FTS5 `trigram` 查不到 1–2 字中文短词** | 保持原生 `trigram`（零外部词库依赖）；检索词长度 `< 3` 时查询层自动回退 `LIKE '%query%'` 精准匹配。 |
| **持续追加 JSONL 在 Syncthing 下易竞态** | 全面改为**不可变小分段文件**（`seg_<ts>_<seq>.jsonl`），原子落盘后永不修改，消费端按文件名集合追踪。 |
| **手机历史记录后迁移被时间水位线跳过** | 增量抽取游标由 `sort_seq` 改为单表写入递增的 `local_id` + 行数/最大值回退兜底检测。 |
| **多机消费顺序差异导致 `stable_dir` 分裂** | 取消各机独立生成；基于 `session_meta` 事件按 `(min observed_at, device_id)` 做跨机确定性仲裁，手动改名走 `rules.json`。 |
| **消息发出 2 分钟内撤回导致状态不同步** | 每轮对活跃会话回扫最近 `5` 分钟消息窗；检测到撤回后发 `msg_recall` 事件，**保留原话并标注 `[已撤回]`**。 |
| **临时登录工作号/小号污染记忆库** | `vault_meta.json` 强锁唯一 `owner_wxid`，账号不匹配即自动暂停采集并黄灯告警。 |
| **在 Obsidian 误改自动生成的聊天 `.md`** | 渲染落盘后自动施加 Windows `READONLY` 只读属性，物理阻止误编辑。 |
| **微信大版本升级导致自动提取密钥失效** | `wx4/` 源码外置热替换 + Web 控制台提供**手动粘贴 `raw key` / `passphrase`** 应急通道。 |
| **新机缺 `kvcomm` 缓存或未下载 V2 原图** | 先落占位符不阻塞文字同步，写入 `media_pending.jsonl` 后续轮次条件就绪自动补解重渲染。 |
| **群聊取消星标遗留孤儿图片占空间** | 维护 `media_refs` 跨会话引用表，降级时安全清理零引用孤儿媒体；导入前过滤 `< 5 KB` / `< 128 px` 杂图。 |
| **便携包拷贝到新电脑引发 `device_id` 撞号** | 绑定 Windows `MachineGuid` 哈希，跨机启动自动分配新 `device_id` 并弹出路径确认引导。 |
| **Syncthing 挂掉/断联无感知** | 对接本机 `127.0.0.1` Syncthing REST API + 冲突文件扫描，异常直接托盘黄灯告警。 |
| **微信客户端清理空间误删重要记忆** | 记忆库严格遵循单调并集，微信端删除对话绝不反向删除已归档数据。 |

---

## 7. 分阶段实施计划与验收标准

### V1 核心交付路线（全新干净构建，不迁移旧版 1,069 个 MD）

| 阶段 | 核心交付物 | 可量化验收标准 |
|---|---|---|
| **Phase 1：核心同步引擎与存储层** | `core/` 全链路（`owner_wxid` 账号锁、双签名解密、必要库白名单、`local_id` 水位线、5 分钟撤回回检、复合消息展开与 `<= 64 KB` 小文本文件读取、不可变分段事件流、`archive.db` 与 `media_refs`、`stable_dir` 确定性仲裁、按月 + 30min 分节只读 MD 渲染、主区媒体过滤与孤儿清理） | ① 捕捉 `-wal` 变化且增量一轮耗时 `< 3s`；② 模拟后补旧时间戳记录可被 `local_id` 游标自动捕获；③ A/B 两机乱序合并不同分段与改备注事件，两机 `stable_dir` 与只读 MD 字节级 100% 一致；④ 最大单 MD `<= 1.5 MB` 且具备 `READONLY` 属性；⑤ `filehelper` 小型 `.env`/`.txt` 内容与路径可被完整索引；⑥ 取消星标群后孤儿媒体自动清理无残留。 |
| **Phase 2：托盘常驻、Syncthing 联动与本地 Web 台** | `service/`（`pystray` 四色状态机、普通权限调度、按需 UAC 提权 + 手动粘贴密钥应急页、Syncthing `127.0.0.1` REST API 监测、`127.0.0.1` Web 控制台、路径自定义与缺失熔断、`MachineGuid` 防克隆撞号、一键冷备份到移动硬盘） | ① 开机自启零 UAC、全屏不抢焦点；② 密钥失效托盘变红，UAC 刷新与手动粘贴密钥两种路径均能恢复；③ 关闭 Syncthing 或制造 `.sync-conflict` 文件时托盘及时黄灯告警，Web 面板准确展示对端在线状态与进度；④ 拷贝便携目录至另一台机自动换新 `device_id` 并弹出引导；⑤ 断开/改名数据目录时安全熔断不建空库。 |
| **Phase 3：AI 消费接口与便携包冷拷贝验收** | `mcp_server/` + CLI 工具 + `WxMemSync/` 便携包（Python 3.12 Embedded + 启动器）+ 移动硬盘冷拷贝换机与云中继指南 | ① 接入 Antigravity / WorkBuddy 验证 6 个 MCP 工具响应 `< 200ms`，中文 2 字短词（如“密码”“报销”）可精准命中；② 验证 MCP 默认只搜主记忆区、显式传参可搜全量，且能通过 `get_file_record` 精准调出聊天中的配置文件正文与路径；③ 经移动硬盘冷拷贝至未装 Python 的干净 Windows 虚拟机双击即跑，Syncthing 跳过存量秒级完成对齐；④ 全包在 Windows Defender / 火绒默认规则下零误报。 |

### V2 规划路线（零数据库迁移平滑插件化扩展）
1. **纯本地离线截图 OCR 插件**：利用已预留的 `ocr_text` 字段，仅在电脑空闲时运行轻量本地 OCR 引擎，默认采用「仅识别新增主区图片 + 支持手动勾选指定联系人补扫历史图」策略，解决截图内密码、发票与报错文本检索。
2. **纯本地离线语音转写（ASR）插件**：利用已预留的 `transcript` 字段，接入 SenseVoice / faster-whisper 对主记忆区语音异步转写并增量回填对应月份 `.md`。
3. **可选人工授权识图（VLM）**：利用已预留的 `image_caption` 字段，支持用户手动点名对特定照片触发画面语义描述。

---

## 8. v1.1+ 实施前定稿补遗（2026-11-28）

在完成技术评审并正式启动工程实施前，结合实机微信 4.x 表结构与运维边界，对 1.1 补充以下 5 项最终确认的实施细则：

1. **独立新建 D 盘测试与运行目录（彻底隔离旧仓库）**：
   - 不触碰、不修改、不覆盖现有 `D:\ObsidianVault` 及其中的旧版文件。
   - 在 D 盘新建独立目录：`D:\WxMemVault`（作为新版同步区与只读 Markdown 输出库）以及 `D:\WxMemSyncData`（作为本机私有隔离目录，存放密钥、明文库、rchive.db、水位线与日志）。
2. **小配置文件全文开放与微信文件路径定位**：
   - 保持 1.1 原案：所有 `<= 64 KB` 文本/配置文件正文均写入事件流、rchive.db 与 Obsidian `.md`。
   - 微信 4.x 消息表不存储磁盘绝对路径，采集层按 `msg/file/<YYYY-MM>/<filename>`（兼容 `(1)` 重名后缀与大小校验）匹配源设备本地文件；未在 PC 端点击下载的文件跳过正文抽取并保留文件名记录。
3. **撤回回检窗口与双格式兼容**：
   - 将回扫窗口由固定 5 分钟修正为 `min(last_sync_ts - 300, now - 1800)` 至 `now`，防止 15–30 分钟定时轮询下漏掉刚发即撤的消息。
   - 同时兼容微信 4.x 两种撤回表现：原地修改 local_type = 10000 以及新插 local_type = 10002（解析 XML <revokemsg><newmsgid> 回溯对应 server_id 标记 is_recalled = 1）。
4. **孤儿媒体防误删机制**：
   - 取消星标群降级时仅停止后续新图导出，**后台绝不自动删除** `_media/` 中的同步文件（规避手滑误点或跨机未对齐竞态导致永久丢图）。
   - 在本地 Web 控制台提供「扫描并预览孤儿媒体 -> 人工确认后一键清理」功能。
5. **便携包防误报与 wxgf 解码依赖**：
   - 便携包内置具备 PSF 官方数字签名的 Python 3.12 Embedded 与 `ffmpeg.exe`（用于微信 4.x wxgf/HEVC 图片转码为 JPEG，整包约 80 MB），采用直接调用 pythonw.exe 的无黑框启动方式，避免未签名编译单文件 EXE 触发安全软件启发式误报。