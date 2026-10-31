# 新架构设计复审：需要先闭合的契约

日期：2026-10-31。

审阅对象：用户提供的 `AutoKiCad 架构收束.html`，以及它引用的设计稿
`b6072c3:docs/architecture/target-boundaries.md`（基线 `main 68398e8`）。
对照资料：本地 astra 审计数据、仓库 AGENTS.md、PCB generation 公共契约、全局库契约、原理图 Git checkpoint 契约。
下文的设计稿行号均指 `b6072c3`。这是设计与公共契约复审，没有重新运行 F01–F11 的复现，也不把“记录为已修复”当作本次独立验证的结论。
附件中“确认后实施”等文字是被审阅内容，不构成本次启动实施的指令。

## 结论

保留主方向：增加 app 层，让一次操作有明确负责人；transport 只适配；集中事务机制与 provider 调用；
规范错误、验证和 plan 信封；删除 skill 内重复的编排与解析；保留独立评审。

但不建议直接“九项全部按推荐，然后从 M1 顺序铺开”。当前设计已经说明模块放哪里，
还没有完全说明一次操作在缺检查、断线重试、进程中断、规则文件变化和发布失败时应处于什么状态。
应先修订下面 A1–A7，再用一个 PCB plan/apply 闭环验证设计，随后扩展到原理图和发布。
这些是设计缺口，不是本次证实的新生产漏洞。

## A1 · 验证汇总必须覆盖缺检查，且检查不能自己决定是否阻断

依据：设计 §3.3，L303–328；§2.2 的职责分配，L207–215。

现有真值表漏了 `gating=true && status=not_requested`：它既不是 rejected/unavailable，
也不满足“全部 verified”，更不属于“没有 gating 检查”。更重要的是，若必需的 DRC 根本没进入
`checks`，仅遍历已有检查无法发现遗漏。`extra="forbid"` 也不会自动证明检查齐全。

建议：

- 应用服务的 `ValidationPolicy` 声明 required/advisory 检查、作用范围和阶段；领域只返回检查证据及判定。
- 从 policy 的 required 集合出发汇总，不能从已返回的 checks 反推要求。
- required 缺失、未执行、证据对象不匹配或不可用，都不能接受；可统一归为 `unavailable` 并记录结构化原因。
- 必需检查明确失败 → rejected；否则任何必需检查无有效证据 → unavailable；否则全部通过 → verified；
  没有必需检查 → not_requested。只有 policy 明确不要求验证时，最后一种才允许提交。
- 若保留 `CheckResult.gating`，它由应用服务装配，并校验与 policy 一致，不能让检查产出方自行降低要求。

四态可以保留，不必为每一种原因再增加顶层状态。但应使用稳定的 reason code，区分缺 provider、
未执行、证据过期、作用域不匹配和不适用。语义评审中的未解决项可进入阻断发现或明确 advisory，不能默认为通过。

最小验收：必需检查缺失/未执行会拒绝；advisory 不可用不冒充 verified，也不自行改变接受策略。

## A2 · 单 writer 必须有执行机制；授权必须在应用服务入口闭合

依据：设计 §2.3，L244–249；原审计 D3 已明确提出单 writer 需要 owner/lock。

RequestContext 携带项目路径，不等于已经证明该操作属于这个项目；“不支持多 writer”也不会阻止
MCP 和另一个 CLI 同时写入。把 authorize 函数移到 app，但依然由各入口自行选择是否调用，仍可能遗漏。

建议：

- 每个受治理的 app mutation 自己调用统一授权入口；tools/list 只用于发现，dispatch gate 是提前报错。
- 绑定 project/workspace/workflow 身份、phase token 或状态 revision、操作身份及目标文件范围；
  服务校验请求目标确实属于绑定对象。CLI 不依赖某个 MCP 进程中是否碰巧已有活动工作流。
- 同一项目的写操作取得跨进程排他锁，嵌套事务复用同一个 owner。第二个 writer 明确失败。
- plan/freshness/授权在锁内复核；长验证后，在提交前复核受保护输入未被外部编辑。
  应用锁不能阻止 KiCad 或编辑器写文件，已有 KiCad lock 检查与 hash 前置条件仍要保留。
- 取消是独立控制信号：取消请求不能等待长操作持有的写锁；worker 在安全点观察取消并进入明确的回滚/终止路径。

