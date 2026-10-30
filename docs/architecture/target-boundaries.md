# 目标边界与收束迁移设计

状态：第一阶段设计稿，等待确认后才进入实施。基线 `main` `68398e8`。

本文落实 astra 审查（基线 `9800ad8`）第 05 节"需要收束的责任"和第 08 节"后续重构/重写顺序"提出的目标边界。
审查列出的 F01–F11 已在 `9800ad8..68398e8` 修复，本文以修复后的代码为起点，不重做、不回退这些修复。

内容：

1. 现状调用链，以及仍在跨层承担责任的位置；
2. 目标边界：五层各自拥有的模块和禁止做的事；
3. 共享类型：`TypedError`、`ValidationReport`、`ApplyOutcome`、`PlanEnvelope`；
4. 迁移计划：可独立提交的步骤；
5. 明确不做的事；
6. 需要用户决定的问题。

---

## 0. 基线与已定约束

### 0.1 F01–F11 的修复位置

| 发现 | 修复提交 | 修复后的事实（本设计以此为前提） |
|---|---|---|
| F01 候选板与元数据不同事务 | `4a6d70a` | `pcb/pcb_workspace_tx.py` 的 `workspace_transaction` 拥有一次 mutation 写的全部工作区文件，异常即整体回滚；可重入。 |
| F02 DRC 基线不可用被当作通过 | `4a6d70a` | 参考 DRC 取 apply 前一刻的板；取不到时 `baseline_source="none"`，所有发现都算新增。entry 基线 DRC 已删除。 |
| F03 review 几何近似 | `d94985a` | routing-review 与 Python whole-net 连通性用精确焊盘铜形状和真实圆弧；操作投影覆盖 arc 增删。 |
| F04 旧 release 冒充当前 Gerber | `14b38b9` | 订单包总是从被读取 BOM/CPL 的那块板导出 Gerber，并在 staging 目录整包替换。 |
| F05 pair 零网格 panic | `953e194` | route / route_pair / plan_global_routes 在请求入口校验 grid、budget、deadline。 |
| F06 跨进程取消被覆盖 | `4a6d70a` | 取消写单调标记，owner 每个 checkpoint 读取。 |
| F07 apply 失败语义不一致 | `4a6d70a` | `apply_gated_patch` 是唯一 routing gate；DRC 或连通性拒绝即回滚；声明的 partial 视为接受但 `complete=false`。 |
| F08 可见性缓存与工作流分离 | `852b6c3` | 一个进程 gate 一个被跟踪的工作流，每次调用和 tools/list 都重读持久化状态。 |
| F09 固定 2 mm 邻域 | `6bfb730` | 邻域按 plan 自己的 `clearance_reach_mm` 扩张；没有 reach 的 plan 绑定精确板 hash。 |
| F10 差分对策略写在自由文本里 | `31711bb`、`178ef25` | `coupling` 是必填枚举，planner 与 routing-review 都读它。 |
| F11 单一来源扫描漏扫 | `9813994` | 递归扫描全部子包，并断言每个子包都被扫到。 |

同一轮还做了这些清理：`97e112a`（`layout_schematic_blocks` 改名为 `validate_schematic_block_layout`）、
`8266a0f`/`a3e499f`（datasheets 无人调用的 helper）、`bbc45df`（server 的 tools re-export）、
`ee5c519`（无投影的旧 handoff）、`594af76`（README 工具数）、`0949d45`（无效参数）。

### 0.2 不改的决定

- D1 被拒绝的 apply 一律回滚。D2 要求 DRC 时验证不可用就拒绝。D3 一个 MCP 进程只 gate 一个活动工作流，单 writer。
  D5 差分对的独立回退必须由 profile 显式声明。D8 Gerber 总是从当前板导出。
- 保留 KiCad 8/9 输入支持；保留 benchmark 的冻结尺子和 `bench.py` 的历史分支。
- D4、D9、D10 未定，见第 6 节，本文不替用户选择。

---

## 1. 现状调用链

### 1.1 一次调用怎么走

```
MCP stdio                      CLI                                skill 脚本
server.main (server.py:66)     tool_cli.run_call (:155)           skills/*/scripts/*.py
  │ activate(profile)            │ build 校验、load_workflow          │ 只经 kicad_auto_mcp.api（138 个 re-export）
  └───────────────┬──────────────┘                                    │
                  ▼                                                    │
  KiCadAutoMCP.call_tool (runtime/mcp_runtime.py:111)                  │
                  ▼                                                    │
  mcp_dispatch.call_tool_with_schema_errors (runtime/mcp_dispatch.py:44)
    ├ tool_visibility.rejection → 重读工作流状态 → ALLOWED_API_IDS[phase]
    ├ FastMCP Tool.run：pydantic 入参校验；任何异常包成 ToolError
    ├ profiling 包装 + round_response_floats
    └ mcp_responses._compact_converted_tool_result：剪枝、别名、脱敏、取整
                  ▼                                                    ▼
  tools/*.py（216 个 @mcp.tool）
    ├ try/except → runtime/server_core.error_response（按消息文本分类）
    ├ generation_workflow.authorize / _require_phase_if_managed（原理图写入）
    ├ 领域编排：规则解析、gate、pilot 重试、编译器、verified write、订单打包
    └ 响应整形：pcb/response_profiles、pcb/pcb_route_responses、server_core.write_response
                  ▼
  sch/*、pcb/*（其中 pcb_plan_apply、pcb_workspace_tx、pcb_lifecycle、pcb_workspace_layout
               已经在做应用级编排；27 个 pcb 模块直接写文件）
                  ▼
  provider：core/cli（kicad-cli）、core/pcbnew_*、core/drc_custom_rules（pcbnew 探针）、
            pcb/pcb_routing_engine（每次调用新起进程）、pcb/pcb_routing_review（长驻进程）、
            pcb/pcb_render（kicad-cli、pcbnew、inkscape）、pcb/jlcpcb_vendor（curl）、
            git（5 处）、PDF 工具（sch/global_library）
```

skill 脚本是第二个 transport：它们不经过 dispatch、可见性和响应投影，直接调用 `api.py` 导出的领域函数，
而其中几个脚本自己承担了完整的业务编排（见 1.2 的 S 行）。

错误目前有四种形态：gate 拒绝（JSON 文本，`isError=true`）、入参错误（`invalid_tool_input` JSON 文本）、
未捕获异常（纯文本，没有 code）、工具内捕获的错误（`isError=false`，`success:false` 加 `error_code`）。
`error_code` 字面值约 69 个，另有约 55 个经异常类传入；恢复提示分散在 `recovery_action`（12 处，全是句子）、
`next_action`（24 处，一部分是枚举，一部分是句子，一处是 dict）、`suggested_correction`、`remedy`、
`next_tool`、`hint` 六个字段里。

### 1.2 仍在跨层承担责任的位置

T = transport 做了领域或应用的事；R = 响应层做了业务判断；D = 领域层做了应用编排或持久化；
S = skill 脚本做了应用编排；P = 绕过 provider 边界。

