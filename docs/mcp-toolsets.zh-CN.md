# MCP 动态工具集

[English](mcp-toolsets.md)

## 问题

截至 2026-10-08，live registry 注册 209 个 tool。具体可见集合以
`kicad-auto-mcp --list-profiles` 的运行时输出为准；tool schema 会随 API 变化，因此文档不维护容易
过期的 token 估算。当前分组如下：

| 分组 | tool 数 |
| --- | --- |
| `pcb_read` | 53 |
| `pcb_write` | 38 |
| `sch_write` | 24 |
| `sch_presentation` | 19 |
| `sch_verify` | 16 |
| `core` | 14 |
| `library` | 14 |
| `sch_read` | 8 |
| `sch_workflow` | 9 |
| `sch_fix` | 5 |
| `pcb_order` | 5 |
| `sch_experimental` | 4 |

PCB 的求解型 mutation 都是 plan/apply 对：`plan_*` 在 `pcb_read`，独占全部规划参数；对应的 apply
（`route_*`、`repair_*`、`refine_pcb_workspace_pad_distance`、`stitch_pcb_workspace_vias`、
`fanout_pcb_workspace_plane_vias`、`layout_pcb_workspace`、`apply_pcb_power_distribution_rules`）在
`pcb_write`，只接收 `plan_id` 与 apply 期参数。这样同一组规划参数只在 schema 里出现一次，apply 的
schema 保持在约 1 k 字符；很少调整的求解旋钮收在 `rules` / `search` / `escape` 等结构化参数里
。配对表是
`pcb_plan_apply.PLAN_BINDINGS`，`pcb_generation_capabilities` 的 `plan_apply.pairs` 由它派生。

单个 `apply_pcb_generation_patch` 和 `apply_pcb_workspace_patch` 各约 3.2k，因为二者都内联了
`PcbPatchOperation` 这个 discriminated union 的完整 `$defs`。这两个 tool 的语义不同（一个作用于裸
board path + active board 对照，一个作用于 workspace 生命周期），**不应合并**：把它们折叠成一个
dispatcher 会把参数校验从客户端 schema 推迟到运行时报错，对高精度结构化写入是净亏损。正确的做法
是让它们只在 PCB profile 里出现。

## 两条正交的裁剪轴

### 1. `profile`：启动期分片（静态）

一个会话只走一条流程。`sch generation` 不需要 routing tool，`pcb review` 不需要 schematic 写入
tool。启动时选定 profile，进程只注册该区域的 tool。

```bash
kicad-auto-mcp --profile sch
```

也可以用环境变量 `KICAD_AUTO_MCP_PROFILE`。`--profile` 优先于环境变量。

| profile | tool 数 | 相对 `all` |
| --- | --- | --- |
| `all`（默认，向后兼容） | 207 | — |
| `sch` | 107 | −48% |
| `pcb` | 132 | −36% |
| `sch-review` | 57 | −72% |
| `pcb-review` | 89 | −57% |

`sch_fix` 是 `sch-review` 在用户显式授权后可以应用的那组 bounded fix（见该 skill 的 stable route）。
把它从 `sch_write` 里拆出来，review profile 才能兑现自己已公布的修复路径，同时仍然不注册 symbol
创建/删除和批量 authoring。它照样受 phase 门控：generation 只在拥有该操作的 phase 里授权它。

这一轴不依赖任何协议特性，在所有 MCP client 上都有效。

`kicad-auto-mcp --list-profiles` 输出每个 profile 的完整 tool 名单（JSON）。

### 2. `phase`：运行期可见性（动态）

`app/sch_workflow` 的 10 阶段状态机本来就为每个 phase 发布 `allowed_api_ids`。在引入本机制之前
这份表只是**说明文字**：越权调用要等到 tool 执行完才被拒。现在它同时驱动 tool 可见性。

在 `--profile sch` 之上叠加 phase 门控后的实际可见规模：

| phase | tool 数 |
| --- | --- |
| `requirements` | 25 |
| `source_mpn_evidence` | 26 |
| `library_contract` | 38 |
| `topology_write` | 47 |
| `connectivity_contract` | 26 |
| `power_flags` | 29 |
| `semantic_analysis` | 28 |
| `presentation` | 38 |
| `erc_static_roundtrip` | 32 |
| `immutable_publish` | 23 |

阶段门控会在 profile 基础上继续收窄可见 tool surface；精确名单可从运行时注册表获取。

## 契约

### capability ID 的展开

