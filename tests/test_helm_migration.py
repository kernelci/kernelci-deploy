"""Exercise the Helm migration offline with the checked-in target and dummy data."""

import base64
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
    def render(self, chart, values, error=None, migration=False):
        profile = TARGET / (chart + "-values.yaml")
        if migration:
            profile = TARGET / "migration" / (chart + ".yaml")
        release = "kernelci-" + chart
        command = [
            "helm", "template", release, str(HELM / "charts" / chart),
            "--namespace", release, "-f", str(profile),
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

    def test_migration_preview_is_cluster_only_and_preserves_the_ingress_tls_secret(self):
        for role in ("api", "pipeline"):
            with self.subTest(role=role):
                docs = self.render(role, {"gateway": {"enabled": True}}, migration=True)
                self.assertFalse({"Secret", "Certificate", "ClusterIssuer", "Ingress",
                                  "ConfigMap", "PersistentVolumeClaim", "StatefulSet"}
                                 & {kind for kind, _ in docs})
                proxy = docs["EnvoyProxy", role]["spec"]["provider"]["kubernetes"]
                self.assertEqual(proxy["envoyService"], {"type": "ClusterIP"})
                self.assertEqual(proxy["envoyDeployment"]["replicas"], 2)
                policy = docs["ClientTrafficPolicy", role + "-https"]["spec"]
                self.assertEqual(policy["tls"]["alpnProtocols"], ["http/1.1"])
                self.assertEqual(policy["targetRefs"][0]["sectionName"], "https")
                redirect = docs["HTTPRoute", role + "-https-redirect"]["spec"]
                self.assertEqual(redirect["rules"][0]["filters"][0]
                                 ["requestRedirect"]["statusCode"], 308)
                listener = docs["Gateway", role]["spec"]["listeners"][1]
                self.assertEqual(listener["tls"]["certificateRefs"][0]["name"], role + "-tls")
                if role == "api":
                    api = docs["HTTPRoute", "api"]["spec"]["rules"][0]
                    self.assertEqual(api["timeouts"], {"request": "120s"})
                    events = docs["HTTPRoute", "api-events"]["spec"]["rules"][0]
                    self.assertEqual(events["timeouts"], {"request": "0s", "backendRequest": "0s"})
                    self.assertEqual(docs["BackendTrafficPolicy", "api-events"]["spec"]
                                     ["timeout"]["http"]["streamIdleTimeout"], "0s")

    def test_envoy_node_spread_only_changes_the_proxy_pod(self):
        for role in ("api", "pipeline"):
            with self.subTest(role=role):
                gateway = {"enabled": True}
                baseline = self.render(role, {"gateway": gateway}, migration=True)
                gateway["spreadAcrossNodes"] = True
                result = self.render(role, {"gateway": gateway}, migration=True)
                proxy = result["EnvoyProxy", role]["spec"]["provider"]["kubernetes"]
                pod = proxy["envoyDeployment"]["pod"]
                rule, = pod.pop("topologySpreadConstraints")
                self.assertEqual(baseline, result)
                self.assertEqual(rule, {
                    "maxSkew": 1, "minDomains": 2,
                    "topologyKey": "kubernetes.io/hostname",
                    "whenUnsatisfiable": "DoNotSchedule",
                    "nodeTaintsPolicy": "Honor",
                    "matchLabelKeys": ["pod-template-hash"],
                    "labelSelector": {"matchLabels": {
                        "gateway.envoyproxy.io/owning-gateway-name": role,
                        "gateway.envoyproxy.io/owning-gateway-namespace": "kernelci-" + role,
                    }},
                })
                gateway["replicas"] = 1
                single = self.render(role, {"gateway": gateway}, migration=True)
                spec = single["EnvoyProxy", role]["spec"]["provider"]["kubernetes"]
                self.assertNotIn("topologySpreadConstraints", spec["envoyDeployment"]["pod"])

    def test_no_implicit_azure_ip_on_migration(self):
        key = "service.beta.kubernetes.io/azure-pip-name"
        for role in ("api", "pipeline"):
            gateway = {"enabled": True, "serviceType": "LoadBalancer"}
            self.render(role, {"gateway": gateway}, error="azure-pip-name", migration=True)
            gateway["serviceAnnotations"] = {key: "test-ip"}
            docs = self.render(role, {"gateway": gateway}, migration=True)
            service = docs["EnvoyProxy", role]["spec"]["provider"]["kubernetes"]["envoyService"]
            self.assertEqual(service["annotations"][key], "test-ip")
            self.assertEqual(service["externalTrafficPolicy"], "Local")
            self.assertNotIn("service.beta.kubernetes.io/azure-dns-label-name", service["annotations"])

    def test_issue_first_then_change_only_the_served_secret(self):
        for role in ("api", "pipeline"):
            gateway = {"enabled": True, "certificate": {"create": True}}
            issuing = self.render(role, {"gateway": gateway}, migration=True)
            new = role + "-envoy-tls"
            cert = issuing["Certificate", new]["spec"]
            self.assertEqual(cert["secretName"], new)
            self.assertEqual(cert["issuerRef"]["name"], "kernelci-envoy-issuer")
            gateway["tlsSecretName"] = new
            served = self.render(role, {"gateway": gateway}, migration=True)
            changed = [key for key in issuing if issuing[key] != served[key]]
            self.assertEqual(changed, [("Gateway", role)])
            gateway["certificate"]["secretName"] = role + "-tls"
            self.render(role, {"gateway": gateway}, "Ingress-owned", migration=True)

    def test_new_issuer_selects_the_two_http_listeners(self):
        self.render("api", {"issuer": {"enabled": True}}, "issuer.server", migration=True)
        values = {"gateway": {"enabled": True}, "issuer": {"enabled": True,
                  "server": "https://acme.example.test/dir", "caBundle": "test-root"}}
        docs = self.render("api", values, migration=True)
        acme = docs["ClusterIssuer", "kernelci-envoy-issuer"]["spec"]["acme"]
        self.assertEqual(base64.b64decode(acme["caBundle"]), b"test-root")
        for solver, role in zip(acme["solvers"], ("api", "pipeline"), strict=True):
            parent, = solver["http01"]["gatewayHTTPRoute"]["parentRefs"]
            self.assertEqual(parent["name"], role)
            self.assertEqual(parent["namespace"], "kernelci-" + role)
            self.assertEqual(parent["sectionName"], "http")
        values["issuer"]["name"] = "all-issuer"
        self.render("api", values, "nginx ClusterIssuer", migration=True)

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

    def test_migrating_config_uses_a_separate_map_on_every_consumer(self):
        config = {"files": [{"name": "file.yaml", "content": "jobs: {}"}],
                  "existingConfigMap": ""}
        values = {"pipelineConfig": config}
        self.render("pipeline", values, error="distinct", migration=True)
        config["managedConfigMap"] = "custom-helm-map"
        docs = self.render("pipeline", values, migration=True)
        self.assertEqual(docs["ConfigMap", "custom-helm-map"]["data"], {"file.yaml": "jobs: {}"})
        self.assertNotIn(("ConfigMap", "pipeline-configmap"), docs)
        for name in WORKERS | {"lava-callback"}:
            pod = docs["Deployment", name]["spec"]["template"]["spec"]
            self.assertIn({"name": "config-volume", "configMap": {"name": "custom-helm-map"}},
                          pod["volumes"])
        config["files"].append({"name": "file.yaml", "content": "duplicate"})
        self.render("pipeline", values, error="unique ConfigMap keys", migration=True)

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
