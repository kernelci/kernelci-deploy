# Various sysadmin files for KernelCI project

## Deprecation Notice
Many files and directories in this repository are deprecated and will be removed in 1 month if no objections are raised. These files are not used anymore and are kept only for reference. Please check their respective sections for more details.
Date when they will be (likely)removed: 2025-08-23

## Root directory
Various files in root directory:
- ansible: Deprecated Ansible script from legacy KernelCI project, not used anymore. DEPRECATED: Will be removed in 1 month if no objections.
- chromeos.kernelci.org: Deprecated ChromeOS staging environment, not used anymore. DEPRECATED: Will be removed in 1 month if no objections.
- job.py: Deprecated Python script to run/control KernelCI jobs in legacy/jenkins, not used anymore. DEPRECATED: Will be removed in 1 month if no objections.
- kernel.py: Python script to update kernel mirror in KernelCI project.
- kernelci.org: Deprecated legacy production script, not used anymore. DEPRECATED: Will be removed in 1 month if no objections.
- pending.py: Script to handle pending PR and merge them into staging environment. Likely deprecated.
- staging.kernelci.org: Script to run staging environment for KernelCI project. Updated to use new workflows, mostly initiate github actions workflows, and then update local docker images
- update.py: Old script for staging environment, not used anymore. DEPRECATED: Will be removed in 1 month if no objections.

## data/staging.ini
This file contains permit-list for users allowed to access the staging environment (their PRs are automatically deployed).

## k8s/*
Mostly obsolete old recipes for legacy KernelCI Kubernetes cluster (builders)
DEPRECATED: Will be removed in 1 month if no objections.

## kernelci/*
Probably part of legacy scripts, some library.
DEPRECATED: Will be removed in 1 month if no objections.

## kubernetes/*
Various Kubernetes manifests and scripts for KernelCI project.
Check README.md in this directory for more details.

### deploy.cfg
This file contains the deployment configuration for the KernelCI project.
Essential part of api-pipeline-deploy.sh script.

### api-pipeline-deploy.sh
This script is used to deploy the KernelCI API and Pipeline services to a Kubernetes cluster.
It sets up the necessary namespaces, configure IP, DNS name, and other parameters for the services.
It might do complete deployment, or just update the existing deployment (secrets, configmaps, etc.).