`ALLOWED_API_IDS` 是一份已发布的契约，里面混着真实 MCP tool 名和粗粒度 capability ID，其中一部分
根本不是 MCP tool——`bundle_publish` 是 `bundle.py finalize-and-publish` 的入口，`source_acquisition`
是 datasheet 侧的 skill 脚本。`toolsets.CAPABILITY_TOOLS` 负责把 capability ID 展开成具体 tool 名，
**不改动已发布契约的措辞**：

| capability ID | 展开为 |
| --- | --- |
| `read` | 8 个纯读取 tool（不含库解析） |
| `library_resolution` | 12 个 symbol/footprint 解析 tool（`library` 组去掉偏好表的两个 tool） |
| `component_preferences` | `resolve_component_preferences`、`record_component_preferences` |
| `erc` / `static` / `roundtrip` | 对应的单个验证 tool |
| `semantic_presentation_coverage` | `validate_semantic_presentation_coverage` |
| `evidence_closure` | `audit_generation_evidence_closure` |
| `source_acquisition` / `bundle_publish` | 空集（skill 脚本，不在 MCP 表面） |

元器件偏好表的两个 tool 属于 `library` 组，但用独立的 capability ID `component_preferences` 授权：
`requirements`、`source_mpn_evidence`、`library_contract`、`topology_write` 四个 phase 都要查表或记录
用户偏好，而其中 `requirements` 和 `topology_write` 不得做库解析。

`read` 与 `library_resolution` 必须分开：`topology_write` 授予前者但**不授予**后者，这是
既有不变式（库解析过期只能走 resume + reopen `library_contract`，
不得在 `topology_write` 里静默刷新）。`test_toolsets.py` 对该不变式有断言。

`read_schematic_slices` 是批量 bounded-read surface：同一 snapshot 上一次收集 provider evidence，
再在内存中投影多个 reference/net/kind/violation 查询；它不重新运行 graph、netlist、ERC 或 static。

### 永远可见的 core

`toolsets.CORE` 在任何 profile、任何 phase 下都可见。隐藏"解释当前门控的那个 tool"是个陷阱：迷失
方向的模型必须始终能问出自己在哪。`get_generation_phase_contract`、
`inspect_and_classify_generation_state`、`get_tool_input_schema`、`server_info` 都在其中。

`get_tool_input_schema` 针对**完整注册表**解析，不是可见集——准备下一个 phase 的调用需要读到当前
phase 隐藏的 schema。

### 只有被状态机治理的 tool 会被 phase 隐藏

`toolsets.PHASE_GOVERNED` 之外的 tool（PCB 全部、core）不受 phase 影响。一个活跃的 schematic
workflow 不会把无关区域的 tool 清空。

## 可见性不是安全边界

**可见性是上下文优化，服务端 gate 才是权威。** 客户端完全可以忽略
`notifications/tools/list_changed` 继续调用已被撤下的 tool，所以 `mcp_dispatch` 的 call wrapper
在每次调用前重新检查，返回结构化拒绝；`mcp_responses` 负责将 schema 错误投影成可修复的结构化响应：

```json
{
  "success": false,
  "error_code": "tool_not_allowed_in_phase",
  "message": "'run_erc' is not in the allowed API set for generation phase 'topology_write'",
  "reason": {"tool": "run_erc", "phase": "topology_write", "allowed_api_ids": ["..."]},
  "recovery_action": {"kind": "call_tool", "operation": "get_generation_phase_contract"}
}
```

profile 之外的调用返回 `tool_not_in_profile`，提示改用对应区域的 server。

## 实现要点

### phase 变化如何到达可见性层

不维护"哪些 tool 会推进 phase"的名单——那种名单一定会随 tool 增加而失效。
`app/sch_workflow` 的每一次 phase 转换都经过唯一的 `_write_state`，可见性层订阅
`register_state_observer`。新增转换无法忘记通知自己。observer 抛出的异常被吞掉：表现层不得破坏已持久
化的状态机。

**一个进程只门控一个 workflow。** 本进程 begin、resume、complete 或 reopen 某个 workflow 的 phase
时开始跟踪它（`_write_state(..., adopt=True)`）；`kicad-auto-mcp call` CLI 每次调用都是新进程，从调用的
schematic 读入。其他写入只在属于被跟踪的 workflow 时更新门控，读取一律不通知，因此查看另一个
schematic 的 workflow 永远不会移动门控。

