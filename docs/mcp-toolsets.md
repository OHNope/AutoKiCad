# MCP dynamic toolsets

[中文](mcp-toolsets.zh-CN.md)

## The problem

As of 2026-10-08 the live registry registers 209 tools. The exact visible set is whatever
`kicad-auto-mcp --list-profiles` prints at runtime; tool schemas change with the API, so this document
does not maintain token estimates that go stale easily. The current groups:

| Group | Tools |
| --- | --- |
| `pcb_read` | 57 |
| `pcb_write` | 38 |
| `sch_write` | 24 |
| `sch_presentation` | 19 |
| `sch_verify` | 16 |
| `core` | 14 |
| `library` | 14 |
| `sch_read` | 8 |
| `sch_workflow` | 9 |
| `sch_fix` | 5 |
| `pcb_order` | 5 |
| `sch_experimental` | 4 |

`check_pcb_workspace` belongs to `pcb_read`. Both PCB profiles can run the shared deterministic checks on a candidate.

PCB solving mutations are all plan/apply pairs: `plan_*` is in `pcb_read` and owns every planning
parameter; the matching apply (`route_*`, `repair_*`, `refine_pcb_workspace_pad_distance`,
`stitch_pcb_workspace_vias`, `fanout_pcb_workspace_plane_vias`, `layout_pcb_workspace`,
`apply_pcb_power_distribution_rules`) is in `pcb_write` and accepts only `plan_id` and apply-time
parameters. This way a set of planning parameters appears in a schema only once, and the apply schema
stays around 1 k characters; rarely tuned solver knobs are tucked into structured parameters such as
`rules` / `search` / `escape`. The pairing table is `pcb_plan_apply.PLAN_BINDINGS`, and
`pcb_generation_capabilities`' `plan_apply.pairs` is derived from it.

`apply_pcb_workspace_patch` is about 3.2k on its own, because it inlines the full `$defs` of the
`PcbWorkspacePatchOperation` discriminated union; it appears only in the PCB profiles. There is no
bare-board patch tool: every board write goes through a workspace, and a benchmark or test that needs
one builds a throwaway workspace (`create_pcb_workspace_from_board`).

## Two orthogonal trimming axes

### 1. `profile`: startup-time sharding (static)

A session follows only one workflow. `sch generation` needs no routing tools, and `pcb review` needs no
schematic write tools. A profile is chosen at startup, and the process registers only that area's
tools.

```bash
kicad-auto-mcp --profile sch
```

The environment variable `KICAD_AUTO_MCP_PROFILE` also works. `--profile` takes precedence over the
environment variable.

| profile | tools | vs `all` |
| --- | --- | --- |
| `all` (default, backward compatible) | 207 | — |
| `sch` | 107 | −48% |
| `pcb` | 132 | −36% |
| `sch-review` | 57 | −72% |
| `pcb-review` | 89 | −57% |

