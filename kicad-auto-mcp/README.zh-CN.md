# kicad-auto-mcp

[English](README.md)

Current authoring compatibility: KiCad 11 and 10.99 development builds; schematic revisions are selected from
the discovered `kicad-cli` major version. New symbols omit invalid library-ID-shaped `lib_name`
fields, and no-connect points use KiCad's angle-free point syntax.

面向 `kicad-auto` 的小型、structured-first Python MCP server。它不依赖
`KiCAD-MCP-Server` 的源码、Python 包或运行进程。

当前提供：

- `server_info`
- `schematic_generation_preflight`
- `begin_schematic_generation_workflow` / `inspect_and_classify_generation_state` /
  `resume_generation_workflow`（复验 receipt/artifact 链后轮换并签发续跑 token）
- `initialize_kicad_project`（从本机 KiCad 官方空工程模板创建 `.kicad_pro`，不覆盖已有文件）
- `read_schematic_graph`
- `read_schematic_summary` / `read_schematic_slice`
- `generate_netlist`
- `validate_connectivity_contract`（typed `connectivity_contract.v1`，在 ERC 前验证电源轨、去耦、LDO、TVS、CAN 与 required-pin/NC 断言）
- `run_erc`（summary 默认含 `by_type`、`by_reference`、`top_N`；完整 violation 保存在 artifact）
- `run_schematic_static_checks`
- `run_schematic_presentation_lint`
- `validate_schematic_milestone`
- `roundtrip_schematic`
- `collect_schematic_review_evidence`
- `reroute_schematic_net`
- `list_schematic_refs`
- `get_schematic_pin_locations`
- `search_symbols` / `get_symbol_info`（多词自然查询：逐词匹配库昵称、符号名、`ki_keywords`/描述、默认 Footprint 与 `ki_fp_filters`、引脚名；`SOT23-5` ≈ `SOT-23-5`；`match_mode=auto` 在没有全词命中时退回按命中词数排序的部分命中，`all` 为严格过滤，`any` 总追加部分命中；`package`、`pin_names` 为硬过滤；summary 的 `match` 报告 `all_terms|partial|none` 与无人命中的词，scoped 给出每条结果的命中词与字段）
- `search_footprints` / `get_footprint_info`（同样的逐词匹配与 `match_mode`）
- `resolve_effective_library_tables`（summary 只给计数、`table_hash` 与完整解析的 artifact；`table_kinds`、`scope=all|project|global`、`names`、`name_prefix` 过滤 summary 的 `matched_counts`/`matched_nicknames` 以及 scoped/full 的条目）
- `validate_symbol_footprint_contract`
- `resolve_footprint_candidates` / `resolve_footprints_batch`（类别/库/封装族/尺寸/pitch 硬过滤，批量返回 `resolution_id`；批量结果明确区分 `validated_symbol_default` 与 `indexed_candidate_scan`，无默认且无 selector 时转用单件 resolver）
- 缺件策略：仅使用有效 KiCad 库表中可解析的现有 symbol/footprint。AI 最多可提出一个已验证引脚语义的替代 symbol；原型号和该替代均无法解析时以 `component_library_resolution_failed` 失败。本版本不创建项目本地 symbol/footprint。
- `create_schematic`
- `batch_add_schematic_symbols`（调用方只提交 block row/order/member order/flow 语义；后端按 symbol 尺寸、动态行高和 1.27 mm 网格生成最终坐标；公开 `layout_policy`、`allow_auto_reflow`、`sheet_size_policy`，不接受最终坐标）
- `preflight_batch_symbol_layout`（不写入；返回 block 尺寸、建议拆行、越界项和每个阻塞 symbol 的结构化诊断）
- `add_schematic_symbol`（仅保留给带 typed intent 的 `PWR_FLAG`；物理 symbol 禁止调用方提交最终坐标）/ `delete_schematic_symbol`
- `add_standard_power_symbol`（支持 `anchor: <pin_mcp_ref>` 锚定与醒目的 preview-only 状态）/
  `batch_add_standard_power_symbols` / `batch_delete_schematic_symbols`
- `annotate_schematic` / `autoplace_schematic_fields`
- `apply_schematic_patch` / `apply_atomic_schematic_patch`（后者强制 snapshot SHA-256 CAS、UUID-backed `mcp_ref` target、request/operation ID 和原子 `changed_refs` receipt）
- `add_schematic_wire` / `add_schematic_net_label`（pin/wire anchor 自动计算网格坐标）/ `add_no_connect`
- `delete_schematic_objects`
- `edit_schematic_symbol_properties` / `set_schematic_field_position`
- `move_schematic_symbol` / `rotate_schematic_symbol`
- `validate_schematic_block_layout`（只读的 block 检查；返回 `create_schematic_block` 所需的正式
  `schematic_layout_receipt.v1`）
