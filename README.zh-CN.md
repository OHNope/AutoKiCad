# kicad-auto

[English](README.md)

`kicad-auto` 是一套以 KiCad 原理图为中心的协作工作流：先从一张经过人工验证的优秀原理图中提炼产品需求，再把需求交给原理图生成流程。仓库同时提供支持该流程的 MCP 服务、skill 和审查工具。

## 现在怎样使用

这不是“给一句话就画出可生产电路”的工具。最稳定的输入是一张人工画好、经过验证的原理图图片、PDF 页或 KiCad 原理图。它把已有设计中的产品决策变成可讨论、可修改的需求，再生成新的可审查候选原理图。

1. 准备一张优秀的参考 schematic。图片需要能看清主芯片或模块、电源入口、接口和关键保护电路；看不清的内容应当保留为待确认项。
2. 调用 `$schematic-to-hardware-requirements`，附上参考图。它会输出中文设计 brief，并给出一段可以直接转发给硬件工程师或模型的最终需求提示词。它提炼板卡定位、核心方案、供电和接口边界、优先级、交付物和验收标准，不把元件位号、阻容值或 GPIO 连线伪装成前期需求。
3. 审阅并补全需求中的“需要确认”项。尤其是量产目标、供电范围、外设边界、调试方式和接口暴露环境。
4. 将最终需求提示词交给 `$sch-generation`。该 skill 创建单页 KiCad schematic 候选，并通过预检、资料与封装解析、连接验证、语义分析和 `$sch-review` gate 留下可恢复的证据链。
5. 在 KiCad 中人工审阅和修改候选图。要继续到 PCB，先运行 `$sch-semantic-analysis`，再按 `$pcb-generation`（含摆放与布线）和 `$pcb-review` 的流程处理隔离的 PCB candidate。

`schematic-to-hardware-requirements` 的输出是设计输入，不是对参考图的电路抄写，也不是 ERC/DRC 报告。它的作用是保留会改变系统方案的决定，并让实现细节仍由工程师和 datasheet 决定。

## 一次实际运行

下面是一块 ESP32-S3-WROOM-1-N8 最小系统板的实测记录。整次流程耗时约 1 小时：先给出需求提示词，再生成 KiCad 原理图，最后在 KiCad 中运行 ERC。该次 ERC 结果为 0 个 violations。

需求提示词明确了模块策略、USB-C 供电与 native USB、手动 Boot/Reset、基础 ESD 保护，以及“优先简单、低成本、易打样”的边界。

![ESP32-S3 最小系统的生成需求提示词](assets/esp32-s3-example/generation-prompt.png)

生成结果为单页 ESP32-S3 最小系统原理图，包含 USB-C、5 V 到 3.3 V 电源、ESP32-S3-WROOM-1-N8、手动 Reset/Boot 和关键去耦。

![生成的 ESP32-S3 最小系统 KiCad 原理图](assets/esp32-s3-example/generated-schematic.png)

最后在 KiCad Electrical Rules Checker 中完成 ERC，本次运行没有 errors 或 warnings。

![KiCad ERC 显示 0 个 violations](assets/esp32-s3-example/erc-clean.png)

## 环境与安装

需要：