| # | 位置 | 现在做了什么 | 应归属 |
|---|---|---|---|
| T1 | `tools/pcb_routing_plan_tools.py:180-346` `plan_pcb_negotiated_routes` | 167 行：gate、规则解析、pilot gate（自适应重试递归调用工具自身，253-283）、电源轨尺寸、走线顺序、拓扑、求解、记录 pilot | 应用服务 |
| T2 | `tools/pcb_route_execution_tools.py:77-141` `plan_pcb_multi_pad_route` | 十步编排：解析焊盘、读 graph、via 已定、拒绝 plane 网、keepout、规则、电源轨、拓扑、求解、stamp | 应用服务 |
| T3 | `tools/pcb_capabilities.py:58-62,116-563` | 从工具模块内 import 组合根 `tool_registry`；448 行静态字面量；能力缓存写入 `~/.kicad-auto/cache` | 应用服务（能力事实）+ transport（工具面那一段） |
| T4 | `tools/schematic_logical_reflow_tools.py:44-820` | 四个编译器，其中 `compile_chip_centric_logical_reflow_plan` 315 行；调用 kicad-cli netlist，三次把原理图复制到旁边的临时文件试写 | 编译器归 sch 领域，plan/apply 归应用服务 |
| T5 | `tools/schematic_block_planner.py` | 581 行不动点编译算法，外加 write plan 的持久化、消费和 verified write | 同上 |
| T6 | `tools/schematic_write_verification.py:384-536` `_verified_write` | 原理图写入事务本身（临时候选、检查、`os.replace`）在 tools 层；`compact_milestone_checks`（138-180）判定新增发现和 blocking 数 | 事务归 sch 持久化，编排归应用服务，判定归 sch 领域 |
| T7 | `tools/verification_tools.py:1171-1372` 等 | finalize 202 行：授权、证据闭包、持久化两个 receipt、15 项检查、带 git checkpoint 的阶段完成；connectivity prepare/commit、power flag close 同样在这里 | 应用服务 |
| T8 | `tools/workflow_tools.py:785-1010` | semantic handoff 的 rebind 与发布编排 | 应用服务 |
| T9 | `tools/presentation_tools.py:209-391` | presentation 编译器；遍历工作流 receipt 并调用 netlist | 编译器归领域，其余归应用服务 |
| T10 | `tools/jlcpcb_order_tools.py:166-811` | 订单 plan / DFM / fit（写全局库）/ Gerber 导出 / staging 发布的完整流程 | 领域（DFM、间距、规格）+ 应用服务 |
| T11 | `tools/pcb_fabrication_tools.py:619-729` | 两文件受保护写入和自带的回滚 | 应用服务 + 事务 |
| T12 | `tools/pcb_silkscreen.py:197-448` | 丝印清理算法 | pcb 领域 |
| T13 | `tools/read_tools.py:769`、`tools/pcb_read_tools.py:746` | 直接起 `git show` 子进程 | provider adapter |
| T14 | tools 之间互相 import 私有名 | `block_planner:50,55`、`workflow_tools:42`、`verification_tools:37-47`、`presentation_tools:40,44`、`schematic_label_tools:28,33`、`schematic_block_label_join_tools:37-45`、`pcb_power_sizing_tools:21` | 共享的部分下沉到应用服务或领域 |
| T15 | `runtime/generation_workflow.py`（1418 行）、`runtime/write_plans.py`、`runtime/generation_preflight.py` | 原理图生成状态机、plan 存储、预检都在 transport 层 | 应用服务 |
| T16 | `runtime/server_core.py:51-166` `error_response` | 按消息文本分类错误：`"stale_snapshot" in msg`、批量项正则、焊盘正则、`ValueError`→schema；两句固定的 `suggested_correction` | typed error |
| T17 | 文本判定的其它位置 | `workflow_tools._semantic_failure`（163-185）、`"no active schematic generation workflow" in str(exc)`（4 处）、`schematic_label_tools:183-198` 的字段猜测链、`schematic_authoring_tools:248` 的 `"[" in str(exc)`、`pcb_workspace_tools:156` 的 needs_user 判定、`verification_tools:1259` 的 TypeError 重试 | typed error |
| R1 | `pcb/response_profiles.py:293-315` `_discount_stale_zone_violations` | intermediate 阶段把引用 zone 的 clearance 归为 deferred，并**改写 `gate.drc_clean`** | DRC 判定属于 pcb 领域 |
| R2 | `pcb/response_profiles.py:200-281`、`934-952` | `_placement_receipt` 推导 `legalized/blocked`、`pass/fail`；`with_apply_receipt` 推导 `applied`、改写 `status` 为 `dry_run_preview` | ApplyOutcome |
| R3 | `pcb/response_profiles.py:724-736` `_plan_applicable` | 在响应层判定 plan 能否应用并去掉 sha256；与 apply 侧判定重复，且用了不存在的 op 名 `add_arc`（正确是 `add_arc_track`） | PlanEnvelope |
| R4 | `pcb/response_profiles.py:1033-1058`、`pcb/pcb_route_responses.py:128-166,285-307` | 回流路径 `continuous/reference_missing` 判定；失败提示 `hint`；evaluator 的 `pass/blocked/review` | 领域 / ValidationReport / recovery |
| R5 | `pcb/response_profiles.py:39` `persist_json_artifact` | 持久化函数放在响应模块里，`pcb_workspace_tx`、`pcb_plan_apply`、`pcb_special_routing` 等领域模块反向依赖它；`server_core.persist_read_artifact` 是第二个持久化器 | 工作区存储 |
| D1 | `pcb/pcb_plan_apply.py` | 规划（`plan_with_reroute`、`plan_stitching`、`plan_fanout`）、plan 持久化、apply 编排和接受策略在同一模块 | 规划求解留领域，其余归应用服务 |
| D2 | `pcb/pcb_workspace_tx.py:655-690` `apply_gated_patch` | 事务机制和接受策略（哪个检查 gate、怎么拒绝、返回什么 status）写在一起；receipt 的 `risk_level` 等内容也在这里决定 | 机制留事务模块，策略归应用服务 |
| D3 | `pcb/pcb_lifecycle.py:261-337` 发布 | 不在事务里；gate 失败也返回 `success:true`；bundle 里 `candidate_summary`、`budget_result` 是写死的常量 | 应用服务 + 事务 |
| D4 | `tools/pcb_workspace_tools.py:66` `apply_pcb_generation_patch` | 对任意板调用 `apply_pcb_operations`，不经工作区事务，也能直接写工作区候选板而不更新 manifest | 见问题 4 |
| S1 | `skills/pcb-review/scripts/review_runner.py:302-662` | 自带 S-expression 解析器（`pcb_graph.py`）和连通性分析（`pcb_connectivity.py`）；绕过 `core.cli.run_pcb_drc` 直接跑 kicad-cli（368-372）；推导结论；`review_bundle.design_rules_fingerprint` 重写了 `pcb_design_rules` 里的同名函数 | 应用服务 |
| S2 | `skills/sch-review/scripts/review_runner.py:1637` | 起一个 `python -m kicad_auto_mcp.server` 子进程，通过 MCP 调 `collect_schematic_review_evidence`；`review_bundle.compile_report` 438 行 | 应用服务 |
| S3 | `skills/sch-generation/scripts/bundle.py:173-238,1249-1280` | `validate_publish_phase` 直接读工作流状态文件，重写了一遍授权；publish 六步不成组原子，也不做 MCP 阶段完成会做的 git checkpoint | 应用服务 |
| P1 | provider 旁路 | git：`project_init`、两个 read 工具、`core/build_identity`、`report_builder`；kicad-cli：`pcb_render:126`、pcb-review runner、`provider_preflight`；curl：`jlcpcb_vendor`、`source_store` | provider adapter |

### 1.3 同一概念的多种写法

- `success` 有三种含义：执行完成（DRC、ERC、静态检查、roundtrip、placement）、判定通过（milestone、finalize、adjudicate）、写入落地（所有 mutator）。publish bundle 在 gate 失败时也是 `success:true`。
- apply 状态散落在 `applied`、`changed`、`candidate_modified`、`written`、`rolled_back`（PCB 是真恢复，原理图是名义上的）、`dry_run`、`preview_status`、`projected_counts` 里；status 字面值有 `routed`、`partially_routed`、`not_applied`、`no_change`、`nothing_to_change`、`no_overlaps`、`dry_run_preview`、`drc_rejected`、`connectivity_rejected`、`needs_user`、`blocked` 等。
- "没跑"有十几种写法：`not_evaluated`、`skipped:true`、`status:"skipped"`、`deferred`、`not_applicable`、`not_checked`、`unverified`、`unverified_clean`、`no_drc_evidence`、`unknown`、`baseline_source:"none"`、裸 `None`、`analysis_available:false` 等。ERC 关掉时返回 `{success:true, skipped:true}`，roundtrip 的 `gate_passed` 可以在 ERC 未跑时为 true。
- plan 有四种 id（`artifact:…/<kind>-<20hex>.json`、`plan-<uuid4>`、裸 64 hex、无 id）、五种板 hash 字段名、三种调用方 hash 参数；没有任何 plan 记录引擎版本（引擎 ping 返回的 `protocol_version` 被丢弃）；只有原理图 write plan 会被标记为已消费。
- 仍以精确板 hash 重放的 plan：special、stitching、plane fan-out、pad distance、layout、power distribution，以及原理图 write plan。前四种没有 `clearance_reach_mm`；stitching 还依赖 zone fill，而邻域摘要有意不含 fill。

### 1.4 修复后仍存在的文档与代码不一致

