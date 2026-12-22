"""Test migration barriers and image publication with no cluster or credentials."""

import json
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
        self.selection = self.values / "deployment.yaml"
        settings = yaml.safe_load(self.selection.read_text())
        settings["pipelineConfig"]["include"][0]["files"] = "all"
        self.selection.write_text(yaml.safe_dump(settings))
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
    *" wait --for=delete pod -l app=trigger "*|*" rollout status deployment/"*)
        echo "$*" >> "$CALLS"
        if [[ "$*" == *"$FAIL_WAIT"* ]]; then exit 42; fi ;;
    *) exit 99 ;;
esac
""")
        self.stub("helm", """
echo "$*" >> "$CALLS"
case "$*" in
    "status "*)
        if [[ "$2" == kernelci-api ]]; then
            echo "$API_STATUS"
        else
            echo "$PIPELINE_STATUS"
        fi ;;
    "get values "*) echo "$VALUES" ;;
    "upgrade "*)
        if [[ "$*" == *"--dry-run=server"* ]]; then
            echo "private candidate"
            if [[ "$2" == "$FAIL_PREVIEW" ]]; then exit 42; fi
        elif [[ "$(grep '^upgrade ' "$CALLS" | grep -vc -- '--dry-run')" == "$FAIL_AT" ]]; then
            exit 42
        fi ;;
    *) exit 99 ;;
