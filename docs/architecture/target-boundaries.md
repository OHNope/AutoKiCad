# 目标边界与收束迁移设计

状态：第二版设计稿，基线 `main` `243d935`。本文只是设计，M1 尚未开始。

- 第一版是 `b6072c3`，基线 `68398e8`；rebase 到 `243d935` 后为 `f3e8872`，内容不变。复审一引用的行号都指第一版。
- 本版的修订依据：
  - 用户 2026-10-31 的决定（§0.3）；
  - 复审一 [target-boundaries-review.zh-CN.md](target-boundaries-review.zh-CN.md) 的 A1–A7 与 B、C、D 节；
  - 复审二（已在 `243d935` 上核对）；
  - `68398e8..243d935` 九个提交的重审（§0.2）；
  - 用户 2026-11-01 对第二版 §7 六个点的答复（§7 已全部定案）。
- 文中所有 file:line 都已在 `243d935` 上重新核对。

本文落实 astra 审查（基线 `9800ad8`）第 05 节"需要收束的责任"和第 08 节"后续重构/重写顺序"提出的目标边界。
F01–F11 已经修复，本文以修复后的代码为起点，不重做这些修复，也不回退。

内容：

0. 基线、新变化与已定决定；
1. 现状调用链，以及仍在跨层承担责任的位置；
2. 目标边界：五层各自拥有的模块和禁止做的事，以及单 writer；
3. 共享类型：`TypedError`、验证、`SubjectRef`/`Effects`、`ApplyOutcome`、`PlanEnvelope`，以及几何契约；
4. 执行协议：提交点、崩溃恢复、消费、重试、导出物与 Git checkpoint；
5. 迁移计划：探针分支、集成分支、各步骤内容，以及手工修复清单；
6. 明确不做的事；
7. 与复审意见的分歧：已定案。

---

## 0. 基线、新变化与已定决定

### 0.1 F01–F11 的修复位置

| 发现 | 修复提交 | 修复后的事实（本设计以此为前提） |
|---|---|---|
| F01 候选板与元数据不在同一事务 | `4a6d70a` | `pcb/pcb_workspace_tx.py` 的 `workspace_transaction` 拥有一次 mutation 写入的全部工作区文件；出现异常就整体回滚；可重入。 |
| F02 DRC 基线不可用被当作通过 | `4a6d70a` | 参考 DRC 取 apply 前一刻的板。取不到时 `baseline_source="none"`，所有发现都算新增。entry 基线 DRC 已删除。 |
| F03 review 几何近似 | `d94985a` | routing-review 与 Python whole-net 连通性都用精确的焊盘铜形状和真实圆弧；操作投影覆盖 arc 的增删。 |
| F04 旧 release 冒充当前 Gerber | `14b38b9` | 订单包总是从读取 BOM/CPL 的那块板导出 Gerber，并在 staging 目录整包替换。 |
| F05 pair 零网格导致 panic | `953e194` | route、route_pair、plan_global_routes 在请求入口校验 grid、budget、deadline。 |
| F06 跨进程取消被覆盖 | `4a6d70a` | 取消写成单调标记，owner 在每个 checkpoint 读取。 |
| F07 apply 失败语义不一致 | `4a6d70a` | `apply_gated_patch` 是唯一的 routing gate。DRC 或连通性拒绝就回滚；声明的 partial 视为接受，但 `complete=false`。 |
| F08 可见性缓存与工作流分离 | `852b6c3` | 一个进程 gate 一个被跟踪的工作流；每次调用和每次 tools/list 都重读持久化状态。 |
| F09 固定 2 mm 邻域 | `6bfb730` | 邻域按 plan 自己的 `clearance_reach_mm` 扩张；没有 reach 的 plan 绑定精确板 hash。 |
| F10 差分对策略写在自由文本里 | `31711bb`、`178ef25` | `coupling` 是必填枚举，planner 与 routing-review 都读这个字段。 |
| F11 单一来源扫描漏扫 | `9813994` | 递归扫描全部子包，并断言每个子包都被扫到。 |

同一轮还做了以下清理：

- `97e112a`：`layout_schematic_blocks` 改名为 `validate_schematic_block_layout`；
- `8266a0f`、`a3e499f`：删除 datasheets 中无人调用的 helper；
- `bbc45df`：删除 server 对 tools 的 re-export；
- `ee5c519`：删除无投影的旧 handoff；
- `594af76`：更新 README 中的工具数；
- `0949d45`：删除无效参数。

`68398e8..243d935` 的九个提交没有改动任何承载上述修复的文件。

### 0.2 `68398e8..243d935` 的新变化

符合目标边界、本文直接沿用的两项：

- **G1 · `0fd1e9b`：元器件角色由 AI 判定。**
  - 语义 handoff 新增必需的 `component_roles.v1` artifact，`pcb_guidance` 升为 v2。
  - `sch/component_roles.py` 只提供事实并检查闭包；`review_pcb_component_roles` 是只读、调用、返回的薄工具。
  - 由此，已有的 handoff 都需要重新派生，与 §5.5 的手工修复同批处理。
- **G2 · `a330386`：plane fan-out 是否封住别网焊盘，由 routing-engine 的 `seal_check` RPC 判定。**
  - Python planner 把计划的 stub 和 via 交给它判定，不再自己复制 enclosure 规则。
  - `seal_check` 列入 provider adapter（§2.2）。

影响设计的其它变化：

- **`00f3163`：新增 footprint-intrinsic DRC 类。**
  - 定义：error 级发现里，如果引用的每个对象都属于同一个 footprint，就计入 `footprint_intrinsic_count`，不阻断。
  - pcb-review、发布后 DRC gate 和工作区 DRC 增量共用这条规则。规则本体在 `core/drc_normalization.py:65` `footprint_intrinsic_reference`，增量中的使用在 `pcb/pcb_drc_phase.py:142-147`。
  - 识别方式是对 KiCad 的英文描述做正则匹配（C1，见 §1.4）。
- **`51cd899`：带来两处新泄漏。**
  - negotiated plan 的 escape 请求在 tools 里写入 plan 身份（T19）。
  - power sizing 在 tools 里解析 stackup（T18）。
- **`243d935`：route quality 新增 connector underbody 块。**
  - 工具把异常吞成文本（T20）。
  - 新的 `"unchecked"` 状态（C2）。
- **`49ced95`、`05b746c`、`70228c8`：Rust 侧 pair 调谐与 neck 策略改进。**
  - `pair.rs` 从 1814 行增长到 1882 行，M13 的行号表已重新基线（§5.4）。

### 0.3 已定决定

以下决定都已确定，本文不再提问。它们也记录在 `~/.claude/CLAUDE.md` 的 Refactors 一节。

| 编号 | 决定 | 前提与补充 | 本文落点 |
|---|---|---|---|
| D1 | 被拒绝的 apply 一律回滚 | — | §3.5、§4 |
| D2 | 要求 DRC 时，验证不可用就拒绝 | — | §3.3 |
| D3 | 一个 MCP 进程只 gate 一个活动工作流，单 writer | 单 writer 必须有锁来执行（A2） | §2.3 |
| D5 | 差分对的独立回退必须由 profile 显式声明 | — | 不变 |
| D8 | Gerber 总是从当前板导出 | — | M11 |
| — | 保留 KiCad 8/9 输入支持，保留冻结尺子与 `bench.py` 历史分支 | — | §6 |
| Q1 | 公开工具一次切换：没有弃用期、没有双输出、没有别名字段 | 稳定契约的单位包括信封版本、kind/body 版本、输入参数和接受策略语义（A7 末条） | §5.5 |
| Q2 | 旧 artifact 一律拒绝、fail closed；坏掉的进行中工作区或工作流由 Claude 手工修复；不写读取旧状态的恢复入口或 reader | 覆盖复审一 A7 的恢复入口建议 | §5.5 |
| Q3 | 保留冻结尺子，本轮不升级 | operations 逐字节验收只用于可确定重放的固定输入和固定预算；工程正确性另由当前 KiCad 与 review 证明（复审一 C3） | §5.4 |
| Q4 | 删除 `apply_pcb_generation_patch` | benchmark 改走临时工作区，冻结输入保持不变（复审一 C4） | M5 |
| Q5 | special plan 本轮保持 exact，邻域重放是以后的独立工作 | 必须先补齐依赖闭包（复审一 A5 末段） | §3.6 |
| Q6 | 删除 apply 工具的 `expected_plan_sha256`，以及 build 上的 `expected_order_sha256` | `record_jlcpcb_order_decisions` 的 `expected_order_sha256` 保留，它是对决定文件的 compare-and-swap（`tools/jlcpcb_order_tools.py:866-890`）；前提是完整 digest、kind/body、绑定和事务消费检查都已落实（复审一 C6） | M7、M11 |
| Q7 | skill 脚本保留为薄 CLI，不新增 MCP 工具 | 公开的 app 入口自己执行授权，不依赖 MCP dispatch（复审一 C7） | §2.3、M10 |
| Q8 | 删除 pcb-review 自带的解析器和连通性分析 | 保留 KiCad 与独立的 routing-review，并补上几何契约（复审一 C8） | §3.7、M10 |
| Q9 | 生成包发布保留文件提交；git checkpoint 失败时绝不回滚文件，只标记 checkpoint-pending、只重试 checkpoint | 与 `skills/sch-generation/references/git-checkpoints.md:21-27` 一致；不新增工具，重试由下一次受治理推进和 `resume_generation_workflow` 两处触发 | §4.8 |
| A3 范围 | 保证异常回滚与进程崩溃恢复；断电耐久性不在范围内 | — | §4.2 |
| 实施方式 | 先在分支上做探针，只用来验证契约，绝不合并；然后开一条集成分支，每一步一次切换全部相关工具，整条分支一次合并 | — | §5.1 |

---

## 1. 现状调用链

### 1.1 一次调用怎么走

```
MCP stdio                      CLI                                skill 脚本
server.main (server.py:66)     tool_cli.run_call (:155)           skills/*/scripts/*.py
  │ activate(profile)            │ build 校验、load_workflow          │ 只经 kicad_auto_mcp.api 导入
  └───────────────┬──────────────┘                                    │
                  ▼                                                    │
  KiCadAutoMCP.call_tool (runtime/mcp_runtime.py:111)                  │
                  ▼                                                    │
  mcp_dispatch.call_tool_with_schema_errors (runtime/mcp_dispatch.py:44)
    ├ tool_visibility.rejection → 重读工作流状态 → ALLOWED_API_IDS[phase]
    ├ FastMCP Tool.run：pydantic 入参校验；任何异常都包成 ToolError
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
            pcb/pcb_routing_engine（每次调用新起进程，含 seal_check）、pcb/pcb_routing_review（长驻进程）、
            pcb/pcb_render（kicad-cli、pcbnew、inkscape）、pcb/jlcpcb_vendor（curl）、
            git（5 处）、PDF 工具（sch/global_library）
```

skill 脚本是第二个 transport。它们不经过 dispatch、可见性和响应投影，直接调用 `api.py` 导出的领域函数；
其中几个脚本自己承担了完整的业务编排（见 1.2 的 S 行）。

错误目前有四种形态：

- gate 拒绝：JSON 文本，`isError=true`；
- 入参错误：`invalid_tool_input` JSON 文本；
- 未捕获异常：纯文本，没有 code；
- 工具内捕获的错误：`isError=false`，带 `success:false` 和 `error_code`。

`error_code` 的字面值约有 69 个，另有约 55 个经异常类传入。恢复提示分散在六个字段里：

- `recovery_action`：12 处，全是句子；
- `next_action`：24 处，一部分是枚举，一部分是句子，还有一处是 dict；
- `suggested_correction`、`remedy`、`next_tool`、`hint`。

CLI 的退出码只有四个：`EXIT_OK=0`、`EXIT_TOOL_ERROR=1`、`EXIT_USAGE=2`、`EXIT_BUILD_REFUSED=3`（`tool_cli.py:55-58`）。

### 1.2 仍在跨层承担责任的位置（34 项）

类别说明：

- T：transport 做了领域或应用的事；
- R：响应层做了业务判断；
- D：领域层做了应用编排或持久化；
- S：skill 脚本做了应用编排；
- P：绕过了 provider 边界。

T18–T20 与 S4 是 `243d935` 上新增的。