- `skills/pcb-generation/references/tool-semantics.md:112` 仍写"每次 apply 都让其它所有 plan 失效"，与 `6bfb730` 的邻域重放不符。
- `docs/contracts/pcb-generation/adapter-contract.zh-CN.md`"Mutation transaction"一节写失败时"candidate 标记为 rejected，保留失败阶段"，与 D1 冲突。
- `core/models.py:668-706` `WriteResult` 还留着注释为"historical compatibility spelling"的 `error` 字段。
- `refine_pcb_workspace_pad_distance` 不检查 plan 的 `success`，也不检查设计规则；`apply_pcb_power_distribution_rules` 的错误只有 `error` 没有 `error_code`；special apply 不检查板约束（目前靠精确板 hash 兜住）。

---

## 2. 目标边界

### 2.1 分层

```
transport   tools/、runtime/、server.py、tool_cli.py、tool_registry.py、api.py
              参数适配、RequestContext、授权询问、TypedError → wire、响应投影
    │ 只调用
    ▼
app         新子包 kicad_auto_mcp/app/
              一次完整业务操作：读输入 → 调领域 → PlanStore → 事务内执行与验证 → ApplyOutcome
    │
    ▼
domain      sch/、pcb/
              模型、解析、规则、求解请求、plan body、验证判定、freshness 依赖计算
    │
    ├──▶ 持久化：WorkspaceTransaction（pcb/pcb_workspace_tx.py）、原理图写入事务（sch/）、
    │            通用文件集事务机制（core/）、工作区 artifact 存储
    └──▶ provider adapter：kicad-cli、pcbnew、routing-engine、routing-review、渲染、vendor、git、PDF
```

Python 包的导入层次从 `core → sch → pcb → runtime → tools` 变为 `core → sch → pcb → app → runtime → tools`。
`app` 在 `pcb` 之上、`runtime` 之下：应用服务可以用全部领域代码，transport 可以调用应用服务，反过来都不行。
持久化和 provider adapter 不另设子包，它们留在依赖它们的最低一层（`core` 或所属领域），
边界靠"谁可以写文件、谁可以起子进程"的白名单测试来保证，而不是靠搬目录。

### 2.2 各层拥有的模块和禁止做的事

**Transport**

- 拥有：`server.py`、`tool_cli.py`、`tool_registry.py`、`api.py`（skill 的 Python 入口）；
  `runtime/mcp_runtime.py`、`mcp_dispatch.py`、`tool_visibility.py`、`toolsets.py`、`mcp_responses.py`、
  `response_rounding.py`、`server_core.py`（只剩路径解析与错误信封）；新增 `runtime/projection.py`，
  接收从 `pcb/response_profiles.py`、`pcb/pcb_route_responses.py`、`server_core.write_response` 拆出的纯投影；
  `tools/*.py`。
- 职责：入参 schema 校验 → 构造 typed 请求和 `RequestContext` → 调用一个应用服务 →
  把 `ApplyOutcome`、`PlanEnvelope` 摘要、`ValidationReport`、`TypedError` 投影成 wire（别名、裁剪、
  artifact-backed、取整）。
- 禁止：调用有副作用的领域函数；写文件；起子进程；按消息文本分类错误；在投影里计算或改写 `status`、
  `success`、blocking 数、`complete`、可应用性、恢复建议；一个工具调用另一个工具；tools 之间 import 私有名。

**Application service（`app/`）**

按业务操作族分中等粒度的模块，不设总入口：

| 模块 | 拥有的操作 | 主要来源 |
|---|---|---|
| `app/context.py` | `RequestContext`；绑定 `core/operation_control` 的取消与进度 | 新 |
| `app/plan_store.py` | `PlanEnvelope` 的写入、加载、校验、消费记录；plan kind 注册表 | `pcb_plan_apply.PLAN_BINDINGS`、`persist_plan`、`pcb_route_plans.load_workspace_plan`、`runtime/write_plans.py`、layout 与 power 的私有存储 |
| `app/pcb_apply.py` | 所有 PCB apply 共用的执行骨架与接受策略 | `pcb_workspace_tx.apply_gated_patch`/`rejected_apply` |
| `app/pcb_routing.py` | signal / multilayer / net / negotiated / global / special 的 plan 与 apply | T1、T2、`pcb_plan_apply` 的 apply 部分、`pcb_workspace_operations.route_workspace_negotiated`、`pcb_special_routing.route_workspace_special` |
| `app/pcb_placement.py` | layout、displacement、repair loop、pad distance | `pcb_workspace_layout` 的编排部分、`tools/pcb_placement_tools`、`tools/pcb_displacement_tools` |
| `app/pcb_board_edits.py` | zone、outline、via、stitching、fan-out、原始 patch、power 规则、制造 profile | `pcb_workspace_operations`、`pcb_patch_macros` 的 apply、T11、`tools/pcb_power_sizing_tools` |
| `app/pcb_workspace.py` | 创建、恢复、checkpoint、发布、发布到活动板 | `pcb_generation`、`pcb_lifecycle` 的编排部分 |
| `app/pcb_capabilities.py` | 能力清单的领域事实 | T3 |
| `app/sch_workflow.py` | 生成状态机、阶段授权、证据闭包、handoff 发布、生成包发布 | T7、T8、T15、S3 |
| `app/sch_edits.py` | 原理图 verified write、write plan 重放、presentation / reflow / 局部走线事务 | T4–T6、T9 的编排部分 |
| `app/reviews.py` | sch-review、pcb-review 的运行、bundle 编译与发布 | S1、S2 |
| `app/order.py` | JLCPCB plan、fit、build、发布 | T10 的编排部分 |

- 职责：拥有一次业务操作的完整流程和它的接受策略；返回 typed 结果；在事务内调用验证；
  拥有工作流阶段授权（transport 只询问）。
- 禁止：import `runtime`、`tools` 或 FastMCP；返回 wire dict 或按 response_profile 分支；
  绕过事务写工作区；起子进程；实现几何或求解算法；把异常吞成成功。

**Domain（`sch/`、`pcb/`）**

- 拥有：模型、解析与序列化、规则解析、求解请求构造与结果解释、plan body 构造、
  验证判定（给定证据得出 verified / rejected）、freshness 依赖计算（例如 `clearance_reach_mm`、邻域摘要）。
  新增 `sch/logical_reflow.py`、`sch/block_attached_planner.py`、`pcb/pcb_silkscreen.py`、`pcb/pcb_order.py`，
  接收从 tools 移来的编译器和算法。
- 禁止：import `app`；知道 MCP、response_profile、compact；读工作流阶段；写工作区（持久化模块本身除外）；
  在原理图旁边建临时文件（试写放进事务给的临时目录）。

**持久化（WorkspaceTransaction）**

- 拥有：`core/transaction.py`（新增，从 `pcb_workspace_tx.WorkspaceTransaction` 抽出的通用文件集捕获、恢复、
  ContextVar 重入）；`pcb/pcb_workspace_tx.py`（PCB 工作区的提交协议：候选板、规则 sidecar、graph、
  patch receipt、manifest 记录、DRC 参考缓存）；`sch/sch_write_tx.py`（新增，接收 `_verified_write`
  的临时候选与 `os.replace` 提交）；工作区 artifact 存储（`persist_json_artifact` 与
  `persist_read_artifact` 合并后放在 `pcb/pcb_artifacts.py`，与已有的读取侧放一起）。
- 写入分三类，各走一条路：工作区与项目状态只经事务；内容寻址的缓存（`.kicad-auto/drc-state`、
  plan 邻域快照、库索引、全局库）只经幂等的缓存写入函数；导出物（订单包、生成包、评审包）只经 staging 目录整体替换。
- 禁止：做接受判定或决定 status 字符串；事务模块只提供"在事务内运行，失败或被拒就回滚"的机制。

**Provider adapter**

- 拥有：`core/cli.py`（kicad-cli）、`core/kicad_install.py`、`core/pcbnew_zone_fill.py`、
  `core/drc_custom_rules.py` 的探针部分、`pcb/pcb_routing_engine.py` 的进程与协议部分、
  `pcb/pcb_routing_review.py`、`pcb/pcb_render.py`、`pcb/jlcpcb_vendor.py`；新增 `core/git.py`（合并 5 处 git）、
  `core/pdf_tools.py`（从 `sch/global_library.py:389-455` 移出）、`core/http_fetch.py`（合并两处 curl）。