- `resolve_schematic_block_scope`（只读 UUID-bound rigid closure、boundary ports/nets 与 move safety）
- `create_schematic_block` / `create_schematic_block_from_scope` / `fit_block_frame`
  （完整 rigid scope group；支持 `title_only` / `frame` / `group_only`，写前运行 `preflight_presentation`）
- `layout_schematic_block` / `align_schematic_items` / `distribute_schematic_items`
- `move_schematic_block` / `reflow_schematic_blocks`（已接线分区的 UUID-bound 刚性平移与避障重排）
- `layout_and_route_functional_block`（显式 pin-side intent 的有界多端点正交布局布线）
- `layout_and_route_semantic_blocks`（自动消费冻结 semantic handoff，仅连接单框内重复 label net，并固定跨框端点）
- `apply_presentation_transaction`（批量 presentation mutation，一次 milestone 验证）
- `validate_existing_semantic_handoff` / `rebind_semantic_handoff` / `validate_and_publish_semantic_handoff`
  （拓扑指纹未变时可从旧 handoff 与 fresh object refs 创建新的不可变 rebind staging；generated publish
  会在推进 phase 前校验 generation attach 所需的全部 direct input bindings）
- `get_generation_phase_contract`（返回当前 phase 的 allowed APIs、required artifact kinds、
  闭合 artifact binding schema 与 token transition rules）
- `build_footprint_assignment`（library_contract 的唯一 producer：按 reference 行重验 resolution
  receipt 或为锁定封装新建 receipt，写出内联 receipt、`object.<Reference>` 与 generic 行的
  `footprint_assignment.v1`，返回可提交的 `library_contract_receipt` binding；phase gate 按公开 schema
  校验其内容）
- `refresh_library_contract_artifacts`（topology_write 之后的受控修复：绑定拓扑指纹不变、行与已放置
  符号一致时原地重写 footprint_assignment，重链 receipt，只丢弃 semantic_analysis 及之后的 receipt 并
  轮换 token）
- `build_topology_write_receipt`（校验 `topology_spec.v1`，生成 receipt，并直接返回可提交的
  `topology_write_receipt` / `topology_spec` hash bindings）
- `route_block_internal_nets`
- `add_no_connects_to_unused_pins`（在 topology_write 和最终 ERC 阶段调用，接受 pin `mcp_ref`）
- `prepare_connectivity_contract`、`commit_connectivity_gate`、`precheck_power_flags`、
  `close_power_flags`（完整 contract 仅以 path + SHA 准备一次；后续 gate 只传 receipt ID；只读
  precheck 在关闭前限定筛查 ERC power-driver 类并返回 `missing_power_flag_candidates`；同一 snapshot
  的 close 按 receipt ID 复用进程内 precheck 结果，snapshot 变化则重新检查，之后才推进 phase）
- `reopen_generation_phase` / `apply_safe_erc_fix`（仅受限地重开或修复 NC、typed PWR_FLAG、孤立电源符号；`fix` 按 `kind` 暴露闭合判别联合 schema）
- `get_tool_input_schema(api_id)`（返回当前部署进程实际注册的完整 input JSON Schema、稳定 schema
  SHA-256、服务版本与 build SHA；unknown API/schema 必须停止并报告，禁止靠失败调用探测）
- `pcb_generation_capabilities`
- `read_pcb_generation_graph`
- `create_pcb_generation_workspace`
- `create_pcb_generation_workspace_from_manual_update`
- `inspect_kicad_auto_records` / `clean_kicad_auto_records` / `reset_kicad_auto_history`
- `export_project_release`
- `apply_pcb_workspace_patch`
- `draw_pcb_workspace_board_outline`
- `create_pcb_workspace_gnd_zone`
- `update_pcb_workspace_zone` / `analyze_pcb_postfill`
- `inspect_pcb_generation_workspace` / `resume_pcb_generation_workspace` /
  `checkpoint_pcb_generation_workspace`
- `publish_pcb_generation_bundle` / `confirm_pcb_active_publication` /
  `publish_pcb_candidate_to_active`
- `plan_pcb_global_routes`

MCP 输入 schema 对 `power_flag_intent`、`apply_safe_erc_fix.fix`、pin/wire label anchor、generation
`output_artifacts[]` 和 required-pin 引用使用闭合的嵌套 JSON Schema；输入校验错误附带
`json_pointer`、`expected_fields`、`enum` 和 `expected_schema`，调用方不需要读取 Python 实现或用
dry-run 试探必填字段。