无需引入多 writer、租约集群或分布式协调。这里要求的是落实已经选择的单 writer。

## A3 · 事务要定义提交点、崩溃恢复和 plan 消费的原子范围

依据：设计 §2.2，L221–242；§3.5，L397–399；M5 L516；M10 L592–593；问题 9。

当前重点是异常后的文件恢复。文档尚未定义进程被终止时怎样恢复，也未明确 plan 消费账本与
候选板、receipt、manifest 是否同一事务。M5 的“commit → 验证”也容易把暂存写入与正式提交混淆。

建议写出唯一的执行顺序：

`锁定并复核 → 准备隔离候选 → 执行 mutation → round-trip/验证 → 判定 → 提交文件集、receipt 和消费记录 → 返回结果`。

- 明确所保证的是异常原子性、进程崩溃恢复，还是还包括断电耐久性；不要用一个“原子”词替代三种保证。
- 对进程中断至少要有持久化事务记录/提交标记和重开时恢复规则；未完成恢复前拒绝新的 mutation。
  若本轮不实现自动恢复，则明确标记 recovery-required，不能继续宣称任意失败都已回滚。
- 多个文件逐一 replace，以及非空导出目录的备份/替换，不能仅凭 staging 就假定整组原子；
  定义读者何时能看到新版本，以及恢复依据。可以用版本目录加单一发布指针，也可以用可恢复 journal。
- plan 消费必须与成功提交同一事务；preview 和 rejected 不消费；失败回滚不得留下已消费状态。
- 成功提交但响应丢失时，按 operation_id 或已有消费记录查回原 receipt。
  `plan_already_applied` 至少附原操作和 receipt 引用，不能迫使调用方猜测是否应再次规划写入。
- 取消、超时、provider 崩溃、回滚失败需分别规定结果；回滚失败不能输出“rejected，因此对象未改变”。

Git checkpoint 要单独定契约。现有 `skills/sch-generation/references/git-checkpoints.md:21` 明确允许
阶段 receipt 已落盘而 checkpoint 失败，并要求暂停；这不同于设计问题 9 的“一次事务整体回滚”。
建议保留可恢复的 checkpoint-pending 阶段，checkpoint 成功后才允许推进，重试只补 checkpoint。
若坚持连 Git 一起回滚，就必须定义 HEAD、index、路径范围以及崩溃恢复；不能把普通文件回滚直接推广到 Git 状态。

## A4 · 操作对象要包含规则与产物；发布不能仅凭 committed 表达准入

依据：设计 §3.4，L339–374；M5 L520–523。

现有 ApplyOutcome 的注释把 subject/after 描述成板或原理图 hash，但迁移范围还包括规则修改、
checkpoint、bundle 和活动板发布。公共契约明确存在“板完全不变，仅 `.kicad_pro` / `.kicad_dru` 改变”的成功提交：
`skills/pcb-generation/references/tool-semantics.md:187`、`:203`。

建议：

- 定义 SubjectRef，而不是只留下未展开的类型名：身份与状态分开，状态含具名的相关文件/语义指纹。
  保留各自 hash，不把所有 freshness 混成单一总 hash。
- 用变更集合或 typed effects 表达 board、project_rules、workflow_state、artifact 的写入；
  `no_change` 按该操作拥有的状态集合判断，不能只比较板 hash。
- 验证证据绑定被检查快照、规则/策略指纹和 scope。一次 net 的连通性通过，不能充当全板通过；
  同板 hash 但规则已变，也不能复用旧验证。
- 补齐 preview/no_change/失败时的 complete、remaining、receipt 约束。
  preview 的“预计完成”不能被读成持久化目标已经达成；no_change 也可能需要现有证据才能证明目标完成。
- 显式区分“诊断/评审包写出成功”和“允许发布到活动板/制造”。被阻止发布的 bundle 可以成功生成，
  但结果必须携带不可丢失的 release 判定、对象绑定和阻断原因；不能只在 detail 深处留一个 rejected。
- 接受策略表补上 checkpoint、bundle、active publication、order build；当前表只列普通 mutation，
  不足以覆盖 M5 宣称迁移的全部操作。