| # | 位置 | 现在做了什么 | 应归属 | 处理步 |
|---|---|---|---|---|
| T1 | `tools/pcb_routing_plan_tools.py:181-353` `plan_pcb_negotiated_routes` | 约 170 行：gate、规则解析、pilot gate（自适应重试会递归调用工具自身，`:266`）、电源轨尺寸、走线顺序、拓扑、求解、记录 pilot | 应用服务 | M7 |
| T2 | `tools/pcb_route_execution_tools.py:77-141` `plan_pcb_multi_pad_route` | 十步编排：解析焊盘、读 graph、确认 via 已定、拒绝 plane 网、keepout、规则、电源轨、拓扑、求解、stamp | 应用服务 | M7 |
| T3 | `tools/pcb_capabilities.py:58-62,116-563` | 在工具模块里 import 组合根 `tool_registry`；448 行静态字面量；能力缓存写入 `~/.kicad-auto/cache` | 应用服务负责能力事实，transport 负责工具面那一段 | M9 |
| T4 | `tools/schematic_logical_reflow_tools.py:44-820` | 四个编译器，其中 `compile_chip_centric_logical_reflow_plan` 有 315 行；调用 kicad-cli netlist；三次把原理图复制到旁边的临时文件里试写 | 编译器归 sch 领域，plan/apply 归应用服务 | M8 |
| T5 | `tools/schematic_block_planner.py` | 581 行不动点编译算法，外加 write plan 的持久化、消费和 verified write | 同 T4 | M8 |
| T6 | `tools/schematic_write_verification.py:384-536` `_verified_write` | 原理图写入事务本身（临时候选、检查、`os.replace`）在 tools 层；`compact_milestone_checks`（`:138-180`）判定新增发现和 blocking 数 | 事务归 sch 持久化，编排归应用服务，判定归 sch 领域 | M6 |
| T7 | `tools/verification_tools.py:1171-1372` 等 | finalize 有 202 行：授权、证据闭包、持久化两个 receipt、15 项检查、带 git checkpoint 的阶段完成；connectivity prepare/commit 和 power flag close 也在这里 | 应用服务 | M10 |
| T8 | `tools/workflow_tools.py:785-1010` | semantic handoff 的 rebind 与发布编排 | 应用服务 | M10 |
| T9 | `tools/presentation_tools.py:209-391` | presentation 编译器；遍历工作流 receipt 并调用 netlist | 编译器归领域，其余归应用服务 | M8 |
| T10 | `tools/jlcpcb_order_tools.py:166-811` | 订单 plan、DFM、fit（写全局库）、Gerber 导出、staging 发布的完整流程 | 领域（DFM、间距、规格）加应用服务 | M11 |
| T11 | `tools/pcb_fabrication_tools.py:619-729` | 两文件受保护写入，带自己的回滚 | 应用服务加事务 | M5 |
| T12 | `tools/pcb_silkscreen.py:197-448` | 丝印清理算法 | pcb 领域 | M8 |
| T13 | `tools/read_tools.py:769`、`tools/pcb_read_tools.py:751` | 直接起 `git show` 子进程 | provider adapter | M3 |
| T14 | tools 之间互相 import 私有名 | `block_planner:50,55`、`workflow_tools:42`、`verification_tools:37-47`、`presentation_tools:40,44`、`schematic_label_tools:28,33`、`schematic_block_label_join_tools:37-45`、`pcb_power_sizing_tools:21` | 共享部分下沉到应用服务或领域 | M1–M10 |
| T15 | `runtime/generation_workflow.py`（1418 行）、`runtime/write_plans.py`、`runtime/generation_preflight.py` | 原理图生成状态机、plan 存储和预检都在 transport 层 | 应用服务 | M1、M8 |
| T16 | `runtime/server_core.py:51-166` `error_response` | 按消息文本分类错误：`"stale_snapshot" in msg`、批量项正则、焊盘正则、`ValueError`→schema；附两句固定的 `suggested_correction` | typed error | M2 |
| T17 | 其它按文本判定的位置 | `workflow_tools._semantic_failure`（`:163-185`）；`"no active schematic generation workflow" in str(exc)`（4 处）；`schematic_label_tools:183-198` 的字段猜测链；`schematic_authoring_tools:248` 的 `"[" in str(exc)`；`pcb_workspace_tools:156` 的 needs_user 判定；`verification_tools:1259` 的 TypeError 重试 | typed error | M2 |
| T18 | `tools/pcb_power_sizing_tools.py:21,139,154` | import 了 `pcb_fabrication_tools` 的私有 `_stackup_node`、`_read_stackup`，在 tools 里解析 stackup | stackup 读取归 pcb 领域，编排归应用服务 | M7 |
| T19 | `tools/pcb_routing_plan_tools.py:320-321` | 在工具里把 escape 请求写进 `plan["escape"]`，plan 身份由 app 之外决定 | plan 身份由 PlanStore 与 kind 注册决定 | M7 |
| T20 | `tools/pcb_routing_plan_tools.py:718-726` `evaluate_pcb_route_quality` | 把 footprint wrap 和 connector underbody 两个块的任何异常吞成 `{"success": False, "error": str(exc)}`，外层仍然成功 | 异常走 typed error，信息性块走 advisory 检查 | M2、M4 |
| R1 | `pcb/response_profiles.py:293-315` `_discount_stale_zone_violations` | 在 intermediate 阶段把引用 zone 的 clearance 归为 deferred，并**改写 `gate.drc_clean`** | DRC 判定属于 pcb 领域 | M4 |
| R2 | `pcb/response_profiles.py:200-281`、`:934-952` | `_placement_receipt` 推导 `legalized/blocked`、`pass/fail`；`with_apply_receipt` 推导 `applied`，并把 `status` 改写为 `dry_run_preview` | ApplyOutcome | M5 |
| R3 | `pcb/response_profiles.py:724-736` `_plan_applicable` | 在响应层判定 plan 能否应用，并去掉 sha256；与 apply 侧的判定重复，而且用的 op 名 `add_arc` 根本不存在（正确的是 `add_arc_track`） | PlanEnvelope | M7 |
| R4 | `pcb/response_profiles.py:1033-1058`、`pcb/pcb_route_responses.py:128-166,285-307` | 回流路径的 `continuous/reference_missing` 判定；失败提示 `hint`；evaluator 的 `pass/blocked/review` | 领域判定、验证报告或恢复动作 | M4、M12 |
| R5 | `pcb/response_profiles.py:39` `persist_json_artifact` | 持久化函数放在响应模块里，`pcb_workspace_tx`、`pcb_plan_apply`、`pcb_special_routing` 等领域模块反向依赖它；`server_core.persist_read_artifact` 是第二个持久化器 | 工作区存储 | M12 |
| D1 | `pcb/pcb_plan_apply.py` | 规划（`plan_with_reroute`、`plan_stitching`、`plan_fanout`）、plan 持久化、apply 编排和接受策略都在同一模块 | 规划求解留在领域，其余归应用服务 | M5、M7 |
| D2 | `pcb/pcb_workspace_tx.py:655-690` `apply_gated_patch` | 事务机制与接受策略（由哪个检查 gate、怎么拒绝、返回什么 status）写在一起；receipt 的 `risk_level` 等内容也在这里决定；`workspace.json` 在 `:637` 写入，而连通性 gate 在 `:683` 才运行 | 机制留在事务模块，策略归应用服务；执行顺序按 §4.1 | M5 |
| D3 | `pcb/pcb_lifecycle.py:261-337` 发布 | 不在事务里；gate 失败时也返回 `success:true`；bundle 里的 `candidate_summary`、`budget_result` 是写死的常量（`:317-320`） | 应用服务加导出协议 | M10 |
| D4 | `tools/pcb_workspace_tools.py:66` `apply_pcb_generation_patch` | 对任意板调用 `apply_pcb_operations`，不经工作区事务，也能绕开 manifest 直接写工作区候选板 | 删除（Q4） | M5 |
| S1 | `skills/pcb-review/scripts/review_runner.py:304-686` | 自带一个 S-expression 解析器（`pcb_graph.py`）和一套连通性分析（`pcb_connectivity.py`）；绕过 `core.cli.run_pcb_drc`，直接跑 kicad-cli（`:370-374`）；自行推导结论；`review_bundle.design_rules_fingerprint`（`:95`）重写了 `pcb_design_rules` 里的同名函数 | 应用服务 | M10 |
| S2 | `skills/sch-review/scripts/review_runner.py:1637` | 起一个 `python -m kicad_auto_mcp.server` 子进程，通过 MCP 调用 `collect_schematic_review_evidence`；`review_bundle.compile_report` 有 438 行 | 应用服务 | M10 |
| S3 | `skills/sch-generation/scripts/bundle.py:173-238,1249-1282` | `validate_publish_phase` 直接读工作流状态文件，把授权重写了一遍；publish 的六步不成组原子，也不做 MCP 阶段完成时会做的 git checkpoint | 应用服务 | M10 |
| S4 | `skills/pcb-review/scripts/review_bundle.py:169` `split_drc_violations` | 重新实现了 `pcb/pcb_drc_phase.py:49` `drc_severity_summary` 已有的 error / footprint_intrinsic / warning 拆分 | DRC 判定只在 pcb 领域 | M10 |
| P1 | provider 旁路 | git：`project_init`、两个 read 工具、`core/build_identity`、`report_builder`；kicad-cli：`pcb_render:126`、pcb-review runner、`provider_preflight`；curl：`jlcpcb_vendor`、`source_store` | provider adapter | M3 |

### 1.3 同一概念的多种写法

- **`success` 有三种含义。** 执行完成（DRC、ERC、静态检查、roundtrip、placement）、判定通过（milestone、finalize、adjudicate）、写入落地（所有 mutator）。publish bundle 在 gate 失败时也返回 `success:true`。
- **apply 状态散落在多个字段里。** `applied`、`changed`、`candidate_modified`、`written`、`rolled_back`（PCB 是真的恢复，原理图只是名义上的）、`dry_run`、`preview_status`、`projected_counts`。status 字面值有 `routed`、`partially_routed`、`not_applied`、`no_change`、`nothing_to_change`、`no_overlaps`、`dry_run_preview`、`drc_rejected`、`connectivity_rejected`、`needs_user`、`blocked` 等。
- **"没跑"有十几种写法。** `not_evaluated`、`skipped:true`、`status:"skipped"`、`deferred`、`not_applicable`、`not_checked`、`unverified`、`unverified_clean`、`no_drc_evidence`、`unknown`、`unchecked`、`baseline_source:"none"`、裸 `None`、`analysis_available:false` 等。ERC 关掉时返回 `{success:true, skipped:true}`；roundtrip 的 `gate_passed` 在 ERC 没跑时也可以为 true。
- **DRC 阻断数的读取带回退链。** `drc_delta_blocks`（`pcb/pcb_drc_phase.py:190-198`）依次回退到 `newly_introduced_identity_count`、`newly_introduced_count`。
- **plan 的写法不统一。**
  - 四种 id：`artifact:…/<kind>-<20hex>.json`、`plan-<uuid4>`、裸 64 位 hex、没有 id。
  - 五种板 hash 字段名，三种调用方 hash 参数。
  - 没有任何 plan 记录引擎版本：引擎 ping 返回的 `protocol_version` 被丢弃了。
  - 只有原理图 write plan 会被标记为已消费。
- **仍以精确板 hash 重放的 plan。** special、stitching、plane fan-out、pad distance、layout、power distribution，以及原理图 write plan。前四种没有 `clearance_reach_mm`；stitching 还依赖 zone fill，而邻域摘要有意不包含 fill。

### 1.4 文本契约与文档不一致

把英文消息文本当契约的位置：

- **C1 · footprint 归属靠正则识别。** `core/drc_normalization.py:61-62` 的 `_OWNED_ITEM` 和 `_FOOTPRINT_ITEM` 用正则读 KiCad 英文 DRC 描述，来判断 footprint-intrinsic 类；同文件的 `footprint_intrinsic_pad_gap`（`:91`）用 `_PAD_DESC` 和 `_CLEARANCE_VALUES` 正则（`:87-88`），从描述里抠焊盘名和间隙数值。KiCad 的措辞或语言一变，分类就会悄悄失效。处理见 §3.3 与 M4。
- **C2 · 新的"未检查"写法。** `pcb/pcb_connector_underbody.py:93` 在没有绑定 component roles 时返回 `status:"unchecked"`，这是又一种"没跑"的写法。处理见 §3.3 与 M4。
- 1.2 表 T16、T17 列出的错误文本分类。

文档与代码不一致的地方：

- `skills/pcb-generation/references/tool-semantics.md:112` 仍然写"每次 apply 都让其它所有 plan 失效"，与 `6bfb730` 的邻域重放不符。
- `docs/contracts/pcb-generation/adapter-contract.zh-CN.md` 的"Mutation transaction"一节写失败时"candidate 标记为 rejected，保留失败阶段"，与 D1 冲突。
- `core/models.py:668-706` 的 `WriteResult` 还留着一个被注释为"historical compatibility spelling"的 `error` 字段。
- `refine_pcb_workspace_pad_distance`（`pcb/pcb_plan_apply.py:440`）既不检查 plan 的 `success`，也不检查设计规则。
- `apply_pcb_power_distribution_rules` 的错误只有 `error`，没有 `error_code`。
- special apply 不检查板约束；目前靠精确板 hash 兜底，本轮仍保持 exact。

---

## 2. 目标边界

### 2.1 分层

```
transport   tools/、runtime/、server.py、tool_cli.py、tool_registry.py、api.py
              参数适配、构造请求、TypedError → wire、固定投影
    │ 只调用
    ▼
app         新子包 kicad_auto_mcp/app/
              一次完整业务操作：取锁 → 授权 → 复核 → 调领域 → 暂存执行与验证 → 判定 → 提交 → 结果
    │
    ▼
domain      sch/、pcb/
              模型、解析、规则、求解请求、plan body、检查证据与判定、freshness 依赖计算
    │
    ├──▶ 持久化：通用文件集事务与单 writer 锁（core/）、PCB 工作区提交协议（pcb/pcb_workspace_tx.py）、
    │            原理图写入提交（sch/）、工作区 artifact 存储、全局库记录、派生缓存、导出协议
    └──▶ provider adapter：kicad-cli、pcbnew、routing-engine（含 seal_check）、routing-review、渲染、
                 vendor、git、PDF、HTTP
```

Python 包的导入层次从 `core → sch → pcb → runtime → tools` 改为 `core → sch → pcb → app → runtime → tools`。
`app` 在 `pcb` 之上、`runtime` 之下：应用服务可以使用全部领域代码，transport 可以调用应用服务；反方向都不允许。

持久化与 provider adapter 不另设子包，它们留在依赖它们的最低一层（`core` 或所属领域）。
这两条边界靠白名单测试守住，即规定谁可以写文件、谁可以起子进程，而不是靠搬目录。

