"""Retained-model checks for a local gdnsd-vm artifact and local DNS updates."""

import base64
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import tarfile
from pathlib import Path

import jubilant
import pytest


def action(juju, app, name, params):
    """Run one synchronous action with time for full native validation."""
    results = juju.run(f"{app}/0", name, params, wait=300).results
    for key in ("exists", "changed", "validated", "active", "zone-serials-ok"):
        if key in results and isinstance(results[key], str):
            assert results[key].lower() in {"true", "false"}
            results[key] = results[key].lower() == "true"
    return results


LOCAL_ZONE = "charm.example.test"
ZONE_MARKER = "; owned by the gdnsd-vm integration suite\n"


def ensure_local_zone(juju, app):
    """Load a self-contained zone and refuse to overwrite a caller-owned file."""
    current = action(juju, app, "get-config", {"zone": LOCAL_ZONE})
    if current["exists"]:
        content = base64.b64decode(current["content-b64"]).decode()
        assert content.startswith(ZONE_MARKER), "refusing to overwrite a caller-owned zone"
        return current
    content = ZONE_MARKER + (
        "$TTL 60\n@ SOA ns.charm.example.test. ops.example.test. 1 60 30 86400 10\n"
        "@ NS ns.charm.example.test.\nns A 192.0.2.53\nstatic A 192.0.2.100\n"
    )
    action(
        juju,
        app,
        "apply-config",
        {
            "zone": LOCAL_ZONE,
            "expected-sha256": current["sha256"],
            "content-b64": base64.b64encode(content.encode()).decode(),
        },
    )
    return action(juju, app, "get-config", {"zone": LOCAL_ZONE})


def unrelated_zone_hashes(juju, app, selected=LOCAL_ZONE):
    """Inspect unselected zones and reject indirection or incomplete inspection."""
    script = """
import hashlib
import sys
from pathlib import Path
lines = []
for path in sorted(Path('/etc/gdnsd/zones').iterdir()):
    if path.is_symlink() or not path.is_file():
        raise RuntimeError('lab zone directory contains an indirect or non-file entry')
    if path.name != sys.argv[1]:
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        lines.append(digest + '  ' + path.name)
print('\\n'.join(lines))
"""
    return juju.ssh(f"{app}/0", shlex.join(["sudo", "python3", "-c", script, selected]))


def test_zone_roundtrip_validation_and_conflicts(target):
    """Accept a valid local update and reject invalid or stale candidates."""
    juju, app, _ = target
    before_other_zones = unrelated_zone_hashes(juju, app)
    old = ensure_local_zone(juju, app)
    content = base64.b64decode(old["content-b64"]).decode()
    # Use a static test label so existing health/routing resources stay untouched.
    content = re.sub(r"^charm-check\s+.*\n", "", content, flags=re.MULTILINE)
    content += "charm-check 60 A 192.0.2.201\n"
    serial = re.search(r"(SOA\s+\S+\s+\S+\s+)(\d+)", content)
    assert serial
    content = content[: serial.start(2)] + str(int(serial[2]) + 1) + content[serial.end(2) :]
    params = {
        "scope": "zone",
        "zone": LOCAL_ZONE,
        "expected-sha256": old["sha256"],
        "content-b64": base64.b64encode(content.encode()).decode(),
    }
    preview = action(juju, app, "validate-config", params)
    assert preview["validated"] and not preview["changed"]
    assert action(juju, app, "get-config", {"zone": LOCAL_ZONE})["sha256"] == old["sha256"]
    applied = action(juju, app, "apply-config", params)
    assert applied["changed"]
    current = action(juju, app, "get-config", {"zone": LOCAL_ZONE})
    assert current["sha256"] == applied["sha256"]
    assert base64.b64decode(current["content-b64"]).decode() == content
    with pytest.raises(jubilant.TaskError):
        action(juju, app, "apply-config", params)
    bad = dict(
        params,
        **{
            "expected-sha256": current["sha256"],
            "content-b64": base64.b64encode(b"not a valid zone file\n").decode(),
        },
    )
    with pytest.raises(jubilant.TaskError):
        action(juju, app, "apply-config", bad)
    assert action(juju, app, "get-config", {"zone": LOCAL_ZONE}) == current
    assert unrelated_zone_hashes(juju, app) == before_other_zones
    assert "192.0.2.201" in juju.ssh(
        f"{app}/0", f"dig @127.0.0.1 charm-check.{LOCAL_ZONE} A +short +norecurse"
    )
    # Recover the persisted validation warning using the known-good live zone.
    # Later retained-model tests require a healthy application at their entry.
    repaired = action(
        juju,
        app,
        "validate-config",
        {
            "scope": "zone",
            "zone": LOCAL_ZONE,
            "expected-sha256": current["sha256"],
            "content-b64": current["content-b64"],
        },
    )
    assert repaired["validated"] and not repaired["changed"]
    juju.wait(lambda state: jubilant.all_active(state, app), timeout=60)