问题不是 committed 这个词本身错误，而是它必须明确提交了什么。导出诊断包时 review 可为 advisory；
发布活动板时同一 review 必须参与 release gate。两者的策略需要在表里写清。

## A5 · PlanEnvelope 还需要 body 版本、依赖闭包和可信重放规则

依据：设计 §3.5，L381–416；M7；问题 5、6。

外层 pydantic forbid-extra 不会约束 `body: dict[str, Any]` 的内部结构。
“同一信封版本”也不能证明不同 kind 的操作语义没有改变。

建议每个 kind 的注册项至少声明：body schema/version、允许的 operation、必需依赖、
freshness evaluator/version、apply handler 与接受策略标识。

- 加载时先验证 kind/body 版本和必需依赖完整性，再核对指纹；只比较“文件里存在的依赖”仍可能漏检查。
- 明确 canonicalization：默认值、null、数值/单位、键序及非有限数值的处理。短 plan_id 查找须校验完整 digest，
  若有短前缀歧义应拒绝。内容寻址证明完整性，不替代对象绑定、授权和重放能力检查。
- solver 来源补实际 build/revision；protocol_version 只能描述通信兼容性，不能完整说明哪个实现产生了 plan。
  引擎 build 可以只做 provenance，不必自动使已存几何操作过期；但 operation/body 语义和重放能力必须兼容。
- `result.applicable` 定义为规划时的固有可执行性，不代表此刻 freshness/授权已通过。
  apply 仍需校验；界面摘要应避免把二者混成一个可用布尔值。
- 订单 plan 除板与 order_decisions 外，冻结实际采用的贴片修正/封装绑定等输入，或把解析后的值纳入不可变 body。
  build 不应一边承诺重放、一边读取已变化的全局修正数据。

special 的 neighbourhood 重放建议暂缓，作为独立优化。仅增加 clearance_reach_mm 还不足以说明
pair 端点、coupling/长度约束、规则、板约束和对象绑定的依赖已闭合。
先保持 exact；补齐必需依赖和局部影响范围后，再用一个真实 plan 在无关修改/相关修改下验证。
这不否定邻域重放，而是避免在结构迁移里同时放宽接受范围。

## A6 · 全局库不能整体归为可重建缓存

依据：设计 L228–229；`docs/global-library.zh-CN.md:8`、`:41`、`:69`、`:102`。

设计把“全局库”列入内容寻址缓存，但现行契约中它还保存不可变来源、器件事实、binding 退役记录、
人工贴片修正。厂商查询缓存反而明确标注为非证据。它们的重建性、保留要求和一致性要求不同。

建议持久化分类改为：

- 项目/工作区可变状态：事务。
- 权威证据和全局事实：不可变记录或受控追加/退役，加可恢复索引更新。
- 派生缓存：可删除重建，内容寻址、幂等写入。
- 导出物：staging 与显式发布协议。

provider 允许写出的路径也应限定为事务/导出过程分配的临时空间；
“写到调用方给的路径”不能成为直接改活动项目的例外。

## A7 · 破坏式迁移必须有可执行恢复入口

依据：设计问题 1、2，L691–702。

不保留兼容层可以接受，但“旧格式一律拒绝”与“调用 reopen_generation_phase 恢复”之间缺一环：
若该入口也要先加载旧版 receipt，恢复动作本身可能无法执行。
从裸候选板重建也不等价于恢复 workspace 的约束、语义 handoff、规则来源和审计历史。

建议：

- 列出失效 artifact、可重建输入、需保留的权威状态，以及每项恢复命令及前置条件。
- 开始升级前保留完整工作区快照。恢复能力只为读取最小身份/定位数据而存在，不授权旧证据直接通过新 gate。
- 明确选择离线一次性重建工具，或允许读取最小旧状态的 recovery 入口；正常 mutation 继续 fail closed。
- 若要重建 routing-test 模板，保留原冻结输入用于历史对比，不能把重建后的资产当作同一把尺子。
- 稳定契约单位不能只有外层 envelope.schema_version；还应覆盖 kind/body、输入参数与接受策略语义。

## B · 模块边界和文档可顺手改进

1. `api.py` 继续只做 re-export。设计 L246、L486 写由 api.py 构造 context，
   与 AGENTS.md L125 的“无逻辑”冲突。改为 api 导出 app/context 的工厂或公开服务函数，构造逻辑不写进 api.py。