### 2.2 各层拥有的模块和禁止做的事

**Transport**

- **拥有：**
  - 入口：`server.py`、`tool_cli.py`、`tool_registry.py`、`api.py`。
  - runtime：`runtime/mcp_runtime.py`、`mcp_dispatch.py`、`tool_visibility.py`、`toolsets.py`、`mcp_responses.py`、`response_rounding.py`，以及 `server_core.py`（只剩路径解析与错误信封）。
  - 新增 `runtime/projection.py`：接收从 `pcb/response_profiles.py`、`pcb/pcb_route_responses.py`、`server_core.write_response` 拆出的纯投影。
  - `tools/*.py`。
- **职责：**
  - 校验入参 schema，构造 typed 请求和 `RequestContext`，调用一个应用服务。
  - 把 `ApplyOutcome`、`PlanEnvelope` 摘要、`ValidationReport`、`TypedError` 做固定投影：别名、裁剪、artifact-backed、取整，以及 §3.2 表中固定的 `success`、`isError` 与退出码映射。
- **`api.py`：** 仍然只做 re-export，不含任何逻辑（复审一 B1）。context 的构造写在 `app/context.py` 的工厂函数里，由 `api.py` 导出；skill 通过公开的服务函数调用 app，这些服务函数自己取锁、自己授权。
- **禁止：**
  - 调用有副作用的领域函数，写文件，起子进程；
  - 按消息文本分类错误；
  - 在投影里重新计算接受性，即改写 `status`、blocking 数、`complete`、可应用性或 release 判定；
  - 生成恢复建议（恢复动作由 app 生成，transport 只做名字和参数的表示映射）；
  - 一个工具调用另一个工具；tools 之间 import 私有名。

**Application service（`app/`）**

按稳定职责分为中等粒度的模块，不设总入口，也不按单个工具拆小文件（复审一 B2）：

| 模块 | 拥有的操作 | 主要来源 |
|---|---|---|
| `app/context.py` | `RequestContext` 工厂；单 writer 锁的获取与 owner 复用（§2.3）；绑定 `core/operation_control` 的取消与进度 | 新增 |
| `app/plan_store.py` | `PlanEnvelope` 的写入、加载和校验；plan kind 注册表（§3.6） | `pcb_plan_apply.PLAN_BINDINGS`、`persist_plan`、`pcb_route_plans.load_workspace_plan`、`runtime/write_plans.py`，以及 layout 与 power 的私有存储 |
| `app/pcb_apply.py` | 所有 PCB apply 共用的执行骨架（§4.1）、验证策略与接受策略 | `pcb_workspace_tx.apply_gated_patch`、`rejected_apply` |
| `app/pcb_routing.py` | signal、multilayer、net、negotiated、global、special 的 plan 与 apply | T1、T2、T19、`pcb_plan_apply` 的 apply 部分、`route_workspace_negotiated`、`route_workspace_special` |
| `app/pcb_placement.py` | layout、displacement、repair loop、pad distance | `pcb_workspace_layout` 的编排部分、`tools/pcb_placement_tools`、`tools/pcb_displacement_tools` |
| `app/pcb_board_edits.py` | zone、outline、via、stitching、fan-out、原始 patch、power 规则、制造 profile | `pcb_workspace_operations`、`pcb_patch_macros` 的 apply、T11、T18 |
| `app/pcb_workspace.py` | 创建、恢复、checkpoint、发布、发布到活动板 | `pcb_generation`、`pcb_lifecycle` 的编排部分、D3 |
| `app/pcb_capabilities.py` | 能力清单中的领域事实 | T3 |
| `app/sch_workflow.py` | 生成状态机、阶段授权、checkpoint-pending 状态 | T15 |
| `app/sch_verification.py` | connectivity gate、power flag、证据闭包、finalize | T7 |
| `app/sch_publication.py` | handoff 的发布与 rebind、生成包发布、阶段 git checkpoint | T8、S3、`server_core` 中带 checkpoint 的阶段完成 |
| `app/sch_edits.py` | 原理图 verified write、write plan 重放、presentation / reflow / 局部走线事务 | T4–T6、T9 的编排部分 |
| `app/reviews.py` | sch-review、pcb-review 的运行、bundle 编译与发布 | S1、S2、S4 |
| `app/order.py` | JLCPCB 的 plan、fit、build、发布 | T10 的编排部分 |

- **职责：**
  - 拥有一次业务操作的完整流程，以及它的验证策略和接受策略；
  - 每个受治理的 mutation 自己调用授权入口；
  - 按 §4 的顺序执行；
  - 返回 typed 结果；
  - 根据项目状态生成恢复动作。
- **禁止：**
  - import `runtime`、`tools` 或 FastMCP；
  - 返回 wire dict，或按 response_profile 分支；
  - 绕过事务写工作区；起子进程；
  - 实现几何或求解算法；
  - 把异常吞成成功。

**Domain（`sch/`、`pcb/`）**

- **拥有：**
  - 模型、解析与序列化、规则解析；
  - 构造求解请求、解释求解结果；
  - 构造 plan body；
  - 检查证据与判定：给定证据，得出 verified / rejected 或带原因的 unavailable；
  - freshness 依赖计算，例如 `clearance_reach_mm` 和邻域摘要。
- **新增模块**，接收从 tools 移来的编译器和算法：`sch/logical_reflow.py`、`sch/block_attached_planner.py`、`pcb/pcb_silkscreen.py`、`pcb/pcb_order.py`、`pcb/pcb_stackup.py`（T18）。
- **禁止：**
  - import `app`；
  - 知道 MCP、response_profile 或 compact；
  - 读工作流阶段；
  - 写工作区（持久化模块本身除外）；
  - 在原理图旁边建临时文件，试写一律放进事务分配的暂存空间；
  - 决定检查是否阻断（检查是 required 还是 advisory 由 app 的策略决定，§3.3）。

**持久化**

持久化写入分四类，每一类只走一条路（复审一 A6）：

| 类别 | 例子 | 唯一写入方式 |
|---|---|---|
| 项目与工作区的可变状态 | 候选板、规则 sidecar、graph、receipt、`workspace.json`、原理图文件、工作流状态 | 事务（§4） |
| 权威证据与全局事实 | 全局库的不可变来源 blob、元器件事实、binding 退役记录、人工贴片修正、元器件偏好（`docs/global-library.zh-CN.md:8`、`:41`、`:69`、`:102`） | 不可变记录，或受控的追加与退役，并附可恢复的索引更新 |
| 派生缓存 | 厂商查询缓存、`.kicad-auto/drc-state`、plan 邻域快照、库索引、能力清单缓存、`component_semantic_profile` | 内容寻址的幂等写入，可删除后重建 |
| 导出物 | 订单包、生成包、评审包 | staging 目录加显式的发布协议（§4.7） |

- **拥有：**
  - `core/transaction.py`（新增）：从 `pcb_workspace_tx.WorkspaceTransaction` 抽出通用的文件集捕获、journal、恢复和 ContextVar 重入；
  - `core/writer_lock.py`（新增）：跨进程排他锁；
  - `pcb/pcb_workspace_tx.py`：PCB 工作区的提交协议与 DRC 参考缓存；
  - `sch/sch_write_tx.py`（新增）：接收 `_verified_write` 的暂存与提交；
  - 工作区 artifact 存储：`persist_json_artifact` 与 `persist_read_artifact` 合并后放进 `pcb/pcb_artifacts.py`，与已有的读取侧放在一起；
  - `sch/global_library.py`：记录写入部分。
- **禁止：**
  - 做接受判定，或决定 status 字符串；
  - 事务模块只提供机制："在暂存空间执行，按调用方的判定提交或丢弃，崩溃后恢复"。

**Provider adapter**

- **拥有：**
  - `core/`：`cli.py`（kicad-cli）、`kicad_install.py`、`pcbnew_zone_fill.py`，以及 `drc_custom_rules.py` 的探针部分；
  - `pcb/`：`pcb_routing_engine.py` 的进程与协议部分（含 `seal_check`）、`pcb_routing_review.py`、`pcb_render.py`、`jlcpcb_vendor.py`；
  - 新增：`core/git.py`（合并 5 处 git 调用）、`core/pdf_tools.py`（从 `sch/global_library.py:389-455` 移出）、`core/http_fetch.py`（合并两处 curl）。
- **约定：**
  - 成功时返回 typed 结果。
  - 进程不可用、超时、崩溃或缺报告时，一律抛 `ProviderUnavailable(provider, reason)`；provider 拒绝请求时，抛带稳定 code 的 `ProviderRejected`。
  - 不把缺失的报告当作空报告；长任务要尊重取消。
  - provider 的输出只写到事务或导出过程分配的暂存空间，"写到调用方给的路径"不能成为直接改活动项目的例外。
  - routing-engine 与 routing-review 的 RPC 错误增加稳定的 `data.error_code`，例如 `invalid_grid`、`invalid_budget`、`unknown_pad`、`ambiguous_pad`。Python 侧据此映射，并删除 `error_response` 里的焊盘正则兜底。
  - 引擎的 ping 增加 build/revision，作为 plan 的出处（§3.6）。
- **禁止：**
  - 业务判定，例如 DRC 是否 clean 由领域根据报告判断，不由 adapter 判断；
  - 写工作区。

### 2.3 单 writer 与授权（D3、复审一 A2）

- **锁。**
  - 同一项目的每个写操作都要取得跨进程排他锁 `core/writer_lock.py`，锁文件在 `<project>/.kicad-auto/writer.lock`；macOS/Linux 用 `fcntl.flock`，Windows 用 `msvcrt.locking`。
  - 嵌套事务通过 ContextVar 复用同一个 owner。
  - 第二个 writer 立即失败，返回 `writer_busy`，details 带当前 owner 的 operation_id。
  - 本轮不做多 writer、租约或分布式协调。
- **授权在应用服务入口闭合。**
  - 每个受治理的 app mutation 自己调用 `app/sch_workflow.authorize(ctx, operation)`；tools/list 只用于发现，dispatch gate 只是提前报错。
  - CLI 与 skill 走同一个入口，不依赖某个 MCP 进程里碰巧已有的活动工作流。
  - 删除 `_require_phase_if_managed` 和 `bundle.py:validate_publish_phase`。
- **身份绑定。** `RequestContext` 绑定项目、工作区和工作流的身份，phase token 或状态 revision，operation_id，以及目标文件范围。服务要校验请求的目标确实属于绑定的对象，跨项目的目标返回 `target_outside_project`。
- **锁内复核。**
  - plan 的 freshness、授权和输入闭包都在锁内复核。
  - 长验证结束、提交之前，再复核一次受保护的输入：活动板 hash、规则 sidecar、KiCad lock 文件、输入闭包。
  - 应用锁挡不住 KiCad 或编辑器写文件，所以现有的 KiCad lock 检查和 hash 前置条件都保留。
- **取消。** 取消是独立的控制信号，沿用 `4a6d70a` 的单调标记，取消请求不等待写锁；worker 在安全点读到标记后，进入 §4.4 规定的回滚路径。
- **崩溃恢复。** 取得锁时先检查有没有未完成的事务（§4.3）；恢复完成之前，拒绝新的 mutation。

### 2.4 用测试守住边界

- **`tests/test_import_graph.py`。**
  - `LAYERS` 加入 `app`。
  - 新增规则：`tools/` 只能 import `app`、`runtime`、`core`，以及一个固定的输入契约模块白名单，即 `pcb/pcb_tool_params.py`、`pcb/pcb_tool_contracts.py`、`core/models.py` 这类类型模块。
- **新增 `tests/test_side_effect_boundaries.py`。**
  - `subprocess` 只能出现在 provider adapter 白名单里；`write_*_atomic`、`Path.write_*`、`open(..., "w")`、`os.replace` 只能出现在持久化白名单里。
  - 白名单固定，并随迁移逐步缩小；`tools/` 与 `runtime/` 的白名单最终为空。
- **这只是回归护栏，不是完整证明（复审一 B5）。** 静态扫描会漏掉复制、其它封装和间接副作用，所以关键路径另用 §5.3 列出的少量事务集成测试来证明，不建通用的静态分析器。
- `AGENTS.md` 与 `AGENTS.zh-CN.md` 的分层段落同步改写。

---

## 3. 共享类型

原则：只统一信封，包括身份、依赖、版本、状态、验证、错误。

各类 plan 的接受条件、失效粒度和求解算法保持各自的实现，信封只负责把它们**声明**出来。

### 3.1 位置

| 文件 | 内容 |
|---|---|
| `core/errors.py` | `KicadAutoError`、错误码注册表 |
| `core/outcome.py` | `SubjectRef`、`Effects`、`ArtifactRef`、`CheckEvidence`、`ValidationReport`、`ApplyOutcome`、`PlanEnvelope` |
| `app/policies.py` | `ValidationPolicy`、`AcceptancePolicy`；它们是 app 的策略，不是 core 类型 |

全部用 pydantic 模型（`extra="forbid"`），持久化和 wire 都由它序列化。

### 3.2 TypedError（复审一 B3、B4）

```python
class KicadAutoError(Exception):
    code: str                      # 注册表中的稳定 code
    message: str                   # 给人读的说明，不参与任何判定
    reason: dict[str, Any]         # 结构化原因：item_index、field_path、expected/current、owner 等
```

- **core 只放稳定 code 和结构化原因。**
  - `core/errors.py` 的 `ERROR_CODES` 是一张封闭注册表，code → 类别，类别分为 input、stale、conflict、gate、provider、internal。
  - 注册表不带默认的 MCP 工具调用。
  - 现有带 `.error_code` 或 `.code` 的异常类约 25 个，改为 `KicadAutoError` 的子类。
  - `WorkflowGateError` 的约 70 处自由文本 raise，按失败类别给出 code。
  - 批量项错误在知道下标的地方直接抛 `invalid_batch_item`。
