{{/*
Expand the name of the chart.
*/}}
{{- define "mychart.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "mychart.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "mychart.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "mychart.labels" -}}
helm.sh/chart: {{ include "mychart.chart" . }}
{{ include "mychart.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "mychart.selectorLabels" -}}
app.kubernetes.io/name: {{ include "mychart.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "mychart.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "mychart.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/* Mongo 節點數:replica set 用 members,單節點模式固定 1。 */}}
{{- define "chatbot.mongoMembers" -}}
{{- if .Values.mongo.replicaSet.enabled }}{{ int .Values.mongo.replicaSet.members }}{{ else }}1{{ end }}
{{- end }}

{{/* 第 i 個 Mongo 節點的固定位址。用法:include "chatbot.mongoMember" (dict "i" 0 "root" $) */}}
{{- define "chatbot.mongoMember" -}}
mongo-{{ .i }}.mongo.{{ .root.Release.Namespace }}.svc.cluster.local:27017
{{- end }}

{{/* backend 的 MONGO_HOST:replica set 列出所有節點(driver 自己找 primary),單節點就是 service 名稱。 */}}
{{- define "chatbot.mongoHosts" -}}
{{- if .Values.mongo.replicaSet.enabled -}}
{{- range $i := until (int .Values.mongo.replicaSet.members) }}{{ if $i }},{{ end }}{{ include "chatbot.mongoMember" (dict "i" $i "root" $) }}{{ end }}
{{- else -}}
mongo
{{- end -}}
{{- end }}

{{/* mongodump / mongorestore / mongosh 的 --host:replica set 要寫成 rs0/h1,h2,h3,工具才會自己連到 primary。 */}}
{{- define "chatbot.mongoToolsHost" -}}
{{- if .Values.mongo.replicaSet.enabled }}{{ .Values.mongo.replicaSet.name }}/{{ include "chatbot.mongoHosts" . }}{{ else }}localhost:27017{{ end }}
{{- end }}