def test_script_pull_validate_push(target, tmp_path):
    """Exercise the shipped command-line workflow against the real actions."""
    juju, app, _ = target
    root = Path(__file__).resolve().parents[2]
    ensure_local_zone(juju, app)
    zone = tmp_path / "local.zone"
    args = [
        "--model",
        juju.model,
        "--unit",
        f"{app}/0",
        "--zone",
        LOCAL_ZONE,
        "--file",
        str(zone),
    ]
    for script, extra in [
        ("pull_gdnsd_config.py", []),
        ("push_gdnsd_config.py", ["--validate-only"]),
        ("push_gdnsd_config.py", []),
    ]:
        if script == "push_gdnsd_config.py" and extra:
            text = zone.read_text()
            serial = re.search(r"(SOA\s+\S+\s+\S+\s+)(\d+)", text)
            assert serial
            text = text[: serial.start(2)] + str(int(serial[2]) + 1) + text[serial.end(2) :]
            zone.write_text(text + "; round-trip through the operator scripts\n")
        result = subprocess.run(
            ["python3", str(root / "scripts" / script), *args, *extra],
            text=True,
            capture_output=True,
            timeout=330,
        )
        assert result.returncode == 0, result.stderr or result.stdout


def test_global_configuration_handoff_only_on_fresh_model(target):
    """Change a harmless global option only on a dedicated lab unit."""
    if os.environ.get("GDNSD_TEST_GLOBAL") != "1":
        pytest.skip("global configuration testing requires GDNSD_TEST_GLOBAL=1")
    juju, app, _ = target
    assert not unrelated_zone_hashes(juju, app).strip(), "use a dedicated lab unit"
    old = action(juju, app, "get-config", {"scope": "global"})
    content = base64.b64decode(old["content-b64"]).decode() + "\n# integration config handoff\n"
    old_pid = juju.ssh(f"{app}/0", "systemctl show gdnsd.service --property MainPID")
    action(
        juju,
        app,
        "apply-config",
        {
            "scope": "global",
            "expected-sha256": old["sha256"],
            "content-b64": base64.b64encode(content.encode()).decode(),
        },
    )
    assert juju.ssh(f"{app}/0", "systemctl show gdnsd.service --property MainPID") != old_pid
    assert action(juju, app, "get-info", {})["active"]


def test_refresh_preserves_process_files_and_package(target):
    """Refresh the charm only when requested and verify the running workload."""
    if os.environ.get("GDNSD_REFRESH") != "1":
        pytest.skip("set GDNSD_REFRESH=1 to exercise charm refresh")
    juju, app, artifact = target
    command = (
        "systemctl show gdnsd.service --property MainPID; "
        "sudo sha256sum /etc/gdnsd/config /etc/gdnsd/zones/*; dpkg-query -W gdnsd"
    )
    before = juju.ssh(f"{app}/0", command)
    juju.refresh(app, path=artifact)
    juju.wait(
        lambda s: jubilant.all_active(s, app) and jubilant.all_agents_idle(s, app), timeout=600
    )
    assert juju.ssh(f"{app}/0", command) == before


