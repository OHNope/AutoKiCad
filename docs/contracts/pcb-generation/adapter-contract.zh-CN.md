# PCB generation Adapter capability contract v1

[English](adapter-contract.md)

本文定义 `pcb generation` 执行器与 KiCad 文件/API/MCP 实现之间的边界。Adapter 负责把经过验证的
结构化意图转换为 KiCad mutation，并证明 mutation 经过 round-trip 后仍可定位、可复查、可回滚。
AI、GA、A* 和 placement 算法不得绕过 Adapter 直接修改 active `.kicad_pcb`。

## Capability discovery

Adapter 启动时必须返回版本化 capability manifest，至少包含：

- `adapter_version`、KiCad 版本、执行模式 `headless | ipc`。
- 支持的输入 PCB 版本和层类型。
- 支持的 `graph_patch.v1` operation 及每项的 `dry_run`、事务和 round-trip 能力。
- zone fill、DRC、render、connectivity extraction 和对象重新绑定能力。
- 已知 unsupported feature 和限制，不允许用工具存在或进程成功代替 capability claim。

runner 应按 milestone 编译 required capability。缺少 required capability 时返回 `unsupported`，不得
自动退回 raw S-expression 全文重写。局部 raw fallback 只能作为已注册、可测试的 Adapter operation。

## M0 required capabilities

内部 M0 必须具备：

1. 读取并规范化 board、project rules、footprint、pad、net、track、arc、via、zone、keepout 和板框。
2. 对 board、footprint、pad、net 和铜对象生成稳定 `object_ref_id`，并在保存重开后报告
   `bound | missing | ambiguous`。
3. 在隔离候选副本中执行 `add_track`、`remove_track`、`add_via`、`remove_via`。
4. 保存、重新打开、重新解析、生成新 `pcb_graph.v1` 和 board hash。
5. 运行 KiCad DRC，保存原始报告并归一化 violation；运行确定性铜连通性/未布线检查。
6. 在 mutation 前后验证 active board hash 不变，并能原子发布选中的 candidate snapshot。

M0 不要求 `move_footprint`、zone mutation 或 zone fill，但 capability manifest 必须明确返回不支持，
不能静默忽略对应 operation。

当前项目 Adapter 已在内部 M0 之上实现一组受限机械/铜皮能力：`add_board_outline` 只接受闭合直线
多边形并生成 UUID-backed `Edge.Cuts` 线段，`remove_board_edge` 只按精确 UUID 删除；`add_zone` 和
`remove_zone` 支持 `F.Cu` / `B.Cu`，`fill_zones` 必须调用 KiCad IPC explicit-zone refill 后重开。
若运行环境没有支持明确区域填充的 KiCad IPC provider，capability 必须把 `zone_fill` 标为
`unsupported`。当前只抽取 filled polygon 是否存在及数量，不宣称具备孤岛、最小铜颈、thermal、
回流路径或高级 zone connectivity review；这些能力是后置可选检查，不再阻断普通 Public MVP。

布线完成后，可在 `apply_pcb_workspace_patch` 中传入
`{"op":"fill_zones","arguments":{"teardrops":true}}`，为有网络的焊盘和过孔启用 KiCad 原生泪滴。
传入 `false` 会关闭这些泪滴，两种操作都保留各对象已有的形状参数。单独调用 `fill_zones`
沿用板上设置。不同线宽交界处的泪滴由 KiCad 项目设置控制。没有覆铜区的板也可以生成泪滴。

KiCad 根据候选板的走线、实际覆铜和项目间距规则重新生成轮廓。适配器按当前区域 ID 回填，保存后重开，
核对用户覆铜区的 UUID 和派生区域的数量。`detail.zone_fill.teardrop_count` 是铜层上的泪滴数，
`filled_teardrop_count` 是其中已写入填充铜的数量。显式开关泪滴必须通过最终 DRC，新增阻断错误
或任一网络的开路数增加都会阻止提交。

## 人工 schematic-to-board 交接

Adapter 和 MCP 不提供 `sch2pcb`、`sync_schematic_to_board` 或等价写入工具。该步骤固定由用户在 KiCad
中手动执行并保存，原因是更新范围、冲突处理、footprint 变更和已有布局保留策略需要人工判断。