- **恢复动作由 app 生成。**
  - app 根据项目状态、可见工具和绑定参数，生成 `RecoveryAction{kind, operation, arguments}`，其中 `kind ∈ call_tool | replan | refresh_inputs | fix_input | ask_user | retry`。
  - transport 只把 `operation` 映射成工具名和参数名。
  - 删除 `next_action`、`suggested_correction`、`remedy`、`next_tool`、`hint`、`failure_type`、`WriteResult.error`，以及 T16、T17 的全部文本分类。
- **wire 映射现在就定下来，不留到各工具实施时再选：**

| 结果 | wire | MCP `isError` | CLI 退出码 |
|---|---|---|---|
| 非 mutation 工具的正常结果；apply 的 `previewed`、`committed`、`no_change` | `{success: true, …}` | false | 0 |
| typed error，包括 gate、stale、conflict、provider；apply 的 `rejected`、`not_applicable` | `{success: false, error_code, message, recovery_action, reason, …outcome 摘要}` | true | 1 |
| 入参 schema 错误 | 同上，`error_code="invalid_tool_input"` | true | 1 |
| 未注册的异常 | 同上，`error_code="internal_error"`，reason 带异常类型名 | true | 1 |
| CLI 用法错误、build 不符 | 现状不变 | — | 2、3 |

错误信封以 `structuredContent` 返回，同时置 `isError=true`。mcp 库对输出 schema 的校验是否接受这种组合，由探针 M0 验证（§5.2）。

### 3.3 验证：证据、策略与报告（复审一 A1）

领域只提供证据和判定，app 的策略决定哪些检查必需。汇总从策略出发，而不是从已返回的检查反推。

```python
EvidenceStatus = Literal["verified", "rejected", "unavailable"]

class CheckEvidence(BaseModel):            # 领域产出
    check: str                             # 稳定检查名：drc、connectivity、drc_cross_check、erc、netlist、
                                           # roundtrip、topology、static_checks、presentation_lint、placement、
                                           # component_roles、connector_underbody、review_gate …
    status: EvidenceStatus
    reason_code: str | None                # unavailable 时必填，见下表
    subject: SubjectRef                    # 被检查的快照（具名指纹，§3.4）
    rules_fingerprint: str | None          # 判定所依据的规则或策略指纹
    scope: dict[str, Any]                  # 作用范围：全板、某些 net、某个 footprint、某个阶段
    provider: str | None                   # "kicad-cli drc"、"routing-review"、"python" …
    counts: dict[str, int]                 # 按发现类别计数，见 DRC 发现类别
    evidence: ArtifactRef | None           # 完整报告

class ValidationPolicy:                    # app 声明，按操作
    required: list[CheckRequirement]       # {check, scope, phase}
    advisory: list[CheckRequirement]

class ValidationReport(BaseModel):         # app 汇总
    policy_id: str
    entries: dict[str, ReportEntry]        # 每个 required / advisory 检查一项：
                                           # {requirement: required|advisory, status, reason_code, evidence}
```

**汇总规则**（只遍历 `policy.required`）：

1. 任一必需检查明确 `rejected`，结果为 **rejected**。
2. 否则，任一必需检查没有有效证据，结果为 **unavailable**。"没有有效证据"包括：证据缺失、未执行、`unavailable`、证据的 subject 或 rules 指纹与当前快照不符、scope 不覆盖策略要求。
3. 否则，必需检查全部 `verified`，结果为 **verified**。
4. 没有必需检查，结果为 **not_requested**。只有策略明确不要求验证时，这个结果才允许提交。

**规则补充：**

- **D2。** 要求验证的 apply 汇总为 unavailable 时，ApplyOutcome 为 rejected，`error_code="validation_unavailable"`，并回滚（D1）。
- **advisory 检查。** advisory 不可用时不冒充 verified，也不改变接受结果。
- **检查名以外的状态。** `not_requested` 只在报告条目上出现，表示策略没有要求它、调用方也没有请求它。领域证据没有 `gating` 字段，检查方不能自行降低要求。
- **语义评审的未决项。** 要么计入阻断发现，要么在策略里明确为 advisory，不能默认为通过。

**reason_code（稳定集合）：**

| reason_code | 含义 |
|---|---|
| `provider_missing` | provider 未安装 |
| `provider_failed` | provider 崩溃、超时或缺报告 |
| `not_run` | 没有运行 |
| `input_missing` | 判定所需的输入缺失，例如没有 component roles |
| `evidence_stale` | 证据对应的快照或规则已变 |
| `scope_mismatch` | 证据的作用范围不覆盖策略要求 |
| `not_applicable` | 检查对该对象不适用 |

四态状态不再为每种原因增加顶层状态。

**DRC 发现类别**由 `pcb/pcb_drc_phase.py` 定义，是 DRC 判定的一部分，响应层不再改写（R1）：

| 类别 | 判定 | 阻断 |
|---|---|---|
| `blocking_introduced` | 本次 apply 引入的 error 级发现，或本次写入的 net 上 unconnected 增加 | 是 |
| `pre_existing` | 参考 DRC 中已有的发现；参考取不到时为空，所有发现都算引入（F02） | 否 |
| `warning` | warning 级 | 否 |
| `footprint_intrinsic` | error 级、且引用的每个对象都属于同一个 footprint（`00f3163`）；按 footprint 与类型逐条报告 | 否，但计数并在 review 中列为 residual risk |
| `deferred_zone` | intermediate 阶段中引用过期 zone fill 的 clearance 与 unconnected；refill 后的 final 阶段为零 | 否（final 阶段不存在这一类） |

**相关条目：**

- **C1。** footprint 归属改为按 uuid 判定，不再读英文文本。KiCad DRC JSON 给每个被引用对象提供 uuid；板 graph 为每个 footprint 自有对象（焊盘、footprint 图形、courtyard、footprint 内 zone 与文本）建立 uuid → footprint 的索引，按索引判断归属。找不到 uuid 的对象不算 intrinsic，即 fail closed 到阻断一侧。`footprint_intrinsic_pad_gap` 的间隙改由精确焊盘轮廓计算，不再从描述里抠数值。
- **C2。** `connector_underbody` 是 route quality 的 advisory 检查。没有绑定 component roles 时，返回 `unavailable` 加 `reason_code="input_missing"`，删除 `"unchecked"`。
- **T20。** route quality 的 footprint wrap 与 connector underbody 两个信息性块，异常时产出 advisory 的 `unavailable` 加 `provider_failed`，typed error 的 code 放进 reason；不再把异常吞成 `{"success": False, "error": …}` 文本。
- **adjudicate 拆分。** `adjudicate_pcb_connectivity` 的四态 `pass/blocked/unverified/unverified_clean`，拆成 `connectivity`（routing-review 的精确判定）与 `drc_cross_check`（KiCad 是否佐证）两个检查。
- **关掉的检查。** 关掉的检查在报告中是 `not_requested`，不再是 `{success:true, skipped:true}`。

### 3.4 SubjectRef 与 Effects（复审一 A4）

一次操作写的不只是板。规则 sidecar、工作流状态、artifact、活动板和导出包都可能被写，而且存在"板完全不变、只改了 `.kicad_pro` / `.kicad_dru`"的成功提交（`skills/pcb-generation/references/tool-semantics.md:187`、`:203`）。

```python
class SubjectRef(BaseModel):
    kind: Literal["pcb_workspace", "pcb_board", "schematic", "project", "order_package", "bundle"]
    identity: dict[str, str]       # 例如 {workspace_id, candidate_path} 或 {schematic_path}
    state: dict[str, str]          # 具名指纹：board、project_rules、board_constraints、workflow_state、
                                   # schematic_snapshot、topology、semantic_projection …；各自保留，不合成总 hash

class Effects(BaseModel):
    written: list[WrittenState]    # {name: board|project_rules|workflow_state|artifact|active_board|export,
                                   #  before, after}；预览时 after 为投影值
    operations: dict[str, int]     # 按 op 计数
    affected: list[dict[str, Any]] # 受影响的 net 与对象（别名）
```

**规则：**

- `no_change` 按该操作拥有的状态集合判断，不能只比较板 hash。规则写入操作的状态集合是 `project_rules`。
- 检查证据绑定被检查快照的具名指纹、规则或策略指纹以及作用范围：
  - 一个 net 的连通性通过，不能充当全板通过；
  - 板 hash 相同但规则已变，也不能复用旧的验证结果。

### 3.5 ApplyOutcome（复审一 A4、B7）

起点是 `4a6d70a` 统一后的 apply 字段：`applied`、`rolled_back`、`status`（`routed`、`drc_rejected`、`connectivity_rejected`、`not_applied`、`no_change`、`dry_run_preview`、`partially_routed`）、`complete`、`completion_gate`、`gate.*`、`drc_delta`、`error_code`。

定稿如下：

```python
ApplyStatus = Literal["previewed", "committed", "rejected", "not_applicable", "no_change"]

class ApplyOutcome(BaseModel):
    schema_version: Literal["apply_outcome.v1"]
    operation: str                 # 操作 id
    operation_id: str              # 本次执行的身份，可用来查回 receipt
    subject: SubjectRef            # 操作前状态
    after: SubjectRef | None       # 仅 committed 时存在
    plan: PlanRef | None           # {plan_id, digest}
    status: ApplyStatus
    complete: bool
    validation: ValidationReport
    release: ReleaseVerdict | None # 只有发布类操作才有，见下文
    rejection: Rejection | None    # {check, error_code, reason}
    effects: Effects
    remaining: list[dict[str, Any]]# complete=false 时的未完成项，例如 unrouted_connections
    receipt: ArtifactRef | None    # 仅 committed 时存在
    failure_evidence: ArtifactRef | None  # rejected 时的诊断证据，见下文
    detail: dict[str, Any]         # 各操作自有的结果：距离报告、差分质量、placement 指标 …
```

**不变量**（由模型校验）：

| status | 约束 |
|---|---|
| `previewed` | `effects` 是投影值；`validation` 只含能在投影上做的检查；`complete` 表示"预计完成"，不能读成持久化目标已达成；`after`、`receipt` 为空 |
| `committed` | 对象已改变；`after` 与 `receipt` 存在；`complete=false` 只在策略允许 partial 时成立（目前只有以 `partial_ok` 求解的 negotiated plan），此时 `remaining` 非空 |
| `no_change` | 状态集合未变；`complete` 必须有现有证据支撑（例如连通性 verified），否则为 false 并列出 `remaining` |
| `rejected` / `not_applicable` | `rejection` 存在；`after`、`receipt` 为空；对象未改变（D1）。回滚失败不归入此状态，见 §4.4 |

**发布类操作带 `release`。**

```python
class ReleaseVerdict(BaseModel):
    verdict: Literal["allowed", "blocked"]
    gate: str                      # 依据的检查组
    bound_to: SubjectRef           # 判定绑定的快照
    reasons: list[dict[str, Any]]  # 阻断原因
```

被阻止发布的诊断包可以写出成功（`committed`），但 `release.verdict="blocked"` 必须出现在结果顶层，并在 compact 投影中保留，不能藏在 detail 深处。导出诊断包时 review 可以是 advisory；发布到活动板或制造时，同一个 review 必须是 release gate 的必需检查。

**失败证据独立于接受状态保存（B7）。** rejected 时，判定所依据的报告写入 `operations/<operation_id>/`。该目录在 `_TRANSACTION_EXEMPT`（`pcb/pcb_workspace_tx.py:56`）里，不随回滚丢失。证据绑定失败候选的 hash 与 operation_id。compact 投影保留 `status`、`complete`、`release`、关键身份和证据引用。

**策略表**（由应用服务按操作声明，不写进信封；复审一 A4、复审二）：

| 操作族 | 必需检查 | advisory | 允许 partial | release |
|---|---|---|---|---|
| signal / multilayer / net / repair / special | drc（增量，阻断类别见 §3.3；footprint_intrinsic 与 deferred_zone 不阻断）、connectivity（plan 的目标焊盘组） | — | 否 | — |
| negotiated | 同上 | — | 以 `partial_ok` 求解时允许 | — |
| stitching / plane fan-out | drc（增量，同上） | — | 否 | — |
| placement、pad distance、原始 patch、zone / outline / via 编辑、制造 profile、power 规则 | 无 | drc（增量） | — | — |
| 原理图写入 | 按 fast / milestone 等级：netlist、topology（preserve_topology 时）、erc 与静态检查的新增项 | presentation_lint | — | — |
| workspace checkpoint | 无（只快照当前候选） | review vector | — | — |
| 生成包（bundle）发布 | 候选与 review 的对象绑定一致 | review_gate | — | review_gate 作为 release 依据；blocked 时仍写出包 |
| 发布到活动板 | review_gate、发布后 drc（footprint_intrinsic 不阻断） | — | — | 必须 allowed，否则 rejected 并恢复活动板 |
| 订单包 build | 板快照与 plan 一致、订单 blocker 为空 | DFM 与实体间距 advisory | — | 写入订单包并给出 allowed / blocked |

**wire 字段的增删：**

- 删除：`applied`、`changed`、`dry_run`（输出侧）、`rolled_back`、`candidate_modified`、`written`、`preview_status`、`projected_counts`、`plan_status`、嵌套的 `apply`、内联的完整 `plan`、`gate.*`、顶层 `drc_delta`。
- 不变：输入参数 `dry_run`。

### 3.6 PlanEnvelope（复审一 A5，复审二）

