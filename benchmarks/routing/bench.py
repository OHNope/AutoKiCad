#!/usr/bin/env python3
"""Routing benchmark and no-regression gate for kicad-auto's pair/special and negotiated routers.

    bench.py corpus  --out CORPUS [--local local_cases.json]
    bench.py ruler   [--rev REV] [--pin]
    bench.py run     --corpus CORPUS --label L (--rev SHA | --src CHECKOUT)
                     --out results/L.json [--jobs 2] [--filter REGEX]
    bench.py report  results/A.json results/B.json ... [--pairs A:B ...] --out summary.md
    bench.py gate    --baseline BASE.json --candidate CAND.json [--tolerances tol.json]
    bench.py remove-rev SHA

``run`` executes every case's planning tool in the checkout under test (``--rev`` creates a
detached worktree ``<worktree-root>/bench-<sha>`` and builds its binaries offline), then measures
the result with the frozen ruler: the plan's operations are applied to a scratch copy through
``apply_pcb_workspace_patch`` in a throwaway workspace, KiCad DRC runs via ``kicad-cli`` before and after, requested pads
are checked with ``check_pcb_target_pad_connectivity``, and ``evaluate_pcb_differential_pairs`` /
``evaluate_pcb_route_quality`` score the copper.

The ruler is pinned in ``ruler.lock.json`` by content: the git trees of the measuring Python
sources, the review binary's sources and ``worker.py``.  ``ruler`` checks a revision out as
``<worktree-root>/ruler-<sha7>`` and builds its review-only binary (``routing-ruler``;
``routing-review`` since R7, in its own crate since R8), which serves the review methods only; ``run`` measures with that
checkout, that binary and that ``worker.py``, and refuses to run when no checkout matches the
lock.  ``gate`` refuses (exit 2) to compare results measured
with different rulers.  ``ruler --pin`` re-pins to a revision: every baseline must then be re-run.

A case is ``legal`` when the plan succeeded, its operations applied, DRC reports no new error,
every requested pad pair is connected and (for whole-net requests) no DRC unconnected item names a
routed net; ``failed`` when the planner refused or failed closed; ``illegal`` when it published
copper that is not legal; ``error`` on a tool error or timeout.  ``gate`` exits 1 when any case
present in the baseline is missing, drops in rank (legal > failed/error > illegal), or, legal on
both sides, has a metric worse than the baseline beyond ``TOLERANCES``.  Vias and length are
judged together both ways: a candidate with fewer vias may be longer by ``VIA_CREDIT_MM`` per via
saved (as a share of the case's Manhattan lower bound) on top of the ``length_ratio`` tolerance,
and one with more vias passes when its ``length_ratio`` is no worse (user decisions 2026-10-13).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import select
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
DEFAULT_WORKTREE_ROOT = Path.home() / "kicad-auto-worktrees"
RANK = {"legal": 2, "failed": 1, "error": 1, "illegal": 0}

#: metric -> (direction, absolute tolerance, relative tolerance).  A candidate value is a
#: regression when it is worse than ``base +/- max(abs, rel * |base|)``.
TOLERANCES: dict[str, tuple[str, float, float]] = {
    "skew_mm": ("lower", 0.05, 0.10),
    "longest_uncoupled_mm": ("lower", 0.25, 0.10),
    "coupled_ratio": ("higher", 0.03, 0.0),
    "length_ratio": ("lower", 0.03, 0.0),
    "via_count": ("lower", 0.0, 0.0),
    "right_angles": ("lower", 0.0, 0.0),
    "non_octilinear": ("lower", 0.0, 0.0),
    "drc_unconnected_on_nets": ("lower", 0.0, 0.0),
    "elapsed_s": ("lower", 5.0, 2.0),
    "interference_parallel_mm": ("lower", 0.5, 0.1),
}
#: Track length one saved via may buy (user decision 2026-10-13): the router's own price of a via.
VIA_CREDIT_MM = 1.0
#: Per-category changes to ``TOLERANCES`` (``None`` drops a metric).  A plane fan-out that serves
#: one more pad adds a via, so its via count is not a cost; stitching adds vias on purpose.
CATEGORY_TOLERANCES: dict[str, dict[str, tuple[str, float, float] | None]] = {
    "real_plane_fanout": {"via_count": None},
    "real_stitching": {"via_count": ("higher", 0.0, 0.05)},
}


# --- revisions -------------------------------------------------------------------------------------


def _git(*args: str, cwd: Path = REPO) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


def _review_crate(rev_has: Callable[[str], bool]) -> str:
    """The review binary's crate: ``routing-review`` since R8, ``routing-sidecar`` before.

    ``rev_has(path)`` tells whether the revision carries ``path``.
    """
    return "routing-review" if rev_has("routing-review/Cargo.toml") else "routing-sidecar"


def _checkout_crate(checkout: Path) -> Path:
    return checkout / _review_crate(lambda path: (checkout / path).is_file())


def _review_bin(checkout: Path) -> str:
    """The review-only binary's name: ``routing-ruler`` before R7, ``routing-review`` after."""
    manifest = (_checkout_crate(checkout) / "Cargo.toml").read_text(encoding="utf-8")
    return "routing-review" if 'name = "routing-review"' in manifest else "routing-ruler"


