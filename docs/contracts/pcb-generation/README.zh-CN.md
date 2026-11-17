# PCB generation contracts

[English](README.md)

本目录保存 `pcb generation` 的可执行契约。

- `adapter-contract.md`: KiCad mutation、round-trip、对象重绑定和发布边界。
- `schemas/common.v1.schema.json`: 公共 artifact、对象引用和 hash 定义。
- `schemas/pcb_graph.v1.schema.json`: PCB 文件事实、分角色 footprint envelope、精确 polygon、状态和 provenance。
- `schemas/pcb_generation_input.v2.schema.json`: generation 输入 closure，以及 placement-facing 的
  board boundary、required components、component-local geometry、source pose、netlist、safe-center
 hints、rotation codes、resolved placement constraints 和 previous checker context。
- `schemas/power_tree.v1.schema.json`: direction-aware source/sink rails, decoupling ownership,
  independent same-voltage domains, evidence, and forbidden bridges. It is carried optionally by
  `pcb_generation_input.v2` and must be validated before placement or routing consumes power nets.
- `schemas/netclass.v1.schema.json`: netclass 及字段来源。
- `schemas/placement_candidate.v1.schema.json`: placement 候选和 legalization 结果。
- `schemas/placement_receipt.v2.schema.json`: placement 的 compact conversational receipt；完整 candidate、constraints、acceptance 和 DRC 只通过 artifact ref + JSON Pointer 读取。
- `schemas/placement_constraints.v1.schema.json`: UUID/evidence-backed antenna edge、relative placement、
  functional block 和 semantic compiler diagnostics；workspace 另保存 hash-bound `placement-constraints.json`。
- `schemas/pcb_board_constraints.v1.schema.json`: routing 使用的 Edge.Cuts 外轮廓（可在 routing 完成后生成）、
  cutouts、keepouts、天线/语义禁布区和不可放宽的板边铜间距；无 outline 时使用 bounded pre-board search window，
  workspace 另保存 hash-bound `board_constraints.json`。
- `schemas/routing_context.v1.schema.json`: structured-first routing 上下文。
- `schemas/route_candidate.v1.schema.json`: route geometry、规则、指标和搜索结果。
- `schemas/pcb_layout_feedback.v1.schema.json`: 粗规划的 channel overflow、pad escape 与 blocking
  cluster（超用格子成簇，附围成它的 footprint）编译出的局部布局修复输入。
- `schemas/pcb_local_displacement_plan.v1.schema.json`: trust-region footprint displacement、
  incident-net copper closure 和受影响普通网络的 reroute 输入。
- `schemas/pcb_joint_displacement_plan.v1.schema.json`: 多 footprint 联合平移、旋转和位置交换候选。
- `schemas/pcb_placement_repair_loop.v1.schema.json`: congestion 驱动的多轮 displacement、
  blocking-cluster 升级、no-improvement 判定和 best snapshot 回滚结果。
- `schemas/style_profile.v1.schema.json`: 版本化设计意图 profile；只接受
  `routing_factor_registry.v1` 中已注册的有界因子，hard constraint 不允许出现。
- `schemas/pcb_route_quality.v1.schema.json`: routed candidate 的整板指标、评分项和
  带 `maps_to` 因子映射的 review reason。
- `schemas/pcb_diff_pair_quality.v1.schema.json`: 差分对的识别分级（declared / netclass /
  name_convention）、被排除的电源/平面网络及原因、skew、耦合与非耦合长度、间距统计、via/层/拐点
  对称性，以及只有 declared 容差才能阻断的 review item。
- `schemas/special_routing_profile.v1.schema.json`: 差分、等长、阻抗、RF、clock、敏感模拟和高电流
  routing 的来源绑定约束。
