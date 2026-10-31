---
name: schematic-to-hardware-requirements
description: 从原理图截图、PDF 原理图页或 KiCad 原理图中反推产品级硬件设计需求，生成可直接交给硬件工程师或 sch-generation 的中文设计 brief。用于解释原理图的设计目的、边界、取舍、验收标准和待确认问题，而不是复述 datasheet 连线细节。
---

# 原理图需求反推

把最终原理图看作已经做出的产品决策的证据，不是逐项抄写的需求清单。输出应当像工程师开始画图前拿到的设计 brief：保留会改变系统方案的约束，把普通电路实现留给工程师、datasheet 和 reference design。

## Public Contract Boundary

During normal skill execution, do not open, read, search, grep, import, or inspect any `.py`
implementation file, including `kicad-auto-mcp` source and this skill's `scripts/`, to discover or
reconstruct an API schema, payload, behavior, default, error semantic, capability, workflow order,
or requirement. Treat a documented Python script path as an executable public entry point, not as
API documentation.

Use only this skill and its linked workflow/reference/schema documents, runtime-exposed MCP tool
descriptions and input schemas, capability registries, and documented CLI help/structured output.
If those public surfaces are missing or contradictory, stop and report the MCP/API/documentation
gap; do not fill it by reading implementation source. Inspect source only when the user explicitly
asks to debug, modify, or test that implementation, and do not treat unexposed behavior found there
as a workflow contract.

## 抽象原则

先从图中提取候选决策，再决定应当以哪一层表达：

- 保留方向性决策：板卡定位、模块或裸芯片策略、核心平台、供电入口和功率等级、通信角色、下载调试策略、外部接口类别、可靠性目标、成本/尺寸/量产取舍，以及明确排除的能力。
- 只在会改变方案或验收时保留实现约束，例如必须使用 native USB、必须从 USB 取电、必须预留调试口、外接线缆需要 ESD 防护。
- 不把最终图纸细节写成前期需求：位号、阻容值、TVS 型号、普通上下拉/去耦、晶振、GPIO 编号、网名、连接器针数、布局或“某器件接某 pin”。除非它们是既有接口兼容性的硬约束。

检验方法：删掉一条后，工程师是否可能选择完全不同的系统架构或交付出用途不同的板子？如果会，保留；如果只影响画法、参数或 PCB 细节，通常删去。

## 输入与取证

1. 读取用户提供的截图、PDF 页或 KiCad 原理图。关注可读的丝印、网络名、连接器、模块边界、保护器件和电源树，但只把它们当作设计意图的证据。
2. 分辨率不足、型号或网络名无法看清时，说明局限。不要臆造器件型号、供电范围、协议能力或目标应用。
3. 只有在某项器件能力或标准确实影响结论时，查 datasheet、reference design、design guide 或相关规范。查证用于理解意图，最终输出仍停留在需求层。
4. 在每条结论中标明可信度：`截图明确可见`、`合理推断` 或 `需要确认`。后两者必须使用相应的谨慎措辞。

常规去耦、晶振、上拉/下拉、ESD 推荐连法和芯片 pin function 不是甲方需求。它们只有能说明更高层选择时才值得提及，例如“面向外部线缆，需要基础 ESD 耐受”。

## 分析顺序

按系统边界优先的顺序分析：

1. 板子定位：最小系统、开发板、验证板、核心板、量产产品板或子模块。判断它是否含有完整产品所需的人机、传感、负载和可靠性子系统。
2. 核心方案：裸 IC 还是模块；RF、电源、存储或 USB 的复杂性是否被模块或成品芯片覆盖。
3. 供电边界：输入来源、主要电压轨、是否只供板载逻辑、是否需要对外供电。
4. 连接、下载和调试：native USB 或 USB-UART、自动或手动下载、boot/reset、调试器接口和测试点。表达目标体验，不反推固定的小电路。
5. 扩展与外设：开放的总线或能力、保留范围、排针/连接器/测试点服务于扩展、生产测试还是实验便利性。
6. 保护与环境：从保险丝、TVS、ESD、反接/过流结构推断接口暴露程度和可靠性目标；没有证据时不增加要求。
7. 有意省略：只对有证据支持的范围写“不要做”；仅仅未画出的功能写为“未显示，需要确认”。
8. 优先级与验收：从模块选型、接口、保护等级和电路简化程度判断易打样、成本、扩展性、可靠性或量产的排序。

