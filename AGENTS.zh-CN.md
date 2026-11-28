# AGENTS.md

[English](AGENTS.md)

本文件约束整个 `kicad-auto` 仓库的开发与验证方式。子目录存在更具体的 `AGENTS.md` 时，同时遵守
子目录规则。

## 测试范围策略

默认按变更影响范围选择测试，不在每个 task 后机械运行全量测试。

用户约定：Codex 后续只运行新增函数、修改函数及直接受影响模块的点对点定向单元测试，不自动运行
全量测试。即使变更涉及 freshness、公共契约、跨模块结构或交付前验证，也只报告建议的全量回归范围，
由用户自行执行全量测试。只有用户在当前 task 中再次明确要求 Codex 运行全量测试时，Codex 才执行。

1. 没有 breaking change 时，只运行新增函数、修改函数及直接受影响模块的定向测试。单一能力的
   向后兼容增量，包括新增 MCP tool、为 capability manifest 增加字段或扩展可选输出，默认不因此
   升级为全量测试；只需覆盖新增行为和直接受影响的 tool/capability 测试。
2. 修复定向测试失败后，优先重跑失败测试和相关测试文件，不自动扩大到全仓回归。
3. 出现以下任一情况时，建议用户自行运行全量测试，但 Codex 不自动执行：
   - 对公共 API、MCP tool surface 作 breaking change，或修改 artifact/schema major 语义、跨模块
     核心数据结构。
   - 修改 shared parser、mutation transaction、gate truth table、对象身份或 freshness 规则。
   - 变更可能影响多个既有模块，且无法用明确的定向测试集合覆盖。
   - 用户在当前 task 中明确要求全量回归时，可由 Codex 执行。
   - 准备 release、合并或交付前的最终验证。
4. 新增能力必须补对应定向测试；不能用已有全量测试通过代替新增行为的直接覆盖。
5. 交付说明中写清实际运行了哪些定向测试。未满足上述触发条件时，不需要额外声明“未运行全量测试”。

用户补充约定：避免过度审计和反复检查；同一变更不重复运行已经通过的定向小测试，
只保留能直接验证当前修改的最小测试集合。

补充约定：语义分析、设计意图和启发式规则优先通过契约审查、schema/validator 边界以及后续真实 run
验证，不为穷举语义组合构建高成本测试夹具。Codex 默认只为新增或修改的基础 API、关键 gate、freshness、
对象绑定和 artifact closure 补少量点对点测试；测试不得明显拖慢主体能力开发。后续 run 暴露的问题再补最小
回归用例。

进一步约定：单元测试的目标是证明新增 API 可以被注册、调用并完成最小事务闭环，且关键 fail-closed
边界没有失效；不以大量 synthetic fixture、穷举算法组合或追求高覆盖率来证明 PCB/schematic 工程结果
正确。布局、布线、填铜、回流路径、特殊网络和复杂几何的实际正确性以真实生产项目 run、KiCad
round-trip、DRC/ERC、对象重绑定、连通性证据和独立 review 为主。生产 run 暴露问题后，只补能稳定复现
该问题的最小回归测试，不提前构造明显拖慢开发的高成本测试体系。

这里的 breaking change 指可能破坏既有调用方、artifact 兼容性、持久化状态、gate 结论、对象绑定、
KiCad round-trip 或跨模块契约的变化，不仅限于函数签名变化。

## 文件规模与模块边界

避免让单个源文件持续膨胀为难以审查和维护的超大文件。文件同时承载多个清晰职责时，应按稳定的功能边界
拆分，例如将运行时装配、工作流、读工具、写工具和验证工具分开；入口文件只负责装配和兼容导出。

拆分应保持中等粒度：优先形成内部高内聚、模块间低耦合的功能模块，不为单个小函数或仅被一处使用的简单
辅助逻辑单独建文件。新增功能前先判断应归入现有模块还是形成新的完整职责，避免超大文件和过度碎片化。

`kicad-auto-mcp/src/kicad_auto_mcp` 按层分成子包，自下而上：`core`（与领域无关的文件 I/O、哈希、几何、
S-expression、kicad-cli 封装与 KiCad 安装发现）→ `sch`（原理图解析、连通性、编辑、呈现、语义投影、
review 检查、符号与封装库）→ `pcb`（板解析、设计规则、布局、布线、铺铜、workspace 提交协议）→ `app`
（应用服务：每个模块拥有一族完整操作，包括授权、写锁、暂存执行、验证策略、提交与结果，schematic
generation 状态机也在这里）→ `runtime`（FastMCP 实例、tool 表面与可见性、dispatch、错误信封与响应投影）
→ `tools`（注册 `@mcp.tool()` 的模块：适配参数、调用一个应用服务、投影其结果）。包顶层只留入口与装配：`api.py`、`server.py`、`tool_registry.py`、
`tool_cli.py`、`_skill_runtime.py`。模块只能导入同层或更低层的模块；下层需要上层的东西时，把共享部分
下移，不反向导入。跨子包使用的名字必须是公开名（无下划线前缀）。新模块放进职责所属的子包，不新建顶层
模块；移动模块时直接改所有引用，不留旧路径的兼容 shim。`kicad-auto-mcp/tests/test_import_graph.py`
断言导入图无环、只向下导入、没有函数内导入。

对项目的每次写入都经过持有该项目写锁的应用服务（`core/writer_lock.py`，锁文件
`<project>/.kicad-auto/writer.lock`）：每个项目只有一个 kicad-auto writer，第二个直接以 `writer_busy`
失败，不等待。受治理的原理图操作在自己的入口调用 `app/sch_workflow.authorize`；tool 列表和 dispatch
gate 只是提前报错。