`sch_fix` is the set of bounded fixes `sch-review` may apply after explicit user authorization (see
that skill's stable route). Splitting it out of `sch_write` lets the review profile deliver the repair
path it already advertises, while still not registering symbol creation/deletion or batch authoring.
It is phase-gated all the same: generation authorizes it only in the phases that own the operation.

This axis relies on no protocol feature and works on every MCP client.

`kicad-auto-mcp --list-profiles` prints each profile's full tool list (JSON).

### 2. `phase`: runtime visibility (dynamic)

The 10-phase state machine of `app/sch_workflow` already publishes `allowed_api_ids` for each phase.
Before this mechanism was introduced, that table was only **descriptive text**: an out-of-phase call was
rejected only after the tool had run. Now it also drives tool visibility.

Actual visible size with phase gating layered on top of `--profile sch`:

| phase | tools |
| --- | --- |
| `requirements` | 25 |
| `source_mpn_evidence` | 26 |
| `library_contract` | 38 |
| `topology_write` | 47 |
| `connectivity_contract` | 26 |
| `power_flags` | 29 |
| `semantic_analysis` | 28 |
| `presentation` | 38 |
| `erc_static_roundtrip` | 32 |
| `immutable_publish` | 23 |

Phase gating narrows the visible tool surface further on top of the profile; the exact list can be
obtained from the runtime registry.

## Contract

### Expanding capability IDs

`ALLOWED_API_IDS` is a published contract that mixes real MCP tool names with coarse capability IDs,
some of which are not MCP tools at all: `bundle_publish` is the entry point of
`bundle.py finalize-and-publish`, and `source_acquisition` is a skill script on the datasheet side.
`toolsets.CAPABILITY_TOOLS` expands capability IDs into concrete tool names **without changing the
wording of the published contract**:

| capability ID | Expands to |
| --- | --- |
| `read` | 8 pure read tools (excluding library resolution) |
| `library_resolution` | 12 symbol/footprint resolution tools (the `library` group minus the two preference-table tools) |
| `component_preferences` | `resolve_component_preferences`, `record_component_preferences` |
| `erc` / `static` / `roundtrip` | the corresponding single verification tool |
| `semantic_presentation_coverage` | `validate_semantic_presentation_coverage` |
| `evidence_closure` | `audit_generation_evidence_closure` |
| `source_acquisition` / `bundle_publish` | empty set (skill scripts, not on the MCP surface) |

The two component preference-table tools belong to the `library` group but are authorized by their own
capability ID `component_preferences`: the four phases `requirements`, `source_mpn_evidence`,
`library_contract` and `topology_write` all need to look up or record user preferences, while
`requirements` and `topology_write` must not do library resolution.

`read` and `library_resolution` must stay separate: `topology_write` is granted the former but **not**
the latter, an existing invariant (stale library resolution can only go through resume + reopen
`library_contract`, never a silent refresh inside `topology_write`). `test_toolsets.py` asserts this
invariant.

`read_schematic_slices` is the batched bounded-read surface: it collects provider evidence once on one
snapshot, then projects several reference/net/kind/violation queries in memory; it does not rerun the
graph, netlist, ERC or static checks.

### The always-visible core

`toolsets.CORE` is visible in every profile and every phase. Hiding "the tool that explains the current
gate" is a trap: a disoriented model must always be able to ask where it is.
`get_generation_phase_contract`, `inspect_and_classify_generation_state`, `get_tool_input_schema` and
`server_info` are all in it.

`get_tool_input_schema` resolves against the **full registry**, not the visible set: preparing a call
for the next phase needs to read schemas the current phase hides.

### Only state-machine-governed tools are hidden by phase

Tools outside `toolsets.PHASE_GOVERNED` (all PCB tools, core) are unaffected by phase. An active
schematic workflow never empties out tools from unrelated areas.

## Visibility is not a security boundary

**Visibility is a context optimization; the server-side gate is authoritative.** A client can simply
ignore `notifications/tools/list_changed` and keep calling a tool that was withdrawn, so the call
wrapper in `mcp_dispatch` rechecks before every call and returns a structured rejection; `mcp_responses`
projects schema errors into repairable structured responses:

```json
{
  "success": false,
  "error_code": "tool_not_allowed_in_phase",
  "message": "'run_erc' is not in the allowed API set for generation phase 'topology_write'",
  "reason": {"tool": "run_erc", "phase": "topology_write", "allowed_api_ids": ["..."]},
  "recovery_action": {"kind": "call_tool", "operation": "get_generation_phase_contract"}
}
```

A call outside the profile returns `tool_not_in_profile`, suggesting the server for the matching area
instead.

## Response sizes

CI measures minified UTF-8 JSON of the client-visible structured response. The default compact
budget is 8,192 bytes. The 16,384-byte discovery budget covers `server_info`,
`pcb_generation_capabilities`, `get_generation_phase_contract`, `pcb_routing_style_registry`
and the envelope of `get_tool_input_schema`. Schema lookup includes the selected tool’s published
schema. If a measured response exceeds its budget, CI reports the tool and its largest fields.

## Implementation notes

### How phase changes reach the visibility layer

There is no list of "which tools advance the phase": such a list is bound to go stale as tools are
added. Every phase transition in `app/sch_workflow` goes through the single `_write_state`, and the
visibility layer subscribes via `register_state_observer`. A new transition cannot forget to announce
itself. Exceptions thrown by an observer are swallowed: the presentation layer must not break the
persisted state machine.

**One process gates one workflow.** The process starts tracking a workflow when it begins, resumes,
completes or reopens a phase of it (`_write_state(..., adopt=True)`); the `kicad-auto-mcp call` CLI,
a fresh process per call, seeds it from the call's schematic. Other writes update the gate only for
the tracked workflow, and reads announce nothing, so inspecting another schematic's workflow never
moves the gate.

**The observer covers only in-process transitions, so it is not the source of truth.** Other
processes advance the tracked workflow too: the CLI, and the terminal `bundle.py finalize-and-publish`,
which rewrites the state file to `status: complete`. So `ToolVisibility.refresh()` re-reads the
tracked state file on every gated call and on every `tools/list`: the published list and the gate
always agree with disk, and a CLI call and a stdio call on the same workflow get the same answer. When
the state file is unreadable or deleted, the gate is released: visibility is only a context
optimization, and the real boundary is still the phase token check in
`app/sch_workflow.authorize`.

After publication, the completed workflow exposes field edits on existing symbols and the footprint
resolution receipt. Topology edits remain hidden. Semantic validation, rebind, review checks and PCB
update tools remain available within their respective startup profiles.

### Activation timing

`ToolVisibility` is constructed when `mcp_responses` initializes; when that module is loaded through
`server_core`'s first import chain, the other tool modules have not registered yet. A snapshot at that
point would freeze an incomplete registry and permanently drop the tools defined afterwards, so the
controller **does not touch the registry at all** until `main()` calls `activate()`. Direct in-process
callers and the existing tests never activate it and still see the full, ungated surface.

### `tools.listChanged` capability declaration

FastMCP builds its initialization options with `NotificationOptions()`, whose `tools_changed` defaults
to `False`. Clients that read this capability before deciding whether to subscribe (that is, the ones
that implement the protocol correctly) would therefore drop every
`notifications/tools/list_changed` this server sends. `tool_visibility._advertise_list_changed` rewrites
`create_initialization_options` at `activate()` to declare `listChanged: true`.

### When adding a tool

`toolsets.GROUPS` must declare every registered tool exactly once. `test_toolsets.py` asserts this
partition against the live registry, so an unclassified new tool fails the test outright instead of
silently falling into or out of some profile. When adding a PCB solving mutation, add both the plan
tool and the apply tool and register the pair in `pcb_plan_apply.PLAN_BINDINGS`; the capability
manifest is derived automatically, with no need to edit `tools/pcb_capabilities.py`.

Tool modules live in `kicad_auto_mcp/tools/` and register their `@mcp.tool()`s when imported;
`tool_registry` imports each one, so a new tool module must be added to its import list. Helpers shared
between tool modules go into domain modules (for example pin anchors and power symbol anchoring in
`sch/schematic_pin_anchors`, KiCad size presets in `pcb/pcb_netclass_rules`); tool modules do not import
each other, and do not use function-level imports to dodge cycles.

The package is split into layered subpackages, bottom to top `core` → `sch` → `pcb` → `runtime` →
`tools`; the top level holds only `api`, `server`, `tool_registry`, `tool_cli` and `_skill_runtime`.
`tests/test_import_graph.py` asserts that the import graph is acyclic, that every module imports only
from its own layer or lower, and that there are no function-level imports.

## Client registration

A server registering several profiles at once gives the client their union, which is the same as not
trimming at all. The right usage is **one profile per session**.

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.kicad]
command = "/usr/local/bin/uv"
args = ["--directory", "/path/to/kicad-auto/kicad-auto-mcp", "run",
        "kicad-auto-mcp", "--profile", "sch"]
