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