- 约定：成功返回 typed 结果；进程不可用、超时、崩溃、缺报告一律抛 `ProviderUnavailable(provider, reason)`；
  provider 拒绝请求抛带稳定 code 的 `ProviderRejected`；不把缺失的报告当作空报告；长任务尊重取消。
  routing-engine 与 routing-review 的 RPC 错误增加稳定的 `data.error_code`（例如 `invalid_grid`、
  `invalid_budget`、`unknown_pad`、`ambiguous_pad`），Python 侧据此映射，删除 `error_response` 里的焊盘正则兜底。
- 禁止：业务判定（例如 DRC 是否 clean 由领域根据报告判断）；写工作区（输出到调用方给的路径或返回内容）。

### 2.3 RequestContext 与单 writer

`RequestContext` 由 dispatch（stdio、CLI）或 `api.py`（skill）构造，携带：项目根、被跟踪的工作流状态路径（D3）、
request id、操作句柄（deadline 与取消）。应用服务把它作为第一个参数。阶段授权只有一个实现：
`app/sch_workflow.authorize(ctx, tool_id)`；tools/list、dispatch gate、工具体内检查、skill 发布都调用它。
`_require_phase_if_managed` 和 `bundle.py:validate_publish_phase` 删除。D3 不变：不支持多 writer 和多项目并发。

### 2.4 用测试守住边界

- `tests/test_import_graph.py`：`LAYERS` 加入 `app`；新增规则：`tools/` 只能 import `app`、`runtime`、`core`，
  以及一个固定的输入契约模块白名单（`pcb/pcb_tool_params.py`、`pcb/pcb_tool_contracts.py`、`core/models.py`
  这类类型模块）。迁移期间白名单逐步收紧，每一步提交后都是自洽的。
- 新增 `tests/test_side_effect_boundaries.py`：`subprocess` 只能出现在 provider adapter 白名单里；
  `write_*_atomic` 和 `Path.write_*` 只能出现在持久化白名单里；`tools/`、`runtime/` 的白名单最终为空。
- `AGENTS.md` 与 `AGENTS.zh-CN.md` 的分层段落同步改写。

---

## 3. 共享类型

只统一信封：身份、依赖、版本、状态、验证、错误。各类 plan 的接受条件、失效粒度和求解算法保持各自的实现，
信封只把它们**声明**出来。

### 3.1 位置

全部放在 `core`：`core/errors.py`（`TypedError` 与注册表）、`core/outcome.py`（其余三个信封和
`ArtifactRef`、`SubjectRef`）。领域层产出 `CheckResult`，所以这些类型必须在最低层。用 pydantic 模型
（`extra="forbid"`），持久化与 wire 都由它序列化。

### 3.2 TypedError

```python
class KicadAutoError(Exception):
    code: str                      # 注册表里的稳定 code
    message: str                   # 给人读的说明，不参与任何判定
    recovery: RecoveryAction | None
    details: dict[str, Any]        # item_index、field_path、expected/current 等结构化字段

class RecoveryAction(BaseModel):
    kind: Literal["call_tool", "replan", "refresh_inputs", "fix_input", "ask_user", "retry"]
    tool: str | None = None        # kind == "call_tool"/"replan" 时要调用的工具
    arguments: dict[str, Any] | None = None
```

- `core/errors.py` 的 `ERROR_CODES` 是封闭注册表：code → 类别（input、stale、gate、provider、internal）
  和默认 `RecoveryAction`。现有带 `.error_code` 或 `.code` 的异常类（约 25 个）改为它的子类；
  `WorkflowGateError` 的约 70 处自由文本 raise 按失败类别给出 code。
- 批量项错误在知道下标的地方直接抛 `invalid_batch_item`（`details.item_index`、`details.field_path`），
  不再从消息里抠下标。
- wire 只有一种错误信封：`{success:false, error_code, message, recovery_action, details}`，gate 拒绝、
  入参错误、工具内错误、未捕获异常都用它；未注册的异常映射为 `internal_error` 并带异常类型名。
  `isError` 统一取一个值（倾向 `true`，实施时按 mcp 库对输出 schema 的校验行为确定）。
- 删除：`error_response` 的文本分类、`failure_type`、两句固定的 `suggested_correction`；
  `next_action`、`suggested_correction`、`remedy`、`next_tool`、`hint` 全部并入 `recovery_action`；
  `WriteResult.error`。

### 3.3 ValidationReport

```python
CheckStatus = Literal["verified", "rejected", "unavailable", "not_requested"]

class CheckResult(BaseModel):
    status: CheckStatus
    gating: bool                   # 本次操作的策略是否以它决定接受
    provider: str | None           # "kicad-cli drc"、"routing-review"、"kicad-cli erc"、"python" …
    subject_sha256: str | None     # 被检查的状态：apply 后的板、预览投影或原理图快照
    reference: Reference | None    # 增量检查的参考：source ∈ pre_apply | previous_patch | state_cache | none，附 reason
    counts: dict[str, int]         # blocking_introduced、pre_existing、warnings、deferred、open …
    evidence: ArtifactRef | None   # 完整报告
    reason: str | None             # unavailable / not_requested 的原因

class ValidationReport(BaseModel):
    checks: dict[str, CheckResult] # 稳定检查名：drc、connectivity、drc_cross_check、erc、netlist、
                                   # roundtrip、topology、static_checks、presentation_lint、placement、review_gate …
```

- 总判定是派生值，不存储：任一 gating 检查 `rejected` → rejected；否则任一 gating 检查 `unavailable` → unavailable；
  否则有 gating 检查且全部 `verified` → verified；没有 gating 检查 → not_requested。
- D2 的落点：一次要求验证的 apply，总判定为 unavailable 时，`ApplyOutcome` 为 rejected，
  `error_code="validation_unavailable"`，并回滚（D1）。
- "intermediate 阶段推迟引用 zone 的发现"是 DRC 判定的一部分，移到 `pcb/pcb_drc_phase.py`，
  以 `counts.deferred` 表达；不再在响应层改写 `drc_clean`。
- `adjudicate_pcb_connectivity` 的四态 `pass/blocked/unverified/unverified_clean` 拆成两个检查：
  `connectivity`（routing-review 的精确判定）和 `drc_cross_check`（KiCad 是否佐证，可为 unavailable）。
- 关掉的检查是 `not_requested`，不再是 `{success:true, skipped:true}`。

### 3.4 ApplyOutcome

以 `4a6d70a` 统一后的 apply 字段为起点：`applied`、`rolled_back`、`status`（`routed`、`drc_rejected`、
`connectivity_rejected`、`not_applied`、`no_change`、`dry_run_preview`、`partially_routed`）、`complete`、
`completion_gate`、`gate.*`、`drc_delta`、`error_code`。定稿为：

```python
ApplyStatus = Literal["previewed", "committed", "rejected", "not_applicable", "no_change"]

class ApplyOutcome(BaseModel):
    schema_version: Literal["apply_outcome.v1"]
    operation: str                 # apply 工具 id
    subject: SubjectRef            # 操作对象与操作前状态（候选板 / 原理图快照的 sha256）
    after_sha256: str | None       # 仅 committed 有
    plan: PlanRef | None           # {plan_id, digest}
    status: ApplyStatus
    complete: bool                 # 请求或 plan 的目标是否全部达成
    validation: ValidationReport
    rejection: Rejection | None    # {check, error_code, recovery_action}
    effects: Effects               # 按 op 计数、受影响的 net 与对象（别名）；预览时为预计值
    remaining: list[dict[str, Any]]# complete=false 时未完成的项，例如 unrouted_connections
    receipt: ArtifactRef | None    # 仅 committed 有：patch receipt / write receipt
    detail: dict[str, Any]         # 各操作自有的结果：距离报告、差分质量、placement 指标 …
```

不变量（由模型校验）：

- `rejection` 存在 ⇔ `status ∈ {rejected, not_applicable}`；此时 `after_sha256` 与 `receipt` 为空，对象未改变（D1）。
- `status == "committed"` ⇔ 对象已改变且有 receipt。
- `complete == false` 且 `committed` 只在策略允许 partial 时成立（目前只有以 `partial_ok` 求解的 negotiated plan），
  此时 `remaining` 非空。