esac
""")

    def stub(self, tool, commands):
        file = self.root / tool
        file.write_text("#!/bin/bash\nset -eu\n" + commands)
        file.chmod(0o755)

    @staticmethod
    def status(name, state="deployed", **config):
        return json.dumps({"name": name, "namespace": name, "version": 12,
                           "info": {"status": state}, "config": config})

    def invoke(self, command, *, fresh=False, **overrides):
        env = dict(PATH=str(self.root) + os.pathsep + os.environ["PATH"], HOME=str(self.root),
                   KUBECONFIG=os.devnull, CALLS=str(self.calls), FAIL_AT="0",
                   API_STATUS=self.status("kernelci-api"),
                   PIPELINE_STATUS=self.status("kernelci-pipeline"),
                   FAIL_WAIT="no-failure", FAIL_PREVIEW="",
                   VALUES=json.dumps({"components": {"trigger": {"replicas": 1}}}),
                   API="api|Helm|kernelci-api|kernelci-api|",
                   PIPELINE="lava-callback|Helm|kernelci-pipeline|kernelci-pipeline|",
                   API_IMAGE_DIGEST=DIGEST, PIPELINE_IMAGE_DIGEST=DIGEST,
                   LAVA_CALLBACK_IMAGE_DIGEST=DIGEST)
        env.update(overrides)
        args = ["bash", str(self.root / "deploy.sh"), command]
        if not fresh:
            args.append(str(self.config))
        return subprocess.run(args, text=True, capture_output=True, env=env, cwd=self.root)

    def writes(self):
        return [c for c in self.calls.read_text().splitlines()
                if c.startswith("upgrade ") and "--dry-run" not in c]

    def test_check_update_requires_both_existing_deployed_releases(self):
        p = "kernelci-pipeline"
        for case in ({"API": ""}, {"PIPELINE": ""},
                     {"API_STATUS": self.status("kernelci-api", "failed")},
                     {"PIPELINE_STATUS": self.status(p, "pending-upgrade")},
                     {"PIPELINE_STATUS": self.status(p, migrationMode=True)},
                     {"API_STATUS": self.status("kernelci-api", migrationStandby="warm")},
                     {"API_STATUS": self.status("kernelci-api", ownershipOnly={"enabled": True})},
                     {"PIPELINE_STATUS": self.status(p, ownershipOnly={"enabled": True})},
                     {"PIPELINE_STATUS": self.status(p, pipelineConfig={"existingConfigMap": "legacy"})}):
            with self.subTest(case=case):
                self.calls.write_text("")
                result = self.invoke("check-update", **case)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("upgrade ", self.calls.read_text())
        result = self.invoke("check-update")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Current kernelci-pipeline revision 12", result.stdout)
        self.assertNotIn("upgrade ", self.calls.read_text())

    def test_check_update_accepts_completed_handoff_settings(self):
        result = self.invoke(
            "check-update",
            API_STATUS=self.status("kernelci-api", ownershipOnly={
                "enabled": False, "restartedAt": "2026-01-01T00:00:00Z"}),
            PIPELINE_STATUS=self.status("kernelci-pipeline", ownershipOnly={"enabled": False}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("upgrade ", self.calls.read_text())

    def test_rejected_input_or_preview_never_pauses_the_trigger(self):
        for case in ({"LAVA_CALLBACK_IMAGE_DIGEST": "latest"},
                     {"VALUES": '{"updateTriggerReplicas":true}'},
                     {"FAIL_PREVIEW": "kernelci-api"},
                     {"FAIL_PREVIEW": "kernelci-pipeline"}):
            with self.subTest(case=case):
                self.calls.write_text("")
                result = self.invoke("update", **case)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("private candidate", result.stdout)
                self.assertFalse(self.writes())
                self.assertEqual(list(self.values.glob(".image-pins.*")), [])

    def test_failed_readiness_stops_before_the_next_upgrade(self):
        for wait, count in (("wait --for=delete", 1), ("deployment/api", 2),
                            ("deployment/lava-callback", 3)):
            with self.subTest(wait=wait):
                self.calls.write_text("")
                result = self.invoke("update", FAIL_WAIT=wait)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(self.writes()), count, result.stderr)
                self.assertNotIn("updateTriggerReplicas=null", self.calls.read_text())

    def test_zero_and_previously_paused_trigger_counts_survive(self):
        for requested in (0, 2):
            values = {"components": {"trigger": {"replicas": 0}}}
            if requested:
                values["updateTriggerReplicas"] = requested
            with self.subTest(requested=requested):
                self.calls.write_text("")
                result = self.invoke("update", VALUES=json.dumps(values))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"updateTriggerReplicas={requested}", self.writes()[0])
                self.assertIn(f"components.trigger.replicas={requested}", self.writes()[-1])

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
        for step in (1, 2, 3, 4):
            with self.subTest(step=step):
                self.calls.write_text("")
                result = self.invoke("update", FAIL_AT=str(step))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(self.writes()), step, result.stderr)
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

    def test_production_config_uses_only_reviewed_files_from_the_checkout(self):
        shutil.copyfile(HELM / "environments/kernelci-org/prod/deployment.yaml", self.selection)
        include, = yaml.safe_load(self.selection.read_text())["pipelineConfig"]["include"]
        paths = include["files"]
        self.assertIsInstance(paths, list)
        self.assertIn("logger.conf", paths)
        self.assertIn("kernelci.toml", paths)
        self.assertIn("pipeline.yaml", paths)
        self.assertTrue(any(p.endswith(".jinja2") for p in paths))
        checkout = self.root / "checked-out"
        config = checkout / "config"
        for name in paths + ["extra.yaml", "kernelci-secrets.toml"]:
            (config / name).parent.mkdir(parents=True, exist_ok=True)
            (config / name).write_text("fixture\n")
        result = self.invoke("update", fresh=True, PIPELINE_CHECKOUT_DIR=str(checkout))
        self.assertEqual(result.returncode, 0, result.stderr)
        update = self.writes()[2]
        self.assertEqual(update.count("--set-file "), len(paths))
        for index, name in enumerate(paths):
            self.assertIn(f"pipelineConfig.files[{index}].content={config / name}", update)
        (config / "logger.conf").unlink()
        self.calls.write_text("")
        result = self.invoke("update", fresh=True, PIPELINE_CHECKOUT_DIR=str(checkout))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.writes())

    def test_legacy_writer_stops_before_side_effects(self):
        script = HELM.parent / "api-production-update.sh"
        for api, pipeline in (("api|Helm|kernelci-api|kernelci-api|", "lava-callback||||"),
                              ("api||||", "lava-callback|Helm|kernelci-pipeline|kernelci-pipeline|"),
                              ("api||||", "lava-callback||||true"), ("", "")):
            with self.subTest(api=api, pipeline=pipeline):
                result = subprocess.run(
                    ["bash", str(script), "workflow"], cwd=self.root,
                    env=dict(PATH=str(self.root) + os.pathsep + os.environ["PATH"],
                             KUBECONFIG=os.devnull, API=api, PIPELINE=pipeline),
                    capture_output=True, text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Refusing legacy update", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_success_stores_images_after_trigger_restore(self):
        result = self.invoke("update")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.writes()
        self.assertEqual([c.split()[1] for c in calls],
                         ["kernelci-pipeline", "kernelci-api", "kernelci-pipeline", "kernelci-pipeline"])
        self.assertNotIn("private candidate", result.stdout)
        self.assertEqual(self.calls.read_text().count("--dry-run=server --hide-secret"), 2)
        for line in calls:
            self.assertIn("--reuse-values", line)
            self.assertIn("--history-max 60", line)
            self.assertNotIn("--install", line)
            self.assertNotIn("migrationMode", line)
            self.assertNotIn("existingConfigMap=", line)
        self.assertIn("components.trigger.replicas=0", calls[0])
        self.assertIn("recreateWorkers=true", calls[0])
        self.assertNotIn("image.tag", calls[0])
        self.assertNotIn("--set-file", calls[0])
        self.assertIn("image.tag=api@" + DIGEST, calls[1])
        self.assertIn("components.trigger.replicas=0", calls[2])
        self.assertIn("recreateWorkers=true", calls[2])
        self.assertIn("credentialsInit.image.tag=pipeline@" + DIGEST, calls[2])
        self.assertIn("components.trigger.replicas=1", calls[3])
        self.assertIn("updateTriggerReplicas=null", calls[3])
        api = yaml.safe_load((self.values / "api-values.yaml").read_text())
        pipeline = yaml.safe_load((self.values / "pipeline-values.yaml").read_text())
        self.assertEqual(api["image"]["tag"], "api@" + DIGEST)
        self.assertEqual(pipeline["components"]["monitor"]["image"]["tag"], "pipeline@" + DIGEST)
        self.assertEqual(pipeline["components"]["lava-callback"]["image"]["tag"],
                         "lava-callback@" + DIGEST)
