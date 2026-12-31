"""Shared target for the retained-model integration suite."""

import os
from pathlib import Path

import jubilant
import pytest


@pytest.fixture(scope="session")
def target():
    """Select an explicitly opted-in test model and retain every resource."""
    model = os.environ.get("TEST_MODEL", "")
    artifact = Path(os.environ.get("CHARM_PATH", "missing.charm")).resolve()
    if not model or ":" not in model or os.environ.get("GDNSD_NONPRODUCTION") != "1":
        pytest.skip("set TEST_MODEL=CONTROLLER:MODEL and GDNSD_NONPRODUCTION=1")
    if not artifact.is_file():
        pytest.fail("CHARM_PATH must identify a built local charm")
    app = os.environ.get("TEST_APPLICATION", "gdnsd-vm")
    juju = jubilant.Juju(model=model, wait_timeout=600)
    status = juju.status()
    assert status.model.name == model.split(":", 1)[1].split("/")[-1]
    if os.environ.get("GDNSD_DEPLOY") == "1":
        assert app not in status.apps, "refusing to replace an existing application"
        base = os.environ.get("TEST_BASE") or "ubuntu@24.04"
        juju.deploy(artifact, app, base=base, to=os.environ.get("TEST_MACHINE", "0"))
    juju.wait(lambda s: app in s.apps and jubilant.all_active(s, app), timeout=600)
    return juju, app, artifact