- 预览（`dry_run=true`）是 `previewed`，`effects` 是预计值，`validation` 只含能在投影板上做的检查。

接受策略由应用服务按操作声明，不进信封：

| 操作族 | gating 检查 | 允许 partial |
|---|---|---|
| signal / multilayer / net / repair / special | drc（增量）、connectivity | 否 |
| negotiated | drc（增量）、connectivity | plan 以 `partial_ok` 求解时允许 |
| stitching / plane fan-out | drc（增量） | 否 |
| placement、pad distance、原始 patch、zone / outline / via 编辑、制造 profile | 无（drc 只报告） | — |
| 原理图写入 | 按 fast / milestone 等级：netlist、topology（preserve_topology 时）、erc、静态检查的新增项 | — |

wire 投影：`success` 只属于 transport 信封，等于"没有错误"，即 `status ∈ {previewed, committed, no_change}`；
`rejected`、`not_applicable` 投影为错误信封，同时带上 outcome 的验证摘要。删除的 wire 字段：
`applied`、`changed`、`dry_run`（输出侧）、`rolled_back`、`candidate_modified`、`written`、`preview_status`、
`projected_counts`、`plan_status`、嵌套的 `apply`、内联的完整 `plan`、`gate.*`、顶层 `drc_delta`。
输入参数 `dry_run` 不变。

### 3.5 PlanEnvelope

```python
class PlanEnvelope(BaseModel):
    schema_version: Literal["plan_envelope.v1"]
    plan_id: str                   # "plan:<kind>:<digest 前 20 位 hex>"，内容寻址
    kind: str                      # 注册的 plan kind，与 apply 工具一一对应
    planner: str                   # 产出它的工具
    subject: SubjectRef            # 求解时的对象状态
    dependencies: dict[str, str]   # 依赖名 → sha256：design_rules、board_constraints、placement_constraints、
                                   # profile、semantic_handoff、generation_input、project_rules、order_decisions …
    freshness: Freshness           # {policy: "exact" | "neighbourhood", reach_mm: float | None}
    solver: SolverRef              # {provider, protocol_version, capabilities, cost_profile} —— 只记出处
    result: PlanResult             # {status: solved | partial | failed | no_change, applicable, complete,
                                   #  open_count, failure_kind}
    body: dict[str, Any]           # kind 自有内容：operations、routes、metrics、trace …
```

- `digest` 是规范化信封（不含 `plan_id`）的 sha256，存放在文件名和 store 的索引里，不在被哈希的内容中。
- 存储：PCB plan 在工作区 `.kicad-auto/plans/`，原理图 plan 在原理图目录 `.kicad-auto/plans/`。文件不可变；
  消费记录写在 store 的账本里，所有 kind 统一返回 `plan_already_applied`。
- freshness 由 kind 声明、由领域函数执行：`neighbourhood` 调用 `pcb_plan_region.plan_fits_candidate`，
  `exact` 比较 subject。每个 dependency 都逐项比较。`solver` 不参与 freshness：plan 是一组几何操作，
  引擎升级不改变它能否在当前板上成立。
- `result.applicable` 只在 plan 侧算一次，删除响应层的 `_plan_applicable`（R3）。

各 kind 的声明保持现状，只是写明（问题 5 除外）：

| kind | freshness | 依赖 |
|---|---|---|
| signal、multilayer、multi-pad、negotiated、local / joint / loop repair | neighbourhood | design_rules、board_constraints；repair 另加 placement_constraints |
| special | exact（见问题 5） | design_rules、profile |
| stitching、plane fan-out | exact（依赖 zone fill，邻域摘要不含 fill） | design_rules |
| pad distance | exact | placement_constraints，新增 design_rules |
| initial layout | exact | generation_input、placement_constraints |
| power distribution | exact | project_rules |
| 原理图 write plan、presentation、局部走线、reflow、block | exact（preserve_topology 时另比 topology 指纹） | presentation 与局部走线新增 semantic_handoff |
| JLCPCB order | exact | order_decisions |

`plan_pcb_global_routes`（走廊指导）、`plan_pcb_power_implementation`、`plan_pcb_silkscreen_cleanup`
没有按 id 的 apply，属于报告，不套 PlanEnvelope。

### 3.6 明确不统一的东西

- 各 kind 的接受条件（3.4 的策略表）、失效粒度（3.5 的 freshness 表）、求解算法和 body 结构。
- 原理图与 PCB 的验证等级（fast / milestone 与 DRC 增量）。
- 评审包 `pcb_review.v1`、`sch_review` 的报告结构；只有其中的 gate 判定改用 `CheckStatus` 词汇。

---

## 4. 迁移计划

每一步是一个或几个独立提交，提交后代码、测试、skill 文档、README、契约 schema 一起自洽；只跑该步列出的定向测试。
M13、M15 与其它步骤无依赖，可以穿插进行。

| 步 | 内容 | 依赖 | 公开接口变化 |
|---|---|---|---|
| M1 | TypedError 与错误码注册表 | — | 所有工具的错误输出 |
| M2 | provider adapter 边界 | M1 | provider 失败的错误码 |
| M3 | `app` 层、RequestContext、阶段授权下移 | M1 | 无 |
| M4 | ValidationReport | M2 | 验证类工具的输出 |
| M5 | PCB apply → ApplyOutcome，事务与策略分离 | M3、M4 | 所有 PCB mutation 工具的输出 |
| M6 | 原理图写入 → ApplyOutcome | M3、M4 | 所有原理图写入工具的输出 |
| M7 | PlanEnvelope + PlanStore，PCB 规划编排进 app | M5 | PCB plan 工具输出、apply 输入 |
| M8 | 原理图 plan → PlanEnvelope，编译器归位 | M6、M7 | 原理图 plan 工具的 plan_id 与输出 |
| M9 | 能力清单服务 | M7 | 无 |
| M10 | 评审与生成发布进 app | M4、M6 | api.py 导出；skill 脚本行为 |
| M11 | JLCPCB 订单进 app | M7 | 订单工具输入输出 |
| M12 | 响应层收敛，拆响应测试 | M5–M11 | compact 形状细节 |
| M13 | `pair.rs` 拆分 | — | 无 |
| M14 | 拆 `test_generation_workflow.py` | M3、M6、M10 | 无 |
| M15 | 修复遗留几何与 schema 项 | — | `pcb_graph.v1` 新增焊盘字段 |

### M1 · TypedError 与错误码注册表

- 改：新增 `core/errors.py`；约 25 个带 code 的异常类改为 `KicadAutoError` 子类（`DrcCustomRulesError`、
  `VendorError`、`NetclassRuleError`、`PadAliasError`、`PreferenceError`、`AttachedPartError`、`WritePlanError`、
  `ConnectivityContractError` 等）；`WorkflowGateError` 的 raise 点给出 code；批量校验点直接抛 `invalid_batch_item`；
  `runtime/server_core.error_response` 改为只做 `KicadAutoError` / pydantic `ValidationError` / 未知异常三分支的信封构造；
  `mcp_dispatch`、`tool_visibility`、`tool_cli` 的三种错误形态改用同一信封。
- 删：1.2 表 T16、T17 列出的全部文本分类；`next_action`、`suggested_correction`、`remedy`、`next_tool`、`hint`；
  `WriteResult.error`；本地 `error=getattr(exc, "code")` 映射。
- MCP：所有工具的错误输出字段集合改变；部分 code 改为注册名；`recovery_action` 从句子变为对象。输入不变。
- skill 文档：`pcb-generation` 与 `pcb-routing` 的 `references/tool-semantics.md`（recovery_action、错误码段落）、
  `sch-generation/references/workflow-contract.md` 与 `quick-reference.md`（`next_action`、stale 重试）、
  `sch-review/references/tool-semantics.md`。
- 测试：新增 `tests/test_error_envelope.py`（注册表封闭：静态扫描每个 raise 的 code 都已注册；三分支映射；
  runtime 与 tools 不再出现 `in str(exc)`）；更新断言旧字段的用例。

### M2 · provider adapter 边界

