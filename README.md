# 嘉立创 EDA AI Agent

这是一个面向嘉立创 EDA 专业版的本地 AI 自动化框架。MCP 层无项目状态；只有 Python Broker 在进程内保存 WebSocket 连接和待处理请求。服务停止后，连接、请求和临时图片都会消失。

## 架构

```text
MCP Client / AI Agent
        |
        | Streamable HTTP: POST /mcp
        v
Stateless MCP tools
        |
        | in-process call
        v
In-memory asyncio Broker
        |
        | JSON over WebSocket: /ws
        v
JLCEDA TypeScript Extension
        |
        v
JLCEDA Extension API (eda.*)
```

### stdio bridge 与共享 Broker

每个 MCP Client 通过 stdio 启动自己的 `stdio_bridge.py`。bridge 在本地提供完整的 MCP
工具面，但不持有 WebSocket：所有 Broker 操作都通过 `127.0.0.1:8000/bridge/*` 转发给
**一个共享的独立 Broker**（即 `main.py`），因此多个 IDE 可以同时使用，不会争抢端口。

- 启动：bridge 启动时探测 `/health`。没有 Broker 就以后台独立进程（脱离 IDE 进程树）
  拉起 `main.py`，然后最多等待 30 秒让 Extension 注册，期间轮询，一连上立即放行；
  这段等待不阻塞 MCP 握手，只让工具调用排队。已有 Broker 时直接附着，不等待。
- 续租：每个 bridge 每 10 秒续租一次（租约 30 秒过期），退出时主动释放。直接访问
  `/mcp` 的 HTTP Client 也算一份租约。Extension 连接不算。
- 退出：由 bridge 拉起的 Broker 在 120 秒内没有任何租约时自行退出。手动运行的
  `main.py` 永不因空闲退出。
- 恢复：Broker 意外消失时，bridge 会重新拉起它；未送达（连接被拒）的请求自动重试一次。
- 日志：后台 Broker 输出写入 `JLCEDA_BROKER_LOG`；通过应用目录启动时为 `<应用目录>/logs/broker.log`，
  否则为系统临时目录下的 `jlceda-ai-agent-broker.log`。
- 若 8000 端口被旧版本 Broker 占用（没有 `/bridge` API），工具会报错并提示先停止它。

相关环境变量：`JLCEDA_EXTENSION_WAIT`（默认 30）、`JLCEDA_SPAWNED_IDLE_EXIT`
（默认 120）、`JLCEDA_LEASE_RENEW`（默认 10）、`JLCEDA_LEASE_TTL`（默认 30）、
`JLCEDA_BROKER_START_TIMEOUT`（默认 15）。

HTTP MCP 与 stdio MCP 使用同一套运行时：截图和导出文件都由 Extension 通过 WebSocket
返回 Base64，MCP 直接返回内联数据。`/upload/*` 和 `/files/*` 仍保留给旧客户端或手动
调用 `main.py` 的兼容路径；临时文件默认 5 分钟过期，服务退出时立即删除。

## 目录

```text
lceda_mcp_server/
  main.py                 # 独立 Broker 入口（手动运行或由 bridge 后台拉起）
  stdio_bridge.py         # stdio MCP 入口，转发到共享 Broker
  launcher.py             # 安装后的统一入口：读取 config.json，再启动 bridge/Broker/安装器
  install.py              # 安装到应用目录并配置各 MCP Client
  bridge/                 # bridge 侧：拉起/附着 Broker、续租、远程转发
  application.py          # HTTP、WebSocket、MCP ASGI 组合
  mcp_api/                # 无状态 MCP 工具定义
  broker/                 # 唯一有状态组件（仅内存）
  protocol/               # WebSocket JSON 协议
  files/                  # 临时图片存储
  tests/

lceda_mcp_extension/
  src/main.ts
  src/websocket/          # 注册、心跳、RPC 响应、重连
  src/commands/           # schematic、PCB、DRC、capture
  src/utils/
  extension.json
  build/dist/             # npm run build 生成 .eext
```

## 启动后端

项目已经使用 `lceda_mcp_server/.venv` 安装依赖：

```bash
cd lceda_mcp_server
source .venv/bin/activate
python main.py
```

默认地址：

- MCP：`http://127.0.0.1:8000/mcp`
- Extension WebSocket：`ws://127.0.0.1:8000/ws`
- 健康检查：`http://127.0.0.1:8000/health`（返回 server 版本 `0.4.0`）
- 兼容图片上传：`http://127.0.0.1:8000/upload/image`

## 自动配置 MCP Client

