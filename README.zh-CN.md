<div align="center">

# kicad-auto

**这个项目大部分是靠 vibe coding 写出来的。我主要提改进思路，大部分代码从没经过人工审查。**

项目还在早期 alpha 阶段，后续预计会有多次不兼容变更，架构也会继续调整。

把书面需求交给 agent，它可以从空白原理图一路做到 Gerber。AutoKiCad 能解析原理图、从数据手册提取引脚表，核对符号引脚和封装焊盘的映射，也会检查 PCB 上的去耦布局和回流路径。中间产物可以直接用 KiCad 打开，检查结果可以在评审报告里查看。
Agent 决定布线策略，Rust 布线器用 A* 启发式搜索路径，用 PathFinder 式拥塞协商为多条网络布线。

[![tests](https://github.com/OHNope/AutoKiCad/actions/workflows/tests.yml/badge.svg)](https://github.com/OHNope/AutoKiCad/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11–3.14](https://img.shields.io/badge/python-3.11%E2%80%933.14-blue)
![KiCad 11 / 10.99 nightly](https://img.shields.io/badge/KiCad-11%20%2F%2010.99%20nightly-314cb0)
![MCP server](https://img.shields.io/badge/MCP-server-black)

[English](README.md) · [演示](#演示) · [快速开始](#快速开始) · [工作原理](#工作原理) · [局限](#现状与局限)

</div>

## 演示

![kicad-auto 设计一块 4 层 ESP32-P4 板](assets/demo/kicad-auto-demo.gif)

完整回放（2 分 46 秒）：

https://github.com/user-attachments/assets/fb8ee5e3-3016-4bc7-b00b-930f175628a1

这是一次无人值守运行的回放，由 kicad-auto 记录的每次设计变更工具调用渲染而成。该电路板是一块以 M5Stack Stamp-P4（ESP32-P4）模组为核心、由 CAN 触发的相机记录仪主板：microSD 使用带开关的 LDO 电源轨，CAN 收发器带可选终端电阻，JST 电源和 CAN 连接器固定在指定板边，并设有四个安装孔。

| | |
| --- | --- |
| 人工输入 | 原理图和 PCB 两个阶段的书面提示词、厂商文档与 JLCPCB 叠层均事先给出，运行过程中未回答任何问题。 |
| 耗时 | 从空 KiCad 工程到通过评审并生成 Gerber 和钻孔文件，共耗时 26 分钟。相关器件的 datasheet 提取结果已在之前的运行中存入全局库。 |
| 工具调用 | 102 次 |
| 原理图 | 7 个功能块共 36 个器件，51 个网络标签，42 个未连接标记；ERC 0，评审门禁通过，阻塞项 0 |
| 电路板 | 72 × 72 mm，4 层 JLCPCB 叠层（In1 GND，In2 +5V），36 个封装，154 个焊盘 |
| 布线 | CAN_H/CAN_L 作为耦合对；21 个网络一次协商批量布线，38/38 连接，14 个过孔，无直角 |
| 铜皮 | 平面扇出（30 个 GND、7 个 +5V 过孔），外层 GND 铺铜，247 个缝合过孔 |
| 结果 | DRC 0，未连接 0，原理图一致性差异 0；PCB 评审通过，必须修复项 0 |

<p align="center">
  <img src="assets/demo/board-3d.jpg" width="49%" alt="生成电路板的 KiCad 3D 视图">
  <img src="assets/demo/copper-layers.jpg" width="49%" alt="生成电路板的四层铜">
</p>

以上数据均来自本次运行的日志与评审产物，并非仅取自视频字幕。这块电路板未经项目以外的人员评审，请仅将其视为工作流演示，而非参考设计。

## 它是什么，不是什么

kicad-auto 由一个 MCP server、一组 agent skill 和一个 Rust 布线引擎组成，由 Claude Code 或 Codex 等 agent 驱动。agent 负责工程决策（器件选型、功能块划分、网络走线规划），工具负责执行 KiCad 操作、校验每项结果，并拒绝任何未通过检查的产物。

- **它是**原理图优先的。流程从书面需求开始：可以由你直接编写，也可以从可信的参考原理图（图片、PDF 页面或 `.kicad_sch`）中提炼。
- **它是**可评审的。每个阶段都会输出 KiCad 文件，并附带与哈希绑定的证据：器件选型依据、符号对应的 datasheet 引脚表，以及每次评审通过的具体电路板。
- **它不是**一句话就能生成可制造电路板的工具。仍需要人写清需求、读懂评审结论。
- **它不是** KiCad 的替代品。每一步生成的文件都由你直接打开、编辑和掌控。

## 功能

**需求与原理图**
- 将参考原理图转为产品级设计需求，涵盖设计目的、架构、电源和接口边界、验收标准以及待确认问题（`$schematic-to-hardware-requirements`）。
- 通过分阶段门控状态机生成单页原理图，依次经过预检、器件选型、封装确定、拓扑、版面呈现与验证（`$sch-generation`）。
- 将 datasheet 引脚表和电气极限提取到按内容寻址的全局器件库，供后续运行复用（`$datasheets`）。
- 通过 ERC 和确定性检查评审原理图，在进入 PCB 阶段前给出门禁结论（`$sch-review`）。

**PCB**
- 基于通过评审的原理图在隔离工作区建板；每次修改均以哈希绑定补丁的形式作用于已知的电路板状态（`$pcb-generation`）。
- 布局采用 agent 确定的位置和朝向，经合法化与缩短调整后通过布局门禁。
- Agent 决定哪些网络一起布线，并根据布线反馈调整策略。Rust 引擎用 A* 搜索路径，以 PathFinder 式拥塞协商处理成批网络，也支持差分对与耦合对、等长调整、平面扇出、缝合过孔和拆线重布。
- 使用 KiCad 内置填充引擎生成区域和铺铜，对每个候选板执行 DRC 和连通性检查。
- 只读 PCB 评审，覆盖 DRC、连通性、布局、去耦几何、回流路径及发布阻塞项（`$pcb-review`）。

**制造与输出**
- 生成 JLCPCB 订单包：解析 LCSC 料号，按 JLCPCB 实际贴装器件拟合 CPL 旋转与原点，检查装配 DFM，输出 BOM、CPL 和 Gerber 压缩包（`$pcb-order-jlcpcb`）。
- 渲染运行回放视频，即上方演示效果（`$demo-video`）。
- 从完成或失败的运行中提取数据集，供后续评估使用（`$dataset-extraction`）。

## 快速开始

**环境要求**

| | |
| --- | --- |
| Python | 3.11–3.14，使用 [uv](https://docs.astral.sh/uv/) 管理（仓库固定为 3.12） |
| KiCad | 11 或受支持的 10.99 开发版。`kicad-cli` 会从 `PATH` 或标准安装路径查找（macOS 为 `/Applications/KiCad`，Windows 为 `C:\Program Files\KiCad\<version>`，Linux 为 `/usr/share/kicad` 或 Flatpak）。 |
| Rust | stable 工具链，用于构建 `routing-engine` 和 `routing-review` |
| Poppler | `pdfinfo` 和 `pdftotext`（Linux 安装 `poppler-utils`，macOS 运行 `brew install poppler`），用于读取 datasheet PDF |
| Agent | 支持加载 skill 的 MCP 客户端（已在 Claude Code 和 Codex 上测试） |

**1. 安装**

```bash
git clone https://github.com/OHNope/AutoKiCad.git kicad-auto
```

```bash
cd kicad-auto && uv sync --project kicad-auto-mcp && cargo build --release
```

`cargo build --release` 会将两个 Rust 程序构建至 `target/release/`，server 会自动定位。缺少这两个程序时，原理图工具仍可正常使用，布线工具会提示构建命令。如需使用其他路径下构建的程序，可设置 `KICAD_AUTO_ROUTING_ENGINE_BIN` 和 `KICAD_AUTO_ROUTING_REVIEW_BIN`。

**2. 连接 MCP server**

- **Claude Code** 在仓库目录启动时会自动读取仓库内的 `.mcp.json`。
- **Codex**（`~/.codex/config.toml`）：

  ```toml
  [mcp_servers.kicad-auto]
  command = "sh"
  args = ["-lc", "cd \"$KICAD_AUTO_REPO/kicad-auto-mcp\" && exec uv run kicad-auto-mcp"]
  env = { KICAD_AUTO_REPO = "/absolute/path/to/kicad-auto" }
  ```

- **其他 stdio MCP 客户端**：运行 `uv run --frozen --project <kicad-auto>/kicad-auto-mcp kicad-auto-mcp`。

调用 `server_info` 可确认已部署的工具。默认 profile 注册 223 个工具；如果客户端会预先加载全部 schema，应传入 `--profile sch|pcb|sch-review|pcb-review`（见 [kicad-auto-mcp/README.zh-CN.md](kicad-auto-mcp/README.zh-CN.md)）。

**3. 安装 skill**

```bash
for skill in skills/*/; do ln -s "$PWD/$skill" ~/.claude/skills/; done
```

Codex 以同样方式读取 `~/.codex/skills`。skill 脚本可使用任意 `python3` 运行，在仓库目录内会切换至锁定的 uv 环境重新执行。

**4. 运行**

可以向 agent 发送如下指令：

> Use `$sch-generation` in mode new for a project `esp32-s3-min` in this directory: an
> ESP32-S3-WROOM-1-N8 minimum system board, USB-C power and native USB, 3.3 V LDO, BOOT and RESET
> buttons, one status LED, all GPIOs on 2.54 mm headers. Then run `$sch-review`.

原理图通过评审后，继续运行 `$sch-semantic-analysis`、`$pcb-generation` 和 `$pcb-review`。各阶段之间均可在 KiCad 中打开文件进行检查和修改。

## 工作原理

```mermaid
flowchart TB
    A["Reference schematic<br/>or written brief"] --> B["$schematic-to-hardware-requirements<br/>design brief"]
    B --> C["$sch-generation<br/>phase-gated schematic"]
    C --> D{"$sch-review<br/>gate"}
    D -- pass --> E["$sch-semantic-analysis<br/>design intent"]
    E --> F["$pcb-generation<br/>placement, routing, zones"]
    F --> G{"$pcb-review<br/>gate"}
    G -- pass --> H["Published board<br/>Gerber, drill"]
    H --> I["$pcb-order-jlcpcb<br/>BOM, CPL, DFM"]
    D -- fail --> C
    G -- fail --> F
```

系统基于以下核心规则运行：

- **agent 决策，程序检查。** 器件角色、功能块划分与器件选型由 agent 根据 datasheet 和网络查询决定；程序负责校验可精确判定的事实，包括连通性、引脚表、封装焊盘、DRC、ERC 和布线几何。
- **一切绑定哈希。** 计划注明目标电路板哈希，应用于其他板时直接失败；评审记录其通过的具体电路板，handoff 记录其对应的原理图。过期结果一律拒绝，绝不复用。
- **候选板相互隔离。** PCB 工作在工程旁的独立工作区中进行。仅当通过评审的候选板发布时，活动板才会更新。
- **单工程单写入者。** 写入锁会直接拒绝第二个并发写入者，而非排队等待。
- **失败有明确类型。** 当 KiCad、布线器或 PDF 工具缺失或崩溃时，返回带错误码的错误，绝不返回看似成功的空结果。

## 与其他项目的比较

以下为其他开源 KiCad 与 AI 项目的对比，于 2026-11-27 对照各自源码核对：

| | kicad-auto | [KiCAD-MCP-Server](https://github.com/mixelpixx/KiCAD-MCP-Server) | [kicad-happy](https://github.com/aklofas/kicad-happy) |
| --- | --- | --- | --- |
| 形态 | MCP server + skill + Rust 布线器 | MCP server | 分析 skill + PR 评审 Action |
| 需求到原理图 | 有，分阶段门控，带评审门禁 | 手动调用工具 | 无 |
| 布线 | 自研 Rust 布线器（协商式、差分对、等长） | Freerouting | 无 |
| JLCPCB CPL 旋转拟合 | 有 | 无 | 不适用 |
| 层次原理图 | 不支持（单页） | 支持 | 不适用（仅分析） |

如果需要对 KiCad 进行广泛的直接控制（层次原理图、制造文件导出、实时 GUI 撤销），选择 KiCAD-MCP-Server；如果需要分析现有设计、运行 SPICE 仿真且使用 KiCad 5–10，选择 kicad-happy；如果需要在评审门禁约束下端到端生成设计，选择 kicad-auto。

## 现状与局限

kicad-auto 目前只有一位维护者。

- **仅支持 KiCad 11 / 10.99 nightly。** 区域填充和规则探测依赖稳定版 KiCad 10 中不存在的 API。
- **仅支持单页原理图。** 层次原理图和总线会被直接拒绝。
- **不支持仿真**与封装创建，MCP 也不支持导出 STEP、PDF、ODB++ 或 IPC-2581。
- **以 JLCPCB 为中心的选型。** 器件查询和下单依赖 JLCPCB 与 EasyEDA 公开但未文档化的非官方接口，随时可能变更或失效。
- **平台支持。** 开发平台为 macOS，CI 运行在 Linux 上；Windows 具备可移植的路径处理，但缺乏端到端测试覆盖。
- **上下文开销。** 完整工具面较大，对于会预先加载全部 schema 的客户端，请使用启动 profile。

## 仓库结构

| 路径 | 内容 |
| --- | --- |
| `kicad-auto-mcp/` | Python MCP server（`kicad_auto_mcp`）、测试和锁文件 |
| `routing-engine/`、`routing-review/` | Rust 布线引擎和只读布线评审（同一 Cargo workspace） |
| `skills/` | agent skill，每个 skill 占一个目录 |
| `docs/` | 产物契约与参考说明（英文，附 `.zh-CN.md` 中文版） |
| `benchmarks/routing/` | 布线基准测试工具与 [ColdFire 整板基线](benchmarks/routing/coldfire.md) |
| `templates/kicad-project/` | 带发布工作流的 KiCad 工程仓库模板 |

## 开发

```bash
uv run --project kicad-auto-mcp python -m pytest kicad-auto-mcp/tests skills/*/tests tests
```

```bash
cargo test --release --workspace
```

默认测试会跳过较重的真实板和布线测试（设置 `KICAD_AUTO_TEST_FULL=1` 可运行），在未安装 KiCad 的机器上也会跳过标记为 `kicad` 的测试。CI 会安装 KiCad nightly，并在每次推送到 `main` 及每个 pull request 上运行默认测试。

新增或重命名的 MCP 工具须在 `kicad-auto-mcp/src/kicad_auto_mcp/runtime/toolsets.py` 中归类。skill 脚本只能通过 `kicad_auto_mcp.api` 导入 `kicad_auto_mcp`。完整仓库规则见 [AGENTS.zh-CN.md](AGENTS.zh-CN.md)（[English](AGENTS.md)）。

## 参与贡献

欢迎提交 issue 和 pull request。反馈 bug 时请附上 KiCad 版本、所用 agent 以及出错工具的返回内容（kicad-auto 的错误包含错误码和恢复建议）。较大改动请先开 issue 讨论，因为 `docs/contracts/` 中的产物契约由多个模块和 skill 共用。

## 许可证

[MIT](LICENSE)。kicad-auto 通过 `kicad-cli` 和 KiCad 的 IPC API 驱动 KiCad（GPL-3.0），不包含任何 KiCad 代码。

## 致谢

基于 [KiCad](https://www.kicad.org/)、[kicad-python](https://gitlab.com/kicad/code/kicad-python)、[Model Context Protocol](https://modelcontextprotocol.io/) Python SDK 和 [uv](https://docs.astral.sh/uv/) 构建。
