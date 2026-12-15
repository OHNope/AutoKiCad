# AGENTS.md

[中文](AGENTS.zh-CN.md)

This file governs how development and verification are done across the whole `kicad-auto` repository.
Where a subdirectory has a more specific `AGENTS.md`, follow that subdirectory's rules as well.

## Test scope policy

CI runs the default pytest suite on every push to `main` and every pull request. Locally, an agent runs
only the targeted tests for new functions, modified functions and directly affected modules, and never
the full suite (`KICAD_AUTO_TEST_FULL=1`, the slow and real-board tests included) unless the user
explicitly asks for it in the current task.

1. A backward-compatible increment to a single capability (a new MCP tool, a new capability-manifest
   field, an extended optional output) needs only tests of the new behavior and of the directly affected
   tool or capability.
2. After fixing a failing targeted test, rerun that test and its related test files; do not widen to a
   repository-wide regression. Do not rerun targeted tests that already passed for the same change.
3. Recommend that the user run the full suite, without running it, when a change:
   - breaks a public API, the MCP tool surface, artifact/schema major semantics or core cross-module data
     structures;
   - touches a shared parser, mutation transactions, a gate truth table, object identity or freshness
     rules;
   - may affect several existing modules and cannot be covered by a well-defined set of targeted tests;
   - is about to be released or delivered.
4. New capabilities come with matching targeted tests; an existing suite passing does not substitute for
   direct coverage of the new behavior.
5. The delivery note states which targeted tests were actually run.

Unit tests prove that a new API can be registered, called and complete a minimal transaction loop, and
that key fail-closed boundaries (gates, freshness, object binding, artifact closure) still hold. They do
not try to prove PCB/schematic engineering results, semantic analysis, design intent or heuristic rules
correct through synthetic fixtures, exhaustive combinations or high coverage. Those are validated by
contract review, schema/validator boundaries, real production-project runs, KiCad round-trip, DRC/ERC,
object rebinding, connectivity evidence and independent review. When a production run exposes a problem,
add only the minimal regression test that reproduces it reliably; tests must not noticeably slow down
development of the main capability.

A breaking change here means any change that may break existing callers, artifact compatibility,
persisted state, gate conclusions, object binding, KiCad round-trip or cross-module contracts, not
only a change to a function signature.

## File size and module boundaries

Do not let a single source file keep growing into an oversized file that is hard to review and
maintain. When a file carries several distinct responsibilities, split it along stable functional
boundaries, for example separating runtime assembly, workflows, read tools, write tools and
verification tools; the entry file only does assembly and compatibility exports.

Keep splits at medium granularity: prefer functional modules with high internal cohesion and low
coupling between modules, and do not create a file for a single small function or for simple helper
logic used in only one place. Before adding a feature, decide whether it belongs in an existing module
or forms a new complete responsibility, avoiding both oversized files and excessive fragmentation.

`kicad-auto-mcp/src/kicad_auto_mcp` is split into layered subpackages, bottom to top: `core`
(domain-free file I/O, hashing, geometry, S-expressions, the kicad-cli wrapper and KiCad install
discovery) → `sch` (schematic parsing, connectivity, editing, presentation, semantic projection,
review checks, symbol and footprint libraries) → `pcb` (board parsing, design rules, placement,
routing, zones, workspace commit protocol) → `app` (application services: each module owns one family
of complete operations -- authorization, the writer lock, staged execution, validation policy, commit
and outcome -- including the schematic generation state machine) → `runtime` (the FastMCP instance,
tool surface and visibility, dispatch, error envelope and response projection) → `tools` (the
modules that register `@mcp.tool()`; they adapt arguments, call one application service and project
its result). The package top level holds only entry points and
assembly: `api.py`, `server.py`, `tool_registry.py`, `tool_cli.py`, `_skill_runtime.py`. A module may
import only from its own layer or a lower one; when a lower layer needs something from a higher one,
move the shared piece down instead of importing upward. Names used across subpackages must be public
(no leading underscore). A new module goes into the subpackage that owns its responsibility, never at
the top level; when a module moves, update every reference directly and leave no compatibility shim at
the old path. `kicad-auto-mcp/tests/test_import_graph.py` asserts that the import graph is acyclic,
imports only downward, and has no function-level imports.

Every write to a project goes through an application service that holds the project's writer lock
(`core/writer_lock.py`, `<project>/.kicad-auto/writer.lock`): one kicad-auto writer per project, a
second one fails with `writer_busy`, and nothing waits. Governed schematic operations call
`app/sch_workflow.authorize` at their own entry; the tool list and the dispatch gate only report
early.

External processes are started only by the provider adapters (kicad-cli in `core/cli.py`,
`core/git.py`, `core/pdf_tools.py`, `core/http_fetch.py`, the pcbnew rule probe, the routing engine
and review bridges, the renderer). An adapter returns a typed result or raises
`ProviderUnavailable` (missing, crashed, timed out, no report: never an empty answer) or a coded
refusal; skills reach providers only through `kicad_auto_mcp.api`.
`kicad-auto-mcp/tests/test_side_effect_boundaries.py` guards the allowlist.

