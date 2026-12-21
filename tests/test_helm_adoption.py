"""Exercise the read-only adoption planner with synthetic Kubernetes objects."""

from copy import deepcopy
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml


HELM = Path(__file__).resolve().parents[1] / "kubernetes/helm"
SPEC = importlib.util.spec_from_file_location("plan_adoption", HELM / "plan_adoption.py")
planner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(planner)
DIGEST = "sha256:" + "a" * 64
WORKERS = {"trigger", "timeout", "closing", "holdoff", "monitor", "pipeline-kcidb",
           "scheduler-k8s", "scheduler-lava", "scheduler-shell", "tarball"}


def legacy(role):
    # Start from the unpinned profile, then model the expected state of the
    # legacy Deployments, including their unpinned init images.
    values = yaml.safe_load((planner.PROFILES / f"{role}.yaml").read_text())
    docs = planner.render(role, values)
    ns = "kernelci-" + role
    backend = planner.BACKEND[role]

    def metadata(name):
        return {"namespace": ns, "name": name}

    objects = []
    for doc in docs:
        name = doc["metadata"]["name"]
        doc["metadata"] = metadata(name)
        objects.append(doc)
        if doc["kind"] == "Service":
            doc["spec"]["type"] = "ClusterIP"
            doc["spec"]["ports"][0].pop("name")
            continue
        doc["metadata"]["generation"] = 7
        doc["spec"]["replicas"] = 1
        doc["status"] = dict(observedGeneration=7, replicas=1, availableReplicas=1,
                             readyReplicas=1, updatedReplicas=1)
        pod = doc["spec"]["template"]["spec"]
        status = {"phase": "Running"}
        for group, statuses in (("containers", "containerStatuses"),
                                ("initContainers", "initContainerStatuses")):
            status[statuses] = []
            for c in pod[group]:
                c.pop("readinessProbe", None)
                if group == "containers":
                    c["image"] += "@" + DIGEST
                if c["name"] == "wait-for-api":
                    c["command"] = ["sh", "-c", "until curl --fail --silent --insecure "
                                    "https://kernelci-api.westus3.cloudapp.azure.com/; do sleep 5; done"]
                status[statuses].append({"name": c["name"], "ready": True,
                                         "imageID": "example/image@" + DIGEST})
        objects.append({"kind": "Pod", "metadata": dict(metadata(name), labels={"app": name}),
                        "status": status})
    for name in ({"mongo", "redis"} if role == "api" else set()) | {planner.NGINX[role]}:
        objects.append({"kind": "Deployment", "metadata": metadata(name)})
    gateway = yaml.safe_load((HELM / "charts" / role / "values.yaml").read_text())["gateway"]
    service = {"name": backend, "port": {"number": 8000}}
    objects.append({
        "kind": "Ingress", "metadata": metadata(role + "-ingress"),
        "spec": {"ingressClassName": "ingressclass-" + role,
                 "tls": [{"hosts": gateway["hostnames"], "secretName": role + "-tls"}],
                 "rules": [{"host": host, "http": {"paths": [{"backend": {"service": service}}]}}
                           for host in gateway["hostnames"]]},
    })
    objects.append({"kind": "EndpointSlice",
                    "metadata": dict(metadata("backend"), labels={"kubernetes.io/service-name": backend}),
                    "ports": [{"port": 8000}], "endpoints": [{"conditions": {"ready": True}}]})
    return objects


def exact_legacy_pipeline():
    objects = legacy("pipeline")
    for obj in objects:
        if obj["kind"] != "Deployment" or "spec" not in obj:
            continue
        template = obj["spec"]["template"]
        template["metadata"].pop("annotations")
        pod = template["spec"]
        main, = pod["containers"]
        main.pop("ports", None)
        if obj["metadata"]["name"] == "tarball":
            for items in (pod["volumes"], main["volumeMounts"]):
                items[1], items[2] = items[2], items[1]
        for init in pod["initContainers"]:
            if init["name"] == "wait-for-api":
                init["command"] = [
                    "sh", "-c", "until curl --fail --silent --insecure "
                    "https://kernelci-api.westus3.cloudapp.azure.com/; do\n"
                    '  echo "Waiting for API endpoint..."; sleep 5;\ndone\n',
                ]
    return objects


