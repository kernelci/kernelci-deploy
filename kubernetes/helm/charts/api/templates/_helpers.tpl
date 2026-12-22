{{- define "kernelci-api.labels" -}}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: kernelci
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | quote }}
{{- end }}

{{- define "kernelci-api.mongoUri" -}}
{{- $mongo := .Values.mongo | default dict -}}
{{- if $mongo.enabled -}}
mongodb://mongo:27017
{{- else -}}
{{- required "config.mongoService is required when mongo.enabled is false" .Values.config.mongoService -}}
{{- end -}}
{{- end }}

{{/*
During a staged upgrade check the current route before changing it.
Helm rollback reuses a stored manifest, so check those targets separately.
*/}}
{{- define "kernelci-api.checkStandby" -}}
{{- $service := lookup "v1" "Service" .Release.Namespace "api" -}}
{{- $standby := ne (default "disabled" .Values.migrationStandby) "disabled" -}}
{{- if or $service $standby -}}
{{- $source := dig "spec" "selector" "app" "" $service -}}
{{- if or (not (has $source (list "api" "api-standby"))) (ne (len $service.spec.selector) 1) -}}
{{- fail "expected an existing API Service with one known selector (use --dry-run=server for previews)" -}}
{{- end -}}
{{- if and (eq $source "api-standby") (not $standby) -}}
{{- fail "switch back to the primary with migrationStandby=warm before removing the standby" -}}
{{- end -}}
{{- if $standby -}}
{{- $target := ternary "api-standby" "api" (eq .Values.migrationStandby "serving") -}}
{{- $dep := lookup "apps/v1" "Deployment" .Release.Namespace $target -}}
{{- if and (eq $source "api") (eq $target "api-standby") -}}
{{- $primary := lookup "apps/v1" "Deployment" .Release.Namespace "api" -}}
{{- if or (not $primary) (not (hasKey (first $primary.spec.template.spec.containers) "readinessProbe")) -}}
{{- fail "the primary API must already have readiness before switching to the standby" -}}
{{- end -}}
{{- end -}}
{{- if or (not $dep) $dep.metadata.deletionTimestamp
          (ne (index $dep.metadata.annotations "meta.helm.sh/release-name") .Release.Name)
          (ne (index $dep.metadata.annotations "meta.helm.sh/release-namespace") .Release.Namespace)
          (ne $dep.spec.template.metadata.labels.app $target) (ne (int $dep.spec.replicas) 1)
          (ne (len $dep.spec.template.spec.containers) 1)
          (ne (int $dep.status.observedGeneration) (int $dep.metadata.generation))
          (ne (int $dep.status.updatedReplicas) 1) (ne (int $dep.status.replicas) 1)
          (ne (int $dep.status.readyReplicas) 1) (ne (int $dep.status.availableReplicas) 1) -}}
{{- fail (printf "%s must already be owned by this release, ready and available" $target) -}}
{{- end -}}
{{- $container := first $dep.spec.template.spec.containers -}}
{{- if ne $container.image (printf "%s:%s" .Values.image.repository .Values.image.tag) -}}
{{- fail "the selected API image must stay pinned throughout the handoff" -}}
{{- end -}}
{{- if or (ne (dig "readinessProbe" "httpGet" "path" "" $container) "/latest/")
          (ne (int $dep.spec.minReadySeconds) 10)
          (ne (int (dig "lifecycle" "preStop" "sleep" "seconds" 0 $container)) 10) -}}
{{- fail "the selected API must already have its rollout protections" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end }}