def _release_dir(checkout: Path, crate: Path) -> Path:
    """Where ``crate`` builds: the root Cargo workspace's ``target`` since the workspace, the
    crate's own before."""
    owner = checkout if (checkout / "Cargo.toml").is_file() else crate
    return owner / "target" / "release"


def _review_binary(checkout: Path) -> Path:
    return _release_dir(checkout, _checkout_crate(checkout)) / _review_bin(checkout)


def _old_router(checkout: Path) -> Path | None:
    """The old router binary a revision before R8 routes with (or, after R7, ignores)."""
    crate = checkout / "routing-sidecar"
    return crate / "target" / "release" / "routing-sidecar" \
        if (crate / "src" / "main.rs").is_file() else None


def _router_of(checkout: Path) -> Path:
    """The binary the revision routes with, for its identity: ``routing-engine`` since R7."""
    engine = _release_dir(checkout, checkout / "routing-engine") / "routing-engine"
    old = _old_router(checkout)
    return old if old is not None and not engine.is_file() else engine


def _router_env(checkout: Path) -> dict[str, str]:
    """What a revision's planning side needs to find its binaries: before R8 the Python bridge
    reached the old sidecar through ``KICAD_AUTO_ROUTER_SIDECAR``; since R8 it searches the
    checkout."""
    old = _old_router(checkout)
    return {"KICAD_AUTO_ROUTER_SIDECAR": str(old)} if old is not None else {}


#: Two cargo jobs at low priority: the benchmark host is shared and was overloaded before.
CARGO_BUILD = ["nice", "-n", "10", "cargo", "build", "--release", "--offline", "-j", "2"]


def _worktree(rev: str, root: Path, prefix: str) -> Path:
    sha = _git("rev-parse", "--verify", f"{rev}^{{commit}}")
    path = root / f"{prefix}-{sha[:7]}"
    if not path.exists():
        root.mkdir(parents=True, exist_ok=True)
        _git("worktree", "add", "--detach", str(path), sha)
    return path


def prepare_rev(rev: str, root: Path) -> Path:
    """A detached worktree ``root/bench-<sha7>`` at ``rev`` with its binaries built offline: the
    old sidecar where the revision has it, the review binary since R7 and ``routing-engine``."""
    path = _worktree(rev, root, "bench")
    old = _old_router(path)
    if old is not None and not old.is_file():
        subprocess.run(CARGO_BUILD + ["--bin", "routing-sidecar"], cwd=old.parents[2], check=True)
    review = _review_binary(path)
    if review.name == "routing-review" and not review.is_file():
        # Since R7 the planning side reaches its review methods through this binary.
        subprocess.run(CARGO_BUILD + ["--bin", review.name], cwd=_checkout_crate(path), check=True)
    engine = path / "routing-engine"
    if engine.is_dir() and not (_release_dir(path, engine) / "routing-engine").is_file():
        subprocess.run(CARGO_BUILD + ["--bin", "routing-engine"], cwd=engine, check=True)
    return path


def remove_rev(rev: str, root: Path) -> None:
    sha = _git("rev-parse", "--verify", f"{rev}^{{commit}}")
    _git("worktree", "remove", "--force", str(root / f"bench-{sha[:7]}"))


