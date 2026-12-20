#!/usr/bin/env python3
"""Prepare private Helm values without modifying Kubernetes.

Plan API and Pipeline from healthy legacy workloads before draining. The
separate config step verifies reviewed files against the existing map.
See AKS-MIGRATION.md for the order of changes.
"""

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import yaml


ROOT = Path(__file__).resolve().parent
PROFILES = ROOT / "environments/kernelci-org/prod/migration"
BACKEND = {"api": "api", "pipeline": "lava-callback"}
NGINX = {"api": "ingress-nginx-controller", "pipeline": "ingress-nginx2-controller"}
EXTERNAL = {"api": {"mongo", "redis"}, "pipeline": set()}


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def command(args, *, stdin=None):
    # Do not include raw resource contents in errors or logs.
    run = subprocess.run(args, input=stdin, capture_output=True, text=True, timeout=90)
    check(run.returncode == 0, f"{args[0]} failed. Check context, access and versions.")
    return run.stdout


def named(items):
    out = {obj["name"]: obj for obj in items}
    check(len(out) == len(items), "Duplicate container or environment variable")
    return out


def legacy(obj):
    meta = obj["metadata"]
    annotations = meta.get("annotations", {})
    check(not meta.get("deletionTimestamp") and not meta.get("ownerReferences")
          and not meta.get("labels", {}).get("app.kubernetes.io/managed-by")
          and not any(k.startswith("meta.helm.sh/") for k in annotations),
          f"{meta['name']} is deleting or has an existing owner")


def running_images(deployment, pods):
    name = deployment["metadata"]["name"]
    spec = deployment["spec"]
    status = deployment["status"]
    check(status["observedGeneration"] == deployment["metadata"]["generation"]
          and spec["replicas"] == 1
          and all(status.get(k) == 1 for k in ("replicas", "availableReplicas",
                                                "readyReplicas", "updatedReplicas")),
          f"{name} must have one stable running replica before planning")
    check(spec["selector"] == {"matchLabels": {"app": name}}, f"{name} selector drift")
    active = [p for p in pods if p["metadata"].get("labels", {}).get("app") == name
              and not p["metadata"].get("deletionTimestamp")
              and p["status"]["phase"] not in ("Failed", "Succeeded")]
    check(len(active) == 1 and active[0]["status"]["phase"] == "Running",
          f"{name} has no unique running pod")
    pod = active[0]
    out = {}
    for group, field in (("containers", "containerStatuses"),
                         ("initContainers", "initContainerStatuses")):
        states = named(pod["status"].get(field, []))
        template = named(spec["template"]["spec"].get(group, []))
        check(template.keys() == states.keys(), f"{name} unexpected container set")
        for key, container in template.items():
            state = states[key]
            check(state["ready"], f"{name}/{key} is not ready")
            image = container["image"]
            digest = state["imageID"].split("@")[-1]
            check(re.fullmatch(r"sha256:[0-9a-f]{64}", digest), f"{name}/{key} image ID")
            base, _, declared = image.partition("@")
            check(not declared or declared == digest, f"{name}/{key} digest drift")
            if group == "containers":
                tag = name if name in BACKEND.values() else "pipeline"
                check(declared and base == "kernelci/kernelci:" + tag,
                      f"{name} needs the pinned KernelCI image")
            else:
                expected = {"wait-for-api": "curlimages/curl:latest",
                            "credentials": "kernelci/kernelci:pipeline",
                            "wait-for-mongo": "busybox", "wait-for-redis": "busybox"}
                check(base == expected.get(key), f"{name}/{key} unexpected init image")
            out[key] = base + "@" + digest
    return out


def image_values(image):
    repository, tag = image.split(":", 1)
    return {"repository": repository, "tag": tag}


def render(role, values):
    release = "kernelci-" + role
    raw = command(["helm", "template", release, str(ROOT / "charts" / role),
                   "--namespace", release, "--values", "-"], stdin=yaml.safe_dump(values))
    return [obj for obj in yaml.safe_load_all(raw) if obj]


