# PCB placement fan-out feasibility precheck

[English](pcb-placement-fanout.md)

> 归属：摆放阶段（`skills/pcb-generation/references/placement.md`）的无铜摆放校验；实现于
> `kicad_auto_mcp/pcb/pcb_placement_fanout.py`，由 `validate_placement` 的 placement gate 调用。

## 为什么需要它

placement gate（`validate_placement`）原本只回答「有没有 courtyard 重叠、是否都在板内、硬约束
是否满足」。它有一个盲区：**从不问一个细间距 pin 是否真的能从自己的 footprint 里逃出来**。
一个 USB-C 母座，16 个信号/电源 pin 排成 0.5 mm 间距的单列、pin 行右侧到 courtyard 右边缘只剩
约 0.5 mm，在 0.2 mm 线宽 / 0.2 mm 间距规则下完全无法把 pin 拉出来——但它在 placement 的每一条
predicate 上都合法，`passed=true, blocking=0`。等到 routing 阶段，A\* 在源 pin 上 `expanded=1`
就以 `failure_kind=geometry` 撞墙，而那时已经不能移动元件了。

本 precheck 把这个问题提前到 placement：对每个多 pad 网的每个 pin，只做**局部几何**判定（不跑
完整 route、不跑 A\*），看是否存在至少一个几何可行的逃逸方向。若不存在，placement gate 直接给出
带 footprint + net + 方向 + 数值的 blocking finding，让摆放阶段就能决定移动 / 换料 / 放宽规则。

## 算法（每个 pin，local geometry only）

对 pin P（所属 footprint F，板框坐标系）：

1. **pin 场通道**（`cause="pin_field"`，主力判据）：
   - 收集 F 内所有异网 pad（含同一 footprint 的不同 net pin、安装/定位 pad）作为障碍；
   - 计算「有效 track 中心线区间」：中心线必须落在 P 自身 pad 跨度内、且对每个上下邻居都保持
     `clearance` 距离（已计入 `track_width/2`）。`vertical_channel = hi - lo` 是水平逃逸可用的
     垂直通道，`horizontal_channel` 对称；
   - 每个方向的「正前方 gap」= P 的边到该方向最近同 footprint 异网 pad 边的距离；
   - 方向开放条件：`gap ≥ track_width + clearance` 且垂直/水平通道 `≥ 0`（容差
     `CHANNEL_TOLERANCE_MM`）。通道本身已扣除 `track_width/2 + clearance`，只有通道为空才封死；
     旧实现再与 `track_width + clearance` 比较属于重复扣减，把 0.5 mm pitch 连接器全部误判为
     sealed（retro sc035hgs A6）。
2. **自身 envelope band**（信息性字段 `envelope_min_band_mm`）：P 的边到 F 自身 envelope 边界的
   距离减去 `track_width + 2*clearance`，取四个方向最小值。**单独不封死方向**：router 不把目标
   footprint 自己的 courtyard 当障碍，courtyard 贴住 pad 的稀疏 0603 是可布通的。
3. **外部阻挡**（`pcb_placement_access`，按 P 的铜层逐层判定）：另一个 footprint 的 envelope
   （只在它占用的那一面；B 面 SMD 件不挡 F 面出线）、P 所在层的异网铜（pad / track / via）、
   禁布线 keepout，以及板边。正前方距离不足转弯所需宽度即封死：`track_width + 2*clearance`，
   板边为 `track_width + clearance + edge_clearance`（Board Setup `min_copper_edge_clearance`）。
   正前方够宽但转进去两侧都被铜或板边在 `ACCESS_REACH_MM` 内堵死，同样封死（pocket；envelope
   不参与 pocket 判定）。`cause` 为 `foreign_envelope` / `foreign_copper` / `keepout` /
   `board_edge`。
4. **最低规则下的可达性**（gate 传入 project floors 时）：A 类封死再用 Board Setup
   `min_track_width` 复查，并在 1 mm 内找扇出 via 位（Default netclass via，铜间距、孔间距、板边、
   via keepout、不打在 pad 上、短线可达）。两者都没有才是 blocking 的 `pad_access_closed`，并列出
   blockers；否则为信息性，`access` 说明靠什么出去。