所有 MCP JSON 响应在 transport 边界递归移除 `null`、空数组、空字符串和清理后为空的对象
（schema-required 字段除外；保留 `false` 与 `0`）。默认模型响应不输出只供后端校验的完整
integrity/topology SHA，也不输出 `<integrity-ref>` 这类占位文本；完整值仍由显式 `full` 响应或后台
receipt 保留。普通 phase completion 的 artifact 只需提交 `kind + path`；服务端在 gate 时读取文件、
计算 SHA-256 并写入持久 receipt。调用方可选传入已知 SHA 作为并发/篡改校验，但不再需要手工计算。
时间戳只保存在 workflow/artifact 的完整后台记录中，compact/summary workflow 响应不返回时间戳。
- `plan_pcb_negotiated_routes` / `route_pcb_workspace_negotiated`
- `plan_pcb_signal_route` / `route_pcb_workspace_signal`
- `plan_pcb_multi_pad_route` / `route_pcb_workspace_net`
- `plan_pcb_special_routes` / `route_pcb_workspace_special`
- `plan_pcb_joint_displacement` / `repair_pcb_workspace_joint_displacement`
- `plan_pcb_multilayer_signal_route` / `route_pcb_workspace_multilayer_signal`
- `record_pcb_manual_copper_justification` / `list_pcb_manual_copper` / `apply_pcb_workspace_patch(manual_copper_id=...)`
- `add_pcb_workspace_board_outline_arc`
- `check_pcb_target_pad_connectivity`

写操作默认 dry-run，并返回统一 `PatchPlan` / `WriteResult`。apply 时会保存原文件、
重新读取、导出 before/after netlist、运行 ERC；声明保持拓扑的操作如果 fingerprint
变化会原子回滚。权威电气拓扑来自 `kicad-cli` 导出的 netlist；内置 S-expression
parser 负责对象读取、pin transform 和确定性 patch。

电气连接由 AI 明确写入 symbol、wire、label 和 no-connect；服务端不再编译完整
`symbols/connections/no_connects` 拓扑或持久化 topology `plan_id`。每次写入以 KiCad
netlist、ERC、static checks 和目标 pin 的 net membership 证明语义正确。`power:*` 虚拟符号
免 footprint，但仍须由明确的 wire/label 连接。

连接契约可选 `local_connection_requirements`：为 USB/差分对、按钮/RC 和其它关键局部网络声明至少两个
pin `mcp_ref`，并显式选择 `connectivity_mode`。`same_named_net` 接受 KiCad 权威 netlist 中的同名网络
成员关系（包括精确 pin-anchored label）；`direct_local_wires` 要求这些 pin 由物理导线连成一个几何连通
分量。无法满足所选模式的设计必须提供带 `reason` 的显式 waiver。

所有 generation verifier 的失败响应和持久化 receipt 都满足诊断闭包：只要
`status=failed`，至少存在非空 `failure_reasons`、`findings` 或 `provider_error`。结构化
`failure_reasons[]` 使用 `error_code`、`failure_type`（`schema` / `contract` / `netlist` /
`provider`）、`json_pointer`、`conflicting_path`、`expected`、`actual` 和
`suggested_correction`。例如 `ground_net` 同时出现在 `power_rails[2]` 时返回
`ground_net_power_rail_conflict`，并指向 `/ground_net` 与 `/power_rails/2`；调用方应先修正输入，
不得对同一 manifest 和 schematic hash 盲目重试。

`run_schematic_static_checks` 在 ERC 前直接阻断 `multiple_net_names`、`rail_merge` 和
`capacitor_pins_same_net`。`server_info` 使用 `kicad_auto_mcp_server_info.v2` 返回 build git SHA、
runtime capability schema 与当前进程实际注册的 tool names。后台 operation progress/cancel、跨请求
queue fence 和 trace spans 尚未实现，runtime contract 对这些字段明确返回 `false`，调用方不得推断支持。

普通写入默认只运行 fast candidate checks：符号/引脚结构、已验证的封装合同路径、连接意图、
网格和明显重叠，不运行完整 ERC。`validate_schematic_milestone` 仍只接受
`initial_topology`、`critical_repair`、`final_publish` 三类枚举，但 atomic topology 正常路径不再
调用 `initial_topology`：它在一个最终 snapshot 上依次执行离线 contract schema、全 block aggregate
connectivity 和 whole-contract workflow gate。`critical_repair` 只用于有界关键修复，最终发布使用
dedicated verifier。需要完整 before/after 比较的 milestone 写入会在原理图及其验证依赖未变化时
复用修改前的 baseline。同一 milestone 的重复调用也会复用结果。

任何新原理图生成必须先调用 `schematic_generation_preflight`。它只读取本地能力、KiCad/
工程格式、有效封装索引和确认队列。任一检查失败时返回 `next_action=stop`，且
`may_download_sources=false`、`may_parse_components=false`。

生成阶段和有界修复流程见 [sch-generation 技能](../skills/sch-generation/SKILL.md)。

