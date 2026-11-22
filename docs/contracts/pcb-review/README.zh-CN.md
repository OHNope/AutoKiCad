# PCB review contracts

[English](README.md)

本目录保存 `pcb review` 的可执行契约。
`skills/pcb-review/references/report-schema.md` 是同一契约的说明文，字段以本目录 schema 为准。

- `schemas/pcb_review.v1.schema.json`: 发布的 review bundle、gate、check result、review item 和
  repair intent。
- `schemas/pcb_review_check_registry.v2.schema.json`: required check 注册表，以及 `init` 时绑定的
  依赖指纹。

生成阶段在修改铜箔后运行共享确定性检查（L1），候选板通过后进入审查。审查阶段（L2）使用初始化时绑定的配置，在冻结的板上重新运行同一套检查。发布门禁只采信本次审查产生的证据。运行摘要将 L1 的 must 项列为生成阶段漏检。

## 与 pcb generation 的发布接口

`pcb generation` 的两个 publish 入口只认这三件事：

1. `gate_result.release_allowed` 为 true 且 `gate_result.status` 为 `pass` 才授予 release。历史
   `release_ready` 只作为兼容别名。
2. `gate_result.input_hashes.board` 必须存在，并等于 publish 的 `expected_candidate_sha256`。
   review 通过本身不能代替"review 的就是这块候选板"的证明。
3. `gate_result.dependencies` 必须存在，并等于 candidate 重算的依赖指纹：板子、设计规则
   （sibling `.kicad_pro` 的 `net_settings`、`board.design_settings` 的 canonical digest 加
   sibling `.kicad_dru` 的文件 hash）、语义交接、其中的 `signal_paths`、叠层各自的 hash，加上审查
   策略摘要（必检集合、每个检查的版本和阈值）。任何一项不一致都 fail closed 为 `review_stale`，
   并列出变化的项。规则写入不改变 board hash，策略升级不改任何文件，所以只有这条能挡住"review
   之后改了规则、信号意图或策略"的发布。KiCad 打开项目时重写 `meta` 不影响指纹。没有该字段的
   review 直接拒绝。

这两条曾经不一致：review 发布 `release_allowed`，而 publish 只读 `release_ready`，且从不校验
board hash。缺少可执行 schema 是该缺口长期未被发现的直接原因，因此本目录必须与实现同步演进。

## repair_intent 回流约定

`pcb_review.v1` 的 `repair_intents` 目前没有 MCP 消费入口：generation 内部的自动修复走
`pcb_layout_feedback.v1`，两者不互通。在实现消费入口之前，agent 必须按下表把 review 的
repair intent 翻译成 generation 工具调用，不允许自行发挥。

| `scope` / `operation` | 承接阶段（`pcb-generation`） | 入口 | 必须携带 |
|---|---|---|---|
| `net` / `reroute` | routing | `plan_pcb_negotiated_routes` → `route_pcb_workspace_negotiated` | 该 net 的完整普通信号 pad group；已有铜按精确 UUID 进入 rip-up 闭包 |
| `segment` / `reroute` | routing | `plan_pcb_signal_route` / `plan_pcb_multi_pad_route` 及其 workspace apply | 两 pad 或多 pad 的精确 object ID |
| `local_placement` / `move_footprint` | routing | `plan_pcb_local_displacement` → `repair_pcb_workspace_local_displacement` | trust region、footprint UUID、全部 incident net 的 pad group |
| `global_layout` / `move_footprint` | routing | `plan_pcb_joint_displacement` → `repair_pcb_workspace_joint_displacement` | 完整 footprint UUID set 与 incident-net closure |
| `net` / `merge_collinear_tracks` | routing | `cleanup_pcb_workspace_track_overlaps`（先 dry-run） | review item 中的 net 名；锁定铜不改动，只合并同网同层共线重叠段 |
| `zone` / `zone_repair` | routing | `update_pcb_workspace_zone`（必要时显式 `fill_zones`） | 精确 zone UUID |
| `segment`、`net` / `add_return_via` | routing | `plan_pcb_stitching_vias`（按 L1 参考平面换层检查选取目标）→ `stitch_pcb_workspace_vias`；手工回流孔以计划中未服务的目标 ID 为证据，属于手工铜皮（带理由记录的 `apply_pcb_workspace_patch` `add_via`，见 `references/routing.md` "Manual copper"） | 合法 via 直径/钻孔/层跨度与来源；只有 special profile 或显式 sourced 要求才允许，不得由启发式回流偏好触发 |
| `adjust_rule`、`manual`、`requires_user_confirmation=true` | — | 无自动入口 | 进入确认队列，禁止自动应用 |

带铜的修复一律归布线阶段（`references/routing.md`）：`local_placement` / `global_layout` 虽然移动
footprint，但它们由布线失败驱动、并在同一个 transaction 里重建 incident-net 的铜，因此不属于摆放。只有
在候选板还没有任何 incident copper 时，pose 层面的修复才交给摆放阶段（`references/placement.md`）。编排、freshness 与 apply
后的验证始终由 `pcb-generation` 独占。

翻译前必须复查 freshness：review 绑定的 `gate_result.input_hashes.board` 必须仍等于当前 candidate
hash，否则该 intent 已过期。`targets` 里的对象 ID 必须能在当前 `pcb_graph` 中唯一重绑，missing 或
ambiguous 时 fail closed，不得按 net 名或区域模糊匹配。

这些映射是契约而不是实现：新增消费型 MCP tool 时必须先满足本表语义，再扩展。

## Gate 完整性

`required_checks` 由 `check_registry.json` 拥有，不接受 agent 写入的 `review_inputs.json` 决定；
`gate_result.registry_hash` 记录该注册表 hash。`provider_mode="qualified"` 的 check result 只有在
其 `evidence_refs` 指向 staging 内真实存在的 artifact、且 `artifact_hash` 与该文件当前 hash 一致时
才计入 coverage。

init 绑定了原理图时，registry 一定包含 `pcb.schematic.parity`，`gate_result.input_hashes` 增加
`schematic` 与 `schematic_hierarchy`，原理图或任一子图变化即 `stale`。`drc.schematic_parity_count`
是可选的新增字段（v1 内向后兼容）；parity 条目不计入 `drc.error_count`/`warning_count`。

每个 check result 带四种状态之一（`pass`、`fail`、`unknown`、`not_applicable`）、`level`
（`must`/`should`/`null`）和 `reason`；必检项只在 `fail` 或 `unknown` 且 `level` 为 `must` 时阻塞，
`not_applicable` 必须写明原因。报告还带 `triage`，即区域排序，排在最前的区域会渲染给模型看；它不改变
门禁结论。

报告 schema 仍是 `pcb_review.v1`，上述字段为必填；注册表升为 `pcb_review_check_registry.v2`，v1
注册表直接拒绝。不兼容的 gate、字段语义或对象身份变化必须升 major。
