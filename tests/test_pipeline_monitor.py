"""Offline rendering checks for the optional Pipeline monitor."""

from pathlib import Path
import shutil
import subprocess
import unittest

import yaml


HELM = Path(__file__).resolve().parents[1] / "kubernetes" / "helm"
CHART = HELM / "charts" / "pipeline"
PROD = HELM / "environments" / "kernelci-org" / "prod" / "pipeline-values.yaml"


@unittest.skipUnless(shutil.which("helm"), "Helm is required to render the chart")
class PipelineMonitorTests(unittest.TestCase):
    def template(self, *args):
        return subprocess.run([
            "helm", "template", "kernelci-pipeline", str(CHART),
            "--set", "environment.kcidbRestSecretKey=kcidb-rest", *args,
        ], capture_output=True, text=True)

    def render(self, *args):
        result = self.template(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return {(doc["kind"], doc["metadata"]["name"]): doc
                for doc in yaml.safe_load_all(result.stdout) if doc}

    def test_monitor_is_opt_in_even_with_image_pins(self):
        for args in ([], ["-f", str(PROD)], ["--set", "components.monitor=null"]):
            with self.subTest(args=args):
                self.assertNotIn(("Deployment", "monitor"), self.render(*args,
                    "--set", "pipelineConfig.existingConfigMap=external"))

    def test_quoted_false_cannot_enable_the_monitor(self):
        result = self.template("--set", "pipelineConfig.existingConfigMap=external",
                               "--set-string", "components.monitor.enabled=false")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("components.monitor.enabled must be a boolean", result.stderr)

    def test_enabling_adds_only_the_monitor_deployment(self):
        args = ["-f", str(PROD), "--set", "pipelineConfig.existingConfigMap=external"]
        docs = self.render(*args, "--set", "components.monitor.enabled=true")
        spec = docs.pop(("Deployment", "monitor"))["spec"]
        self.assertEqual(docs, self.render(*args))
        self.assertEqual(spec["replicas"], 1)
        self.assertEqual(spec["selector"]["matchLabels"], {"app": "monitor"})
        self.assertEqual(spec["template"]["metadata"]["labels"], {"app": "monitor"})
        pod = spec["template"]["spec"]
        self.assertEqual(pod["initContainers"][0]["name"], "wait-for-api")
        container, = pod["containers"]
        self.assertEqual(container["command"], [
            "./src/monitor.py", "--settings=/secrets/kernelci.toml",
            "--yaml-config=/config", "run",
        ])
        self.assertRegex(container["image"], r":pipeline@sha256:[0-9a-f]{64}$")
        self.assertEqual(container["env"], [{
            "name": "KCI_API_TOKEN",
            "valueFrom": {"secretKeyRef": {"name": "kernelci-api-token", "key": "token"}},
        }])
        volumes = {v["name"]: v for v in pod["volumes"]}
        mounts = {m["mountPath"]: volumes[m["name"]] for m in container["volumeMounts"]}
        self.assertEqual(mounts["/secrets"]["secret"]["secretName"], "pipeline-secrets")
        self.assertEqual(mounts["/config"]["configMap"]["name"], "external")

    def test_paused_monitor_uses_image_overrides_and_tracks_managed_config(self):
        def render(content):
            docs = self.render(
                "--set", "components.monitor.enabled=true,components.monitor.replicas=0",
                "--set", "components.monitor.image.repository=example.org/ci",
                "--set", "components.monitor.image.tag=custom",
                "--set", "pipelineConfig.files[0].name=test.yaml",
                "--set-string", f"pipelineConfig.files[0].content={content}",
            )
            spec = docs["Deployment", "monitor"]["spec"]
            self.assertEqual(spec["replicas"], 0)
            pod = spec["template"]["spec"]
            self.assertEqual(pod["containers"][0]["image"], "example.org/ci:custom")
            self.assertIn({"name": "config-volume", "configMap": {"name": "pipeline-configmap"}},
                          pod["volumes"])
            return spec["template"]["metadata"]["annotations"]["checksum/config"]

        self.assertNotEqual(render("first"), render("second"))
