# gdnsd-vm

A Juju machine charm for the gdnsd authoritative DNS server on Ubuntu 24.04.
It installs the prebuilt package from Ubuntu's signed APT repositories when the
package is absent. It adopts an existing installation and preserves its files.
Package upgrades remain an operator responsibility. Refreshing the charm does
not upgrade gdnsd or restart the service.

## How configuration updates work

Persistent gdnsd configuration lives in files. Its control socket supports
commands to apply those files, inspect the service and manage temporary ACME
challenges. It does not provide a general API for editing persistent records.

| File changed | Apply command | Effect |
| --- | --- | --- |
| `/etc/gdnsd/zones/<zone>` | `gdnsdctl reload-zones` | Load zone data without replacing the daemon |
| `/etc/gdnsd/config` | `gdnsdctl replace` | Hand service to a new process that reads the new server and plugin configuration |

A configuration replacement uses the installed binary and preserves its version.
The charm uses the local Unix control socket. It does not expose a TCP management
listener. Operators can submit updates through Juju actions or the restricted SSH
helper described below.

For every update, the charm:

1. Checks the selected file's SHA-256 against the version saved by pull.
2. Copies the current configuration into a staging directory and replaces only
   the selected candidate file there.
3. Runs `gdnsd -c <staging-directory> checkconf`. Invalid input leaves live files
   and the running service unchanged.
4. Saves a backup outside the served zone directory and atomically replaces
   the selected live file while holding a transaction lock.
5. Calls `gdnsdctl reload-zones` for a zone or `gdnsdctl replace` for the global
   configuration, then checks that gdnsd is running.
6. Restores and reapplies the previous file if activation fails. An unsuccessful
   rollback is reported as a failure requiring operator attention.

`--validate-only` performs validation without applying. A zone operation changes
only the named zone file. Plugin resources are defined in the global configuration;
adding a zone that refers to new resources also requires a separate global update.
Keep global resources compatible with existing zone references during that sequence.

DNSControl can generate ordinary zone files, but cannot replace gdnsd's validator
for its dynamic records and plugin configuration. Use the native validator for
these updates.

## Update configuration with a Juju client

Use this path for an operator working from a workstation with model access.
The scripts call the charm's `get-config` and `update-config` actions through
Juju. The workstation needs Python 3.10 or later, Juju 3.6 and permission to
run actions on the selected unit. It needs no SSH deployment key.

Run the scripts from this repository.
Each target must include its controller and model. Pull saves an editable file
and a `.orig.json` file containing the original checksum and target identity.

```bash
python3 scripts/pull_gdnsd_config.py \
  --model CONTROLLER:MODEL --unit gdnsd-vm/0 \
  --zone x.example.com --file x.zone
# Edit x.zone, including its SOA serial when the zone changes.
python3 scripts/push_gdnsd_config.py \
  --model CONTROLLER:MODEL --unit gdnsd-vm/0 \
  --zone x.example.com --file x.zone --validate-only
python3 scripts/push_gdnsd_config.py \
  --model CONTROLLER:MODEL --unit gdnsd-vm/0 \
  --zone x.example.com --file x.zone
```

Use `--global-config` instead of `--zone` to pull or push `/etc/gdnsd/config`.
Pull again if someone else changed the remote file. Scripts reject conflicting
updates rather than overwriting them.

Repeat `--unit` to select multiple units in the same explicit model. Use the same
selection for pull and push:

```bash
python3 scripts/pull_gdnsd_config.py \
  --model CONTROLLER:MODEL --unit gdnsd-vm/0 --unit gdnsd-vm/1 \
  --zone x.example.com --file shared.zone
# Edit shared.zone, including its SOA serial when the zone changes.
python3 scripts/push_gdnsd_config.py \
  --model CONTROLLER:MODEL --unit gdnsd-vm/0 --unit gdnsd-vm/1 \
  --zone x.example.com --file shared.zone
```

A multi-unit pull requires identical file contents on every selected unit. If the
sources differ, pull each unit individually into separate files. Metadata records
each unit's original digest. A multi-unit push validates every selected unit before
applying to any unit, then applies sequentially. `--validate-only` validates all
selected units without applying. If an application fails, the error identifies the
failed target and units already applied. Their updated digests remain in the local
metadata. There is no distributed rollback; inspect the failed target before retrying.
Run separate commands for different models. There is no automatic replication
between models.

Large configuration reads use numbered base64 result parts when the encoded content
exceeds 64 KiB. Each part is sent in a separate Juju result call to avoid the
operating system argument limit. The bundled pull script reassembles the parts
and verifies their SHA-256 digest before writing the file. Use the updated script
with this charm revision. Small reads retain the existing `content-b64` field.
Direct action consumers must join `content-b64-part-0000` and subsequent numbered
fields according to `content-b64-part-count`, then decode the combined base64.