- 改：新增 `core/git.py`（合并 `pcb/project_init._git`、`create_git_checkpoint`、两个 `git show`、`core/build_identity`）、
  `core/pdf_tools.py`、`core/http_fetch.py`；`pcb_render` 的 kicad-cli 调用改经 `core/cli`；`EngineUnavailable`、
  `ReviewUnavailable`、`KiCadCliError`、`RenderToolError`、`VendorError` 归入 `ProviderUnavailable` / `ProviderRejected`；
  `routing-engine/src/proto.rs` 与 `routing-review/src/rpc.rs` 的 RPC 错误加 `data.error_code`，
  在已有的请求入口校验处给出（不动求解代码）；pcb-review runner 与 `provider_preflight` 改调 api 的 DRC 与版本函数；
  `report_builder` 的 git 改调 api。
- 删：各处自带的 `subprocess.run`；`error_response` 的焊盘正则兜底。
- MCP：provider 失败统一为 `provider_unavailable` / `provider_rejected`。
- 文档：`AGENTS.md`、`AGENTS.zh-CN.md`（provider 规则）；`skills/pcb-review/references/providers.md`。
- 测试：`test_side_effect_boundaries.py` 的子进程部分；`cargo test -p routing-engine --test route`、
  routing-review 的 rpc 单测；受影响的 provider 测试（render、vendor、引擎桥）。

### M3 · `app` 层、RequestContext、阶段授权下移

- 改：新建 `kicad_auto_mcp/app/`；`runtime/generation_workflow.py`、`runtime/generation_preflight.py` →
  `app/sch_workflow.py`（状态机与 `authorize` 不改语义，只换位置并改为接收 `RequestContext`）；新增 `app/context.py`；
  dispatch 与 `api.py` 构造 context；`tool_visibility` 询问 `app/sch_workflow`；`server_core` 里带 git checkpoint 的阶段完成
  移入 `app/sch_workflow`。
- 删：`_require_phase_if_managed` 与它的跨模块私有 import；`bundle.py:validate_publish_phase`（改调 api 的授权函数）。
- MCP：无。
- 文档：`AGENTS.md`、`AGENTS.zh-CN.md`（分层列表、`ALLOWED_API_IDS` 的路径）；`docs/mcp-toolsets.md` 与中文版。
- 测试：`test_import_graph.py`（新 `LAYERS` 与 tools 导入白名单）、`test_toolsets.py`、`test_public_api.py`、
  工作流授权相关用例。

### M4 · ValidationReport

- 改：`core/outcome.py`（`CheckResult`、`ValidationReport`、`ArtifactRef`、`SubjectRef`）；产出方：
  `pcb/pcb_drc_phase.py`（含从 R1 移来的 zone 推迟判定）、`pcb_routing_review.check_pad_connectivity`、
  `pcb_routing_gates.adjudicate_connectivity`（拆成两个检查）、`pcb_placement_validation`、`sch/review.py`
  （静态检查、ERC 映射）、`compact_milestone_checks`（移入 `sch/`）、roundtrip、finalize；provider unavailable 变为
  `CheckStatus.unavailable`。
- 删：`skipped:true`、`gate_passed`/`execution_success` 并列、`unverified_clean`、`blocking_drc_count:None`、
  各处 `not_evaluated`、`agree_for_requested_scope:None`、`analysis_available`、`drc_evidence_available`、
  `_release_gate` 同时接受 `pass` 与 `passed`。
- MCP 输出：`run_erc`、`roundtrip_schematic`、`run_schematic_static_checks`、`validate_schematic_milestone`、
  `finalize_schematic_verification`、`check_pcb_target_pad_connectivity`、`adjudicate_pcb_connectivity`、
  `read_pcb_drc_report`、`validate_pcb_placement`、`evaluate_pcb_route_quality`、`evaluate_pcb_differential_pairs`、
  `analyze_pcb_postfill`。
- 持久化：生成工作流的阶段 receipt 中嵌入的检查结果（见问题 2）；DRC 证据 artifact 仍存原始报告，不变。
- skill 文档：`sch-review`（tool-semantics、report-schema）、`sch-generation`（stage-7-finalize、workflow-contract）、
  `pcb-review`（providers、report-schema）、`pcb-routing/references/tool-semantics.md`（gate 段落）、`pcb-displacement`。
- 测试：新增 `tests/test_validation_report.py`（unavailable 不等于 verified；总判定派生规则）；更新受影响的工具测试。

### M5 · PCB apply → ApplyOutcome，事务机制与接受策略分离

- 改：`core/outcome.py` 加 `ApplyOutcome`；`core/transaction.py` 抽出通用机制；`pcb/pcb_workspace_tx.py` 只保留事务、
  提交协议与 DRC 参考；新增 `app/pcb_apply.py`（策略表与执行骨架：事务内 commit → 验证 → 按策略接受或回滚 → outcome）；
  所有 PCB apply 的编排移入 `app/pcb_routing.py`、`app/pcb_placement.py`、`app/pcb_board_edits.py`、`app/pcb_workspace.py`：
  `pcb_plan_apply` 的六个 `apply_*`、`route_workspace_negotiated`、`route_workspace_special`、layout apply、
  `pcb_patch_macros` apply、zone / outline / arc / via / update_zone / cleanup、`apply_pcb_placement_patch`、
  `apply_pcb_power_distribution_rules`、`apply_pcb_fabrication_profile`（T11）、checkpoint 与两个 publish（D3）。
- 顺带修正：pad distance 检查 plan 状态与设计规则；power distribution 错误带 code；checkpoint 与 publish 进入事务；
  publish 删除写死的 `candidate_summary`、`budget_result`，gate 失败时 outcome 为 committed，
  `validation.review_gate=rejected`（发布 blocked bundle 作为证据，是现有行为）。
- 删：`apply_gated_patch`、`rejected_apply`、`_gated_result`、`_not_applicable`、`special_plan_not_applicable`；
  `response_profiles` 的 `with_apply_receipt`、`_placement_receipt` 推导和 `_pcb_compact` 的 apply 字段推导；
  `apply_pcb_generation_patch` 视问题 4 的答复处理。
- MCP 输出：全部 PCB mutation 工具（`route_pcb_workspace_*` 5 个、`repair_pcb_workspace_*` 3 个、
  `refine_pcb_workspace_pad_distance`、`stitch_pcb_workspace_vias`、`fanout_pcb_workspace_plane_vias`、
  `layout_pcb_workspace`、`apply_pcb_workspace_patch`、`apply_pcb_placement_patch`、zone / outline / via / cleanup 工具、
  `checkpoint_pcb_generation_workspace`、`publish_pcb_generation_bundle`、`publish_pcb_candidate_to_active`、
  `apply_pcb_power_distribution_rules`、`apply_pcb_fabrication_profile`、`migrate_pcb_to_default_four_layer`）。输入不变。
- 持久化：`patch_receipt.v1` → `v2`（receipt 内含 outcome 的验证与 effects）；`workspace.json` 的 patch 记录。
- 文档：`pcb-routing`（Apply receipts、Partial commit、gate 段落、SKILL.md）、`pcb-generation`（Mutation receipts、SKILL.md）、
  `pcb-displacement`；`docs/contracts/pcb-generation/adapter-contract.md` 与中文版的 Mutation transaction / Mutation result
  （同时改掉与 D1 冲突的"保留 rejected candidate"）；schema `patch_receipt`、`placement_receipt`；
  `benchmarks/routing/worker.py` 读 `status` 而非 `applied`。
- 测试：新增 `tests/test_apply_outcome_policy.py`，用替身判定函数覆盖策略矩阵（通过、DRC 拒绝、连通性拒绝、
  验证不可用、partial）；更新 `test_apply_gate_attribution.py`、`test_pcb_routing_gates.py`。

### M6 · 原理图写入 → ApplyOutcome

- 改：`tools/schematic_write_verification.py` 拆为 `sch/sch_write_tx.py`（临时候选与提交）与 `app/sch_edits.py`
  （快照守卫、KiCad 锁检查、按等级验证、outcome）；`reroute_schematic_net` 自带的字节恢复改走同一路径；
  `server_core.write_response`、`compact_batch_result`、`stale_write_result` 的投影部分移到 `runtime/projection.py`。
- 删：`core/models.WriteResult`；名义上的 `rolled_back`；`changed=bool(operations)` 这类在预览时也为真的字段。
- MCP 输出：`sch_write`、`sch_fix`、`sch_presentation` 组里的全部写入工具。输入不变。
- 文档：`sch-generation`（quick-reference、stage-4-topology、stage-6-presentation、presentation.md、workflow-contract）、
  `sch-review/references/tool-semantics.md`（safe ERC fix）。