```python
class PlanEnvelope(BaseModel):
    schema_version: Literal["plan_envelope.v1"]
    plan_id: str                   # "plan:<kind>:<digest 前 20 位 hex>"，内容寻址
    kind: str                      # 注册的 plan kind，与 apply 操作一一对应
    body_version: str              # 该 kind 的 body schema 版本
    planner: str                   # 产出它的操作
    subject: SubjectRef            # 求解时的对象状态（具名指纹）
    dependencies: dict[str, str]   # 依赖名 → sha256，必须覆盖该 kind 注册的必需依赖
    freshness: Freshness           # {policy: "exact" | "neighbourhood", evaluator_version, reach_mm}
    solver: SolverRef              # {provider, build, protocol_version, cost_profile}，只记出处
    result: PlanResult             # {status: solved|partial|failed|no_change, applicable, complete,
                                   #  open_count, failure_kind}
    body: dict[str, Any]           # 由 kind 的 body 模型校验后的内容
```

**kind 注册表**在 `app/plan_store.py`，每个 kind 声明：

- body 模型与 `body_version`；
- 允许的 operation；
- 必需依赖；
- freshness evaluator 及其版本；
- apply handler；
- 验证策略与接受策略的 id。

**加载顺序：**

1. 完整 digest 校验。短 plan_id 前缀查找后必须比对完整 digest；前缀有歧义就拒绝。
2. kind 与 `body_version` 已注册。
3. body 通过该 kind 的模型校验。
4. 必需依赖齐全，不能只比较文件里碰巧存在的那几项。
5. 逐项比对依赖指纹。
6. 执行 freshness evaluator。

内容寻址只证明完整性，不替代对象绑定、授权和重放能力检查。

**canonicalization：**

- 用现有的 `core.hash_utils.canonical_json_bytes`，键序固定；
- 非有限数值（NaN、Inf）直接拒绝；
- body 由模型 dump 成固定形状，缺省字段与 null 不混用；
- 长度单位一律为 mm，数值在进入 body 前按该 kind 的量化步长取整。

**其它字段语义：**

- **`solver`。** 记录引擎的实际 build/revision（ping 新增，§2.2）和 Python 侧的 `core/build_identity`。`protocol_version` 只描述通信兼容性。`solver` 只是出处，不让已存的几何操作自动过期；但 kind 的 `body_version` 和重放能力必须兼容。
- **`result.applicable`。** 表示规划时的固有可执行性，不代表此刻 freshness 和授权已通过；apply 仍需校验。摘要投影把它写成 `applicable_when_planned`，避免与"现在能用"混淆。

**消费与重试**（复审二、复审一 A3）：

- **记录位置。** plan 消费记录在该次提交的 `manifest.patches[]` 条目上（`plan_id` 字段），与候选板、receipt 同一次提交。不另设账本：`.kicad-auto` 在 `_TRANSACTION_EXEMPT` 里，放在那里的账本会在被拒的 apply 回滚后残留。
- **原理图 plan。** 消费记录写在同一项目事务内的 write receipt 里。
- **preview 和 rejected 不消费。**
- **重试已消费的 plan 不是重复 apply。** 该 plan 自己的铜已经让 subject 或邻域改变，所以加载时按 stale 拒绝，`error_code="plan_stale"`。如果 `manifest.patches` 中有这个 plan_id，`reason.consumed_by` 带上 `{patch_id, operation_id, receipt}`，调用方据此知道它已经落地，不必猜测是否要重新规划。
- 不设单独的 `plan_already_applied` 路径。

**各 kind 的 freshness 与依赖**（本轮只写明现状，不放宽）：

| kind | freshness | 必需依赖 |
|---|---|---|
| signal、multilayer、multi-pad、negotiated、local / joint / loop repair | neighbourhood | design_rules、board_constraints；negotiated 另加 escape 请求（T19，移进 body 并由注册表认定为身份的一部分）；repair 另加 placement_constraints |
| special | exact（Q5；邻域重放是以后的独立工作，需要先闭合 pair 端点、coupling 与长度约束、规则、板约束和对象绑定的依赖） | design_rules、profile |
| stitching、plane fan-out | exact（依赖 zone fill，而邻域摘要不含 fill） | design_rules |
| pad distance | exact | placement_constraints，新增 design_rules |
| initial layout | exact | generation_input、placement_constraints |
| power distribution | exact | project_rules、stackup（T18） |
| 原理图 write plan、presentation、局部走线、reflow、block | exact（preserve_topology 时另比 topology 指纹） | presentation 与局部走线新增 semantic_handoff、component_roles |
| JLCPCB order | exact | order_decisions；body 冻结规划时实际采用的贴片修正和封装绑定（复审一 A5），build 不再读取可能已经变化的全局修正 |

`plan_pcb_global_routes`（走廊指导）、`plan_pcb_power_implementation`、`plan_pcb_silkscreen_cleanup` 没有按 id 的 apply，属于报告，不套 PlanEnvelope。

### 3.7 几何契约（复审一 B6）

这是一份短契约，写进 `docs/contracts/pcb-generation/geometry-contract.md`，供 Python 领域、routing-engine 与 routing-review 共同遵守。它约定：

- 单位为 mm 与 nm，量化规则沿用 `953e194` 的入口校验；
- 坐标变换：footprint 旋转只移动焊盘位置，焊盘的世界朝向取 `rotation_deg`；
- 层的命名与跨层规则；
- 真实铜形状：圆、椭圆、矩形、roundrect、chamfer、梯形、custom primitives；
- 圆弧容差；
- 未知图元的处理：fail closed，按 bbox 当作障碍，但不当作连通；
- 操作投影：add/remove 对称。

三方共享输入规范和少量已有反例，即 F03 的三个反例和焊盘形状正反例。review 保持独立判定，不共享 solver 的成功标记。

### 3.8 明确不统一的东西

- 各 kind 的接受条件（3.5 的策略表）、失效粒度（3.6 的 freshness 表）、求解算法和 body 结构；
- 原理图与 PCB 的验证等级（fast / milestone 与 DRC 增量）；
- 评审包 `pcb_review.v1` 与 `sch_review` 的报告结构；其中只有 gate 判定改用 §3.3 的状态词汇。

---

## 4. 执行协议（复审一 A3，复审二）

### 4.1 PCB 工作区 mutation 的唯一执行顺序

```
取锁并恢复未完成事务 → 授权、plan 加载与 freshness 复核 → 准备暂存候选 → 在暂存候选上执行 mutation
→ 在暂存候选上 round-trip 与全部必需检查 → 判定（策略） → 提交前复核受保护输入
→ 提交：写 journal → 写入新文件与替换文件 → 最后替换 workspace.json（提交点，含 patch 记录与 plan_id）→ 删 journal
→ 释放锁 → 返回 ApplyOutcome
```

- **暂存候选。** 位于 `<workspace>/.txn/<operation_id>/`，复制候选板与规则 sidecar。
- **当前代码的崩溃窗口（复审二）。** 现在的 `_commit_workspace_patch` 先在 `pcb/pcb_workspace_tx.py:637` 写 `workspace.json`，连通性 gate 要到 `:683` 才运行；`pcb_plan_apply._connectivity_gate`（`:337-356`）随后还会再写一次 `workspace.json`。进程如果在两者之间被终止，manifest 会把没经过 gate 的铜记录为已提交。新顺序把全部检查放在暂存候选上，提交时只做替换。
- **DRC 参考缓存与邻域快照。** 两者属于派生缓存，仍写在 `.kicad-auto/` 下，不随回滚丢失，这是有意的（§2.2）。

### 4.2 保证范围（A3 范围决定）

| 保证 | 本轮是否提供 | 说明 |
|---|---|---|
| 异常原子性 | 提供 | 任何异常都使对象保持操作前状态 |
| 进程崩溃恢复 | 提供 | 下一次取锁时按 journal 恢复到提交前或提交后的一致状态 |
| 断电耐久性 | 不提供 | 不承诺 fsync 顺序，也不承诺目录项持久化 |

文档和工具描述不再笼统地说"原子"，而是指明是这三种中的哪一种。

### 4.3 提交点与崩溃恢复

- **journal**：`<workspace>/.txn/journal.json`，在任何替换之前写入。内容包括：
  - operation_id；
  - 每个将被替换或新建的路径，及其操作前副本（在 `.txn/<operation_id>/before/` 下）；
  - 预期的新 `workspace.json` 摘要。
- **提交点**是 `workspace.json` 的替换，它在所有其它文件之后。
- **恢复规则**：取锁时如果发现 journal，按以下顺序处理：
  1. 当前 `workspace.json` 的摘要等于 journal 中的预期值：说明已到达提交点，属于已提交。删除 journal 与暂存目录，完成恢复。
  2. 否则属于未提交。用操作前副本恢复每个被替换的文件，删除新建的文件，再删除 journal。
  3. 恢复本身失败时，把工作区标记为 `recovery_required`，写在 `.txn/recovery_required.json` 里；此后所有 mutation 都返回 `workspace_recovery_required`，等待手工修复。不继续宣称任意失败都已回滚。
- 这是新格式事务自己的崩溃恢复，不读取任何旧格式状态，与 Q2 不冲突。
- 原理图项目的事务用同一套机制（§4.6）。

### 4.4 各类失败的结果

| 事件 | 发生时点 | 结果 | 对象状态 |
|---|---|---|---|
| 取消 | 提交前的安全点 | `rejected`，`error_code="operation_canceled"` | 未改变，暂存丢弃 |
| 取消 | 提交阶段已开始 | 不打断，完成提交后返回 `committed`，并在 detail 中注明取消来晚了 | 已提交 |
| 超时（`max_runtime_ms`） | 同取消 | `rejected`，`error_code="operation_timeout"` | 同取消 |
| provider 崩溃或不可用 | 必需检查中 | `rejected`，`validation_unavailable`（D2），失败证据保留 | 未改变 |
| provider 崩溃或不可用 | mutation 本身（例如 zone fill） | typed error `provider_unavailable` | 未改变 |
| 必需检查拒绝 | 判定 | `rejected`，`rejection.check` 指明是哪个检查 | 未改变 |
| 提交阶段 I/O 失败 | 提交点之前 | 按 journal 回滚后返回 typed error `commit_failed` | 未改变 |
| 回滚失败 | 任何时点 | typed error `workspace_recovery_required`，**不**返回 rejected | 不确定，工作区被锁定待修复 |
| 进程被终止 | 任何时点 | 无响应；下次取锁时按 §4.3 恢复 | 提交前或提交后之一 |

### 4.5 响应丢失后的查询

- 成功提交了但调用方没收到响应时，可以用 `operation_id` 经 `get_pcb_generation_operation_status` 查回 receipt。
- 也可以直接重试同一个 plan：按 §3.6 会得到 `plan_stale`，并带 `consumed_by`。

### 4.6 原理图写入事务

顺序与 §4.1 相同，原理图侧的具体对应如下：

- **暂存。** `_verified_write` 现有的临时候选，改放在事务分配的暂存目录里。
- **提交文件集。** 原理图文件、`.kicad-auto/write-receipts/`（含 plan 消费记录），以及工作流状态（受治理时）。
- **提交点。** 最后一个文件的替换，由同一个 journal 记录。
- **删除旧字段。** 删除名义上的 `rolled_back`；被拒时文件本来就没有变化，这一点由不变量表达。

### 4.7 导出物的发布协议

订单包、生成包、评审包都写到版本目录 `<dest>/<id>.<operation_id>/`，再通过替换一个单一指针文件 `<dest>/current.json` 来发布。

- **读者可见性。** 读者只经由指针读取，所以指针替换之前看到的都是旧版本。
- **崩溃。** 崩溃后留下的版本目录没有指针引用，由下一次发布清理。
- **替换的范围。** 这个协议替换现在的"同级 staging 目录 rename"（订单包，`14b38b9`）和 `copytree + os.replace`（评审包）。它们在目标非空时不是整组原子的。

### 4.8 Git checkpoint（Q9）

- **文件提交是终局的。** checkpoint 在文件提交之后进行，checkpoint 失败绝不回滚已提交的文件或阶段 receipt。
- **checkpoint 失败的处理。** 在工作流状态里记录 `checkpoint_pending`，内容包括阶段、pathspec 和失败原因，这次写入本身走工作流状态的事务。返回结果是 `committed`，并在 detail 中注明 checkpoint 待补。
- **重试的两个触发点。** 两处都只重试 checkpoint，不重做文件提交，也不改动阶段 receipt。
  1. **下一次推进阶段的受治理调用**（任何阶段完成或治理写入）先在 app 内重试 checkpoint：
     - 成功后清除 pending，再继续执行原调用；
     - 失败则以 `checkpoint_pending` 拒绝原调用，原调用不执行。
  2. **`resume_generation_workflow`。** 生成包发布通常是最后一步，它留下的 `checkpoint_pending` 之后没有"下一次受治理调用"可以清除，所以由这个已有工具兜底：
     - 工作流为 `complete` 且有 pending 时：只重试 checkpoint，成功则清除 pending，失败则返回 `checkpoint_pending`。不轮换 token，也不改变其它状态。
     - 工作流为 `active` 或 `diagnosis_required` 且有 pending 时：先重试 checkpoint；成功后照常 revalidate 并轮换 token，失败则返回 `checkpoint_pending`，不轮换 token。
     - 没有 pending 时，行为与现在相同。