def test_local_health_and_running_workload_version(target):
    """Expose the daemon version and running state after the health check."""
    juju, app, _ = target
    info = action(juju, app, "get-info", {})
    assert info["active"] and info["state"] == "running"
    assert re.fullmatch(r"\d+\.\d+\.\d+.*", info["workload-version"])
    assert info["package-version"]
    status = juju.status()
    assert status.apps[app].version == info["workload-version"]
    assert info["geoip-state"] in {"installed", "absent"}
    assert info["geoip-version-source"] == "installed-file-metadata"
    if info["geoip-state"] == "installed":
        assert info["geoip-build-time"].endswith("Z")
        assert info["geoip-sha256"]
        assert (
            info["geoip-build-time"] in status.apps[app].units[f"{app}/0"].workload_status.message
        )
    assert status.apps[app].units[f"{app}/0"].workload_status.message.startswith("running;")


def test_health_reports_stopped_and_recovers_only_on_fresh_model(target):
    """Stop and restore only an explicitly opted-in dedicated lab service."""
    if os.environ.get("GDNSD_TEST_GLOBAL") != "1":
        pytest.skip("service-stop check requires a dedicated lab model")
    juju, app, _ = target
    assert not unrelated_zone_hashes(juju, app).strip(), "use a dedicated lab unit"
    try:
        result = action(juju, app, "service", {"action": "stop"})
        assert not result["active"]
        info = action(juju, app, "get-info", {})
        assert not info["active"] and info["state"] == "inactive"
        assert (
            juju.status()
            .apps[app]
            .units[f"{app}/0"]
            .workload_status.message.startswith("inactive;")
        )
    finally:
        action(juju, app, "service", {"action": "start"})
    assert action(juju, app, "get-info", {})["state"] == "running"


@pytest.fixture(scope="module")
def geoip_downloads(target):
    """Serve pinned raw, compressed and invalid data on the test unit's loopback."""
    if os.environ.get("GDNSD_TEST_GEOIP") != "1":
        pytest.skip("set GDNSD_TEST_GEOIP=1 on a dedicated test unit")
    juju, app, _ = target
    assert not unrelated_zone_hashes(juju, app).strip(), "use a dedicated lab unit"

    data = Path(__file__).parents[1] / "data"
    database = (data / "GeoIP2-City-Test.mmdb").read_bytes()
    expected = json.loads((data / "provenance.json").read_text())["sha256"]
    assert hashlib.sha256(database).hexdigest() == expected
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as bundle:
        member = tarfile.TarInfo("GeoIP2-City-Test.mmdb")
        member.size = len(database)
        bundle.addfile(member, io.BytesIO(database))

    unit = f"{app}/0"
    directory = juju.ssh(unit, "mktemp -d /tmp/gdnsd-test-geoip.XXXXXXXX").strip()
    service = Path(directory).name.replace(".", "-") + ".service"
    files = {
        "city.mmdb": database,
        "city.tar.gz": archive.getvalue(),
        "invalid.mmdb": b"not a MaxMind database",
    }
    script = """
import base64
import functools
import http.server
import json
import sys
from pathlib import Path

directory = Path(sys.argv[1])
for name, data in json.loads(sys.argv[2]).items():
    (directory / name).write_bytes(base64.b64decode(data))
handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=directory)
with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
    (directory / "port").write_text(str(server.server_port))
    server.serve_forever()
"""
    encoded = json.dumps({name: base64.b64encode(value).decode() for name, value in files.items()})
    try:
        juju.ssh(
            unit,
            shlex.join(
                [
                    "sudo",
                    "systemd-run",
                    "--quiet",
                    "--collect",
                    "--unit",
                    service,
                    "--property=RuntimeMaxSec=1800",
                    "/usr/bin/python3",
                    "-c",
                    script,
                    directory,
                    encoded,
                ]
            ),
        )
        port_file = shlex.quote(directory + "/port")
        port = juju.ssh(
            unit,
            f"timeout 15 sh -c 'until test -s {port_file}; do sleep 0.1; done; cat {port_file}'",
        ).strip()
        assert port.isdecimal()
        yield f"http://127.0.0.1:{port}", expected, hashlib.sha256(archive.getvalue()).hexdigest()
    finally:
        juju.ssh(
            unit, f"sudo systemctl stop {shlex.quote(service)}; rm -rf -- {shlex.quote(directory)}"
        )


