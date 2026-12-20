{{- define "kernelci-pipeline.labels" -}}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: kernelci
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | quote }}
{{- end }}
{{- define "kernelci-pipeline.configMapName" -}}
{{- coalesce .Values.pipelineConfig.existingConfigMap .Values.pipelineConfig.managedConfigMap "pipeline-configmap" -}}
{{- end }}

{{- define "kernelci-pipeline.configMounts" -}}
- {name: config-volume, mountPath: /config}
{{- if dig "mountAtWorkdir" true .Values.pipelineConfig }}
- {name: config-volume, mountPath: /home/kernelci/config}
{{- end }}
{{- end }}

{{- define "kernelci-pipeline.waitForApi" -}}
- name: wait-for-api
  image: {{ .Values.waitForApi.image | quote }}
  command:
    - sh
    - -c
    - 'until curl --fail --silent --output /dev/null -- "$1"; do echo "Waiting for API endpoint..."; sleep 5; done'
    - wait-for-api
    - {{ required "waitForApi.url is required" .Values.waitForApi.url | quote }}
{{- end }}