外部进程只由 provider adapter 启动（`core/cli.py` 的 kicad-cli、`core/git.py`、`core/pdf_tools.py`、
`core/http_fetch.py`、pcbnew 规则探针、routing engine 与 review 桥、渲染器）。adapter 返回 typed 结果，
或抛出 `ProviderUnavailable`（缺失、崩溃、超时、没有报告，绝不当作空结果）或带 code 的拒绝；skill
只经 `kicad_auto_mcp.api` 使用 provider。`kicad-auto-mcp/tests/test_side_effect_boundaries.py`
守住这份白名单。

## MCP tool 表面

新增或重命名 `@mcp.tool()` 时必须同步在 `kicad_auto_mcp/runtime/toolsets.py` 的 `GROUPS` 中恰好声明一次。
`tests/test_toolsets.py` 对活注册表断言这个划分，未分类的 tool 会直接让测试失败，而不是静默落入
或落出某个启动 profile。若该 tool 属于 schematic generation 状态机治理范围，还要在
`app/sch_workflow.ALLOWED_API_IDS` 的对应 phase 中授权，否则它在 workflow 活跃期间不可见也不可
调用。tool 的 description 与 input schema 直接计入每个会话的固定上下文成本，写描述时按此权衡长度。
详见 `docs/mcp-toolsets.md`。

## Skill 的公开契约边界

仓库内每个 `skills/*/SKILL.md` 都必须包含 `## Public Contract Boundary` 章节，并约束普通
skill workflow 只能根据 `SKILL.md`、其引用的 workflow/reference/schema 文档、运行时公开的 MCP
tool description/input schema、capability registry，以及脚本的公开 CLI help/结构化输出来理解和调用能力。

普通 skill 执行期间，禁止为发现或反推 API schema、payload、行为、默认值、错误语义、capability、
workflow 顺序或需求而打开、读取、搜索、grep、import 或检查任何 `.py` 实现文件，包括
`kicad-auto-mcp` 源码和 skill 自带的 `scripts/`。文档中列出的 Python 脚本只能作为公开可执行入口调用，
不能被当成 API 文档。公开契约缺失或互相矛盾时必须报告 MCP/API/文档缺口，不能通过源码补齐。

只有用户明确要求调试、修改或测试实现时，才允许在该实现任务的必要范围内检查相关源码；源码中未通过
公开接口暴露的行为仍不能被普通 workflow 当作可用契约。

在代码层面，`skills/*/scripts/` 与 `skills/*/tests/` 只能以 `from kicad_auto_mcp.api import ...`
使用 `kicad-auto-mcp`，不得 import 任何其他 `kicad_auto_mcp.*` 模块。`kicad_auto_mcp/api.py` 是唯一的
Python 级公开接口：只做显式 re-export、不含逻辑，`__all__` 与 skills 实际导入的名字一致；skill 需要新符号
时先在 `api.py` 导出再导入，不再需要的符号同时从 `api.py` 删除。`kicad-auto-mcp/tests/test_public_api.py`
扫描 `skills/` 强制执行这一边界。`api.py` 只约束代码依赖，不是契约文档：普通 skill workflow 仍不得读取它来
理解行为。

## Sub-agent 委派边界

本节只约束 skill workflow 之外的普通开发任务，例如修改 `kicad-auto-mcp` 源码、补定向测试、
查阅文档或排查构建问题。五条流程内部的并行委派由各 skill 的 `references/concurrency.md`
与 `references/worker-protocol.md` 规定，本节不重复也不覆盖它们。

1. 只读的广度检索默认可直接委派，无需事先征求用户同意：跨文件搜索、清点某类调用点、定位实现位置、
   确认命名约定等主上下文只需要结论、不需要文件正文的任务。
2. 写操作一律不委派。文件修改、提交、发布，以及任何 freshness 判定或 confirmation，由主上下文独占。
   这与编排者独占 mutation 的原则一致：worker 的产出是待验证的候选，不是已完成的工作。
3. 依赖 generation workspace、phase token 或 semantic handoff 状态的任务不委派。冷启动的 sub-agent
   无法从零重建这些绑定，典型失败是重复创建 workspace 或跳过 inspect 入口直接写入，且不会报错。
4. 委派不可用时降级为串行执行，不得因此丢弃任何 scope。

跨 sub-agent 边界传递的内容遵循与阶段边界重置相同的纪律：只传标识符、路径与 hash，不传自由文本；worker 回传的正文在结果落盘
并 join 之后即可丢弃，保留 packet 的 `path` 与 `sha256`。

## 项目状态只放在 slotledger

长期决策和交接都通过 slotledger 的 MCP 工具记录在 slotledger 里（用法见
`.claude/skills/slotledger/SKILL.md`）。slotledger 的配置和状态（`.project/`、`STATUS.md`、slotledger skill、hook
和 MCP 条目）只留在维护者本地的 checkout 里，从不纳入 git；没有 slotledger 工具时，本节其余规则照样适用。不要写 handoff、PLAN、TODO 或笔记文件，包括会话之间的笔记（不用
`.claude/handoff/`），也不要把项目状态放进 agent 记忆（Claude 的 auto memory、Codex memories）。长期决策用
`record` 记录；只有用户说是交接时，才用 `handover` 把未完成的工作交出去。`STATUS.md` 由 `.project/events.jsonl` 生成，两者都不要手改。
