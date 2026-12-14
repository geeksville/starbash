"""Integration test: ``sb import --url`` a real published target end to end.

Downloads the *fat* export archive of the published NGC 281W target from GitHub
Pages, extracts it into a temporary ``processed`` repository and runs the full
post-stack pipeline.  This also exercises the export-offload path: the page has
no ``export.zip`` any more, so ``download_export_zip`` follows ``export.json`` to
the GitHub Release asset, verifies its SHA-256, and only then processes
(doc/plans/github-large-exports.md).

Requirements (which is why this is an ``integration`` test):

* network access to ``geeksville.github.io`` / ``github.com`` (~74 MB download);
* a working Siril -- the asserted ``merged_SHO.jpg`` is written by the
  ``merge_stars`` stage (``merged_SHO.fits``) and then the ``thumbnail`` stage
  (``savejpg``), both of which shell out to Siril;
* StarNet configured in Siril -- ``merge_stars`` blends StarNet's star layer back
  in, so without it there is no ``merged_SHO.jpg`` (see ``real_tool_config_home``).

It deliberately probes the machine's *own* Siril/StarNet/rc-astro configuration
rather than the suite's isolated one, so a licensed rc-astro is exercised and an
unlicensed (or absent) one falls back to the free GraXpert roles -- either way the
final JPEG is produced.

Integration tests are excluded by default and must run sequentially because they
swap process-global paths.  Run it explicitly::

    pytest -m integration -n 0 tests/integration/test_import_url.py
"""

from __future__ import annotations

import os

import pytest
from typer.testing import CliRunner

from starbash.main import app
from tests.integration.conftest import get_log_dir

pytestmark = pytest.mark.integration

#: The published target the import must reproduce.
IMPORT_URL = "https://geeksville.github.io/starbash-public/targets/ngc-281w/"

#: The final artifact the pipeline must produce: ``merge_stars`` writes
#: ``merged_SHO.fits`` and the ``thumbnail`` stage saves it as ``merged_SHO.jpg``.
EXPECTED_THUMBNAIL = "merged_SHO.jpg"

# Rich formatting off so the captured stdout stays greppable.
runner = CliRunner(env={"NO_COLOR": "1"})


@pytest.fixture(autouse=True)
def _refuse_parallel_execution():
    """Fail loudly under xdist: this test swaps process-global test directories."""
    if "PYTEST_XDIST_WORKER" in os.environ:
        pytest.fail(
            "Integration tests cannot run in parallel; use: pytest -m integration -n 0",
            pytrace=False,
        )


@pytest.fixture
def real_tool_config_home(monkeypatch):
    """Probe the machine's own Siril/StarNet/rc-astro configuration, not the test one.

    ``tests/conftest.py`` points ``XDG_CONFIG_HOME`` at a private directory so the
    real-Siril *unit* tests cannot race each other's Siril config.  That also hides
    the machine's ``starnet_exe`` setting (Siril keeps it in its config) and the
    rc-astro licence, which would drop the ``starnet``/``blur_exterminator`` stages
    and - because ``merge_stars`` blends StarNet's star layer back in - leave no
    ``merged_SHO.jpg`` at all.  This end-to-end test wants the real toolchain, so it
    restores the original environment and re-probes the affected tools.

    The re-probe happens on the way out too, once the isolated home is back in place:
    otherwise the "licensed"/"configured" answers probed here would leak into every
    later test in the session, and ``test_workflow.py`` - which runs under the isolated
    home - would select an rc-astro it cannot run instead of falling back to the free
    GraXpert implementations (that is how the auto-workflow test failed 2026-12-14).
    """
    from tests.conftest import REAL_CONFIG_HOME_ENV, invalidate_config_home_tools

    with monkeypatch.context() as config_home:
        for name, value in REAL_CONFIG_HOME_ENV.items():
            if value is None:
                config_home.delenv(name, raising=False)
            else:
                config_home.setenv(name, value)
        # Availability is cached per process; drop the answers probed under the
        # redirected config home before the run plans its stages.
        invalidate_config_home_tools()
        yield
    # The isolated config home is back, so the answers probed above no longer
    # describe it - drop them before any later test plans its stages.
    invalidate_config_home_tools()


@pytest.mark.usefixtures("mock_analytics", "real_tool_config_home")
def test_import_url_generates_merged_sho_thumbnail(setup_test_environment, tmp_path):
    """``sb import --url <target>`` downloads, extracts and processes the target."""
    from starbash.app import Starbash

    # A local, temporary ``processed`` repository is where the import must land.
    processed_dir = tmp_path / "processed"
    processed_dir.mkdir()
    with Starbash("import-url-test") as sb:
        sb.add_local_repo(str(processed_dir), repo_type="processed")

    result = runner.invoke(app, ["import", "--url", IMPORT_URL])

    # Keep the run log beside the other integration logs for debugging.
    log_path = get_log_dir() / "import-url.log"
    log_path.write_text(result.stdout, encoding="utf-8")

    assert result.exit_code == 0, (
        f"'sb import --url {IMPORT_URL}' failed (exit {result.exit_code}):\n"
        f"{result.stdout}\n{result.exception!r}"
    )

    # Success is the final JPEG appearing under the temporary processed repo.
    thumbnails = sorted(processed_dir.rglob(EXPECTED_THUMBNAIL))
    assert thumbnails, (
        f"Expected {EXPECTED_THUMBNAIL} somewhere under {processed_dir}; found JPEGs: "
        f"{sorted(str(p.relative_to(processed_dir)) for p in processed_dir.rglob('*.jpg'))}"
    )
    assert thumbnails[0].stat().st_size > 0, f"{EXPECTED_THUMBNAIL} should not be empty"


def test_real_tool_config_home_does_not_leak_tool_availability():
    """The fixture above must drop the availability it probed under the real home.

    ``real_tool_config_home`` restores the machine's config home for one test, which
    makes StarNet look configured and rc-astro licensed - and availability is cached
    per process.  If that cached answer survived the fixture, every later test in the
    session would plan against a toolchain it cannot run: ``test_workflow.py`` would
    select ``blur_exterminator`` and fail at run time instead of falling back to the
    free GraXpert ``deconv-obj`` (the 2026-12-14 auto-workflow failure).  Assert the
    cached answer still matches a fresh probe under the isolated home, rather than a
    literal value, so this holds whether or not the machine has these tools at all.

    Relies on running *after* the test above (pytest keeps a module's definition
    order), which is what puts a real-home probe in the cache to leak.
    """

    from starbash.tool import tools
    from tests.conftest import CONFIG_HOME_TOOLS

    for key in CONFIG_HOME_TOOLS:
        tool = tools[key]
        cached = tool.is_available
        tool.invalidate_availability()
        fresh = tool.is_available
        assert cached == fresh, (
            f"'{key}' kept a stale availability ({cached}) from the config home the "
            f"fixture probed; a fresh probe under the isolated home says {fresh}"
        )