- **为什么选 `resume_generation_workflow`。** 在 `243d935` 上，它就是受治理工作流的恢复入口：
  - `sch-generation/references/workflow-contract.md:40-41` 规定中断后经它恢复；
  - 它在 `core` 组（`runtime/toolsets.py:58`），不受阶段可见性约束，工作流完成后仍可调用。
  - 其它候选都不合适：`inspect_schematic_generation_workflow` 与 `inspect_and_classify_generation_state` 是只读的，`reopen_generation_phase` 会丢弃后续 receipt，`resume_schematic_generation_after_batch_diagnosis` 只处理 diagnosis 状态。
  - 需要扩展的一点：它现在对 `complete` 的工作流一律拒绝（`runtime/generation_workflow.py:770`、`:832-835`）。M10 让它在 `complete` 加 pending 时执行上面的只补 checkpoint 路径。
- 不新增工具，也不做 Git 回滚，从而不必定义 HEAD 和 index 的恢复。
- 这与 `skills/sch-generation/references/git-checkpoints.md:21-27` 的现行规则一致：receipt 已落盘、checkpoint 失败时，暂停推进。
- 生成包发布（`app/sch_publication.py`）同样遵守这一节：包按 §4.7 发布，`.kicad-auto/state.json` 与阶段完成走同一次项目事务，checkpoint 放在提交之后。

---

## 5. 迁移计划

### 5.1 实施方式

1. **设计收口。** 即本版文档，A1–A7 的状态表、策略表、持久化边界与执行协议都已定稿。
2. **探针 M0。** 单独开一条分支，只用来验证契约，**绝不合并**。验证完成后探针分支丢弃，集成分支重新实现。
3. **集成分支 M1–M15。**
   - 每一步一次切换全部相关工具，不让某些工具停留在旧形状。
   - 每个提交里代码、测试、skill 文档、README 和契约 schema 一起改完，提交后自洽。
   - 中间形状只存在于这条分支上，不进入 `main`。
   - 整条分支一次合并到 `main`，合并前由 Claude 按 §5.5 完成手工修复。
4. **测试。**
   - 每一步都写出自己列出的最小定向测试。按"多部分工作只在集成后测一次"的约定，这些测试在集成分支全部完成后统一运行一次，修好失败项。
   - 全量 suite 与 benchmark 由用户在合并前运行（§5.6）。
   - 探针分支运行它自己的测试。

### 5.2 M0 探针（不合并）

在一种 PCB plan kind（`plan_pcb_signal_route` → `route_pcb_workspace_signal`）上，端到端打通以下内容：

- `RequestContext`、单 writer 锁与授权入口；
- `KicadAutoError` 的 wire 映射，确认 mcp 库接受 `isError=true` 加 `structuredContent` 的组合；
- `CheckEvidence`、`ValidationPolicy`、`ValidationReport`；
- `ApplyOutcome`；
- `PlanEnvelope`、kind 注册与加载顺序；
- §4.1 的暂存执行与提交点、§4.3 的 journal 恢复；
- 把消费记录写进 `manifest.patches`，以及重试时返回 `plan_stale` 加 `consumed_by`。

验收的最小用例（复审一 D）：

1. 必需检查缺失或未执行时被拒；
2. 第二个 writer 失败，跨项目的目标被拒；
3. 在提交点前后分别注入进程终止，重开后状态一致；
4. 消费记录与 receipt 同步，重试得到 `plan_stale` 和 `consumed_by`；
5. 只改规则（板不变）时，旧的验证证据不被复用；
6. 读到旧格式文件时 fail closed（`artifact_format_outdated`），不走恢复路径。

探针得出的结论写回本文，再开集成分支。

#### M0 结论（2026-11-01，分支 `claude/arch-m0-probe` 的 `5c63369`，不合并）

六个验收用例和 transport 用例全部通过（`tests/test_m0_probe.py`）。契约本身不需要改动用户的任何决定；以下是探针确认或细化的内容，集成分支照此实现：

1. **`isError` 与 `structuredContent` 可以同时使用。** mcp 1.28.1 的低层 handler 对 dispatch 返回的 `CallToolResult` 不做输出 schema 校验，所以错误信封以 `CallToolResult(isError=true, structuredContent=信封)` 返回即可，不必让信封满足各工具的成功输出 schema。§3.2 的映射表成立。
2. **恢复必须先于任何读取工作区状态的检查。** 被杀的进程可能已经替换了候选板而还没写 `workspace.json`；这时 `open_workspace` 的 hash 检查会先报 stale。入口在取锁前只读工作区身份（`workspace.json` 的 `active_board`，用来定位项目锁），取锁、恢复之后才 `open_workspace`。
3. **PCB 工作区的锁根是活动板所在目录。** 锁文件为 `<活动板目录>/.kicad-auto/writer.lock`；跨项目检查比较的也是这个目录。
4. **必需检查的 apply 不再接受 `run_drc` 输入。** 策略要求 DRC 时，调用方关掉它只会让汇总变成 unavailable 并被拒，参数没有意义；按 A1"检查方和调用方都不能降低要求"，routing、stitching 与 fan-out 的 apply 删除 `run_drc`。只有 DRC 为 advisory 的 apply（placement、原始 patch、zone/outline/via 编辑等）保留它，关掉时报告为 `not_requested`。这是 M5 的一项输入变化，属于 Q1 的一次切换范围。
5. **拒绝的错误码只有两个。** `validation_rejected` 与 `validation_unavailable`，具体是哪个检查由 `rejection.check` 给出；`drc_gate_failed`、`connectivity_gate_failed` 删除。
6. **暂存副本要带规则 sidecar 和库表。** 暂存候选用 `copy_board_with_rules` 加 `rebase_project_library_tables`，否则 kicad-cli 在暂存副本上的 DRC 结果与候选板上不同。
7. **提交集合必须包含每个工作区文件。** 现在 `board_constraints.json` 由 `_persist_board_routing_constraints` 直接写；探针拆出 `board_routing_constraints_record` 返回字节与 manifest 条目，由提交统一写入。集成分支对 `pcb_workspace_tx` 中其它直接写入的文件做同样处理。
8. **plan 文件放在 `<工作区>/.kicad-auto/plans/`。** 文件不可变、内容寻址，不进回滚集合也没有问题；消费记录在 `manifest.patches[].plan_id` 上。崩溃发生在提交点之后时，重试得到 `plan_stale` 加 `consumed_by`，与 §4.5 一致。
9. **进程终止用测试侧手段注入。** 测试在子进程里替换 `core.transaction.write_bytes_atomic`，第 N 次写入后 `os._exit`；生产代码里没有任何测试钩子。
10. **跨子包使用的名字要公开。** 探针在 app 中直接用了 `pcb_workspace_tx._drc_reference`、`_require_legal_via_span` 和 `pcb_drc_phase` 的几个私有函数；集成分支把它们改为公开名字（AGENTS.md 的规则）。
11. **新旧事务不能共存。** 探针期间旧的 `WorkspaceTransaction` 需要把 `.txn` 列为豁免；集成分支的 M5 一次替换掉旧机制，不保留这条豁免。

### 5.3 集成分支的步骤

第一版的步骤已重新编号：app 层移到最前面，因为恢复动作与授权都在 app 生成。旧编号到新编号的对应：旧 M3 → 新 M1，旧 M1 → 新 M2，旧 M2 → 新 M3；旧 M15 拆成 M15a、M15b。其余编号不变。

| 步 | 内容 | 依赖 | 公开接口变化 |
|---|---|---|---|
| M1 | `app` 层、RequestContext、单 writer 锁、授权入口、事务与 journal 机制 | — | 新错误码 `writer_busy`、`workspace_recovery_required`；其余无 |
| M2 | TypedError 与错误码注册表、wire 映射 | M1 | 所有工具的错误输出 |
| M3 | provider adapter 边界 | M2 | provider 失败的错误码 |
| M4 | 验证：证据、策略、报告；DRC 发现类别 | M3 | 验证类工具的输出 |
| M5 | PCB 执行协议与 ApplyOutcome | M1、M4 | 所有 PCB mutation 工具的输出；删除 `apply_pcb_generation_patch` |
| M6 | 原理图写入的执行协议与 ApplyOutcome | M1、M4 | 所有原理图写入工具的输出 |
| M7 | PlanEnvelope 与 PlanStore，PCB 规划编排移入 app | M5 | PCB plan 工具的输出与 apply 输入 |
| M8 | 原理图 plan 改用 PlanEnvelope，编译器归位 | M6、M7 | 原理图 plan 工具的 plan_id 与输出 |
| M9 | 能力清单服务 | M7 | 无 |
| M10 | 评审与发布移入 app，Git checkpoint 契约 | M4、M6 | api.py 的导出、skill 脚本行为 |
| M11 | JLCPCB 订单移入 app | M7 | 订单工具的输入与输出 |
| M12 | 响应层收敛，拆分响应测试 | M5–M11 | compact 形状的细节 |
| M13 | `pair.rs` 拆分 | — | 无 |
| M14 | 拆分 `test_generation_workflow.py` | M1、M6、M10 | 无 |
| M15a | 几何修复：postfill 焊盘、焊盘形状 | — | `pcb_graph.v1` 新增焊盘字段 |
| M15b | schema 清理：`dxf_artifact_ref` | — | `pcb_generation_input` 版本提升 |

special plan 的邻域重放本轮不做（Q5）。

#### M1 · `app` 层、RequestContext、单 writer 锁、授权入口

- **改：**
  - 新建 `kicad_auto_mcp/app/`、`app/context.py`、`core/writer_lock.py`、`core/transaction.py`（文件集捕获、journal、恢复）。
  - `runtime/generation_workflow.py` 与 `runtime/generation_preflight.py` 移到 `app/sch_workflow.py`。状态机语义不变，`authorize` 改为接收 `RequestContext`，并由 app 的服务入口调用。
  - dispatch 与 `api.py` 导出的工厂负责构造 context。
  - `tool_visibility` 改为询问 app。
- **删：** `_require_phase_if_managed` 和跨模块的私有 import；`bundle.py:validate_publish_phase`，改为调用 api 导出的授权函数。
- **MCP：** 新错误码 `writer_busy`、`target_outside_project`、`workspace_recovery_required`；其余不变。
- **文档：**
  - `AGENTS.md` 与 `AGENTS.zh-CN.md`：分层列表、`ALLOWED_API_IDS` 的新路径、单 writer 规则；
  - `docs/mcp-toolsets.md` 及其中文版。
- **测试：**
  - `test_import_graph.py`：新的 `LAYERS` 与 tools 导入白名单；
  - `test_toolsets.py`、`test_public_api.py`；
  - 新增 `tests/test_writer_lock.py`：第二个 writer 失败、跨项目目标被拒；
  - 新增 `tests/test_transaction_recovery.py`：提交点前后的进程终止各一例。

#### M2 · TypedError、错误码注册表与 wire 映射

- **改：**
  - 新增 `core/errors.py`。
  - 约 25 个带 code 的异常类改为 `KicadAutoError` 的子类，例如 `DrcCustomRulesError`、`VendorError`、`NetclassRuleError`、`PadAliasError`、`PreferenceError`、`AttachedPartError`、`WritePlanError`、`ConnectivityContractError`。
  - `WorkflowGateError` 的 raise 点给出 code；批量校验点直接抛 `invalid_batch_item`。
  - `server_core.error_response` 改为只构造三种信封：`KicadAutoError`、pydantic `ValidationError`、未知异常。
  - `mcp_dispatch`、`tool_visibility`、`tool_cli` 改用同一种信封和 §3.2 的映射表。
  - app 的服务生成 `RecoveryAction`。
  - T20 的外层异常改走 typed error；信息性块的处理在 M4。
- **删：**
  - T16、T17 的全部文本分类；
  - `next_action`、`suggested_correction`、`remedy`、`next_tool`、`hint`、`failure_type`；
  - `WriteResult.error`；
  - 本地的 `error=getattr(exc, "code")` 映射。
- **MCP：** 所有工具的错误输出字段集合改变；部分 code 改为注册名；`recovery_action` 由句子改为对象；错误一律 `isError=true`。输入不变。
- **skill 文档：**
  - `pcb-generation`、`pcb-routing` 的 `references/tool-semantics.md`（recovery_action 与错误码段落）；
  - `sch-generation/references/workflow-contract.md` 与 `quick-reference.md`（`next_action` 与 stale 重试）；
  - `sch-review/references/tool-semantics.md`。
- **测试：** 新增 `tests/test_error_envelope.py`，覆盖：
  - 注册表封闭：静态扫描确认每个 raise 的 code 都已注册；
  - 三种信封的映射，以及 `isError` 与退出码；
  - runtime 与 tools 里不再出现 `in str(exc)`。

#### M3 · provider adapter 边界

- **改：**
  - 新增 `core/git.py`，合并 `pcb/project_init._git`、`create_git_checkpoint`、T13 的两个 `git show`、`core/build_identity`。
  - 新增 `core/pdf_tools.py`、`core/http_fetch.py`。
  - `pcb_render` 的 kicad-cli 调用改经 `core/cli`。
  - `EngineUnavailable`、`ReviewUnavailable`、`KiCadCliError`、`RenderToolError`、`VendorError` 归入 `ProviderUnavailable` / `ProviderRejected`。
  - `routing-engine/src/proto.rs` 与 `routing-review/src/rpc.rs` 的 RPC 错误加 `data.error_code`，在已有的请求入口校验处给出（含 `seal_check`），不动求解代码。
  - 引擎 ping 返回 build/revision。
  - pcb-review runner 与 `provider_preflight` 改调 api 的 DRC 与版本函数；`report_builder` 的 git 改调 api。