```

Claude Code (`.mcp.json`):

```json
{
  "mcpServers": {
    "kicad-auto": {
      "command": "uv",
      "args": ["run", "--frozen", "--directory", "./kicad-auto-mcp",
               "kicad-auto-mcp", "--profile", "sch"]
    }
  }
}
```

Claude Code already loads MCP tool schemas lazily (tools expose only their names at first, the schema
is fetched just before a call, and once loaded it stays for the whole session), so profile sharding
gains little on that client: the fixed cost of `all` is only about 200 names, and in exchange the
sch→pcb workflow does not have to switch servers. The repository's `.mcp.json` therefore registers
`all`. Phase gating works for both.

### Server instructions

`activate()` writes `toolsets.server_instructions(profile)` into the `instructions` of the initialize
response: the current profile and tool count, the skill for each workflow, tool-name stems by area
(listing only areas the profile actually registers), and "a loaded tool definition is the full schema;
`get_tool_input_schema` is only for tools hidden by profile/phase". Lazily loading clients see only
names and rely on these stems for keyword search. The stem table is `toolsets.TOOL_FAMILIES`;
`test_toolsets.py` asserts that every stem matches at least one registered tool, so update it when
renaming or deleting a tool.

### Library refresh and schematic milestone responses

The default responses from `refresh_symbol_index` and `refresh_footprint_index` report
the library kind, item count, index hash, KiCad and configuration versions, elapsed
milliseconds, cache reuse and the persisted artifact location. Use the artifact or
`response_profile="full"` to inspect the index contents.

`validate_schematic_milestone` returns the validation verdict, finding counts and
netlist component and net counts by default. Its artifact and `response_profile="full"`
include the complete netlist, ERC report, static checks and presentation lint results.