原理图读取默认采用 artifact-backed compact-first：`collect_schematic_review_evidence` 默认只返回计数、
拓扑/检查状态摘要和后台 artifact；完整 topology fingerprint 与 evidence 只在显式 `full` 或后台 receipt
中保留。review runner 显式请求完整 evidence 并保存为 artifact。
其 `include_roundtrip=false` 默认不在 artifact 中重复保存 roundtrip stage 视图；该视图即使启用也只复用
同次收集的 netlist/ERC/static 结果，不会再次调用 KiCad CLI。独立的写后验证使用
`roundtrip_schematic`。

symbol/footprint library index 同样按 effective project、KiCad major 与
`library_index_hash` 做进程内复用。`library_index_status` 不再在命中时重读全部 library tables；库文件或
table 发生变化后，调用显式 `refresh_symbol_index` / `refresh_footprint_index` 使缓存失效并重建。
定位单个器件、网络或 violation 时使用带 snapshot hash 和条数上限的
`read_schematic_slice`，不要把完整 graph 注入模型上下文。

大结果 API（workflow inspection、phase contract、semantic presentation coverage、review evidence、
`roundtrip_schematic`、final verification 和 PCB mutation）统一接受
`response_profile=compact | summary | full` 与
`artifact_backed=true`。`compact` 是默认值；成功时不内联 receipt chain、UUID membership、完整
connectivity result、graph、labels、NC 或 netlist。失败时只返回前 `max_failure_items` 条去 UUID 的
诊断以及完整 artifact pointer。`full` 仅用于明确的本地 runner、调试或 artifact 重建。
默认成功预览不返回解析器生成的坐标；确定性布局、label anchor 与批量 placement 的坐标保存在 receipt
artifact 中，只有显式 `full`/定位读取或失败诊断才进入调用方上下文。

原理图批量写入 API（`batch_add_schematic_symbols`、`add_no_connects_to_unused_pins`）同样接受
`response_profile`，默认 `compact`：只返回 `counts`、before/after snapshot hash、gate 结论与
`artifact_id`；`plan.operations`、`changed_refs` 与每个 check 里的逐对象列表折叠成
`<key>_count`，完整 receipt 保留在 artifact 中。失败时额外保留前 3 条 findings/collisions 之类的
诊断和全部 `blocked_items`（上限 20 条）。

批量写入的 dry-run 校验不再需要重发 payload。`preflight_batch_symbol_layout` 与
`batch_add_schematic_symbols`、`batch_add_standard_power_symbols`、`batch_add_schematic_net_labels`、
`add_no_connects_to_unused_pins` 的 dry-run 成功后返回服务端签发的 `plan_id`（内容寻址，记录在
`.kicad-auto/write-plans/`）。apply 调用改传 `plan_id` 而不是重发 `symbols`/`labels`/`required_pins`：
服务端写入它自己校验过的那份 operations，并重新核对 plan 绑定的 snapshot hash。schematic 在期间
发生变化返回 `stale_write_plan`，同一 plan 第二次 apply 返回 `write_plan_already_applied`。
`request_id` 等写入自身的并发身份字段仍需照常提供。

PCB mutation 的 compact 返回额外包含 before/after board SHA、counts、acceptance/gate、patch/graph
artifact refs 和 active-board isolation audit，不内联完整 PCB graph、DRC、connectivity 或 workspace
manifest。artifact ref 保留 artifact ID、schema version、hash 和 workspace-relative path；完整内容由
`list_pcb_generation_artifacts` / `read_pcb_generation_artifact` 按 JSON Pointer 和条数上限读取。
`read_pcb_generation_graph` 同样默认只返回 snapshot/counts 和 graph artifact；后续使用
`read_pcb_generation_graph_slice` 按 reference、net name、object ID 或 object kind 做有界读取，并可用
`projection=footprint_pose_compact`（位姿）、`projection=placement_envelope_compact`（精确占位几何：
placed courtyard 多边形与 footprint keepout outline，不含 land pattern 的逐 pad 多边形）、
`exact_refs_only`、`include_pads`、`include_envelopes`、
`include_geometry` 和 `max_items_by_kind` 明确过滤语义。`projection` 的合法值现在写进 schema，不再只在
调用时校验。PCB mutation compact 返回的 `gate` 除 `drc_clean` 与计数外还带 `drc_violation_types`
逐类型计数，避免为了判断违规归属而回磁盘重读 response artifact。workspace artifact 使用
`list_pcb_generation_artifacts` / `read_pcb_generation_artifact` 按 artifact ID、JSON Pointer 和条数上限
读取 placement timing、DRC、soft constraint、patch、graph 和 checkpoint；compact ref 保留 artifact ID、
schema version、hash 与 workspace-relative path。`max_items` 只约束列表长度而非单项体积，因此
`read_pcb_generation_artifact` 另有字段投影：`fields` 只保留指定的顶层字段、`drop_fields` 去掉体积大的字段
（两者都同时作用于 pointer 命中的对象本身和数组的每个元素），字段名未知时用
`projection="field_names"` 拿到字段名与逐字段 JSON 字节数而不返回任何叶子内容。这样单个过大的
`component_blocks` 条目不必再落盘后用 `jq` 读。`plan_pcb_initial_layout` 在 workspace candidate 上返回
`pcb_layout_plan.v1` 的 `plan_id`，`layout_pcb_workspace` 只接收该 `plan_id`，由服务端验证 freshness 后重放
operations。所有 PCB apply 都只接收 planner 的 `plan_id` 与 apply 期参数，不接受规划参数、不重新求解。patch receipt 明确声明为
`patch_receipt.v3`，不再让消费者仅凭 `patch-*.json` 文件名猜测类型。