- 测试：新增一个最小用例集（committed；拓扑改变被拒且文件未动；stale snapshot 错误）；更新
  `test_compact_tool_responses.py` 等直接断言 `WriteResult` 字段的用例。

### M7 · PlanEnvelope + PlanStore，PCB 规划编排进 app

- 改：`core/outcome.py` 加 `PlanEnvelope`；新增 `app/plan_store.py`；T1、T2 与 `tools/pcb_placement_tools`、
  `tools/pcb_displacement_tools`、`tools/pcb_workspace_tools`（layout、stitching、fan-out）、`tools/pcb_power_sizing_tools`
  的规划编排移入 app；引擎 ping 返回的 `protocol_version`、`capabilities` 与成本配置记入 `solver`。
- 删：`persist_plan`、`_bind_context`、`require_plan_kind`、`load_plan`、`pcb_route_plans.load_workspace_plan`；layout 的
  `plans/<uuid>.json` 存储、`manifest.layout_plans` 与 `_verify_layout_plan_binding`；power distribution 的 `_load_distribution`；
  `_plan_applicable`；special 与 pad distance 顶层重复的 `board_hash`。
- MCP：plan 工具统一返回 `plan` 摘要（`plan_id`、`kind`、`status`、`applicable`、`complete`、`open_count`、`freshness`），
  去掉 `plan_artifact` 对象；`plan_id` 格式改为 `plan:<kind>:<hex>`；apply 工具去掉 `expected_plan_sha256`（问题 6）。
- 持久化：所有 PCB plan 文件（见问题 2）。
- 文档：`pcb-routing`、`pcb-generation`、`pcb-displacement` 的 plan 段落；修正 `pcb-generation/references/tool-semantics.md:112`
  的"每次 apply 都让所有 plan 失效"；新增 `docs/contracts/pcb-generation/schemas/plan_envelope.v1.schema.json`，
  已有 plan schema 改为 body schema。
- 测试：新增 `tests/test_plan_store.py`（内容寻址、篡改拒绝、exact 与 neighbourhood 分派、消费账本）；更新
  `test_route_plan_replay.py`、`test_special_route_plan_binding.py`。

### M8 · 原理图 plan → PlanEnvelope，编译器归位

- 改：`runtime/write_plans.py` 并入 `app/plan_store.py`；T4 的编译器 → `sch/logical_reflow.py`，T5 的算法 →
  `sch/block_attached_planner.py`，T9 的编译器并入已有的 `sch/semantic_presentation.py`，T12 → `pcb/pcb_silkscreen.py`；
  编译器的试写在事务给的临时目录里进行，不再在原理图旁边建临时文件；plan/apply 编排进 `app/sch_edits.py`。
- 删：`tools/schematic_logical_reflow_tools.py`、`tools/schematic_block_planner.py` 中的算法与 plan 管理代码；裸 hex 的 write plan id。
- MCP：原理图 plan 类工具的 `plan_id` 格式与 plan 摘要输出。输入不变。
- 文档：`sch-generation`（presentation.md、stage-6-presentation、quick-reference）。
- 测试：`test_plan_store.py` 增加一个原理图 kind；现有 presentation、reflow、block 测试改 import 路径。

### M9 · 能力清单服务

- 改：`app/pcb_capabilities.py` 从各注册表构建能力事实（plan 绑定、style、差分对、special kind、provider 可用性），
  缓存写入走缓存函数；`tools/pcb_capabilities.py` 只拼接工具面那一段（来自 `runtime/toolsets.GROUPS`）并投影。
- 删：工具模块对 `tool_registry` 的 import；能与注册表重复的静态字面量。
- MCP：输出形状不变。
- 文档：无。
- 测试：`test_large_response_profiles.py` 里的 4 个能力清单用例移到 `tests/test_pcb_capabilities.py`。

### M10 · 评审与生成发布进 app

- 改：`app/reviews.py` 接收 pcb-review runner 与 bundle 的编排，DRC 改经 `core/cli`，图与连通性改用
  `read_pcb_graph` 与 `pcb_connectivity_analysis`（问题 8）；sch-review 的证据收集改为进程内调用应用服务，不再起 MCP 子进程，
  profiling 记录在进程内写；`bundle.py` 的 prepare / finalize / publish 编排进 `app/sch_workflow.py`，发布用一次项目事务完成
  staging 替换、`state.json` 更新和阶段完成（问题 9）；skill 脚本只剩 argparse → api → JSON。
- 删：`skills/pcb-review/scripts/pcb_graph.py`、`pcb_connectivity.py`、`review_bundle.design_rules_fingerprint`；
  `bundle.py` 读工作流状态文件的代码；`api.py` 中只被 skill 测试使用的 18 个导出（测试改走服务入口）。
- MCP：无（问题 7 推荐不新增工具）。`api.py` 导出变化。
- 文档：`pcb-review`（SKILL.md、providers.md、report-schema.md）、`sch-review`（SKILL.md、tool-semantics、report-schema）、
  `sch-generation`（stage-7-finalize、handoff.md、git-checkpoints.md）。
- 测试：服务行为测试放 `kicad-auto-mcp/tests/test_app_reviews.py`、`test_app_generation_publish.py`；skill 测试只保留 CLI 冒烟。
  `skills/pcb-review/tests/test_pcb_review_runner.py`、`skills/sch-review/tests/test_review_runner.py` 相应缩减。

### M11 · JLCPCB 订单进 app

- 改：T10 拆为 `pcb/pcb_order.py`（DFM、实体间距、订单规格、复核）与 `app/order.py`（plan → PlanEnvelope，依赖板与
  `pcb-assembly-order.json`；按 `plan_id` build；Gerber 经 `core/cli`；staging 整包替换）。
- 删：build 时重新跑一遍 `_plan`；`expected_order_sha256`。
- MCP：`plan_jlcpcb_order` 返回 plan 摘要；`build_jlcpcb_order_package` 的输入改为 `plan_id`。
- 文档：`pcb-order-jlcpcb`（SKILL.md、references/order-file.md）。
- 测试：`test_jlcpcb_order_tools.py` 中 plan 绑定与 stale 用例。

### M12 · 响应层收敛

- 改：`pcb/response_profiles.py`、`pcb/pcb_route_responses.py` 的剩余内容分开：持久化并入工作区 artifact 存储，
  纯投影进 `runtime/projection.py`；R4 的判定移回领域（回流路径汇总进 postfill 分析，`failure_detail_compact` 进
  `pcb_workspace_operations` 的调用方，提示并入 `recovery_action`）；两个 `validate_large_response_options` 合并。
- 删：`pcb/response_profiles.py`、`pcb/pcb_route_responses.py` 两个文件；`.kicad-auto/read-artifacts` 与
  `response-artifacts` 两个目录合一。
- MCP：compact 形状的细节随投影统一（字段名已在 M4–M11 改过）。
- 文档：`docs/contracts/pcb-generation/adapter-contract.md` 与中文版的 artifact 段落（目录合一）；
  `pcb-generation/references/tool-semantics.md` 的 artifact reader 段落。
- 测试：拆 `test_large_response_profiles.py` 与 `test_mcp_compact_defaults.py`，按合同分为
  `test_projection_transport.py`（剪枝、schema 必需的空数组、取整、schema 发布）、`test_projection_aliases.py`
  （别名与脱敏）、`test_artifact_reader.py`、`test_graph_slice.py`、`test_mutation_projection.py`、`test_plan_projection.py`；
  删除只钉文案、长度和内部调用的断言（例如 `completion_gate.action.startswith("do_not_treat")`）。

### M13 · `pair.rs` 拆分

接口与行为不变，`crate::pair::{route_pair, route_one, PairRequest, PairRouted}` 保持原样，`route.rs`、`negotiate.rs`、
`proto.rs` 不改。

| 新文件 | 内容（`pair.rs` 现行号） |
|---|---|
| `pair/mod.rs` | 模块文档、常量、`Lane`、`Pose`、`Pair` 与几何小函数（1-275、1010-1022），`pub use` |
| `pair/request.rs` | `PairRequest`、`PairRouted`、`parse`、`route_pair`、`route_one`、`blocking_objects`、`solve`（1023-1342） |
| `pair/fanout.rs` | `fan_out`、`poses`、`promote`、`route_fan_outs`、`clean_fan_outs`、`fan_outs`、pose 的 skew 价格（276-659） |
| `pair/body.rs` | `St`、`Body` 与 `Space` 实现、`Field`/`distance_field`、`body`、`centreline`、`lane_runs`、`Lanes`、`lane_operations`、`emit`（660-1009、1343-1589、1720-1814） |
| `pair/tuning.rs` | `corner_skew`、`bump`、`tune` 及调谐常量（149-153、1590-1719） |

