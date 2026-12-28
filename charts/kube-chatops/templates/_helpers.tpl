{{- define "kc.fullname" -}}
{{- if contains "kube-chatops" .Release.Name }}{{ .Release.Name | trunc 40 | trimSuffix "-" }}{{ else }}{{ printf "%s-kube-chatops" .Release.Name | trunc 40 | trimSuffix "-" }}{{ end }}
{{- end }}

{{/* 부품 이름: (list $ "agent") */}}
{{- define "kc.name" -}}{{ include "kc.fullname" (index . 0) }}-{{ index . 1 }}{{- end }}

{{- define "kc.selector" -}}
app.kubernetes.io/name: {{ index . 1 }}
app.kubernetes.io/instance: {{ (index . 0).Release.Name }}
{{- end }}

{{- define "kc.labels" -}}
{{ include "kc.selector" . }}
app.kubernetes.io/part-of: kube-chatops
app.kubernetes.io/version: {{ (index . 0).Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ (index . 0).Release.Service }}
helm.sh/chart: {{ (index . 0).Chart.Name }}-{{ (index . 0).Chart.Version }}
{{- end }}

{{- define "kc.image" -}}
{{- $v := (index . 0).Values.image -}}
{{ $v.registry }}/{{ index . 1 }}:{{ $v.tag | default (printf "v%s" (index . 0).Chart.AppVersion) }}
{{- end }}

{{- define "kc.secret" -}}{{ .Values.secrets.existingSecret | default (printf "%s-secrets" (include "kc.fullname" .)) }}{{- end }}

{{/* env 한 줄: (list $ "환경 변수" "Secret 키" optional?) */}}
{{- define "kc.secretEnv" -}}
- name: {{ index . 1 }}
  valueFrom: { secretKeyRef: { name: {{ include "kc.secret" (index . 0) }}, key: {{ index . 2 }}{{ if gt (len .) 3 }}, optional: true{{ end }} } }
{{- end }}

{{- define "kc.pgHost" -}}
{{- if .Values.postgresql.enabled }}{{ include "kc.name" (list . "postgres") }}{{ else }}{{ required "postgresql.enabled 가 false 면 postgresql.externalHost 를 정하세요" .Values.postgresql.externalHost }}{{ end }}
{{- end }}
{{- define "kc.pgPort" -}}{{ if .Values.postgresql.enabled }}5432{{ else }}{{ .Values.postgresql.externalPort }}{{ end }}{{- end }}

{{- define "kc.podSecurity" -}}
runAsNonRoot: true
runAsUser: {{ . }}
runAsGroup: {{ . }}
fsGroup: {{ . }}
seccompProfile: { type: RuntimeDefault }
{{- end }}