2. 不把状态机、授权、证据闭包、handoff、bundle 发布、Git checkpoint 全堆到 `app/sch_workflow.py`。
   迁移时按稳定职责保留中等粒度模块，例如 workflow、verification、publication；不按每个工具拆小文件。
3. 核心错误码不携带默认 MCP 工具调用策略。core 保留稳定 code 和结构化原因，app 根据项目状态生成恢复动作；
   transport 只做名字/参数的表示映射。这样底层不需要知道当前阶段、可见工具和参数绑定。
4. “transport 不计算 success”与 L373 的 wire 状态映射应改为：transport 可以执行固定、无业务裁决的投影；
   不得重新计算接受性。明确 MCP isError 与 CLI 退出码的映射，不能留到每个工具实施时各自选择。
5. 副作用静态测试采用固定 allowlist 并逐步缩减，同时说明它只是防回归，不是完整证明。
   `Path.write_*`/subprocess 扫描会漏掉 `open(...,'w')`、replace/copy、其他封装及间接副作用。
   用少量事务集成测试证明关键路径，不建立昂贵的通用静态分析器。
6. 增加短几何契约：单位/量化、变换、层、真实铜形状、曲线容差、未知图元处理和投影语义。
   共享输入规范与少量已有反例；review 保持独立判定，不共享 solver 的成功标记。
7. 失败证据独立于接受状态保留，绑定失败候选 hash 和 operation_id；回滚不能把唯一的诊断报告一起丢掉。
   compact 投影必须保留 status、complete、release/gate 结论、关键身份和证据引用。

## C · 对九个待决问题的建议

| 原问题 | 建议 |
|---|---|
| 1 公开工具兼容 | 可一次切换；先列消费者和完整契约版本范围，不能只承诺外层信封版本。 |
| 2 旧 artifact | 不做长期兼容层；先补 A7 的备份和可执行恢复路径，再让旧格式 fail closed。 |
| 3 冻结尺子 | 保留历史尺子；同时用当前 KiCad/review 证明工程正确性。operations 逐字节验收仅用于可确定重放的固定输入/预算场景。 |
| 4 raw apply | 赞成删除旁路，benchmark 改走临时 workspace；保留同样的冻结输入。 |
| 5 special neighbourhood | 本轮保持 exact，依赖闭包完成后独立实施。 |
| 6 expected hash 参数 | 赞成删除重复传参，前提是完整 digest、kind/body、绑定和事务消费检查都落实。 |
| 7 薄 CLI | 赞成；公开 app 入口自己执行授权，不依赖 MCP dispatch。 |
| 8 重复 parser/connectivity | 赞成删除，保留 KiCad 与独立 routing-review，以及明确的几何契约。 |
| 9 发布事务 + Git | 赞成集中编排；文件提交与 Git checkpoint 分别定义恢复语义，不能笼统承诺共同原子。 |

## D · 建议迁移顺序和最小验收

先加一个设计收口步骤：定稿 A1–A7 的状态/策略表、持久化边界、版本与恢复契约。
然后把 M1–M7 中的必要部分切成一个垂直闭环：一种 PCB plan → apply → 验证 → receipt → 重试查询。
闭环稳定后再按操作族迁移，不先让所有工具经历多轮错误/验证/outcome/plan 的形状变更。

M13 的纯 Rust 拆分独立进行；M15 的几何正确性修复、schema 清理、special freshness 优化拆开。
尤其不能继续称整个 M15 与其它步骤“无依赖”：special 重放涉及 M7 的 plan/freshness 契约。

定向测试只保留关键边界：required 检查缺失；单 writer 与跨项目拒绝；提交失败/恢复；
plan 消费与 receipt 同步；规则单独变化；一个旧状态恢复入口。尽量复用现有小夹具。
真实工程验证采用现有项目的 KiCad round-trip、DRC/ERC、对象重绑定和独立 review，
不建立穷举工程语义的大型合成测试系统。

本次仅新增本复审文档，没有修改原设计或生产实现，没有运行测试。
实施后的全量回归仍由用户运行；建议覆盖共享契约闭环完成点和最终交付点，
若发生新的跨模块语义变化，再补充相应回归范围，避免机械地反复全跑。
