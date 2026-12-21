# Adopt the existing AKS applications and move NGINX to Envoy

[Issue #292](https://github.com/kernelci/kernelci-deploy/issues/292) tracks the
production decision. Run **one window at a time**. End each window with a working
service, verified fallback, recovery deadline and a recorded go/no-go decision.

| Window | Change | Keep available |
| --- | --- | --- |
| API ownership | Take over `Deployment/api` and `Service/api` with the existing pod template | Legacy Pipeline, stores, Ingresses and TLS |
| API rollout | Pin the init containers and introduce readiness separately | Verified ownership revision, current NGINX routing and previous image pins |
| Pipeline ownership (optional) | Transfer 11 Deployments and `Service/lava-callback` in place | All ten workers, callback, external maps, Secrets and NGINX |
| Pipeline rollout | Drain workers and adopt or upgrade the release | Callback, external maps, Secrets and NGINX |
| Config | Change the mounted Pipeline files to a second, identical map | Original map and drained release revision |
| Preview | Install shared infrastructure and test each Gateway | Both NGINX bindings and current TLS |
| Traffic | Move the API first, then the callback in another window | Original public IPs, names, NGINX releases and valid TLS |
| Certificates | Replace one listener's certificate at a time | Previous Secret, issuer and rollback route |
| Automation | Switch to the Helm updater after configuration review | Last good release pair and trigger count |

## Before the first change

* **Freeze deployment writers**, including Core's production workflow, legacy
  update scripts and scheduled reconciliations. Keep a single operator in
  control. Do not run `deploy.sh full`, `apply`, `delete-all` or either updater
  during migration. The wrapper checks the API and callback ownership markers.
  Legacy scripts and direct Kubernetes writes can still bypass that check.
* Record the cluster identity, versions, image digests, releases, UIDs,
  replica counts, storage bindings, routes, TLS expiry and renewal deadlines.
  Keep database, AKS and application version changes separate. Identify
  users of any additional resources, including the old Postgres Service.
* Back up encrypted originals off-cluster. Include manifests and owners,
  Helm histories, values and chart archives, config and credentials, signing
  and TLS keys, issuers, public IP and DNS state, MongoDB and its actual
  volume, Redis or its reconstruction procedure, queues and outstanding lab
  job IDs. An online disk snapshot alone does not demonstrate recovery.
  Have a second operator restore privately, check indexes, counts and known
  API reads, then reconcile writes and jobs. `restore-mongo` is a placeholder.
* Rehearse with isolated data, credentials, names and a private ACME server.
  Time failure recovery including AKS public IP reattachment in both directions.
  Agree on acceptable downtime, data loss, a rollback owner and a deadline
  that leaves the worst measured recovery time plus margin. Refresh backups
  and capture the last good revision pair before each change.
* Stop on drift, lost or duplicate work, failed authentication, unexpected
  ownership, TLS errors or a failed canary. Suspected data damage requires a
  write freeze, preservation of current state and reconciliation against a
  separate restore. Application rollback leaves the database in place.

Use Bash from `kubernetes/helm`, Python 3 with PyYAML, a matching kubectl,
Mike Farah yq v4 and [Helm 3 with `--take-ownership`](https://helm.sh/docs/v3/helm/helm_install/).
Use a private directory outside the repository. Keep all output and backup
materials out of CI logs and Git. Examples assume the current namespace and
release names. Check the server and Azure subscription independently.

```bash
umask 077
context=kernelci-api-1
private=$(mktemp -d)
kci_kubectl() { kubectl --context "$context" "$@"; }
kci_helm() { helm --kube-context "$context" "$@"; }
kci_kubectl get nodes
kci_helm list --all --all-namespaces
```

## Plan each application while healthy

Set `role=api` first. Repeat with `role=pipeline` in its own window **before**
draining. The planner reads Deployments, Pods, Services, Ingresses and
EndpointSlices, checks the legacy layout and resolves the running image pins.
It refuses unknown deployments, conflicting owners and unexpected runtime
settings. Confirm the digests can still be pulled by the nodes. Check the
live config and Secret keys separately, including scheduler credentials,
the API signing keys and the KCIDB endpoint. Stage any missing keys additively.

```bash
role=api
release=kernelci-$role
values="$private/$role.yaml"
options=()
if [[ "$role" == api ]]; then options+=(--ownership-only); fi
python3 plan_adoption.py "$role" "${options[@]}" --context "$context" --output "$values"
helm lint "charts/$role" -n "$release" -f "$values"
helm template "$release" "charts/$role" -n "$release" -f "$values" > "$private/$role-render.yaml"
kci_helm install "$release" "charts/$role" -n "$release" -f "$values" \
  --take-ownership --dry-run=server --hide-secret > "$private/$role-plan.txt"
```

Review the diff and confirm the release name is unused, including failed
history. A Helm dry run cannot prove admission or controller reconciliation.
Use the **generated file alone**. The profiles in `environments/kernelci-org/prod/migration`
are planner inputs. The regular environment values include other image,
storage and ACME choices. Expect exactly 2 API objects or 12 Pipeline objects.
The default Pipeline plan runs only the callback. The Service still selects the
legacy pods on 80 → 8000. Verify NGINX's existing port 8000 reference in the
rehearsal, both EndpointSlices and actual HTTP traffic. Envoy uses Service
port 80. Check trusted HTTPS from the Pipeline wait container and each new
readiness probe before using it.

### Start with API ownership only

The API option above preserves the single legacy pod, including its unnamed
port, environment order, restart annotation and mutable `busybox` init images.
The file also records the observed init digest for the next window. No readiness
probe or checksum is added to this first pod template. A rescheduled pod can
still pull a changed tag. Check the tag against the saved digest and the
availability of the exact images before proceeding. The default API planner
without this flag includes a rollout. Stop if the legacy shape differs.

Before installing, compare the server-admitted spec with the saved live spec
for both objects, including allocated Service fields. Only the expected
top-level labels and annotations may change. Record ReplicaSet, pod and
container IDs, restart counts, Service IPs and ready endpoints. Probe both
the backend and NGINX continuously. After installation, match all recorded
identities, both specs and the existing event stream. A successful Helm wait
alone is insufficient. Keep all the window, backup and canary checks above.

### Optional Pipeline ownership without draining

After the API rollout passes, use this path in a separate approved Pipeline
window if the workers must keep running. A scheduler can have pending work
in memory even when Redis acknowledgements are current. Keep all deployment
writers frozen and leave the callback, all ten workers, external config and
NGINX running.

First generate and retain the regular `role=pipeline` plan above for the
later rollout. The planner requires unowned objects, so save both plans
before the first install. Select the ownership plan for this window only.

```bash
role=pipeline
release=kernelci-pipeline
values="$private/pipeline-ownership.yaml"
python3 plan_adoption.py pipeline --ownership-only --context "$context" --output "$values"
helm lint charts/pipeline -n "$release" -f "$values"
helm template "$release" charts/pipeline -n "$release" -f "$values" > "$private/pipeline-ownership-render.yaml"
kci_helm install "$release" charts/pipeline -n "$release" -f "$values" \
  --take-ownership --dry-run=server --hide-secret > "$private/pipeline-ownership-plan.txt"
```

Expect one replica per Deployment and the existing unnamed Service port.
The plan preserves the legacy init tags and curl loop with TLS verification
disabled. It records observed digests for the later rollout. A reschedule
can still fetch a different image. Verify the tags and digests as for API.
Do not change config while pod checksums are disabled.

Repeat the API ownership checks for all 12 objects. Compare a metadata-only
server dry run with one including the proposed spec and inherited Service
allocation. Both specs must exactly match live. Deployment annotations may
increase `generation`. Verify the controller observes it with the same
ReplicaSet, pod and container IDs and restart counts. Recheck callback
traffic, worker progress, outstanding jobs and subscriber acknowledgements.
Stop after verifying ownership. Skip the drain and worker restart steps
until the separately approved rollout.

### First install and recovery

For the **regular Pipeline plan only**, pause `trigger` first. Allow
outstanding jobs to finish, keep the callback and result processing alive,
record job IDs and verify queues. Then stop `monitor`, `closing`, `holdoff`,
`timeout`, `pipeline-kcidb`, `tarball`, `scheduler-shell`, `scheduler-k8s`
and `scheduler-lava`. Verify all ten worker pods have exited. Leave
`lava-callback` running. Check that the approved plan still matches live
state apart from the intentional drain.

```bash
kci_helm install "$release" "charts/$role" -n "$release" -f "$values" \
  --take-ownership --wait --timeout 10m
```

**Never uninstall an adopted release or use automatic deletion on failure.**
The first install has no earlier Helm revision. On failure freeze Helm and
compare each affected UID with its backup. Preserve Helm history for review.
A retry with existing history needs a reviewed upgrade from the saved plan.
Never use `--take-ownership` on unrelated resources.

* **API or Pipeline ownership only.** Leave the workers and callback running.
  If all specs are unchanged, reverse only the top-level metadata added to
  each affected object. Skip untouched objects after a partial failure.
  Check all original labels and annotations and all expected additions first.
  Preserve identical pre-existing keys. Guard each removal with JSON Patch
  tests of the saved UID and current `resourceVersion`. Preview with server
  dry-run, re-read before acting and verify the result. Stop for separate
  review if a spec changed or an object has unexpected partial markers.
* **Regular Pipeline install.** Keep workers drained. Restore only the changed
  Deployments and backend Service in place with the saved specs, labels and
  annotations, current `resourceVersion` and original Service IP allocation.
  Restore the prior ownership exactly. Keep workers at zero until the API
  and callback pass. Restart individually and reconcile job IDs before resuming the trigger.

For later changes use the same chart commit, preserve values and retain
enough history for every worker step. Before any rollback inspect the
selected revision for traffic, TLS, image, config and replica changes.

```bash
kci_upgrade() {
  local component="$1"
  shift
  kci_helm upgrade "kernelci-$component" "charts/$component" -n "kernelci-$component" \
    --reuse-values --history-max 60 --wait --timeout 10m "$@"
}
```

Verify UIDs, Service IPs, ready endpoints, authenticated reads and writes,
`/latest/`, `/viewer`, an event stream and an entire scheduling cycle with
legacy Pipeline before adopting Pipeline.

### Roll the API in a separate window

Keep legacy Pipeline and NGINX. Verify Redis is at least as far ahead as every
saved subscriber acknowledgement and the highest event ID on every channel.
If the sequence regressed, stop and reconcile with the consumer owners.
A new API process loses its in-memory handles. Verify reconnect using stable
subscriber IDs, unacknowledged event replay and a complete canary before and
after a rollback. Bound any catch-up backlog and check actual receipts.

Refresh backups and record the current healthy ownership revision, including
any earlier rollback. Rehearse both directions with the pinned images. Use
the reviewed chart throughout this window. Keep the same API binary, signing
keys, database, Redis, Ingress and Service IP. An existing pod cannot acquire
a pre-stop hook in place. NGINX can still dial it after Kubernetes starts
termination, even if the new pod has passed readiness.

#### Stage the replacement behind the existing Service

Use a temporary `Deployment/api-standby` with a distinct selector. Confirm
there are no matching workloads, pods or other Services and no competing
writers. Check capacity for the standby **and** primary rollout surge, permission
to create and later delete only the standby, and admission of the lifecycle
sleep action. The standby uses the existing API references and observed image
digests. It must stay ready for ten seconds before it counts as available.
The ten-second pre-stop delay uses part of the termination grace period.

Run **one row per upgrade** in order. Keep the private plan and the actual
Helm revision number for each successful step. Use the arguments in that row
with `kci_upgrade`, which preserves earlier settings. Always preview again
from the current state. The first row starts from `ownershipOnly.enabled=true`.

| Step | Arguments | Expected change |
| --- | --- | --- |
| A | `--set-string migrationStandby=warm` | Add only the standby. The legacy primary still serves. |
| B | `--set-string migrationStandby=serving` | Change only the Service selector to `app=api-standby`. |
| C | `--set ownershipOnly.enabled=false,useRolloutDelays=true --set-string readinessPath=/latest/` | Replace the off-traffic primary, pin its init images, add readiness and shutdown delay, and name the HTTP ports. The standby still serves. |
| D | `--set-string migrationStandby=warm` | Change only the selector back to `app=api`. Keep the standby running. |
| E | `--set-string migrationStandby=disabled` | Remove only the drained standby. Keep the protected primary. |

For example, preview step A from the healthy ownership release.

```bash
step=A
args=(--set-string migrationStandby=warm)
kci_upgrade api "${args[@]}" --dry-run=server --hide-secret > "$private/api-$step-plan.txt"
```

Check the exact diff and server admission before applying the reviewed row.
The chart checks the live route and selected Deployment during staged upgrades.
Offline rendering cannot check live readiness, traffic or in-flight work.

```bash
kci_upgrade api "${args[@]}"
kci_helm history kernelci-api -n kernelci-api
kci_kubectl -n kernelci-api get deployment,pods -l 'app in (api,api-standby)' -o wide
kci_kubectl -n kernelci-api get endpointslices -l kubernetes.io/service-name=api -o wide
```

* After A and C, check rollout status and the init digests. Probe the target
  directly from inside the cluster, including `/latest/`, authentication and
  a known record. Verify one ready pod with the intended image and no restarts.
* At both switches keep **both** pods available. Watch both public names,
  the internal Service, viewer, callback, authentication, writes and ingress
  errors continuously. Match the ready EndpointSlice address and NGINX
  upstream to the intended pod. Wait for old requests, including long polls,
  to finish. Check subscriber reconnection, replay, event continuity and job
  receipts before replacing or removing the old backend. A fixed sleep or a
  successful Helm wait cannot establish drainage.
* Before E, complete a scheduling cycle and verify both routing and the warm
  fallback. Closing the fallback ends the immediate switch-back option.
  After E, verify only the original Deployment and Service remain in this
  release. Confirm the public IPs, Service allocation, workload identities
  and unrelated resources. Keep Pipeline and Gateway work in later windows.

#### Reverse one verified step at a time

Stop on the first regression. Inspect live objects and stored manifests
before each rollback, including after a partial upgrade. Helm rollback uses a
saved manifest and bypasses template checks. Verify the destination directly
before routing to it. Use the recorded revision numbers, including any retries.

* If A fails, preserve the original route. Remove only a verified, unselected
  standby by returning to the ownership revision.
* If B fails, roll back to A. If D fails, roll back to C. Each changes only
  the selector and keeps both pods alive.
* To reverse C, first confirm that the standby serves all traffic and the
  primary has drained. Roll back to B and verify the original primary directly.
  It lacks readiness. After it serves requests reliably, roll back to A.
* After E, recreate and verify the warm standby first by restoring D, then
  follow the same reverse sequence if required. Never jump from a serving
  standby to a revision that deletes it. Verify drainage, replay, writes and
  job IDs after every switch. Do not replay a failed submission without first
  checking for an existing receipt.

```bash
kci_helm rollback kernelci-api "$verified_previous_revision" -n kernelci-api --wait --history-max 60
```

### Leave Pipeline ownership mode in a later window

Skip this section for a regular first install. Refresh backups and verify the
saved `pipeline.yaml`, chart, live specs, image pins and external references
again. Stop on drift. Preview each upgrade with `--dry-run=server --hide-secret`
and inspect the diff before applying it.

1. Pause only the trigger with `kci_upgrade pipeline --set components.trigger.replicas=0`.
   Wait for outstanding jobs, in-memory scheduler queues and result delivery
   to drain. Reconcile job IDs and subscriber positions.
2. With the trigger still paused, stop the remaining nine workers through
   `kci_upgrade pipeline` using their individual replica settings. Only
   replica counts should change. Verify all ten worker pods have exited.
   Record this **drained ownership revision** for rollback.
3. Use the saved regular plan to leave ownership mode. Do not flip
   `ownershipOnly.enabled` with the running replica counts. Verify zero
   workers, the pinned init images, trusted API wait and callback readiness.

```bash
pipeline_rollout=(kernelci-pipeline charts/pipeline -n kernelci-pipeline
  --reset-values -f "$private/pipeline.yaml" --history-max 60 --wait --timeout 10m)
kci_helm upgrade "${pipeline_rollout[@]}" --dry-run=server --hide-secret > "$private/pipeline-rollout-plan.txt"
```

This rollout replaces the callback pod. After approval, run
`kci_helm upgrade "${pipeline_rollout[@]}"`. Check the Service allocation,
callback via NGINX and receipt of actual results before starting workers.
On failure keep workers drained and roll back to the recorded drained
ownership revision. Rolling back to the initial running revision would
start all workers, including the trigger. Recheck callback delivery and
reconcile outstanding jobs before resuming.

### Resume workers after the drained Pipeline rollout

Verify callback health and the original `/config` mount. Start one worker at
a time with a separate upgrade such as
`kci_upgrade pipeline --set components.monitor.replicas=1`. Check each
subscriber, pod and queue before proceeding. Trace one controlled checkout,
build, lab result and KCIDB submission. Confirm one result per job, then
restore the trigger last.

### Optional transfer of Pipeline files

Keep the existing map until an exact, reviewed, **non-secret** source
checkout is available. This step reads only `pipeline-configmap` from
Kubernetes and compares file contents including line endings. Helm stores
the selected files in release history. Keep credentials in Secrets.

```bash
python3 plan_adoption.py config --context "$context" \
  --config-dir "$pipeline_checkout/config" --output "$private/config.yaml"
```

Review all keys, including runtime templates, public defaults and logging.
Confirm `kernelci-pipeline-config-helm` is unused. Drain again through Helm
using `kci_upgrade pipeline --set components.trigger.replicas=0` and then the
other worker replica overrides. Wait for old pods to exit and save the
**drained** revision. Only then run `kci_upgrade pipeline -f "$private/config.yaml"`.
All eleven consumer templates change. Verify the mounted files, callback
and worker canary. For rollback, drain again and use `helm rollback` with
the saved drained revision, namespace, explicit context, `--history-max 60`
and `--wait`. Check the original map and resume individually as above.

## Preview Envoy alongside NGINX

Confirm the [support matrix](https://gateway.envoyproxy.io/news/releases/matrix/)
for the actual Kubernetes version and check CRD ownership. The rehearsed combination
is Kubernetes 1.36.6, Envoy Gateway v1.9.5 and cert-manager v1.21.4. For a
fresh Envoy installation with no existing Gateway API CRDs, use the direct
[controller and GatewayClass commands](README.md#envoy-gateway). For
provider-managed CRDs use the [upstream installation procedure](https://gateway.envoyproxy.io/v1.9/install/install-helm/).
Wait for `GatewayClass/kernelci-envoy` to be Accepted. Review controller,
RBAC and CRD changes separately. Never remove shared CRDs for app rollback.

Keep the single existing `cert-manager` release in `default`. Confirm the
version, archive its overrides, check for active Challenges and inspect
the Helm diff first. Once Gateway API CRDs are established, enable
[Gateway HTTP-01](https://cert-manager.io/docs/configuration/acme/http01/)
at the same version. Keep the existing NGINX compatibility settings.
Changing only the controller ConfigMap may leave the old process running.
The pod annotation below initiates a rollout on first use.

```bash
helm repo add jetstack https://charts.jetstack.io
helm repo update jetstack
kci_helm upgrade cert-manager jetstack/cert-manager -n default \
  --version v1.21.4 --reuse-values --set config.gatewayAPI.enabled=true \
  --set-string 'podAnnotations.kernelci\.org/gateway-api-enabled=true' --wait --timeout 10m
kci_kubectl -n default rollout status deployment/cert-manager
cmctl --context "$context" check api --wait=2m
```

Verify a new controller pod started **after** the CRDs were installed and
check the loaded configuration. Restart the controller if needed. Prove
NGINX HTTP-01 still works in rehearsal. If activation fails, restore the
prior controller settings, verify the rollout and defer Gateway issuance.

Run `kci_upgrade api --set gateway.enabled=true`, validate, then run
`kci_upgrade pipeline --set gateway.enabled=true`. Both Services start as
ClusterIP. Verify two ready proxies per Gateway, current Accepted and
Programmed conditions, resolved HTTPS Secret and backend references,
Accepted traffic policies and HTTPRoutes. Check observed generations
and the generated Services in `envoy-gateway-system`. Helm completion alone
does not validate these resources.

Check the node names of both ready proxies for each Gateway. Two replicas on
one node share the same failure domain. On AKS 1.36 with Envoy Gateway v1.9,
verify at least two eligible Linux nodes have capacity for each proxy pair.
While both Services are still ClusterIP, use
`kci_upgrade api --set gateway.spreadAcrossNodes=true`. Wait for the generated
proxy Deployment to finish rolling, confirm two ready endpoints on distinct
nodes and retest both listeners. Repeat for Pipeline. The setting is opt-in
and affects only Gateways with more than one replica. It counts pods of each
revision separately. With a single eligible node the second replica can remain
Pending. If placement fails, set `gateway.spreadAcrossNodes=false` on the
affected release and verify the original readiness before continuing.

For an approved external preview, reserve **two separate temporary**
Standard static IPs. Supply a private file per endpoint with a verified
resource group and IP resource name. Omit the production DNS label.

```yaml
gateway:
  serviceType: LoadBalancer
  serviceAnnotations:
    service.beta.kubernetes.io/azure-load-balancer-resource-group: "<verified IP resource group>"
    service.beta.kubernetes.io/azure-pip-name: "<reserved preview IP name>"
```

Apply one override at a time with `kci_upgrade "$role" -f "$preview_file"`.
Keep NGINX serving the original names, Ingress-owned Certificates,
`all-issuer` and `api-tls` / `pipeline-tls`. Test with
`curl --resolve "$host:443:$preview_ip" "https://$host/$path"` for each
real hostname. Verify trusted SNI, serial, redirects, forwarded headers,
both API names, viewer, authenticated requests, a long idle subscription,
32 MiB API and 128 MiB callback upload limits, proxy memory under load,
callback delivery, logs and metrics. Use isolated fixtures for write tests.
On failure return the preview to ClusterIP and leave NGINX serving.

## One public IP per window

Prove the [AKS static IP](https://learn.microsoft.com/en-us/azure/aks/static-ip)
move with disposable IPs first. Check Azure role assignments, SKU, resource
group, address, service ownership tags, frontend, rules, health probes,
DNS label and TTL. Verify the IP is operator-owned and survives detachment.
Record its resource ID privately. Confirm no other consumer uses the frontend.
Plan a traffic interruption. Keep a valid fallback certificate throughout.

1. Move **API only**. Use `role=api`, `nginx=ingress-nginx` in `kernelci-api`.
   For the later callback window use `role=pipeline`, `nginx=ingress-nginx2`
   in `kernelci-pipeline`. Set `nginx_chart` to the verified archive matching
   the installed release (rehearsed with 4.12.2). Save its prior revision.
2. Return Envoy to ClusterIP with
   `kci_upgrade "$role" --set gateway.serviceType=ClusterIP`. Verify preview
   detachment. Prepare a new private override with the **original** IP
   name and group, plus `service.beta.kubernetes.io/azure-dns-label-name`
   set to the original label. [An empty label can delete it](https://cloud-provider-azure.sigs.k8s.io/topics/loadbalancer/).
   Review the rendered diff. Never let both Services claim the same IP.
3. After approval, detach just the NGINX Service. Preserve the controller,
   Ingress, certificates and previous settings. Check for any additional
   LB-only fields before using the example.

   ```bash
   kci_helm upgrade "$nginx" "$nginx_chart" -n "kernelci-$role" --reuse-values \
     --set controller.service.type=ClusterIP \
     --set-string controller.service.loadBalancerIP= \
     --set-string controller.service.externalTrafficPolicy= \
     --set controller.service.healthCheckNodePort=0 --wait --timeout 10m
   ```

4. Wait for Azure to confirm the original IP still exists, has the expected
   address and DNS label, and has no frontend binding. Only then run
   `kci_upgrade "$role" -f "$original_ip_file"`. Check the new Service
   has exactly that address, healthy probes, ready proxies and programmed
   routes. Test externally with normal DNS. Complete a full job with API
   on Envoy and callback on NGINX before considering the callback window.
   For callback verify all outstanding lab IDs and one result per job.
5. **Reverse one endpoint** by returning its Envoy Service to ClusterIP,
   waiting for Azure detachment and restoring the saved NGINX release
   revision with `kci_helm rollback "$nginx" "$nginx_revision" -n "kernelci-$role" --wait`.
   Verify address, DNS, HTTPS, renewal path and delivery before resuming.
   Do not roll back the other application or delete either public IP.

## Switch renewal and served certificates independently

Only proceed with enough certificate lifetime for the entire fallback window.
The legacy HTTP-01 solver needs traffic back on NGINX to renew. After each
public handoff make port 80 reachable for **every** SAN on that Gateway.
Test issuance against an isolated CA on rehearsal names first. Review the
ACME directory, account email and new account key reference. Do not serve
a staging certificate. Check that the new issuer and certificate names
are unused. API owns the new shared issuer, so retain it while either
Certificate depends on it.

```bash
kci_upgrade api --set issuer.enabled=true,gateway.certificate.create=true \
  --set-string "issuer.server=$approved_acme_directory" \
  --set-string "issuer.email=$approved_acme_email"
kci_kubectl wait --for=condition=Ready clusterissuer/kernelci-envoy-issuer --timeout=3m
kci_kubectl -n kernelci-api wait --for=condition=Ready certificate/api-envoy-tls --timeout=10m
```

Verify the new SANs, chain, expiry and serial while the original leaf is
still served. Run `kci_upgrade api --set-string gateway.tlsSecretName=api-envoy-tls`.
Verify the served serial on both names. After the callback has independently
moved, use `kci_upgrade pipeline --set gateway.certificate.create=true`, wait
for `pipeline-envoy-tls` in `kernelci-pipeline` and check it before switching
`gateway.tlsSecretName=pipeline-envoy-tls`. Confirm HTTP-01 solver cleanup,
renewal and listener reload. To reverse, point only that listener at its
previous valid Secret. Return traffic to NGINX if needed for legacy renewal.

## Hand over the updater last

Keep Core's **Production deploy** workflow disabled. Merge the deployment
tooling first, then the Core workflow that calls `deploy.sh check-update`
and `deploy.sh update`. No running or queued legacy writer may remain.

Review the installed values, including external stores, Secret references,
pins, monitor, managed files, issuer, TLS and IP settings. Use the approved
Pipeline revision and [ordered include list](README.md#selecting-pipeline-configuration-files)
to reproduce the managed ConfigMap, including templates, logging and public
TOML defaults. Finish any transfer from `pipelineConfig.existingConfigMap`
before using the updater. Leave external environment and API maps in place.
The environment files are bootstrap inputs. Never use `full` or `apply`
to finish a migration.

After sign-off, preview and apply `kci_upgrade api --set migrationMode=false`
and then `kci_upgrade pipeline --set migrationMode=false` as separate changes.
Verify that each removes only its migration annotation. Check both releases
with `bash deploy.sh check-update` from this directory. Record the deployed
revision pair, image digests, configuration revision and desired trigger
count. Enable only the Helm-based Core workflow and supervise the first
manual dispatch. Verify authenticated API reads, scheduling, a real callback
and KCIDB delivery through a complete canary.

If a check fails, stop new dispatches. Inspect `helm history` in both
namespaces, the actual pods and `updateTriggerReplicas`. The first Pipeline
upgrade records the paused revision with the old images, old files and
`Recreate` for single-instance workers. If the worker update fails, roll
back to that recorded paused revision and verify the callback. Restore
the known-good API revision if affected. Avoid rolling straight back to
an earlier revision that starts the trigger or overlaps consumers. Verify
the restored configuration, endpoints and job processing before restoring
the recorded trigger count and clearing `updateTriggerReplicas`. A failed
or pending revision blocks the updater. Keep the legacy writer disabled
while Helm owns the applications.

Retire fallback resources individually only after sign-off, proven rebuild
and renewal, at least one scheduling cycle, the proposed 48-hour observation
period, cache expiry and completion of every pending callback. Check owner
references before deleting an Ingress. Never delete application namespaces
or shared storage as part of the handoff.
