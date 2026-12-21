#!/usr/bin/env python3
"""Expose native gdnsd counters and monitored states to a colocated collector."""

from __future__ import annotations

import json
import logging
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer

logger = logging.getLogger(__name__)


def render(data: dict) -> str:
    """Validate the complete required sample before emitting any native values."""
    lines = []

    def metric(name, kind, help_text, samples):
        lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"))
        for labels, value in samples:
            if type(value) is not int or value < 0:
                raise ValueError(f"Invalid nonnegative integer for {name}")
            lines.append(f"{name}{labels} {value}")

    metric("gdnsd_uptime_seconds", "gauge", "Native daemon uptime.", [("", data["uptime"])])
    metric(
        "gdnsd_requests_total",
        "counter",
        "Server-wide requests including probes.",
        [(f'{{protocol="{p}"}}', data[p]["reqs"]) for p in ("udp", "tcp")],
    )
    metric(
        "gdnsd_responses_total",
        "counter",
        "Server-wide responses by code.",
        [
            (f'{{rcode="{code.upper()}"}}', data["stats"][code])
            for code in ("noerror", "refused", "nxdomain", "notimp", "badvers", "formerr")
        ],
    )
    metric(
        "gdnsd_dropped_requests_total",
        "counter",
        "Dropped requests.",
        [("", data["stats"]["dropped"])],
    )
    metric(
        "gdnsd_transport_errors_total",
        "counter",
        "Native transport errors.",
        [
            (f'{{protocol="{p}",operation="{op}"}}', data[p][f"{op}fail"])
            for p, op in (
                ("udp", "recv"),
                ("udp", "send"),
                ("tcp", "recv"),
                ("tcp", "send"),
                ("tcp", "accept"),
            )
        ],
    )
    metric(
        "gdnsd_tcp_connections_total",
        "counter",
        "Accepted TCP connections.",
        [("", data["tcp"]["conns"])],
    )
    metric(
        "gdnsd_udp_truncated_responses_total",
        "counter",
        "Truncated UDP responses.",
        [("", data["udp"]["tc"])],
    )
    return "\n".join(lines) + "\n"


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render_states(data: dict) -> str:
    """Expose each monitored address and service type as 1 (UP) or 0 (DOWN)."""
    metrics = {
        "state": ("gdnsd_service_up", "State gdnsd answers with, including admin overrides."),
        "real_state": ("gdnsd_service_monitor_up", "Latest health monitor result."),
    }
    lines = []
    for field, (name, help_text) in metrics.items():
        lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} gauge"))
        for desc, states in sorted(data.items()):
            state = states[field]
            if state == "NA":  # virtual service without a monitor type
                continue
            if state.rstrip("!") not in ("UP", "DOWN"):
                raise ValueError(f"Unknown gdnsd state {state!r} for {desc}")
            # gdnsd names a monitor "<address>/<service type>"; "!" marks an admin override.
            address, _, service_type = desc.rpartition("/")
            forced = "true" if state.endswith("!") else "false"
            lines.append(
                f'{name}{{address="{_label(address)}",service_type="{_label(service_type)}",'
                f'forced="{forced}"}} {int(state.startswith("UP"))}'
            )
    return "\n".join(lines) + "\n"


def _gdnsdctl(action: str, timeout: int, limit: int) -> dict:
    # gdnsdctl -t accepts 5-300; the subprocess timeout is the real bound. stats (6 s)
    # plus states (3 s) stay within the collector's 10 s scrape timeout.
    result = subprocess.run(
        ["/usr/bin/gdnsdctl", "-t", "5", "-o", action],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )
    if len(result.stdout) > limit:
        raise ValueError(f"Oversized native {action} response")
    return json.loads(result.stdout)


_ERRORS = (
    OSError,
    subprocess.SubprocessError,
    TimeoutError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
)


def collect() -> str:
    """Fail visibly without fabricating zero native counters or states."""
    success = states_success = 0
    native = states = ""
    try:
        native = render(_gdnsdctl("stats", 6, 65536))
        success = 1
    except _ERRORS:
        logger.exception("Unable to collect or validate gdnsd native stats")
    try:
        states = render_states(_gdnsdctl("states", 3, 4 << 20))
        states_success = 1
    except _ERRORS:
        logger.exception("Unable to collect or validate gdnsd monitored states")
    return (
        "# HELP gdnsd_scrape_success Native stats collection succeeded.\n"
        "# TYPE gdnsd_scrape_success gauge\n"
        f"gdnsd_scrape_success {success}\n"
        "# HELP gdnsd_states_scrape_success Monitored state collection succeeded.\n"
        "# TYPE gdnsd_states_scrape_success gauge\n"
        f"gdnsd_states_scrape_success {states_success}\n" + native + states
    )


class Handler(BaseHTTPRequestHandler):
    """Serve metrics only over the local loopback listener."""

    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        body = collect().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        # Successful periodic scrapes do not need one journal entry each.
        if args and str(args[1]) != "200":
            logger.info(format, *args)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    HTTPServer(("127.0.0.1", 9153), Handler).serve_forever()
