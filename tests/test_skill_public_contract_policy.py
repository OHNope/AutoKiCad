import re
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
REQUIRED_HEADING = "## Public Contract Boundary"
REQUIRED_POLICY_PHRASES = (
    "do not open, read, search, grep, import, or inspect any `.py`",
    "executable public entry point, not as",
    "stop and report the MCP/API/documentation",
    "Inspect source only when the user explicitly",
    "asks to debug, modify, or test that implementation",
)


def test_every_skill_declares_the_public_contract_boundary() -> None:
    skill_files = sorted((REPOSITORY_ROOT / "skills").glob("*/SKILL.md"))
    assert skill_files, "no repository skills found"

    violations: list[str] = []
    for skill_file in skill_files:
        text = skill_file.read_text(encoding="utf-8")
        missing = [
            phrase
            for phrase in (REQUIRED_HEADING, *REQUIRED_POLICY_PHRASES)
            if phrase not in text
        ]
        if missing:
            violations.append(
                f"{skill_file.relative_to(REPOSITORY_ROOT)} missing {missing!r}"
            )

    assert not violations, "\n".join(violations)


DELEGATION_PHRASES = ("spawn_agent", 'fork_turns="none"')
DELEGATION_DOCS = ("concurrency.md", "worker-protocol.md")


def test_every_launchable_skill_enables_sub_agent_delegation() -> None:
    """A skill that can be launched as an agent must delegate read-only scopes by default.

    Without this, bulky provider output accumulates in the orchestrator's context instead of
    staying in hash-bound worker artifacts. The instructions may live in the SKILL.md itself or in
    a delegation reference it links, but the SKILL.md must send the reader there.
    """
    launchable = sorted(path.parent for path in (REPOSITORY_ROOT / "skills").glob("*/agents"))
    assert launchable, "no launchable skills found"

    violations: list[str] = []
    for skill_dir in launchable:
        skill_text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        linked = [name for name in DELEGATION_DOCS if name in skill_text
                  and (skill_dir / "references" / name).is_file()]
        surface = skill_text + "".join(
            (skill_dir / "references" / name).read_text(encoding="utf-8") for name in linked)
        if not linked and not any(phrase in skill_text for phrase in DELEGATION_PHRASES):
            violations.append(f"{skill_dir.name}/SKILL.md neither delegates nor links a "
                              f"delegation reference {DELEGATION_DOCS!r}")
            continue
        missing = [phrase for phrase in DELEGATION_PHRASES if phrase not in surface]
        if missing:
            violations.append(f"{skill_dir.name} delegation surface missing {missing!r}")

    assert not violations, "\n".join(violations)


LAUNCHED_SCRIPT = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\.py\b")
SKILL_DOC_PATTERNS = ("*/SKILL.md", "*/references/**/*.md", "*/agents/*.yaml")


LAUNCHERS = ("sch-review/scripts/sch_review.py", "pcb-review/scripts/pcb_review.py")


def test_skill_docs_name_the_launcher_not_a_launched_script() -> None:
    """A review script runs through its skill's launcher; a doc naming the script it dispatches
    to leaves the agent guessing which entry point and arguments apply."""
    skills = REPOSITORY_ROOT / "skills"
    launched = {name: launcher.split("/")[-1] for launcher in LAUNCHERS
                for name in LAUNCHED_SCRIPT.findall((skills / launcher).read_text(encoding="utf-8"))
                if name != launcher.split("/")[-1]}
    assert {"review_runner.py", "review_bundle.py"} <= set(launched)

    docs = sorted({doc for pattern in SKILL_DOC_PATTERNS for doc in skills.glob(pattern)})
    violations = [
        f"{doc.relative_to(REPOSITORY_ROOT)}:{number} names {name}; use {launched[name]}"
        for doc in docs
        for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1)
        for name in LAUNCHED_SCRIPT.findall(line) if name in launched
    ]
    assert not violations, "\n".join(violations)


def test_every_skill_script_directory_carries_the_same_bootstrap() -> None:
    """A skill installed without the checkout finds kicad-auto-mcp through _kicad_auto_env, so
    every scripts/ directory that imports the package ships an identical copy."""
    skills = REPOSITORY_ROOT / "skills"
    users = {path.parent for path in skills.glob("*/scripts/*.py")
             if "kicad_auto_mcp" in path.read_text(encoding="utf-8")
             and path.name != "_kicad_auto_env.py"}
    copies = {path.parent: path.read_bytes() for path in skills.glob("*/scripts/_kicad_auto_env.py")}
    assert users and users <= set(copies), sorted(map(str, users - set(copies)))
    assert len(set(copies.values())) == 1