## Release configuration from GitHub Actions over SSH

Use this path when a separate repository holds the approved configuration. The
release runner needs SSH access to each authority. It does not need a Juju
client, controller credentials or model access. Juju remains
responsible for deploying and refreshing the charm. The charm installs the
[host helper](#restricted-ssh-configuration-management) on each machine.

Keep the native `config` file and each `zones/<zone>` file in the configuration
repository. A small repository can start with this layout:

```text
config
zones/example.com
targets.json
known_hosts
.github/workflows/release.yml
```

Keep a fixed target inventory and a `known_hosts` file whose host keys were
checked through a trusted administrative path. Store one private
deployment key per authority as a protected GitHub Actions secret. Install the
matching public key on that authority under a dedicated account, then restrict
it with the [SSH and sudo rules](#ssh-and-sudo-access) below. The charm does not
create this account or install keys.

The release workflow has two stages:

1. On a pull request, check native syntax with packaged gdnsd, compare the
   proposed configuration and zone serials with the approved revision, and run
   isolated tests. This stage has no deployment keys.
2. After a reviewed merge to `main`, use a protected production environment
   and a serialized job. Write each secret to a temporary key file, call the
   helper over SSH, then remove the files. A manual workflow run can perform
   read-only snapshot or verification without applying a release.

For each release, the runner snapshots every target and checks for drift. It
asks every helper to validate the complete candidate before any target changes.
It then applies and verifies one selected authority, followed by the remaining
authorities concurrently. Save per-target progress, before and after snapshots,
checksums and failures as workflow artifacts. A failure after the first apply
requires an operator to inspect which authorities completed; the helper can
roll back a failed *local* transaction, but there is no rollback across machines.

The runner sends a versioned JSON request on SSH standard input and reads one
JSON response. It uses `snapshot`, `validate`, `apply` and `status`; it never
uploads a shell script or writes directly to `/etc/gdnsd`. Include the snapshot
file digests and deployment token in each validation or apply request so a
concurrent change stops the release. See the [protocol](#host-helper-protocol)
for the fields and transaction behavior.

## Deployment

Deploy the published charm from Charmhub:

```bash
juju deploy gdnsd-vm --channel latest/edge \
  --model CONTROLLER:MODEL --base ubuntu@24.04
juju expose gdnsd-vm --model CONTROLLER:MODEL
```

For a local build, run `charmcraft pack` and deploy the generated
`gdnsd-vm_amd64.charm` file instead.

Verify the actual artifact filename emitted by charmcraft. The charm opens
UDP/TCP port 53. Fresh installations bind localhost and the unit's private IP;
existing listener configuration is preserved. Supply a zone before expecting
useful public answers. Configure delegation separately in the parent zone.

Zone actions accept any valid zone name. Global configuration and shared GeoIP
changes can affect every served zone. Manage parent-zone records and delegation
through your normal DNS management process.

## Update the GeoIP database

`sync-geoip` downloads a MaxMind City or Country database to a staging
directory. It accepts raw `.mmdb`, gzip-compressed `.mmdb`, and standard tar or
tar.gz archives containing exactly one regular `.mmdb` file. Compression is
detected from the content, so the URL does not need a filename extension. It checks the database metadata and sample lookups, then validates
the candidate with gdnsd. If the data changed, it atomically installs the file
at `/etc/gdnsd/geoip/GeoLite2-City.mmdb` and runs `gdnsdctl replace` to load it.
A failed activation restores the previous file and tries to load it again.
An unchanged database does not replace the daemon.

```bash
juju run gdnsd-vm/0 sync-geoip --model CONTROLLER:MODEL \
  url=https://DATABASE-HOST/GeoLite2-City.mmdb
# Reuse the remembered URL on this unit.
juju run gdnsd-vm/0 sync-geoip --model CONTROLLER:MODEL
```

The first call needs `url`. The charm remembers the last nonempty URL supplied
on each unit, even when the attempt fails. Later calls reuse it unless a new URL
is supplied. The action displays the URL in its results and records the installed
file's SHA-256, database type and build timestamp. Stored URLs survive hooks,
reboots and charm refreshes. Units do not share this setting automatically.

An optional `sha256` parameter verifies the downloaded bytes for that call. For
a compressed download, use the archive checksum. Results report the installed
MMDB checksum as `sha256`, the downloaded file checksum as `download-sha256`,
and the detected packaging as `download-format`.
It is not retained for later calls, which allows a stable URL to provide a new
database revision. Prefer HTTPS endpoints. Recognized Nextcloud public-share URLs are resolved to their download endpoint;
the original share URL remains the remembered setting. HTML login pages still
fail validation. Downloads and expanded data are each limited to 256 MiB.
Archives with links, traversal paths, multiple databases or extension metadata
are rejected before extraction. A MaxMind license or a private download endpoint may be needed for
production databases; the charm does not obtain a license or generate a database.

A failed download, validation or configuration application leaves the unit
`waiting` with a message to supply a valid version. The failed action and Juju
logs contain the cause. Status hooks keep checking the running service but retain
the waiting state until the matching configuration problem is resolved. A real
service health failure takes priority and reports `blocked`. Correcting another
zone or restarting the service does not hide an unresolved configuration error.

The database is shared by configured GeoIP resources. Database replacement can
affect every zone using those resources.

## Local health and workload version

Every `update-status` checks the local systemd state and gdnsd control socket,
then sends a root SOA query over both UDP and TCP to `127.0.0.1:53`. The DNS
check accepts a normal answer, NXDOMAIN or REFUSED because this server is
authoritative only. Each DNS transport has a two-second socket timeout.

A healthy unit reports `active` with a message such as
`running; GeoIP installed: GeoLite2-City 2025-05-23T11:21:08Z`.
MaxMind identifies database builds by their type and UTC build timestamp.
This describes the installed file. gdnsd does not expose a separate loaded-database
version through its control API. A successful sync validates and reloads that file.
A fresh unit without a database reports `GeoIP not installed`. Invalid installed
metadata produces a diagnostic log and waiting status requesting a valid file. A stopped service or
failed health check reports `blocked` with its observed state or failure reason. Checks
do not restart the service. Juju's workload version comes from the running daemon,
for example `3.8.2`. `get-info` also reports the Ubuntu package version, for example
`3.8.2-1build2`. It also returns `geoip-database-type`, `geoip-build-time`,
`geoip-build-epoch`, `geoip-database-path`, `geoip-sha256` and
`geoip-version-source=installed-file-metadata`. Status inspection reads metadata;
the full file hash is calculated for `get-info` rather than on every status hook.
An unavailable running version does not erase the last version
Juju observed. Install, refresh and successful service/configuration actions
also refresh the local health status.

## SOA serial visibility

Every status observation discovers local zone files and compares each file's apex
SOA serial with an authoritative, nonrecursive TCP SOA answer from localhost.
Different zones may have different serials. Compare corresponding zones across
units when checking a rollout. The running gdnsd software version remains separate.

The status message appends a compact SOA summary before the GeoIP summary. Each
entry shows `configured/served`, for example:

```text
running; SOA example.org 42/42 in sync; lab.example.org 17/17 in sync; GeoIP not installed
```

A serial mismatch, missing SOA, failed query or unreadable file produces waiting
status while the daemon remains healthy. Existing service, deployment and
configuration errors keep their priority. Observations do not reload or restart
gdnsd. A later successful observation clears the SOA waiting condition. A fresh
unit with no zone files remains healthy.

`juju run gdnsd-vm/0 get-info` adds:

- `zone-serials-json`: a JSON object keyed by original zone filename, with integer
  `configured-serial` and `served-serial` when known, `in-sync`, and an `error`
  when observation fails. Unknown serials are omitted; a real serial of zero is
  retained. JSON preserves literal domain names across Juju action-result keys.
- `zone-serials-ok`: whether all discovered zones were inspected and matched.
- `zone-serials-summary` and `zone-serials-error`: bounded summaries. The complete
  per-zone error map and diagnostic logs retain details omitted from status.

SOA queries have a one-second timeout and a five-second total inspection budget.
Discovered but uninspected zones remain visible with a budget diagnostic.
If discovery itself exceeds the budget, its partial result is reported as an error. Zone files larger than
2 MiB produce an inspection error. Comments, multiline SOA records, TTL units,
origins and gdnsd filename conventions are supported. Included files are not
followed; an explicit apex SOA in the main file is inspected normally, while an
SOA available only through `$INCLUDE` produces an unsupported-inspection diagnostic.
The action's `active` field describes daemon health; use `zone-serials-ok` for
serial agreement.

## Actions and diagnostics

Read and apply configuration through `get-config`, `validate-config` and
`apply-config`. Each accepts an explicit zone or global scope. The scripts provide
file handling for these actions. Use `service` with `action=start`, `stop`,
`restart`, `status`, `enable` or `disable` for the gdnsd systemd unit. `status`
is observational. `get-info` reports the running and package versions and service state.
`sync-geoip` manages the GeoIP database using its remembered per-unit URL.
Configuration backups are local recovery material, not an off-machine backup.

See [architecture](ARCHITECTURE.md) for implementation details and
[development](DEVELOPING.md) for build, test and release commands.

## References

- [gdnsd control commands](https://github.com/gdnsd/gdnsd/blob/v3.8.2/docs/gdnsdctl.podin)
- [Ubuntu Noble gdnsd package](https://packages.ubuntu.com/noble/net/gdnsd)

## Metrics and logs

The charm exposes native gdnsd statistics at `127.0.0.1:9153/metrics` through
`gdnsd-exporter.service`. The exporter runs as the gdnsd user and reads the
local control socket. It does not open a public port. Refreshing the charm
updates this auxiliary service without restarting or upgrading gdnsd.

Counters cover every zone served by the daemon, including direct test queries
and local health probes. They do not distinguish traffic by zone. This implementation does not record client addresses or query names.
`gdnsd_scrape_success` is zero when collection or validation fails. Failed
scrapes omit native counters rather than reporting false zeros.

The exporter also reads `gdnsdctl states`, the health monitor state of each
`<address>/<service type>` pair. `gdnsd_service_up` is the state gdnsd answers
with, 1 for UP and 0 for DOWN. `gdnsd_service_monitor_up` is the latest monitor
result. They differ only when an operator forces a state, which sets
`forced="true"`. Pairs without a monitor are omitted. A DOWN pair means gdnsd has
stopped handing out that address for that service, so a failover is in effect.
`gdnsd_states_scrape_success` reports state collection apart from the counters. The exporter
logs the failure to its journal. Native uptime and counters reset with gdnsd.

Attach a compatible alloy-sub over both `juju-info` and `machine-observability`.
Connect its `send-remote-write` and `send-loki-logs` endpoints to your Prometheus
and Loki offers. Connect the principal's `grafana-dashboard` endpoint directly
to the Grafana offer. For example, with your controller-qualified test model:

```sh
juju deploy -m "$MODEL" alloy-sub --channel latest/edge --revision 36
juju integrate -m "$MODEL" gdnsd-vm:juju-info alloy-sub:juju-info
juju integrate -m "$MODEL" gdnsd-vm:machine-observability alloy-sub:machine-observability
juju consume -m "$MODEL" CONTROLLER:OWNER/MODEL.prometheus cos-prometheus
juju consume -m "$MODEL" CONTROLLER:OWNER/MODEL.loki cos-loki
juju consume -m "$MODEL" CONTROLLER:OWNER/MODEL.grafana cos-grafana
juju integrate -m "$MODEL" alloy-sub:send-remote-write cos-prometheus:receive-remote-write
juju integrate -m "$MODEL" alloy-sub:send-loki-logs cos-loki:logging
juju integrate -m "$MODEL" gdnsd-vm:grafana-dashboard cos-grafana:grafana-dashboard
```

The v3 declaration includes gdnsd and exporter journals and a Prometheus alert
artifact. `GdnsdDown` fires after two minutes if Prometheus cannot scrape the
exporter (`up == 0`) or the exporter cannot collect native gdnsd statistics
(`gdnsd_scrape_success == 0`). The rule selects this Juju model UUID and
application. The `up` branch also selects the gdnsd exporter job, so a failed
host-metrics scrape does not trigger this alert. The reported `juju_unit` comes
from the failing metric series.
If Alloy or the remote-write path stops sending all samples, this rule cannot
identify the missing unit; monitor that path separately.
Metrics scrape every 15 seconds. Alloy derives each principal unit from its
juju-info relation and forwards the source model, model UUID, application,
unit and charm labels. The leader publishes the shared source declaration.

The `gdnsd native server metrics` dashboard displays request rates, response
codes, transport errors, uptime, collection status and journals. It has model
and unit selectors. The availability alert is the only configured threshold.

Useful PromQL, scoped further with the source Juju labels as needed:

```promql
sum by (juju_model, protocol) (rate(gdnsd_requests_total[5m]))
sum by (juju_model, rcode) (rate(gdnsd_responses_total[5m]))
sum by (juju_model, protocol, operation) (rate(gdnsd_transport_errors_total[5m]))
gdnsd_scrape_success
sum by (juju_model, service_type) (1 - gdnsd_service_up)
gdnsd_service_up == 0
```

To diagnose local collection, run `curl -fsS http://127.0.0.1:9153/metrics` on
the unit and inspect `journalctl -u gdnsd-exporter.service`. A healthy local
endpoint does not prove backend delivery. Check recent Prometheus samples and
Loki entries with the principal's Juju labels before relying on monitoring.

## Restricted SSH configuration management

Install and charm refresh reconcile `/usr/local/sbin/gdnsd-config-manager` and
root-owned Python sources under `/usr/local/lib/gdnsd-vm`. Refresh installs these
files without restarting gdnsd or changing its package, configuration or GeoIP
database. The helper runs with the system Python and uses only its standard
library. Existing Juju actions and relations remain available.

### SSH and sudo access

The helper needs root access to read and replace gdnsd files, run native
validation and use the local control socket. Give the deployment account sudo
permission for only this command, with no password prompt. For example, use a
dedicated `gdnsd-deploy` account and a root-owned sudoers file:

```sudoers
gdnsd-deploy ALL=(root) NOPASSWD: /usr/local/sbin/gdnsd-config-manager ssh
```

Restrict that account's public key in `authorized_keys`. Replace the example
key with the public half of the secret held by the release environment:

```text
restrict,command="sudo -n /usr/local/sbin/gdnsd-config-manager ssh" ssh-ed25519 AAAA... release-key
```

OpenSSH's `restrict` option disables PTYs and forwarding. The forced command
ignores any command requested by the SSH client. The sudo rule grants only the
fixed helper entry point, and `sudo -n` fails if the rule is missing. Keep the
account, `authorized_keys` and sudoers file under administrator control. Make
the sudoers file root-owned and mode `0440`; check the proposed file with
`visudo -cf /path/to/proposed-file` before installing it. Do not grant general
passwordless sudo or shell access through this key.

Pin each host key in the release runner's `known_hosts` file and require strict
host-key checking. Obtain the host key independently before committing it;
do not accept a new key during a deployment. Use separate keys per authority
so one key can be revoked without replacing all of them. The host helper and
its Python sources are root-owned. Charm refresh reconciles them without
restarting gdnsd.

### Host helper protocol

The command reads one bounded JSON request on stdin and writes one JSON response
on stdout. Every request requires `"version":1` and an `operation`. Responses are
`{"version":1,"ok":true,"result":{...}}`, or
`{"version":1,"ok":false,"error":"..."}` with a nonzero exit status.

- `snapshot` requires an explicit `zones` list. Pass `[]` for a config-only
  snapshot.
  `result.files` contains `config` and selected `zones/<fqdn>`
  entries with `sha256`, `content-b64` and `exists`. A missing file has digest
  `absent`. `result.deployment` contains the last release checkpoint, or `{}`
  before initialization. `result.deployment-token` is the SHA256 of canonical
  JSON containing that checkpoint's `release` and `files` maps.
- `status` reports `healthy`, control socket output, deployment state and an
  error message. It checks systemd and local UDP/TCP DNS without restarting.
- `validate` and `apply` require `files`, mapping exact configuration names to
  base64 UTF-8 contents, and `expected`, mapping exactly those names to their
  snapshot digests or `absent`. The required `expected-deployment` field contains
  the snapshot's deployment token. The helper rejects a changed release identity
  under the same transaction lock, even if selected file contents are unchanged.
  Each file is limited to 2 MiB; the decoded
  request is limited to 8 MiB, including an optional `bridge-b64` global config.
  Responses include final digest maps in `files` and `checksums`, plus `changed`
  and `validated` booleans. Validation changes no live files or checkpoint.

Optional `release` fields are `commit` with 40 lowercase hexadecimal characters,
`source-sha256` with 64, a uint32 `serial`, and an `id` of up to 128 letters,
digits, dots, underscores, colons or hyphens. Successful apply records release
metadata and final hashes in `deployment.release` and `deployment.files`, even
when contents are identical. Identical contents cause no native activation.
Deployment state also includes error and repair information used by charm status.

For resource renames, supply `bridge-b64` containing both old and new global
resource definitions. The helper validates the bridge with existing zones,
each changed selected zone under the bridge, then the changed final global
configuration.
It runs `gdnsd checkconf` after each stage that changes the staged tree and
skips duplicate stages. If a validate request changes no staged file, it still
checks the complete tree once. A zone-only release with unchanged global
configuration does not need a bridge.
All validation precedes live writes. Apply activates those same stages in order,
with `replace` for globals and `reload-zones` for zones. Failed activation restores
all affected files and their ownership/modes, then activates the original tree.
A failed rollback reports partial failure and the backup directory for recovery.
A later identical-file apply is rejected while its scopes require activation
recovery. Restore and activate a known-good configuration using operator access,
then apply a changed, validated release to establish a new checkpoint. Successful
operations clear only the failure scopes covered by their selected files.
