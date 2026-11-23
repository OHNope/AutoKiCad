# kicad-auto

[中文说明](README.zh-CN.md)

`kicad-auto` is a schematic-first KiCad workflow driven by an AI agent. It starts from the product
requirements in a reference schematic that a person has already verified. From those requirements
it generates a reviewable KiCad schematic candidate, then takes that candidate through
placement, routing and review on an isolated PCB candidate. The repository contains the MCP
server, the agent skills that sequence the work, and the Rust routing engine.

It does not turn a one-line prompt into a manufacturable board. The steady input is a human-drawn
schematic image, PDF page or KiCad schematic. Every stage leaves hash-bound evidence that you can
review in KiCad, and nothing is published without a review gate.

## How it is used

1. Give `$schematic-to-hardware-requirements` a good reference schematic. It writes a design
   brief and a final requirements prompt: board purpose, core architecture, power and interface
   boundaries, priorities and acceptance criteria. It does not copy reference designators or
   part values.
2. Resolve the brief's open questions, then hand the prompt to `$sch-generation`. That skill
   creates a single-sheet KiCad schematic candidate through preflight, sourcing and footprint
   resolution, connectivity checks, semantic analysis and the `$sch-review` gate.
3. Review and edit the candidate in KiCad. For a PCB, run `$sch-semantic-analysis`, then
   `$pcb-generation` (placement and routing included) and `$pcb-review`.
   `$pcb-order-jlcpcb` prepares a JLCPCB order package from a finished board.
   `$demo-video` records a run frame by frame and renders it into a replay video.

### Example run

An ESP32-S3-WROOM-1-N8 minimum system board took about an hour from requirements prompt to a
schematic with zero ERC violations:

![Requirements prompt](assets/esp32-s3-example/generation-prompt.png)
![Generated schematic](assets/esp32-s3-example/generated-schematic.png)
![KiCad ERC with 0 violations](assets/esp32-s3-example/erc-clean.png)

## Requirements

| | |
| --- | --- |
| Python | 3.11–3.14, managed with [uv](https://docs.astral.sh/uv/) (the repository pins 3.12) |
| KiCad | 11 or a supported 10.99 development build. `kicad-cli` is found on `PATH` or in the standard install location (`/Applications/KiCad` on macOS, `C:\Program Files\KiCad\<version>` on Windows, `/usr/share/kicad` or Flatpak on Linux). |
| Rust | stable toolchain, to build `routing-engine` and `routing-review` |
| Poppler | `pdfinfo`/`pdftotext` (`poppler-utils` on Linux, `brew install poppler` on macOS), needed to read datasheet PDFs |
| Agent | an MCP client that loads skills; Codex and Claude Code are the tested ones |

Platform status: macOS is the development platform; Linux runs the CI test suite. Windows has the
path handling and portable process I/O but no end-to-end coverage yet.

## Install

```bash
git clone https://github.com/OHNope/AutoKiCad.git kicad-auto
```

```bash
cd kicad-auto && uv sync --project kicad-auto-mcp && cargo build --release
```

`cargo build --release` at the repository root builds both Rust binaries into `target/release/`,
where the server finds them. Without them, schematic tools still work and routing tools report
the build command. `KICAD_AUTO_ROUTING_ENGINE_BIN` / `KICAD_AUTO_ROUTING_REVIEW_BIN` point at
binaries built elsewhere.

### MCP server

- **Claude Code** discovers the server through the repository's `.mcp.json` when you start it in
  the checkout.
- **Codex** (`~/.codex/config.toml`):

  ```toml
  [mcp_servers.kicad-auto]
  command = "sh"
  args = ["-lc", "cd \"$KICAD_AUTO_REPO/kicad-auto-mcp\" && exec uv run kicad-auto-mcp"]
  env = { KICAD_AUTO_REPO = "/absolute/path/to/kicad-auto" }
  ```

- **Any other stdio MCP client**: run `uv run --frozen --project <kicad-auto>/kicad-auto-mcp
  kicad-auto-mcp`.

Call `server_info` to confirm the deployed tools. `--profile sch|pcb|sch-review|pcb-review`
registers only one area's tools, which matters for clients that load every tool schema up front
(see [kicad-auto-mcp/README.md](kicad-auto-mcp/README.md)).

### Skills

Link each skill directory into your agent's skills directory, for example:

```bash
for skill in skills/*/; do ln -s "$PWD/$skill" ~/.claude/skills/; done
```

Codex reads `~/.codex/skills` the same way. Skill scripts run with any `python3`. Inside the
checkout they re-run under the locked uv environment. A skill copied elsewhere re-runs through
`kicad-auto-mcp python`, from a `uv tool install ./kicad-auto-mcp`. Each `SKILL.md` declares a
public contract boundary. Agents work from the skill docs, MCP tool schemas and script CLIs, never
from the Python implementation.

The global datasheet and parameter library lives in `~/.kicad-auto/library` by default;
`KICAD_AUTO_GLOBAL_LIBRARY_CONFIG` points at a config whose `root` moves it.

### External services

`$pcb-order-jlcpcb` and the JLCPCB impedance calculator query public, undocumented JLCPCB and
EasyEDA endpoints. They are optional, unofficial, and may change or stop working at any time.
Datasheet sourcing downloads the URLs you give it.

## Repository layout

| Path | Contents |
| --- | --- |
| `kicad-auto-mcp/` | Python MCP server (`kicad_auto_mcp`), its tests and lock file |
| `routing-engine/`, `routing-review/` | Rust routing engine and read-only routing review (one Cargo workspace) |
| `skills/` | Agent skills: requirements, schematic generation and review, semantic analysis, PCB generation (placement and routing included) and review, JLCPCB ordering, datasheets, routing-test templates, dataset extraction, demo video |
| `docs/` | Artifact contracts and reference notes (English, with `.zh-CN.md` Chinese copies) |
| `benchmarks/routing/` | Routing benchmark harness |
| `templates/kicad-project/` | Template for a KiCad project repository with a release workflow |

## Development

```bash
uv run --project kicad-auto-mcp python -m pytest kicad-auto-mcp/tests skills/*/tests tests
```

```bash
cargo test --release --workspace
```

The default test run skips the heavy real-board and routing suites
(`KICAD_AUTO_TEST_FULL=1` runs them) and, on a machine without KiCad, tests marked `kicad`. CI
installs the KiCad development nightly and runs the default suite on every pull request. New or renamed MCP tools must
be classified in `kicad-auto-mcp/src/kicad_auto_mcp/runtime/toolsets.py`; skill scripts import
`kicad_auto_mcp` only through `kicad_auto_mcp.api`. [AGENTS.md](AGENTS.md) holds the full
repository rules ([中文](AGENTS.zh-CN.md)).

## License

[MIT](LICENSE).