**observer 只覆盖本进程内的转换，因此不是真相来源。** 其他进程同样会推进被跟踪的 workflow：CLI，以及
终结性的 `bundle.py finalize-and-publish`（把 state 文件改写为 `status: complete`）。因此
`ToolVisibility.refresh()` 在每次受门控的调用和每次 `tools/list` 时都重新读取被跟踪的 state 文件：发布的
工具列表与门控始终与磁盘一致，同一 workflow 上的 CLI 调用与 stdio 调用得到相同的答案。state 文件不可读
或已删除时门控释放——可见性只是上下文优化，真正的边界仍是 `app/sch_workflow.authorize` 里的 phase
token 校验。

### 激活时机

`ToolVisibility` 在 `mcp_responses` 初始化时构造；该模块经 `server_core` 的首次导入链加载时，其他 tool
模块尚未注册。此时快照会冻结一个不完整
的注册表并永久丢弃之后定义的 tool，因此控制器在 `main()` 调用 `activate()` 之前**完全不动注册表**。
进程内直接调用方和现有测试从不激活，看到的仍是完整、无门控的表面。

### `tools.listChanged` 能力声明

FastMCP 用 `NotificationOptions()` 构造初始化选项，其 `tools_changed` 默认为 `False`。读取该能力再
决定是否订阅的客户端——也就是正确实现协议的那些——会因此丢弃本 server 发出的每一条
`notifications/tools/list_changed`。`tool_visibility._advertise_list_changed` 在 `activate()` 时改写
`create_initialization_options`，声明 `listChanged: true`。

### 新增 tool 时

`toolsets.GROUPS` 必须恰好声明每个已注册 tool 一次。`test_toolsets.py` 对活注册表断言这个划分，新
tool 未分类会直接让测试失败，而不是静默落入或落出某个 profile。新增 PCB 求解型 mutation 时，同时新增
plan 工具与 apply 工具，并在 `pcb_plan_apply.PLAN_BINDINGS` 登记配对；capability manifest 自动派生，
不需要编辑 `tools/pcb_capabilities.py`。

tool 模块放在 `kicad_auto_mcp/tools/`，导入时注册自己的 `@mcp.tool()`；`tool_registry` 逐个导入它们。
新 tool 模块要加进 `tool_registry` 的导入列表。tool 模块之间共享的 helper 放进 domain 模块（例如 pin
anchor 与 power symbol 锚定在 `sch/schematic_pin_anchors`，KiCad 尺寸 preset 在
`pcb/pcb_netclass_rules`），不在 tool 模块里互相导入，也不用函数内导入绕开循环。

包按层分成子包，自下而上 `core` → `sch` → `pcb` → `runtime` → `tools`，顶层只有 `api`、`server`、
`tool_registry`、`tool_cli` 与 `_skill_runtime`。`tests/test_import_graph.py` 断言导入图无环、每个模块
只导入同层或更低层、没有函数内导入。

## 客户端注册

同时注册多个 profile 的 server 会让 client 拿到并集，等于没裁剪。正确用法是**一个会话注册一个
profile**。

Codex（`~/.codex/config.toml`）：

```toml
[mcp_servers.kicad]
command = "/usr/local/bin/uv"
args = ["--directory", "/path/to/kicad-auto/kicad-auto-mcp", "run",
        "kicad-auto-mcp", "--profile", "sch"]
```

Claude Code（`.mcp.json`）：

```json
{
  "mcpServers": {
    "kicad-auto": {
      "command": "uv",
      "args": ["run", "--frozen", "--directory", "./kicad-auto-mcp",
               "kicad-auto-mcp", "--profile", "sch"]
    }
  }
}
```

Claude Code 自身已对 MCP tool 做延迟 schema 加载（工具先只暴露名字，调用前才拉取 schema，加载后
整个会话保留），所以 profile 分片在该客户端上的收益很小：`all` 的固定成本只是约 200 个名字，换来的是
sch→pcb 流程不必切换 server。仓库的 `.mcp.json` 因此注册 `all`。phase 门控对两者都有效。

### server instructions

`activate()` 把 `toolsets.server_instructions(profile)` 写入 initialize 响应的 `instructions`：当前
profile 与 tool 数、各流程对应的 skill、按区域列出的 tool 名词干（只列该 profile 实际注册的区域），以及
"已加载的 tool 定义就是完整 schema，`get_tool_input_schema` 只用于被 profile/phase 隐藏的 tool"。
延迟加载的客户端只看到名字，靠这些词干做关键词检索。词干表是 `toolsets.TOOL_FAMILIES`；
`test_toolsets.py` 断言每个词干都至少匹配一个已注册 tool，改名或删除 tool 时同步更新它。
