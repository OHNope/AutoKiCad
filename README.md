<div align="center">

# kicad-auto

**This project is mostly vibe-coded. I mainly suggest what to improve, and most of the code has never had a human review.**

This is an early alpha. Expect breaking changes and more work on the architecture.

Give an agent written requirements and it can take a KiCad project from an empty schematic to Gerber files.
AutoKiCad reads schematics and extracts pin tables from datasheets. It checks symbol-to-footprint pin mapping,
decoupling layout, and return paths. You can open the intermediate files in KiCad and read the review findings.
The agent sets the routing strategy for an in-house Rust router that uses A* search and PathFinder-style congestion negotiation.

[![tests](https://github.com/OHNope/AutoKiCad/actions/workflows/tests.yml/badge.svg)](https://github.com/OHNope/AutoKiCad/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11–3.14](https://img.shields.io/badge/python-3.11%E2%80%933.14-blue)
![KiCad 11 / 10.99 nightly](https://img.shields.io/badge/KiCad-11%20%2F%2010.99%20nightly-314cb0)
![MCP server](https://img.shields.io/badge/MCP-server-black)

[中文说明](README.zh-CN.md) · [Demo](#demo) · [Quick start](#quick-start) · [How it works](#how-it-works) · [Limitations](#status-and-limitations)

</div>

## Demo

![kicad-auto designing a 4-layer ESP32-P4 board](assets/demo/kicad-auto-demo.gif)

Full replay (2 min 46 s):

https://github.com/user-attachments/assets/fb8ee5e3-3016-4bc7-b00b-930f175628a1

A replay of one unattended run, rendered from kicad-auto's recording of every design-changing tool
call. The board is a CAN-triggered camera recorder main board built around an M5Stack Stamp-P4
(ESP32-P4) module: microSD on a switched LDO rail, a CAN transceiver with a selectable terminator,
JST power and CAN connectors on fixed edges, and four mounting holes.

| | |
| --- | --- |
| Human input | Written schematic and PCB prompts, vendor documents, and the JLCPCB stackup, all provided up front. No questions answered during the run. |
| Wall time | 26 minutes from an empty KiCad project to a reviewed board with Gerber and drill files. Datasheet extractions for these parts were already in the global library from an earlier run. |
| Tool calls | 102 |
| Schematic | 36 parts in 7 functional blocks, 51 net labels, 42 no-connects; ERC 0, review gate passed with 0 blockers |
| Board | 72 × 72 mm, 4-layer JLCPCB stackup (In1 GND, In2 +5V), 36 footprints, 154 pads |
| Routing | CAN_H/CAN_L as a coupled pair; 21 nets in one negotiated batch, 38/38 connections, 14 vias, no right angles |
| Copper | Plane fan-out (30 GND, 7 +5V vias), outer GND pours, 247 stitching vias |
| Result | DRC 0, 0 unconnected, schematic parity 0; PCB review passed with 0 must-fix items |

<p align="center">
  <img src="assets/demo/board-3d.jpg" width="49%" alt="KiCad 3D view of the generated board">
  <img src="assets/demo/copper-layers.jpg" width="49%" alt="The four copper layers of the generated board">
</p>

These numbers come from the run's logs and review artifacts, not the video captions alone. No one
outside the project has reviewed this board; treat it as a workflow demonstration, not a reference
design.

## What it is, and what it is not

kicad-auto combines an MCP server, agent skills, and a Rust routing engine, driven by an agent such
as Claude Code or Codex. The agent makes the engineering decisions (which part, which block, which
net goes where); the tools perform the KiCad operations, verify every result, and reject anything
that fails checks.

- **It is** schematic-first. You start from a written brief: either your own, or one extracted from
  a trusted reference schematic (an image, a PDF page, or a `.kicad_sch`).
- **It is** reviewable. Every stage writes a KiCad file alongside hash-bound evidence: where each
  part choice came from, which datasheet pin table a symbol follows, and which review passed which
  board.
- **It is not** a one-line prompt to a manufacturable board. You still have to write clear
  requirements and read the review.
- **It is not** a replacement for KiCad. You open, edit, and own the files at every step.

## Features

**Requirements and schematic**
- Turns a reference schematic into a product-level design brief covering purpose, architecture,
  power and interface boundaries, acceptance criteria, and open questions
  (`$schematic-to-hardware-requirements`).
- Generates a single-sheet schematic through a phase-gated state machine: preflight, part sourcing,
  footprint resolution, topology, presentation, and verification (`$sch-generation`).
- Extracts datasheet pin tables and electrical limits into a global, content-addressed part library
  reused across runs (`$datasheets`).
- Reviews schematics with ERC and deterministic checks, producing a gate verdict before PCB work
  can start (`$sch-review`).

**PCB**
- Builds the board in an isolated workspace from the reviewed schematic, applying every change as a
  hash-bound patch against a known board state (`$pcb-generation`).
- Places components using agent-chosen poses, a legality and shortening pass, and a placement gate.
- The agent chooses which nets to batch and how to respond to routing feedback. The Rust engine uses
  A* for path search and PathFinder-style congestion negotiation for batches. It also handles
  differential and coupled pairs, length tuning, plane fan-out, stitching vias, and rip-up and repair.
- Generates zones and pours using KiCad's fill engine, running DRC and connectivity checks on every
  candidate.
- Runs a read-only PCB review covering DRC, connectivity, placement, decoupling geometry, return
  paths, and release blockers (`$pcb-review`).

**Manufacturing and output**
- Builds a JLCPCB order package: LCSC part resolution, CPL rotation and origin fitting against the
  parts JLCPCB places, assembly DFM checks, BOM, CPL, and Gerber zip (`$pcb-order-jlcpcb`).
- Renders a replay video of a run, as in the demo above (`$demo-video`).
- Extracts datasets from finished or failed runs for later evaluation (`$dataset-extraction`).

## Quick start

**Requirements**

| | |
| --- | --- |
| Python | 3.11–3.14 with [uv](https://docs.astral.sh/uv/) (the repository pins 3.12) |
| KiCad | 11 or a supported 10.99 development build. `kicad-cli` is discovered on `PATH` or in the standard install location (`/Applications/KiCad` on macOS, `C:\Program Files\KiCad\<version>` on Windows, `/usr/share/kicad` or Flatpak on Linux). |
| Rust | Stable toolchain, to build `routing-engine` and `routing-review` |
| Poppler | `pdfinfo` and `pdftotext` (`poppler-utils` on Linux, `brew install poppler` on macOS), to read datasheet PDFs |
| Agent | An MCP client that loads skills (tested with Claude Code and Codex) |

**1. Install**

```bash
git clone https://github.com/OHNope/AutoKiCad.git kicad-auto
```

```bash
cd kicad-auto && uv sync --project kicad-auto-mcp && cargo build --release
```

`cargo build --release` places both Rust binaries in `target/release/`, where the server finds them
automatically. Without them, schematic tools still work and routing tools print the build command.
Set `KICAD_AUTO_ROUTING_ENGINE_BIN` and `KICAD_AUTO_ROUTING_REVIEW_BIN` to use binaries built
elsewhere.

**2. Connect the MCP server**

- **Claude Code** loads the repository's `.mcp.json` when started in the checkout.
- **Codex** (`~/.codex/config.toml`):

  ```toml
  [mcp_servers.kicad-auto]
  command = "sh"
  args = ["-lc", "cd \"$KICAD_AUTO_REPO/kicad-auto-mcp\" && exec uv run kicad-auto-mcp"]
  env = { KICAD_AUTO_REPO = "/absolute/path/to/kicad-auto" }
  ```

- **Any other stdio MCP client**: run
  `uv run --frozen --project <kicad-auto>/kicad-auto-mcp kicad-auto-mcp`.

Call `server_info` to verify the deployed tools. The default profile registers 223 tools; clients
that load every schema up front should pass `--profile sch|pcb|sch-review|pcb-review`
(see [kicad-auto-mcp/README.md](kicad-auto-mcp/README.md)).

**3. Install the skills**

```bash
for skill in skills/*/; do ln -s "$PWD/$skill" ~/.claude/skills/; done
```

Codex reads `~/.codex/skills` the same way. Skill scripts run with any `python3` and re-execute
under the locked uv environment when run inside the checkout.

**4. Run it**

Ask your agent, for example:

> Use `$sch-generation` in mode new for a project `esp32-s3-min` in this directory: an
> ESP32-S3-WROOM-1-N8 minimum system board, USB-C power and native USB, 3.3 V LDO, BOOT and RESET
> buttons, one status LED, all GPIOs on 2.54 mm headers. Then run `$sch-review`.

Once the schematic passes review, continue with `$sch-semantic-analysis`, `$pcb-generation`, and
`$pcb-review`. Open the files in KiCad between stages to inspect and edit them.

## How it works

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

A few rules hold the system together:

- **The agent decides; programs check.** The agent chooses component roles, block structure, and
  parts using datasheets and web lookups. Programs verify what can be checked deterministically:
  connectivity, pin tables, footprint pads, DRC, ERC, and routing geometry.
- **Everything is bound to a hash.** A plan names the board hash it was created for and fails if
  applied to any other board. A review names the board it passed; a handoff names the schematic it
  describes. Stale results are rejected, never reused.
- **Candidates are isolated.** PCB work runs in a separate workspace alongside the project. The
  active board updates only when a reviewed candidate is published.
- **One writer per project.** A writer lock rejects a second concurrent writer instead of waiting.
- **Failures are typed.** A missing or crashed KiCad, router, or PDF tool returns a coded error,
  never an empty result that looks like success.

## How it compares

Other open-source KiCad and AI projects, checked against their source on 2026-11-27:

| | kicad-auto | [KiCAD-MCP-Server](https://github.com/mixelpixx/KiCAD-MCP-Server) | [kicad-happy](https://github.com/aklofas/kicad-happy) |
| --- | --- | --- | --- |
| Shape | MCP server + skills + Rust router | MCP server | Analysis skills + PR review Action |
| Requirements to schematic | Yes, phase-gated, with a review gate | Manual tool calls | No |
| Routing | In-house Rust router (negotiated, pairs, length tuning) | Freerouting | No |
| JLCPCB CPL rotation fitting | Yes | No | n/a |
| Hierarchical sheets | No (single sheet) | Yes | n/a (analysis) |

Choose KiCAD-MCP-Server for broad, direct KiCad control (hierarchical sheets, fabrication exports,
live GUI undo), and kicad-happy for analysis and SPICE simulation of existing designs on KiCad
5–10. Choose kicad-auto to generate a design end to end under review gates.

## Status and limitations

kicad-auto has a single maintainer.

- **KiCad 11 / 10.99 nightly only.** Zone fill and the rule probe rely on APIs absent from stable
  KiCad 10.
- **Single-sheet schematics.** Hierarchical sheets and buses are rejected.
- **No simulation**, footprint creation, or STEP, PDF, ODB++, or IPC-2581 export through MCP.
- **JLCPCB-centric sourcing.** Part lookup and ordering rely on public, undocumented JLCPCB and
  EasyEDA endpoints. They are unofficial and may change or break at any time.
- **Platforms.** macOS is the development platform and Linux runs CI. Windows has portable path
  handling but no end-to-end coverage.
- **Context cost.** The full tool surface is large; use a startup profile with clients that load
  every schema up front.

## Repository layout

| Path | Contents |
| --- | --- |
| `kicad-auto-mcp/` | Python MCP server (`kicad_auto_mcp`), tests, and lock file |
| `routing-engine/`, `routing-review/` | Rust routing engine and read-only routing review (one Cargo workspace) |
| `skills/` | Agent skills, one directory each |
| `docs/` | Artifact contracts and reference notes (English, with `.zh-CN.md` Chinese copies) |
| `benchmarks/routing/` | Routing benchmark harness and [ColdFire whole-board baseline](benchmarks/routing/coldfire.md) |
| `templates/kicad-project/` | Template for a KiCad project repository with a release workflow |

## Development

```bash
uv run --project kicad-auto-mcp python -m pytest kicad-auto-mcp/tests skills/*/tests tests
```

```bash
cargo test --release --workspace
```

The default test run skips the heavy real-board and routing suites (set `KICAD_AUTO_TEST_FULL=1` to
run them) and, on machines without KiCad, tests marked `kicad`. CI installs the KiCad nightly and
runs the default suite on every push to `main` and every pull request.

Classify new or renamed MCP tools in `kicad-auto-mcp/src/kicad_auto_mcp/runtime/toolsets.py`. Skill
scripts must import `kicad_auto_mcp` only through `kicad_auto_mcp.api`. See [AGENTS.md](AGENTS.md)
([中文](AGENTS.zh-CN.md)) for the full repository rules.

## Contributing

Issues and pull requests are welcome. In bug reports, include your KiCad version, the agent you
used, and the failing tool's response (kicad-auto errors include a code and a recovery action). For
larger changes, open an issue first, as multiple modules and skills share the artifact contracts in
`docs/contracts/`.

## License

[MIT](LICENSE). kicad-auto drives KiCad (GPL-3.0) through `kicad-cli` and KiCad's IPC API and
bundles no KiCad code.

## Acknowledgments

Built on [KiCad](https://www.kicad.org/), [kicad-python](https://gitlab.com/kicad/code/kicad-python),
the [Model Context Protocol](https://modelcontextprotocol.io/) Python SDK, and [uv](https://docs.astral.sh/uv/).