1. 人工更新前要求已发布的 `sch_review.v1` 满足 `status=pass`、
   `sch2pcb_allowed=true` 和 required check coverage 100%，且绑定输入保持新鲜。该条由
   `create_pcb_generation_workspace_from_manual_update` 强制执行：必须传入 `sch_review_path`，且 review
   必须仍对当前 `.kicad_sch` 有效。`gate_result.input_hashes.schematic` 等于当前 hash 时直接有效；不等时，
   入口把 review 目录中的 `schematic_projection.json`（hash 见 `input_hashes.schematic_projection`）与当前
   原理图的投影比较。结构或语义 worker 读取的字段变化需要重新审查。版面或仅确定性检查读取的字段变化会重跑确定性检查。ERC 豁免绑定 ERC 读取字段的指纹。BOM 或位置文件属性修改后，先 rebase 工作区同步候选板封装，再运行 pcb-review，最后发布。只新增不接任何网络的元件（无 pin 的 `Mechanical:MountingHole`：不产生网络节点，
   既有元件逐字段不变，新增 libpart 无 pin）同样不算电路改动，按相同的确定性检查放行，依据记为
   `mechanical_additions` 并列出新增参考号；带焊盘 pin 的 `MountingHole_Pad` 仍是电路改动。语义 handoff
   在核心绑定最终原理图且唯一改动就是这些新增 symbol 时保持新鲜
   （`freshness_basis="semantic_core_plus_mechanical_additions"`）。其余只改版面的情况由 handoff 自身的
   `schematic_projection.json` 证明电路未变，入口自动把语义对象绑定到当前 snapshot
   （`freshness_basis="field_projection"`），不需要 final object binding receipt 或 rebind。修改既有无引脚机械件的字段后，需重绑语义 handoff，更新对象引用和封装契约。
   门控在 `mechanical_revisions` 中记录字段前后值，并在包含 KiCad round-trip 的确定性检查通过后放行。
   从项目规则解析出的网络类不影响原理图新鲜度。放行依据（`exact`、`field_projection`、`mechanical_additions` 或 `mechanical_revisions`）写入 workspace 的
   `input_closure.json` 的 `sch_review_equivalence`。缺 review 返回 `sch_review_required`。
   只有用户明确确认时，`confirm_sch_review_gate_override` 才可针对唯一一种失败记录独立的
   `sch_review_gate_override.v3`：完整覆盖率下唯一未通过检查为 `semantic.design_intent`，且所有阻塞项都
   来自 semantic preflight scope——worker 结果 failed/partial/unknown（无结论），或由
   `sch-review --stage decline-preflight` 记录的用户显式跳过（`preflight_decline.v1`，逐字保存用户原话，
   不伪造 worker 结果）。阻塞项按 review_id 与 preflight 结果/decline 的结构对应判定，不比对文案。
   该 API 要求当前 schematic 与 review 的 expected SHA-256，并拒绝 ERC/static/library/grid/netlist/
   round-trip 失败、已有结论的 semantic finding、未解决确认或其它 gate failure。跳过记录同时进入
   sch_review 的 `preflight_declines` 与 `residual_risks`，pcb-review 也把 override 作为 residual risk
   报告，不当作静默通过。
   原理图在 review 之后被修改时，override 同样要求上述投影等价，不接受用户口头担保。原 review 不被改写；
   override 路径/hash 进入 workspace input closure，之后被替换即视为 stale。
2. 用户保存 `.kicad_pcb` 后，Adapter 只把它作为 existing board 创建隔离 workspace，不回放或猜测
   GUI 中采用的更新选项。优先使用 verified manual-update entry，同时绑定当前 `.kicad_sch` hash；
   后续每次 mutation 都复查该 hash，原理图变化后 workspace 立即 stale。
3. MCP 能从 PCB 文件识别 footprint UUID/reference、pad UUID/number、net 和铜对象。跨文件核对使用
   schematic reference + pin number 对应 PCB reference + pad number，并比较 net；missing、duplicate 或
   ambiguous 映射必须阻断 generation。