安装脚本会把服务端安装到一个独立的用户目录，再扫描本机已安装的 MCP Client，
把 `jlceda-ai-agent` 写入它们的全局配置：

```bash
python lceda_mcp_server/install.py      # 需要 Python 3.11+
```

### 应用目录

| 系统 | 位置 |
| --- | --- |
| macOS / Linux | `~/.lceda_mcp` |
| Windows | `%LOCALAPPDATA%\lceda_mcp`（即 `C:\Users\<用户>\AppData\Local\lceda_mcp`） |

可用环境变量 `LCEDA_MCP_HOME` 改到别处。目录结构：

```text
~/.lceda_mcp/
  app/          服务端代码、launcher.py、install.py 和 skills 副本
  .venv/        独立虚拟环境（依赖只在 requirements.txt 变化时重装）
  config.json   用户设置，重新安装不会覆盖
  logs/         后台 Broker 日志 broker.log
  bin/          lceda-mcp 启动器（Windows 为 lceda-mcp.cmd）
```

所有 Client（包括 Codex）都配置为 `<应用目录>/.venv/bin/python <应用目录>/app/launcher.py stdio`，
因此安装完成后可以移动或删除源码仓库，也不依赖启动 Client 时的 shell 环境。
`launcher.py` 启动时读取 `config.json` 的 `env`，补齐其中的 `JLCEDA_*` 设置
（已存在的环境变量优先），例如：

```json
{ "env": { "JLCEDA_PORT": "8000", "JLCEDA_LOG_LEVEL": "DEBUG" } }
```

`bin/lceda-mcp` 子命令：`stdio`（MCP bridge）、`broker`（手动前台运行 Broker）、
`install`（用应用目录里的副本重新运行安装脚本，参数同 `install.py`）。

### 支持的 Client

脚本支持 Claude Desktop/Code、Cursor、Windsurf、Codex、Cline、Roo Code、
Kilo Code、VS Code、Gemini CLI、Qwen Code、OpenCode、Kimi Code、Zed、GitHub Copilot CLI 等常见 Client。
它只自动处理已检测到的 Client，不会覆盖配置中的其他 MCP 服务；JSON 或
TOML 无法解析时会跳过该文件。旧版本写入的 HTTP 配置会被替换为 stdio 配置。

- Claude Code、Gemini CLI、Qwen Code、VS Code 优先使用各自的 CLI（`claude mcp add --scope user`、
  `gemini/qwen mcp add --scope user`、`code --add-mcp`），找不到 CLI 时才直接编辑配置文件。
  Claude Code 也会使用 Claude 桌面应用自带的 CLI，并遵循 `CLAUDE_CONFIG_DIR`。
- Codex 通过 `lceda-schematic-skills` Plugin 配置，`.mcp.json` 中把工具审批模式设为
  `approve`（嘉立创 EDA 主程序支持直接撤销修改）。
- Claude Code 额外安装原理图 skills 到 `~/.claude/skills`。

bridge 按需在后台拉起共享 Broker（见上文“stdio bridge 与共享 Broker”），
不需要手动运行 `main.py`。

```bash
python install.py --list                         # 查看应用目录、支持项及扫描结果
python install.py codex,cursor                   # 安装到指定 Client
python install.py --dry-run                      # 只预览
python install.py --uninstall codex              # 从指定 Client 中移除
python install.py --uninstall --purge            # 从所有检测到的 Client 移除并删除应用目录
~/.lceda_mcp/bin/lceda-mcp install               # 不需要源码仓库，从副本重新安装
```

安装后需要完全重启对应的 MCP Client；Codex 应在新任务中使用新 Plugin。
修改仓库中的服务端代码后，需要重新运行 `install.py` 才会同步到应用目录。

可用环境变量：

| 名称 | 默认值 | 说明 |
| --- | ---: | --- |
| `JLCEDA_HOST` | `127.0.0.1` | 监听地址 |
| `JLCEDA_PORT` | `8000` | 监听端口 |
| `JLCEDA_RPC_TIMEOUT` | `30` | Extension RPC 超时秒数 |
| `JLCEDA_HEARTBEAT_TIMEOUT` | `30` | 项目离线判定秒数 |
| `JLCEDA_IMAGE_TTL` | `300` | 临时图片有效期秒数 |
| `JLCEDA_MAX_IMAGE_BYTES` | `12582912` | 单张图片上限 |
| `JLCEDA_MAX_ARTIFACT_BYTES` | `134217728` | 单个 EDA 导出文件上限 |
| `JLCEDA_PUBLIC_BASE_URL` | 空 | 反向代理后对外返回的基础 URL |
| `JLCEDA_LOG_LEVEL` | `INFO` | 服务日志级别；设为 `DEBUG` 可查看正常事件 |
| `JLCEDA_ACCESS_LOG` | `false` | 是否记录每个 HTTP 请求；设为 `true` 可恢复 Uvicorn access log |