def test_geoip_sync_remembers_url_and_preserves_valid_data_on_failure(target, geoip_downloads):
    """Exercise URL reuse, validation and recovery on an opted-in lab unit."""
    juju, app, artifact = target
    base_url, expected, _ = geoip_downloads
    url = base_url + "/city.mmdb"
    database = "/etc/gdnsd/geoip/GeoLite2-City.mmdb"
    before_pid = juju.ssh(f"{app}/0", "systemctl show gdnsd.service --property MainPID")
    result = action(juju, app, "sync-geoip", {"url": url, "sha256": expected})
    assert result["url"] == url and result["sha256"] == expected
    assert result["database-type"] == "GeoIP2-City"
    after_pid = juju.ssh(f"{app}/0", "systemctl show gdnsd.service --property MainPID")
    if result["changed"]:
        assert after_pid != before_pid
    assert juju.ssh(f"{app}/0", f"sudo sha256sum {database}").split()[0] == expected
    reused = action(juju, app, "sync-geoip", {})
    assert reused["url"] == url and not reused["changed"]
    assert juju.ssh(f"{app}/0", "systemctl show gdnsd.service --property MainPID") == after_pid
    bad_url = base_url + "/invalid.mmdb"
    with pytest.raises(jubilant.TaskError) as failure:
        action(juju, app, "sync-geoip", {"url": bad_url})
    assert failure.value.task.results["url"] == bad_url
    assert "MaxMind" in failure.value.task.message
    waiting = juju.status().apps[app].units[f"{app}/0"].workload_status
    assert waiting.current == "waiting" and "valid GeoIP" in waiting.message
    assert juju.ssh(f"{app}/0", f"sudo sha256sum {database}").split()[0] == expected
    # The invalid supplied URL replaced the prior setting, so an omitted URL retries it.
    with pytest.raises(jubilant.TaskError) as failure:
        action(juju, app, "sync-geoip", {})
    assert failure.value.task.results["url"] == bad_url
    logs = juju.ssh(f"{app}/0", f"sudo tail -n 300 /var/log/juju/unit-{app}-0.log")
    assert "MaxMind database validation failed" in logs
    fixed = action(juju, app, "sync-geoip", {"url": url})
    assert not fixed["changed"]
    assert juju.status().apps[app].units[f"{app}/0"].workload_status.current == "active"
    juju.refresh(app, path=artifact)
    juju.wait(
        lambda s: jubilant.all_active(s, app) and jubilant.all_agents_idle(s, app), timeout=600
    )
    assert action(juju, app, "sync-geoip", {})["url"] == url
    assert not unrelated_zone_hashes(juju, app).strip(), "use a dedicated lab unit"