4. workspace 创建只证明 PCB 文件可解析、candidate 与 active hash 已绑定且 active 未被修改，不证明
   人工同步本身完整。同步完整性必须由单独的输入 closure / correspondence check 记录。
5. 人工更新后如果再次修改 schematic，旧 PCB 与 workspace 都视为 stale，必须重新人工更新并创建
   新 workspace。
6. 对没有旧 generation/review bundle 的 imported schematic，先运行独立 `sch-semantic-analysis` 并
   发布绑定当前 schematic hash 的 semantic handoff，再允许用户手动更新 PCB。workspace entry 同时
   验证 handoff freshness 与当前 netlist/PCB graph 的 reference + pin/pad + net correspondence。缺少
   fresh semantic handoff 时返回 `semantic_analysis_required`，不得直接开放 routing；partial handoff
   只开放其 coverage 明确列出的 structural/semantic scope，并保留 functional-block、
   decoupling-service、constraint provenance、mechanical intent、special-net classification 和
   confirmation 的 degraded/blocked 结论。
7. 对尚未定义 `Edge.Cuts` 的 imported PCB，提供独立的 `preboard_relative_placement` workspace
   entry。该 entry 必须绑定 fresh semantic handoff、当前 schematic/PCB correspondence 和 active
   board hash；partial semantic coverage 可以进入相对布局，但不得伪装为 `pcb_ready` 或 release
   closure。pre-board global placement 只能写 isolated candidate，并将机械 containment、edge
   access、antenna proof 和 board-outline provenance 留给后续 board-aware 阶段。

## Public MVP required capabilities

对外 `pcb generation MVP` 在 M0 上增加：

1. `move_footprint`、`rotate_footprint`，保持 reference、path、pad/net 和 lock state 可追踪。
2. placement legalization 所需的板框、courtyard、keepout、机械锁定和 layer-side 几何查询。
   但 imported PCB 的 pre-board relative displacement 可在没有 `Edge.Cuts` 时运行：此模式只
   跳过机械 containment/edge-access，仍必须执行 courtyard/Fab/pad envelope 碰撞、footprint
   keepout、锁定/anchor 冻结和语义 relative constraint；不得把临时搜索窗口当作板框。
   `functional_block.anchor_object_ref` 是 block 内部的语义参考对象，不等同于 PCB mechanical
   lock；只有 graph 中已有 locked/edge-anchor 事实才能冻结其位置。
3. 在 routed candidate 选定后支持 `add_zone`、`remove_zone`、`fill_zones`；`update_zone` 可后置。
4. 区分 zone outline、实际 filled polygons 和 fill freshness。
5. fill 后保存重开并运行实际 KiCad DRC；明确 zone pad connectivity 只有在 provider 可靠时才作为
   required check。island、最小铜颈、thermal、GND stitching 和 return path 默认是 optional/unknown。
6. placement/track mutation 不触发 fill。只有 routed candidate 选定后的 zone mutation 才 fill、重建
   graph 并运行后置 required checks。

## Extended generation capability

2026-07-26 起，Adapter 在 Public MVP 上增加以下 fail-closed capability：

1. 生命周期 API 必须分别处理 inspect/resume、immutable checkpoint、generation bundle publish 和
   active-board publish。active publish 不是普通 workspace mutation，必须要求 release-granting PCB
   review、candidate/active hash CAS、持久化 confirmation ID、可恢复备份以及 post-publish round-trip/DRC。
   两个 publish 入口都消费 `pcb_review.v1`：release 由 `gate_result.status="pass"` 加
   `gate_result.release_allowed=true` 授予（历史 `release_ready` 作为别名保留），且
   `gate_result.input_hashes.board` 必须与 `expected_candidate_sha256` 相等。review manifest 没有记录
   board hash，或记录的是另一块板时，publish 必须在任何写入前 fail closed——review 通过本身不能
   代替"review 的就是这块候选板"的证明。candidate 重算的依赖指纹（板子、`.kicad_pro` 的
   `net_settings`/`board.design_settings` 加 `.kicad_dru` 的规则、语义交接、`signal_paths`、叠层，以及
   审查策略摘要）必须等于 review 的 `gate_result.dependencies`，否则同样在写入前以 `review_stale`
   fail closed；未记录该字段的 review 直接拒绝。