### Production updates
Core's manual production workflow uses the [Helm updater](kubernetes/helm/README.md#production-updates).
Complete the [AKS handoff](kubernetes/helm/AKS-MIGRATION.md#hand-over-the-updater-last)
before enabling the workflow. The legacy `kubernetes/api-production-update.sh`
is only for installations that still use raw manifests.

### create_kci_k8s_azure_build.sh
This is initial version (not complete yet) of script to create KernelCI Kubernetes cluster on Azure for builders.

### extract_secret.py
Supplementary script to extract secrets encoded in base64 from Kubernetes cluster.

### caching/*
This directory contains kubernetes manifests for caching services used by KernelCI builders, to reduce load on storage. Right now it is caching only linux-firmware downloads.

## localinstall
This directory contains scripts and configuration files for local installation of KernelCI services. Please check included README.md for more details.

## playbooks/*
This directory contains Ansible playbooks and roles for deploying and managing KernelCI services. Right now we have only complete playbook for production server, incomplete for monitoring server, and some roles for monitoring in `all` directory (node_exporter listening on port 2000)

### playbooks/staging

This playbook manages renewal for the existing `staging.kernelci.org` and
`chromeos.staging.kernelci.org` certificates on the staging API and pipeline host.
It uses the Debian Certbot timer, nginx authentication and an nginx reload
after each successful renewal.

```sh
cd playbooks/staging
ansible-playbook -i inventory.yaml main.yml --check
ansible-playbook -i inventory.yaml main.yml
```

If a certificate's saved settings have drifted, the playbook tests the new
settings against Let's Encrypt staging, then renews that certificate once to
save them with Certbot 2.1. Subsequent runs leave issuance to the timer.
Add `-e certbot_verify_renewal=true` to a normal run to test the saved
settings for both certificates.

### playbooks/dashboard
Playbook for the web dashboard host, which runs the production dashboard
(dashboard.kernelci.org, d.kernelci.org) and the staging one
(staging.dashboard.kernelci.org) side by side:

```sh
cd playbooks/dashboard
ansible-playbook -i inventory.yaml main.yml
```

The compose files here are not templated: both stacks run the compose file that
ships in the `kernelci/dashboard` checkout, so the playbook owns the checkouts,
the environment files, the nginx front end and certificate renewal instead.

Roles:
- `common`: base packages, and Docker only when the host does not have it.
- `nginx`: the TLS front end and the anti-abuse rules (robots.txt, the
  user-agent blocklist and the `fake_macos_blocked` geo check). The blocklist
  file itself is treated as data: created if missing, never rewritten, so a run
  cannot wipe entries added by hand.
- `dashboard-production`: prebuilt ghcr.io images. Refresh them with
  `-e dashboard_production_pull=true`.
- `dashboard-staging`: builds its images on the host. Rebuild with
  `-e dashboard_staging_build=true`.
- `uptime-kuma`: the status page, bound to loopback.
- `dozzle`: container logs through a read-only Docker API proxy. Dozzle binds
  only to loopback, its images are pinned, both containers have health checks
  and restart policies, and an enabled systemd unit reconciles them at boot.
- `certbot`: the renewal timer. Run once with `-e certbot_verify_renewal=true`
  to have the play prove renewal still works.

Dozzle deliberately has no public listener or application login. Reach it
through the Dashboard host's SSH key and a local tunnel:

```sh
ssh -L 8080:127.0.0.1:8080 dashboard
```

Then open `http://127.0.0.1:8080`. The play waits for both containers and the
Dozzle health endpoint before it reports a successful deployment.

Both checkouts sit on a detached HEAD at a reviewed commit, and the playbook
leaves them there. Set `dashboard_production_version` or
`dashboard_staging_version` to move one deliberately; nothing fast-forwards a
running dashboard as a side effect.

The `.env` files are never written from this repository: they hold the Django
secret key, the database password, the Discord webhook and SMTP credentials.
The play fails with instructions if one is missing rather than inventing it.

Note on certificates: this host renews with the pip certbot in `/usr/local/bin`,
not the Debian package. The package ships only `/etc/cron.d/certbot`, which can
never run here (cron is not installed, `/usr/bin/certbot` does not exist, and
the entry skips itself under systemd), so the `certbot` role installs its own
`certbot-renew` service and timer.

### playbooks/kcidb-production
Playbook for the production KCIDB submission endpoint (db.kernelci.org), run
with:

```sh
cd playbooks/kcidb-production
ansible-playbook -i inventory.yaml main.yml
```

It is not a copy of kcidb-staging, because the host is not built the same way:
there is no caddy in front (kcidb-rest binds 80/443 itself and renews its own
certificate through its built-in ACME client), no dashboard (that runs on a
different host), the images are prebuilt from ghcr.io rather than built
locally, and the database is Azure managed Postgres, so the self-hosted
`db`/`dbinit` compose services stay behind their profile. The stack also keeps
its deployed location in `/home/azureuser/kcidb-ng`, next to ~19G of spool and
archive data, rather than the `/srv` path staging uses.

Unlike the kcidb-staging common role, this playbook does not move sshd to port
22022 and does not rewrite root's `authorized_keys`. This host answers on 22,
which is what the Azure network security group publishes.

Roles:
- `common`: base packages, and Docker only when the host does not already
  have it.
- `kcidb-ng`: data directories, the compose file, and the stack itself. The
  `.env` file is only ever created, never rewritten: it holds the JWT secret,
  the storage token and the database password. Images are not refreshed by
  default; deploy current builds with `-e kcidb_pull=always`.
- `archivarius`: the submissions archiver built from `tools/submissions_archivarius`.
  Install or upgrade it with `-e archivarius_deb=/path/to/*.deb`.
- `dozzle`: the container log viewer, bound to loopback and reached over an
  ssh tunnel.

### playbooks/monitoring
Grafana on the monitoring host (mon.kernelci.org):

```sh
cd playbooks/monitoring
ansible-playbook -i inventory.yaml main.yml
```

The host runs a compose stack of seven services (Grafana, VictoriaMetrics,
vmagent, vmalert, alertmanager, a Kubernetes exporter and a Kubernetes web
view) plus a second uptime-kuma, behind caddy and nginx. This playbook covers
Grafana only, which is where the irreplaceable state was: thirteen dashboards
that existed nowhere but the SQLite database on that one VM.

Those dashboards are now in `roles/grafana/files/dashboards`, extracted from
the live database. Re-extract them after editing in the UI with:

```sh
ssh kernelci@mon.kernelci.org 'sudo python3' < tools/grafana_export.py > dashboards.json
```

By default the role only stages the files on the host and configures
provisioning, changing nothing about the running Grafana; the compose file
does not mount them, so they are a backup on disk. Set
`-e grafana_provision_dashboards=true` to have Grafana actually load them,
which is what a rebuilt host wants. Grafana then owns those UIDs as
provisioned dashboards, so the provider also sets `allowUiUpdates` to keep
them editable in the UI.

The `vmstack` role manages the scrape and alerting configuration:
`prometheus.yml` (the map of everything the project monitors: node exporters on
the KCIDB, dashboard, staging and docs hosts, API and pipeline metrics, the
ingester and Django workers, the Kubernetes exporter and the blackbox probes),
`alerts.yml`, `alertmanager.yml` and the blackbox modules. These are
configuration rather than accumulated state, so the repository is the source of
truth and the files are copied verbatim; each component reloads over HTTP, so
nothing is restarted. The role also reports any stack service that is not
running, which is how a dead exporter gets noticed.

`roles/uptime-kuma/files/monitors.json` is a sanitised export of the Uptime
Kuma monitors on this host, produced by `tools/uptime_kuma_export.py`. Uptime
Kuma has no file provisioning, so it is a record of what is watched rather than
something the playbook restores.

Out of scope on purpose: the compose stack itself and the Kubernetes
credentials in `/srv/monitoring/config` and `/srv/monitoring/k8suser`.

### playbooks/status
Playbook for the status page host (status.kernelci.org):

```sh
cd playbooks/status
ansible-playbook -i inventory.yaml main.yml
```

The host runs a single packaged daemon, `kernelci-status`
(https://github.com/nuclearcat/kernelci-status), and nothing else. It binds 80
and 443 itself and obtains its own Let's Encrypt certificate, the same way
kcidb-rest does, so there is no web server, no reverse proxy and no Docker on
this machine. The playbook keeps it that way: there is no common role
installing a container runtime.

The package is not published anywhere. Build it with `./build_deb.sh` from the
source repository (which needs Docker, so not on this host) and install it
with `-e kernelci_status_deb=./output/kernelci-status_*.deb`; without that the
role only checks that the package is already installed.

`/etc/kernelci-status.toml` is only ever created, never rewritten: it carries
the bootstrap administrator password, which upstream tells you to remove once a
real account exists. Note that the upstream example sets `staging = true` for
ACME, which issues untrusted certificates; the template here defaults it to
false.

What the daemon actually checks - endpoints, incidents, maintenance windows,
notification channels - lives in its SQLite database and is edited through the
admin UI. That is state, not configuration, so this playbook manages the daemon
and leaves the checks alone.

### playbooks/production
Playbook for the production web/storage server (`vm-production-2025`, reachable
as `docs.kernelci.org:22022`), run with:

```sh
cd playbooks/production
ansible-playbook -i inventory.yaml main.yml
```

Roles:
- `webserver`: nginx vhosts for docs, storage, chromeos storage (decommissioned,
  serves HTTP 410), files and the MCP endpoint, plus the shared Let's Encrypt
  certificate. Every vhost is rendered from `templates/vhost.j2` out of the
  `vhosts` variable, so the recipe is the source of truth. Names that do not
  resolve yet are left out of the certificate request instead of failing the run.
- `storage`: the `kernelci-storage` container behind files.kernelci.org. The
  config file is created only if missing, since the live one holds credentials.
- `mcp`: public read-only KernelCI MCP server (`kci-dev mcp`, streamable HTTP)
  in a virtualenv under /srv/kci-mcp, running as the `kci-mcp` system user and
  bound to 127.0.0.1:8000. It is published by nginx. kci-dev's HTTP transport
  has no authentication, so the config deliberately carries no pipeline URL and
  no token: without them kci-dev never registers `retry_job` or
  `trigger_checkout`, and the public endpoint can only read.
- `common`: host bootstrap (packages, /data mount, ssh port). Excluded from the
  default run, it is only meant for provisioning a new host.

Where kci-dev comes from is configurable, in `playbooks/production/group_vars/all.yml`
or on the command line. The default is the released package from PyPI:

```yaml
mcp_source: pypi
mcp_kci_dev_version: ""   # a version here pins the release
```

To run an MCP change that has not been released, point it at a repository and a
ref instead - a fork and a work branch are as valid as upstream:

```
ansible-playbook -i inventory.yaml main.yml --tags mcp \
  -e mcp_source=git \
  -e mcp_git_repo=https://github.com/nuclearcat/kci-dev.git \
  -e mcp_git_ref=mcp-improvements
```

The ref is resolved to a commit with `git ls-remote` before anything is
installed, and what is already installed is read back out of the virtualenv -
pip records the commit it installed from in the package's `direct_url.json`,
and that is the only account of the deployed code that cannot drift away from
the code itself. A run reinstalls when the two differ and does nothing when
they do not, so a routine run against a branch that has not moved is a no-op.
The same record is what the weekly update timer rolls back to when a new commit
fails its health check. A ref that is a commit id is treated as a pin and turns
the update timer off, exactly as `mcp_kci_dev_version` does for PyPI.

One pip behaviour is worth knowing about, because both the role and the update
script are built around it: pip treats an installed distribution as satisfying
a requirement whose version it matches, even when the requirement names a
different commit. kci-dev carries the same version across commits and between a
release and a branch built from it, so `pip install --upgrade` will clone the
repository, resolve the commit, install nothing and exit 0. Only
`--force-reinstall` replaces a same-version build, and both the role and the
update script check afterwards that the virtualenv really holds the commit that
was asked for rather than trusting the exit status.

The MCP endpoint is temporarily served at
`https://storage.chromeos.kernelci.org/mcp`, reusing a decommissioned vhost that
already has a certificate. Once an A record for `mcp.kernelci.org` exists, set
`enabled: true` on that vhost in `roles/webserver/vars/main.yml`, drop
`mcp_endpoint` from the chromeos vhost and re-run the `webserver` role.

## tools/*
This directory contains various tools and scripts used in the KernelCI project.
### azure_blob_cleanup.py
Script to clean up old blobs in Azure Blob Storage, used for KernelCI artifacts.
### azure_files_cleanup.py
Script to clean up old files in Azure File Storage, used for KernelCI artifacts. As we are not using Azure File Storage anymore, this script is going to be removed in the future.
DEPRECATED: Will be removed in 1 month if no objections.
### buildroot_checksum.sh
Script to calculate checksums for Buildroot images used in KernelCI.
### docker_images_cleanup.py
Script to maintain Docker images in Docker hub, to clean up old images.
### firmware-updater.py
Script to update linux-firmware tarball, stored on production storage, used by KernelCI builders.
### kci-dockerwatch.py
Attempt to monitor and log Docker images in KernelCI project. Not working well, it is IMHO not useful.
DEPRECATED: Will be removed in 1 month if no objections.
### kci-k8swatch.py
Same for kubernetes cluster, not working well, not useful.
DEPRECATED: Will be removed in 1 month if no objections.
### kci-k8s-exporter-rs
Prometheus exporter for the capacity and usage of every Kubernetes cluster in a
kubeconfig (`kci_k8s_cluster_status`, `kci_k8s_cluster_up`). Runs as the
`k8sexporter` service of the monitoring stack on mon.kernelci.org and feeds the
Kubernetes dashboard and alerts. Replaces `kci-k8s-metrics`, whose source was
lost. GKE clusters are authenticated with tokens from `gcloud`. See its README
for deployment.
### legacy_watchdog.py
This is script to monitor legacy services. Not used anymore, as we are not running legacy services.
DEPRECATED: Will be removed in 1 month if no objections.
### managed_identity.sh
Script to manage Azure AD identities for KernelCI VM. So basically you can control Azure K8S cluster without installing credentials, VM by itself is `credential`. Unfortunately only for Azure K8S cluster, not for other cloud providers.
### monitor-containers.py
One more legacy docker monitoring script, not used anymore.
DEPRECATED: Will be removed in 1 month if no objections.
### grafana_export.py
Exports Grafana dashboards from a Grafana SQLite database, read-only, so they
can be kept in git. Dashboards built in the UI live only in `grafana.db`; on the
monitoring host that is inside a Docker volume on a single VM. Writes one file
per dashboard with `-o`, or a single JSON document to stdout.
### uptime_kuma_export.py
Exports Uptime Kuma monitors from its SQLite database without secrets. Fields
are chosen by allowlist rather than denylist: the monitor table has 77 columns
and several carry credentials in names that do not say so, notably
`database_connection_string`, which holds a full `postgres://` URI including the
password. Credential fields that are set are reported by name only, so a restore
knows what still has to be filled in by hand. The notification and user tables,
which hold webhook URLs and password hashes, are never read.
### postgres_team_sync.py
Synchronizes read-only Postgres logins with the dashboard team file
(`kernelci/dashboard:.github/dashboard-team`). Users in the list get a role with
a generated password and read-only access to the public schema; managed roles no
longer listed are dropped. Reserved accounts (`kcidb*`, superusers, `pg_*`, the
connecting role) are never touched. Defaults to a dry run, `--apply` commits.

Connection settings come from the environment, loaded from a `.env` file so it
can share the one the kcidb-ng stack uses:

```sh
./tools/postgres_team_sync.py --env-file /home/azureuser/kcidb-ng/.env
```

It reads `DB_HOST`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`, optionally `DB_PORT`,
`GITHUB_TOKEN` and `TEAM_SYNC_EMAIL_TO`. Real environment variables override the
file. A legacy `.dbauth` file is still honoured when no `DB_*` values are set.
Previously ran only on the production KCIDB host, outside version control.
### ssh_key_sync.py
Rebuilds one local user's `authorized_keys` from the GitHub public keys of every
user in the same dashboard team file, plus a static key list. Fully manages the
file: it backs up the old content and replaces it atomically, and refuses to
write when it produced suspiciously few keys. Defaults to a dry run, `--apply`
writes, `--install` sets up a systemd service and hourly timer. It can also
rotate Postgres role passwords, which is off by default.

Settings come from the environment or a `.env` file: `GITHUB_TOKEN`,
`DISCORD_WEBHOOK_URL`, `POSTGRES_HOST`/`PORT`/`USER`/`DATABASE`/`PASSWORD`,
`POSTGRES_EMAIL_TO` and `SMTP_PASSWORD`. Nothing secret lives in the script.
Previously ran only on the production KCIDB host, outside version control.

## CA trust-store security updates

The host playbooks upgrade `ca-certificates` before configuring services and
verify the installed version against the distribution's eMudhra security fix.
A stale package mirror or an unsupported distribution stops the run. This
currently covers Debian 12/13 and Ubuntu 22.04/24.04/26.04/26.10.

To update hosts without provisioning services or restarting them, use an
existing inventory with the standalone playbook:

```sh
ansible-playbook -i playbooks/dashboard/inventory.yaml playbooks/update-trust-store.yml
```

Alternatively, run a host playbook with `--tags trust-store`. Repeat for each
inventory, including workers and lab hosts under our administration. Review
`--check --diff` output first. The installed-version check still checks the
current package in check mode, so an unpatched host will fail that check.

Host updates do not update container filesystems, Python `certifi`, embedded
Rust roots, or Go binaries. Rebuild and redeploy affected images and binaries
with their patched dependencies, then restart affected clients to reload their
trust stores. Check both the normal and Sectigo-cross-signed chains using the
[incident checker](https://emudhra.we-have-a-problem.com/), and confirm ordinary
HTTPS requests and ACME renewal still work. Do not disable TLS verification if
a dependency becomes unreachable after the update.

Fixed package versions come from the
[Debian security tracker](https://security-tracker.debian.org/tracker/ca-certificates)
and [Ubuntu advisory](https://ubuntu.com/blog/emudhra-ca-compromise-fixes-available).

### Dashboard host connection fingerprints

The dashboard nginx role loads the pinned BSD-2-Clause `nginx-connfp` dynamic
module into the host nginx. Both dashboards share this TLS terminator, so the
host sees the original TCP SYN and TLS ClientHello. The dashboard containers
receive HTTP from nginx and cannot recover those handshakes from headers.

Deploy only this change with:

```sh
cd playbooks/dashboard
ansible-playbook -i inventory.yaml main.yml --tags nginx-fingerprints
```

The role downloads the exact installed Debian nginx development package,
verifies the module archive against its pinned SHA-256, and builds a versioned
module without replacing or upgrading nginx. The source remains the pinned
personal repository by maintainer choice; moving it into the KernelCI
organization is a separate change. If the exact installed `nginx-dev` version
has left the configured mirrors, the play fails before changing live
configuration. Update nginx deliberately or configure a matching Debian
snapshot; do not substitute development headers from another version.

It runs the module's isolated integration tests against `/usr/sbin/nginx`
before loading a new build. A root-owned success marker covers the module
revision, both binary hashes and both test-source hashes. An unchanged build
skips the throwaway nginx on routine deployments. For nginx older
than 1.25.0, the build omits a port-type check on the pre-HTTP/3 listener
structure, whose HTTP listeners are all TCP. For nginx older than 1.25.1,
the test uses the older HTTP/2 listener syntax. The tests cover
IPv4/IPv6 SYN capture, TLS 1.2/1.3, HTTP/2, connection reuse, forged headers,
fragmented ClientHellos, TLS resumption and reloads. A complete `nginx -t`
precedes the graceful reload. After signaling nginx, the role requires a stable
new worker generation within 15 seconds. If the master rejects the reload
despite successful signal delivery, the role restores the previous fingerprint
configuration and verifies its restored worker generation too.

The task explicitly overrides inventory-level `ansible_become`, which takes
precedence over the `become: false` keyword. The test runner still rejects an
effective UID of zero, including root SSH logins. It also rejects missing or duplicated
private temporary-path lines before launching nginx. Run the tag through an
unprivileged SSH account. All five temporary paths stay in the test directory.
The installed filename includes the binary's SHA-256, so a changed build gets
a new load path during a graceful reload.

JSON records go to `/var/log/nginx/fingerprints.log` alongside the unchanged
access log, including requests rejected by the host's abuse rules. The existing
`/etc/logrotate.d/nginx` wildcard rotates the new `.log` file. It contains client
IPs, user agents and full query strings, as the existing access log does. The
maintainer confirmed retaining the existing daily rotation with 14 rotated
files. `tlsfp` uses ntop
TLSFP draft 0.1, `tlsfp_registry` is `1`, and `tcp_syn` uses the module's `syn1:`
format. These are connection observations, not client-supplied headers or
unique identities. HTTP has no TLSFP; SYN capture may be unavailable with SYN
cookies or unsupported kernels.

The role installs `/etc/apt/apt.conf.d/00-nginx-connfp`. Its
`DPkg::Pre-Install-Pkgs` hook reads incoming package versions and removes both
the module load line and the log/variable references before a different
upstream nginx version can run package maintainer scripts. Compatible Debian
security updates that retain the upstream version keep capture enabled. An
APT post-invoke check also disables a mismatched installed version. Disabled
fragments are backed up in `/var/backups/nginx-connfp/`; existing workers keep
serving until the package's normal restart or reload.

**After a version-changing upgrade, re-run the tag to rebuild and restore
fingerprinting.** This applies to unattended-upgrades too. Direct `dpkg -i`
installs bypass APT hooks. Disable fingerprinting first, or run
`/usr/local/libexec/nginx-connfp/connfp-upgrade-guard.py --check` before starting
or reloading an official package replacement. This guard checks the upstream
version, not arbitrary ABI/build options. Always disable fingerprinting before
installing a custom nginx binary, even if its version string is unchanged.

Keep `nginx_connfp_revision` and `nginx_connfp_sha256` together when updating the
module. Set `-e nginx_fingerprints_enabled=false` with the same tag to disable
the module and its log. Removing the module during a graceful reload does not
clear `TCP_SAVE_SYN` on inherited listening sockets. Kernel SYN saving stops
at the next nginx restart; the role does not restart both dashboards merely to
clear that flag.

Versioned module builds remain under
`/usr/local/src/nginx-connfp/`, and configuration backups under
`/var/backups/nginx-connfp/`, for investigation and rollback. Old `.so` files,
build directories, markers and backups are intentionally not pruned
automatically. Disk use grows with updates; prune during maintenance only
after checking which binaries are referenced by configuration or mapped by
live nginx processes.

Check mode does not compile, run connection tests or reload nginx. On a fresh
host it uses a proposed module path so `--check` can report configuration
changes without requiring a binary that has not been built yet.

Run the package-hook and test-isolation regression checks locally, then run
the real worker-reload cases as an unprivileged user on a Linux nginx host:

```sh
cd playbooks/dashboard
python3 tests/test_fingerprint_operations.py
python3 tests/test_fingerprint_operations.py --nginx /usr/sbin/nginx
```

The real reload test occupies an additional listening port. `nginx -t` passes,
but the master cannot bind that port on reload. The checker must fail while
the old workers keep serving, then verify recovery after restoring the config.
Both test nginx instances use only private temporary paths and loopback ports.