官方参考设计比截图复杂时，说明哪些复杂性已封装在模块中，哪些功能没有进入本项目，不自动把官方参考设计全部加进需求。

## 输出格式

始终用中文输出以下五个一级标题。对同一事实不要跨章节重复堆砌；重点说明为什么、要达到什么、不能偏离什么。

# 一、这张 schematic 最像是在做什么

用 1–3 句话给出用途、板卡形态和成熟度。先给结论，再列最关键的图中证据。无法判断时描述可见范围，不猜应用场景。

# 二、从原理图倒推出来的核心设计目标

列 3–8 条一级或二级决策，使用以下格式：

- 目标：……
  依据：……（可提模块、网络、连接器或器件，不复述连线）
  这意味着要告诉工程师：……（设计方向、边界或能力目标，不是 pin 连线或元件参数）

每条应包含可信度。必要时补充“参考设计简化说明”。

# 三、需要明确告诉工程师的需求

写成能够指导架构和原理图设计、同时允许工程师完成常规细节的需求说明。必须使用以下二级标题：

## 1. 板子定位

## 2. 主控/核心器件选择

若使用模块，明确“使用模块，不是裸芯片”，并说明由模块覆盖的复杂部分。

## 3. 电源输入和电源树

说明来源、电压轨、功率/负载等级与是否对外供电；不规定去耦值、稳压器型号或具体拓扑。

## 4. 通信/下载/调试方式

说明 native USB 或 USB-UART、下载体验、调试能力和是否需要手动 boot/reset。无法判断时列为待确认。

## 5. 外部接口和 GPIO 使用范围

说明需要引出或保留的接口能力，以及扩展或测试目标。只有与既有线束、模块或软件 pin map 兼容性绑定时，才要求具体针脚或针数。

## 6. 保护和可靠性要求

只列明确可见或合理推断的 ESD、过流、反接、TVS、浪涌要求和适用场景。

## 7. 明确不要做的东西

列有证据支持的范围外项目；不确定的项目写“未显示，需要确认”。

## 8. 设计优先级

按优先级说明主要取舍和证据。只在确实决定方案时讨论尺寸、成本、扩展性、抗干扰和量产可靠性。

## 9. 交付物

默认要求 KiCad 或 Altium 源工程、schematic、PCB layout、BOM、Gerber、pick-and-place、ERC/DRC 结果和简短 bring-up 文档。纯概念验证时说明可选项和待确认项。

## 10. 验收标准

给出可测且与可见功能对应的标准，例如电压轨稳定、USB 被主机识别、可下载并运行最小程序、boot/reset 或调试口有效、接口通信和关键测试点正确。不要承诺图中没有的功能。

# 四、可以直接发给工程师的最终版本

压缩为一段完整的中文工程需求说明，语气像设计发起人在工程师画原理图前发送的任务书。必须包括：板卡定位、核心器件/模块策略、电源和接口边界、不做的范围、优先级、交付物和验收。保留关键待确认项，不写 datasheet 级 pin 连接或最终图纸细节。

该段可直接作为 `$sch-generation` 的需求输入；在调用前由用户确认或改写其中的推断和待确认项。

# 五、需要向用户确认的问题

最多列 10 个高影响问题，只问会改变架构、供电、接口、制造策略或验收的问题。优先询问量产还是打样、自动下载、GPIO 引出、对外 3.3 V 供电、LED/按键、电池、调试接口、外壳和接口暴露环境。不要询问 datasheet 或截图已可直接回答的 pin 细节。

只有在需求边界存在高风险歧义或明显冲突时，简短提示其影响，例如输入标称与核心器件允许范围不匹配、USB 角色不清楚、对外接口没有足够保护。不要把输出写成电路审查报告，也不要擅自修正电路。
