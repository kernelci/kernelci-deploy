"""Exercise the read-only adoption planner with synthetic Kubernetes objects."""

from copy import deepcopy
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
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

    def test_retired_planner_option_fails_before_cluster_access(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "handoff.yaml"
            for role in ("api", "pipeline"):
                with self.subTest(role=role):
                    result = subprocess.run(
                        [sys.executable, str(HELM / "plan_adoption.py"), role,
                         "--context", "example", "--ownership-only", "--output", str(output)],
                        capture_output=True, text=True)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("--ownership-only", result.stderr)
                    self.assertFalse(output.exists())

    def test_completed_handoff_values_do_not_change_resources(self):
        for role in ("api", "pipeline"):
            with self.subTest(role=role):
                values = planner.plan(role, legacy(role))
                self.assertNotIn("ownershipOnly", values)
                expected = planner.render(role, values)
                old = {"enabled": False}
                if role == "api":
                    old["restartedAt"] = "2026-01-01T00:00:00Z"
                self.assertEqual(planner.render(role, {**values, "ownershipOnly": old}),
                                 expected)

    def test_retired_mode_cannot_silently_roll_workloads(self):
        for role in ("api", "pipeline"):
            values = planner.plan(role, legacy(role))
            for old in ({"enabled": True}, {"enabled": "false"}, {}, True):
                with self.subTest(role=role, old=old):
                    result = subprocess.run(
                        ["helm", "template", "kernelci-" + role, str(HELM / "charts" / role),
                         "--namespace", "kernelci-" + role, "--is-upgrade", "--values", "-"],
                        input=yaml.safe_dump({**values, "ownershipOnly": old}),
                        text=True, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("ownershipOnly is retired", result.stderr)

    def protected_api(self):
        return {**planner.plan("api", legacy("api")), "useRolloutDelays": True}

    def test_api_standby_switches_only_the_service_selector(self):
        values = self.protected_api()

        def resources(stage):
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
        original = resources("disabled")
        warm = resources("warm")
        serving = resources("serving")
        self.assertEqual(set(original), {main, service})
        self.assertEqual(warm, {**original, extra: warm[extra]})
        self.assertEqual(serving, switched(warm))
        self.assertEqual(original[service]["spec"]["selector"], {"app": "api"})
        self.assertEqual(original[service]["spec"]["ports"],
                         [{"port": 80, "targetPort": 8000, "name": "http"}])
        for dep in (warm[extra], original[main]):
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
            self.assertTrue(all(c["image"] == values["waitImage"] for c in pod["initContainers"]))
        self.assertEqual(warm[extra]["spec"]["template"]["spec"], original[main]["spec"]["template"]["spec"])

    def test_api_standby_upgrade_requires_the_live_route(self):
        values = self.protected_api()
        # A client-only upgrade preview cannot validate the selected backend.
        for stage in ("warm", "serving"):
            with self.subTest(stage=stage):
                result = subprocess.run(
                    ["helm", "template", "kernelci-api", str(HELM / "charts/api"),
                     "--namespace", "kernelci-api", "--is-upgrade", "--values", "-"],
                    input=yaml.safe_dump({**values, "migrationStandby": stage}),
                    text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--dry-run=server", result.stderr)

    def test_api_standby_rejects_incompatible_profiles(self):
        target = {**self.protected_api(), "migrationStandby": "serving"}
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
            planner.render("api", {**target, "migrationStandby": "warm",
                                   "ownershipOnly": {"enabled": True}})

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