- **删：** 各处自带的 `subprocess.run`；`error_response` 里的焊盘正则兜底。
- **MCP：** provider 失败统一为 `provider_unavailable` / `provider_rejected`。
- **文档：** `AGENTS.md` 及中文版（provider 规则）；`skills/pcb-review/references/providers.md`。
- **测试：**
  - `test_side_effect_boundaries.py` 的子进程部分；
  - `cargo test -p routing-engine --test route` 与 routing-review 的 rpc 单测；
  - 受影响的 provider 测试：render、vendor、引擎桥。

#### M4 · 验证：证据、策略、报告与 DRC 发现类别

- **改：**
  - `core/outcome.py` 新增 `CheckEvidence`、`ValidationReport`、`SubjectRef`、`ArtifactRef`；`app/policies.py` 新增 `ValidationPolicy`。
  - 产出方改造：
    - `pcb/pcb_drc_phase.py`：§3.3 的类别表，含从 R1 移来的 zone 推迟判定；
    - `core/drc_normalization.py`：C1，改按 uuid 判定归属；
    - `pcb_routing_review.check_pad_connectivity`；
    - `pcb_routing_gates.adjudicate_connectivity`：拆成两个检查；
    - `pcb_placement_validation`；
    - `pcb/pcb_connector_underbody.py`：C2；
    - `sch/review.py`：静态检查与 ERC 映射；
    - `compact_milestone_checks`：移入 `sch/`；
    - roundtrip、finalize、`sch/component_roles` 的闭包检查。
  - T20 的信息性块产出 advisory 证据。
  - 板 graph 为每个 footprint 自有对象建立 uuid 索引。
- **删：**
  - `skipped:true`；`gate_passed` 与 `execution_success` 的并列；`unverified_clean`；`blocking_drc_count:None`；
  - 各处的 `not_evaluated` 与 `"unchecked"`；`agree_for_requested_scope:None`；`analysis_available`；`drc_evidence_available`；
  - `_release_gate` 同时接受 `pass` 与 `passed` 的写法；
  - `drc_delta_blocks` 的字段回退链；
  - `_OWNED_ITEM`、`_FOOTPRINT_ITEM`、`_PAD_DESC`、`_CLEARANCE_VALUES` 四个正则。
- **MCP 输出：** `run_erc`、`roundtrip_schematic`、`run_schematic_static_checks`、`validate_schematic_milestone`、`finalize_schematic_verification`、`check_pcb_target_pad_connectivity`、`adjudicate_pcb_connectivity`、`read_pcb_drc_report`、`validate_pcb_placement`、`evaluate_pcb_route_quality`、`evaluate_pcb_differential_pairs`、`analyze_pcb_postfill`、`review_pcb_component_roles`。
- **持久化：** 生成工作流阶段 receipt 中嵌入的检查结果，版本提升（§5.5）。DRC 证据 artifact 仍存原始报告，不变。
- **skill 文档：**
  - `sch-review`：tool-semantics、report-schema；
  - `sch-generation`：stage-7-finalize、workflow-contract；
  - `pcb-review`：providers、report-schema；
  - `pcb-routing/references/tool-semantics.md`：gate 与 route quality 段落；
  - `pcb-displacement`。
- **测试：**
  - 新增 `tests/test_validation_report.py`：必需检查缺失或未执行导致 unavailable；advisory 不可用不冒充 verified；汇总规则。
  - footprint-intrinsic 的 uuid 判定正反例各一个，含"找不到 uuid 就阻断"。

#### M5 · PCB 执行协议与 ApplyOutcome

- **改：**
  - `core/outcome.py` 新增 `ApplyOutcome`、`Effects`、`ReleaseVerdict`。
  - `pcb/pcb_workspace_tx.py` 改为 §4.1 的暂存执行与提交点协议，建在 `core/transaction.py` 上；只保留提交协议与 DRC 参考。
  - 新增 `app/pcb_apply.py`：执行骨架加策略表。
  - 所有 PCB apply 的编排移入 `app/pcb_routing.py`、`app/pcb_placement.py`、`app/pcb_board_edits.py`、`app/pcb_workspace.py`，包括：
    - `pcb_plan_apply` 的六个 `apply_*`；
    - `route_workspace_negotiated`、`route_workspace_special`；
    - layout apply、`pcb_patch_macros` apply；
    - zone / outline / arc / via / update_zone / cleanup；
    - `apply_pcb_placement_patch`、`apply_pcb_power_distribution_rules`、`apply_pcb_fabrication_profile`（T11）、`migrate_pcb_to_default_four_layer`；
    - checkpoint 与发布到活动板。
  - 失败证据写入 `operations/<operation_id>/`。
- **顺带修正：**
  - pad distance 检查 plan 状态与设计规则；
  - power distribution 的错误带 code；
  - checkpoint 进入事务；
  - 发布到活动板走 release gate。
- **删：**
  - `apply_gated_patch`、`rejected_apply`、`_gated_result`、`_not_applicable`、`special_plan_not_applicable`、`_connectivity_gate` 内的 manifest 写入；
  - `response_profiles` 的 `with_apply_receipt`、`_placement_receipt` 推导，以及 `_pcb_compact` 中的 apply 字段推导；
  - **`apply_pcb_generation_patch` 工具**（Q4）：`benchmarks/routing/worker.py` 改为在临时工作区上调用 `apply_pcb_workspace_patch`，冻结输入不变；同步修改 `test_pcb_pad_aliases.py`、`test_public_contract_schemas.py`、`test_pcb_stitching_vias.py` 中的用法。
- **MCP 输出：** 全部 PCB mutation 工具：
  - `route_pcb_workspace_*` 5 个、`repair_pcb_workspace_*` 3 个；
  - `refine_pcb_workspace_pad_distance`、`stitch_pcb_workspace_vias`、`fanout_pcb_workspace_plane_vias`、`layout_pcb_workspace`；
  - `apply_pcb_workspace_patch`、`apply_pcb_placement_patch`，以及 zone / outline / via / cleanup 工具；
  - `checkpoint_pcb_generation_workspace`、`publish_pcb_candidate_to_active`；
  - `apply_pcb_power_distribution_rules`、`apply_pcb_fabrication_profile`、`migrate_pcb_to_default_four_layer`。
  - 输入不变。
- **持久化：** `patch_receipt.v1` 升到 `v2`（含 outcome 的验证与 effects）；`workspace.json` 的 patch 记录（含 `plan_id`）。
- **文档：**
  - `pcb-routing`：Apply receipts、Partial commit、gate 段落、SKILL.md；
  - `pcb-generation`：Mutation receipts、SKILL.md；
  - `pcb-displacement`；
  - `docs/contracts/pcb-generation/adapter-contract.md` 及中文版的 Mutation transaction 与 Mutation result，同时改掉与 D1 冲突的"保留 rejected candidate"；
  - schema `patch_receipt`、`placement_receipt`；
  - `docs/mcp-toolsets.md` 中关于 `apply_pcb_generation_patch` 的段落；`kicad-auto-mcp/README.md:127`。
- **测试：**
  - 新增 `tests/test_apply_outcome_policy.py`：用替身证据覆盖策略矩阵，含通过、DRC 拒绝、footprint_intrinsic 不阻断、连通性拒绝、验证不可用、partial；
  - 一个提交点前的崩溃窗口回归用例；
  - 更新 `test_apply_gate_attribution.py`、`test_pcb_routing_gates.py`。

#### M6 · 原理图写入的执行协议与 ApplyOutcome

- **改：**
  - `tools/schematic_write_verification.py` 拆为 `sch/sch_write_tx.py`（暂存与提交，用 §4.6 的协议）和 `app/sch_edits.py`（快照守卫、KiCad 锁检查、按等级验证、outcome）。
  - `reroute_schematic_net` 自带的字节恢复改走同一条路径。
  - `server_core.write_response`、`compact_batch_result`、`stale_write_result` 的投影部分移到 `runtime/projection.py`。
- **删：** `core/models.WriteResult`；名义上的 `rolled_back`；预览时也为真的 `changed`。
- **MCP 输出：** `sch_write`、`sch_fix`、`sch_presentation` 组里的全部写入工具。输入不变。
- **文档：**
  - `sch-generation`：quick-reference、stage-4-topology、stage-6-presentation、presentation.md、workflow-contract；
  - `sch-review/references/tool-semantics.md`：safe ERC fix。
- **测试：** 新增最小用例：committed；拓扑改变被拒且文件未动；stale snapshot 错误。更新 `test_compact_tool_responses.py` 等直接断言 `WriteResult` 字段的用例。

#### M7 · PlanEnvelope 与 PlanStore，PCB 规划编排移入 app

- **改：**
  - `core/outcome.py` 新增 `PlanEnvelope`。
  - 新增 `app/plan_store.py`：kind 注册表加 §3.6 的加载顺序。
  - 规划编排移入 app：T1、T2、T19，以及 `tools/pcb_placement_tools`、`tools/pcb_displacement_tools`、`tools/pcb_workspace_tools`（layout、stitching、fan-out）、`tools/pcb_power_sizing_tools`（T18：stackup 读取移到 `pcb/pcb_stackup.py`）。
  - 引擎的 build/revision、`protocol_version` 与成本配置记入 `solver`。
- **删：**
  - `persist_plan`、`_bind_context`、`require_plan_kind`、`load_plan`、`pcb_route_plans.load_workspace_plan`；
  - layout 的 `plans/<uuid>.json` 存储、`manifest.layout_plans` 与 `_verify_layout_plan_binding`；
  - power distribution 的 `_load_distribution`；
  - `_plan_applicable`（R3）；
  - special 与 pad distance 顶层重复的 `board_hash`；
  - `pcb_power_sizing_tools` 对 `pcb_fabrication_tools` 私有名的 import。
- **MCP：**
  - plan 工具统一返回 `plan` 摘要：`plan_id`、`kind`、`status`、`applicable_when_planned`、`complete`、`open_count`、`freshness`；去掉 `plan_artifact` 对象。
  - `plan_id` 的格式改为 `plan:<kind>:<hex>`。
  - apply 工具去掉 `expected_plan_sha256`（Q6）。
- **持久化：** 所有 PCB plan 文件（§5.5）。
- **文档：**
  - `pcb-routing`、`pcb-generation`、`pcb-displacement` 的 plan 段落；
  - 修正 `pcb-generation/references/tool-semantics.md:112`；
  - 新增 `docs/contracts/pcb-generation/schemas/plan_envelope.v1.schema.json`，已有的 plan schema 改为 body schema。
- **测试：**
  - 新增 `tests/test_plan_store.py`：完整 digest 与前缀歧义；body 版本未注册时拒绝；缺必需依赖时拒绝；exact 与 neighbourhood 的分派；消费记录与 `plan_stale` / `consumed_by`。
  - 更新 `test_route_plan_replay.py`、`test_special_route_plan_binding.py`。

#### M8 · 原理图 plan 改用 PlanEnvelope，编译器归位

- **改：**
  - `runtime/write_plans.py` 并入 `app/plan_store.py`。
  - 编译器与算法归位：
    - T4 的编译器移到 `sch/logical_reflow.py`；
    - T5 的算法移到 `sch/block_attached_planner.py`；
    - T9 的编译器并入已有的 `sch/semantic_presentation.py`；
    - T12 移到 `pcb/pcb_silkscreen.py`。
  - 编译器的试写在事务分配的暂存目录里进行。
  - plan 与 apply 的编排移入 `app/sch_edits.py`。
- **删：** `tools/schematic_logical_reflow_tools.py`、`tools/schematic_block_planner.py` 中的算法与 plan 管理代码；裸 hex 的 write plan id；plan 文件内的 `state`（消费记录改写进 write receipt）。
- **MCP：** 原理图 plan 类工具的 `plan_id` 格式与 plan 摘要输出。输入不变。
- **文档：** `sch-generation`：presentation.md、stage-6-presentation、quick-reference。
- **测试：** `test_plan_store.py` 增加一个原理图 kind；现有 presentation、reflow、block 测试改 import 路径。

#### M9 · 能力清单服务

- **改：** `app/pcb_capabilities.py` 从各注册表构建能力事实，包括 plan kind、style、差分对、special kind、provider 可用性；缓存走派生缓存写入。`tools/pcb_capabilities.py` 只拼接工具面那一段（来自 `runtime/toolsets.GROUPS`）并做投影。
- **删：** 工具模块对 `tool_registry` 的 import；能由注册表生成的静态字面量。
- **MCP：** 输出形状不变。
- **文档：** 无。
- **测试：** `test_large_response_profiles.py` 里的 4 个能力清单用例移到 `tests/test_pcb_capabilities.py`。

#### M10 · 评审与发布移入 app，Git checkpoint 契约

- **改：**
  - **pcb-review：** `app/reviews.py` 接收 runner 与 bundle 的编排。DRC 改经 `core/cli`；图与连通性改用 `read_pcb_graph` 与 `pcb_connectivity_analysis`（Q8）；DRC 拆分直接使用 `pcb_drc_phase.drc_severity_summary`（S4）。
  - **sch-review：** 证据收集改为在进程内调用应用服务，不再起 MCP 子进程（Q7）；profiling 记录在进程内写，不再经过 MCP transport 计时。
  - **sch-generation：** `bundle.py` 的 prepare / finalize / publish 编排移入 `app/sch_publication.py`，发布按 §4.7 与 §4.8 进行。
  - **工作流编排：** T7、T8 移入 `app/sch_verification.py` 与 `app/sch_publication.py`。
  - **生成包发布：** `pcb_lifecycle` 的 bundle 发布（D3）移入 `app/pcb_workspace.py`，并带上 `release` 判定。
  - **skill 脚本：** 只剩 argparse → api → JSON。