def _default_python() -> str:
    if os.environ.get("ROUTING_BENCH_PYTHON"):
        return os.environ["ROUTING_BENCH_PYTHON"]
    common = Path(_git("rev-parse", "--path-format=absolute", "--git-common-dir")).parent
    for root in (REPO, common):
        candidate = root / "kicad-auto-mcp" / ".venv" / "bin" / "python"
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def _identity(checkout: Path) -> dict[str, Any]:
    router = _router_of(checkout)
    digest = hashlib.sha256(router.read_bytes()).hexdigest() if router.is_file() else None
    dirty = bool(_git("status", "--porcelain", "--untracked-files=no", cwd=checkout))
    return {"src": str(checkout), "git_sha": _git("rev-parse", "HEAD", cwd=checkout),
            "mcp_src_tree": _git("rev-parse", "HEAD:kicad-auto-mcp/src", cwd=checkout),
            "dirty": dirty, "router": str(router), "router_sha256": digest}


# --- the frozen ruler ----------------------------------------------------------------------------

RULER_LOCK = HERE / "ruler.lock.json"


def _ruler_paths(rev: str, cwd: Path = REPO) -> tuple[str, ...]:
    """What measures, pinned by git object id: the evaluator Python, the review binary's sources
    and the measuring half of ``worker.py``."""
    def has(path: str) -> bool:
        return subprocess.run(["git", "-C", str(cwd), "cat-file", "-e", f"{rev}:{path}"],
                              capture_output=True, check=False).returncode == 0

    crate = _review_crate(has)
    lock = f"{crate}/Cargo.lock" if has(f"{crate}/Cargo.lock") else "Cargo.lock"
    return ("kicad-auto-mcp/src", f"{crate}/src", f"{crate}/Cargo.toml", lock,
            "benchmarks/routing/worker.py")


class RulerError(RuntimeError):
    pass


def _ruler_trees(rev: str, cwd: Path = REPO) -> dict[str, str]:
    return {path: _git("rev-parse", f"{rev}:{path}", cwd=cwd) for path in _ruler_paths(rev, cwd)}


def _kicad_cli_version() -> str:
    run = subprocess.run(["kicad-cli", "--version"], capture_output=True, text=True, check=False)
    return run.stdout.strip() or run.stderr.strip()


def _locked_trees() -> dict[str, str]:
    if not RULER_LOCK.is_file():
        raise RulerError(f"{RULER_LOCK.name} is missing; pin a ruler with `bench.py ruler --pin`")
    return json.loads(RULER_LOCK.read_text(encoding="utf-8"))["trees"]


def build_ruler(rev: str, root: Path, pin: bool) -> Path:
    """Check ``rev`` out as ``root/ruler-<sha7>`` and build its review-only binary.

    Without ``pin`` the revision must carry exactly the locked trees; with it, the lock is
    rewritten to that revision's trees.
    """
    sha = _git("rev-parse", "--verify", f"{rev}^{{commit}}")
    trees = _ruler_trees(sha)
    if pin:
        RULER_LOCK.write_text(json.dumps({
            "schema_version": "routing_benchmark_ruler.v1", "pinned_from": sha,
            "note": "Re-pin only on purpose: results measured with another ruler cannot be gated.",
            "trees": trees}, indent=1) + "\n", encoding="utf-8")
    elif trees != _locked_trees():
        raise RulerError(f"{sha[:7]} does not carry the pinned ruler: "
                         f"{sorted(k for k, v in trees.items() if _locked_trees()[k] != v)} differ")
    path = _worktree(sha, root, "ruler")
    subprocess.run(CARGO_BUILD + ["--bin", _review_bin(path)], cwd=_checkout_crate(path),
                   check=True)
    return path


def find_ruler(root: Path) -> Path:
    """The ``ruler-*`` checkout under ``root`` whose trees match the lock, clean and built."""
    locked = _locked_trees()
    for path in sorted(root.glob("ruler-*")):
        if not (path / ".git").exists() or _ruler_trees("HEAD", path) != locked:
            continue
        if _git("status", "--porcelain", "--", *locked, cwd=path):
            raise RulerError(f"ruler checkout {path} has local changes")
        if not _review_binary(path).is_file():
            raise RulerError(f"ruler checkout {path} is not built; run `bench.py ruler`")
        return path
    raise RulerError(f"no checkout under {root} matches {RULER_LOCK.name}; run `bench.py ruler "
                     "--rev <a revision carrying the pinned trees>`")