def check_runtime(name, before, after):
    """Compare the workload contract, ignoring API defaults and list ordering."""
    check(before["selector"] == after["selector"], f"{name} selector changed")
    check(before.get("strategy", {}).get("type", "RollingUpdate")
          == after.get("strategy", {}).get("type", "RollingUpdate"), f"{name} rollout strategy changed")
    old, new = [s["template"]["spec"] for s in (before, after)]
    check((old.get("securityContext") or {}) == (new.get("securityContext") or {}),
          f"{name} pod security context changed")
    for field in ("serviceAccountName", "nodeSelector", "affinity", "tolerations",
                  "automountServiceAccountToken", "imagePullSecrets", "hostNetwork",
                  "priorityClassName", "topologySpreadConstraints"):
        check(old.get(field) == new.get(field), f"{name} {field} changed")
    volumes = named(deepcopy(old.get("volumes", [])))
    for volume in volumes.values():
        for source in ("secret", "configMap"):
            if volume.get(source, {}).get("defaultMode") == 420:
                volume[source].pop("defaultMode")
    check(volumes == named(new.get("volumes", [])), f"{name} volumes changed")
    for field in ("initContainers", "containers"):
        left, right = named(old.get(field, [])), named(new.get(field, []))
        check(left.keys() == right.keys(), f"{name} container names changed")
        if field == "initContainers":
            check(list(left) == list(right), f"{name} init container order changed")
        for key in left:
            a, b = left[key], right[key]
            for attr in ("command", "args", "resources", "workingDir", "securityContext",
                         "lifecycle", "startupProbe"):
                if key == "wait-for-api" and attr == "command":
                    # Preserve the URL while replacing the old curl --insecure loop.
                    url = b[attr][-1]
                    check(url in " ".join(a[attr]), f"{name} API wait URL changed")
                else:
                    check((a.get(attr) or None) == (b.get(attr) or None),
                          f"{name}/{key} {attr} changed")
            check(named(a.get("env", [])) == named(b.get("env", []))
                  and a.get("envFrom") == b.get("envFrom"), f"{name}/{key} environment changed")
            check(sorted(a.get("volumeMounts", []), key=lambda m: m["mountPath"])
                  == sorted(b.get("volumeMounts", []), key=lambda m: m["mountPath"]),
                  f"{name}/{key} config or credentials mount changed")
            probe = dict(a.get("livenessProbe", {}))
            if probe.get("successThreshold") == 1:
                del probe["successThreshold"]
            check(probe == b.get("livenessProbe", {}), f"{name}/{key} liveness check changed")


def plan(role, objects):
    values = yaml.safe_load((PROFILES / f"{role}.yaml").read_text())
    backend = BACKEND[role]
    workloads = {backend} | set(values.get("components", {}))
    ns = "kernelci-" + role
    check(all(obj["metadata"]["namespace"] == ns for obj in objects), "Wrong namespace")
    index = {(obj["kind"], obj["metadata"]["name"]): obj for obj in objects}
    actual = {n for k, n in index if k == "Deployment"}
    check(actual == workloads | EXTERNAL[role] | {NGINX[role]},
          "Unexpected deployment inventory. Review missing or additional workloads.")
    service = index["Service", backend]
    legacy(service)
    ingress = index["Ingress", role + "-ingress"]["spec"]
    ports = service["spec"]["ports"]
    check(service["spec"]["type"] == "ClusterIP" and len(ports) == 1
          and service["spec"].get("clusterIP") != "None" and ports[0].get("protocol", "TCP") == "TCP"
          and ports[0]["port"] == 80 and ports[0]["targetPort"] == 8000
          and service["spec"]["selector"] == {"app": backend}, "Unexpected backend Service")
    check(ingress["ingressClassName"] == "ingressclass-" + role and ingress["rules"]
          and all(rule["http"]["paths"] for rule in ingress["rules"])
          and all(path["backend"]["service"]["name"] == backend and
                  path["backend"]["service"]["port"].get("number") in (80, 8000)
                  for rule in ingress["rules"] for path in rule["http"]["paths"]),
          "Unexpected nginx backend or class")
    gateway = yaml.safe_load((ROOT / "charts" / role / "values.yaml").read_text())["gateway"]
    tls = ingress["tls"]
    hosts = set(gateway["hostnames"])
    check(len(tls) == 1 and tls[0]["secretName"] == gateway["tlsSecretName"]
          and set(tls[0]["hosts"]) == {r["host"] for r in ingress["rules"]} == hosts,
          "Gateway hostnames or TLS reference differ from nginx")
    check(any(o["kind"] == "EndpointSlice"
              and o["metadata"]["labels"].get("kubernetes.io/service-name") == backend
              and any(p["port"] == 8000 and p.get("protocol", "TCP") == "TCP"
                      for p in o.get("ports") or [])
              and any(e["conditions"].get("ready") for e in o.get("endpoints") or [])
              for o in objects), "No ready backend on port 8000")
    pods = [o for o in objects if o["kind"] == "Pod"]
    initial = {}
    images = {}
    for name in sorted(workloads):
        obj = index["Deployment", name]
        legacy(obj)
        pins = running_images(obj, pods)
        images[name] = pins.copy()
        main, = obj["spec"]["template"]["spec"]["containers"]
        target = values if role == "api" else values["components"].setdefault(name, {})
        target["image"] = image_values(pins.pop(main["name"]))
        for key, pin in pins.items():
            check(initial.setdefault(key, pin) == pin, f"Inconsistent {key} images")
    if role == "api":
        check(initial["wait-for-mongo"] == initial["wait-for-redis"], "BusyBox digest mismatch")
        values["waitImage"] = initial["wait-for-mongo"]
    else:
        values["waitForApi"]["image"] = initial["wait-for-api"]
        values["credentialsInit"] = {"image": image_values(initial["credentials"])}
    docs = render(role, values)
    expected = {("Deployment", n) for n in workloads} | {("Service", backend)}
    check(len(docs) == len(expected) and
          {(o["kind"], o["metadata"]["name"]) for o in docs} == expected,
          "Adoption must render only the expected Deployments and backend Service")
    for obj in docs:
        name, spec = obj["metadata"]["name"], obj["spec"]
        if obj["kind"] == "Service":
            check(spec["selector"] == service["spec"]["selector"]
                  and [(p["port"], p["targetPort"]) for p in spec["ports"]] == [(80, 8000)],
                  "Chart changes backend Service routing")
            continue
        check(spec["replicas"] == int(name == backend), f"Unsafe replica count for {name}")
        pod = spec["template"]["spec"]
        check({c["name"]: c["image"] for c in pod["containers"] + pod["initContainers"]}
              == images[name], f"Rendered images differ for {name}")
        check_runtime(name, index["Deployment", name]["spec"], spec)
    return values