2. `update_zone` 只接受 exact UUID target，更新后使旧 fill 失效；同一事务显式请求 `fill_zones` 后才能
   产生 fresh filled-polygon evidence。post-fill analyzer 必须区分 authoritative file geometry、确定性估计
   和未覆盖的 field/thermal claim。
3. special routing 必须使用 `special_routing_profile.v1` 和非空来源。差分、等长、阻抗、高电流、RF、
   clock、敏感模拟均通过独立 tool surface；普通 router 不因新增这些 API 而自动吞入 special net。
   `reference_board_bundle` 只能绑定经过 hash、placement、pad/net correspondence 校验的人工板，并按目标
   网络闭合作为 geometry-only feasibility floor。只有所有声明约束 post-validation 通过时，candidate 才能返回
   committable operations。
4. joint placement repair 必须绑定完整 footprint UUID set 和 incident-net closure。joint translate、rotate、
   position swap 与受影响铜删除/reroute 作为一个 workspace transaction；locked/anchored target fail closed。
5. graph/mutation 接受 board layer table 中的铜层、arc track、Edge.Cuts arc，以及 through、blind/buried、
   adjacent-layer microvia。router 必须显式接收 selected layer set/via type。曲线 polygonization 必须返回
   tolerance/evidence quality，不得宣称 analytic exact。

## Design rule closure

KiCad 从 board 旁边的同名文件解析 netclass、clearance 和自定义规则。隔离 candidate 必须随板复制
`.kicad_pro` 和 `.kicad_dru`，否则 DRC 实际检查的是 KiCad 默认规则，"DRC clean" 不能证明项目约束。

1. workspace 创建时复制上述 sidecar，并在 `manifest.design_rules` 记录 `source`
   (`project | kicad_defaults`)、每个源文件路径与 hash。
2. active board 旁没有 `.kicad_pro` 时，`source` 为 `kicad_defaults`，并必须显式返回该限制，不得让
   调用方以为 DRC 使用了项目规则。
3. 任一绑定规则文件 hash 改变即视为 project rules 变更：workspace 立即 stale，apply 必须 fail closed。
4. PCB review 侧同样只有在 board 旁存在其 `.kicad_pro` 时，DRC 证据才能 qualified；否则记为
   `shadow`/`unknown`，不覆盖 required check。

## Mutation transaction

每次 workspace mutation 都在项目 writer 锁下按同一顺序执行：

1. 取锁，并按 `<workspace>/.txn/journal.json` 恢复未完成的提交。
2. 打开 workspace，复核 candidate hash 与全部绑定输入（active board、设计规则、原理图、semantic
   handoff、placement constraints）；过期时以 `workspace_stale` 拒绝。
3. 加载并复核 plan（planner 类型、摘要、板与规则绑定），或解析直接给出的 operation；每个 target 必须
   唯一绑定，缺失或歧义时 fail closed。
4. 把 candidate 连同规则 sidecar 复制到 `.txn/<operation_id>/stage`，在副本上执行 operation；不碰
   active board，也不碰 candidate。
5. 重读暂存板，按该操作的策略在其上运行全部检查（DRC delta、连通性等）。
6. 按策略判定。必需检查拒绝或无法判定时，apply 被拒（`validation_rejected` /
   `validation_unavailable`）：不写任何东西，证据保留在 `operations/<operation_id>/failure_evidence.json`。
   不保留 rejected candidate。
7. 复核受保护输入后提交：写 journal，写 candidate、sidecar、graph、constraints 与 `patch-NNNN.json`，
   最后替换 `workspace.json`。这次替换就是提交点。

保证范围是异常原子性与崩溃恢复（下一个取锁者按 journal 完成或撤销提交），不承诺断电耐久性。恢复本身
失败时 workspace 标记为 `recovery_required`，之后的 mutation 一律返回 `workspace_recovery_required`。

## Negotiated ordinary-signal routing

