from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def _isolated_library_index_cache(tmp_path_factory, monkeypatch) -> None:
    """Keep the cross-process library index cache out of the developer's real home directory.

    The cache is keyed by the effective library state, so a leaked entry would not corrupt a run,
    but a test suite has no business writing into ~/.kicad-auto.
    """
    monkeypatch.setenv("KICAD_AUTO_LIBRARY_INDEX_CACHE",
                       str(tmp_path_factory.mktemp("library-index-cache")))


@pytest.fixture(autouse=True)
def _isolated_template_manifest_cache(tmp_path_factory, monkeypatch) -> None:
    """Keep pcb_generation_capabilities' cross-run template-manifest cache in a temp directory.

    The manifest is a pure function of the server and KiCad versions, so a leaked file would not
    corrupt a run, but the suite should not write into ~/.kicad-auto and a stale file must not be
    mistaken for a cold-cache path.
    """
    monkeypatch.setenv("KICAD_AUTO_TEMPLATE_MANIFEST",
                       str(tmp_path_factory.mktemp("template-manifest-cache")))


@pytest.fixture(autouse=True)
def _isolated_netclass_width_cache(tmp_path_factory, monkeypatch) -> None:
    """Keep the per-net netclass-width cache in a temp directory.

    The cache is keyed by board/project SHA-256, so a leaked entry would not corrupt a run, but
    the suite should not write into ~/.kicad-auto and a stale file must not be mistaken for a
    cold-cache path (which is exactly what a hit/rebuild assertion depends on).
    """
    monkeypatch.setenv("KICAD_AUTO_NETCLASS_WIDTH_CACHE",
                       str(tmp_path_factory.mktemp("netclass-width-cache")))


@pytest.fixture(autouse=True)
def _skip_manual_suite_tests(request: pytest.FixtureRequest) -> None:
    """Gate slow / real-board tests behind KICAD_AUTO_TEST_FULL=1.

    The default run is the fast small-scale subset.  Heavy routing, displacement
    and real template-board tests are skipped unless the caller opts in manually
    by setting ``KICAD_AUTO_TEST_FULL=1`` (e.g. ``KICAD_AUTO_TEST_FULL=1 uv run
    python -m pytest tests``).
    """
    if os.environ.get("KICAD_AUTO_TEST_FULL"):
        return
    for marker in ("real_board", "slow"):
        if request.node.get_closest_marker(marker):
            pytest.skip(f"marked {marker}: set KICAD_AUTO_TEST_FULL=1 to run (manual)")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip ``@pytest.mark.kicad`` tests on a machine without KiCad; CI installs it."""
    from kicad_auto_mcp.core.kicad_install import kicad_available
    if kicad_available():
        return
    skip = pytest.mark.skip(reason="needs KiCad (kicad-cli and the stock symbol library)")
    for item in items:
        if item.get_closest_marker("kicad"):
            item.add_marker(skip)
