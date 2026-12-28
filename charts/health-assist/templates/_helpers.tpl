{{- define "ha.name" -}}
{{- if contains .Chart.Name .Release.Name }}{{ .Release.Name | trunc 40 | trimSuffix "-" }}{{ else }}{{ printf "%s-%s" .Release.Name .Chart.Name | trunc 40 | trimSuffix "-" }}{{ end }}
{{- end }}

{{- define "ha.selector" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "ha.labels" -}}
{{ include "ha.selector" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end }}

{{- define "ha.image" -}}
{{ required "image.repository is required" .Values.image.repository }}:{{ required "image.tag is required" .Values.image.tag }}
{{- end }}

{{/* Pod settings shared by every workload: no API token, unprivileged. Argument: the uid/gid. */}}
{{- define "ha.podSecurity" -}}
automountServiceAccountToken: false
enableServiceLinks: false
securityContext:
  runAsNonRoot: true
  runAsUser: {{ . }}
  runAsGroup: {{ . }}
  fsGroup: {{ . }}
  fsGroupChangePolicy: OnRootMismatch
  seccompProfile: { type: RuntimeDefault }
{{- end }}

{{- define "ha.containerSecurity" -}}
securityContext:
  allowPrivilegeEscalation: false
  readOnlyRootFilesystem: true
  capabilities: { drop: [ALL] }
{{- end }}

{{- define "ha.dbEnv" -}}
- { name: HEALTH_DB_HOST, value: {{ include "ha.name" . }}-postgres }
- { name: HEALTH_DB_PORT, value: "5432" }
- { name: HEALTH_DB_NAME, value: health }
- { name: HEALTH_LOG_LEVEL, value: {{ .Values.logLevel | quote }} }
{{- end }}

{{/* A volume with only the named secret files. Arguments: root, volume name, keys. */}}
{{- define "ha.secretVolume" -}}
- name: {{ .name }}
  secret:
    secretName: {{ required "existingSecret is required" .root.Values.existingSecret }}
    defaultMode: 0440
    items:
      {{- range .keys }}
      - { key: {{ . }}, path: {{ . }} }
      {{- end }}
{{- end }}