## 构建并安装 Extension

```bash
cd lceda_mcp_extension
npm install
npm run typecheck
npm run build
```

生成文件：

```text
lceda_mcp_extension/build/dist/jlceda-ai-agent_v0.4.0.eext
```

在嘉立创 EDA 专业版 V3 中通过“高级 → 扩展管理器 → 导入”安装。安装后必须为该扩展启用“允许外部交互”，否则官方 `SYS_WebSocket` 和 `SYS_ClientUrl` API 会拒绝 WebSocket 与图片上传。

Extension 使用当前工程 UUID 作为 `project_id`，同时在 `list_projects` 中提供工程名称。切换工程后，下一次心跳会自动重新注册。因此 AI 应先调用 `list_projects`，再将返回的 `project_id` 放进后续每个 EDA 工具调用。

如果后端地址改变，请同步修改：

```text
lc_extension/src/config.ts
```

## MCP 工具

工程与库：

- `list_projects`、`project.get_info`
- `component.search`

原理图读取与检查：

- `schematic.get_info`、`schematic.get_primitives_bbox`、`schematic.detect_overlaps`
- `schematic.get_netlist`、`schematic.run_drc`

`schematic.run_drc` 和 `pcb.run_drc` 返回规范化的 `errors`、`warnings` 条目：每项都
包含 `type`、`rule`、`net`、`primitives`（含 `primitiveId`、`designator`）和 `count`。
嘉立创若仅返回聚合计数，`primitives` 会为空数组，接口不会臆造具体位置。

原理图器件与清理：

- `schematic.place_component`、`schematic.add_component`
- `schematic.modify_component`、`schematic.delete_components`
- `schematic.delete_wires`、`schematic.modify_wire`、`schematic.clear`
- `schematic.modify_pin`（符号编辑器中的独立引脚）

原理图网络与布线：

- `schematic.create_net_flag`、`schematic.create_net_port`
- `schematic.create_net_label`、`schematic.modify_net_label`
- `schematic.modify_net_marker`、`schematic.connect_net`
- `schematic.create_wire`、`schematic.connect`
- `schematic.auto_layout`、`schematic.auto_route`

PCB：

- `pcb.get_info`、`pcb.get_primitives_bbox`
- `pcb.place_component`、`pcb.modify_component`、`pcb.delete_components`
- `pcb.create_track`、`pcb.modify_track`、`pcb.create_board_outline`
- `pcb.create_via`、`pcb.modify_via`、`pcb.delete_routing_primitives`
- `pcb.clear_routing`、`pcb.route_net`、`pcb.auto_route`、`pcb.auto_layout`
- `pcb.run_drc`

放置或修改元件后，原理图和 PCB 的元件接口都会返回编辑器计算的精确
`bbox`（`minX`、`minY`、`maxX`、`maxY`）。原理图 `get_info` 也会为属性文字与
独立文本返回 BBox。原理图放置/移动时仅把目标元件与当前其它元件及全部文字比较，包含
目标元件自身的位号和值等属性文字；命中时在 `overlaps`（元件）/`text_overlaps`（文字）
和 `warnings`（`COMPONENT_OVERLAP` / `TEXT_OVERLAP`）中报告对象与包围盒；不会对全图进行
两两碰撞检查。警告不会拒绝、撤销或回滚本次放置/修改操作。

截图：

- `capture.schematic`、`capture.pcb`、`capture.region`

原始 EDA API 覆盖：

- `eda.list_apis`、`eda.describe_api`、`eda.describe_type`：发现当前 EDA 运行时
  能力，并返回由官方 `.d.ts` 生成的完整方法重载、枚举、接口和类型别名
- `eda.call`：调用 `dmt_*`、`lib_*`、`pnl_*`、`sch_*`、`pcb_*` 及受控
  `sys_*` 中的公开 API
- `eda.call_primitive`：读取图元实例的 `getState_*`/其他实例方法，或通过
  `toAsync()` → setters → `done()` 原子提交一组图元修改
- `eda.export_file`、`eda.export_primitive_file`：执行返回一个或多个
  `File/Blob` 的命名空间/图元实例 API，并取得内联 Base64 文件数据