5. **细间距双排场**（`field_findings`，`pin_field_escape_capacity`）：行内被 pin 场两侧封死、外侧
   又被板边/外部阻挡封死的 pad 只能向两排之间的通道逃逸。通道容量 = 通道内 via 位（via 直径 +
   间距决定列数，`max(直径 + 间距, 钻孔 + hole_to_hole)` 决定节距）+ 两端可出的 track 数；通道放
   不下「一列 via + 一条 track」时，从端口出去的 track 占住它到端口的整段通道。需求 > 任意分配下
   的最大容量（乐观上界）即证明不可逃逸，blocking。
6. **via 分档**（profile `via_tiers`）：第 4、5 步在标准 via（Default netclass）下 blocking 时，用
   profile 预先批准的细 via 重算。细 via 能打开的 pad/场为非 blocking（`via_tier: "fine"`），其网络、
   pad 与原因以 `source: "gate_required"` 进入 `via_tier_assignment.fine_via_nets`。细 via 仍不行则
   blocking，finding 带 `user_decision_required` 与 `options`（更小 via 加价 / 换连接器 / 改摆放）；
   profile 无细 via 时 `fine_via.configured: false`。工具绝不自行低于细 via。
   用户也可以为 gate 不要求的某个 footprint 或一组网络指定细 via。只有在用户于对话中明确这样说之后，
   `confirm_pcb_fine_via_use` 才把它记在 `<project>/.kicad-auto/confirmations/pcb-fine-via-use/`，
   原样保存用户的话，绑定 profile 的细 via 以及每个相关 footprint 的位号、库 id 与 pad 几何指纹；
   换件即失效（`invalidated_fine_via_confirmations`）。这些网络以 `source: "user_elected"` 进入
   `fine_via_nets`（`gate_required` / `user_elected` 列出网名），pcb-review 把它们列为 residual risk。
   用户指定不能解除细 via 也逃不出的场的 blocking。
   `assign_fine_vias` 把两类网络写成候选 `.kicad_dru` 的 `kicad_auto_fine_via` 规则（KiCad 10 自定义
   规则，`opt` 让 KiCad 交互布线也用细 via），所有 router 读回该规则。该规则在 DRC 中的作用比看上去
   窄：`apply_pcb_fabrication_profile` 拒绝直径或孔径低于 Board Setup 下限的细 via，所以 DRC 在**所有**
   网络上都接受细 via 尺寸的过孔；规则只在所列网络上、细 via 环宽低于 `min_via_annular_width` 时放宽
   该下限。细 via 只用在这些网络上，是由 kicad-auto 保证的（router 从规则取 via，规则未落定时 planner
   拒绝），不是由 DRC 保证的。
   该分配由系统强制而非靠 skill 文本：workspace 候选板上的整板 gate 把结论记在
   `.kicad-auto/routing-evidence/via-tier-gate.json`，绑定 placement 指纹（footprint/pad/外框，
   不含已布铜）、规则指纹（不含细 via 规则本身）以及有效用户指定的摘要。规则写入工具
   （`apply_pcb_power_distribution_rules`、`add_local_clearance_rule`、`set_netclass_fields`）在自己写的
   规则下重跑 via 分档检查，并把结论和规则一起提交。项目配置了细 via 时，所有会落 via 的 plan 工具先查
   该记录：结论未写入规则 → `fine_via_assignment_pending`；无记录、footprint 移动或换件、或之后新记了
   用户指定 → `fine_via_assignment_unverified`。两者的 `recovery_action` 都是执行 `assign_fine_vias`
   （它重跑 gate 的 via 分档检查、记录并写规则），不问用户。

6. **三排及以上的 pad 阵列**（`pin_field_escape_unchecked`，BGA/LGA 式）：按 pad 几何在 footprint
   局部坐标里识别——编号唯一（共用编号的散热焊盘阵列不算）、尺寸相近、规则格点，且存在四邻都在
   格点内、位于需布线网络上并与某个邻居异网的内部 pad。双排模型不评估这种阵列的逃逸容量，gate
   给出 **blocking** finding「escape capacity not checked」，列出内部 pad，`gate.
   escape_capacity_unchecked_count` 计数，`not_checked` 增加 `escape_capacity_of_3plus_row_pin_fields`，
   而不是静默通过。用户在对话中接受后，`confirm_pcb_pin_field_escape` 把确认记在
   `<project>/.kicad-auto/confirmations/pcb-pin-field-escape/`，绑定位号、库 id 与 pad 几何指纹
   （footprint 局部坐标，不含网络与板上位姿）；此后该 finding 仍留在 gate 中但为非 blocking
   （`user_accepted`），pcb-review 将其列为 residual risk；换库 id 或 pad 几何即失效
   （`confirmation_invalidated`，重新 blocking）。