- 文档：只改 `routing-engine/src/lib.rs` 的模块说明；Python、skill、MCP 都不变。
- 测试：`cargo test -p routing-engine`（含 `tests/pair.rs` 与 inline 单测）、`cargo clippy`。
- 建议用户用冻结尺子跑 benchmark 的 pair 用例，要求 operations 逐字节一致（问题 3）。

### M14 · 拆 `test_generation_workflow.py`

按合同拆成六个文件：receipt 链与恢复、阶段授权与 token、connectivity gate 与 power flag、presentation 与 block、
semantic handoff、final verification。删除只钉文案、长度或内部调用次数的断言。没有生产代码、MCP 或文档改动。
M10 以后 `skills/*/tests` 里的 runner 测试同样按合同收缩；`test_skill_public_contract_policy.py`、
`test_sch_generation_skill_shape.py` 中钉住英语短句和行数的断言改为结构检查（入口存在、章节存在）。

### M15 · 修复遗留

- `pcb/pcb_postfill.py:182,267,284` 的焊盘包围盒改为 `core.geometry` 的精确焊盘铜形状。
- 板 graph 的焊盘加入 chamfer、`rect_delta` 和 custom primitives（`pcb_board` 解析，`pcb_graph.v1` 增加可选字段）；
  `core.geometry.PadOutline` 与 routing-review 的 `geometry::pad_outlines` 改用真实形状，替换现在"custom 只取 anchor、
  梯形取中线"的保守近似。
- `pcb_generation_input.v1` 删除始终为 null 的 `dxf_artifact_ref`（schema 与 `pcb_generation_input.py:254,263`），
  版本处理见问题 2。
- special plan 的邻域重放按问题 5 处理。
- MCP：graph 读取工具（`read_pcb_generation_graph`、`read_pcb_generation_graph_slice` 的 pad 投影）多出焊盘形状字段；
  `analyze_pcb_postfill` 的接触结果可能变化。
- 文档：`docs/contracts/pcb-generation/schemas/pcb_graph.v1.schema.json`、`pcb_generation_input.v1.schema.json`。
- 测试：postfill 与连通性的焊盘形状正反例各一个；routing-review 的 pad outline 单测。

### 全量回归建议

按仓库约定由用户运行：M1、M5、M6、M7 之后各跑一次默认 suite（错误信封、apply 输出、plan 格式影响面广）；
M5、M7、M13 之后跑一次 routing benchmark；M15 之后跑真实板的 postfill 与连通性。

---

## 5. 明确不做的事

- 不重写 Rust routing-engine 主体。board、check、search、lattice、topology、negotiate、cost、finalize 不动；
  只拆 `pair.rs` 的内部结构，只在 RPC 边界加错误码。
- 不建吞下所有逻辑的 `service.py`，也不建"通用 Operation 基类"框架；`app/` 按操作族分模块。
- 不机械搬文件。只有模块的职责改变时才移动（编排离开 transport、持久化离开领域、算法离开 tools）；
  `sch/`、`pcb/` 内部现有的分模块不重排。
- 不新增兼容层：不保留别名字段、旧格式读取、过渡期输出或双写。
- 不统一各类 plan 的接受条件、失效粒度或求解算法；不把 freshness 合成一个 hash。
- 不新增或合并 MCP 工具，不改工具名（问题 4、问题 7 的答复除外）。
- 不改 D1、D2、D3、D5、D8 的语义，不动 KiCad 8/9 输入支持，不升级冻结尺子，不碰 `bench.py` 的历史分支。
- 不把 review 与 solver 合并成一个实现，routing-review 保持独立 crate。
- 不支持多 writer、多项目并发。
- 不改原理图 KiCad-true scene、block planner、placement 的算法，只移动它们所在的层。
- 不以测试文件数或用例数为指标，不为证明工程结果正确而堆合成夹具。

---

## 6. 需要用户决定的问题

1. **公开工具的兼容承诺（D10）。** M1、M4–M8、M11 会一次性改变大部分工具的输出形状、错误码、`recovery_action`
   和 `plan_id` 格式。
   推荐：这一轮不做弃用期，也不做双输出，仓库内 skill 文档随同一提交更新；工具名和输入只在步骤里列出的地方改变。
   收束完成后，稳定承诺的单位是信封的 `schema_version`，不是逐个工具。前提是没有仓库外的消费者，请确认。

2. **旧 artifact 的迁移窗口（D4）。** 受影响的持久化文件：`patch_receipt.v1`、`workspace.json` 的 patch 记录、
   全部 plan 文件、原理图 write plan、layout plan、生成工作流阶段 receipt 中嵌入的检查结果、`pcb_generation_input.v1`。
   推荐：不留窗口，也不写旧格式读取代码。格式改变的文件提升 `schema_version`，遇到旧版本就 fail closed，
   给出 `artifact_format_outdated` 和恢复动作：PCB 工作区用 `create_pcb_workspace_from_board` 从候选板重建；
   plan 重新规划；原理图 write plan 重新 dry run；routing-test 模板用 build-routing-test 重建。
   正在进行中的原理图生成工作流从受影响的阶段 `reopen_generation_phase` 重走。需要你确认的是：
   现在有没有不能重建、必须保留的进行中工作区或生成工作流。

3. **真实基准与冻结尺子（D9）。**
   推荐：
   - 这一轮不升级尺子。M13 用尺子做逐字节对比来验收。
   - 收束结束后，把升级尺子作为单独一步：routing-review 的几何在 `d94985a` 变了，而尺子冻结在旧树上，测的还是包围盒和弦近似。升级后重测基线。
   - 这一轮不加入可分发的真实板资产，需要时只用你拥有版权的板，另行决定。

4. **`apply_pcb_generation_patch` 的去留。** 它对任意板写操作，不经工作区事务，也能绕过 manifest 写工作区候选板。
   目前只有 benchmark worker 和三个测试在用。
   推荐：删除该工具。benchmark worker 改为在临时工作区上调用 `apply_pcb_workspace_patch`；
   benchmark 的冻结尺子本身不受影响。
   备选：保留它，但拒绝工作区候选板。

5. **special plan 是否改为邻域重放（D7 的一个实例）。** 现在 special、stitching、fan-out、pad distance 都只在精确板 hash 下重放。
   推荐：special 改为 neighbourhood，即 stamp pair 规则的 `clearance_reach_mm`，并补上它现在缺的板约束检查。
   stitching 和 fan-out 依赖 zone fill，pad distance 是全局最短化，这三种保持 exact。

6. **删除 apply 工具的 `expected_plan_sha256` 和 `expected_order_sha256` 输入。**
   推荐：删除。`plan_id` 是内容寻址的，store 加载时会校验摘要，与"模型信封不传 hash"的现有方向一致。

7. **评审与发布编排进入 app 后的入口形态。**
   推荐：保留现有 skill 脚本作为薄 CLI，不新增 MCP 工具，避免增加每个会话的固定上下文。
   sch-review 不再通过子进程起 MCP server 收集证据，改为进程内调用；profiling 记录照写，但不再经过 MCP transport 计时。

8. **pcb-review 自带的解析器和连通性分析（D6 的一个实例）。** `skills/pcb-review/scripts/pcb_graph.py` 有一套自己的
   S-expression 解析器，`pcb_connectivity.py` 有一套自己的连通性判定，与 `read_pcb_graph`、`pcb_connectivity_analysis` 并存。
   推荐：删掉这两套，改用规范实现。评审的独立性由 KiCad DRC 和 routing-review 保证，第三套表示只会再出一次 F03 那样的分歧。

9. **原理图生成包发布的语义。** 现在 `bundle.py` 发布要走六步，这六步不成组原子，也不做 git checkpoint，而 MCP 的阶段完成会做 checkpoint。
   推荐：把发布改为一次项目事务，失败时整体回滚，并且像其它阶段完成一样做 git checkpoint。