普通多 net routing 采用项目自有 coarse global + corridor-guided detailed 架构，不接入或 fallback 到
第三方 autorouter provider。global corridor 是 soft guide，不是铜、DRC 或精确容量证明。

1. 每条 detailed route 应输出 node/edge/via resource occupancy 和绑定的 global connection/corridor。
2. 每轮 negotiation 必须从同一 immutable board snapshot 派生隔离 scratch candidate；失败轮次不得把
   半完成铜追加到 workspace candidate。
3. candidate 内新生成的铜可以随整个 scratch candidate 丢弃。删除 pre-existing copper 必须由调用方
   提供 UUID-backed exact track/via object ref，且 Adapter 必须验证其属于 selected net。
4. 只有整组 selected net 都生成成功，runner 才能把 exact removals 和全部 additions 编译成一次
   workspace patch；apply 后仍要求保存重开、对象重绑、KiCad DRC、逐 net connectivity 和 active hash
   audit。
5. exhausted negotiation 返回 blocking dependency closure、global hotspot 和 layout feedback，不自动
   放宽规则、增加层数、模糊扩大 rip-up 或移动 hard-locked footprint。

普通 routing 也可在 pre-board 阶段运行。没有 `Edge.Cuts` 时，Adapter 从现有 footprint envelope、pad、
keepout、track 和 via 推导一个带固定 padding 的 deterministic `preboard_search_window`，只用于限制
路径搜索；它不是机械 outline、edge-access 证明或 release geometry。已有但不完整/不支持的
Edge.Cuts 仍必须 fail closed，而不能退化成猜测窗口。

## Local footprint displacement repair

局部 displacement 只能消费 `pcb_layout_feedback.v1` 或调用方显式绑定的 footprint UUID，并在有界
trust region 内搜索。机械/用户 hard lock 和 layout anchor 必须保持冻结。移动 footprint 前必须计算其
全部 incident net；任何已有 track/via 只能按精确 UUID 加入删除闭包。若 incident net 没有全部出现在
调用方显式提供的普通信号 pad group 中，repair 必须 fail closed，不能删除无法由当前 router 重建的铜。

workspace repair 在独立 scratch board 上先应用 exact copper removals 和 footprint move，再完成受影响
普通网络的 negotiated reroute。只有 displacement 与全部 reroute 同时成功，才能把 removals、move 和
新增铜编译为一次 workspace patch。apply 后仍要求保存重开、逐 pad connectivity、DRC、对象重绑和
active-board hash audit；失败候选不得留下已移动 footprint 或半完成铜。

## Mutation result

apply 返回 `apply_outcome.v1`（`schemas/apply_outcome.v1.schema.json`），投影到 wire 上：

- `previewed`、`committed`、`no_change` 为 `success: true`；只有 committed 时 `applied` 为 true。
- `rejected`、`not_applicable` 是错误信封（`success: false`、`error_code`、`message`、`reason`、
  `recovery_action`），以 MCP `isError` 结果返回，旁边附 outcome 摘要。
- `validation` 列出该操作策略中的每个检查（`required` 或 `advisory`）及其状态；`effects` 给出被写的
  具名状态（`board`、`project_rules`）前后值和 op 计数；`remaining` 列出已提交 partial 留下的未完成项；
  `detail` 是该操作自有的结果。
- `receipt` 是已提交的 `patch_receipt.v3`（`schemas/patch_receipt.v3.schema.json`），持久记录
  operation、结果、验证、effects 与 DRC delta。

上述字段是持久化 mutation receipt 的完整契约，不代表 MCP 必须内联完整对象。所有 PCB apply
接受 `response_profile=compact | full`，默认 `compact`，`full` 附带完整 outcome。layout plan 的 compact
envelope 只返回一个 `placement_receipt.v2`，其中有 counts、timing、gate、warnings，以及用于 plan/apply 绑定的 `plan_id`、`candidate_id`、
`constraints_sha256/source`、clearance provenance 和 operation status；其它 mutation 的 compact
envelope 同样不得内联 operations、完整 acceptance、DRC 或 graph。完整 operation result、DRC、
connectivity、manifest 和 `pcb_graph.v1` 保存在 hash 绑定 artifact 中；patch receipt 只引用独立
graph artifact，不得再次嵌入完整 graph。模型通过 artifact ref 和显式非 root JSON Pointer 读取
需要的字段；`full` 仅用于本地 runner、明确调试或 artifact 重建。摆放预览的 `summary` 最多列出
3 个移动封装、3 处碰撞、3 条网络和 4 个连接，并给出总数。完整列表可用板文件所在目录和返回的
`artifact.artifact_id` 读取。