- Python 3.11–3.14（仓库固定使用 3.12）
- [uv](https://docs.astral.sh/uv/)
- KiCad 11 或受支持的 10.99 开发版（`kicad-cli` 从 `PATH` 或标准安装位置查找）
- [Rust](https://rustup.rs/) stable 工具链（构建 PCB 布线用的两个二进制）
- Poppler 命令行工具 `pdfinfo` / `pdftotext`（Linux 装 `poppler-utils`，macOS 用 `brew install poppler`），读取 datasheet PDF 时需要

克隆仓库后，在 MCP 子项目中安装锁定依赖：

```bash
git clone https://github.com/OHNope/AutoKiCad.git kicad-auto
cd kicad-auto/kicad-auto-mcp
uv sync
uv run kicad-auto-mcp
```

`uv sync` 读取 `pyproject.toml` 和 `uv.lock`，不需要手工维护 Python 虚拟环境。停止前台进程后即可继续配置 MCP。

PCB 布线与铜皮检查由两个 Rust 程序完成：布线引擎 `routing-engine` 和检查器 `routing-review`，
二者同属仓库根目录的 Cargo workspace。在仓库根目录执行：

```bash
cargo build --release
```

服务会在所属 checkout 的 `target/release/` 下自动找到它们；二进制放在别处时，用
`KICAD_AUTO_ROUTING_ENGINE_BIN` 与 `KICAD_AUTO_ROUTING_REVIEW_BIN` 指向。未构建时，原理图工具照常可用，
依赖布线的 PCB tool 会报错并给出构建命令。

`kicad-cli` 优先从 `PATH` 查找，其次是各平台的标准安装位置（macOS 的 `/Applications/KiCad`、Windows 的
`C:\Program Files\KiCad\<版本>`、Linux 的 `/usr/share/kicad` 或 Flatpak）。

### 配置 Codex MCP

在 Codex 的 MCP 配置中设置仓库路径，再用 shell 包装器进入 MCP 子目录。把示例中的路径替换为本机克隆位置；路径不应写回仓库。

```toml
[mcp_servers.kicad-auto]
command = "sh"
args = ["-lc", "cd \"$KICAD_AUTO_REPO/kicad-auto-mcp\" && exec uv run kicad-auto-mcp"]
env = { KICAD_AUTO_REPO = "/absolute/path/to/kicad-auto" }
```

macOS 和 Linux 可直接使用该配置。Windows 请使用等价的 PowerShell 启动命令，或从 `kicad-auto-mcp` 目录运行 `uv run kicad-auto-mcp`。配置完成后，重启或重新加载 MCP 客户端，并调用 `server_info` 确认服务和已部署 tools。

Claude Code 在 checkout 中启动时通过仓库根的 `.mcp.json` 自动发现本服务。

把 `skills/` 下的每个 skill 目录链接到 agent 的 skills 目录（Claude Code 为 `~/.claude/skills`，Codex 为
`~/.codex/skills`）。skill 脚本可由任意 `python3` 启动：在 checkout 中缺依赖时会经 uv 切换到锁定环境；
复制到别处的 skill 则经已安装的 `kicad-auto-mcp python` 运行（`uv tool install ./kicad-auto-mcp`）。

全局 datasheet/参数库默认位于用户目录下的 `.kicad-auto/library`。需要改位置时设置 `KICAD_AUTO_GLOBAL_LIBRARY_CONFIG` 指向一份配置文件；该文件中的 `root` 可以是任意本机可写目录。参见 [sources-footprints.md](skills/sch-generation/references/sources-footprints.md)。

## 目录

| 路径 | 内容 |
| --- | --- |
| `kicad-auto-mcp/` | Python MCP 服务、锁定依赖和定向测试 |
| `skills/schematic-to-hardware-requirements/` | 从参考原理图提炼产品级需求的中文 skill |
| `skills/sch-generation/` | 原理图生成工作流与证据、恢复、交接契约 |
| `skills/sch-review/` | 原理图审查 gate |
| `skills/sch-semantic-analysis/` | 从已冻结原理图恢复设计意图并发布 PCB guidance |
| `skills/pcb-generation/` | 隔离 PCB candidate 的 workspace、元件摆放、布线、填铜与验证 |
| `skills/pcb-review/` | PCB 只读审查和修复意图 |
| `skills/pcb-order-jlcpcb/` | 从完成的板子生成可审查的 JLCPCB PCB+PCBA 订单包（选料、贴片旋转修正、DFM、BOM/CPL） |
| `skills/datasheets/` | datasheet 结构化提取与参数证据 |
| `skills/dataset-extraction/` | 每次生成运行结束时把运行抽取进数据集（`~/.kicad-auto/datasets`），并可还原用例 |
| `skills/demo-video/` | 逐帧录制一次 kicad-auto 运行（每次改动项目文件的工具调用一帧），渲染成 1920×1080 回放视频 |
| `docs/` | artifact 契约与参考说明（英文；中文版为同目录的 `.zh-CN.md`） |

每个 skill 都在自己的 `SKILL.md` 中声明了公开契约边界。正常使用 skill 时，以 skill 文档、引用的 schema、公开 CLI 输出和 MCP tool schema 为准，不通过阅读 Python 实现来猜测接口。

## 开发

MCP 服务在 `kicad-auto-mcp/` 中维护。在仓库根目录运行默认测试集（与 CI 相同），或只运行与改动直接相关的测试文件：

```bash
uv run --project kicad-auto-mcp python -m pytest kicad-auto-mcp/tests skills/*/tests tests
```

```bash
cargo test --release --workspace
```

仓库默认不在每次改动后自动跑全量测试。涉及公共 MCP 接口、共享 parser、状态/freshness 规则或交付前，请由维护者另行安排全量回归。协作约束和测试范围在 [AGENTS.zh-CN.md](AGENTS.zh-CN.md)（英文版 [AGENTS.md](AGENTS.md)）中。

## 许可证

[MIT](LICENSE)。
