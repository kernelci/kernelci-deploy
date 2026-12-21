"""Exercise the read-only adoption planner with synthetic Kubernetes objects."""

from copy import deepcopy
import importlib.util
import os
from pathlib import Path
import shutil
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

    def test_ownership_only_rejects_unsafe_flags_and_other_roles(self):
        for role in ("pipeline", "config"):
            with self.assertRaises(ValueError):
                planner.plan(role, [], ownership_only=True)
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