Workspace JSON artifact 由 `list_pcb_generation_artifacts` 建立 scoped inventory，再由
`read_pcb_generation_artifact(artifact_id, json_pointer, max_items)` 有界读取。持久化的 PCB artifact
ref 保留 `artifact_id`、`schema_version`、完整 `sha256` 和 workspace-relative path；但 compact/summary
模型 envelope 只保留 artifact locator，删除普通 artifact 的绝对路径和完整 SHA；SHA 通过 artifact reader
按需读取。plan 是内容寻址的 `plan_envelope.v1`（`schemas/plan_envelope.v1.schema.json`），以
`plan:<kind>:<digest>` 引用；apply 在 writer 锁内加载并复核，被之前的 apply 消费过的 plan 返回
`plan_stale` 并带 `consumed_by`。compact/summary 读取不得请求 artifact root。`max_items` 只约束列表长度，单项体积由 `fields` / `drop_fields` 字段投影
约束；`projection="field_names"` 只返回字段名、kind 与逐字段 JSON 字节数，不返回叶子内容，作为字段名
未知时的探测读。`fields` 与 `drop_fields` 互斥，未知字段名 fail closed 并回报可用字段。`patch-*.json` 的顶层 schema 必须是 `patch_receipt.v3`，不能仅凭文件名
推断它是 `graph_patch.v1`。

长时间 placement operation 必须有 `operation_id` 和持久化 `pcb_generation_operation.v1` receipt。
`max_runtime_ms` 与 `cancel_pcb_generation_operation` 使用协作式安全边界；提交点之前的超时或 cancel
是不写任何东西的 `rejected` outcome（`operation_timeout` / `operation_canceled`），保留
`status="canceled"` receipt 及 aborted profiling 记录。

默认、compact 和 summary 响应按客户端收到的紧凑 UTF-8 JSON 计量，上限为 8192 字节；与板无关的发现工具为 16384 字节。
工作区入口返回约束数和 `artifacts.placement_constraints`。应用操作的完整详情可用
`read_pcb_generation_artifact` 读取，传入 `detail_artifact` 和具体指针，例如
`/detail/placement_validation/gate` 或 `/detail/drc_delta/newly_introduced_violations`。
图和区域切片返回匹配数与实际返回数，截断时用 `truncated_by` 区分条数和字节限制。

## Operation safety

- AI 只能产生 `graph_patch.v1` 或有界参数，不能提交任意代码、shell 或未注册 S-expression rewrite。
- `remove_*` 必须指向精确对象 ref，禁止按 net 名或区域模糊批量删除。
- `move_footprint` / `rotate_footprint` 遇到用户、组织或机械 hard lock 时必须 `needs_user`。
- Adapter 不得放宽 clearance、修改层数、替换 footprint 或批准 waiver；这些属于独立确认流程。
- `fill_zones` 是走线后的派生几何更新；fill 后必须保存重开并运行实际 DRC。高级实际铜抽取只在
  special profile 或显式 required capability 下执行，不进入普通 layout/routing 主闭环。
- provider 或 KiCad 进程退出成功只表示调用完成，不表示 mutation、DRC 或连通性正确。

## Freshness and publication

mutation result 只对记录的 base board、project rules、constraint set、netclass、confirmation state、
Adapter/KiCad 版本有效。任一 required input hash 改变后结果为 stale。

worker 无权发布 active board。runner 只能从通过 round-trip 且相对 best review vector 改善的 immutable
snapshot 中选择一个，发布 `pcb_generation_bundle.v2`。把 best snapshot 替换为 active board 是显式、
可审计的 publish 动作，并应在替换后再次验证 hash、重开和 required gate。