def _ruler(checkout: Path) -> dict[str, Any]:
    binary = _review_binary(checkout)
    return {"src": str(checkout), "git_sha": _git("rev-parse", "HEAD", cwd=checkout),
            "trees": _ruler_trees("HEAD", checkout), "binary": str(binary),
            "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
            "kicad_cli": _kicad_cli_version()}


#: Results are comparable only when all of these are equal.
RULER_KEYS = ("trees", "binary_sha256", "kicad_cli")


# --- run --------------------------------------------------------------------------------------------


def classify(case: dict[str, Any], plan: dict[str, Any], measured: dict[str, Any]) -> str:
    if plan.get("tool_error") or plan.get("status") in {"timeout", "worker_crash"}:
        return "error"
    if not plan.get("success") or not plan.get("operations"):
        return "failed"
    if measured.get("measure_error"):
        return "error"
    if not measured.get("applied"):
        return "illegal"
    if measured.get("drc_new_errors") or measured.get("open_connections"):
        return "illegal"
    if case.get("whole_nets") and measured.get("drc_unconnected_on_nets"):
        return "illegal"
    return "legal"


def _self_check(plan: dict[str, Any]) -> bool | None:
    checks = plan.get("constraint_checks")
    if not plan.get("success"):
        return None
    passed = all(c.get("pass", True) for c in checks or [])
    return passed and plan.get("routing_style_gate") in (None, "pass")