@unittest.skipUnless(shutil.which("helm"), "Helm required")
@patch.dict(os.environ, {"KUBECONFIG": os.devnull})
class AdoptionTests(unittest.TestCase):
    def planned(self, role):
        values = planner.plan(role, legacy(role))
        objects = planner.render(role, values)
        deployments = {o["metadata"]["name"]: o["spec"] for o in objects
                       if o["kind"] == "Deployment"}
        self.assertEqual(len(objects), len(deployments) + 1)
        for spec in deployments.values():
            pod = spec["template"]["spec"]
            for c in pod["containers"] + pod["initContainers"]:
                self.assertTrue(c["image"].endswith("@" + DIGEST))
        return deployments

    def test_api_preserves_the_existing_stores_and_environment(self):
        deployments = self.planned("api")
        self.assertEqual(set(deployments), {"api"})
        pod = deployments["api"]["template"]["spec"]
        api, = pod["containers"]
        self.assertEqual(api["readinessProbe"]["httpGet"]["path"], "/latest/")
        self.assertEqual([c["name"] for c in pod["initContainers"]],
                         ["wait-for-mongo", "wait-for-redis"])
        self.assertEqual(planner.named(api["env"])["MONGO_SERVICE"]["valueFrom"],
                         {"configMapKeyRef": {"name": "kernelci-api-config", "key": "mongo_service"}})

    def exact_legacy_api(self, restarted_at="2026-01-01T00:00:00+00:00"):
        objects = legacy("api")
        dep, = [o for o in objects if o["kind"] == "Deployment" and o["metadata"]["name"] == "api"]
        template = dep["spec"]["template"]
        if restarted_at:
            template["metadata"]["annotations"] = {"kubectl.kubernetes.io/restartedAt": restarted_at}
        else:
            template["metadata"].pop("annotations")
        api, = template["spec"]["containers"]
        api["ports"][0].pop("name")
        order = ["SECRET_KEY", "UNIFIED_SECRET", "EMAIL_SENDER", "EMAIL_PASSWORD",
                 "SMTP_HOST", "SMTP_PORT", "MONGO_SERVICE", "REDIS_HOST"]
        api["env"].sort(key=lambda v: order.index(v["name"]))
        return objects, dep

    def test_ownership_only_preserves_legacy_specs_and_keeps_observed_wait_digest(self):
        for stamp in ("", "2026-01-01T00:00:00Z", "2026-01-01T02:00:00+02:00"):
            with self.subTest(stamp=stamp):
                objects, dep = self.exact_legacy_api(stamp)
                before = deepcopy(objects)
                values = planner.plan("api", objects, ownership_only=True)
                self.assertEqual(before, objects)
                self.assertEqual(values["waitImage"], "busybox@" + DIGEST)
                self.assertEqual(values["ownershipOnly"], {"enabled": True, "restartedAt": stamp})
                docs = planner.render("api", values)
                self.assertEqual(len(docs), 2)
                for doc in docs:
                    original = next(o for o in objects if o["kind"] == doc["kind"]
                                    and o["metadata"]["name"] == "api")
                    self.assertEqual(planner.api_spec(doc["kind"], original["spec"]),
                                     planner.api_spec(doc["kind"], doc["spec"]))
                # The next step is a deliberate rollout with the saved digest and readiness probe.
                values.update(ownershipOnly={"enabled": False}, readinessPath="/latest/")
                rollout, = [o for o in planner.render("api", values) if o["kind"] == "Deployment"]
                pod = rollout["spec"]["template"]["spec"]
                self.assertEqual(pod["containers"][0]["readinessProbe"]["httpGet"]["path"], "/latest/")
                self.assertTrue(all(c["image"] == values["waitImage"] for c in pod["initContainers"]))

    def test_ownership_only_refuses_drift_without_exporting_live_fields(self):
        objects, deployment = self.exact_legacy_api()
        for case in ("annotation", "restart", "order", "wait", "port", "extra", "probe",
                     "resources", "strategy", "service", "pull", "label", "lifecycle"):
            with self.subTest(case=case):
                items, dep = deepcopy((objects, deployment))
                template = dep["spec"]["template"]
                container = template["spec"]["containers"][0]
                if case == "annotation":
                    template["metadata"]["annotations"]["unknown"] = "must-not-leak"
                elif case == "restart":
                    template["metadata"]["annotations"]["kubectl.kubernetes.io/restartedAt"] = "must-not-leak"
                elif case == "order":
                    container["env"].reverse()
                elif case == "wait":
                    template["spec"]["initContainers"][0]["image"] = "busybox@" + DIGEST
                elif case == "port":
                    container["ports"][0]["name"] = "http"
                elif case == "extra":
                    container["env"].append({"name": "CUSTOM", "value": "must-not-leak"})
                elif case == "probe":
                    container["readinessProbe"] = {"tcpSocket": {"port": 8000}}
                elif case == "resources":
                    container["resources"]["requests"]["cpu"] = "1"
                elif case == "strategy":
                    dep["spec"]["minReadySeconds"] = 30
                elif case == "service":
                    next(o for o in items if o["kind"] == "Service")["spec"]["ports"][0]["name"] = "http"
                elif case == "pull":
                    template["spec"]["initContainers"][0]["imagePullPolicy"] = "Never"
                elif case == "label":
                    template["metadata"]["labels"]["extra"] = "must-not-leak"
                elif case == "lifecycle":
                    container["lifecycle"] = {"preStop": {"exec": {"command": ["must-not-leak"]}}}
                with self.assertRaises(ValueError) as err:
                    planner.plan("api", items, ownership_only=True)
                self.assertNotIn("must-not-leak", str(err.exception))

    def test_ownership_only_keeps_existing_metadata(self):
        objects, dep = self.exact_legacy_api()
        service, = [obj for obj in objects if obj["kind"] == "Service"]
        dep["metadata"]["labels"] = {"app": "api", "team": "example"}
        planner.plan("api", objects, ownership_only=True)
        for obj, field, key in ((dep, "annotations", "kernelci.org/helm-migration"),
                                (service, "labels", "app.kubernetes.io/part-of")):
            with self.subTest(key=key):
                obj["metadata"][field] = {key: "must-not-leak"}
                with self.assertRaises(ValueError) as err:
                    planner.plan("api", objects, ownership_only=True)
                self.assertNotIn("must-not-leak", str(err.exception))
                del obj["metadata"][field]

    def test_api_ownership_rejects_unsafe_flags_and_config_planning(self):
        with self.assertRaises(ValueError):
            planner.plan("config", [], ownership_only=True)
        original = planner.plan("api", self.exact_legacy_api()[0], ownership_only=True)
        for override in ({"ownershipOnly": {"enabled": "false"}},
                         {"migrationMode": False}, {"migrationMode": "false"},
                         {"replicaCount": 2}, {"replicaCount": 1.2}, {"mongo": {"enabled": True}},
                         {"redis": {"enabled": True}}, {"gateway": {"enabled": True}},
                         {"issuer": {"enabled": True}}, {"readinessPath": "/latest/"},
                         {"waitImage": "busybox"}, {"image": {"tag": "api"}},
                         {"config": {"existingConfigMap": "", "mongoService": "mongodb://test"}}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                planner.render("api", {**original, **override})

    def test_api_standby_switches_only_the_service_selector(self):
        owner = planner.plan("api", self.exact_legacy_api()[0], ownership_only=True)
        rolled = {**owner, "ownershipOnly": {"enabled": False},
                  "readinessPath": "/latest/", "useRolloutDelays": True}

        def resources(values, stage):
            docs = planner.render("api", {**values, "migrationStandby": stage})
            result = {(obj["kind"], obj["metadata"]["name"]): obj for obj in docs}
            self.assertEqual(len(result), len(docs))
            self.assertEqual({obj["kind"] for obj in docs}, {"Deployment", "Service"})
            return result

        def switched(objects):
            changed = deepcopy(objects)
            changed[service]["spec"]["selector"] = {"app": "api-standby"}
            return changed

        main = ("Deployment", "api")
        extra = ("Deployment", "api-standby")
        service = ("Service", "api")
        original = resources(owner, "disabled")
        warm = resources(owner, "warm")
        serving = resources(owner, "serving")
        replaced = resources(rolled, "serving")
        returned = resources(rolled, "warm")
        final = resources(rolled, "disabled")
        self.assertEqual(set(original), {main, service})
        self.assertEqual(set(final), {main, service})
        self.assertEqual(warm, {**original, extra: warm[extra]})
        self.assertEqual(serving, switched(warm))
        self.assertEqual(replaced, switched(returned))
        self.assertEqual(returned, {**final, extra: warm[extra]})
        self.assertEqual(serving[extra], replaced[extra])
        self.assertEqual(original[service]["spec"]["selector"], {"app": "api"})
        self.assertEqual(final[service]["spec"]["selector"], {"app": "api"})
        self.assertEqual(final[service]["spec"]["ports"],
                         [{"port": 80, "targetPort": 8000, "name": "http"}])
        self.assertNotIn("minReadySeconds", warm[main]["spec"])
        for dep in (warm[extra], final[main]):
            spec = dep["spec"]
            labels = {"app": dep["metadata"]["name"]}
            self.assertEqual(spec["selector"], {"matchLabels": labels})
            self.assertEqual(spec["template"]["metadata"]["labels"], labels)
            self.assertEqual(spec["minReadySeconds"], 10)
            self.assertEqual(spec["replicas"], 1)
            self.assertEqual(dep["metadata"]["annotations"]["kernelci.org/helm-migration"], "true")
            pod = spec["template"]["spec"]
            container, = pod["containers"]
            self.assertEqual(container["lifecycle"], {"preStop": {"sleep": {"seconds": 10}}})
            self.assertEqual(container["readinessProbe"]["httpGet"], {"path": "/latest/", "port": "http"})
            self.assertTrue(all(c["image"] == owner["waitImage"] for c in pod["initContainers"]))
        self.assertEqual(warm[extra]["spec"]["template"]["spec"], final[main]["spec"]["template"]["spec"])

    def test_api_standby_upgrade_requires_the_live_route(self):
        owner = planner.plan("api", self.exact_legacy_api()[0], ownership_only=True)
        # A client-only upgrade preview cannot validate the selected backend.
        for stage in ("warm", "serving"):
            with self.subTest(stage=stage):
                result = subprocess.run(
                    ["helm", "template", "kernelci-api", str(HELM / "charts/api"),
                     "--namespace", "kernelci-api", "--is-upgrade", "--values", "-"],
                    input=yaml.safe_dump({**owner, "migrationStandby": stage}),
                    text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--dry-run=server", result.stderr)

    def test_api_standby_rejects_incompatible_profiles(self):
        owner = planner.plan("api", self.exact_legacy_api()[0], ownership_only=True)
        target = {**owner, "migrationStandby": "serving", "ownershipOnly": {"enabled": False},
                  "readinessPath": "/latest/", "useRolloutDelays": True}
        for override in ({"migrationStandby": "serve"}, {"migrationStandby": False},
                         {"migrationMode": False}, {"migrationMode": "false"}, {"replicaCount": 2},
                         {"gateway": {"enabled": True}}, {"redis": {"enabled": True}},
                         {"mongo": {"enabled": True}}, {"issuer": {"enabled": True}},
                         {"image": {"tag": "api"}}, {"waitImage": "busybox"},
                         {"service": {"port": 8000}}, {"service": {"targetPort": "http"}},
                         {"config": {"existingConfigMap": ""}}, {"useRolloutDelays": False},
                         {"useRolloutDelays": "true"}, {"readinessPath": "/healthz"},
                         {"readinessPath": ""}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                planner.render("api", {**target, **override})
        with self.assertRaises(ValueError):
            planner.render("api", {**owner, "migrationStandby": "warm", "useRolloutDelays": True})

    def test_pipeline_ownership_preserves_every_spec_and_the_drained_plan(self):
        objects = exact_legacy_pipeline()
        for doc in objects:
            if doc["kind"] == "Service":
                doc["spec"].update(clusterIP="10.0.0.1", clusterIPs=["10.0.0.1"],
                                   ipFamilies=["IPv4"], ipFamilyPolicy="SingleStack")
            if doc["kind"] != "Deployment" or "spec" not in doc:
                continue
            pod = doc["spec"]["template"]["spec"]
            for volume in pod["volumes"]:
                for source in ("secret", "configMap"):
                    if source in volume:
                        volume[source]["defaultMode"] = 420
            for c in pod["initContainers"]:
                c["imagePullPolicy"] = "Always"
            if "livenessProbe" in pod["containers"][0]:
                pod["containers"][0]["livenessProbe"]["successThreshold"] = 1
        original = deepcopy(objects)
        normal = planner.plan("pipeline", objects)
        values = planner.plan("pipeline", objects, ownership_only=True)
        self.assertEqual(objects, original)
        self.assertEqual(values["waitForApi"]["image"], "curlimages/curl:latest@" + DIGEST)
        self.assertEqual(values["credentialsInit"]["image"]["tag"], "pipeline@" + DIGEST)
        docs = planner.render("pipeline", values)
        self.assertEqual(len(docs), 12)
        for doc in docs:
            kind, name = doc["kind"], doc["metadata"]["name"]
            live = next(o for o in original if o["kind"] == kind and o["metadata"]["name"] == name)
            self.assertEqual(planner.api_spec(kind, live["spec"]), planner.api_spec(kind, doc["spec"]))
            if kind == "Deployment":
                self.assertEqual(doc["spec"]["replicas"], 1)
            else:
                self.assertNotIn("clusterIP", doc["spec"])
        self.assertEqual(values.pop("ownershipOnly"), {"enabled": True})
        values["lavaCallback"]["readinessPath"] = "/"
        for name in WORKERS:
            values["components"][name]["replicas"] = 0
        self.assertEqual(values, normal)

    def test_pipeline_ownership_rejects_live_drift(self):
        original = exact_legacy_pipeline()
        for case in ("command", "pull", "image", "order", "mount", "annotation", "port",
                     "service", "selector", "probe", "env", "permissions", "metadata", "scale"):
            with self.subTest(case=case):
                items = deepcopy(original)
                docs = {(d["kind"], d["metadata"]["name"]): d for d in items}
                dep = docs["Deployment", "scheduler-k8s"]
                template = dep["spec"]["template"]
                pod = template["spec"]
                callback = docs["Deployment", "lava-callback"]["spec"]["template"]["spec"]
                if case == "command":
                    pod["initContainers"][0]["command"][-1] += "must-not-leak"
                elif case == "pull":
                    pod["initContainers"][0]["imagePullPolicy"] = "Never"
                elif case == "image":
                    pod["initContainers"][1]["image"] += "@" + DIGEST
                elif case == "order":
                    docs["Deployment", "tarball"]["spec"]["template"]["spec"]["volumes"].reverse()
                elif case == "mount":
                    pod["containers"][0]["volumeMounts"].reverse()
                elif case == "annotation":
                    template["metadata"]["annotations"] = {"custom": "must-not-leak"}
                elif case == "port":
                    callback["containers"][0]["ports"] = [{"containerPort": 8000}]
                elif case == "service":
                    docs["Service", "lava-callback"]["spec"]["ports"][0]["name"] = "http"
                elif case == "selector":
                    dep["spec"]["selector"]["matchLabels"]["app"] = "other"
                elif case == "probe":
                    pod["containers"][0]["livenessProbe"]["successThreshold"] = 2
                elif case == "env":
                    callback["containers"][0]["env"].reverse()
                elif case == "permissions":
                    pod["volumes"][0]["secret"]["defaultMode"] = 256
                elif case == "metadata":
                    dep["metadata"]["labels"] = {"app.kubernetes.io/part-of": "must-not-leak"}
                elif case == "scale":
                    dep["spec"]["replicas"] = 0
                with self.assertRaises(ValueError) as err:
                    planner.plan("pipeline", items, ownership_only=True)
                self.assertNotIn("must-not-leak", str(err.exception))

    def test_pipeline_ownership_rejects_unsafe_overrides(self):
        original = planner.plan("pipeline", exact_legacy_pipeline(), ownership_only=True)
        for path, value in (("ownershipOnly.enabled", "false"), ("migrationMode", False),
                            ("migrationMode", "false"), ("gateway.enabled", True),
                            ("gateway.certificate.create", True), ("pipelineConfig.mountAtWorkdir", True),
                            ("pipelineConfig.existingConfigMap", "other"), ("environment.existingConfigMap", "other"),
                            ("environment.kcidbRestSecretKey", "override"), ("secrets.apiToken", "other"),
                            ("components.monitor.enabled", False), ("components.scheduler-shell.waitForApi", True),
                            ("components.trigger.replicas", 0), ("components.monitor.replicas", 0),
                            ("components.trigger.replicas", 1.2), ("components.tarball.image.tag", "pipeline"),
                            ("credentialsInit.image.tag", "pipeline"), ("waitForApi.image", "curlimages/curl:latest"),
                            ("waitForApi.url", "https://example.org/"), ("lavaCallback.readinessPath", "/"),
                            ("lavaCallback.enabled", False), ("lavaCallback.replicas", 0)):
            with self.subTest(path=path, value=value), self.assertRaises(ValueError):
                values = deepcopy(original)
                node = values
                *keys, field = path.split(".")
                for key in keys:
                    node = node.setdefault(key, {})
                node[field] = value
                planner.render("pipeline", values)

    def test_pipeline_ownership_allows_a_later_trigger_first_drain(self):
        values = planner.plan("pipeline", exact_legacy_pipeline(), ownership_only=True)
        original = planner.render("pipeline", values)

        def upgrade():
            raw = planner.command(["helm", "template", "kernelci-pipeline", str(HELM / "charts/pipeline"),
                                   "-n", "kernelci-pipeline", "--is-upgrade", "-f", "-"],
                                  stdin=yaml.safe_dump(values))
            return [d for d in yaml.safe_load_all(raw) if d]

        values["components"]["monitor"]["replicas"] = 0
        with self.assertRaises(ValueError):
            upgrade()
        values["components"]["monitor"]["replicas"] = 1
        for name in ["trigger", *sorted(WORKERS - {"trigger"})]:
            values["components"][name]["replicas"] = 0
            next(d for d in original if d["metadata"]["name"] == name)["spec"]["replicas"] = 0
            if name == "trigger":
                self.assertEqual(upgrade(), original)
        self.assertEqual(upgrade(), original)
        values["components"]["monitor"]["replicas"] = 2
        with self.assertRaises(ValueError):
            upgrade()

    def test_callback_only_and_exact_legacy_config_mounts(self):
        deployments = self.planned("pipeline")
        self.assertEqual(set(deployments), WORKERS | {"lava-callback"})
        for name, spec in deployments.items():
            pod = spec["template"]["spec"]
            main, = pod["containers"]
            self.assertEqual(spec["replicas"], int(name == "lava-callback"))
            self.assertEqual([m["mountPath"] for m in main["volumeMounts"]
                              if m["name"] == "config-volume"], ["/config"])
            self.assertEqual(planner.named(pod["volumes"])["config-volume"]["configMap"],
                             {"name": "pipeline-configmap"})
            if name == "scheduler-shell":
                self.assertEqual([c["name"] for c in pod["initContainers"]], ["credentials"])
            else:
                self.assertNotIn("--insecure", str(pod["initContainers"][0]["command"]))
            if name.startswith("scheduler-"):
                self.assertEqual(main["name"], "scheduler")
            if name == "pipeline-kcidb":
                self.assertEqual(planner.named(main["env"])["KCIDB_REST"]["valueFrom"],
                                 {"configMapKeyRef": {"name": "kernelci-pipeline-env",
                                                      "key": "KCIDB_REST"}})
            if name == "tarball":
                self.assertEqual(main["resources"]["limits"], {"cpu": "2", "memory": "8Gi"})

    def test_transfer_exact_configuration_to_a_different_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {"tree.yaml": "trees: {}\n\n", "logger.conf": "log\r\n",
                     "kernelci.toml": "# public defaults", "runtime/job.jinja2": "{{ lab }}"}
            (root / "runtime").mkdir()
            for name, content in files.items():
                (root / name).write_bytes(content.encode())
            current = {"data": {Path(p).name: v for p, v in files.items()}}
            values = planner.plan_config(root, current)
            self.assertEqual(set(values), {"pipelineConfig"})
            config = values["pipelineConfig"]
            self.assertEqual(config["existingConfigMap"], "")
            self.assertNotEqual(config["managedConfigMap"], "pipeline-configmap")
            self.assertEqual({f["name"]: f["content"] for f in config["files"]}, current["data"])
            for invalid in ({"data": {}}, {"data": {**current["data"], "logger.conf": "log\n"}},
                            {**current, "binaryData": {"binary": "AA=="}}):
                with self.assertRaises(ValueError):
                    planner.plan_config(root, invalid)
            (root / "runtime" / "tree.yaml").write_text("duplicate")
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                planner.plan_config(root, current)

    def test_refuse_unsafe_adoption(self):
        original = legacy("api")
        for change in ("ownership", "selector", "stale", "digest", "args", "credential",
                       "new_worker", "port", "tls", "endpoints", "order", "strategy", "protocol"):
            with self.subTest(change=change):
                objects = deepcopy(original)
                by_kind = {d["kind"]: d for d in objects if "spec" in d or d["kind"] != "Deployment"}
                dep = by_kind["Deployment"]
                api = dep["spec"]["template"]["spec"]["containers"][0]
                if change == "ownership":
                    dep["metadata"]["annotations"] = {"meta.helm.sh/release-name": "other"}
                elif change == "selector":
                    dep["spec"]["selector"]["matchLabels"]["app"] = "old"
                elif change == "stale":
                    dep["status"]["readyReplicas"] = 0
                elif change == "digest":
                    api["image"] = api["image"].replace(DIGEST, "sha256:" + "b" * 64)
                elif change == "args":
                    api["args"] = ["wrong"]
                elif change == "credential":
                    api["env"].append({"name": "PRIVATE", "value": "must-not-leak"})
                elif change == "new_worker":
                    objects.append({"kind": "Deployment",
                                    "metadata": {"namespace": "kernelci-api", "name": "other"}})
                elif change == "port":
                    by_kind["Service"]["spec"]["ports"][0]["port"] = 81
                elif change == "protocol":
                    by_kind["Service"]["spec"]["ports"][0]["protocol"] = "UDP"
                elif change == "order":
                    dep["spec"]["template"]["spec"]["initContainers"].reverse()
                elif change == "strategy":
                    dep["spec"]["strategy"] = {"type": "Recreate"}
                elif change == "tls":
                    by_kind["Ingress"]["spec"]["tls"][0]["secretName"] = "other"
                elif change == "endpoints":
                    by_kind["EndpointSlice"]["endpoints"] = []
                with self.assertRaises(ValueError) as error:
                    planner.plan("api", objects)
                self.assertNotIn("must-not-leak", str(error.exception))