- `schemas/special_routing_profile.v2.schema.json`: 在 v1 专用约束基础上，为多焊盘差分对声明
  一一对应的 `pair_nodes`、N-1 条匹配 `pair_legs`，以及 `pair_ends`（量长度和 skew 的两端节点；腿有分支时必填）；可选 `topology` block 进一步声明
  `fanout_waypoints`、`layer_handoffs`、`via_reservations`、`route_waypoints` 和每条 leg 的层约束；
  `route_waypoints` 支持 `hard`/`hint`/`candidate`，拓扑搜索最多保留 3 个成功候选；
  `coupled_regions`/`escape_regions` 统一 planner/evaluator 的耦合范围语义。启用该 block 后，fanout、via site、
  分层 trunk 作为一个候选状态联合搜索，并在后续 leg 失败时有界回溯前面的候选。topology 的层字段可用板上任意
  非平面 signal 铜层（含内层），平面层以 `PlaneLayerReservedError` 拒绝；via reservation 的两端层决定 via 类别。
  只在 neck 宽度下可行的 hop 仅在 escape 区（`escape_regions` 与 pair 自身焊盘的 `escape_radius_mm`）内收窄到
  `minimum_track_width_mm`，区外按全宽重解，并在 `routing.necked_spans` 中报告。
- `schemas/pcb_postfill_analysis.v2.schema.json`: filled polygon、island、铜颈、pad 覆盖和采样回流路径证据。
- `schemas/pcb_generation_workspace_status.v1.schema.json`: workspace freshness、resume、checkpoint 和发布状态。
- `schemas/sch_review_gate_override.v3.schema.json`: 对 exact-hash 原理图/review 的用户确认记录；只覆盖 `semantic.design_intent` 的 preflight gap（worker 结果 failed/partial/unknown，或用户经 `decline-preflight` 显式跳过），`scope.semantic_gaps` 逐项列出，`reason` 逐字保存用户原话，不修改原 review。`inputs.equivalence_basis` 记录 review 与当前原理图是字节相同（`exact`）还是仅版面不同（`electrical_projection`），或只新增了不接网络的机械元件（`mechanical_additions`）。
- `schemas/pcb_manual_copper_justification.v1.schema.json`：手工铜皮的理由记录（routing.md "Manual copper"）：从 plan store 复制的失败 plan、每个更便宜的阶梯步骤、几何事实及其渲染图、理由和判断；`apply_pcb_workspace_patch(manual_copper_id)` 只接受落在它的网络、`region_mm` 以内的 track、arc 和 via，并一律写成 locked。
- `schemas/graph_patch.v1.schema.json`: 受控 mutation intent。
- `schemas/patch_receipt.v2.schema.json`: workspace transaction receipt；明确 base snapshot、preconditions、影响对象、风险和 required rechecks。
- `schemas/pcb_layout_plan.v1.schema.json`: hash-bound placement plan；apply 只校验参数/hash 并重放 operations。
- `schemas/pcb_generation_operation.v1.schema.json`: durable operation status、progress、timeout/cancel 和 abort receipt。
- `schemas/pcb_generation_artifact_list.v1.schema.json` / `schemas/pcb_generation_artifact_read.v1.schema.json`：scoped artifact inventory 与 JSON Pointer read envelope。
- `schemas/board_snapshot.v1.schema.json`: immutable board checkpoint。
- `schemas/pcb_generation_bundle.v2.schema.json`: generation 发布 bundle 和 gate。

PCB generation 的 placement apply 必须传入 dry-run 产生的 `plan_id`、`expected_base_board_sha256` 和
`expected_constraints_sha256`；缺少 plan 或 hash 时不得把 apply 重新解释为一次新的 legalization。workspace
manifest 会以 hash 绑定 `pcb_layout_plan.v1`；apply 在读取 plan 后还会校验该绑定，plan 文件被替换或编辑时
fail closed。workspace
中所有 JSON artifact 通过 `list_pcb_generation_artifacts` / `read_pcb_generation_artifact` 按
`artifact_id + JSON Pointer + max_items` 有界读取；compact receipt 至少保留 artifact id、schema version、
hash 和 workspace-relative path。`checkpoint_pcb_generation_workspace` 没有 hash-bound review evidence 时将
`review_vector_status` 设为 `unknown`，计数使用 null，不使用全零代表尚未检查。

这些 schema 当前固定 major version v1。实现尚未依赖的字段可以在 minor version 中以 optional 形式
增加；对象身份、gate、字段语义或 mutation operation 的不兼容变化必须升 major。