目标默认写入面是显式、可审计的 symbol/wire/label/no-connect 操作。compiled presentation-plan
接口（包括 `compile_schematic_presentation`）已从 MCP tool surface 和正常 generation 流程移除，
未被调用的一次性编译器实现也已删除。当前只使用有界的布局、重布线、frame 与
`apply_presentation_transaction` 接口；它们都必须维持 topology guard。

PCB generation 当前在隔离 candidate workspace 中支持普通与来源绑定 special-route candidate、
board 声明铜层上的 track、arc track、through/blind-buried/microvia、footprint move/rotate、bounded
joint repair、直线/曲线 `Edge.Cuts`、zone create/update/native fill 和 post-fill evidence。
zone fill 通过KiCad IPC explicit-zone refill 执行；没有该 provider 时 capability 会明确
返回 unsupported。每次 apply 都校验 workspace/active board freshness，保存后重新解析，运行 KiCad
DRC，并核对 active board hash 未变化。铜皮默认在 track routing 完成、选出 routed candidate 后作为
独立收尾 mutation 创建和填充，不进入普通 layout/routing 的 pre-fill 或 repair 反馈闭环。填充后读取
实际 `filled_polygon`，报告 island、pad membership、截面铜颈估计和采样回流路径；这些 evidence 不替代
场求解、热仿真或制造签核。曲线使用带 tolerance 的确定性 polygonization，analytic exact curve 和 3D
mechanical accessibility 仍显式 unsupported。

原理图到 PCB 的同步不由 MCP 执行。用户在 KiCad 中手动运行“从原理图更新 PCB”并保存后，使用
`create_pcb_generation_workspace_from_manual_update` 接收完成的 `.kicad_sch` 和手动更新后保存的
`.kicad_pcb` 和 fresh `sch_semantic_analysis_handoff.v1`，先校验 semantic artifact closure 与
topology fingerprint，再用 reference + pin/pad number + net 核对跨文件对应，最后创建隔离 candidate
并绑定全部输入 hash。若 presentation 只改变 schematic SHA 而 topology 不变，入口接受原 semantic core
与 `final_object_binding_receipt_path`，校验 receipt 的 handoff hash、最终 schematic hash、topology 和唯一
对象绑定，不要求重发 semantic core。缺 semantic handoff 时返回 `semantic_analysis_required`；partial
handoff 只开放其 coverage 明确列出的 scope。board-only 入口仍可使用
`create_pcb_generation_workspace`。layout tool 的 input schema 公开全部 `board_outline_source` 枚举，两个
通用 PCB patch tool 则按 `op` 公开完整 discriminated-union schema。`board_outline_source` 必须显式为
`existing_saved_edge_cuts`、`project_mechanical_spec`、`imported_enclosure_constraint` 或
`user_confirmed_dimensions`；该值只声明 provenance，板文件仍须已有闭合可用的 `Edge.Cuts`。省略时
返回 `needs_user` / `board_outline_source_missing`，不会仅因检测到 `Edge.Cuts` 而默认来源。

板子尺寸由用户决定，记录在项目旁的 `pcb-board-outline.json`，写入工具是 `record_pcb_board_outline_intent`。
有两种模式：`fixed` 是固定尺寸，板框 bbox 须在容差内相等；`max_envelope` 是最大尺寸，先在无板框的
情况下布局布线，最后画出的板框 bbox 不得超过上限。用户不确定时，由 AI 用
`check_pcb_board_outline_intent` 返回的 `suggestion` 推荐尺寸并询问用户，用户确认后记录。已记录的决定
可以在入口关闭 semantic `pcb.mechanical.board_outline` blocker。决定里的 `mounting_holes` 按位号把安装孔
钉在某个板框角的内缩处或显式坐标上，并写明钻孔或焊盘尺寸；`draw_pcb_workspace_board_outline` 在同一事务里
放置并锁定它们，孔被移动、缺失或尺寸不符时判定为 `mounting_hole_mismatch`。超限的板框在绘制时直接拒绝；
发布在没有决定或板框违反决定时 fail closed。