pin 只有在**四个方向全部封死**时才判定为 sealed，产出 `pad_escape_closed` finding。

## 预测布线走廊（`pcb_placement_corridors.py`）

上面的检查只看 footprint 与 pad，还不存在的铜看不见：cam adapter 的 R1–R4 一排 0402 过了
gate，MIPI 差分对和 3V3 主干布好之后才发现被夹死。gate 因此按已有意图预留走廊，作为**其他**
footprint 本体的禁放区（拥有走廊的铜不受限：走廊网络上有 pad 的 footprint 一律豁免）。走廊与
envelope 一样分面：本体只会侵入其所在面层上的走廊，THT 只以钻孔 pad 穿到另一面。

| 种类 | 几何 | 来源 | 侵入 |
| --- | --- | --- | --- |
| `pin_field_escape` | 每条细间距行（沿行被自身 pin 场封死的行）向外 `ACCESS_REACH_MM` 深的扇出区；双排场通道两端各 `ACCESS_REACH_MM` | pad 几何 | 警告 |
| `differential_pair` | routing sidecar 粗走廊规划器（`plan_global_routes` 同一规划器）在当前布局下给出的差分对中心线，宽 `2*线宽 + 铜间隙`；profile 给出 `coupled_regions` 时以其代替路径，`escape_regions` 叠加；sidecar 不可用或规划失败时退回各端 P/N pad 质心之间的直线带，并在 `geometry`/`fallback_reason` 中注明 | semantic handoff `special_net_classification`，或 `declared_pairs`（随 workspace 持久化） | movable 时 **blocking** |
| `power_trunk` | 以 source pin 为根、连接 sink 与去耦电源 pin 的生成树直线带，宽为 rail 线宽 | `power_tree` + netclass/预算线宽 > 默认线宽 | 警告 |

差分对路径的规划方式（`pcb_placement_corridors._PairPath`）：把整对当作一根线宽为耦合铜宽的网络，
端点是每个 owner footprint 上该对 pad 的质心；对自身的 pad 与铜、owner 的其他 pad（对从自己的 pin 场
以拆分或收窄的方式扇出，由 pin 场检查负责）以及**所有不拥有该对的 movable footprint 的 pad** 都不作
障碍——路径因此沿该对自然会走的位置，压在上面的元件被报告为侵入者，而不是被绕开（否则走廊会绕过
我们要检测的元件本身）。板框与开孔、keepout、其他网络的铜、固定（locked/anchored）footprint 的 pad
仍是障碍。粗网格步长为耦合宽度的一半（限制在 0.25–0.5 mm），离开端点的第一段对齐到端点坐标，消除
网格取整偏移。路径按 owner 位姿缓存（同一请求跨 gate 调用复用），只有 owner 移动后才重新规划。
走廊的面取该对 pad 所在外层的并集（含换层时两面都算），是保守估计。

间距单位统一为铜间隙：`pcb_guidance` 的 `target_spacing_mm` 本身就是间隙；special routing
profile 的 `target_spacing_mm` 是中心距，在线宽已知后换算为 `中心距 - 线宽`。走廊记录给出
`trace_width_mm`、`gap_mm` 与 `copper_width_mm`。

阻挡等级的理由：差分对端点由意图固定，耦合带是耦合对必须占用的最小宽度，本体压在上面会迫使
绕行、损失 skew 与耦合，且移动该元件即可解决；扇出区里常放的是该 IC 自己的去耦件，线可以从
courtyard 下穿过，真正被铜封死的情况已由 `pad_access_closed` 与通道容量判定阻挡；主干路径只是
直线估计，布线可以合理地绕开。被锁定或锚定的侵入者不阻挡（没有移动可以解决）。