def test_compressed_geoip_download_and_routing(target, geoip_downloads):
    """Install a pinned archive and query routing decisions through the local daemon."""
    juju, app, _ = target
    base_url, database_digest, archive_digest = geoip_downloads
    url = base_url + "/city.tar.gz"
    installed = action(juju, app, "sync-geoip", {"url": url, "sha256": archive_digest})
    assert installed["url"] == url
    assert installed["download-format"] == "tar.gz"
    assert installed["database-type"] == "GeoIP2-City"
    assert installed["sha256"] == database_digest
    assert action(juju, app, "get-info", {})["geoip-sha256"] == database_digest
    ensure_local_zone(juju, app)
    current = action(juju, app, "get-config", {"scope": "global"})
    config = base64.b64decode(current["content-b64"]).decode()
    if "geoip_compressed_test" not in config:
        assert not re.search(r"\bplugins\s*=>", config), (
            "use a dedicated test config without other plugin declarations"
        )
        config += """
plugins => {
  geoip => {
    maps => {
      geoip_compressed_test => {
        geoip2_db => /etc/gdnsd/geoip/GeoLite2-City.mmdb
        datacenters => [eu, us, ap]
        map => { default => [eu, us, ap], NA => [us, eu, ap], AS => [ap, eu, us] }
      }
    }
    resources => {
      geoip_compressed_test => {
        map => geoip_compressed_test
        service_types => up
        dcmap => { eu => 192.0.2.21, us => 192.0.2.22, ap => 192.0.2.23 }
      }
    }
  }
}
"""
        action(
            juju,
            app,
            "apply-config",
            {
                "scope": "global",
                "expected-sha256": current["sha256"],
                "content-b64": base64.b64encode(config.encode()).decode(),
            },
        )
    current = action(juju, app, "get-config", {"zone": LOCAL_ZONE})
    zone = base64.b64decode(current["content-b64"]).decode()
    if "geoip-upgrade-check " not in zone:
        serial = re.search(r"(SOA\s+\S+\s+\S+\s+)(\d+)", zone)
        assert serial
        zone = zone[: serial.start(2)] + str(int(serial[2]) + 1) + zone[serial.end(2) :]
        zone += "geoip-upgrade-check 60/60 DYNA geoip!geoip_compressed_test\n"
        action(
            juju,
            app,
            "apply-config",
            {
                "zone": LOCAL_ZONE,
                "expected-sha256": current["sha256"],
                "content-b64": base64.b64encode(zone.encode()).decode(),
            },
        )
    info = action(juju, app, "get-info", {})
    status = juju.status().apps[app].units[f"{app}/0"].workload_status
    assert status.current == "active" and info["geoip-build-time"] in status.message
    for subnet, expected in [
        ("81.2.69.160/32", "192.0.2.21"),  # Europe in the pinned database.
        ("216.160.83.56/32", "192.0.2.22"),  # North America.
        ("2001:218::/128", "192.0.2.23"),  # Asia.
    ]:
        answer = juju.ssh(
            f"{app}/0",
            f"dig @127.0.0.1 geoip-upgrade-check.{LOCAL_ZONE} A +subnet={subnet} +short +norecurse",
        )
        assert answer.split() == [expected]
    after_pid = juju.ssh(f"{app}/0", "systemctl show gdnsd.service --property MainPID")
    reused = action(juju, app, "sync-geoip", {})
    assert reused["url"] == url and not reused["changed"]
    assert juju.ssh(f"{app}/0", "systemctl show gdnsd.service --property MainPID") == after_pid
    assert not unrelated_zone_hashes(juju, app).strip(), "use a dedicated lab unit"


def test_full_global_config_read(target, tmp_path):
    """Pull the deployed global config across the real Juju action boundary."""
    juju, app, _ = target
    before_other_zones = unrelated_zone_hashes(juju, app)
    expected = juju.ssh(f"{app}/0", "sudo sha256sum /etc/gdnsd/config").split()[0]
    root = Path(__file__).resolve().parents[2]
    output = tmp_path / "global.config"
    subprocess.run(
        [
            "python3",
            str(root / "scripts/pull_gdnsd_config.py"),
            "--model",
            juju.model,
            "--unit",
            f"{app}/0",
            "--global-config",
            "--file",
            str(output),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert hashlib.sha256(output.read_bytes()).hexdigest() == expected
    assert unrelated_zone_hashes(juju, app) == before_other_zones
