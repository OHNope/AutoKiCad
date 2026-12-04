# Schematic functional verification

The experiment asks whether board functions and component knowledge identify functional wiring
errors that KiCad ERC misses. The target is a specific violated requirement, a schematic version
and a physical counterexample (pins, component state or colliding addresses). The control is the
unmodified design measured with the same evidence and toolchain.

## Corpus and input boundary

Use the existing GitHub KiCad repository inventory. To refresh local remote-tracking refs without
discovering new projects, scanning history, checking out boards or changing the mining database:

```sh
python3 benchmarks/schematic/refresh_history.py --repos /path/to/data/repos \
  --priority /path/to/top800_repos.list --github-cache /path/to/data/cache > refresh.jsonl
```

Rows report current, updated, unavailable, error or a moving head to retry. Only current/updated
rows count as synchronized. A branch fetch does not index new schematic commits in the miner.
Source candidates at pinned commit IDs. Keep repository, license, root sheet, complete hierarchy,
project settings, library dependencies, candidate/reference commits and tool version with each
case. Link original revisions for third-party content. Track missing/incomplete inputs separately.
Split by repository family and shared project ancestry before tuning rules; copies of a board,
identical commits across forks, variants and their mutants belong to the same split.

Use real repairs as independently adjudicated cases. A commit subject or an electrical difference
can nominate a pair. Establish the defect and the intended repair from pin-level evidence and the
author's evidence or an independent review. Keep that adjudication, fix diff and mutant operator
hidden from the requirement author. Synthetic faults provide controlled coverage; report the two
populations separately. Freeze a brief from the reference design's observable functions and
contemporaneous documentation. Allow inferred goals, alternatives and unresolved requirements.
Compile a separate frozen set of checks using the applicable component facts, assembly variant,
firmware and interface evidence. A missing source is a coverage gap; component and board facts
must not be reconstructed separately from each candidate.

## Checks and controls

| Property | Fault | Passing or unresolved control |
| --- | --- | --- |
| Board connector compatibility | Swap the two device-side endpoints against a known mate | Pin names may change; custom pin order with no known mate is unresolved |
| Full-duplex UART and firmware mapping | Exchange TX/RX at one end, or select the wrong GPIO bank for the active firmware | An alternative supported by both the selected firmware and the board passes |
| Static configuration | Change a boot/enable strap, pull, polarity or required population/value | Check the specified power/reset/assembly state; unstated external drive or timing is unresolved |
| I²C bus wiring | Swap SDA/SCL, open a required line, or short both lines together | Rename either net or translate an endpoint while retaining its connections |
| I²C addressability | Set the same address on two fitted devices reachable together | Fixed and strapped addresses, address width, mode and mux selection matter; isolated channels have separate groups |
| Projection controls | Reassign a pin net, disconnect an endpoint, open an already routed connection | Translate/rotate with connections intact, split a straight copper run, add an electrically pinless mounting hole |

Each synthetic candidate must load in KiCad and exhibit the intended change in the relevant
projection. Preserve unrelated circuitry. An equivalent mutation, an annotation failure or an
unresolved library is a separate outcome. Record physical/mechanical changes even when the tested
electrical function stays equivalent. Compare the SCH mechanical-additions record and the PCB
netlist and routing layers independently of the combined PCB parts/netlist flag.

## Acceptance and measurement

1. With identical input hashes and evaluator version, repeated verification produces the same
   functional verdicts and witnesses. For positive controls the cited rule and pins match the
   injected change; each equivalent control retains its functional verdict.
2. Omitted functions, ambiguous pin identity or address decoding, unproved bus membership and
   missing evidence remain visible. Evidence file/hash mismatches are input errors. A brief
   inferred from the board can support a conditional finding; it cannot supply independent ground
   truth for scoring the same finding.
3. Run the [functional verifier](../../skills/sch-semantic-analysis/references/functional-verification.md)
   with `--compare-to <reference-root> --schematic <candidate-root>` and the same `--staging` for
   both. Compare its witnesses and the two native ERC reports. Record any project rule, library or
   version mismatch. An unrelated ERC error does not establish detection of the target fault.
4. Report paired counts on the held-out projects: both detected, verifier only, ERC only, neither;
   false alarms / adjudicated correct interfaces; determinate / eligible requirements; conditional
   and unknown results; malformed or equivalent mutants excluded with reasons. Keep counts and
   denominators by defect family and give uncertainty by repository, not by treating mutants from
   the same design as independent.
5. A reproducible verifier-only real defect demonstrates incremental capability. A claim of better
   overall performance also requires a positive held-out paired detection difference, with a
   repository-level 95% confidence interval excluding zero, and separate coverage and false-alarm
   results. A smoke test or successful fetch establishes neither result.