`inspect_kicad_auto_records` 和 `clean_kicad_auto_records` 用于查看和清除旧运行记录。清理默认
`dry_run=true`，默认只选中 staging/workspace 等临时记录；显式包含 published history 时仍保留 active
generation closure、绑定它的 schematic review，以及 sources、confirmations、waivers、profiles 和
design-data。
如果旧 `state.json` 的 active 指针本身也需要清除，使用 `reset_kicad_auto_history`。它会先把 active
generation 中的 project spec、semantic manifest、constraint/source refs、footprint/parameter/object
语义 artifacts 按 hash 验证后复制到 `.kicad-auto/design-data/detached-<generation-id>/`，再解除 active
run 指针并清除 generation/review 历史；缺少可保留语义或 hash 不匹配时 fail closed。

`export_project_release` 把完成的项目发布进其公开仓库的一个 checkout，不带本地 Git 历史：只读 `HEAD`
已提交的内容（要发布的文件与 `HEAD` 不同时以 `release_source_dirty` 拒绝），按白名单选文件——KiCad
工程文件和子图、它们经 `${KIPRJMOD}` 引用的库和 3D 模型、`export_project_sources` 导出的 sources、
根目录 README/LICENSE。其余已跟踪路径（prompt、运行笔记、generation 报告、kicad-auto 附属文件、手放的
sources）列在 `excluded` 里，除非写进 `include`；`exclude` 可剔除已选中的路径（例如有 URL 但不该公开的 source）。目标保留它的点路径（`.git`、`.github/`、`.gitignore`），
项目没有 LICENSE 时也保留目标的；其余文件与导出一致，目标有未提交改动时以 `release_target_dirty`
拒绝。`mode="stealth"` 还会删除隐藏的 `kicad_auto_*` 属性、`.kicad_pro` 的 `kicad_auto` 键、kicad-auto
的 generator 名和 `.kicad_dru` 规则名，结果树里仍有任何 kicad-auto 字样时拒绝应用
（`release_trace_remaining`）；stealth 文件不能再交回 kicad-auto 使用。工具从不提交或推送。
临时措施：工作区跑 KiCad 10.99 nightly、发布物用 KiCad 10.0 打开期间，所有发布的 KiCad 文件都写成
10.0 格式（`app/release_kicad10.py`；10.0 无法表达的结构以 `release_format_unsupported` 拒绝）。
KiCad 11 发布后删除这一步。

router 从 pad UUID 构造 deterministic cardinal-grid A*，并可显式启用带整段碰撞检查的 45 度
octilinear move；按 track width + clearance 膨胀异网 pad/track/via/keepout。两端 multilayer API 可显式
选择 board 铜层和 through/blind-buried/microvia。多 pad ordinary net 可使用
确定性 Euclidean MST 或基于真实 obstacle-aware pair route cost 的 spanning tree，在临时板上逐边规划，
全部成功后才作为一个 workspace patch 原子提交。apply 后另存 straight-track/through-via 铜连通性
evidence。

`plan_pcb_global_routes` 为调用方明确选择的普通信号网提供只读的快速全局规划：在 coarse
`F.Cu/B.Cu` grid 上使用确定性的 PathFinder-style negotiated congestion，返回每个 MST connection 的
corridor、拥塞热点和 detailed-route 顺序。`plan_pcb_negotiated_routes` 会把这些 corridor 编译为详细
A* 的 soft guide，记录 node/edge/via resource occupancy，并在隔离临时候选中按 blocking dependency
closure 调整 net order、累积 detailed history cost、执行有界 rip-up/reroute。只有整组网络都成功才返回一个 exact-ID removals +
新增铜的原子 operation set；`route_pcb_workspace_negotiated` 再通过 workspace transaction 一次提交、
保存重读、运行 DRC 并逐 net 保存 connectivity evidence。已有铜只允许通过调用方显式提供的 UUID-backed
track/via ID 删除，不按 net 名模糊 rip-up。

normalized coarse capacity 仍是 layout/routability 估计，不是精确通道宽度证明。special router 使用
来源绑定 profile 和 post-route constraint validation，不冒充 field-solver proof 或自动蛇形综合。反馈驱动的局部
trust-region displacement 会冻结 hard lock/anchor、按精确 UUID 释放 incident copper，并把 move 与完整
affected-net reroute 作为一个 workspace patch 提交。项目不接入 Freerouting、
KiCadRoutingTools 或其它第三方 autorouter candidate provider；routing runtime 和路线图保持自研闭环。

## 工具集 profile

profile 有 `all`（默认）、`sch`、`pcb`、`sch-review` 和 `pcb-review`。这里不列数量，因为每加一个 tool
都会变：`kicad-auto-mcp --list-profiles` 从运行时注册表输出每个 profile 的 tool 名单，`server_info`
报告当前 profile 的数量。`--profile` 让进程只注册一条流程需要的 tool：

```bash
uv run kicad-auto-mcp --profile sch
```

环境变量 `KICAD_AUTO_MCP_PROFILE` 等价，`--profile` 优先。`--list-profiles` 输出每个 profile 的
完整 tool 名单。**一个会话只注册一个 profile**；同时注册多个会让 client 拿到并集，等于没裁剪。

