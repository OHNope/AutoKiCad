"""Refresh existing corpus clones' remote default-branch histories without checking out files.

Use the top list to prioritize a subset. Read the clone inventory from disk. JSONL on stdout
is one receipt per clone, including the observed GitHub head and the actual remote-tracking ref.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def command(args, timeout=120):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})


def github_repository_ids(cache, names):
    """GitHub repository IDs survive transfers and renames; use the miner's existing API cache."""
    wanted = {name.casefold() for name in names}
    ids = {}
    for path in cache.glob("*.json"):
        document = json.loads(path.read_bytes())
        if not isinstance(document, dict):
            continue
        for row in document.get("items", [document]):
            repo = row.get("repository", row)
            name = repo.get("full_name", "").casefold()
            if name in wanted and repo.get("node_id"):
                ids[name] = repo["node_id"]
    return ids


def github_heads(names, ids):
    fields = []
    for index, name in enumerate(names):
        owner, repo = name.split("/")
        select = "nameWithOwner defaultBranchRef{name target{oid}}"
        node = ids.get(name.casefold())
        if node:
            fields.append(f"r{index}:node(id:{json.dumps(node)}){{... on Repository{{{select}}}}}")
        else:
            fields.append(f"r{index}:repository(owner:{json.dumps(owner)},name:{json.dumps(repo)}){{{select}}}")
    query = "query {" + " ".join(fields) + "}"
    for attempt in range(3):
        result = command(["gh", "api", "graphql", "-f", f"query={query}"])
        if result.stdout:
            data = json.loads(result.stdout).get("data")
            if isinstance(data, dict):
                return [data.get(f"r{i}") for i in range(len(names))]
        if attempt < 2:
            time.sleep(2 ** attempt)
    raise RuntimeError(result.stderr.strip() or "GitHub returned no repository data")


def refresh(root, name, info):
    path = root / name
    git = ["git", "-C", str(path)]
    if not info or not info["defaultBranchRef"]:
        return {"repo": name, "status": "unavailable", "error": "GitHub default branch unavailable"}
    branch = info["defaultBranchRef"]["name"]
    target = info["defaultBranchRef"]["target"]["oid"]
    ref = "refs/remotes/origin/" + branch
    base = {"repo": name, "upstream": info["nameWithOwner"], "branch": branch, "remote": target}
    try:
        previous = command(git + ["rev-parse", "--verify", "--quiet", ref]).stdout.strip()
        if previous != target:
            remote = ("origin" if info["nameWithOwner"].casefold() == name.casefold()
                      else f"https://github.com/{info['nameWithOwner']}.git")
            result = command(git + ["fetch", "--filter=blob:none", "--no-tags", "--no-recurse-submodules",
                                    remote, f"+refs/heads/{branch}:{ref}"], timeout=240)
            if result.returncode:
                return {**base, "status": "error", "error": result.stderr.strip()[-600:]}
        current = command(git + ["rev-parse", "--verify", ref], timeout=10)
        if current.returncode:
            return {**base, "status": "error", "error": current.stderr.strip()[-600:]}
        head = current.stdout.strip()
        if head != target:
            return {**base, "status": "retry", "observed": head}
        symbolic = command(git + ["symbolic-ref", "refs/remotes/origin/HEAD"])
        if symbolic.stdout.strip() != ref:
            updated = command(git + ["symbolic-ref", "refs/remotes/origin/HEAD", ref])
            if updated.returncode:
                return {**base, "status": "error", "error": updated.stderr.strip()[-600:]}
        return {**base, "before": previous, "status": "current" if previous == head else "updated"}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {**base, "status": "error", "error": str(exc)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repos", type=Path, required=True, help="directory of owner/repository clones")
    parser.add_argument("--priority", type=Path, help="existing top-repository list, one owner/name per line")
    parser.add_argument("--only", type=Path, help="refresh only these owner/name pairs (e.g. retry list)")
    parser.add_argument("--github-cache", type=Path,
                        help="resolve repository renames using the miner's cached GitHub API responses")
    parser.add_argument("--jobs", type=int, default=8)
    args = parser.parse_args()
    names = {p.parent.relative_to(args.repos).as_posix() for p in args.repos.glob("*/*/.git")}
    if args.jobs < 1 or not names:
        parser.error("a positive worker count and a nonempty owner/repository clone directory are required")
    if args.only:
        requested = {s.strip().rstrip("/") for s in args.only.read_text().splitlines() if s.strip()}
        if not requested or requested - names:
            parser.error(f"empty selection or missing requested clones: {sorted(requested - names)}")
        names = requested
    first = [s.strip().rstrip("/") for s in args.priority.read_text().splitlines()] if args.priority else []
    if args.priority and not args.only and set(first) - names:
        parser.error(f"missing priority clones: {sorted(set(first) - names)}")
    ordered = list(dict.fromkeys(s for s in first if s in names))
    ordered.extend(sorted(names.difference(ordered)))
    ids = github_repository_ids(args.github_cache, ordered) if args.github_cache else {}
    bad = False
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for start in range(0, len(ordered), 45):
            group = ordered[start:start + 45]
            heads = github_heads(group, ids)
            for row in pool.map(lambda pair: refresh(args.repos, *pair), zip(group, heads)):
                print(json.dumps(row, ensure_ascii=False), flush=True)
                bad |= row["status"] not in {"current", "updated"}
    return int(bad)


if __name__ == "__main__":
    sys.exit(main())
