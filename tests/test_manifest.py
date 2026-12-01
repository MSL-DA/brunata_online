"""Tests for the integration's declared metadata.

hacs.json declares Home Assistant 2025.3 as the minimum. It was measured, not
read from release notes: the suite was green on 2025.3.0 and failed at import
on 2025.2.0 (AddConfigEntryEntitiesCallback and Entity.device_entry).

The current suite cannot repeat that measurement: pytest-homeassistant only
exists from Home Assistant 2026.11. To measure again, use a throwaway branch
with pytest-homeassistant-custom-component at the version matching the
release, import from pytest_homeassistant_custom_component.common, restore the
autouse fixture that requests enable_custom_integrations in conftest.py, run
on Python 3.13, and delete the branch afterwards.

The test below only catches a minimum that is too high. A new import from
homeassistant can make it too low without any test failing, so check which
release introduced it when one is added.
"""

import json
from pathlib import Path

import pytest
from awesomeversion import AwesomeVersion
from homeassistant.const import __version__ as HA_VERSION

from custom_components.brunata.api.const import ISSUE_TRACKER_URL

REPO_ROOT = Path(__file__).parent.parent
MANIFEST = json.loads(
    (REPO_ROOT / "custom_components" / "brunata" / "manifest.json").read_text()
)
HACS = json.loads((REPO_ROOT / "hacs.json").read_text())
RELEASE_WORKFLOW = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text()


def test_declared_minimum_is_not_newer_than_the_tested_version():
    """The advertised minimum must not be newer than what the suite runs on."""
    declared = AwesomeVersion(HACS["homeassistant"])
    tested = AwesomeVersion(HA_VERSION)
    assert declared <= tested, (
        f"hacs.json promises Home Assistant >= {declared}, but the suite runs "
        f"against {tested}. The advertised minimum is newer than anything "
        f"tested."
    )


def test_no_external_requirements():
    """The Brunata client is vendored in the api package. Reintroducing an external
    dependency means reintroducing a third party who can break the integration
    at runtime — if it is ever added back, pin it exactly and say so here."""
    assert MANIFEST["requirements"] == []


def test_no_third_party_loggers_declared():
    """loggers exists to route a dependency's log output through Home
    Assistant's debug toggle. With no dependency, there is nothing to route."""
    assert "loggers" not in MANIFEST


def test_manifest_and_hacs_agree_on_the_name():
    assert MANIFEST["name"] == HACS["name"]


def test_the_issue_tracker_url_is_the_one_the_manifest_declares():
    """api/parse.py prints this URL in two log lines asking users to report a meter."""
    assert ISSUE_TRACKER_URL == MANIFEST["issue_tracker"]


@pytest.mark.parametrize(
    "key",
    ["domain", "name", "version", "documentation", "issue_tracker", "codeowners"],
)
def test_manifest_has_required_keys(key):
    assert MANIFEST.get(key), f"manifest.json is missing {key}"


def test_manifest_keys_are_in_the_order_hassfest_expects():
    """domain and name first, everything else alphabetical."""
    keys = list(MANIFEST)
    assert keys[:2] == ["domain", "name"]
    assert keys[2:] == sorted(keys[2:])


def test_the_release_workflow_builds_the_file_hacs_json_names():
    """The asset name is written in both hacs.json and release.yml."""
    assert HACS.get("zip_release") is True
    assert f'"$RUNNER_TEMP/{HACS["filename"]}"' in RELEASE_WORKFLOW