`routing_corridors` 给出每条走廊的多边形，`corridor_intrusions` 给出每个侵入（走廊 id、种类、
网络、shortfall），`corridors_reserved` 是紧凑摘要（含没有生成走廊的意图及原因）。走廊几何以
owner footprint 的局部坐标保存（差分对路径按 owner 位姿规划），`layout_pcb_workspace` 与
`plan_pcb_pad_distance_refinement` 用同一组走廊：候选位姿把可动本体放进 blocking 走廊即被拒绝
（走廊端点本身不因此被拒）；进入警告走廊是软代价 `WARNING_CORRIDOR_COST_MM`（每条 2 mm，
layout 计入合法化得分与退火目标 `routing_corridor_penalty`，缩短 pass 要求多缩短这么多才接受
移动），不是硬拒绝。

`declared_pairs`（validate/preview 的参数）是完整的声明集合，写入 workspace 根目录的
`declared-pairs.json`（与 `workspace.json`、semantic handoff 绑定同处），记录当时绑定的
`pcb_guidance` artifact hash；自动 layout 与缩短 pass 读取同一文件。失效规则：再次传入
`declared_pairs` 即整体替换（`[]` 删除文件）；workspace 绑定了不同的 `pcb_guidance` 后该文件视为
stale 并被忽略（`corridors_reserved.declared_pairs.status = stale_semantic_handoff`），直到重新
声明；网络已不在板上的对照常以 `pair_nets_not_on_board` 跳过。不在 generation workspace 内的板
不持久化，只对本次调用生效。

## 几何失败分类表

`classification` 字段是 Task-C（routing 失败分类）共享的词表，**不得改名**。placement 阶段只产出
前三种；`budget` 由 routing 使用，placement 无搜索预算，不产出。

| 字母 | `classification` | 含义 | placement 阶段含义 | 处置 |
| --- | --- | --- | --- | --- |
| A | `geometry_single_moveable` | 外部阻挡封死 | 逃逸方向被**另一个** footprint 的 envelope、异网铜或 keepout 堵住 | 无最低线宽出口且无 via 位时 blocking（`pad_access_closed`），displacement 可解 |
| B | `geometry_source_envelope` | 源 footprint 自身 pin 场 + 细间距 | pin 场通道被同一 footprint 的相邻 pin 封死（可叠加板边）（J1 即此例） | 单 pad 信息性；整场容量不足时 `pin_field_escape_capacity` blocking |
| C | `geometry_mechanical` | 板边 / keepout / 天线 | 逃逸方向被板级 keepout 或机械边界封死 | 机械处置，非摆放/布线 |
| D | `budget` | 预算截断 | 不适用（placement 无搜索预算） | routing 侧加预算重试 |

判定优先级：封死原因只有 `pin_field`，或 `pin_field` + `board_edge` → B；其余一律 A。

## 与 routing 失败归因的关系

routing 的 `failure_kind=geometry` 回答「这次搜索证明了什么」；本 precheck 回答「为什么在摆放时
就该知道」。两者共享 `classification` 词表，但本 precheck 是**前置**证据：它证明 pin 在源端就逃
不出去，因此 routing 的 geometry 失败不是预算问题（D），也不是换个目标就能绕开的临时拥塞（A
只在外部 footprint 可移动时适用）。Task-C 读取本 precheck 的 `classification` 字段，把同一
geometry 失败归到正确的修复路径。

## 当前边界

- **只做局部几何**：不跑 A\*、不做全局 corridor 规划（预测走廊只是禁放估计）、不评估全局拥塞。一个 pin 能逃出 footprint 并不等于
  它的 net 一定布通——corridor 仍可能被别的元件封死。反之，本 precheck 的 sealed 是强结论：
  源端就出不去。
- **via 逃逸只看扇出 via**：A 类只认 1 mm 内的通孔 via 位；blind/buried/microvia 与 via-in-pad
  不计入。未布的走线（例如还没画的差分对 lane）对逐 pad 的出线判定不可见，pocket 只在已有铜存在
  时成立；未来的铜只以预测走廊的形式约束本体位置（见上节）。
- **曲线与斜 pin 场**：courtyard/land pattern 的 arc、非轴对齐 pin 场未做 exact 曲线判定，pad
  一律按其旋转后的轴对齐 bbox 处理，与 router 的障碍模型一致。
- **THT**：thru-hole pad 在所有铜层都可出线，也在所有铜层上是障碍；B 面器件只有钻孔 pad 会挡到
  F 面。
- **排布稀疏的普通器件**（0603、SOT-23 等）：其 courtyard 贴住 pad 时 `envelope_min_band_mm` 为负
  但**不**被判定 sealed（见算法第 2 条），避免把可布通的小型被动件误报为不可逃逸。