class Worker:
    """A persistent ``worker.py serve`` process in one checkout's environment."""

    def __init__(self, python: str, script: Path, src: Path, env: dict[str, str], log: Path):
        self.command = [python, str(script), "serve"]
        self.env = {**os.environ, "PYTHONPATH": str(src / "kicad-auto-mcp" / "src"), **env}
        self.cwd, self.log, self.proc = script.parent, log, None

    def _start(self) -> subprocess.Popen:
        if self.proc is None or self.proc.poll() is not None:
            self.log.parent.mkdir(parents=True, exist_ok=True)
            self.proc = subprocess.Popen(self.command, env=self.env, cwd=str(self.cwd), text=True,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=self.log.open("a"))
        return self.proc

    def call(self, argv: list[str], timeout: float) -> str | None:
        """None on success, else a short failure (``timeout`` kills the process)."""
        proc = self._start()
        proc.stdin.write(json.dumps({"argv": argv}) + "\n")
        proc.stdin.flush()
        ready, _, _ = select.select([proc.stdout], [], [], timeout)
        line = proc.stdout.readline() if ready else ""
        if not line:
            self.close()
            return "timeout" if not ready else "worker_crash"
        reply = json.loads(line)
        return None if reply["ok"] else reply["error"]

    def close(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        self.proc = None


def _reuse(path: Path) -> dict[str, Any] | None:
    """A complete step output left by an interrupted run of the same label (``--resume``)."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def run_case(entry: dict[str, Any], corpus: Path, work: Path, settings: dict[str, Any],
             workers: tuple[Worker, Worker]) -> dict[str, Any]:
    case_dir = corpus / entry["dir"]
    case = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
    out = work / entry["dir"]
    out.mkdir(parents=True, exist_ok=True)
    plan_path, measure_path = out / "plan.json", out / "measure.json"
    started = time.perf_counter()
    plan = _reuse(plan_path) if settings["resume"] else None
    if plan is None:
        failure = workers[0].call(["plan", str(case_dir), str(plan_path)], settings["timeout"])
        plan = json.loads(plan_path.read_text(encoding="utf-8")) if not failure else {
            "success": False, "status": "timeout" if failure == "timeout" else "worker_crash",
            "failure_reason": failure, "operations": [],
            "elapsed_s": round(time.perf_counter() - started, 3)}
    measured: dict[str, Any] | None = {}
    if plan.get("success") and plan.get("operations"):
        measured = _reuse(measure_path) if settings["resume"] else None
        if measured is None:
            failure = workers[1].call(["measure", str(case_dir), str(plan_path), str(measure_path)],
                                      settings["timeout"])
            measured = ({"applied": False, "measure_error": failure} if failure
                        else json.loads(measure_path.read_text(encoding="utf-8")))
    status = classify(case, plan, measured)
    router_metrics = plan.get("metrics") if isinstance(plan.get("metrics"), dict) else {}
    reason = plan.get("failure_reason")
    return {
        "id": case["id"], "category": case["category"], "status": status,
        "plan": {"success": bool(plan.get("success")), "status": plan.get("status"),
                 "kind": plan.get("kind"), "elapsed_s": plan.get("elapsed_s"),
                 "failure_reason": reason[:300] if isinstance(reason, str) else reason,
                 "operation_count": len(plan.get("operations") or []),
                 "router_skew_mm": router_metrics.get("skew_mm"),
                 "self_check_pass": _self_check(plan)},
        "metrics": {**{k: v for k, v in measured.items() if k != "pairs"},
                    "elapsed_s": plan.get("elapsed_s")},
        "pairs": measured.get("pairs"),
    }


def run(args: argparse.Namespace) -> int:
    src = prepare_rev(args.rev, Path(args.worktree_root)) if args.rev else Path(args.src).resolve()
    measure_src = find_ruler(Path(args.worktree_root))
    # The ruler's Python predates R8 and finds its review binary through this variable.
    measure_env = {"KICAD_AUTO_ROUTER_SIDECAR": str(_review_binary(measure_src))}
    corpus = Path(args.corpus).resolve()
    out = Path(args.out).resolve()
    work = Path(args.work).resolve() if args.work else corpus.parent / "runs" / args.label
    settings = {"python": args.python or _default_python(), "src": src,
                "measure_src": measure_src, "timeout": args.timeout, "resume": args.resume}
    entries = json.loads((corpus / "manifest.json").read_text(encoding="utf-8"))["cases"]
    if args.filter:
        entries = [e for e in entries if re.search(args.filter, e["id"])]
    started = time.time()
    local = threading.local()
    pool_workers: list[tuple[Worker, Worker]] = []

    def job(entry: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(local, "workers"):
            index = len(pool_workers)
            local.workers = (
                Worker(settings["python"], HERE / "worker.py", src, _router_env(src),
                       work / f"_plan-worker-{index}.log"),
                Worker(settings["python"], measure_src / "benchmarks" / "routing" / "worker.py",
                       measure_src, measure_env, work / f"_measure-worker-{index}.log"))
            pool_workers.append(local.workers)
        return run_case(entry, corpus, work, settings, local.workers)

    try:
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            records = list(pool.map(job, entries))
    finally:
        for pair in pool_workers:
            for worker in pair:
                worker.close()
    results = {"schema_version": "routing_benchmark_results.v1", "label": args.label,
               "revision": _identity(src), "ruler": _ruler(measure_src),
               "jobs": args.jobs, "wall_s": round(time.time() - started, 1),
               "cases": {r["id"]: r for r in sorted(records, key=lambda r: r["id"])}}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=1), encoding="utf-8")
    summary = summarize(results)
    print(json.dumps({k: summary[k] for k in ("cases", "legal", "failed", "illegal", "error")}))
    return 0


# --- summary, comparison, gate -----------------------------------------------------------------------


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 3) if values else None


def summarize(results: dict[str, Any], ids: set[str] | None = None) -> dict[str, Any]:
    cases = [c for c in results["cases"].values() if ids is None or c["id"] in ids]
    def by(status: str) -> list[dict[str, Any]]:
        return [c for c in cases if c["status"] == status]

    legal = by("legal")
    skews = [c["metrics"]["skew_mm"] for c in legal if c["metrics"].get("skew_mm") is not None]
    times = sorted(c["metrics"]["elapsed_s"] for c in cases if c["metrics"].get("elapsed_s") is not None)
    ratios = [c["metrics"]["length_ratio"] for c in legal if c["metrics"].get("length_ratio")]
    return {
        "cases": len(cases), "planned": sum(1 for c in cases if c["plan"]["success"]),
        "legal": len(legal), "failed": len(by("failed")), "illegal": len(by("illegal")),
        "error": len(by("error")),
        "legal_rate": round(len(legal) / len(cases), 3) if cases else None,
        "median_skew_mm": _median(skews), "max_skew_mm": round(max(skews), 3) if skews else None,
        "vias": sum(c["metrics"].get("via_count") or 0 for c in legal),
        "right_angles": sum(c["metrics"].get("right_angles") or 0 for c in legal),
        "non_octilinear": sum(c["metrics"].get("non_octilinear") or 0 for c in legal),
        "median_length_ratio": _median(ratios),
        "median_runtime_s": _median(times),
        "p95_runtime_s": round(times[int(0.95 * (len(times) - 1))], 3) if times else None,
        "total_runtime_s": round(sum(times), 1),
    }


#: Metrics compared after capping: the ruler's coupled length can exceed the mean lane length
#: (the rigid router's pairs read 1.03-1.06), but no pair is more than fully coupled.
CAPS: dict[str, float] = {"coupled_ratio": 1.0}


def _worse(metric: str, base: Any, cand: Any, tolerances: dict[str, tuple[str, float, float]]) -> bool:
    if base is None or cand is None:
        return False
    if metric in CAPS:
        base, cand = min(base, CAPS[metric]), min(cand, CAPS[metric])
    direction, absolute, relative = tolerances[metric]
    slack = max(absolute, relative * abs(base))
    return cand > base + slack + 1e-9 if direction == "lower" else cand < base - slack - 1e-9


def compare(baseline: dict[str, Any], candidate: dict[str, Any],
            tolerances: dict[str, tuple[str, float, float]] | None = None) -> list[dict[str, Any]]:
    """Every regression of ``candidate`` against ``baseline``, one entry per case and reason."""
    tolerances = tolerances or TOLERANCES
    regressions = []
    for case_id, base in sorted(baseline["cases"].items()):
        cand = candidate["cases"].get(case_id)
        if cand is None:
            regressions.append({"id": case_id, "kind": "missing", "detail": "case not run"})
            continue
        if RANK[cand["status"]] < RANK[base["status"]]:
            regressions.append({"id": case_id, "kind": "status",
                                "detail": f"{base['status']} -> {cand['status']}",
                                "reason": cand["plan"].get("failure_reason")
                                or cand["metrics"].get("drc_new_error_types")})
            continue
        if base["status"] != "legal" or cand["status"] != "legal":
            continue
        override = CATEGORY_TOLERANCES.get(base["category"], {})
        case_tolerances = {k: v for k, v in {**tolerances, **override}.items()
                           if v is not None and k in tolerances}
        saved = (base["metrics"].get("via_count") or 0) - (cand["metrics"].get("via_count") or 0)
        bound = cand["metrics"].get("manhattan_lb_mm") or 0
        if "length_ratio" in case_tolerances and saved > 0 and bound > 0:
            direction, absolute, relative = case_tolerances["length_ratio"]
            case_tolerances["length_ratio"] = (direction, absolute + saved * VIA_CREDIT_MM / bound, relative)
        b_ratio, c_ratio = base["metrics"].get("length_ratio"), cand["metrics"].get("length_ratio")
        if saved < 0 and b_ratio is not None and c_ratio is not None and c_ratio <= b_ratio + 1e-9:
            case_tolerances.pop("via_count", None)
        for metric in case_tolerances:
            b, c = base["metrics"].get(metric), cand["metrics"].get(metric)
            if _worse(metric, b, c, case_tolerances):
                regressions.append({"id": case_id, "kind": "metric", "metric": metric,
                                    "detail": f"{metric} {b} -> {c}"})
    return regressions


def _load(path: str) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _tolerances(path: str | None) -> dict[str, tuple[str, float, float]]:
    if not path:
        return TOLERANCES
    override = json.loads(Path(path).read_text(encoding="utf-8"))
    return {**TOLERANCES, **{k: tuple(v) for k, v in override.items()}}


def gate(args: argparse.Namespace) -> int:
    baseline, candidate = _load(args.baseline), _load(args.candidate)
    rulers = [{k: r.get("ruler", {}).get(k) for k in RULER_KEYS} for r in (baseline, candidate)]
    if rulers[0] != rulers[1] or rulers[0]["trees"] != _locked_trees():
        print(f"error: baseline and candidate must both be measured with the pinned ruler "
              f"({RULER_LOCK.name}): {rulers}", file=sys.stderr)
        return 2
    tolerances = _tolerances(args.tolerances)
    if args.ignore_runtime:
        tolerances = {k: v for k, v in tolerances.items() if k != "elapsed_s"}
    regressions = compare(baseline, candidate, tolerances)
    for item in regressions:
        print(f"REGRESSION {item['id']}: {item['detail']}"
              + (f"  ({item['reason']})" if item.get("reason") else ""))
    print(f"{len(regressions)} regression(s) across {len(baseline['cases'])} baseline case(s)")
    return 1 if regressions else 0


def _label(results: dict[str, Any]) -> str:
    return f"{results['label']} ({results['revision']['git_sha'][:7]})"


def report(args: argparse.Namespace) -> int:
    runs = [_load(p) for p in args.results]
    by_label = {r["label"]: r for r in runs}
    common = set.intersection(*(set(r["cases"]) for r in runs))
    lines = ["# Routing benchmark", ""]
    first = runs[0]
    categories: dict[str, int] = {}
    for case in first["cases"].values():
        if case["id"] in common:
            categories[case["category"]] = categories.get(case["category"], 0) + 1
    lines += [f"Corpus: {len(common)} cases common to all runs — "
              + ", ".join(f"{k} {v}" for k, v in sorted(categories.items())) + ".",
              f"Ruler: `{first['ruler']['git_sha'][:7]}` ({first['ruler'].get('kicad_cli')}; apply + "
              "kicad-cli DRC + pair/quality evaluators, pinned in ruler.lock.json).",
              "", "## Per revision", "",
              ("| revision | legal | legal % | planned | failed | illegal | error | median skew | max skew "
               "| vias | right angles | non-octilinear | median len/LB | median t (s) | p95 t (s) | total t (s) |"),
              "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in runs:
        s = summarize(r, common)
        lines.append(f"| {_label(r)} | {s['legal']} | {100 * (s['legal_rate'] or 0):.1f} | {s['planned']} "
                     f"| {s['failed']} | {s['illegal']} | {s['error']} | {s['median_skew_mm']} "
                     f"| {s['max_skew_mm']} | {s['vias']} | {s['right_angles']} | {s['non_octilinear']} "
                     f"| {s['median_length_ratio']} | {s['median_runtime_s']} | {s['p95_runtime_s']} "
                     f"| {s['total_runtime_s']} |")
    lines += ["", "## Legal cases per category", "",
              "| category | cases | " + " | ".join(_label(r) for r in runs) + " |",
              "|---|---|" + "---|" * len(runs)]
    for category, count in sorted(categories.items()):
        ids = {c["id"] for c in first["cases"].values() if c["category"] == category and c["id"] in common}
        cells = [f"{summarize(r, ids)['legal']} (illegal {summarize(r, ids)['illegal']})" for r in runs]
        lines.append(f"| {category} | {count} | " + " | ".join(cells) + " |")
    pairs = [p.split(":") for p in args.pairs] if args.pairs else \
        [(runs[i]["label"], runs[-1]["label"]) for i in range(len(runs) - 1)]
    for base_label, cand_label in pairs:
        base, cand = by_label[base_label], by_label[cand_label]
        regressions = [x for x in compare({"cases": {k: v for k, v in base["cases"].items() if k in common}},
                                          cand, TOLERANCES) if x["kind"] != "missing"]
        improvements = compare({"cases": {k: v for k, v in cand["cases"].items() if k in common}}, base,
                               TOLERANCES)
        status_reg = [x for x in regressions if x["kind"] == "status"]
        lines += ["", f"## Regressions {_label(base)} → {_label(cand)}", "",
                  (f"{len(status_reg)} status regression(s), "
                   f"{len(regressions) - len(status_reg)} metric regression(s); "
                   f"{sum(1 for x in improvements if x['kind'] == 'status')} status improvement(s), "
                   f"{sum(1 for x in improvements if x['kind'] == 'metric')} metric improvement(s)."), ""]
        for item in regressions:
            reason = item.get("reason")
            lines.append(f"- `{item['id']}` {item['detail']}" + (f" — {reason}" if reason else ""))
    lines += ["", "## Reproduce / gate", "", "```sh",
              "B=benchmarks/routing/bench.py; S=/path/outside/the/repo",
              "python3 $B ruler                             # build the pinned ruler (once)",
              "python3 $B corpus --out $S/corpus            # synthetic + fixtures + optional local boards",
              "python3 $B run --corpus $S/corpus --label base --rev <sha> --out $S/base.json",
              "python3 $B run --corpus $S/corpus --label cand --rev <sha> --out $S/cand.json",
              "python3 $B gate --baseline $S/base.json --candidate $S/cand.json   # exit 1 on regression",
              "```", "", "Tolerances (metric: direction, abs, rel): "
              + "; ".join(f"{k} {v[0]} {v[1]}/{v[2]}" for k, v in TOLERANCES.items()) + "."]
    Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


# --- CLI ---------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("corpus", help="materialise the corpus")
    p.add_argument("--out", required=True)
    p.add_argument("--local", default=str(HERE / "local_cases.json"),
                   help="real-board manifest (routing_benchmark_local_cases.v2); every case is "
                        "restored from the dataset store and a missing input fails the corpus")
    p.add_argument("--no-local", action="store_true")
    p = sub.add_parser("ruler", help="check out and build the pinned measuring side")
    p.add_argument("--rev", default="HEAD", help="a revision carrying the pinned trees")
    p.add_argument("--pin", action="store_true", help="re-pin ruler.lock.json to --rev")
    p.add_argument("--worktree-root", default=str(DEFAULT_WORKTREE_ROOT))
    p = sub.add_parser("run", help="run the corpus against one revision")
    p.add_argument("--corpus", required=True)
    p.add_argument("--label", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--rev", help="git ref: worktree <worktree-root>/bench-<sha7> + offline build")
    p.add_argument("--src", help="a built kicad-auto checkout to test (instead of --rev)")
    p.add_argument("--worktree-root", default=str(DEFAULT_WORKTREE_ROOT))
    p.add_argument("--python", help="interpreter with kicad-auto-mcp's dependencies")
    p.add_argument("--work", help="per-case scratch output (default: <corpus>/../runs/<label>/)")
    p.add_argument("--jobs", type=int, default=2,
                   help="cases in flight; each runs one plan or measure step (router/kicad-cli) at a time")
    p.add_argument("--resume", action="store_true",
                   help="reuse plan/measure outputs an interrupted run of this label left in --work")
    p.add_argument("--timeout", type=float, default=600.0, help="seconds per worker call")
    p.add_argument("--filter", help="regex on case ids")
    p = sub.add_parser("report", help="markdown comparison of result files (oldest first)")
    p.add_argument("results", nargs="+")
    p.add_argument("--pairs", nargs="*", help="BASE_LABEL:CAND_LABEL regression lists to print")
    p.add_argument("--out", required=True)
    p = sub.add_parser("gate", help="exit 1 when the candidate regresses against the baseline")
    p.add_argument("--baseline", required=True)
    p.add_argument("--candidate", required=True)
    p.add_argument("--tolerances", help='JSON {"metric": ["lower"|"higher", abs, rel]} overrides')
    p.add_argument("--ignore-runtime", action="store_true")
    p = sub.add_parser("remove-rev", help="remove a bench-<sha> worktree")
    p.add_argument("rev")
    p.add_argument("--worktree-root", default=str(DEFAULT_WORKTREE_ROOT))
    args = parser.parse_args(argv)
    try:
        return _command(parser, args)
    except RulerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.command == "corpus":
        sys.path.insert(0, str(HERE))
        from corpus import write_corpus

        index = write_corpus(Path(args.out), None if args.no_local else Path(args.local))
        counts: dict[str, int] = {}
        for case in index["cases"]:
            counts[case["category"]] = counts.get(case["category"], 0) + 1
        print(json.dumps({"cases": len(index["cases"]), "by_category": counts}, indent=1))
        return 0
    if args.command == "ruler":
        print(build_ruler(args.rev, Path(args.worktree_root), args.pin))
        return 0
    if args.command == "run":
        if not args.rev and not args.src:
            parser.error("run needs --rev or --src")
        return run(args)
    if args.command == "report":
        return report(args)
    if args.command == "gate":
        return gate(args)
    remove_rev(args.rev, Path(args.worktree_root))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