## MCP tool surface

When adding or renaming an `@mcp.tool()`, it must also be declared exactly once in `GROUPS` in
`kicad_auto_mcp/runtime/toolsets.py`. `tests/test_toolsets.py` asserts this partition against the live
registry, so an unclassified tool fails the test outright instead of silently falling into or out of
some startup profile. If the tool falls under the schematic generation state machine's governance, it
must also be authorized in the matching phase of `app/sch_workflow.ALLOWED_API_IDS`; otherwise it is
neither visible nor callable while the workflow is active. A tool's description and input schema count
directly toward every session's fixed context cost, so weigh their length accordingly when writing
them. See `docs/mcp-toolsets.md` for details.

## Public contract boundary of skills

Every `skills/*/SKILL.md` in the repository must contain a `## Public Contract Boundary` section, and
must constrain ordinary skill workflows to understand and call capabilities only through `SKILL.md`,
the workflow/reference/schema documents it references, the MCP tool descriptions/input schemas exposed
at runtime, the capability registry, and scripts' public CLI help/structured output.

During ordinary skill execution, it is forbidden to open, read, search, grep, import or inspect any
`.py` implementation file, including the `kicad-auto-mcp` source and a skill's own `scripts/`, in order
to discover or reverse-engineer API schemas, payloads, behavior, defaults, error semantics,
capabilities, workflow order or requirements. Python scripts listed in the documentation may only be
invoked as public executable entry points; they must not be treated as API documentation. When the
public contract is missing or self-contradictory, report an MCP/API/documentation gap; do not fill it
in from source code.

Only when the user explicitly asks to debug, modify or test the implementation may the relevant source
be inspected, and only within what that implementation task needs; behavior in the source that is not
exposed through a public interface still cannot be treated as a usable contract by ordinary workflows.

At the code level, `skills/*/scripts/` and `skills/*/tests/` may use `kicad-auto-mcp` only via
`from kicad_auto_mcp.api import ...`, and must not import any other `kicad_auto_mcp.*` module.
`kicad_auto_mcp/api.py` is the only Python-level public interface: it does explicit re-exports only and
contains no logic, and its `__all__` matches the names the skills actually import. When a skill needs a
new symbol, export it from `api.py` first and then import it; when a symbol is no longer needed, delete
it from `api.py` at the same time. `kicad-auto-mcp/tests/test_public_api.py` scans `skills/` to enforce
this boundary. `api.py` constrains code dependencies only and is not contract documentation: ordinary
skill workflows still must not read it to understand behavior.

## Sub-agent delegation boundary

This section governs only ordinary development tasks outside skill workflows, such as modifying the
`kicad-auto-mcp` source, adding targeted tests, consulting documentation or investigating build
problems. Parallel delegation inside the five workflows is governed by each skill's
`references/concurrency.md` and `references/worker-protocol.md`; this section neither repeats nor
overrides them.

1. Read-only breadth searches may be delegated by default without asking the user first: searching
   across files, inventorying a class of call sites, locating an implementation, confirming naming
   conventions, and other tasks where the main context needs only the conclusion, not the file bodies.
2. Write operations are never delegated. File modifications, commits, publication, and any freshness
   judgement or confirmation belong exclusively to the main context. This matches the principle that
   the orchestrator owns mutation exclusively: a worker's output is a candidate awaiting verification,
   not finished work.
3. Tasks that depend on generation workspace, phase token or semantic handoff state are not delegated.
   A cold-started sub-agent cannot rebuild these bindings from scratch; the typical failure is creating
   a duplicate workspace or skipping the inspect entry point and writing directly, without any error
   being reported.
4. When delegation is unavailable, fall back to serial execution; no scope may be dropped because of
   this.

Content passed across a sub-agent boundary follows the same discipline as a reset at a phase boundary:
pass only identifiers, paths and hashes, never free text; the body a worker returns may be discarded
once the result has been written to disk and joined, keeping the packet's `path` and `sha256`.

## Project state lives in slotledger only

Lasting decisions and handovers live in slotledger, through its MCP tools
(usage in `.claude/skills/slotledger/SKILL.md`). The slotledger setup and its state (`.project/`,
`STATUS.md`, the slotledger skill, hooks and MCP entry) are local to the maintainer's checkout and
never tracked; without the slotledger tools, the rest of this section still holds. Do not write handoff, PLAN, TODO or notes files,
including notes between sessions (no `.claude/handoff/`), and do not keep project state in agent
memory (Claude's auto memory, Codex memories). Record a lasting decision with `record`; hand unfinished
work over with `handover` only when the user calls it a handover. `STATUS.md` is generated from
`.project/events.jsonl`; never edit either by hand.