- `eda.subscribe`、`eda.unsubscribe`、`eda.poll_events`：事件订阅与读取

`eda.call` 对可能修改工程的方法要求 `confirm_mutation=true`。需要把 File 传给导入、
转换等 API 时，可在参数中使用
`{"$file_base64":"...","name":"input.epro","type":"application/octet-stream"}`；
单个内联文件上限为 8 MiB。

以官方 `@jlceda/pro-api-types 0.4.15` 为准，覆盖审计会检查 95 个 EDA 顶层公开
命名空间。目前其中 92 个可由上述通道访问；仅明确保留三个宿主级命名空间：
`sys_ClientUrl`（任意外部请求）、`sys_FileSystem`（宿主文件系统）和
`sys_WebSocket`（Broker 连接本身）。工程文件导入/导出仍可通过受控的
`sys_FileManager` 与 Broker 临时文件通道完成。

推荐的 AI 选型流程是：先调用 `component.search`，读取每个候选项的名称、描述、
符号、封装、3D 模型、扩展属性以及 `library_uuid`/`device_uuid`；AI 选定后，再将
这两个 UUID 传给 `schematic.place_component` 精确放置。搜索结果按页返回（默认 20、
最多 100 条/页），当 `has_more` 为 `true` 时 AI 可以继续请求下一页，避免一次把大量
候选塞满模型上下文。`schematic.add_component` 仍保留为“搜索并放置第一个结果”的兼容
快捷工具。

跨区域原理图连接优先使用 `schematic.connect_net`。它把同名网络标志、端口或
标签直接放到各个目标引脚上，不会因导线交叉形成意外短路。需要绘制实体导线时，
使用 `schematic.connect` 的 `waypoints` 或 `schematic.create_wire` 的 `points`
显式指定正交路径；默认会检查与不同网络导线的相交，并以 `WIRE_CROSSING` 拒绝
危险操作。只有调用方明确传入 `allow_crossings=true` 时才跳过该保护。

`schematic.get_info` 会为每个器件返回边界框，并为每个引脚返回相对于器件边界的
`side`（`left`、`right`、`top`、`bottom`）。`schematic.connect_net` 默认使用
`side=auto` 读取这个方位；创建或修改端口、网络标志、网络标签时也可以显式传入方位。
嘉立创原始 `createNetLabel(x, y, net)` 没有方位参数，因此 Extension 会在创建后修改
标签的旋转和对齐方式；调用方仍可用 `rotation`、`align_mode` 覆盖默认映射。
嘉立创 API 明确不支持修改已放置器件实例的 ComponentPin；这类引脚的方位可读但
不可直接改写。`schematic.modify_pin` 只操作符号编辑器中的独立 Pin 图元。

`schematic.clear` 会删除当前图页中的已放置器件、网络标志和导线，但保留无引脚、
无位号、无网络的图框/标题栏图元。精确清理可改用 `schematic.delete_components`
或 `schematic.delete_wires`。

`pcb.route_net` 会调用嘉立创的单网络自动布线；`pcb.auto_route` 支持网络白名单、
排除列表和速度/布通率策略。原理图与 PCB 的 DRC 均使用详细结果模式。部分嘉立创 API
仍标记为 Beta，升级 EDA 后应重新运行 TypeScript 类型检查并做真机回归。

## 验证

```bash
cd lceda_mcp_server
.venv/bin/python -m pytest -q

cd ../lceda_mcp_extension
npm audit --audit-level=moderate
npm run audit:api
npm run typecheck
npm run build
```

当前自动验证包含协议校验、Broker RPC 往返与错误诊断、能力检查、事件缓冲、HTTP
图片/导出文件上传读取、Extension/MCP 命令面一致性，以及 Extension 的官方类型检查
和 `.eext` 打包。

## 设计边界

- 不使用 Redis、SQLite 或任何数据库。
- MCP 工具不持有 WebSocket、工程或 EDA 状态。
- Broker 只保存在线连接、心跳时间和正在等待的请求。
- Extension 不认识 MCP，只处理 Broker JSON RPC。
- 不存储 AI 对话或 PCB/原理图数据。
- 图片和导出文件只存在系统临时目录并按 TTL 清理。

嘉立创官方参考：[扩展 API 入门](https://prodocs.lceda.cn/cn/api/guide/how-to-start.html)、[调用扩展 API](https://prodocs.lceda.cn/cn/api/guide/invoke-apis.html)、[SYS_WebSocket](https://prodocs.lceda.cn/cn/api/reference/pro-api.sys_websocket.html)。