在此之上，`begin_schematic_generation_workflow` 之后的每个 phase 只暴露该 phase 的
`allowed_api_ids`，并发出 `notifications/tools/list_changed`；单 phase 可见规模降到 20--33 个
tool（2.4k--10.4k tokens）。可见性是上下文优化，服务端 gate 才是权威：忽略该通知的客户端调用越权
tool 会拿到 `tool_not_allowed_in_phase` 结构化拒绝。完整设计见 `docs/mcp-toolsets.md`。

## 运行

```bash
uv sync
uv run kicad-auto-mcp
```

PCB 布线 tool 还需要仓库根目录 Cargo workspace 的 release 构建（`routing-engine` 与 `routing-review`）：

```bash
cargo build --release   # 在仓库根目录
```

服务沿安装路径向上查找 workspace 的 `target/release/`；二进制在别处时，设置
`KICAD_AUTO_ROUTING_ENGINE_BIN` / `KICAD_AUTO_ROUTING_REVIEW_BIN`。

Codex 配置示例：

```toml
[mcp_servers.kicad-auto]
command = "sh"
args = ["-lc", "cd \"$KICAD_AUTO_REPO/kicad-auto-mcp\" && exec uv run kicad-auto-mcp --profile sch"]
env = { KICAD_AUTO_REPO = "/absolute/path/to/kicad-auto" }
```

Set `KICAD_AUTO_REPO` to the local clone path. Do not commit a machine-specific path.

Claude Code 通过仓库根的 `.mcp.json` 自动发现本服务，无需额外配置：

```json
{
  "mcpServers": {
    "kicad-auto": {
      "command": "uv",
      "args": ["run", "--frozen", "--directory", "./kicad-auto-mcp", "kicad-auto-mcp"]
    }
  }
}
```

仓库提交的 `.mcp.json` 保持默认 `all` profile。要按流程裁剪，在 `args` 末尾追加
`"--profile", "sch"`（或 `pcb` / `sch-review` / `pcb-review`）并重启会话。Claude Code 自身对 MCP
tool 已做延迟 schema 加载，所以 profile 分片在该客户端上的收益小于在 Codex 上的收益。

服务以仓库根为工作目录启动，因此这里用相对路径 `./kicad-auto-mcp`，文件本身不含机器相关路径，
可以安全提交。首次在某台机器上打开项目时，Claude Code 会要求确认是否信任该 project-scoped
server；确认后重启会话即可看到工具。

Claude Code 侧的 skill 需要单独软链接到 `~/.claude/skills/`，仓库不自动完成这一步：

```bash
for s in /path/to/kicad-auto/skills/*/; do ln -sfn "$s" ~/.claude/skills/"$(basename "$s")"; done
```

### 平面扇出与普通信号布线

在工作区完成特殊网络布线后，运行 `kicad-auto-mcp route-copper WORKSPACE`，把仍有断点的电源和地接到各自的覆铜。若要接着布普通信号，传入 `--signals ordinary.json`，文件使用 `plan_pcb_negotiated_routes` 的参数，例如 `{"nets":["SCL","SDA"],"selected_layers":["F.Cu","B.Cu"]}`。命令保存覆铜，按网比较 KiCad 的未连接数，并补查新走线切开的覆铜。结果中的 `board_connected` 表示整板连通。

### MCP 断开后的 CLI 回退

客户端在运行中途丢失 MCP 连接时，用 `kicad-auto-mcp call` 继续调用，不要自写 import
`kicad_auto_mcp.server` 的脚本：

```bash
uv run --frozen --directory "$KICAD_AUTO_REPO/kicad-auto-mcp" kicad-auto-mcp call list_schematic_refs --json args.json --expect-build 8d99f92
```

调用经过与 stdio client 相同的 `tools/call` 处理：输入 schema 校验、workflow phase gate（从
`--workflow-schematic` 或参数里的 `schematic_path` 读取磁盘上的 phase）、响应压缩和 output
schema 校验。`--json` 接受文件、`-`（stdin）或以 `{` 开头的内联 JSON，缺省为 `{}`。stdout 输出一个
`kicad_auto_mcp_cli_call.v2` envelope，其中 `arguments` 保存 JSON 解析后的请求参数，`build` 记录实际执行的 `git_sha`、`dirty` 与 `dirty_paths`
（只看 `kicad-auto-mcp/src`、依赖锁、`routing-engine` 与 `routing-review` 源码）；`--out FILE` 另存一份。
`--expect-build SHA`（或 `KICAD_AUTO_MCP_EXPECT_BUILD`）在执行源码与该 build 不同时拒绝运行，
exit 3；`--allow-dirty` 放行并把差异记进 `build.differing_paths`。其余 exit：0 成功，1 tool 报错，
2 参数无法读取。MCP server 自身也在启动时固定 build 身份，`server_info` 的 `build_git_sha` /
`build_dirty` 描述进程加载的代码，而不是之后移动过的 HEAD。

