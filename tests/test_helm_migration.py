"""Exercise the Helm migration offline with the checked-in target and dummy data."""

import os
from pathlib import Path
import shutil
import subprocess
import unittest

import yaml


HELM = Path(__file__).resolve().parents[1] / "kubernetes" / "helm"
TARGET = HELM / "environments" / "kernelci-org" / "prod"
EXTERNAL = "pipeline-configmap-prehelm"
WORKERS = {
    "closing", "holdoff", "pipeline-kcidb", "scheduler-k8s", "scheduler-lava",
    "scheduler-shell", "tarball", "timeout", "trigger",
}


@unittest.skipUnless(shutil.which("helm"), "Helm is required to render the chart")
class HelmMigrationTests(unittest.TestCase):
    def render(self, chart, values, error=None):
        release = "kernelci-" + chart
        command = [
            "helm", "template", release, str(HELM / "charts" / chart),
            "--namespace", release, "-f", str(TARGET / (chart + "-values.yaml")),
            "-f", "-",
        ]
        result = subprocess.run(
            command, input=yaml.safe_dump(values), capture_output=True, text=True,
            env={**os.environ, "KUBECONFIG": os.devnull},
        )
        if error:
            self.assertNotEqual(result.returncode, 0, "unexpected render success")
            self.assertIn(error, result.stderr)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        objects = {}
        for doc in yaml.safe_load_all(result.stdout):
            if doc:
                key = doc["kind"], doc["metadata"]["name"]
                self.assertNotIn(key, objects)
                objects[key] = doc
        return objects

    def test_api_adoption_keeps_existing_ingress_and_datastores(self):
        objects = self.render("api", {
            "gateway": {"enabled": False},
            "issuer": {"enabled": False},
            "redis": {"enabled": False},
        })
        self.assertEqual(set(objects), {
            ("ConfigMap", "kernelci-api-config"), ("Service", "api"),
            ("Deployment", "api"),
        })

    def test_pipeline_adoption_starts_only_callback_with_external_config(self):
        objects = self.render("pipeline", {
            "gateway": {"enabled": False},
            "pipelineConfig": {"existingConfigMap": EXTERNAL},
            "components": {name: {"replicas": 0} for name in WORKERS},
        })
        deployments = WORKERS | {"lava-callback"}
        self.assertEqual(set(objects), {
            ("Service", "lava-callback"), ("ConfigMap", "kernelci-pipeline-env"),
        } | {("Deployment", name) for name in deployments})
        for name in deployments:
            with self.subTest(deployment=name):
                spec = objects["Deployment", name]["spec"]
                self.assertEqual(spec["replicas"], 1 if name == "lava-callback" else 0)
                volumes = spec["template"]["spec"]["volumes"]
                maps = [v["configMap"]["name"] for v in volumes if "configMap" in v]
                self.assertIn(EXTERNAL, maps)

    def test_gateway_routes_refer_to_rendered_service_ports(self):
        for chart in ("api", "pipeline"):
            with self.subTest(chart=chart):
                values = {}
                if chart == "pipeline":
                    values["pipelineConfig"] = {"files": [
                        {"name": "test.yaml", "content": "trees: {}\n"},
                    ]}
                objects = self.render(chart, values)
                service_name = "api" if chart == "api" else "lava-callback"
                service = objects["Service", service_name]["spec"]
                deployment = objects["Deployment", service_name]["spec"]
                labels = deployment["template"]["metadata"]["labels"]
                self.assertTrue(service["selector"])
                self.assertLessEqual(service["selector"].items(), labels.items())
                routes = ["api", "api-events"] if chart == "api" else ["pipeline"]
                for name in routes:
                    route = objects["HTTPRoute", name]["spec"]
                    backend = route["rules"][0]["backendRefs"][0]
                    self.assertEqual(backend["name"], service_name)
                    self.assertIn(backend["port"], [p["port"] for p in service["ports"]])

    def test_gateway_requires_hostnames(self):
        for chart in ("api", "pipeline"):
            for hosts in ([], [""], ["example.org", "  "], [123]):
                with self.subTest(chart=chart, hosts=hosts):
                    values = {"gateway": {"hostnames": hosts}}
                    if chart == "pipeline":
                        values["pipelineConfig"] = {"existingConfigMap": EXTERNAL}
                    self.render(chart, values, error="gateway.hostnames")

    def test_pipeline_requires_files_or_external_map(self):
        self.render("pipeline", {}, error="pipelineConfig.files")

    def test_callback_can_be_disabled_only_without_its_gateway(self):
        values = {
            "pipelineConfig": {"existingConfigMap": EXTERNAL},
            "lavaCallback": {"enabled": False},
        }
        self.render("pipeline", values, error="lavaCallback.enabled")
        values["gateway"] = {"enabled": False}
        objects = self.render("pipeline", values)
        self.assertNotIn(("Service", "lava-callback"), objects)
        self.assertNotIn(("HTTPRoute", "pipeline"), objects)