{{- define "kc.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: { drop: [ALL] }
{{- end }}

{{- define "kc.scheduling" -}}
{{- with .Values.imagePullSecrets }}
imagePullSecrets: {{ toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.nodeSelector }}
nodeSelector: {{ toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.tolerations }}
tolerations: {{ toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.affinity }}
affinity: {{ toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{/* 비밀 값이 바뀌면 파드를 다시 띄운다 */}}
{{- define "kc.secretChecksum" -}}
{{- if not .Values.secrets.existingSecret }}
checksum/secret-values: {{ toJson .Values.secrets | sha256sum }}
{{- end }}
{{- end }}

{{/* 적은 목록에 demo 를 켰을 때의 네임스페이스를 더한다 (쉼표로 이음): (list $ 목록) */}}
{{- define "kc.withDemo" -}}
{{- $l := index . 1 }}{{ if (index . 0).Values.demo.enabled }}{{ $l = append $l (index . 0).Values.demo.namespace }}{{ end }}{{ join "," (uniq $l) }}
{{- end }}
{{/* 아무것도 적지 않으면 설치한 네임스페이스를 본다 */}}
{{- define "kc.namespaces" -}}{{ include "kc.withDemo" (list . .Values.observe.namespaces) | default .Release.Namespace }}{{- end }}
{{- define "kc.defaultNamespace" -}}{{ .Values.observe.defaultNamespace | default (first (splitList "," (include "kc.namespaces" .))) }}{{- end }}

{{/* 주소를 적지 않으면 monitoringNamespace 에서 흔한 이름의 Service 를 찾는다. 없거나 helm template 이면 빈 값 */}}
{{- define "kc.findService" -}}
{{- $ := index . 0 }}{{ $ns := $.Values.networkPolicy.monitoringNamespace }}{{ $url := "" -}}
{{- if $.Values.observe.autodetect }}{{ range $c := index . 1 }}{{ if not $url }}
{{- $svc := lookup "v1" "Service" $ns (index $c 0) }}{{ if $svc }}{{ $url = printf "http://%s.%s.svc:%d" (index $c 0) $ns (index $c 1) }}{{ end }}
{{- end }}{{ end }}{{ end }}{{ $url -}}
{{- end }}
{{- define "kc.prometheusUrl" -}}{{ .Values.observe.prometheusUrl | default (include "kc.findService" (list . (list (list "prometheus-operated" 9090) (list "prometheus-server" 80) (list "prometheus" 9090)))) }}{{- end }}
{{- define "kc.lokiUrl" -}}{{ .Values.observe.lokiUrl | default (include "kc.findService" (list . (list (list "loki-gateway" 80) (list "loki" 3100)))) }}{{- end }}

{{/* 자리표시자를 채운 워크플로 JSON: (list $ 파일경로).
   끈 기능의 주소도 비우지 않는다. n8n 은 주소가 빈 노드가 있으면 그 워크플로와, 그것을 부르는 WF-01 까지 게시하지 않는다 */}}
{{- define "kc.workflow" -}}
{{- $ := index . 0 -}}
{{- $roles := list -}}
{{- range $.Values.slack.operators }}{{ $roles = append $roles (printf "%s=operator" .) }}{{ end -}}
{{- range $.Values.slack.viewers }}{{ $roles = append $roles (printf "%s=viewer" .) }}{{ end -}}
{{- $.Files.Get (index . 1)
  | replace "__KC_AGENT_URL__" (printf "http://%s:8080" (include "kc.name" (list $ "agent")))
  | replace "__KC_GATEWAY_URL__" (printf "http://%s:8080" (include "kc.name" (list $ "gateway")))
  | replace "__KC_KUBESCOPE_UI__" (trimSuffix "/" $.Values.kubescope.url)
  | replace "__KC_VIEW__" (ternary "KubeScope" "클러스터" (ne $.Values.kubescope.url ""))
  | replace "__KC_ROLES__" (join "," $roles)
  | replace "__KC_ALERT_NAMESPACES__" (ternary (include "kc.withDemo" (list $ $.Values.alerts.namespaces)) "" (gt (len $.Values.alerts.namespaces) 0))
  | replace "__KC_MLOPS__" "off"
  | replace "__KC_MLFLOW_URL__" "http://mlops-off.invalid"
  | replace "__KC_MLFLOW_UI__" ""
  | replace "__KC_MODEL_PREDICT_URL__" "http://mlops-off.invalid" -}}
{{- end }}

{{- define "kc.service" -}}
{{- $ := index . 0 }}{{ $c := index . 1 -}}
apiVersion: v1
kind: Service
metadata:
  name: {{ include "kc.name" . }}
  namespace: {{ $.Release.Namespace }}
  labels: {{ include "kc.labels" . | nindent 4 }}
spec:
  selector: {{ include "kc.selector" . | nindent 4 }}
  ports:
    - { name: http, port: 8080, targetPort: http }
    - { name: metrics, port: 9090, targetPort: metrics }
{{- end }}

{{- define "kc.from" -}}{{ toJson (dict "podSelector" (dict "matchLabels" (fromYaml (include "kc.selector" .)))) }}{{ end }}

{{- define "kc.n8nDb" -}}
- { name: DB_TYPE, value: postgresdb }
- { name: DB_POSTGRESDB_HOST, value: {{ include "kc.pgHost" . }} }
- { name: DB_POSTGRESDB_PORT, value: {{ include "kc.pgPort" . | quote }} }
- { name: DB_POSTGRESDB_DATABASE, value: n8n }
- { name: DB_POSTGRESDB_USER, value: n8n }
{{ include "kc.secretEnv" (list . "DB_POSTGRESDB_PASSWORD" "N8N_DB_PASSWORD") }}
{{ include "kc.secretEnv" (list . "N8N_ENCRYPTION_KEY" "N8N_ENCRYPTION_KEY") }}
- { name: N8N_DIAGNOSTICS_ENABLED, value: "false" }
{{- if .Values.actions.namespaces }}
- { name: ACTIONS_SERVICE_ACCOUNT, value: {{ include "kc.name" (list . "actions") }} }
- name: POD_NAMESPACE
  valueFrom: { fieldRef: { fieldPath: metadata.namespace } }
{{- end }}
{{- end }}

{{/* DB 가 뜰 때까지 기다린다. 처음 설치할 때 파드가 여러 번 재시작하지 않게.
   -U 가 없으면 이미지에 없는 사용자 번호에서 pg_isready 가 시도도 하지 않고 끝난다 */}}
{{- define "kc.waitDb" -}}
- name: wait-db
  image: {{ .Values.postgresql.image }}
  command: [sh, -c, 'until pg_isready -q -t 3 -U postgres -h "$0" -p "$1"; do echo "DB 를 기다립니다: $0:$1"; sleep 2; done', {{ include "kc.pgHost" . | quote }}, {{ include "kc.pgPort" . | quote }}]
  resources: { requests: { cpu: 5m, memory: 16Mi }, limits: { memory: 64Mi } }
  securityContext: {{ include "kc.containerSecurity" . | nindent 4 }}
{{- end }}