def plan_config(directory, current):
    """Only stage reviewed source files, after byte-for-byte comparison."""
    check(directory.is_dir() and not current.get("binaryData"),
          "Expected a config directory and a text-only ConfigMap")
    files = {}
    for path in sorted(directory.rglob("*")):
        check(not path.is_symlink(), "Symlink in config source")
        if path.is_dir():
            continue
        relative = path.relative_to(directory).as_posix()
        check(path.is_file() and (path.suffix in (".yaml", ".yml")
              or relative in ("kernelci.toml", "logger.conf")
              or re.fullmatch(r"runtime/[^/]+\.jinja2", relative)),
              "Unexpected file in config source")
        check(path.name not in files, "Duplicate ConfigMap key")
        files[path.name] = path.read_bytes().decode("utf-8")
    check(files and current.get("data") == files,
          "Source does not exactly match the external Pipeline ConfigMap")
    config = {"existingConfigMap": "", "managedConfigMap": "kernelci-pipeline-config-helm",
              "files": [{"name": key, "content": value} for key, value in files.items()]}
    values = yaml.safe_load((PROFILES / "pipeline.yaml").read_text())
    values["pipelineConfig"].update(config)
    maps = [d for d in render("pipeline", values) if d["kind"] == "ConfigMap"]
    check(len(maps) == 1 and maps[0]["metadata"]["name"] == config["managedConfigMap"]
          and maps[0]["data"] == files, "Rendered configuration differs from source")
    return {"pipelineConfig": config}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=[*BACKEND, "config"])
    parser.add_argument("--config-dir", type=Path, help="Reviewed public Pipeline config source")
    parser.add_argument("--context", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if (args.role == "config") != bool(args.config_dir):
        parser.error("--config-dir is required only for config")
    namespace = "kernelci-" + ("pipeline" if args.role == "config" else args.role)
    get = ["kubectl", "--context", args.context, "--namespace", namespace, "get"]
    if args.role == "config":
        raw = command([*get, "configmap", "pipeline-configmap", "-o", "json"])
        values = plan_config(args.config_dir, json.loads(raw))
    else:
        raw = command([*get, "deployments,services,ingresses.networking.k8s.io,pods,"
                      "endpointslices.discovery.k8s.io", "-o", "json"])
        values = plan(args.role, json.loads(raw)["items"])
    os.umask(0o077)
    with args.output.open("x") as stream:
        yaml.safe_dump(values, stream, sort_keys=False)
    print(f"{namespace} checked on {args.context}. Wrote {args.output}. No cluster changes.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired, yaml.YAMLError) as exc:
        sys.exit(str(exc) if type(exc) is ValueError else f"Planning failed ({type(exc).__name__})")
