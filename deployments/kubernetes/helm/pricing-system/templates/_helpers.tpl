{{- define "pricing.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "pricing.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s" (include "pricing.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{/* service-scoped resource name: <release-chart>-<service> */}}
{{- define "pricing.svcname" -}}
{{- printf "%s-%s" (include "pricing.fullname" .root) .name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "pricing.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
app.kubernetes.io/name: {{ include "pricing.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
pricing-system/region: {{ .Values.global.region | quote }}
{{- end -}}

{{/* selector labels for one service: call with (dict "root" $ "name" $name) */}}
{{- define "pricing.selector" -}}
app.kubernetes.io/name: {{ include "pricing.name" .root }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .name }}
{{- end -}}

{{- define "pricing.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "pricing.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "pricing.image" -}}
{{- printf "%s:%s" .Values.image.repository (default .Chart.AppVersion .Values.image.tag) -}}
{{- end -}}

{{/* cost-allocation labels (issue #25): OpenCost / Kubecost and the cloud bill (via the
     EKS "split cost allocation" tags) aggregate spend by these. Call with (dict "root" $ "team" $team) */}}
{{- define "pricing.costLabels" -}}
pricing-system/cost-center: {{ .root.Values.global.costCenter | quote }}
pricing-system/team: {{ .team | default "platform" | quote }}
pricing-system/environment: {{ .root.Values.global.environment | quote }}
{{- end -}}