每次 `call` 都向 `<project>/.kicad-auto/run-logs/<session>.jsonl` 追加一行
`kicad_auto_mcp_cli_run_log.v1` 记录：`tool`、`started_at`、`duration_ms`、`build_git_sha` /
`build_dirty`、`is_error`（含 `error_code`）、`exit_status`、参数的 `args_sha256`（只存 hash，不存参数）
和 envelope 的 `output_path`。project 取参数中 `project_path` / `project_root` / `schematic_path` /
`board_path` / `pcb_path`（再到 `--workflow-schematic`）的第一个路径所在的最近 `*.kicad_pro` 目录，
`.kicad-auto` 内的 workspace 路径归到其外层项目；都没有时写 `~/.kicad-auto/run-logs`。session
名取 `--session`、`KICAD_AUTO_MCP_SESSION_ID`，再缺省为 UTC 日期。未给 `--out` 时 envelope 写到
`run-logs/<session>/<UTC 时间>-<tool>.json`。`--no-run-log` 或 `KICAD_AUTO_MCP_RUN_LOG=off` 同时关闭
记录和缺省 envelope 文件；日志写入失败只在 stderr 报警，不改变 exit。

从根 `.kicad_sch` 读取或审查整棵层次原理图。`read_schematic_graph` 列出各个页实例，
可将其 `sheet_path` 或 `name_path` 传给 `read_schematic_slice` 的 `sheet` 范围来读取单页。
完整图提供页端口、总线段、入口、别名和声明的成员。共用子图的位号和单元号按实例解析。
跨页连接和总线成员的实际连通性取自 KiCad 根图网表。审查快照覆盖全部引用的图纸文件。
原理图创建和几何编辑每次作用于一个物理文件。

## 环境变量

| 变量 | 作用 |
| --- | --- |
| `KICAD_AUTO_MCP_PROFILE` | 注册哪个 tool profile；`--profile` 优先。 |
| `KICAD_AUTO_MCP_EXPECT_BUILD` | `kicad-auto-mcp call` 的 `--expect-build` 缺省值。 |
| `KICAD_AUTO_MCP_GIT_SHA` | 覆盖 `server_info` / CLI envelope 报告的 build SHA（非 git 部署用）。 |
| `KICAD_AUTO_MCP_SESSION_ID` | 客户端会话标识，原样写进本地 profiling 记录的 `client_session_id`。一个 server 进程服务多个 agent 会话，`server_session_id` 分不开它们。也是 `kicad-auto-mcp call` run log 的缺省 session 名。 |
| `KICAD_AUTO_MCP_RUN_LOG` | 设为 `off` 时 `kicad-auto-mcp call` 不写 run log 与缺省 envelope 文件。 |
| `KICAD_AUTO_MCP_RUN_LOG_DIR` | 参数里没有项目路径时 run log 的目录，默认 `~/.kicad-auto/run-logs`。 |
| `KICAD_AUTO_LIBRARY_INDEX_CACHE` | 跨进程库索引缓存目录，默认 `~/.kicad-auto/cache/library-index`；设为 `off`（或空）关闭。 |
| `KICAD_AUTO_GLOBAL_LIBRARY_ROOT` | 全局元件库根目录，默认 `~/.kicad-auto/library`。 |
| `KICAD_AUTO_ROUTING_ENGINE_BIN` / `KICAD_AUTO_ROUTING_REVIEW_BIN` | 布线引擎与铜皮检查器二进制路径，缺省沿安装路径向上查找各自 crate 的 `target/{release,debug}`。 |
| `KICAD_AUTO_GLOBAL_LIBRARY_CONFIG` | 全局元件库配置文件，默认包内 `resources/global-library.json`。 |
| `KICAD_SYMBOL_DIR` / `KICAD_FOOTPRINT_DIR` | 未配置 KiCad 库表时的磁盘回退根目录。 |

库索引缓存按「有效库表 + 各符号库文件 mtime + 各 `.pretty` 目录 mtime」验证，因此新增/删除/替换
封装会自动失效。它看不到就地重写的 `.kicad_mod`——那种情况用 `refresh_footprint_index` 清除。
索引里还带上了每个封装的 `descr`/`tags` 与每个符号的 `ki_keywords`/描述（KiCad 8+ 的
`Description`，旧版 `ki_description`）、默认 Footprint、`ki_fp_filters` 和引脚名，所以
`search_footprints` / `search_symbols` 能匹配库 ID 里根本不存在的描述性词（`tactile`、`6mm`、`SOT-23-5`、`FLG`）。
缓存格式为 `kicad_auto_library_index.v2`；旧的 v1 缓存文件不会被复用，首次使用时自动重建。
