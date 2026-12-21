"""Native counters must remain trustworthy when collection fails."""

from unittest.mock import patch

import pytest

from exporter import collect, render, render_states


def stats():
    return {
        "uptime": 10,
        "stats": {
            key: 0
            for key in ("noerror", "refused", "nxdomain", "notimp", "badvers", "formerr", "dropped")
        },
        "udp": {"reqs": 7, "recvfail": 0, "sendfail": 0, "tc": 0},
        "tcp": {"reqs": 3, "recvfail": 0, "sendfail": 0, "acceptfail": 0, "conns": 3},
    }


def test_native_counter_types_and_protocols():
    output = render(stats())
    assert "# TYPE gdnsd_requests_total counter" in output
    assert 'gdnsd_requests_total{protocol="udp"} 7' in output
    assert 'gdnsd_requests_total{protocol="tcp"} 3' in output
    assert "gdnsd_uptime_seconds 10" in output


@pytest.mark.parametrize("value", [-1, True, "1", None])
def test_invalid_counter_rejected(value):
    data = stats()
    data["udp"]["reqs"] = value
    with pytest.raises(ValueError):
        render(data)


def test_failed_collection_does_not_publish_zero_counters():
    with patch("exporter.subprocess.run", side_effect=TimeoutError("timeout")):
        output = collect()
    assert "gdnsd_scrape_success 0" in output
    assert "gdnsd_requests_total" not in output


def states():
    return {
        "192.0.2.10/api-example-mainnet": {"state": "UP", "real_state": "UP"},
        "198.51.100.10/api-example-mainnet": {"state": "DOWN", "real_state": "DOWN"},
        "203.0.113.10/api-example-testnet": {"state": "UP!", "real_state": "DOWN"},
        "virtual/up": {"state": "NA", "real_state": "NA"},
    }


def run_gdnsdctl(argv, **kwargs):
    import json
    from subprocess import CompletedProcess

    payload = stats() if argv[-1] == "stats" else states()
    return CompletedProcess(argv, 0, json.dumps(payload), "")


def test_successful_collection():
    with patch("exporter.subprocess.run", side_effect=run_gdnsdctl) as run:
        output = collect()
    assert "gdnsd_scrape_success 1" in output
    assert "gdnsd_states_scrape_success 1" in output
    assert "gdnsd_requests_total" in output
    assert "gdnsd_service_up" in output
    timeouts = {call.args[0][-1]: call.kwargs["timeout"] for call in run.call_args_list}
    assert timeouts == {"stats": 6, "states": 3}
    assert sum(timeouts.values()) < 10  # collector scrape timeout
    assert all(call.args[0][1:3] == ["-t", "5"] for call in run.call_args_list)  # gdnsdctl minimum


def test_service_states():
    output = render_states(states())
    assert "# TYPE gdnsd_service_up gauge" in output
    aleph = 'service_type="api-example-mainnet",forced="false"}'
    acala = 'address="203.0.113.10",service_type="api-example-testnet"'
    assert f'gdnsd_service_up{{address="192.0.2.10",{aleph} 1' in output
    assert f'gdnsd_service_up{{address="198.51.100.10",{aleph} 0' in output
    assert f'gdnsd_service_up{{{acala},forced="true"}} 1' in output
    assert f'gdnsd_service_monitor_up{{{acala},forced="false"}} 0' in output
    assert "virtual" not in output


@pytest.mark.parametrize("state", ["DANGER", None, 1])
def test_unknown_state_rejected(state):
    with pytest.raises((ValueError, AttributeError)):
        render_states({"192.0.2.1/x": {"state": state, "real_state": "UP"}})


def test_failed_states_keep_native_counters():
    def run(argv, **kwargs):
        if argv[-1] == "states":
            raise TimeoutError("timeout")
        return run_gdnsdctl(argv, **kwargs)

    with patch("exporter.subprocess.run", side_effect=run):
        output = collect()
    assert "gdnsd_scrape_success 1" in output
    assert "gdnsd_states_scrape_success 0" in output
    assert "gdnsd_service_up" not in output