- **删：**
  - `skills/pcb-review/scripts/pcb_graph.py`、`pcb_connectivity.py`；
  - `review_bundle.design_rules_fingerprint`、`review_bundle.split_drc_violations`；
  - `bundle.py` 中读工作流状态文件的代码；
  - bundle 里写死的 `candidate_summary`、`budget_result`；
  - `api.py` 中只被 skill 测试使用的 18 个导出，相关测试改走服务入口。
- **MCP：**
  - 不新增工具（Q7）。
  - `publish_pcb_generation_bundle` 的输出带 `release`。
  - `resume_generation_workflow` 接受 `complete` 加 `checkpoint_pending` 的工作流，并按 §4.8 只补 checkpoint；输出增加 checkpoint 结果。输入不变。
  - `api.py` 的导出变化。
- **文档：**
  - `pcb-review`：SKILL.md、providers.md、report-schema.md；
  - `sch-review`：SKILL.md、tool-semantics、report-schema；
  - `sch-generation`：stage-7-finalize、handoff.md、git-checkpoints.md（补充 checkpoint_pending 与两个重试触发点）、workflow-contract.md（resume 段落加入只补 checkpoint 的路径）。
- **测试：**
  - 服务行为测试放在 `kicad-auto-mcp/tests/test_app_reviews.py` 与 `test_app_generation_publish.py`，含 checkpoint 失败时文件不回滚、下一次推进先补 checkpoint、对 `complete` 的工作流调用 `resume_generation_workflow` 只补 checkpoint；
  - skill 测试只保留 CLI 冒烟；
  - `skills/pcb-review/tests/test_pcb_review_runner.py` 与 `skills/sch-review/tests/test_review_runner.py` 相应缩减。

#### M11 · JLCPCB 订单移入 app

- **改：** T10 拆为两部分：
  - `pcb/pcb_order.py`：DFM、实体间距、订单规格、复核；
  - `app/order.py`：plan 生成 PlanEnvelope，依赖板与 `pcb-assembly-order.json`，body 冻结实际采用的贴片修正和封装绑定；build 按 `plan_id` 进行；Gerber 经 `core/cli` 导出；发布按 §4.7。
- **删：** build 时重新跑一遍 `_plan` 的做法；build 的 `expected_order_sha256` 参数（Q6）。
- **保留：** `record_jlcpcb_order_decisions` 的 `expected_order_sha256`，它是对决定文件的 compare-and-swap；`plan_jlcpcb_order` 的响应继续给出当前的 `order_sha256`，作为这个 CAS 的令牌。
- **MCP：** `plan_jlcpcb_order` 返回 plan 摘要；`build_jlcpcb_order_package` 的输入改为 `plan_id`，输出带 `release`。
- **文档：** `pcb-order-jlcpcb`：SKILL.md、references/order-file.md。
- **测试：** `test_jlcpcb_order_tools.py` 中 plan 绑定、修正冻结与 stale 的用例。

#### M12 · 响应层收敛

- **改：**
  - `pcb/response_profiles.py`、`pcb/pcb_route_responses.py` 的剩余内容拆开：持久化并入工作区 artifact 存储，纯投影进 `runtime/projection.py`。
  - R4 的判定移回领域：
    - 回流路径汇总进 postfill 分析；
    - `failure_detail_compact` 移给 `pcb_workspace_operations` 的调用方；
    - 提示并入恢复动作。
  - 两个 `validate_large_response_options` 合并为一个。
- **删：** `pcb/response_profiles.py`、`pcb/pcb_route_responses.py` 两个文件；`.kicad-auto/read-artifacts` 与 `response-artifacts` 两个目录合成一个。
- **MCP：** compact 形状的细节随投影统一（字段名已在 M4–M11 改过）。
- **文档：**
  - `docs/contracts/pcb-generation/adapter-contract.md` 及中文版的 artifact 段落（目录合一）；
  - `pcb-generation/references/tool-semantics.md` 的 artifact reader 段落。
- **测试：**
  - 拆分 `test_large_response_profiles.py` 与 `test_mcp_compact_defaults.py`，按合同分为：
    - `test_projection_transport.py`：剪枝、schema 必需的空数组、取整、schema 发布；
    - `test_projection_aliases.py`：别名与脱敏；
    - `test_artifact_reader.py`、`test_graph_slice.py`、`test_mutation_projection.py`、`test_plan_projection.py`。
  - 删除只钉住文案、长度和内部调用的断言，例如 `completion_gate.action.startswith("do_not_treat")`。

#### M13 · `pair.rs` 拆分

见 §5.4。

#### M14 · 拆分 `test_generation_workflow.py`

- 按合同拆成六个文件：receipt 链与恢复、阶段授权与 token、connectivity gate 与 power flag、presentation 与 block、semantic handoff、final verification。
- 删除只钉住文案、长度或内部调用次数的断言。
- 没有生产代码、MCP 或文档的改动。
- `test_skill_public_contract_policy.py`、`test_sch_generation_skill_shape.py` 中钉住英语短句和行数的断言，改为结构检查：入口存在、章节存在。

#### M15a · 几何修复

- **改：**
  - `pcb/pcb_postfill.py:182,267,284` 的焊盘包围盒，改为 `core.geometry` 的精确焊盘铜形状。
  - 板 graph 的焊盘加入 chamfer、`rect_delta` 和 custom primitives：由 `pcb_board` 解析，`pcb_graph.v1` 增加可选字段。graph 是派生物，由板重新生成，不涉及旧格式读取。
  - `core.geometry.PadOutline` 与 routing-review 的 `geometry::pad_outlines` 改用真实形状，替换现在"custom 只取 anchor、梯形取中线"的保守近似。
- **MCP：** graph 读取工具的 pad 投影多出焊盘形状字段；`analyze_pcb_postfill` 的接触结果可能变化。
- **文档：** `docs/contracts/pcb-generation/schemas/pcb_graph.v1.schema.json`；§3.7 的几何契约。
- **测试：** postfill 与连通性的焊盘形状正反例各一个；routing-review 的 pad outline 单测。

#### M15b · schema 清理

- **改：** `pcb_generation_input` 删除始终为 null 的 `dxf_artifact_ref`，涉及 schema 与 `pcb_generation_input.py:254,263`；版本升到 v2，读到 v1 就 fail closed（§5.5）。
- **文档：** `pcb_generation_input.v2.schema.json`。
- **测试：** 读到旧版本时拒绝的用例一个。

### 5.4 M13 · `pair.rs` 拆分（在 `243d935` 上重新基线）

接口与行为不变：`crate::pair::{route_pair, route_one, PairRequest, PairRouted}` 保持原样，`route.rs`、`negotiate.rs`、`proto.rs` 都不改。`impl Pair` 按职责拆成同一个 crate 内的多个 impl 块。

| 新文件 | 内容（`243d935` 上 `pair.rs` 的行号，共 1882 行） |
|---|---|
| `pair/mod.rs` | 模块文档、常量、几何小函数、`Lane`、`Pose`、`Pair` 及其基础方法（1-275）；价格函数（643-659）；`mm`、`round6`、`num`（1010-1022）；`Copperwork`、`Runs` 类型（1502-1505）；`pub use` |
| `pair/request.rs` | `PairRequest`、`PairRouted`、`parse`、`route_pair`、`route_one`、`blocking_objects`、`solve`（1023-1346） |
| `pair/fanout.rs` | `fan_out`、`poses`、`promote`、`route_fan_outs`、`clean_fan_outs`、`fan_outs`（276-642） |
| `pair/body.rs` | `St`、`Body` 及 `Space` 实现、`Centre`、`centreline`、`lane_runs`（660-1009）；`Field`、`distance_field`、`body`（1347-1501）；`Lanes`、`lane_operations`（1506-1597）；`lanes_cross`、`emit`（1786-1882） |
| `pair/tuning.rs` | `corner_skew`（149-153）；`bump`、调谐常量、`skew_budget`、`skew_sources`、`tune`（1598-1785） |

- **文档：** 只改 `routing-engine/src/lib.rs` 的模块说明；Python、skill、MCP 都不变。
- **测试：** `cargo test -p routing-engine`（含 `tests/pair.rs` 与 inline 单测）、`cargo clippy`。
- **逐字节验收（Q3）。**
  - 基准是 `243d935` 上用冻结尺子跑出的 benchmark pair 用例结果；拆分后，固定输入、固定预算下的 operations 必须逐字节一致。
  - 这项对比只证明"拆分没有改变行为"。工程正确性由当前 KiCad DRC 与 routing-review 另外证明，不靠旧尺子。
  - 如果迁移期间 `main` 上 `pair.rs` 又有改动，基线随之改到合并前的那个提交。

### 5.5 迁移与手工修复（Q1、Q2；复审一 A7 按 Q2 改写）

**原则：**

- 不写旧格式 reader，不写恢复入口，也不写离线迁移工具。
- 格式改变的持久化文件都提升版本号；读到旧版本一律 fail closed，返回 `artifact_format_outdated`，`reason` 带文件路径与期望版本。
- 坏掉的进行中工作由 Claude 在集成分支合并前手工修复：用正常的新版工具重建，或手工改写文件，而不是在代码里加路径。
- 稳定契约的单位是：信封 `schema_version`、kind 与 body 版本、输入参数、接受策略的语义；不只是外层信封版本（复审一 A7 末条）。

**失效的持久化格式：**

| 步 | 文件 | 变化 |
|---|---|---|
| M4 | 生成工作流阶段 receipt 中嵌入的检查结果 | receipt schema 版本提升 |
| M5 | `patch-*.json`、`workspace.json` 的 patch 记录 | `patch_receipt.v2`；manifest 版本提升 |
| M6、M8 | 原理图 write plan、write receipt | 改为 PlanEnvelope；新增 write receipt |
| M7 | 全部 PCB plan、layout plan、power distribution | 改为 PlanEnvelope |
| M10 | 评审包、生成包的发布目录 | 版本目录加指针（§4.7） |
| M11 | 订单包目录 | 同上 |
| M15b | `pcb_generation_input.v1` | 升为 v2 |

### 5.6 全量回归建议

按仓库约定由用户运行：

- 在集成分支合并前跑一次默认 suite，以及一次 routing benchmark（含 M13 的逐字节对比）。
- M15a 之后，在真实板上验证 postfill 与连通性：KiCad round-trip、DRC、对象重绑定、独立 review。
- 不建立穷举工程语义的大型合成测试系统（复审一 D）。

---

## 6. 明确不做的事

- **不重写 Rust routing-engine 主体。** board、check、search、lattice、topology、negotiate、cost、finalize 都不动；只拆分 `pair.rs` 的内部结构，只在 RPC 边界加错误码和 build 信息。
- **不建总入口。** 不建吞下所有逻辑的 `service.py`，也不建"通用 Operation 基类"框架；`app/` 按稳定职责分模块。
- **不机械搬文件。** 只有职责改变时才移动模块：编排离开 transport、持久化离开领域、算法离开 tools。`sch/`、`pcb/` 内部现有的模块划分不重排。
- **不新增兼容层或恢复路径。** 不保留别名字段，不读取旧格式，不做过渡期输出或双写，不写旧状态恢复入口（Q1、Q2）。
- **不统一各类 plan 的接受条件、失效粒度或求解算法**，也不把 freshness 合成一个 hash。
- **不放宽 plan 的重放范围。** special 的邻域重放推到以后（Q5）。
- **不新增 MCP 工具**（Q7）。`apply_pcb_generation_patch` 删除（Q4）；不改其余工具的名字。
- **不改已定决定。** 不改 D1、D2、D3、D5、D8 的语义；不动 KiCad 8/9 的输入支持；不升级冻结尺子；不碰 `bench.py` 的历史分支。
- **不合并 review 与 solver。** routing-review 保持独立的 crate。
- **不支持多 writer 与多项目并发**；不承诺断电耐久性。
- **不改算法。** 原理图的 KiCad-true scene、block planner、placement 算法只移动所在的层，不改算法本身。
- **不以测试数量为指标。** 不以测试文件数或用例数为目标，不为证明工程结果正确而堆合成夹具。

---

## 7. 与复审意见的分歧：已定案

第二版列出的六个点，用户已于 2026-11-01 全部答复，这里不再有开放项。

1. **C2 放在 M4。** "unchecked" 折进 `CheckEvidence` 的 `unavailable`，这个类型在 M4 才引入。T20 拆开处理：外层异常在 M2，信息性块在 M4。**已接受。**
2. **步骤重新编号。** app 层、锁与事务机制在 M1，旧 M1–M3 依次改为 M2、M3、M1；对应关系见 §5.3 开头。**已接受。**
3. **重试已消费的 plan。** 只返回 `plan_stale`，由 `reason.consumed_by` 给出原 patch 与 receipt；没有 `plan_already_applied` 路径（§3.6、§4.5）。**已接受。**
4. **C1 的前提。** 板 graph 为 footprint 拥有的每个对象建立 uuid 索引；graph 定位不到的 uuid 一律算阻断（§3.3、M4）。**已接受。**
5. **测试的运行时机。** 保持 §5.1：每步写好最小的定向测试，集成分支全部完成后统一运行一次，不在每步运行。**已定。**
6. **checkpoint 的重试入口。** 不新增工具。在"下一次受治理推进"之外，增加已有的 `resume_generation_workflow` 作为第二个触发点，覆盖生成包发布作为最后一步留下的 pending。它只重试 checkpoint，成功则清除 pending，失败则返回 `checkpoint_pending`。已核对它在 `243d935` 上就是受治理工作流的恢复入口；它现在拒绝 `complete` 的工作流，这一点由 M10 扩展（§4.8）。**已定。**
