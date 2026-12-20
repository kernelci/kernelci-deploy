"""Test migration barriers and image publication with no cluster or credentials."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml


HELM = Path(__file__).resolve().parents[1] / "kubernetes/helm"
DIGEST = "sha256:" + "c" * 64


@unittest.skipUnless(shutil.which("yq"), "Mike Farah yq v4 required")
class WrapperTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.values = self.root / "environments/kernelci-org/prod"
        self.values.mkdir(parents=True)
        for name in ("deploy.sh", "config.sh", "charts/api/values.yaml",
                     "charts/pipeline/values.yaml"):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(HELM / name, self.root / name)
        for name in ("deployment.yaml", "api-values.yaml", "pipeline-values.yaml"):
            shutil.copyfile(HELM / "environments/kernelci-org/prod" / name, self.values / name)
        self.config = self.root / "config"
        self.config.mkdir()
        (self.config / "test.yaml").write_text("trees: {}\n")
        self.calls = self.root / "calls"
        self.calls.touch()
        self.stub("kubectl", """
case "$*" in
    "config get-contexts -o name") echo kernelci-api-1 ;;
    *"get deployment api "*) printf '%s' "$API" ;;
    *"get deployment lava-callback "*) printf '%s' "$PIPELINE" ;;
    *) exit 99 ;;
esac
""")
        self.stub("helm", """
echo "$*" >> "$CALLS"
case "$*" in
    "status "*) ;;
    "get values "*) echo '{"components":{"trigger":{"replicas":1}}}' ;;
    "upgrade "*)
        if [[ "$(grep -c '^upgrade ' "$CALLS")" == "$FAIL_AT" ]]; then exit 42; fi ;;
    *) exit 99 ;;
esac
""")

    def stub(self, tool, commands):
        file = self.root / tool
        file.write_text("#!/bin/bash\nset -eu\n" + commands)
        file.chmod(0o755)

    def invoke(self, command, **overrides):
        env = dict(PATH=str(self.root) + os.pathsep + os.environ["PATH"], HOME=str(self.root),
                   KUBECONFIG=os.devnull, CALLS=str(self.calls), FAIL_AT="0",
                   API="api|Helm|kernelci-api|kernelci-api|",
                   PIPELINE="lava-callback|Helm|kernelci-pipeline|kernelci-pipeline|",
                   API_IMAGE_DIGEST=DIGEST, PIPELINE_IMAGE_DIGEST=DIGEST,
                   LAVA_CALLBACK_IMAGE_DIGEST=DIGEST)
        env.update(overrides)
        return subprocess.run(["bash", str(self.root / "deploy.sh"), command, str(self.config)],
                              text=True, capture_output=True, env=env, cwd=self.root)

    def test_bootstrap_and_update_refuse_legacy_or_migrating_releases(self):
        for command, flag in (("apply", {"API": "api||||"}),
                              ("apply", {"API": "api|Helm|other|kernelci-api|"}),
                              ("update", {"PIPELINE": "lava-callback|Helm|kernelci-pipeline|kernelci-pipeline|true"}),
                              ("cert", {"API": "api|Helm|kernelci-api|kernelci-api|true"}),
                              ("config", {"PIPELINE": "lava-callback||||"})):
            with self.subTest(command=command):
                result = self.invoke(command, **flag)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("AKS-MIGRATION.md", result.stderr)
                self.assertEqual(self.calls.read_text(), "")

    def test_failed_stages_do_not_publish_attempted_pins(self):
        before = {p: p.read_bytes() for p in self.values.glob("*-values.yaml")}
        for step in (1, 2, 3):
            with self.subTest(step=step):
                self.calls.write_text("")
                result = self.invoke("update", FAIL_AT=str(step))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls.read_text().count("upgrade "), step, result.stderr)
                self.assertEqual(before, {p: p.read_bytes() for p in before})
                self.assertEqual(list(self.values.glob(".image-pins.*")), [])

    def test_runtime_files_require_explicit_selection(self):
        files = ["test.yaml", "runtime/job.jinja2", "logger.conf", "kernelci.toml"]
        (self.config / "runtime").mkdir()
        for name in files[1:]:
            (self.config / name).write_text("public test settings")
        path = self.values / "deployment.yaml"
        cfg = yaml.safe_load(path.read_text())
        for selection in ("all", files, ["kernelci-secrets.toml"]):
            cfg["pipelineConfig"]["include"][0]["files"] = selection
            path.write_text(yaml.safe_dump(cfg))
            self.calls.write_text("")
            result = self.invoke("config")
            if selection == files:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("runtime/job.jinja2", self.calls.read_text())
                self.assertIn("kernelci.toml", self.calls.read_text())
            elif selection == "all":
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("runtime/job.jinja2", self.calls.read_text())
                self.assertNotIn("kernelci.toml", self.calls.read_text())
            else:
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Unsupported Pipeline configuration", result.stderr)
                self.assertEqual(self.calls.read_text(), "")

    def test_success_stores_images_after_trigger_restore(self):
        result = self.invoke("update")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [c for c in self.calls.read_text().splitlines() if c.startswith("upgrade ")]
        self.assertEqual(len(calls), 3)
        self.assertIn("components.trigger.replicas=0", calls[1])
        self.assertIn("components.trigger.replicas=1", calls[2])
        api = yaml.safe_load((self.values / "api-values.yaml").read_text())
        pipeline = yaml.safe_load((self.values / "pipeline-values.yaml").read_text())
        self.assertEqual(api["image"]["tag"], "api@" + DIGEST)
        self.assertEqual(pipeline["components"]["monitor"]["image"]["tag"], "pipeline@" + DIGEST)
        self.assertEqual(pipeline["components"]["lava-callback"]["image"]["tag"],
                         "lava-callback@" + DIGEST)
