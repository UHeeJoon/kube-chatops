"""n8n 워크플로 JSON 생성기.

n8n 화면에서 만든 워크플로는 내보내기 JSON 이 길고 diff 를 읽기 어렵다. 그래서 흐름을 여기 코드로 적고
`python3 n8n/build_workflows.py` 로 `n8n/workflows/*.json` 을 만든다. 배포 저장소가 이 JSON 을 ConfigMap 으로
가져가고, n8n 파드가 시작할 때 init 컨테이너가 import 한다 (ID 가 고정이라 다시 import 하면 덮어쓴다).

- WF-01 intake: chat-gateway 이벤트 → 권한 확인 → agent /route → 조사(WF-02) 또는 바로 답장
- WF-02 investigate: WF-01 또는 Alertmanager → (보안 알림이면 먼저 파드 격리) → agent /investigate → 스레드에 보고서
- WF-03 actions: Slack 조치 버튼 → operator 확인 → 실행 (위험 세션 격리, 격리 파드 삭제, 재시작, 증설·롤백 커밋)
- WF-06 policy: 정책 제안 학습의 제안 카드 → 승인(operator) → 저장소 연결(policy, workloads)에 브랜치와 PR, 무시는 다시 제안하지 않음
- WF-04 mlops: 학습 결과 카드(Argo onExit → webhook), 모델 상태, 재학습 버튼, 승격 버튼 → 배포 저장소 커밋 → 반영 확인 → champion
- WF-99 audit: 각 흐름의 결과와 오류를 chat-gateway /audit 로 → Loki
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

OUT = Path(__file__).parent / "workflows"
NS = uuid.UUID("6f1c9d2e-8a4b-4c3d-9e5f-0a1b2c3d4e5f")

# 설치마다 다른 값은 자리표시자로 둔다. Helm 차트가 설치할 때 채우고, 차트를 쓰지 않으면 `python3 n8n/render.py` 로 채운다.
# 값에는 JSON 문자열을 깨는 글자(따옴표, 역슬래시, 줄바꿈)를 쓸 수 없다 (render.py 와 차트가 검사한다).
AGENT = "__KC_AGENT_URL__"
GATEWAY = "__KC_GATEWAY_URL__"
MLFLOW = "__KC_MLFLOW_URL__"
MLFLOW_UI = "__KC_MLFLOW_UI__"
KUBESCOPE_UI = "__KC_KUBESCOPE_UI__"  # 알림 글의 [KubeScope 에서 보기] 버튼 (파드는 /inspect/<uid>). 비면 버튼을 붙이지 않는다
MODEL_PREDICT = "__KC_MODEL_PREDICT_URL__"
MLOPS = "__KC_MLOPS__"  # on 이면 재학습·승격(WF-04)을 받는다
VIEW = "__KC_VIEW__"  # 사람이 상태를 보러 갈 곳 ("KubeScope" 또는 "클러스터")
K8S = "https://kubernetes.default.svc"  # CA 는 n8n 의 NODE_EXTRA_CA_CERTS (kube-root-ca.crt)
# GitHub 는 chat-gateway 의 저장소 연결을 거친다 (services/chat-gateway/app/repos.py). 저장소 이름·경로·인증은 거기 설정에 있고 여기에는 연결 이름만 있다.
#   model: 서빙 모델 파일 하나, workloads: 워크로드 매니페스트, policy: 학습한 차단 정책 파일 하나
REPOS = f"{GATEWAY}/repos"
GITHUB_FILE = f"{REPOS}/model/github/contents/@file"
MODEL_NAME = "demo-anomaly"

# 자격 증명 ID 는 init 컨테이너가 Secret 으로 만드는 것과 같아야 한다 (배포 저장소 aiops/n8n)
CRED = {
    "agent": {"id": "kcagentapi000001", "name": "agent API"},
    "gateway": {"id": "kcgatewayapi0001", "name": "chat-gateway API"},
    "hook_chat": {"id": "kchookchat000001", "name": "webhook: chat-gateway"},
    "hook_alert": {"id": "kchookalert00001", "name": "webhook: alertmanager"},
    "hook_mlops": {"id": "kchookmlops00001", "name": "webhook: 학습 파이프라인"},
    "k8s": {"id": "kck8smlops000001", "name": "kubernetes: mlops 워크플로 제출"},
    "k8s_actions": {"id": "kck8sactions0001", "name": "kubernetes: demo 보안 조치"},
}
WF = {"intake": "kcwf01intake0001", "investigate": "kcwf02investig01", "actions": "kcwf03actions001", "mlops": "kcwf04mlops00001",
      "policy": "kcwf06policy0001", "quarantine": "kcwf05quaran0001", "fix": "kcwf07fixloop001", "audit": "kcwf99audit00001"}
QUARANTINE_LABEL = "security.kube-chatops/quarantine"  # 이 라벨이 붙은 파드는 demo/security 의 CiliumNetworkPolicy 가 모든 통신을 막는다
GUARD_LABEL = "kube-chatops.io/runtime-guard"  # 보호 라벨 (enforce | audit). 사람이 누르는 격리 버튼은 이 라벨이 있는 파드만

# Slack 사용자 ID → 역할. viewer: 조사와 조회, operator: viewer + 조치 승인.
# 목록에 없는 사용자의 요청은 거절하고 감사 로그만 남긴다. 값은 "U0123ABCD=operator,U0456EFGH=viewer" 모양.
ROLES = "__KC_ROLES__"

# 사람이 읽는 알림의 공통 틀 (docs: 알림 메시지 개선, 12-10).
#   ① 머리 한 줄: 상태 아이콘 + 한국어 종류 + 무슨 일 (대상)  ② 할 일 ("할 일 없음" 도 적는다)
#   ③ 근거 2~4개: 이름 / 지금 값 / 비교 값  ④ 버튼  ⑤ 꼬리: 영어 식별자·ID·시각은 작게 맨 끝
# 영어 식별자는 사전으로 한국어 이름을 붙이고, 숫자에는 단위·비교 대상을, 시각은 KST "12월 10일 14:22" 한 형식으로 쓴다.
# 세부(지표 전부, 근거, 명령어)는 본문에 넣지 않고 스레드 댓글(followup)로 내린다.
FMT = r"""
const SEV = { critical: [':red_circle:', '장애'], warning: [':large_orange_circle:', '경고'], resolved: [':large_green_circle:', '해소'],
  info: [':large_blue_circle:', '알림'], none: [':white_circle:', '참고'] };
// 보안 알림(category=security)은 서비스 장애가 아니라 공격 정황이라 단어를 따로 쓴다
const SEC = { critical: [':red_circle:', '공격 의심'], warning: [':large_orange_circle:', '보안 경고'] };
const KO = {
  kind: { latency: '지연', error: '오류', leak: '메모리 누수', memory: '메모리', traffic_drop: '트래픽 급감' },
  action: { restart: '재시작', rollback: '되돌리기', scale: '1대 늘리기', quarantine: '격리', enforce_guard: '보호 켜기',
    block_policy: '차단 정책', mark_normal: '정상으로 표시', retrain: '재학습', delete_pod: '격리 파드 지우기' },
  role: { operator: '운영자', viewer: '보기 전용' },
};
const ko = (group, key) => KO[group]?.[key] ?? String(key ?? '');
const has = v => v !== null && v !== undefined && v !== '';
const sev = s => SEV[s] ?? SEV.warning;
const pad = n => String(n).padStart(2, '0');
// KST "12월 10일 14:22". withDate=false 면 "14:22"
function kst(t, withDate = true) {
  const d = new Date(t ?? Date.now());
  if (isNaN(d)) return String(t ?? '');
  const k = new Date(d.getTime() + 9 * 3600e3);
  const hm = `${pad(k.getUTCHours())}:${pad(k.getUTCMinutes())}`;
  return withDate ? `${k.getUTCMonth() + 1}월 ${k.getUTCDate()}일 ${hm}` : hm;
}
const pctOf = v => has(v) ? `${Math.round(Number(v) * 100)}%` : '-';
const mins = v => has(v) ? `${Number(v) % 1 ? Number(v).toFixed(1) : Number(v)}분` : '-';
const sec = t => ({ type: 'section', text: { type: 'mrkdwn', text: String(t).slice(0, 2900) } });
const ctx = t => ({ type: 'context', elements: [{ type: 'mrkdwn', text: String(t).slice(0, 2900) }] });
// 머리 한 줄 전체를 굵게: ':large_blue_circle: *알림 · 무슨 일*'. 안의 * 는 굵게를 끊으므로 비슷한 글자로 바꾼다.
// 첫 블록이 상태 아이콘으로 시작하면 chat-gateway 가 나머지 블록에 같은 색 띠를 붙인다 (services/chat-gateway/app/layout.py).
const bold = t => String(t ?? '').replace(/\*/g, '∗');
const headLine = (icon, label, what) => `${icon} *${bold(label)} · ${bold(what)}*`;
const head = (s, what) => sec(headLine(sev(s)[0], sev(s)[1], what));
// 근거 칸: value 어노테이션을 줄바꿈이나 " | " 로 나눈 "이름: 값 (비교)" 여러 개 → [[이름, 값]] (최대 4개).
// 이름이 없거나 시각("18:17")처럼 보이면 "지금 값". 플랫폼 알림(chat-gateway alerts.value_fields)과 같은 규칙.
const valueFields = v => String(v ?? '').split(/\n| \| /).map(x => x.replace(/\s+/g, ' ').trim()).filter(Boolean)
  .map(x => { const m = /^([^:：\d][^:：]{0,19})[:：]\s+(.+)$/.exec(x); return m ? [m[1].trim(), m[2].trim()] : ['지금 값', x]; }).slice(0, 4);
// 링크 버튼 (누르면 주소만 열린다. action_id 는 Slack 이 요구해서 둔다)
// 주소가 없으면(화면을 연결하지 않은 설치) null. 버튼이 하나도 없는 줄은 Slack 이 거절하므로 actionsRow 가 줄째로 뺀다
const urlBtn = (id, label, url) => /^https?:\/\//.test(String(url ?? '')) ? { type: 'button', action_id: id, url, text: { type: 'plain_text', text: label } } : null;
const actionsRow = list => { const elements = list.filter(Boolean); return elements.length ? { type: 'actions', elements } : null; };
// 할 일. 비어 있으면 "할 일 없음" + 이유
const todo = (t, none) => sec(t ? `*할 일:* ${t}` : `*할 일 없음.* ${none ?? ''}`.trim());
// 근거 칸: [[이름, 값, 비교], ...] → 두 칸짜리 필드 (최대 10개)
const fields = rows => ({ type: 'section', fields: rows.filter(Boolean).slice(0, 10).map(([k, v, c]) =>
  ({ type: 'mrkdwn', text: `*${k}*\n${v}${has(c) ? `   _${c}_` : ''}`.slice(0, 1900) })) });
"""


def nid(wf: str, name: str) -> str:
    return str(uuid.uuid5(NS, f"{wf}/{name}"))


def node(wf: str, name: str, type_: str, version: float, pos: tuple[int, int], params: dict, **extra) -> dict:
    n = {"id": nid(wf, name), "name": name, "type": type_, "typeVersion": version, "position": list(pos), "parameters": params}
    n.update(extra)
    return n


def http(wf: str, name: str, pos, method: str, url: str, body: str | None, cred: str | None, timeout_ms: int = 30000,
         headers: dict[str, str] | None = None) -> dict:
    """HTTP 호출. 응답 코드가 2xx 가 아니어도 멈추지 않고 {statusCode, body} 로 넘겨 다음 노드가 판단한다.

    body 가 None 이면 본문 없이(GET), cred 가 None 이면 인증 없이(클러스터 안 MLflow, 예측 서버) 부른다.
    """
    params: dict = {"method": method, "url": url}
    if cred:
        params |= {"authentication": "genericCredentialType", "genericAuthType": "httpHeaderAuth"}
    if headers:
        params |= {"sendHeaders": True, "headerParameters": {"parameters": [{"name": k, "value": v} for k, v in headers.items()]}}
    if body is not None:
        params |= {"sendBody": True, "specifyBody": "json", "jsonBody": body}
    params["options"] = {"timeout": timeout_ms, "response": {"response": {"fullResponse": True, "neverError": True}}}
    extra = {"credentials": {"httpHeaderAuth": CRED[cred]}} if cred else {}
    return node(wf, name, "n8n-nodes-base.httpRequest", 4.2, pos, params, **extra)


def code(wf: str, name: str, pos, js: str) -> dict:
    return node(wf, name, "n8n-nodes-base.code", 2, pos, {"jsCode": js.strip()})


def if_true(wf: str, name: str, pos, expr: str) -> dict:
    return node(
        wf, name, "n8n-nodes-base.if", 2.2, pos,
        {
            "conditions": {
                "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "loose", "version": 2},
                "conditions": [{"id": nid(wf, name + "/c"), "leftValue": expr, "rightValue": "",
                                "operator": {"type": "boolean", "operation": "true", "singleValue": True}}],
                "combinator": "and",
            },
            "options": {},
        },
    )


def call_audit(wf: str, name: str, pos) -> dict:
    return node(
        wf, name, "n8n-nodes-base.executeWorkflow", 1.2, pos,
        {"workflowId": {"__rl": True, "value": WF["audit"], "mode": "id"}, "options": {"waitForSubWorkflow": False}},
    )


def webhook(wf: str, name: str, pos, path: str, cred: str, respond: str = "onReceived") -> dict:
    """respond="lastNode" 면 흐름이 끝난 뒤에 답한다. 흐름이 실패하면 500 을 주므로 보낸 쪽이 다시 보낼 수 있다."""
    return node(
        wf, name, "n8n-nodes-base.webhook", 2, pos,
        {"httpMethod": "POST", "path": path, "authentication": "headerAuth", "responseMode": respond, "options": {}},
        credentials={"httpHeaderAuth": CRED[cred]},
        webhookId=nid(wf, name + "/hook"),
    )


def links(*pairs) -> dict:
    """(from, to) 또는 (from, to, from 의 출력 번호). IF 는 0 = 참, 1 = 거짓."""
    out: dict = {}
    for p in pairs:
        src, dst, idx = (*p, 0) if len(p) == 2 else p
        conns = out.setdefault(src, {"main": []})["main"]
        while len(conns) <= idx:
            conns.append([])
        conns[idx].append({"node": dst, "type": "main", "index": 0})
    return out


def workflow(wid: str, name: str, nodes: list, connections: dict, error_wf: bool = True) -> dict:
    settings = {"executionOrder": "v1", "saveDataSuccessExecution": "all", "saveDataErrorExecution": "all"}
    if error_wf:
        settings["errorWorkflow"] = WF["audit"]
    return {"id": wid, "name": name, "active": True, "nodes": nodes, "connections": connections,
            "settings": settings, "pinData": {}, "tags": []}


# ---------------- WF-01 intake ----------------
W = WF["intake"]
PREPARE = f"""
// chat-gateway 가 보낸 공통 이벤트 JSON (body). 권한을 확인하고 다음 단계를 정한다.
const ROLES = new Map('{ROLES}'.split(',').map(x => x.split('=').map(v => v.trim())).filter(([id, r]) => id && ['operator', 'viewer'].includes(r)));
const MLOPS = '{MLOPS}' === 'on';
const ev = $json.body ?? {{}};
// KubeScope 에서 온 것은 KubeScope 가 사람과 권한을 확인했다 (chat-gateway 만 이 webhook 을 부른다).
// 질문(channel.ask)은 viewer, 채널에서 누른 조치 버튼(channel.act)은 operator. 버튼은 Slack 과 같은 WF-03/04 규칙으로 처리한다.
const role = ev.platform === 'kubescope' ? (ev.type === 'button_click' && ev.kubescope_role === 'operator' ? 'operator' : 'viewer') : (ROLES.get(ev.user_id) ?? 'none');
let mode = 'route', reply = '';
if (role === 'none') {{
  mode = 'reply';
  reply = `권한이 없습니다. 운영자에게 사용자 ID \\`${{ev.user_id}}\\` 등록을 요청하세요.`;
}} else if (ev.type === 'button_click' && String(ev.action?.id ?? '').startsWith('mlops_') && !MLOPS) {{
  mode = 'reply';
  reply = '이 설치에서는 모델 재학습과 승격을 켜지 않았습니다.';
}} else if (ev.type === 'button_click' && String(ev.action?.id ?? '').startsWith('mlops_')) {{
  mode = 'mlops';  // 재학습·승격 버튼 → WF-04 (역할 확인은 WF-04 가 한다)
}} else if (ev.type === 'button_click' && String(ev.action?.id ?? '').startsWith('policy_')) {{
  mode = 'policy';  // 정책 제안 승인·무시 버튼 → WF-06 (역할 확인은 WF-06 이 한다)
}} else if (ev.type === 'button_click' && /^(fix_make$|fix_request$|act_fix_)/.test(String(ev.action?.id ?? ''))) {{
  mode = 'fix';  // 수정안 만들기·KubeScope 화면의 수정안 요청·진행 글 버튼 → WF-07 (역할 확인은 WF-07 이 한다)
}} else if (ev.type === 'button_click' && /^(sec|act)_/.test(String(ev.action?.id ?? ''))) {{
  mode = 'security';  // 조치 버튼(격리 파드 삭제, 재시작·롤백·증설 승인) → WF-03 (역할 확인은 WF-03 가 한다)
}} else if (ev.type === 'button_click') {{
  mode = 'reply';
  reply = '승인 버튼 처리는 아직 준비 중입니다.';
}} else if ((t => t.length <= 20 && /^(사건|보고서|incidents?)(\\s|$)/i.test(t) && (/목록|기록|list|\\d/i.test(t) || /^\\S+$/.test(t)))((ev.text ?? '').trim())) {{
  // "사건 목록", "사건 목록 조회", "사건 12 보여줘" 처럼 뒤에 말이 붙거나 오타가 있어도 조회로 본다 (짧은 글만)
  mode = 'incident';  // 사건 기록 조회 (agent DB, LLM 을 부르지 않는다)
}} else if (!(ev.text ?? '').trim()) {{
  mode = 'reply';
  reply = '무엇을 도와드릴까요? 예: "주문 조회가 느려졌어요, 원인 확인해줘"';
}}
return [{{ json: {{ ...ev, role, mode, reply, started_at: Date.now() }} }}];
"""
DECIDE = """
// /route 결과로 다음 단계를 정한다. investigate → 조사 보고서, query → 짧은 답(answer 모드). 나머지는 바로 답장.
const ev = $('준비').item.json;
const res = $json;
let next = 'reply', reply = '', intent = 'error', mode = 'investigate';
if (res.statusCode === 200) {
  intent = res.body.intent;
  if (intent === 'investigate' || intent === 'query') next = 'investigate';
  if (intent === 'query') mode = 'answer';
  else if (intent === 'mlops' && '__KC_MLOPS__' !== 'on') reply = '이 설치에서는 모델 재학습과 승격을 켜지 않았습니다.';
  else if (intent === 'mlops') next = 'mlops';
  else if (intent === 'action_request') reply = '조치는 조사 보고서에 붙는 승인 버튼으로만 실행합니다 (말로 요청한 조치는 실행하지 않습니다). 먼저 무엇이 문제인지 물어봐 주세요. 예: 주문 API 파드가 왜 재시작해?';
  else reply = res.body.reply || '네.';
  if (ev.platform === 'kubescope') {  // KubeScope 에서는 질문만: 조사도 짧은 답으로, 재학습·승격은 Slack 에서
    if (next === 'investigate') mode = 'answer';
    if (next === 'mlops') { next = 'reply'; reply = 'KubeScope 채널에서는 질문만 받습니다. 재학습과 승격은 Slack 에서 해 주세요.'; }
  }
} else if (res.statusCode === 429) {
  reply = '오늘 AI 사용 예산을 다 썼습니다. 내일 다시 시도해 주세요.';
} else {
  reply = `요청을 처리하지 못했습니다 (agent ${res.statusCode ?? '연결 실패'}).`;
}
return [{ json: { ...ev, intent, next, reply, mode, question: ev.text, route_cost: res.body?.usage?.cost_usd ?? 0 } }];
"""
AUDIT_REPLY = """
return [{ json: { flow: 'wf-01-intake', result: $('답장 정리').item.json.result, user_id: $('답장 정리').item.json.user_id,
  role: $('답장 정리').item.json.role, channel_id: $('답장 정리').item.json.channel_id, thread_id: $('답장 정리').item.json.thread_id,
  intent: $('답장 정리').item.json.intent ?? null, slack_status: $json.statusCode, execution_id: $execution.id } }];
"""
# 묻는 사람의 권한을 알면(KubeScope 질문, 계정을 이은 Slack) 그 네임스페이스의 사건만. KubeScope 인데 범위가 없으면 아무것도 보이지 않는다
INCIDENT_URL = """={{ (() => { const m = String($json.text ?? '').match(/\\d+/); const scope = $json.delegation?.scope; const ns = scope || $json.platform === 'kubescope' ? 'namespaces=' + encodeURIComponent((Array.isArray(scope?.namespaces) ? scope.namespaces : []).join(',')) : ''; return 'AGENT_BASE/incidents' + (m ? '/' + m[0] + (ns && '?' + ns) : '?limit=10' + (ns && '&' + ns)); })() }}"""
INCIDENT_REPLY = """
// 사건 목록 또는 사건 하나(마크다운)를 Slack 글로
const ev = $('준비').item.json;
const res = $json;
const kst = t => new Date(t).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
const toSlack = t => String(t ?? '').replace(/\\*\\*(.+?)\\*\\*/g, '*$1*').replace(/^#{1,6}\\s*(.+)$/gm, '*$1*').replace(/^\\s*- /gm, '• ');
let reply;
if (res.statusCode === 404) reply = '그 번호의 사건이 없습니다. `사건 목록` 으로 번호를 확인하세요.';
else if (res.statusCode !== 200) reply = `사건 기록을 읽지 못했습니다 (agent ${res.statusCode ?? '연결 실패'}).`;
else if (res.body.markdown) {
  const md = toSlack(res.body.markdown);
  reply = md.length > 3800 ? md.slice(0, 3800) + '\\n…(길어서 줄임)' : md;
} else {
  const sev = { critical: ':red_circle:', warning: ':large_yellow_circle:', ok: ':large_green_circle:' };
  const rows = (res.body.incidents ?? []).map(i =>
    `${sev[i.severity] ?? ':white_circle:'} *#${i.id}* ${kst(i.opened_at)} · \\`${i.namespace}\\` · ${String(i.title).slice(0, 80)}\\n      ◦ ${(i.alert_names ?? []).join(', ') || 'Slack 질문'} · 조사 ${i.report_count}회 · $${Number(i.cost_usd).toFixed(2)}`);
  reply = rows.length ? `*최근 사건* (자세히: \\`사건 번호\\`)\\n${rows.join('\\n')}` : '기록된 사건이 없습니다.';
}
return [{ json: { ...ev, reply, intent: 'incident' } }];
"""
REPLY_PREP = """
// 두 갈래(권한/형식 답장, /route 답장)에서 온 항목을 같은 모양으로
const it = $json;
const result = it.role === 'none' ? 'denied' : (it.intent ? `reply:${it.intent}` : 'reply');
return [{ json: { ...it, result } }];
"""
intake = workflow(W, "WF-01 intake (Slack 이벤트)", [
    webhook(W, "Slack 이벤트", (0, 300), "chat", "hook_chat"),
    code(W, "준비", (220, 300), PREPARE),
    if_true(W, "분류 필요?", (440, 300), "={{ $json.mode === 'route' }}"),
    if_true(W, "사건 조회?", (660, 800), "={{ $json.mode === 'incident' }}"),
    http(W, "사건 기록", (880, 800), "GET", INCIDENT_URL.replace("AGENT_BASE", AGENT), None, "agent"),
    code(W, "사건 답장", (1100, 800), INCIDENT_REPLY),
    if_true(W, "수정안?", (660, 1000), "={{ $json.mode === 'fix' }}"),
    node(W, "수정안 (WF-07)", "n8n-nodes-base.executeWorkflow", 1.2, (880, 1000),
         {"workflowId": {"__rl": True, "value": WF["fix"], "mode": "id"}, "options": {"waitForSubWorkflow": False}}),
    if_true(W, "보안 조치?", (660, 550), "={{ $json.mode === 'security' }}"),
    node(W, "조치 (WF-03)", "n8n-nodes-base.executeWorkflow", 1.2, (880, 450),
         {"workflowId": {"__rl": True, "value": WF["actions"], "mode": "id"}, "options": {"waitForSubWorkflow": False}}),
    if_true(W, "정책?", (880, 650), "={{ $json.mode === 'policy' }}"),
    node(W, "정책 (WF-06)", "n8n-nodes-base.executeWorkflow", 1.2, (1100, 750),
         {"workflowId": {"__rl": True, "value": WF["policy"], "mode": "id"}, "options": {"waitForSubWorkflow": False}}),
    if_true(W, "MLOps?", (1100, 550), "={{ $json.mode === 'mlops' || $json.next === 'mlops' }}"),
    node(W, "MLOps (WF-04)", "n8n-nodes-base.executeWorkflow", 1.2, (1320, 650),
         {"workflowId": {"__rl": True, "value": WF["mlops"], "mode": "id"}, "options": {"waitForSubWorkflow": False}}),
    http(W, "의도 분류", (660, 200), "POST", f"{AGENT}/route", "={{ JSON.stringify({ text: $json.text, thread_id: `slack-${$('준비').item.json.channel_id}-${$('준비').item.json.thread_id}`, history: typeof $('준비').item.json.thread_history === 'string' ? $('준비').item.json.thread_history.slice(0, 9000) : undefined }) }}", "agent"),
    code(W, "다음 단계", (880, 200), DECIDE),
    if_true(W, "조사?", (1100, 200), "={{ $json.next === 'investigate' }}"),
    node(W, "조사 시작 (WF-02)", "n8n-nodes-base.executeWorkflow", 1.2, (1320, 100),
         {"workflowId": {"__rl": True, "value": WF["investigate"], "mode": "id"}, "options": {"waitForSubWorkflow": False}}),
    code(W, "답장 정리", (1320, 400), REPLY_PREP),
    http(W, "답장", (1540, 400), "POST", f"{GATEWAY}/slack/post",
         "={{ JSON.stringify({ channel: $json.channel_id, thread_ts: $json.thread_id, text: $json.reply }) }}", "gateway"),
    code(W, "감사 기록", (1760, 400), AUDIT_REPLY),
    call_audit(W, "감사 (WF-99)", (1980, 400)),
], links(
    ("Slack 이벤트", "준비"), ("준비", "분류 필요?"),
    ("분류 필요?", "의도 분류", 0), ("분류 필요?", "사건 조회?", 1),
    ("사건 조회?", "사건 기록", 0), ("사건 조회?", "수정안?", 1),
    ("수정안?", "수정안 (WF-07)", 0), ("수정안?", "보안 조치?", 1), ("사건 기록", "사건 답장"), ("사건 답장", "답장 정리"),
    ("보안 조치?", "조치 (WF-03)", 0), ("보안 조치?", "정책?", 1),
    ("정책?", "정책 (WF-06)", 0), ("정책?", "MLOps?", 1),
    ("의도 분류", "다음 단계"), ("다음 단계", "조사?"),
    ("조사?", "조사 시작 (WF-02)", 0), ("조사?", "MLOps?", 1),
    ("MLOps?", "MLOps (WF-04)", 0), ("MLOps?", "답장 정리", 1),
    ("답장 정리", "답장"), ("답장", "감사 기록"), ("감사 기록", "감사 (WF-99)"),
))

# ---------------- WF-02 investigate ----------------
W = WF["investigate"]
ALERT_PREP = FMT + r"""
// Alertmanager webhook (그룹 하나 = 요청 하나). firing 알림만 조사한다.
const g = $json.body ?? {};
// 받을 네임스페이스를 정한 설치에서는 그 밖의 알림을 버린다. namespace 라벨이 없는 알림(노드 등)은 받는다
const ALERT_NS = '__KC_ALERT_NAMESPACES__'.split(',').filter(Boolean);
const firing = (g.alerts ?? []).filter(a => a.status === 'firing' && (!ALERT_NS.length || !a.labels?.namespace || ALERT_NS.includes(a.labels.namespace)));
if (!firing.length) return [];
const a = firing[0];
// 알림의 라벨·주석에는 공격자가 만든 글이 들어올 수 있다 (요청 경로, 파드 이름). Slack 이 해석하는 표기(<!channel>, <@U..>, <주소|글자>)를 뺀다
const plain = v => String(v ?? '').replace(/<[^>]*>/g, ' ').slice(0, 300);
const name = plain(a.labels?.alertname ?? 'alert');
const summary = plain(a.annotations?.summary);
// 글 모양 (시안 공통 규칙): ① 머리(굵게) → ② 영향·할 일 → ③ 근거 칸(value 어노테이션, 시작 시각) → ④ 버튼 → ⑤ 꼬리.
// 머리는 규칙의 title(사람 말 한 줄), 없으면 summary. 알림 이름(영어)은 꼬리로.
const what = plain(a.annotations?.title) || summary || name;
// 사람이 누르는 격리 버튼 (RuntimeSessionCritical). 점수로 자동 격리하지 않고 사람이 조사 결과를 보고 누른다.
// 붙일지는 알림 규칙이 라벨 값(보호 라벨 guard, 시험 파드)과 지표 조회(attack-runner 마지막 실행)만으로 정한 quarantine_offer 가 정한다.
// 모델이나 공격자가 쓴 글로는 붙지 않는다. 값이 정확히 "true" 이고 이름이 쿠버네티스 이름 형식일 때만. 없으면 할 일 줄에 이유 한 마디.
// 누른 뒤 WF-03 이 파드를 다시 조회해 확인한다 (카드는 몇 시간 뒤에도 눌릴 수 있다).
let offerBtn = null, noOffer = '';
if (name === 'RuntimeSessionCritical') {
  const qns = String(a.labels?.namespace ?? ''), qpod = String(a.labels?.pod ?? '');
  const nameOk = /^[a-z0-9-]{1,63}$/.test(qns) && /^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$/.test(qpod);
  const guarded = ['enforce', 'audit'].includes(a.labels?.guard);
  if (a.annotations?.quarantine_offer === 'true' && nameOk && guarded) {
    // 값: 대상과 알림(fingerprint). 감사 기록용으로 위험도·신호 이름도 (규칙이 만든 값만, 모양을 거른다)
    const risk = (/위험도:\s*([01](?:\.\d{1,2})?)\b/.exec(String(a.annotations?.value ?? '')) ?? [])[1] ?? null;
    const reasons = /^[a-z,-]{1,120}$/.test(String(a.labels?.reasons ?? '')) ? a.labels.reasons : '';
    const value = JSON.stringify({ ns: qns, pod: qpod, alert: /^[0-9a-f]{1,32}$/.test(String(a.fingerprint ?? '')) ? a.fingerprint : '', risk, reasons });
    if (value.length <= 300) offerBtn = { type: 'button', style: 'danger', action_id: 'sec_quarantine_pod', value, text: { type: 'plain_text', text: '격리' },
      confirm: { title: { type: 'plain_text', text: '파드 격리' }, confirm: { type: 'plain_text', text: '격리' }, deny: { type: 'plain_text', text: '취소' },
        text: { type: 'mrkdwn', text: `파드 \`${qpod}\` 를 격리합니다. 모든 통신이 끊기고, 같은 앱의 새 파드가 뜹니다. 격리한 파드는 증거로 남습니다.` } } };
    else noOffer = '대상 이름이 길어 격리 버튼 없음';
  } else noOffer = !guarded ? '보호 라벨이 없어 격리 버튼 없음' : !nameOk ? '파드 이름 형식이 아니라 격리 버튼 없음'
    : a.labels?.security_test === 'true' ? '정기 시험 공격 시간이라 격리 버튼 없음' : '격리 버튼 조건을 확인하지 못해 버튼 없음';
}
const todoLine = a.annotations?.action ? `*할 일:* ${plain(a.annotations.action)}${noOffer ? ` (${noOffer})` : ''}` : noOffer ? `*할 일:* 조사 결과 확인 (${noOffer})` : '';
const body = [a.annotations?.impact ? `*영향:* ${plain(a.annotations.impact)}` : '', todoLine].filter(Boolean).join('\n');
const sevKey = String(a.labels?.severity ?? 'warning');
const security = a.labels?.category === 'security';
const [icon, label] = security ? (SEC[sevKey] ?? SEC.warning) : sev(sevKey);
// 같은 문장은 한 줄로. 제목에 이미 파드(이름 끝 조각)가 있으면 앞에 파드 이름을 다시 붙이지 않는다
const lines = [...new Set(firing.slice(0, 5).map(x => {
  const t = plain(x.annotations?.title || x.annotations?.summary);
  const who = plain(x.labels?.pod ?? x.labels?.service ?? x.labels?.namespace);
  const tail = who.split('-').pop();
  return (who && !t.includes(who) && !(tail && t.includes(`(${tail})`)) ? `• ${who}: ${t}` : `• ${t}`).trim();
}))];
// 머리가 첫 건이므로 목록에는 나머지만 (같은 문장을 두 번 쓰지 않는다)
const extra = lines.length - 1;
const more = extra > 0 ? lines.slice(1).join('\n') : '';
const whatHead = `${what}${extra > 0 ? ` (외 ${extra}건)` : ''}`;
const ns = plain(a.labels?.namespace ?? '');
const evidence = [...valueFields(plain(a.annotations?.value)), ['시작', kst(a.startsAt)]];
const runbook = /^https?:\/\//.test(String(a.annotations?.runbook_url ?? '')) ? String(a.annotations.runbook_url) : null;
const buttons = [runbook ? urlBtn('alert_runbook', '대응 문서', runbook) : null,
  urlBtn('alert_kubescope', 'KubeScope 에서 보기', `__KS__/${security ? 'security' : 'incidents'}`), offerBtn].filter(Boolean);
const tail = `\`${name}\`${ns ? ` · ${ns}` : ''} · 30~60초 뒤 이 스레드에 답이 달립니다 (같은 일을 이미 조사했으면 그 결론)`;
const blocks = [sec(headLine(icon, label, whatHead)), body ? sec(body) : null, more ? sec(more) : null,
  fields(evidence), actionsRow(buttons), ctx(tail)].filter(Boolean);
// 선 조치: auto_action=quarantine 알림의 대상 파드를 모두 격리한다 (묶음 하나에 레플리카 여럿이 같이 올 수 있다).
// 최근에 시작된 것부터, 같은 파드는 한 번, 최대 5개. 실제 격리는 WF-05 가 하나씩 하고 상한(3개)도 거기서 본다.
// 네임스페이스는 여기서 고르지 않는다. 조치 계정의 RoleBinding 이 있는 네임스페이스만 되고, 없으면 파드 조회가 403 으로 끝난다.
const seen = new Set();
const targets = firing.filter(x => x.labels?.auto_action === 'quarantine' && /^[a-z0-9.-]{1,253}$/.test(String(x.labels?.pod ?? '')) && /^[a-z0-9-]{1,63}$/.test(String(x.labels?.namespace ?? '')))
  .sort((x, y) => String(y.startsAt).localeCompare(String(x.startsAt)))
  .filter(x => { const k = `${x.labels.namespace}/${x.labels.pod}`; if (seen.has(k)) return false; seen.add(k); return true; })
  .slice(0, 5)
  .map(x => ({ namespace: x.labels.namespace, pod: x.labels.pod, reason: name }));
return [{ json: {
  quarantine: targets[0] ?? null,
  quarantines: targets,
  text: `${label} · ${whatHead}`,  // 알림(푸시)과 검색에 보이는 글. 본문은 blocks
  blocks,
  parts: { what, more, extra, name, ns },  // 격리 글은 자기 서비스·할 일 줄을 쓰므로 body 를 쓰지 않는다
  // 요약(summary)은 질문에 넣지 않는다 (12-03, 보안 검토 15). 공격자가 정한 글(실행 파일 경로, 요청 경로)이 들어올 수 있어서,
  // agent 가 검사하고 <alert> 데이터로 감싸 넘기는 alert 쪽에만 둔다.
  question: `알림 '${name}' 이(가) 발생했다. 알림 내용은 함께 넘기는 알림 데이터에 있다. 원인을 조사해줘.`,
  alert: { status: g.status, commonLabels: g.commonLabels, commonAnnotations: g.commonAnnotations,
           // 함께 울린 대상을 모두 넘긴다 (agent 가 반복 조사인지 대상으로 가리고, 모델에는 줄여서 보인다). total 은 자르기 전의 수
           total: firing.length,
           alerts: firing.slice(0, 30).map(x => ({ labels: x.labels, annotations: x.annotations, startsAt: x.startsAt })) },
} }];
""".replace("__KS__", KUBESCOPE_UI)
QUARANTINE_PLAN = """
// 격리 계획: 파드의 라벨을 전부 떼고(→ Deployment·Service 에서 빠지고 새 파드가 대신 뜸) 격리 라벨을 붙인다.
// 떼어 낸 라벨은 어노테이션에 남겨 어느 앱이었는지 알 수 있게 한다. 파드는 지우지 않는다 (증거 보존).
const q = $('WF-02 에서 호출').item.json;
const res = $('파드 조회').item.json;
// 상한: 이미 격리된 파드가 많으면 더 격리하지 않는다. 격리하면 새 파드가 대신 뜨므로, 새 파드마다 걸리는 오탐이면 격리가 끝없이 쌓인다.
// 목록 조회가 실패하면 상한 없이 진행한다 (격리 자체가 안전 조치라 막는 쪽보다 하는 쪽이 낫다).
// 상한은 같은 앱(원래 라벨의 app.kubernetes.io/name)의 격리 파드만 센다 (12-03, 보안 검토 9).
// 다른 앱이나 공격 재현(attack-lab)이 남긴 격리 파드로 이 앱의 자동 격리가 멈추지 않게. 앱 라벨이 없으면 전부 센다.
const MAX_QUARANTINED = 3;
const app = res.statusCode === 200 ? (res.body.metadata?.labels?.['app.kubernetes.io/name'] ?? null) : null;
const appOf = p => { try { return JSON.parse(p.metadata?.annotations?.['security.kube-chatops/original-labels'] ?? '{}')['app.kubernetes.io/name'] ?? null; } catch { return null; } };
const held = $json.statusCode === 200 ? ($json.body?.items ?? []).filter(p => app === null || appOf(p) === app).length : 0;
// 사람이 누른 격리(WF-03, q.by)도 같은 상한을 쓴다.
if (held >= MAX_QUARANTINED) return [{ json: { ...q, do: false, note: `${app ?? '이 네임스페이스'} 에서 이미 ${held}개를 격리해서 더 하지 않았습니다 (${q.by ? '격리' : '자동 격리'}는 앱마다 ${MAX_QUARANTINED}개까지). ${q.by ? '증거를 확인한 격리 파드를 지운 뒤 다시 누르세요' : '새 파드마다 같은 탐지가 반복되는지 확인이 필요합니다'}` } }];
if (res.statusCode === 404) return [{ json: { ...q, do: false, note: '파드가 이미 없어졌습니다' } }];
if (res.statusCode === 403) return [{ json: { ...q, do: false, note: `${q.namespace} 는 자동 조치를 허락하지 않은 네임스페이스입니다 (조치 계정 권한 없음)` } }];
if (res.statusCode !== 200) return [{ json: { ...q, do: false, note: `파드를 조회하지 못했습니다 (쿠버네티스 ${res.statusCode})` } }];
const labels = res.body.metadata?.labels ?? {};
if (labels['__QL__'] === 'true') return [{ json: { ...q, do: false, already: true, note: '이미 격리됨',
  at: res.body.metadata?.annotations?.['security.kube-chatops/quarantined-at'] ?? null } }];
const at = new Date().toISOString();
// 사람이 누른 격리면 누가 했는지 남긴다 (Slack 사용자 ID 또는 kubescope:<id>. KubeScope 보안 사건 경과가 읽는다)
const by = /^(U[A-Z0-9]{4,20}|kubescope:[0-9a-f-]{36})$/.test(String(q.by ?? '')) ? q.by : null;
const patch = { metadata: {
  labels: { ...Object.fromEntries(Object.keys(labels).map(k => [k, null])), '__QL__': 'true' },
  annotations: { 'security.kube-chatops/original-labels': JSON.stringify(labels),
                 'security.kube-chatops/quarantined-at': at,
                 'security.kube-chatops/reason': q.reason,
                 ...(by ? { 'security.kube-chatops/quarantined-by': by } : {}) } } };
// 소유 Deployment: ReplicaSet 이름에서 끝의 pod-template-hash 를 뗀다 (격리 글의 서비스 상태용)
const rsName = (res.body.metadata?.ownerReferences ?? []).find(o => o.kind === 'ReplicaSet')?.name ?? '';
const deploy = rsName ? rsName.replace(/-[a-z0-9]+$/, '') : null;
return [{ json: { ...q, do: true, at, app: labels['app.kubernetes.io/name'] ?? null, node: res.body.spec?.nodeName ?? null, deploy, uid: res.body.metadata?.uid ?? null, patch } }];
""".replace("__QL__", QUARANTINE_LABEL)
QUARANTINE_RESULT = r"""
// 파드 하나의 격리 결과 (WF-02 의 격리 반영, WF-03 의 격리 버튼이 받는다)
// outcome: quarantined(이번에 격리) | already(이미 격리됨) | refused(상한, 없는 파드, 권한 없음) | failed(라벨 바꾸기 실패)
// 감사 기록은 부른 쪽이 남긴다 (정책 제안 학습이 quarantined 만 공격 세션으로 읽는다)
const q = $('WF-02 에서 호출').item.json;
const plan = $('격리 계획').item.json;
if (!plan.do) return [{ json: { ...q, done: !!plan.already, outcome: plan.already ? 'already' : 'refused', quarantined_at: plan.at ?? null, note: plan.note ?? '' } }];
const ok = $json.statusCode === 200;
return [{ json: { ...q, app: plan.app, node: plan.node, deploy: plan.deploy ?? null, uid: plan.uid ?? null, done: ok,
  outcome: ok ? 'quarantined' : 'failed', quarantined_at: ok ? plan.at : null,
  note: ok ? '격리함' : `격리하지 못했습니다 (쿠버네티스 ${$json.statusCode}: ${String($json.body?.message ?? '').replace(/[`<>*_~|]/g, '').slice(0, 80)})` } }];
"""
QUARANTINE_DONE = FMT + r"""
// 격리 결과로 알림 글을 다시 만든다 (대상마다 WF-05 를 한 번씩 부른 결과). 시안의 격리 글:
// 머리(몇 개 격리) → 무슨 일·서비스·할 일 → 근거 칸(격리한 파드, 격리 상태) → [KubeScope 에서 보기] [격리 파드 지우기] → 꼬리
const p = $('알림 정리').first().json;
const rs = $input.all().map(x => x.json);
const ok = rs.filter(r => r.done), bad = rs.filter(r => !r.done);
const pt = p.parts ?? { what: '', more: '', extra: 0, name: '', ns: '' };
const badLines = bad.map(r => `\n:warning: 격리 못 함 \`${r.pod}\`: ${r.note}`).join('');
// 무슨 일: 첫 건 + (외 N건), 나머지 건은 바로 아래 목록. 서비스 줄은 '서비스 반영' 이 Deployment 상태로 바꾼다
const whatLine = `*무슨 일:* ${pt.what}${pt.extra > 0 ? ` (외 ${pt.extra}건)` : ''}` + (pt.more ? '\n' + pt.more : '');
const SERVICE_DEFAULT = '격리한 파드는 서비스에서 빠지고 새 파드가 대신 뜹니다';
const tail = ctx(`\`${pt.name}\`${pt.ns ? ` · ${pt.ns}` : ''} · 원래 라벨은 어노테이션에 보관`);
// 격리 파드 지우기: 파드마다 버튼 하나 (WF-03 sec_delete_pod 가 격리 라벨이 붙은 파드만 지운다). 확인 창을 거친다.
const delBtn = (r, many) => ({ type: 'button', style: 'danger', action_id: 'sec_delete_pod', value: `${r.namespace}/${r.pod}`,
  text: { type: 'plain_text', text: many ? `${String(r.pod).split('-').pop()} 지우기` : '격리 파드 지우기' },
  confirm: { title: { type: 'plain_text', text: '격리 파드 지우기' }, confirm: { type: 'plain_text', text: '지우기' }, deny: { type: 'plain_text', text: '취소' },
    text: { type: 'mrkdwn', text: `\`${r.pod}\` 를 지웁니다. 파드 안의 파일은 사라집니다 (필요하면 런북의 증거 보관을 먼저). 이미지·노드·격리 기록은 감사 로그에, 컨테이너 로그는 Loki 에 7일 남습니다.` } } });
let text = p.text, blocks = p.blocks;
if (ok.length) {
  const shown = ok.slice(0, 3);
  const ks = ok[0].uid ? `__KS__/inspect/${ok[0].uid}` : '__KS__/security';
  text = `공격 의심 · ${ok[0].app ?? ok[0].namespace} 파드 ${ok.length}개를 격리했습니다`;
  blocks = [sec(headLine(':red_circle:', '공격 의심', `${ok[0].app ?? ok[0].namespace} 파드 ${ok.length}개를 격리했습니다`)),
    sec(`${whatLine}\n*서비스:* ${SERVICE_DEFAULT}\n*할 일:* 30~60초 뒤 이 스레드에 오는 조사 결과 확인 → 끝나면 [격리 파드 지우기]` + badLines),
    fields([['격리한 파드', ok.map(r => `\`${r.pod}\``).join('\n')], ['격리 상태', '통신 전부 차단 · 증거로 보존 중']]),
    // Slack 은 한 블록 안의 action_id 가 겹치면 글 전체를 거부한다(invalid_attachments). 지우기 버튼은 이름이 같으므로
    // 둘째 파드부터는 줄(actions 블록)을 따로 둔다 (12-13 00:19 java·php 두 파드 격리 글이 거부됨)
    actionsRow([urlBtn('alert_kubescope', 'KubeScope 에서 보기', ks), delBtn(shown[0], shown.length > 1)]),
    ...shown.slice(1).map(r => ({ type: 'actions', elements: [delBtn(r, true)] })),
    tail];
} else if (bad.length) {
  text = '공격 의심 · 파드를 자동으로 격리하지 못했습니다';
  blocks = [sec(headLine(':red_circle:', '공격 의심', '파드를 자동으로 격리하지 못했습니다')),
    sec(`${whatLine}\n*할 일:* 스레드의 조사 결과를 보고 직접 격리할지 정하세요` + badLines),
    actionsRow([urlBtn('alert_kubescope', 'KubeScope 에서 보기', '__KS__/security')]), tail].filter(Boolean);
}
// 서비스 상태를 볼 Deployment (격리한 파드의 소유자), 같은 것은 한 번, 최대 3개
const svcSeen = new Set();
const services = ok.filter(r => r.deploy && /^[a-z0-9.-]{1,253}$/.test(r.deploy))
  .filter(r => { const k = `${r.namespace}/${r.deploy}`; if (svcSeen.has(k)) return false; svcSeen.add(k); return true; })
  .slice(0, 3).map(r => ({ namespace: r.namespace, deploy: r.deploy, app: r.app ?? r.deploy }));
let question = p.question;
if (ok.length) question += ` 자동 조치로 파드 ${ok.map(r => r.pod).join(', ')} 를 이미 격리했다 (라벨을 떼어 서비스에서 제외, 네트워크 전부 차단, 파드는 남김). 격리 전 공격 흔적과 영향 범위를 조사해줘.`;
if (bad.length) question += ` 자동 격리에 실패한 파드: ${bad.map(r => `${r.pod} (${r.note})`).join('; ')}.`;
return [{ json: { ...p, text, blocks, question, quarantine: rs[0] ?? null, quarantines: rs, services, service_default: SERVICE_DEFAULT } }];
""".replace("__KS__", KUBESCOPE_UI)
SERVICE_DONE = r"""
// 격리 뒤 기다렸다가 읽은 Deployment 상태로 서비스 줄을 바꾼다 (시안: "영향 없음 · 새 파드가 대신 떠서 2/2 정상").
// 조회가 실패한 것은 빼고, 하나도 못 읽으면 원래 문장을 둔다.
const p = $('격리 반영').first().json;
const st = $input.all().map((x, i) => ({ s: p.services[i], r: x.json })).filter(x => x.s && x.r?.statusCode === 200)
  .map(({ s, r }) => ({ app: s.app, want: r.body?.spec?.replicas ?? 0, ready: r.body?.status?.readyReplicas ?? 0 }));
if (!st.length) return [{ json: p }];
const allOk = st.every(x => x.ready >= x.want);
const each = st.map(x => `${x.app} ${x.ready}/${x.want}`).join(', ');
const line = allOk ? `영향 없음 · 새 파드가 대신 떠서 ${each} 정상` : `${each} 준비됨 · 새 파드가 뜨는 중 (__KC_VIEW__ 에서 확인)`;
const from = `*서비스:* ${p.service_default}`, to = `*서비스:* ${line}`;
const blocks = p.blocks.map(b => b.type === 'section' && b.text?.text?.includes(from) ? { ...b, text: { ...b.text, text: b.text.text.replace(from, to) } } : b);
return [{ json: { ...p, blocks } }];
"""
ALERT_THREAD = """
const p = $('서비스 반영').isExecuted ? $('서비스 반영').first().json : $('격리 반영').isExecuted ? $('격리 반영').first().json : $('알림 정리').first().json;
if ($json.statusCode !== 200) throw new Error(`알림 글 올리기 실패: ${$json.statusCode} ${JSON.stringify($json.body).slice(0, 200)}`);
return [{ json: { channel_id: $json.body.channel, thread_id: $json.body.ts, question: p.question, alert: p.alert,
  quarantine: p.quarantine ?? null, user_id: 'alertmanager', role: 'system', source: 'alert', started_at: Date.now() } }];
"""
REQ = """
// 두 입구(WF-01, 알림)를 같은 모양으로. agent 의 thread_id 는 Slack 채널 + 스레드 → 후속 질문이 이어진다.
const it = $json;
return [{ json: { channel_id: it.channel_id, thread_id: it.thread_id, question: it.question, alert: it.alert ?? null,
  mode: it.mode === 'answer' ? 'answer' : 'investigate', route_cost: it.route_cost ?? 0,
  user_id: it.user_id, role: it.role, source: it.source ?? 'chat', started_at: it.started_at ?? Date.now(),
  quarantine: it.quarantine ?? null,
  // 스레드의 앞 글 (chat-gateway 가 읽은 것). 에이전트가 처음 맡는 스레드에서 "그거", "그 파드" 를 찾는 데 쓴다
  history: typeof it.thread_history === 'string' && it.thread_history.trim() ? it.thread_history.slice(0, 9000) : null,
  // KubeScope 질문: 묻는 사람의 토큰·범위. platform=kubescope 인데 없으면 빈 범위 (아무것도 조회하지 않음)
  // Slack 질문: KubeScope 에 계정을 연결한 사람이면 chat-gateway 가 붙인 위임, 아니면 null (봇 권한, BOT_NAMESPACES)
  delegation: it.platform === 'kubescope' ? (it.delegation ?? { token: null, scope: {} })
    : (it.delegation && typeof it.delegation === 'object' && it.delegation.scope && typeof it.delegation.scope === 'object' ? it.delegation : null),
  agent_thread: `slack-${it.channel_id}-${it.thread_id}` } }];
"""
REPORT = FMT + r"""
// agent 결과 → Slack 메시지 (mrkdwn). 보고서는 상태 한 줄 + 영향/원인/조치/미확인 목록, 질문 답은 그대로.
// 입력은 두 곳에서 온다: 에이전트가 보낸 결과('결과 받음'), 대기열에 넣지 못한 경우('접수 실패'). 둘 다 { req, ts, statusCode, body } 모양이다.
const req = $json.req;
const res = $json;
const secs = Math.round((Date.now() - req.started_at) / 1000);
// 줄이기: 주소(URL)는 자르면 열리지 않으므로 통째로 두고 Slack 링크(<주소|짧은 이름>)로 바꾼다. 글자 수는 보이는 이름으로 센다.
// 줄일 필요가 없으면 그대로 둔다 (Slack 이 맨 주소를 링크로 보인다). 이미 Slack 링크가 있으면 그 안을 자르지 않도록 손대지 않는다.
const URL_PART = /(https?:\/\/[^\s<>|`]+)/;
const urlName = u => { try { const x = new URL(u); const seg = x.pathname.split('/').filter(Boolean)[0]; return x.hostname + (seg ? `/${seg}` : ''); } catch { return '링크'; } };
const clip = (s, n) => {
  s = String(s ?? '');
  if (s.length <= n) return s;
  if (!URL_PART.test(s) || s.includes('<http')) return s.slice(0, n - 1) + '…';
  let out = '', used = 0, full = false;
  for (const part of s.split(URL_PART)) {
    if (/^https?:\/\//.test(part)) { const name = urlName(part); out += `${full ? ' ' : ''}<${part}|${name}>`; used += name.length; continue; }
    if (full) continue;  // 글은 다 썼어도 뒤의 주소는 남긴다
    if (used + part.length > n) { out += part.slice(0, Math.max(0, n - used - 1)) + '…'; full = true; continue; }
    out += part; used += part.length;
  }
  return out;
};
const list = (xs, n, w) => (xs ?? []).slice(0, n).map(x => `• ${clip(x, w)}`).join('\n');
// 모델이 일반 마크다운을 쓰면 Slack 형식으로 바꾼다 (**굵게** → *굵게*, - 목록 → •, # 제목 → 굵게)
const toSlack = t => String(t ?? '')
  .replace(/\*\*(.+?)\*\*/g, '*$1*')
  .replace(/^\s*[-*] /gm, '• ')
  .replace(/^#{1,6}\s*(.+)$/gm, '*$1*');
const u0 = res.body?.usage ?? {};
const cost = (u0.cost_usd ?? 0) + (req.route_cost ?? 0);  // 의도 분류 비용까지 합친 요청 하나의 비용
const llm = (u0.llm_calls ?? 0) + (req.route_cost ? 1 : 0);
const STOP = { max_steps: '도구 호출 한도', max_tokens: '토큰 한도', budget: '예산 한도', timeout: '시간 한도', max_cost: '비용 한도' };
const stopped = res.body?.stopped_by && !['done', 'repeat'].includes(res.body.stopped_by) ? `${STOP[res.body.stopped_by] ?? '한도'}에 걸려 조사를 중간에 멈췄습니다` : '';
const usage = `도구 ${res.body?.tool_calls ?? 0}회 · LLM ${llm}회 · $${cost.toFixed(3)} · ${secs}초`;
const inc = res.body?.incident;
const incident = inc ? `사건 #${inc.incident_id}${inc.report_no ? ` 의 ${inc.report_no}번째 보고` : ''} (\`@봇 사건 ${inc.incident_id}\` 로 전체 보기)` : '';
const sect = t => ({ type: 'section', text: { type: 'mrkdwn', text: clip(t, 2900) } });
// 본문에 남기는 경고 (사람이 꼭 알아야 하는 것). 비용·도구 횟수는 스레드 댓글로
const warns = [];
// 조사 중 읽은 데이터(로그, 요청)에 지시처럼 보이는 문장이 있었으면 사람에게 알린다. 보고서가 그 문장에 휘둘렸을 수 있다.
const sus = res.body?.injection_suspected ?? [];
if (sus.length) warns.push(`:warning: 조사한 데이터에 *지시처럼 보이는 문장* 이 있었음 (${sus.map(x => '`' + x + '`').join(', ')}). 에이전트는 따르지 않도록 되어 있지만, 결론과 조치 제안을 원본 로그로 한 번 확인하세요. 이 보고서에는 승인 버튼을 붙이지 않았습니다.`);
if (stopped) warns.push(`:warning: ${stopped}. 결론이 덜 확실할 수 있습니다.`);
let blocks = [], text, result, followup = null;
// 승인 버튼마다 제안 하나. 버튼 값은 자리표시(__P0__ …)로 두고, '제안 등록' 이 agent 에 저장한 id 로 바꾼다 ('버튼 확정').
const proposals = [];
if (res.statusCode === 200 && res.body?.answer && !res.body?.report) {  // 질문 답, 또는 보고서 없이 글로 끝난 조사
  result = 'answer';
  const a = toSlack(res.body.answer);
  text = clip(a, 300);
  blocks = [sect(a), ctx([usage, incident, ...warns].filter(Boolean).join(' · '))];
} else if (res.statusCode === 200 && res.body?.report) {
  const r = res.body.report;
  result = 'ok';
  // 본문 (시안): 판정 한 줄(굵게) → 할 일·영향 → 근거 칸(지금 값/평소 값, 시작) → 가장 그럴듯한 원인 한 줄 → 버튼 → 꼬리.
  // 경과·근거·다른 원인·확인 못 한 것·비용은 스레드 댓글로
  const [icon, label] = { critical: SEV.critical, warning: SEV.warning, ok: SEV.resolved }[r.status] ?? SEV.none;
  const okLabel = r.status === 'ok' ? '정상' : label;
  // "할 일 없음" 은 할 일 줄에만 한 번. 모델이 판정 한 줄이나 이유 끝에 붙여도 뗀다
  const noTodo = t => String(t ?? '').replace(/\s*[,.·]?\s*할 일(은|이)? 없음\.?/g, '').replace(/[\s,.·]+$/, '').trim();
  const headline = noTodo(r.headline) || clip(r.headline, 150);
  text = `${okLabel} · ${clip(headline, 200)}`;
  blocks.push(sect(headLine(icon, okLabel, clip(headline, 150))));
  const risk = { low: '낮음', medium: '중간', high: '높음' };
  const acts = (r.actions ?? []).filter(a => a.type !== 'none').slice(0, 2);
  const none = (r.actions ?? []).find(a => a.type === 'none');
  const tgt = a => String(a.target ?? '').replace(/\/deployments?\//, '/').replace(/\/pod\//, '/');
  // 보안 알림의 조사는 공격자가 만든 글(요청 경로, User-Agent, 페이로드)을 읽고 낸 결론이다. 지시문 탐지는 패턴이라 피할 수 있으므로
  // (닮은 글자, 뜻만 같은 바꿔 말하기) 보안 조사의 조치 제안은 버튼 하나로 실행되게 두지 않는다. 격리 파드 삭제 버튼은 고정 조치라 그대로 둔다.
  // 같은 스레드에서 이어 물은 것도 마찬가지다 (agent 가 그 스레드의 사건을 보고 security 로 알린다).
  const security = res.body?.security === true || (req.alert?.alerts ?? []).some(x => x.labels?.category === 'security');
  // KubeScope 채널의 질문에는 버튼을 붙이지 않는다 (누를 곳이 없고, 조치는 Slack 의 승인으로만)
  const viaKubescope = req.channel_id === 'kubescope';
  const noButtons = sus.length || security || viaKubescope;
  // 할 일: 조치 제안에서 만든다. 제안이 없으면 "none" 의 이유(사람이 할 일)나 "할 일 없음"
  if (acts.length) {
    const a = acts[0];
    const how = noButtons ? (security ? '보안 알림이라 버튼은 없습니다. 원본 로그를 확인한 뒤 직접 실행하세요' : '버튼 없이 직접 판단해 실행하세요') : '아래 버튼으로 승인하면 실행됩니다';
    blocks.push(sect(`*할 일:* ${ko('action', a.type)} 제안 · \`${tgt(a)}\` (위험 ${risk[a.risk] ?? a.risk}) — ${clip(a.reason, 90)}\n_${how}_` +
      (acts[1] ? `\n또는 ${ko('action', acts[1].type)} · \`${tgt(acts[1])}\` (위험 ${risk[acts[1].risk] ?? acts[1].risk})` : '')));
  } else if (none?.reason && r.status !== 'ok') blocks.push(sect(`*할 일:* ${clip(none.reason, 140)}`));
  else blocks.push(sect(r.status === 'ok' ? `*할 일 없음.* ${clip(noTodo(none?.reason) || '정상입니다', 120)}` : '*할 일:* 아래 원인과 스레드의 확인 못 한 것을 보고 판단하세요'));
  // 영향은 첫 줄만 할 일 아래에 (나머지는 스레드)
  if (r.impact?.length) blocks[blocks.length - 1].text.text += `\n*영향:* ${clip(r.impact[0], 120)}`;
  // 근거 칸: 모델이 고른 지표(이름 · 지금 값 · 평소 값) 최대 3개 + 알림 시작 시각
  const started = (req.alert?.alerts ?? [])[0]?.startsAt;
  const rows = (r.signals ?? []).slice(0, 3).map(x => [clip(x.name, 30), clip(x.now, 40), has(x.usual) ? `평소 ${clip(x.usual, 40)}` : ''])
    .concat(started ? [['시작', kst(started)]] : []);
  if (rows.length) blocks.push(fields(rows));
  const conf = c => (c ?? 0) >= 0.8 ? '확신 높음' : (c ?? 0) >= 0.6 ? '확신 중간' : '확신 낮음';
  if (r.causes?.length) blocks.push(sect(`*원인* (${conf(r.causes[0].confidence)}) ${clip(r.causes[0].title, 110)}`));
  // 승인 버튼. 글자와 확인 창은 여기 고정 문구만 쓴다 (모델이 쓴 문장을 버튼에 넣지 않는다). 대상은 허용 목록에 있는 것만.
  const APPROVE = {
    restart: ['재시작', '파드를 하나씩 다시 시작합니다. 서비스는 유지됩니다. 메모리와 주입된 장애 상태가 초기화됩니다. 1분쯤 걸립니다.'],
    rollback: ['되돌리기', '배포 저장소에서 이 Deployment 의 마지막 변경(이미지 또는 설정) 하나를 취소합니다. 검사를 거쳐 3~5분 뒤 반영됩니다.'],
    scale: ['1대 늘리기', '파드를 1대 늘립니다 (최대 4대). 배포 저장소에 커밋하고 3~5분 뒤 반영됩니다.'],
  };
  const btns = [];
  // 조사한 데이터에 지시처럼 보이는 문장이 있었으면 승인 버튼을 붙이지 않는다. 조치 제안 자체가 그 문장의 결과일 수 있으므로
  // 버튼 하나로 실행되게 두지 않고, 사람이 원본을 확인한 뒤 직접 하게 한다 (제안 내용은 보고서에 그대로 보인다).
  for (const a of (noButtons ? [] : acts)) {
    // 대상은 `네임스페이스/deployment/이름`. 이름만 오면 알림의 네임스페이스를 쓴다. 여기서는 형식만 보고,
    // 조치가 허용된 대상인지는 누른 시점에 WF-03 이 Deployment 의 어노테이션으로 확인한다 (승인 정책도 API 서버에서 다시 막는다).
    const t = /^(?:([a-z0-9-]{1,63})\/)?(?:deployments?\/)?([a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?)$/.exec(String(a.target ?? '').trim());
    const ns = t?.[1] ?? req.alert?.commonLabels?.namespace ?? (req.alert?.alerts ?? [])[0]?.labels?.namespace ?? null;
    const m = t && /^[a-z0-9-]{1,63}$/.test(String(ns ?? '')) ? `${ns}/${t[2]}` : null;
    if (a.type === 'retrain' && '__KC_MLOPS__' === 'on' && !btns.some(b => b.action_id === 'mlops_retrain')) {
      btns.push({ type: 'button', action_id: 'mlops_retrain', value: 'anomaly-train', text: { type: 'plain_text', text: '이상 탐지 모델 다시 학습' } });
    } else if (m && APPROVE[a.type] && !btns.some(b => b.action_id === `act_${a.type}`)) {
      const [pns, pname] = m.split('/');
      proposals.push({ action: a.type, namespace: pns, name: pname });
      btns.push({ type: 'button', action_id: `act_${a.type}`, value: `__P${proposals.length - 1}__`, text: { type: 'plain_text', text: `${pname} ${APPROVE[a.type][0]}`.slice(0, 75) },
        confirm: { title: { type: 'plain_text', text: `${pname} ${APPROVE[a.type][0]}`.slice(0, 100) }, confirm: { type: 'plain_text', text: '실행' }, deny: { type: 'plain_text', text: '취소' },
          text: { type: 'mrkdwn', text: `\`${m}\` ${APPROVE[a.type][1]}` } } });
    }
  }
  // 수정안 만들기: agent 가 인계서를 만든 보고서(원인이 설정 또는 코드, 보안 아님)만. 실제로 만들 수 있는지(연결·대상)는 누른 뒤 agent 가 본다.
  // 코드 원인에도 붙인다 (12-14 시험 B: 설정만 보던 탓에 코드 원인 보고서에 버튼이 없었다).
  const incNo = res.body?.incident?.incident_id;
  const fixKind = r.handoff?.category === 'config' ? 'config' : ['backend', 'frontend'].includes(r.handoff?.category) ? 'code' : null;
  if (!noButtons && !security && fixKind && Number.isInteger(incNo)) {
    const fixText = fixKind === 'config'
      ? '설정 파일 수정안을 만들어 fix 브랜치에서 검사합니다 (렌더 비교, 서버 dry-run, 저장소 CI). 저장소에 바로 반영하지 않고, 준비되면 PR 을 올릴지 묻습니다.'
      : '코드 수정안과 재현 테스트를 만들어 저장소 CI 로 검사합니다 (재현 테스트가 고치기 전에는 실패하고, 고친 뒤에는 통과해야 함). 저장소에 바로 반영하지 않고, 준비되면 PR 을 올릴지 묻습니다.';
    btns.push({ type: 'button', action_id: 'fix_make', value: String(incNo), text: { type: 'plain_text', text: '수정안 만들기' },
      confirm: { title: { type: 'plain_text', text: '수정안 만들기' }, confirm: { type: 'plain_text', text: '만들기' }, deny: { type: 'plain_text', text: '취소' },
        text: { type: 'mrkdwn', text: fixText } } });
  }
  if (btns.length) blocks.push({ type: 'actions', elements: btns });
  const q = req.quarantine;
  // 선 조치로 격리한 파드는 알림 글(스레드의 맨 위)에 [격리 파드 지우기] 가 있다. 같은 버튼을 두 곳에 두지 않는다
  if (q?.done) blocks.push(ctx(`:lock: 격리된 파드 \`${q.namespace}/${q.pod}\` 는 통신만 막혀 있어 로그·파일을 볼 수 있습니다. 조사가 끝나면 맨 위 알림 글의 [격리 파드 지우기]`));
  for (const w of warns) blocks.push(ctx(w));
  if (security && acts.length) blocks.push(ctx('보안 알림의 조사라 조치 제안에 승인 버튼을 붙이지 않았습니다. 원본 로그를 확인한 뒤 필요하면 직접 실행하세요.'));
  const alertName = (req.alert?.alerts ?? [])[0]?.labels?.alertname;
  blocks.push(ctx([incident, '경과·근거·확인 못 한 것은 스레드에', alertName ? `\`${alertName}\`` : ''].filter(Boolean).join(' · ')));
  // 스레드 댓글: 세부. 결과가 다시 와서(전달 재시도) 같은 글을 다시 그릴 때는 댓글을 또 달지 않는다
  const more = [];
  if ((r.impact ?? []).length > 1) more.push(`*영향*\n${list(r.impact.slice(1), 2, 110)}`);
  if (r.timeline?.length) more.push(`*경과*\n${r.timeline.slice(0, 5).map(t => `• \`${clip(t.time, 11)}\` ${clip(t.event, 80)}`).join('\n')}`);
  if (r.causes?.length) more.push(`*원인과 근거*\n` + r.causes.slice(0, 2).map((c, i) =>
    `${i + 1}. ${clip(c.title, 90)} (${conf(c.confidence)}, ${Math.round((c.confidence ?? 0) * 100)}%)\n` +
    (c.evidence ?? []).slice(0, 3).map(e => `      ◦ ${clip(e, 110)}`).join('\n')).join('\n'));
  if (acts.length) more.push(`*조치 제안* _(승인 전에는 실행하지 않음)_\n` +
    acts.map(a => `• ${ko('action', a.type)} \`${a.target}\` · 위험 ${risk[a.risk] ?? a.risk}\n      ◦ ${clip(a.reason, 110)}`).join('\n'));
  if (r.data_gaps?.length) more.push(`*확인 못 한 것*\n${list(r.data_gaps, 2, 110)}`);
  if (q?.done) more.push(`*격리 파드 살펴보기*\n• \`kubectl -n ${q.namespace} logs ${q.pod}\` · \`kubectl -n ${q.namespace} exec ${q.pod} -- ...\` (네트워크만 막혀 있음)\n• 원래 라벨은 어노테이션 \`security.kube-chatops/original-labels\``);
  if (r.references?.length) more.push(`참고: ${r.references.slice(0, 3).map(x => clip(x, 60)).join(' · ')}`);
  more.push(`_조사 비용: ${usage}_`);
  if (($json.attempts ?? 1) <= 1) followup = { text: clip(more.join('\n\n'), 2900) };
} else if (res.statusCode === 429) {
  result = 'budget'; text = ':large_orange_circle: 오늘 AI 사용 예산을 다 써서 조사하지 못했습니다. 자정(한국 시간)에 다시 채워집니다. 급하면 알림의 대응 문서를 보고 직접 확인하세요.';
} else if (res.statusCode === 503 && res.body?.error === 'api_usage_limit') {
  // 다시 요청해도 같으므로 "잠시 뒤 다시" 대신 할 일을 적는다 (12-14 한도에 걸려 반나절 동안 조사가 모두 실패)
  result = 'error'; text = ':large_orange_circle: Claude API 사용 한도에 걸려 조사하지 못했습니다. Anthropic 콘솔에서 월 사용 한도를 올리면 바로 다시 됩니다. 그 전에는 다시 요청해도 같습니다.';
} else {
  result = 'error'; text = `:large_orange_circle: 조사를 끝내지 못했습니다. 잠시 뒤 이 스레드에서 \`@봇 다시 조사\` 처럼 다시 요청해 주세요. _(agent ${res.statusCode ?? '연결 실패'})_`;
}
// 알림 조사의 결과는 KubeScope 채널에도 (chat-gateway 가 보낸다). 라벨로 채널을 고르므로 알림 라벨을 붙인다.
// 사람이 Slack 에서 물은 것의 답은 보내지 않는다 (대화는 Slack 에만).
const al = req.alert ?? {};
const alertLabels = { ...(al.commonLabels ?? {}), ...((al.alerts ?? [])[0]?.labels ?? {}) };
const kubescope = req.source === 'alert' && (result === 'ok' || result === 'answer')
  ? { kind: 'bot', title: `조사 결과 · ${clip(text, 200)}`, thread: String(req.thread_id ?? ''), severity: String(alertLabels.severity ?? ''), labels: alertLabels }
  : req.channel_id === 'kubescope'
    // KubeScope 질문의 답: 감사 기록에 남길 실행 내역 (비용, LLM·도구 호출, 걸린 시간, 막힌 도구). 도구가 돌려준 내용은 없다.
    ? { run: { result, seconds: secs, cost_usd: cost, llm_calls: u0.llm_calls ?? 0, tool_calls: res.body?.tool_calls ?? 0,
        model: res.body?.model ?? null, stopped_by: res.body?.stopped_by ?? null, agent_status: res.statusCode ?? null,
        tools: (res.body?.trace ?? []).slice(0, 50), denied: res.body?.denied_tools ?? [] } }
    : null;
return [{ json: { channel: req.channel_id, ts: $json.ts, thread_ts: req.thread_id, text, blocks: blocks.length ? blocks : null, proposals, kubescope, followup,
  audit: { flow: 'wf-02-investigate', result, source: req.source, user_id: req.user_id, role: req.role,
    channel_id: req.channel_id, thread_id: req.thread_id, seconds: secs, agent_status: res.statusCode,
    mode: req.mode, cost_usd: cost, tool_calls: res.body?.tool_calls ?? 0, stopped_by: res.body?.stopped_by ?? null,
    quarantine: req.quarantine ? `${req.quarantine.pod}:${req.quarantine.done ? 'done' : 'failed'}` : null,
    // 어떤 알림의 조사였는지 (공격 재현 평가 scripts/attack-replay.py 가 보고를 공격과 짝짓는 데 쓴다)
    incident_id: res.body?.incident?.incident_id ?? null, injection_suspected: sus.length,
    alert: req.alert?.alerts?.[0]?.labels?.alertname ?? null,
    alert_pod: req.alert?.alerts?.[0]?.labels?.pod ?? req.alert?.alerts?.[0]?.labels?.source_workload ?? null } } }];
"""
# 조사는 에이전트의 대기열에 넣고 바로 끝낸다 (전에는 조사가 끝날 때까지 최대 240초 연결을 붙잡고 기다렸다).
# key 는 같은 실행이 두 번 넣는 것을 막는다. 실행 번호만 쓰면 n8n DB 를 새로 만들었을 때 예전 작업과 겹쳐 새 요청이 처리되지 않으므로 스레드를 붙인다.
# 결과는 에이전트가 '조사 결과' webhook 으로 보낸다. 어느 Slack 글을 고칠지는 context 에 맡겼다가 그대로 돌려받는다.
ENQUEUE = ("={{ JSON.stringify({ thread_id: $('조사 요청').item.json.agent_thread, question: $('조사 요청').item.json.question, "
           "alert: $('조사 요청').item.json.alert, mode: $('조사 요청').item.json.mode, delegation: $('조사 요청').item.json.delegation ?? undefined, "
           "history: $('조사 요청').item.json.history ?? undefined, "
           "key: `${$('조사 요청').item.json.agent_thread}-${$execution.id}`, "
           "context: { req: { ...$('조사 요청').item.json, delegation: undefined, history: undefined }, ts: $json.body?.ts ?? null } }) }}")
ENQUEUE_FAILED = """
// 대기열에 넣지 못했다 (예산 소진 429, 에이전트 응답 없음). 결과가 올 일이 없으므로 여기서 바로 알린다.
return [{ json: { req: $('조사 요청').item.json, ts: $('조사 중 표시').item.json.body?.ts ?? null, statusCode: $json.statusCode, body: $json.body } }];
"""
JOB_RESULT = """
// 에이전트가 보낸 조사 결과. context 는 '조사 접수' 때 맡긴 값이다.
const b = $json.body ?? {};
if (!b.context?.req?.channel_id) throw new Error(`조사 결과에 context 가 없습니다 (job ${b.job_id})`);
return [{ json: { req: b.context.req, ts: b.context.ts, statusCode: b.status_code, body: b.result ?? {}, job_id: b.job_id, attempts: b.attempts ?? 1 } }];
"""
PROPOSALS_DONE = r"""
// 자리표시 버튼 값을 제안 id 로 바꾼다. 이미 실행한 제안(결과가 다시 와서 다시 그리는 경우)은 버튼 대신 "승인됨" 한 줄로.
// 등록에 실패하면 승인 버튼을 빼고 그렇다고 적는다 (id 없는 버튼은 WF-03 이 받지 않는다).
const p = $('보고서 만들기').item.json;
const got = $json.statusCode === 200 ? ($json.body?.proposals ?? []) : null;
const ok = got && got.length === p.proposals.length;
const blocks = [];
for (const b of p.blocks ?? []) {
  if (b.type !== 'actions') { blocks.push(b); continue; }
  const keep = [], used = [];
  for (const e of b.elements ?? []) {
    const m = /^__P(\d+)__$/.exec(String(e.value ?? ''));
    if (!m) { keep.push(e); continue; }
    if (!ok) continue;
    const g = got[Number(m[1])];
    if (g.used) used.push(`:white_check_mark: ${e.text?.text ?? e.action_id} · <@${/^kubescope:[0-9a-f-]{36}$/.test(String(g.used_by ?? '')) ? g.used_by : String(g.used_by ?? '').replace(/[^A-Z0-9]/g, '')}> 승인함`);
    else keep.push({ ...e, value: `p:${g.id}` });
  }
  if (keep.length) blocks.push({ ...b, elements: keep });
  if (used.length) blocks.push({ type: 'context', elements: [{ type: 'mrkdwn', text: used.join(' · ') }] });
  if (!ok) blocks.push({ type: 'context', elements: [{ type: 'mrkdwn', text: `:warning: 승인 버튼을 만들지 못했습니다 (agent ${$json.statusCode ?? '연결 실패'}). 필요하면 다시 조사를 요청하세요.` }] });
}
return [{ json: { ...p, blocks } }];
"""
REPORT_FOLLOWUP = """
// 보고서를 고친 뒤, followup 이 있으면 같은 스레드에 세부 댓글. KubeScope 채널의 답은 Slack 스레드가 없으므로 달지 않는다.
const p = $('보고서 만들기').item.json;
if (!p.followup || $json.statusCode !== 200 || p.channel === 'kubescope' || !p.thread_ts) return [];
return [{ json: { channel: p.channel, thread_ts: p.thread_ts, text: p.followup.text } }];
"""
QUARANTINE_AUDIT = """
// 자동 격리의 감사 기록: 파드마다 한 줄 (op auto_quarantine). 정책 제안 학습이 result=quarantined 인 줄을 공격 세션으로 읽는다.
const p = $('알림 정리').first().json;
return $input.all().map(x => x.json).map(r => ({ json: { flow: 'wf-02-investigate', op: 'auto_quarantine', result: r.outcome ?? (r.done ? 'quarantined' : 'failed'),
  target: `${r.namespace}/${r.pod}`, reason: r.reason ?? null, alert: p.parts?.name ?? null, quarantined_at: r.quarantined_at ?? null,
  note: String(r.note ?? '').slice(0, 200), user_id: 'alertmanager', role: 'system', execution_id: $execution.id } }));
"""
AUDIT_INV = """
return [{ json: { ...$('보고서 만들기').item.json.audit, slack_status: $json.statusCode, execution_id: $execution.id } }];
"""
investigate = workflow(W, "WF-02 investigate (조사와 보고)", [
    node(W, "WF-01 에서 호출", "n8n-nodes-base.executeWorkflowTrigger", 1.1, (0, 100), {"inputSource": "passthrough"}),
    webhook(W, "Alertmanager", (0, 400), "alert", "hook_alert"),
    code(W, "알림 정리", (220, 400), ALERT_PREP),
    if_true(W, "격리 대상?", (220, 600), "={{ ($json.quarantines ?? []).length > 0 }}"),
    code(W, "격리 목록", (440, 700), "return ($json.quarantines ?? []).map(q => ({ json: q }));"),
    # 대상마다 차례로 부른다: 상한(3개)이 앞의 격리를 센다. IF 로 나뉜 항목이 다음 단계를 두 번 돌리지 않는다.
    node(W, "격리 (WF-05)", "n8n-nodes-base.executeWorkflow", 1.2, (660, 700),
         {"workflowId": {"__rl": True, "value": WF["quarantine"], "mode": "id"}, "mode": "each", "options": {"waitForSubWorkflow": True}}),
    code(W, "격리 반영", (880, 700), QUARANTINE_DONE),
    code(W, "격리 감사 기록", (880, 900), QUARANTINE_AUDIT),
    call_audit(W, "격리 감사 (WF-99)", (1100, 900)),
    # 새 파드가 뜰 시간을 두고 Deployment 를 읽어 서비스 줄에 실제 상태를 쓴다 (글이 20초 늦게 올라간다)
    if_true(W, "서비스 볼 것?", (1100, 700), "={{ ($json.services ?? []).length > 0 }}"),
    node(W, "새 파드 대기", "n8n-nodes-base.wait", 1.1, (1320, 800), {"amount": 20, "unit": "seconds"}, webhookId=nid(W, "svc-wait/hook")),
    code(W, "서비스 목록", (1540, 800), "return $('격리 반영').first().json.services.map(s => ({ json: s }));"),
    http(W, "Deployment 조회", (1760, 800), "GET",
         f"={{{{ '{K8S}/apis/apps/v1/namespaces/' + $json.namespace + '/deployments/' + $json.deploy }}}}", None, "k8s_actions", timeout_ms=10000),
    code(W, "서비스 반영", (1980, 800), SERVICE_DONE),
    http(W, "알림 글 올리기", (440, 400), "POST", f"{GATEWAY}/slack/post",
         "={{ JSON.stringify({ text: $json.text, blocks: $json.blocks }) }}", "gateway"),
    code(W, "알림 스레드", (660, 400), ALERT_THREAD),
    code(W, "조사 요청", (880, 200), REQ),
    http(W, "조사 중 표시", (1100, 200), "POST", f"{GATEWAY}/slack/post",
         "={{ JSON.stringify({ channel: $json.channel_id, thread_ts: $json.thread_id, text: $json.mode === 'answer' ? ':hourglass_flowing_sand: 확인하고 있습니다.' : ':mag: 조사하고 있습니다. 보통 30~60초 걸립니다.' }) }}",
         "gateway"),
    # 에이전트 파드가 바뀌는 순간에는 연결이 거절될 수 있다. key 가 같아 다시 넣어도 작업은 하나다.
    http(W, "조사 접수", (1320, 200), "POST", f"{AGENT}/jobs", ENQUEUE, "agent") | {"retryOnFail": True, "maxTries": 3, "waitBetweenTries": 2000},
    if_true(W, "접수됨?", (1540, 200), "={{ $json.statusCode === 202 }}"),
    code(W, "접수 실패", (1540, 400), ENQUEUE_FAILED),
    # 결과는 Slack 글을 고친 뒤에 답한다. 중간에 실패하면 agent 가 전달 실패로 보고 다시 보낸다 (같은 글을 다시 고치므로 두 번 와도 된다).
    webhook(W, "조사 결과", (1320, 0), "job-result", "agent", respond="lastNode"),
    code(W, "결과 받음", (1540, 0), JOB_RESULT),
    code(W, "보고서 만들기", (1760, 200), REPORT),
    if_true(W, "제안 있음?", (1870, 300), "={{ ($json.proposals ?? []).length > 0 && !!$json.ts }}"),
    http(W, "제안 등록", (1980, 400), "POST", f"{AGENT}/proposals",
         "={{ JSON.stringify({ channel: $json.channel, message_ts: $json.ts, items: $json.proposals }) }}", "agent", timeout_ms=10000)
    | {"retryOnFail": True, "maxTries": 3, "waitBetweenTries": 2000},
    code(W, "버튼 확정", (2090, 400), PROPOSALS_DONE),
    http(W, "결과 올리기", (1760, 200), "POST", f"{GATEWAY}/slack/update",
         "={{ JSON.stringify({ channel: $json.channel, ts: $json.ts, text: $json.text, blocks: $json.blocks, kubescope: $json.kubescope ?? null }) }}", "gateway"),
    code(W, "감사 기록", (1980, 200), AUDIT_INV),
    call_audit(W, "감사 (WF-99)", (2200, 200)),
    # 보고서의 세부(경과·근거·확인 못 한 것·비용)는 본문에서 빼고 같은 스레드에 댓글로 단다
    code(W, "세부 댓글", (1980, 0), REPORT_FOLLOWUP),
    http(W, "세부 댓글 올리기", (2200, 0), "POST", f"{GATEWAY}/slack/post",
         "={{ JSON.stringify({ channel: $json.channel, thread_ts: $json.thread_ts, text: $json.text }) }}", "gateway"),
], links(
    ("WF-01 에서 호출", "조사 요청"),
    ("Alertmanager", "알림 정리"), ("알림 정리", "격리 대상?"),
    ("격리 대상?", "격리 목록", 0), ("격리 대상?", "알림 글 올리기", 1),
    ("격리 목록", "격리 (WF-05)"), ("격리 (WF-05)", "격리 반영"), ("격리 반영", "서비스 볼 것?"),
    ("격리 (WF-05)", "격리 감사 기록"), ("격리 감사 기록", "격리 감사 (WF-99)"),
    ("서비스 볼 것?", "새 파드 대기", 0), ("서비스 볼 것?", "알림 글 올리기", 1),
    ("새 파드 대기", "서비스 목록"), ("서비스 목록", "Deployment 조회"), ("Deployment 조회", "서비스 반영"), ("서비스 반영", "알림 글 올리기"),
    ("알림 글 올리기", "알림 스레드"), ("알림 스레드", "조사 요청"),
    ("조사 요청", "조사 중 표시"), ("조사 중 표시", "조사 접수"), ("조사 접수", "접수됨?"), ("접수됨?", "접수 실패", 1), ("접수 실패", "보고서 만들기"),
    ("조사 결과", "결과 받음"), ("결과 받음", "보고서 만들기"), ("보고서 만들기", "제안 있음?"), ("제안 있음?", "제안 등록", 0), ("제안 있음?", "결과 올리기", 1),
    ("제안 등록", "버튼 확정"), ("버튼 확정", "결과 올리기"),
    ("결과 올리기", "감사 기록"), ("감사 기록", "감사 (WF-99)"),
    ("결과 올리기", "세부 댓글"), ("세부 댓글", "세부 댓글 올리기"),
))

# ---------------- WF-04 mlops ----------------
# 들어오는 길 두 개.
#  1) 학습 파이프라인이 끝나면(Argo onExit) webhook → 결과 카드 (지표, champion 비교, 승격 버튼)
#  2) WF-01 에서 호출: 'mlops' 의도 메시지 → 상태 카드 / 재학습 버튼 → 워크플로 제출 / 승격 버튼 → 배포 저장소 커밋
# 승격: InferenceService 의 STORAGE_URI 를 바꾸는 커밋(main) → 배포 CI 검사 → release → Argo CD → 새 모델이 응답하면
#       MLflow alias champion 을 옮긴다. 서빙 중인 모델과 champion 이 항상 같다.
W = WF["mlops"]
CARD_LIB = FMT + r"""
const MLFLOW_UI = '__MLFLOW_UI__';
const AMBIGUOUS = 3;  // 평가 데이터는 장애 시작 뒤 3분(애매 구간)을 빼고 잰다. "늦게 잡은 분" 은 그 뒤부터다
const promoteBtn = v => ({ type: 'button', style: 'primary', action_id: 'mlops_promote', value: String(v),
  text: { type: 'plain_text', text: `v${v} 로 교체` },
  confirm: { title: { type: 'plain_text', text: `v${v} 로 교체` }, confirm: { type: 'plain_text', text: '교체' }, deny: { type: 'plain_text', text: '취소' },
    text: { type: 'mrkdwn', text: `이상 탐지에 쓰는 모델을 v${v} 로 바꿉니다. 배포 저장소에 커밋을 올리고, 검사를 통과하면 3~5분 안에 바뀝니다. 나중에 되돌릴 수 있습니다.` } } });
const retrainBtn = { type: 'button', action_id: 'mlops_retrain', value: 'anomaly-train', text: { type: 'plain_text', text: '다시 학습' } };
const linkBtn = (text, url) => ({ type: 'button', action_id: 'mlops_link', url, text: { type: 'plain_text', text } });
const perDay = v => has(v) ? `하루 ${mins(v)}` : '-';
const caught = c => has(c?.episodes) ? `${c.episodes_detected} / ${c.episodes}건` : '-';
""".replace("__MLFLOW_UI__", MLFLOW_UI)

RESULT_CARD = CARD_LIB + r"""
// Argo onExit 의 notify 단계가 보낸 학습 결과 → Slack 카드.
// 본문: 판정 한 줄 → 할 일 → 좋아진 점·나빠진 점 → 같은 데이터로 잰 두 모델 비교 → 바뀐 것 → 버튼.
// F1·precision·교차 검증 같은 세부 지표는 스레드 댓글(followup)로 내린다.
const r = $json.body ?? {};
const ok = r.status === 'Succeeded';
const passed = r.evaluation === 'passed';
const champ = r.champion;
const c = r.card ?? null;  // 이번 평가 데이터로 두 모델을 잰 숫자 (예전 run 에는 없다)
const nw = c?.new ?? null, old = c?.champion ?? null;
const cv = c?.champion_version ?? champ?.version ?? null;
const v = r.version;
const blocks = [];
let title;
const epText = e => `${ko('kind', e.kind)} 장애 (${kst(e.start)}, ${e.minutes}분간)`;
const lateText = l => has(l) ? `시작 후 ${AMBIGUOUS + Number(l)}분 안에` : '';

// 좋아진 점 · 나빠진 점: 같은 데이터로 잰 숫자에서 뽑는다. 차이가 없으면 적지 않는다
const better = [], worse = [];
if (nw && old) {
  for (const e of c.fixed ?? []) better.push(`*${ko('kind', e.kind)} 장애를 잡음* (${kst(e.start)}, ${e.minutes}분간) · v${cv} 놓침 → 새 모델 ${lateText(e.late)} 잡음`);
  for (const e of c.regressed ?? []) worse.push(`*${ko('kind', e.kind)} 장애를 놓침* (${kst(e.start)}, ${e.minutes}분간) · v${cv} ${lateText(e.late)} 잡음 → 새 모델 놓침`);
  const fa = [Number(nw.false_alarms_per_day), Number(old.false_alarms_per_day)];
  if (fa[0] < fa[1]) better.push(`*헛알림이 줄어듦* · 평온할 때 울린 시간 ${perDay(fa[1])} → ${perDay(fa[0])}`);
  if (fa[0] > fa[1]) worse.push(`헛알림이 늘어남 · 평온할 때 울린 시간 ${perDay(fa[1])} → ${perDay(fa[0])}`);
  if (has(nw.late_median) && has(old.late_median) && nw.late_median !== old.late_median)
    (nw.late_median < old.late_median ? better : worse).push(`장애를 알아채는 시간 (중앙값) ${mins(AMBIGUOUS + old.late_median)} → ${mins(AMBIGUOUS + nw.late_median)}`);
  const rp = r.replay;
  if (rp && has(rp.only_new_in_quiet) && rp.only_new_in_quiet !== rp.only_champion_in_quiet)
    (rp.only_new_in_quiet < rp.only_champion_in_quiet ? better : worse).push(
      `최근 24시간을 두 모델로 다시 돌려 보니 평온할 때 혼자 울린 시간 v${cv} ${mins(rp.only_champion_in_quiet)}, 새 모델 ${mins(rp.only_new_in_quiet)}`);
}

if (!ok) {
  title = '모델 재학습이 중간에 멈췄습니다';
  blocks.push(head('critical', title));
  blocks.push(todo(`실패한 단계를 확인하고 [다시 학습]. 이상 탐지는 지금 모델${cv ? ` v${cv}` : ''} 로 계속합니다.`));
  if (r.failures?.length) blocks.push(sec('*멈춘 단계*\n' + r.failures.map(f => `• ${f.step ?? '알 수 없음'}: ${String(f.message ?? '').slice(0, 160)}`).join('\n')));
} else if (!passed || !v) {
  const failed = (c?.checks ?? []).filter(k => !k.ok);
  title = `새 모델을 쓰지 않기로 했습니다 · ${failed.length ? failed.map(k => k.label).slice(0, 2).join(', ') + ' 기준 미달' : '평가 기준 미달'}`;
  blocks.push(head('none', title));
  blocks.push(todo('', `지금 모델${cv ? `(v${cv})` : ''}을 계속 씁니다.`));
  if (c?.checks?.length) blocks.push(fields([
    ...failed.slice(0, 4).map(k => [`못 넘은 기준: ${k.label}`, k.value, `기준 ${k.limit}`]),
    ['통과한 기준', `${c.checks.length - failed.length} / ${c.checks.length}개`],
  ]));
  else blocks.push(sec('어느 기준에서 떨어졌는지는 MLflow 의 evaluation.json 에 있습니다 (이 학습은 예전 형식).'));
} else if (!cv || String(cv) === String(v)) {
  title = cv ? `v${v}: 이미 쓰고 있는 모델입니다` : `첫 이상 탐지 모델 v${v} 를 만들었습니다`;
  blocks.push(head('info', title));
  blocks.push(cv ? todo('', '이미 서빙 중입니다.') : todo(`[v${v} 로 교체]를 누르면 이 모델로 이상 탐지를 시작합니다.`));
  if (nw) blocks.push(fields([['잡은 장애', caught(nw)], ['헛알림 (평온할 때 울림)', perDay(nw.false_alarms_per_day)]]));
} else {
  const faBetter = nw && old && Number(nw.false_alarms_per_day) < Number(old.false_alarms_per_day);
  const why = !nw || !old ? `평가를 통과했습니다 · 지금 모델 v${cv} 와 비교해 보고 교체하세요`
    : c.fixed?.length && !worse.length ? `지금 모델(v${cv})이 놓치던 ${ko('kind', c.fixed[0].kind)} 장애를 잡아서 교체를 권합니다`
    : faBetter && !worse.length ? `헛알림이 줄어서 교체를 권합니다 (${perDay(old.false_alarms_per_day)} → ${perDay(nw.false_alarms_per_day)})`
    : better.length && !worse.length ? `지금 모델(v${cv})보다 나아서 교체를 권합니다`
    : better.length ? `좋아진 점과 나빠진 점이 함께 있습니다 · 보고 정해 주세요`
    : `지금 모델(v${cv})과 결과가 같습니다 · 최근 데이터로 기준을 다시 맞춘 모델`;
  title = `새 이상 탐지 모델 v${v} · ${why}`;
  blocks.push(head('info', title));
  blocks.push(todo(`[v${v} 로 교체]를 누르면 3~5분 안에 바뀝니다. 그대로 두면 지금 모델(v${cv})을 계속 씁니다.` + (better.length || !nw ? '' : ' 성능 차이가 없으니 급하지 않습니다.')));
  if (better.length) blocks.push(sec('*좋아진 점*\n' + better.slice(0, 3).map(t => '• ' + t).join('\n')));
  if (nw && old) blocks.push(sec(worse.length ? '*나빠진 점*\n' + worse.slice(0, 3).map(t => '• ' + t).join('\n') : '*나빠진 점* 없음'));
}

// 같은 데이터로 잰 두 모델 (또는 새 모델만)
if (ok && nw) {
  const vs = x => old ? `v${cv} ${x}` : null;
  const kinds = Object.entries(nw.by_kind ?? {}).map(([k, [d, t]]) =>
    [`${ko('kind', k)} 장애`, `${d} / ${t}건`, old?.by_kind?.[k] ? vs(`${old.by_kind[k][0]} / ${old.by_kind[k][1]}건`) : null]);
  blocks.push(sec(old ? `*같은 데이터로 두 모델을 잰 결과* (새 모델 v${v ?? '-'} · 비교 v${cv})` : '*평가 결과*'));
  blocks.push(fields([
    ['잡은 장애', caught(nw), vs(caught(old))],
    ['헛알림 (평온할 때 울림)', perDay(nw.false_alarms_per_day), vs(perDay(old?.false_alarms_per_day))],
    ...kinds.slice(0, 6),
  ]));
}
// 바뀐 것: 학습 데이터 구성을 지금 모델의 학습과 비교
if (ok && passed && c && champ?.data) {
  const days = rows => has(rows) ? Number(rows) / 1440 : null;
  const nd = days(r.data?.final_train_rows), od = days(champ.data.final_train_rows);
  const ch = [];
  if (has(nd) && has(od) && Math.abs(nd - od) >= 0.1) ch.push(`정상 데이터 ${od.toFixed(1)}일 → ${nd.toFixed(1)}일`);
  const ok_ = champ.eval_minutes_by_kind ?? null;
  for (const [k, m] of Object.entries(c.eval_minutes_by_kind ?? {}))
    if (ok_ && !(ok_[k] > 0)) ch.push(`학습·평가에 ${ko('kind', k)} 장애 구간이 처음 들어감 (${m}분)`);
  if (ch.length) blocks.push(sec('*바뀐 것*\n' + ch.slice(0, 3).map(t => '• ' + t).join('\n')));
}
if (ok && passed && c?.checks?.length) blocks.push(ctx(`교체 기준 ${c.checks.length}개 모두 통과 · 세부 지표(F1·교차 검증·기준선 비교)는 스레드에`));
if (r.summary_error) blocks.push(ctx(`MLflow 에서 결과를 읽지 못했습니다: ${String(r.summary_error).slice(0, 160)}`));

const buttons = [];
if (ok && passed && v && (!cv || String(cv) !== String(v))) buttons.push(promoteBtn(v));
if (!ok || !passed) buttons.push(retrainBtn);
buttons.push(linkBtn('MLflow', `${MLFLOW_UI}/#/models/demo-anomaly`));
blocks.push({ type: 'actions', elements: buttons });
const span = r.data?.data_start ? `학습 데이터 ${kst(r.data.data_start)} ~ ${kst(r.data.data_end)} · ` : '';
blocks.push(ctx(`${span}\`${r.workflow}\``));

// 스레드 댓글: 세부 지표 전부
const lines = [];
if (ok && has(r.f1)) {
  lines.push(`*세부 지표* (평가 데이터: 정상 뒤쪽 + 장애 구간 ${r.data?.test_anomaly_rows ?? '?'}분)`);
  lines.push(`• F1 ${Number(r.f1).toFixed(2)} · precision ${Number(r.precision).toFixed(2)} · recall ${Number(r.recall).toFixed(2)}` +
    (old ? ` · v${cv} 같은 데이터 F1 ${Number(old.f1).toFixed(2)}` : ''));
  const rk = Object.entries(r.recall_by_kind ?? {}).map(([k, x]) => `${ko('kind', k)} ${pctOf(x)}`).join(' · ');
  if (rk) lines.push(`• 장애 종류별 잡은 분 비율: ${rk}`);
  if (has(r.false_alarm_minutes)) lines.push(`• 헛알림 ${r.false_alarm_minutes}분 (${r.false_alarm_events}건, 정상 ${r.normal_days}일 중)` +
    (has(r.champion_false_alarm_minutes) ? ` · v${cv} ${r.champion_false_alarm_minutes}분` : ''));
  if (has(r.cv_false_alarm_minutes)) lines.push(`• 헛알림 교차 검증 (정상 ${r.cv_normal_days}일 전체): ${r.cv_false_alarm_minutes}분 (${r.cv_false_alarm_events}건)`);
  if (has(nw?.late_median)) lines.push(`• 알아챈 시간: 중앙값 ${mins(AMBIGUOUS + nw.late_median)}, 최대 ${mins(AMBIGUOUS + nw.late_max)} (장애 시작부터)`);
  const rp = r.replay;
  if (rp && has(rp.minutes)) lines.push(`• 최근 24시간 다시 돌림 (${rp.minutes}분): 이상 판정 새 모델 ${rp.new_anomaly_minutes}분, v${cv} ${rp.champion_anomaly_minutes}분\n` +
    `    ◦ 새 모델만 울림: 장애 중 ${rp.only_new_in_trouble}분, 평온할 때 ${rp.only_new_in_quiet}분\n    ◦ v${cv} 만 울림: 장애 중 ${rp.only_champion_in_trouble}분, 평온할 때 ${rp.only_champion_in_quiet}분`);
  lines.push(`• 단순 기준선 비교: z-score F1 ${Number(r.baseline_f1 ?? 0).toFixed(2)}, IsolationForest 단독 F1 ${Number(r.iforest_f1 ?? 0).toFixed(2)}`);
  if (c?.checks?.length) lines.push('*교체 기준*\n' + c.checks.map(k => `${k.ok ? ':white_check_mark:' : ':x:'} ${k.label}: ${k.value} (기준 ${k.limit})`).join('\n'));
}
const followup = lines.length ? { text: lines.join('\n').slice(0, 2900) } : null;

// 결과 카드는 항상 채널에 새 메시지로 올린다 (thread_ts 없음). 요청한 스레드에 달면, 그 카드의 버튼으로 시작한
// 다음 재학습 결과도 같은 스레드에 달려 오래된 스레드 하나에 계속 쌓인다 (11-27). 승격 진행 상황은 이 카드의 스레드에 달린다.
// KubeScope 채널에도 (mlops 네임스페이스 채널이 고른다). 교체·다시 학습 버튼은 KubeScope 에서 눌러도 같은 규칙(operator)으로 처리된다.
const kubescope = { kind: 'bot', title: String(title).replace(/:[a-z_]+:\s*/g, '').replace(/[*`]/g, '').slice(0, 280), thread: `mlops-${r.workflow ?? r.version ?? ''}`,
  severity: r.status === 'Succeeded' ? 'info' : 'warning', labels: { alertname: 'ModelTrained', category: 'mlops', namespace: 'mlops', model: String(r.model ?? 'demo-anomaly') } };
return [{ json: { channel: r.slack?.channel ?? null, thread_ts: null, text: title, blocks, followup, kubescope,
  audit: { flow: 'wf-04-mlops', result: `training:${r.status}`, workflow: r.workflow, version: r.version ?? null, f1: r.f1 ?? null } } }];
"""

REQUEST = """
// WF-01 이 넘긴 이벤트 → 할 일. 재학습·승격은 operator 만.
const ev = $json;
const id = ev.action?.id ?? '';
let op = 'status';
if (ev.type === 'button_click') {
  if (id === 'mlops_link') return [];  // 링크 버튼은 브라우저가 연다. 할 일 없음
  op = id === 'mlops_retrain' ? 'retrain' : id === 'mlops_promote' ? 'promote' : 'unknown';
}
if ((op === 'retrain' || op === 'promote') && ev.role !== 'operator') op = 'deny';
return [{ json: { ...ev, op, version: op === 'promote' ? String(ev.action?.value ?? '') : null } }];
"""

STATUS_CARD = CARD_LIB + r"""
// 최근 모델 버전 5개 (태그 test_f1, alias) → 상태 카드
const req = $('요청 정리').item.json;
const vs = $json.statusCode === 200 ? ($json.body.model_versions ?? []) : null;
if (!vs) return [{ json: { channel: req.channel_id, thread_ts: req.thread_id, text: `MLflow 조회 실패 (${$json.statusCode})` } }];
const tag = (v, k) => (v.tags ?? []).find(t => t.key === k)?.value;
const champ = vs.find(v => (v.aliases ?? []).includes('champion'));
const chall = vs.find(v => (v.aliases ?? []).includes('challenger'));
// 별칭: champion = 지금 쓰는 모델, challenger = 평가를 통과해 교체를 기다리는 모델
const lines = vs.map(v => {
  const al = (v.aliases ?? []).includes('champion') ? ' · *지금 쓰는 모델*' : (v.aliases ?? []).includes('challenger') ? ' · 교체 대기' : '';
  const f1 = tag(v, 'test_f1');
  return `• v${v.version} · ${kst(Number(v.creation_timestamp))} 학습${has(f1) ? ` · 정확도(F1) ${Number(f1).toFixed(2)}` : ''}${al}`;
});
const waiting = chall && (!champ || chall.version !== champ.version);
const title = champ ? `이상 탐지 모델 · 지금 쓰는 모델 v${champ.version}` + (waiting ? ` · 교체 대기 v${chall.version}` : '') : '이상 탐지 모델 · 아직 쓰는 모델이 없습니다';
const blocks = [head('info', title)];
blocks.push(waiting ? todo(`v${chall.version} 의 학습 결과 글에서 비교를 보고 [v${chall.version} 로 교체]`) : todo('', '교체를 기다리는 모델이 없습니다.'));
blocks.push(sec(`*최근 버전*\n${lines.join('\n') || '등록된 버전 없음'}`));
const buttons = [retrainBtn];
if (waiting) buttons.unshift(promoteBtn(chall.version));
buttons.push(linkBtn('MLflow', `${MLFLOW_UI}/#/models/demo-anomaly`));
blocks.push({ type: 'actions', elements: buttons });
blocks.push(ctx('다시 학습은 2~3분 걸리고 결과는 채널에 새 글로 올라옵니다. 매주 월요일 03:00 에도 자동으로 학습합니다. 학습·교체는 운영자만 할 수 있습니다. 정확도는 모델마다 다른 데이터로 잰 값이라 서로 견주지 않습니다.'))
return [{ json: { channel: req.channel_id, thread_ts: req.thread_id, text: title, blocks,
  audit: { flow: 'wf-04-mlops', result: 'status', user_id: req.user_id } } }];
"""

SUBMIT_BODY = (
    "={{ JSON.stringify({ apiVersion: 'argoproj.io/v1alpha1', kind: 'Workflow', metadata: { generateName: 'anomaly-train-', "
    "namespace: 'mlops', labels: { 'kube-chatops/trigger': 'slack' }, annotations: { 'kube-chatops/requested-by': $json.user_id } }, "
    "spec: { workflowTemplateRef: { name: 'anomaly-train' }, arguments: { parameters: ["
    "{ name: 'slack-channel', value: $json.channel_id }, { name: 'slack-thread', value: $json.thread_id }] } } }) }}"
)
RETRAIN_REPLY = """
const req = $('요청 정리').item.json;
const ok = $json.statusCode === 201;
const name = $json.body?.metadata?.name;
return [{ json: { channel: req.channel_id, thread_ts: req.thread_id,
  text: ok ? `:gear: <@${req.user_id}> 요청으로 다시 학습을 시작했습니다. 2~3분 뒤 결과가 채널에 새 글로 올라옵니다. (\\`${name}\\`)`
           : `:warning: 다시 학습을 시작하지 못했습니다. 잠시 뒤 다시 눌러 주세요. 계속 안 되면 mlops 네임스페이스의 워크플로 권한을 확인하세요. (쿠버네티스 ${$json.statusCode}: ${String($json.body?.message ?? '').slice(0, 120)})`,
  audit: { flow: 'wf-04-mlops', result: ok ? 'retrain:submitted' : 'retrain:error', user_id: req.user_id, workflow: name ?? null, k8s_status: $json.statusCode } } }];
"""
DENY_REPLY = """
const req = $json;
const ROLE = { operator: '운영자', viewer: '보기 전용' };
const text = req.op === 'deny' ? `:no_entry: 학습과 모델 교체는 운영자만 할 수 있습니다. <@${req.user_id}> 님은 ${ROLE[req.role] ?? req.role} 권한입니다. 필요하면 운영자에게 요청하세요.` : '알 수 없는 버튼입니다.';
return [{ json: { channel: req.channel_id, thread_ts: req.thread_id, text, audit: { flow: 'wf-04-mlops', result: req.op, user_id: req.user_id, role: req.role } } }];
"""

# 승격 버튼이 달린 글(학습 결과 카드, 상태 카드)을 고친다: 누른 버전의 버튼을 상태 한 줄로 바꾼다.
#   진행 중 → 버튼 없음 / 완료 → "v8 로 되돌리기" 버튼 (나중에 다른 버전으로 옮긴 뒤 돌아올 때) / 실패 → 원래 버튼 그대로.
# 글의 원래 블록은 chat-gateway 가 버튼 이벤트에 실어 준다 (없으면 ts 가 비어 gateway 가 거절하고 흐름은 계속된다).
CARD_EDIT = r"""
function cardEdit(p, status, button) {
  const kst = new Date().toLocaleString('ko-KR', { timeZone: 'Asia/Seoul', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
  const src = (p.message?.blocks ?? []).filter(b => b.block_id !== `promote_status_${p.version}`);
  const out = [];
  for (const b of src) {
    if (b.type !== 'actions' || !(b.elements ?? []).some(e => e.action_id === 'mlops_promote' && String(e.value) === String(p.version))) { out.push(b); continue; }
    out.push({ type: 'context', block_id: `promote_status_${p.version}`, elements: [{ type: 'mrkdwn', text: `${status} · ${kst}` }] });
    const elements = b.elements.map(e => {
      if (e.action_id !== 'mlops_promote' || String(e.value) !== String(p.version)) return e;
      if (button === 'keep') return e;
      if (button === 'rollback') return { type: 'button', action_id: 'mlops_promote', value: String(p.version),
        text: { type: 'plain_text', text: `v${p.version} 로 되돌리기` },
        confirm: { title: { type: 'plain_text', text: `v${p.version} 로 되돌리기` }, confirm: { type: 'plain_text', text: '전환' }, deny: { type: 'plain_text', text: '취소' },
          text: { type: 'mrkdwn', text: `서빙 모델을 v${p.version} 로 바꾸는 커밋을 올립니다. 이미 v${p.version} 가 서빙 중이면 아무 일도 하지 않습니다.` } } };
      return null;
    }).filter(Boolean);
    if (elements.length) out.push({ ...b, elements });
  }
  return { channel: p.channel_id, ts: src.length ? (p.message_ts ?? null) : null, text: p.message?.text || `demo-anomaly v${p.version}`, blocks: out };
}
"""
CARD_PROGRESS = CARD_EDIT + """
const p = $('커밋 완료').item.json;
return [{ json: { card: cardEdit(p, `:hourglass_flowing_sand: *v${p.version} 로 교체하는 중* · <@${p.user_id}> 승인 · 3~5분`, 'none') } }];
"""
CARD_DONE = CARD_EDIT + """
const p = $('반영 확인').item.json;
return [{ json: { card: cardEdit(p, `:large_green_circle: *v${p.version} 로 교체됨* · <@${p.user_id}> 승인`, 'rollback') } }];
"""
CARD_TIMEOUT = CARD_EDIT + """
const p = $('반영 확인').item.json;
return [{ json: { card: cardEdit(p, `:large_orange_circle: *v${p.version} 교체가 15분 안에 끝나지 않음* · 스레드 참고 · <@${p.user_id}>`, 'keep') } }];
"""
CARD_BODY = "={{ JSON.stringify($json.card) }}"

PROMOTE_PREP = """
// 승격할 버전의 모델 위치(storage_uri 태그)와 model id. 이미 champion 이면 멈춘다.
const req = $('요청 정리').item.json;
if ($json.statusCode !== 200) throw new Error(`MLflow 버전 조회 실패: v${req.version} ${$json.statusCode}`);
const mv = $json.body.model_version;
const uri = (mv.tags ?? []).find(t => t.key === 'storage_uri')?.value;
const f1 = (mv.tags ?? []).find(t => t.key === 'test_f1')?.value;
const modelId = String(mv.source ?? '').replace(/^models:\\//, '');
if (!uri || !/^s3:\\/\\/mlops\\/mlflow\\/[\\w/.-]+$/.test(uri)) throw new Error(`v${req.version} 에 올바른 storage_uri 태그가 없다: ${uri}`);
return [{ json: { ...req, storage_uri: uri, model_id: modelId, f1, already: (mv.aliases ?? []).includes('champion') } }];
"""
EDIT_FILE = """
// 배포 저장소의 InferenceService 에서 STORAGE_URI 값과 '지금:' 주석 한 줄만 바꾼다.
const p = $('승격 준비').item.json;
if ($json.statusCode !== 200) throw new Error(`GitHub 파일 읽기 실패 ${$json.statusCode}: ${JSON.stringify($json.body).slice(0, 200)}`);
const src = Buffer.from($json.body.content, 'base64').toString('utf8');
const kst = new Date().toLocaleString('ko-KR', { timeZone: 'Asia/Seoul', hour12: false });
let out = src.replace(/(- name: STORAGE_URI\\n\\s*value: )\\S+/, `$1${p.storage_uri}`);
out = out.replace(/^#   지금: .*$/m, `#   지금: demo-anomaly v${p.version} (MLflow model ${p.model_id}, 평가 F1 ${p.f1 ?? '-'}, ${kst} Slack 승인)`);
if (out === src) throw new Error('파일이 바뀌지 않았다 (이미 이 버전이거나 STORAGE_URI 줄을 못 찾음)');
if (!out.includes(p.storage_uri)) throw new Error('STORAGE_URI 줄을 못 찾았다');
return [{ json: { ...p, put: { message: `mlops: demo-anomaly v${p.version} 승격 (Slack 승인)\\n\\nMLflow model ${p.model_id}, 평가 F1 ${p.f1 ?? '-'}\\nSTORAGE_URI ${p.storage_uri}`,
  content: Buffer.from(out, 'utf8').toString('base64'), sha: $json.body.sha, branch: '@default' } } }];
"""
COMMITTED = """
const p = $('파일 고치기').item.json;
if (![200, 201].includes($json.statusCode)) throw new Error(`GitHub 커밋 실패 ${$json.statusCode}: ${JSON.stringify($json.body).slice(0, 300)}`);
const sha = $json.body.commit.sha;
return [{ json: { ...p, commit: sha, channel: p.channel_id, thread_ts: p.thread_id,
  text: `:hourglass_flowing_sand: <@${p.user_id}> 승인으로 v${p.version} 로 교체를 시작했습니다. 배포 검사를 거쳐 보통 3~5분 뒤 바뀌고, 끝나면 여기에 알립니다. (변경 기록 <${$json.body.commit.html_url}|${sha.slice(0, 7)}>)` } }];
"""
CHECK = """
// 예측 서버가 새 모델로 답하는지. 15번(약 15분)까지 기다린다.
const p = $('커밋 완료').item.json;
const served = $json.body?.model_version ?? null;
const tries = $runIndex + 1;
return [{ json: { ...p, served, tries, done: served === p.model_id, give_up: served !== p.model_id && tries >= 15 } }];
"""
DONE_REPLY = """
const p = $('반영 확인').item.json;
const ok = $json.statusCode === 200;
return [{ json: { channel: p.channel_id, thread_ts: p.thread_id,
  text: ok ? `:large_green_circle: 이제 v${p.version} 로 이상 탐지를 합니다. 되돌리려면 이전 버전 카드의 [되돌리기] 버튼을 누르세요.`
           : `:large_orange_circle: v${p.version} 로 이상 탐지를 시작했지만 MLflow 에 "지금 쓰는 모델" 표시를 옮기지 못했습니다 (MLflow ${$json.statusCode}). 다음 학습이 v${p.version} 과 비교하지 못할 수 있으니 MLflow 에서 v${p.version} 에 별칭 champion 을 붙여 주세요.`,
  audit: { flow: 'wf-04-mlops', result: ok ? 'promote:done' : 'promote:alias_error', user_id: p.user_id, version: p.version, commit: p.commit } } }];
"""
TIMEOUT_REPLY = """
const p = $json;
return [{ json: { channel: p.channel_id, thread_ts: p.thread_id,
  text: `:large_orange_circle: 15분이 지나도 v${p.version} 로 바뀌지 않았습니다. 이상 탐지는 이전 모델로 계속합니다.\n*할 일:* 배포 검사(CI)와 Argo CD 앱 kube-chatops-mlops-anomaly-serve 가 실패했는지 확인\n_변경 기록 ${String(p.commit).slice(0, 7)} · 예측 서버 응답 ${p.served ?? '없음'}_`,
  audit: { flow: 'wf-04-mlops', result: 'promote:timeout', user_id: p.user_id, version: p.version, commit: p.commit } } }];
"""
ALREADY_REPLY = """
const p = $json;
return [{ json: { channel: p.channel_id, thread_ts: p.thread_id, text: `v${p.version}: 이미 지금 쓰는 모델입니다. 할 일이 없습니다.`,
  audit: { flow: 'wf-04-mlops', result: 'promote:already', user_id: p.user_id, version: p.version } } }];
"""
AUDIT_04 = """
return [{ json: { ...($('Slack 글 정리').item.json.audit ?? { flow: 'wf-04-mlops', result: 'reply' }), slack_status: $json.statusCode, execution_id: $execution.id } }];
"""
# 글마다 followup({text, blocks}) 이 있으면 방금 올린 글의 스레드에 댓글로 단다 (세부 지표처럼 본문에서 뺀 것).
# 'Slack 글' 의 n 번째 응답은 'Slack 글 정리' 의 n 번째 글이다.
FOLLOWUP = """
const sent = $('Slack 글 정리').all();
return $input.all().map((r, i) => ({ r, f: sent[i]?.json?.followup })).filter(({ r, f }) => f && r.json.statusCode === 200 && r.json.body?.ts)
  .map(({ r, f }) => ({ json: { channel: r.json.body.channel, thread_ts: r.json.body.ts, text: f.text, blocks: f.blocks ?? null } }));
"""
# 모든 항목을 그대로 넘긴다. (예전 `[{ json: $json }]` 은 첫 항목만 넘겨, 정책 제안이 둘이면 카드가 하나만 갔다)
PASS = "return $input.all();"
# kubescope: 있으면 chat-gateway 가 KubeScope 채널에도 보낸다 (없으면 null)
POST_SLACK = "={{ JSON.stringify({ channel: $json.channel, thread_ts: $json.thread_ts, text: $json.text, blocks: $json.blocks ?? null, kubescope: $json.kubescope ?? null }) }}"

mlops = workflow(W, "WF-04 mlops (재학습과 승격)", [
    webhook(W, "학습 결과", (0, 0), "mlops", "hook_mlops"),
    code(W, "결과 카드", (220, 0), RESULT_CARD),
    node(W, "WF-01 에서 호출", "n8n-nodes-base.executeWorkflowTrigger", 1.1, (0, 400), {"inputSource": "passthrough"}),
    code(W, "요청 정리", (220, 400), REQUEST),
    if_true(W, "상태?", (440, 400), "={{ $json.op === 'status' }}"),
    http(W, "버전 목록", (660, 300), "GET",
         f"={{{{ '{MLFLOW}/api/2.0/mlflow/model-versions/search?max_results=5&order_by=version_number%20DESC&filter=' + encodeURIComponent(\"name='{MODEL_NAME}'\") }}}}",
         None, None),
    code(W, "상태 카드", (880, 300), STATUS_CARD),
    if_true(W, "재학습?", (660, 500), "={{ $json.op === 'retrain' }}"),
    http(W, "워크플로 제출", (880, 450), "POST", f"{K8S}/apis/argoproj.io/v1alpha1/namespaces/mlops/workflows", SUBMIT_BODY, "k8s"),
    code(W, "재학습 답장", (1100, 450), RETRAIN_REPLY),
    if_true(W, "승격?", (880, 650), "={{ $json.op === 'promote' }}"),
    code(W, "권한 없음", (1100, 800), DENY_REPLY),
    http(W, "버전 조회", (1100, 650), "GET",
         f"={{{{ '{MLFLOW}/api/2.0/mlflow/model-versions/get?name={MODEL_NAME}&version=' + encodeURIComponent($json.version) }}}}", None, None),
    code(W, "승격 준비", (1320, 650), PROMOTE_PREP),
    if_true(W, "이미 champion?", (1540, 650), "={{ $json.already }}"),
    code(W, "이미 서빙 중", (1760, 800), ALREADY_REPLY),
    http(W, "파일 읽기", (1760, 600), "GET", GITHUB_FILE, None, "gateway"),
    code(W, "파일 고치기", (1980, 600), EDIT_FILE),
    http(W, "커밋", (2200, 600), "PUT", GITHUB_FILE, "={{ JSON.stringify($json.put) }}", "gateway"),
    code(W, "커밋 완료", (2420, 600), COMMITTED),
    http(W, "커밋 알림", (2640, 600), "POST", f"{GATEWAY}/slack/post", POST_SLACK, "gateway"),
    code(W, "카드: 진행 중", (2640, 780), CARD_PROGRESS),
    http(W, "카드 고치기 (진행)", (2860, 780), "POST", f"{GATEWAY}/slack/update", CARD_BODY, "gateway"),
    code(W, "카드: 완료", (3960, 380), CARD_DONE),
    http(W, "카드 고치기 (완료)", (4180, 380), "POST", f"{GATEWAY}/slack/update", CARD_BODY, "gateway"),
    code(W, "카드: 시간 초과", (3960, 880), CARD_TIMEOUT),
    http(W, "카드 고치기 (시간 초과)", (4180, 880), "POST", f"{GATEWAY}/slack/update", CARD_BODY, "gateway"),
    node(W, "1분 대기", "n8n-nodes-base.wait", 1.1, (2860, 600), {"amount": 60, "unit": "seconds"}, webhookId=nid(W, "wait/hook")),
    http(W, "서빙 모델 확인", (3080, 600), "POST", MODEL_PREDICT,
         "={{ JSON.stringify({ instances: [{ rps: 1, error_ratio: 0, p95_seconds: 0.01, mem_ratio: 0.1 }] }) }}", None, timeout_ms=10000),
    code(W, "반영 확인", (3300, 600), CHECK),
    if_true(W, "반영됨?", (3520, 600), "={{ $json.done }}"),
    http(W, "champion 지정", (3740, 500), "POST", f"{MLFLOW}/api/2.0/mlflow/registered-models/alias",
         f"={{{{ JSON.stringify({{ name: '{MODEL_NAME}', alias: 'champion', version: String($json.version) }}) }}}}", None),
    code(W, "완료 답장", (3960, 500), DONE_REPLY),
    if_true(W, "포기?", (3740, 750), "={{ $json.give_up }}"),
    code(W, "시간 초과", (3960, 750), TIMEOUT_REPLY),
    code(W, "Slack 글 정리", (4180, 300), PASS),
    http(W, "Slack 글", (4400, 300), "POST", f"{GATEWAY}/slack/post", POST_SLACK, "gateway"),
    code(W, "감사 기록", (4620, 300), AUDIT_04),
    call_audit(W, "감사 (WF-99)", (4840, 300)),
    code(W, "스레드 댓글", (4620, 120), FOLLOWUP),
    http(W, "스레드 댓글 올리기", (4840, 120), "POST", f"{GATEWAY}/slack/post", POST_SLACK, "gateway"),
], links(
    ("학습 결과", "결과 카드"), ("결과 카드", "Slack 글 정리"),
    ("WF-01 에서 호출", "요청 정리"), ("요청 정리", "상태?"),
    ("상태?", "버전 목록", 0), ("상태?", "재학습?", 1),
    ("버전 목록", "상태 카드"), ("상태 카드", "Slack 글 정리"),
    ("재학습?", "워크플로 제출", 0), ("재학습?", "승격?", 1),
    ("워크플로 제출", "재학습 답장"), ("재학습 답장", "Slack 글 정리"),
    ("승격?", "버전 조회", 0), ("승격?", "권한 없음", 1), ("권한 없음", "Slack 글 정리"),
    ("버전 조회", "승격 준비"), ("승격 준비", "이미 champion?"),
    ("이미 champion?", "이미 서빙 중", 0), ("이미 champion?", "파일 읽기", 1), ("이미 서빙 중", "Slack 글 정리"),
    ("파일 읽기", "파일 고치기"), ("파일 고치기", "커밋"), ("커밋", "커밋 완료"), ("커밋 완료", "커밋 알림"),
    ("커밋 알림", "1분 대기"), ("커밋 완료", "카드: 진행 중"), ("카드: 진행 중", "카드 고치기 (진행)"),
    ("champion 지정", "카드: 완료"), ("카드: 완료", "카드 고치기 (완료)"),
    ("포기?", "카드: 시간 초과", 0), ("카드: 시간 초과", "카드 고치기 (시간 초과)"), ("1분 대기", "서빙 모델 확인"), ("서빙 모델 확인", "반영 확인"), ("반영 확인", "반영됨?"),
    ("반영됨?", "champion 지정", 0), ("반영됨?", "포기?", 1),
    ("champion 지정", "완료 답장"), ("완료 답장", "Slack 글 정리"),
    ("포기?", "시간 초과", 0), ("포기?", "1분 대기", 1), ("시간 초과", "Slack 글 정리"),
    ("Slack 글 정리", "Slack 글"), ("Slack 글", "감사 기록"), ("감사 기록", "감사 (WF-99)"),
    ("Slack 글", "스레드 댓글"), ("스레드 댓글", "스레드 댓글 올리기"),
))

# ---------------- WF-06 policy ----------------
# 정책 제안 학습(ml/policy-learn, Argo)이 낸 제안 → 승인 카드 → 승인하면 PR.
# 들어오는 길 두 개.
#  1) 학습이 끝나면 webhook(policy) → 제안마다 카드 하나 ("이런 공격이 있었다 → 앞으로 이렇게 막자", 차단으로 PR / 무시)
#  2) WF-01 에서 호출: policy_approve / policy_ignore 버튼. operator 만.
# 승인: 버튼 값(제안 id, 틀, 값)을 여기서 다시 검사하고 YAML 을 여기서 만든다. 학습이 보낸 글을 그대로 파일에 쓰지 않는다
#       (기록은 공격자가 쓴 글이다). 브랜치 policy/<id> → 파일 고치기 → PR. 머지는 사람이 한다.
#   exec-deny, path-delete-deny → 저장소 연결 policy 의 파일, 제안마다 하나 (@file:<제안 id>, 클러스터 TracingPolicy, 라벨 enforce 대상)
#   label-enforce               → 저장소 연결 workloads 의 <네임스페이스>/<워크로드>/deployment.yaml 라벨 한 줄 (audit → enforce)
#   exec-allow                  → 저장소 연결 policy 의 파일 (네임스페이스 TracingPolicyNamespaced, 그 워크로드만, 평소 목록 밖 실행을 기록만).
#                                 경로 목록은 버튼에 다 담지 못해 학습이 MLflow 태그 values.<제안 id> 에 두고, 승인할 때 읽어 다시 검사한다.
# GitHub 호출은 chat-gateway 가 한다. 어느 저장소·파일·브랜치인지와 PR 만 되는지는 연결 목록이 정한다 (여기서는 연결 이름만 안다).
# 결정은 MLflow 등록 모델 tetragon-policy 의 태그 decision.<id> = <ignored|pr:번호>|<틀>|<값,값> 에 남긴다. 학습이 읽어 다시 제안하지 않는다.
W = WF["policy"]
GITHUB_API = REPOS
POLICY_LIB = r"""
const MLFLOW_UI = '__MLFLOW_UI__';
const POLICY = 'policy', WORKLOADS = 'workloads';  // chat-gateway 의 저장소 연결 이름
const GUARD = 'kube-chatops.io/runtime-guard';
// ml/policy-learn 의 risk.py 와 같은 검사 (둘 다 통과해야 파일에 들어간다)
const FORBIDDEN_EXEC = new Set(['sh', 'bash', 'dash', 'ash', 'zsh', 'ksh', 'busybox', 'python', 'python3', 'java', 'node', 'php', 'ruby', 'perl', 'go',
  'uvicorn', 'gunicorn', 'nginx', 'apache2', 'httpd', 'caddy', 'sleep', 'env', 'timeout', 'tini', 'dumb-init', 'pause']);
const FORBIDDEN_PATH = new Set(['/', '/tmp/', '/proc/', '/dev/', '/sys/', '/run/', '/var/', '/var/tmp/', '/home/']);
const TEMPLATE_KO = { 'label-enforce': '라벨 audit → enforce', 'exec-deny': '실행 차단', 'path-delete-deny': '지우기 차단', 'exec-allow': '평소 실행 목록 (기록)' };
// exec-allow 값: [네임스페이스/워크로드, 워크로드 라벨 키=값, 실행 파일 전체 경로 1~64개 (정렬, 겹침 없음)]. risk.validate_allow 와 같다.
const APP_LABELS = ['app.kubernetes.io/name', 'app'];
const okWorkload = v => /^[a-z0-9-]{1,63}\/[a-z0-9.-]{1,253}$/.test(v);
const okSelector = v => { const i = String(v).indexOf('='); return i > 0 && APP_LABELS.includes(v.slice(0, i)) && /^[A-Za-z0-9]([A-Za-z0-9._-]{0,61}[A-Za-z0-9])?$/.test(v.slice(i + 1)); };
const okAllowPath = v => /^\/[a-zA-Z0-9._\/+-]{2,200}$/.test(v) && !v.includes('..') && !v.includes('//') && !v.endsWith('/');
// 버튼에는 앞의 둘(워크로드, 라벨)만 담는다
function invalidHead(values) {
  return Array.isArray(values) && values.length === 2 && okWorkload(values[0]) && okSelector(values[1]) ? null : '워크로드와 라벨 모양이 아닙니다';
}
function invalid(template, values) {
  if (!Object.hasOwn(TEMPLATE_KO, template)) return '모르는 틀';
  if (template === 'exec-allow') {
    if (!Array.isArray(values) || values.length < 3 || values.length > 66 || values.some(v => typeof v !== 'string')) return '값은 워크로드, 라벨, 경로 1~64개여야 합니다';
    const head = invalidHead(values.slice(0, 2));
    if (head) return head;
    const paths = values.slice(2), bad = paths.filter(v => !okAllowPath(v));
    if (bad.length) return `받을 수 없는 경로: ${bad.slice(0, 5).map(v => String(v).slice(0, 60)).join(', ')}`;
    if (paths.some((v, i) => i > 0 && !(paths[i - 1] < v))) return '경로는 겹치지 않고 정렬돼 있어야 합니다';
    return null;
  }
  if (!Array.isArray(values) || values.length < 1 || values.length > 8 || new Set(values).size !== values.length || values.some(v => typeof v !== 'string')) return '값은 1~8개, 겹치지 않는 글이어야 합니다';
  const bad = values.filter(v => {
    if (template === 'exec-deny') return !/^[a-z0-9][a-z0-9._+-]{0,31}$/.test(v) || FORBIDDEN_EXEC.has(v) || FORBIDDEN_EXEC.has(v.replace(/[\d.]+$/, ''));
    if (template === 'path-delete-deny') return !/^\/[a-z0-9._\/-]{1,62}\/$/.test(v) || FORBIDDEN_PATH.has(v) || v.includes('..') || v.includes('//');
    return !/^[a-z0-9-]{1,63}\/[a-z0-9.-]{1,253}$/.test(v) || values.length !== 1;
  });
  return bad.length ? `받을 수 없는 값: ${bad.map(v => String(v).slice(0, 40)).join(', ')}` : null;
}
const clean = (t, n = 160) => String(t ?? '').replace(/[`<>*_~|\n\r]/g, ' ').slice(0, n);
const sec = t => ({ type: 'section', text: { type: 'mrkdwn', text: String(t).slice(0, 2900) } });
const ctx = t => ({ type: 'context', elements: [{ type: 'mrkdwn', text: String(t).slice(0, 2900) }] });
""".replace("__MLFLOW_UI__", MLFLOW_UI)

POLICY_CARDS = POLICY_LIB + r"""
// 학습이 보낸 결과 → 제안마다 카드 하나 (최대 5개). 실패면 알림 한 줄.
// 사례 출처: 근거가 어느 사건에서 왔나. 사람이 격리 버튼으로 격리한 세션(감사 기록), 자동 격리, 감사 기록 없는 격리 파드, 커널 차단 세션.
// "사람이 격리한 세션 1건 (@사용자, 12월 13일 03:25) · 커널 차단 세션 2건"
const kstOf = t => { const d = new Date(t); if (isNaN(d)) return '시각 모름'; const k = new Date(d.getTime() + 9 * 3600e3), z = n => String(n).padStart(2, '0');
  return `${k.getUTCMonth() + 1}월 ${k.getUTCDate()}일 ${z(k.getUTCHours())}:${z(k.getUTCMinutes())}`; };
const whoOf = by => /^U[A-Z0-9]{4,20}$/.test(String(by ?? '')) ? `<@${by}>` : /^kubescope:[0-9a-f-]{36}$/.test(String(by ?? '')) ? 'KubeScope 사용자' : '누군지 모름';
function cases(c) {
  const qs = Array.isArray(c?.quarantines) ? c.quarantines : [];
  const human = qs.filter(q => q?.kind === 'human'), auto = qs.filter(q => q?.kind === 'auto').length, label = qs.filter(q => q?.kind === 'label').length;
  const blocked = Number(c?.blocked_sessions ?? 0) || 0;
  return [human.length ? `사람이 격리한 세션 ${human.length}건 (${human.slice(0, 3).map(q => `${whoOf(q.by)}, ${kstOf(q.time)}`).join('; ')}${human.length > 3 ? ' 외' : ''})` : '',
    auto ? `자동 격리 ${auto}건` : '', label ? `격리된 파드 ${label}건 (감사 기록 없음)` : '', blocked ? `커널 차단 세션 ${blocked}건` : ''].filter(Boolean).join(' · ');
}
const r = $json.body ?? {};
const channel = r.slack?.channel ?? null;
if (r.status !== 'Succeeded') {
  const text = `:red_circle: *실패* · 정책 제안 학습이 끝나지 못했습니다. 이번 주에는 새 제안이 없습니다.\n*할 일:* Argo Workflows 에서 \`${clean(r.workflow, 80)}\` 의 실패 단계 로그를 확인 (다음 주 학습은 그대로 돈다)\n_${clean(r.failures, 500)}_`;
  return [{ json: { channel, thread_ts: null, text, audit: { flow: 'wf-06-policy', result: `learn:${clean(r.status, 20)}`, workflow: r.workflow ?? null } } }];
}
const out = [];
// 이 학습의 MLflow 기록 (제안 근거·지난 기록에 걸어 본 결과가 proposals.json 으로 있다). 모르면 실험 목록.
const mid = r.mlflow ?? {};
const runUrl = /^\d{1,20}$/.test(String(mid.experiment_id ?? '')) && /^[a-f0-9]{32}$/.test(String(mid.run_id ?? ''))
  ? `${MLFLOW_UI}/#/experiments/${mid.experiment_id}/runs/${mid.run_id}` : `${MLFLOW_UI}/#/experiments`;
for (const p of (r.proposals ?? []).slice(0, 5)) {
  const id = String(p.id ?? '');
  const bad = /^[a-f0-9]{12}$/.test(id) ? invalid(p.template, p.values) : '제안 id 모양이 아닙니다';
  if (bad) { out.push({ json: { channel, thread_ts: null, text: `:white_circle: *참고* · 정책 제안 하나는 안전 검사에 걸려 카드로 만들지 않았습니다 (${clean(bad, 200)}). 할 일은 없습니다.`, audit: { flow: 'wf-06-policy', result: 'proposal:invalid' } } }); continue; }
  const sim = p.simulation ?? {};
  const ev = (p.evidence ?? []).slice(0, 4).map(e => `• ${clean(e.time, 20)} \`${clean(e.namespace, 40)}/${clean(e.pod, 60)}\` \`${clean(e.process, 110)}\`` + (e.parent ? ` ← \`${clean(e.parent, 40)}\`` : ''));
  const allow = p.template === 'exec-allow';
  const what = allow ? `\`${p.values[0]}\` 파드(\`${p.values[1]}\`, 보호 라벨 있음)에서 평소 실행 ${p.values.length - 2}개 밖의 실행을 *기록*합니다. 막지 않습니다. 컨테이너 시작 프로세스(PID 1)는 늘 허용합니다.`
    : p.template === 'exec-deny' ? `보호 대상(\`${GUARD}: enforce\`) 파드에서 \`${p.values.join('`, `')}\` 실행을 종료합니다.`
    : p.template === 'path-delete-deny' ? `보호 대상(\`${GUARD}: enforce\`) 파드에서 \`${p.values.join('`, `')}\` 아래를 지우려 하면 거부하고 그 프로세스를 종료합니다.`
    : `\`${p.values[0]}\` 의 라벨을 \`audit\` → \`enforce\` 로 올립니다 (내려받기·정찰 도구와 패키지 관리자 실행이 종료됩니다).`;
  const head = `:large_blue_circle: *정책 제안 · ${TEMPLATE_KO[p.template]} · ${clean(p.title, 120)}*`;
  const normal = Number(sim.normal_hits ?? 0);
  const todo = allow ? `*할 일:* 아래 평소 실행 목록이 이 워크로드가 쓰는 것이 맞는지 보고 [기록으로 PR], 아니면 [무시]. 기록만 하므로 서비스는 멈추지 않습니다`
    : normal === 0 ? `*할 일:* 지난 ${Number(sim.days ?? 0)}일 동안 평소 실행에는 한 번도 걸리지 않았습니다. 내용이 맞으면 [차단으로 PR], 아니면 [무시]`
    : `*할 일:* 평소 실행 *${normal}건*도 같이 막힙니다. 아래 기록에서 그 실행이 필요한지 본 뒤 정하세요`;
  const blocks = [sec(head), sec(todo)];
  blocks.push(sec(`*기록에서 본 것*\n${clean(p.summary, 400)}` + (ev.length ? `\n${ev.join('\n')}` : '') + (cases(p.cases) ? `\n*사례 출처:* ${cases(p.cases)}` : '')));
  if (allow) {
    const b = p.baseline ?? {}, paths = p.values.slice(2);
    blocks.push(sec(`*앞으로 이렇게 보자*\n${what}\n*평소 실행 목록* (학습 ${Number(b.train_days ?? 0)}일, 시험 ${Number(b.holdout_days ?? 0)}일 동안 새 것 없음)\n`
      + paths.slice(0, 20).map(v => `\`${clean(v, 120)}\``).join(' ') + (paths.length > 20 ? ` 외 ${paths.length - 20}개 (PR 에 전부)` : '')
      + `\n*지난 기록에 걸어 보면*: 공격 중 목록 밖 실행 ${Number(sim.attack_hits ?? 0)}건이 기록되고, 최근 ${Number(b.holdout_days ?? 0)}일의 평소 실행은 *0건* 기록됩니다`));
  } else blocks.push(sec(`*앞으로 이렇게 막자*\n${what}\n*지난 기록에 걸어 보면* (${Number(sim.days ?? 0)}일): 공격 쪽 ${Number(sim.attack_hits ?? 0)}건을 막고, 평소 실행은 *${normal}건* 막습니다`));
  // 버튼 값: exec-allow 는 경로 목록이 길어 워크로드와 라벨만 (경로는 승인할 때 MLflow 태그 values.<id> 에서 읽는다)
  const value = JSON.stringify({ i: id, t: p.template, v: allow ? p.values.slice(0, 2) : p.values });
  blocks.push({ type: 'actions', elements: [
    { type: 'button', style: 'primary', action_id: 'policy_approve', value, text: { type: 'plain_text', text: allow ? '기록으로 PR' : '차단으로 PR' },
      confirm: { title: { type: 'plain_text', text: '정책 PR 올리기' }, confirm: { type: 'plain_text', text: 'PR 올리기' }, deny: { type: 'plain_text', text: '취소' },
        text: { type: 'mrkdwn', text: '저장소에 브랜치와 PR 을 만듭니다. 머지는 사람이 리뷰한 뒤에 합니다.' } } },
    { type: 'button', action_id: 'policy_ignore', value, text: { type: 'plain_text', text: '무시' },
      confirm: { title: { type: 'plain_text', text: '제안 무시' }, confirm: { type: 'plain_text', text: '무시' }, deny: { type: 'plain_text', text: '취소' },
        text: { type: 'mrkdwn', text: '같은 제안을 다시 내지 않습니다.' } } },
    { type: 'button', action_id: 'policy_link', url: runUrl, text: { type: 'plain_text', text: 'MLflow 학습 기록' } },
  ] });
  blocks.push(ctx(`제안 ${id} · 승인은 operator 만, 머지는 PR 리뷰 뒤 · 학습 기록 ${Number(r.stats?.events ?? 0)}건, 공격 세션 ${Number(r.stats?.sessions ?? 0)}개 · \`${clean(r.workflow, 80)}\``));
  // KubeScope 채널에도 올린다: 버튼(차단으로 PR·무시)은 KubeScope 에서 눌러도 같은 규칙(operator, 값 다시 검사)으로 처리된다.
  // 증거가 한 네임스페이스면 그 네임스페이스 채널로, 아니면 KubeScope 의 기타 알림으로 간다.
  const nss = allow ? [p.values[0].split('/')[0]] : [...new Set((p.evidence ?? []).map(e => clean(e.namespace, 63)).filter(n => /^[a-z0-9-]{1,63}$/.test(n)))];
  const kubescope = { kind: 'bot', title: `정책 제안 · ${TEMPLATE_KO[p.template]} · ${clean(p.title, 120)}`, thread: `policy-${id}`, severity: 'info',
    labels: { alertname: 'PolicyProposal', category: 'security', proposal: id, template: p.template, ...(nss.length === 1 ? { namespace: nss[0] } : {}) } };
  out.push({ json: { channel, thread_ts: null, text: head.replace(/[*:`]/g, ''), blocks, kubescope, audit: { flow: 'wf-06-policy', result: 'proposal:card', proposal: id, template: p.template } } });
}
return out;
"""

POLICY_REQUEST = POLICY_LIB + r"""
// WF-01 이 넘긴 버튼 → 할 일. 승인·무시는 operator 만. 버튼 값은 여기서 다시 검사한다.
const ev = $json;
const id = ev.action?.id ?? '';
if (id === 'policy_link') return [];
let op = id === 'policy_approve' ? 'approve' : id === 'policy_ignore' ? 'ignore' : 'unknown';
let v = null, note = '';
try { v = JSON.parse(String(ev.action?.value ?? '')); } catch (e) { v = null; }
const pid = String(v?.i ?? '');
if (op !== 'unknown' && ev.role !== 'operator') { op = 'deny'; note = `정책 제안의 승인과 무시는 operator 만 할 수 있습니다 (<@${ev.user_id}> 는 ${ev.role}).`; }
else if (op === 'unknown') note = '알 수 없는 버튼입니다.';
else {
  const bad = !/^[a-f0-9]{12}$/.test(pid) ? '제안 id 모양이 아닙니다' : v?.t === 'exec-allow' ? invalidHead(v?.v) : invalid(v?.t, v?.v);
  if (bad) { op = 'deny'; note = `이 제안은 안전 검사에 걸려 처리하지 않습니다 (${clean(bad, 200)}).`; }
}
return [{ json: { ...ev, op, note, proposal: pid, template: v?.t ?? null, values: Array.isArray(v?.v) ? v.v : [] } }];
"""

POLICY_PLAN = POLICY_LIB + r"""
// 승인된 제안 → 어느 저장소의 어느 파일을 어떻게 고칠지. 내용은 틀에서 만든다.
// exec-allow 는 경로 목록을 MLflow 태그 values.<id> 에서 읽고(바로 앞 '값 읽기'), 버튼의 워크로드·라벨과 같은지, 모양이 맞는지 다시 본다.
const p = { ...$('요청 정리').item.json };
if (p.template === 'exec-allow') {
  const tags = $json.statusCode === 200 ? ($json.body?.registered_model?.tags ?? []) : [];
  const raw = tags.find(t => t?.key === `values.${p.proposal}`)?.value;
  let got = null;
  try { got = JSON.parse(String(raw ?? '')); } catch (e) { got = null; }
  const vals = Array.isArray(got?.v) ? got.v : [];
  const bad = !raw ? `학습 기록(MLflow 태그 values.${p.proposal})에서 이 제안의 경로 목록을 찾지 못했습니다 (MLflow 응답 ${$json.statusCode})`
    : got?.t !== 'exec-allow' || vals[0] !== p.values[0] || vals[1] !== p.values[1] ? '학습 기록의 값이 버튼의 워크로드·라벨과 다릅니다' : invalid('exec-allow', vals);
  if (bad) return [{ json: { ...p, ok: false, note: `이 제안은 처리하지 않습니다 (${clean(bad, 300)}).` } }];
  p.values = vals;
}
const kst = new Date().toLocaleString('ko-KR', { timeZone: 'Asia/Seoul', hour12: false });
// 저장소(파일·커밋·PR)에는 승인한 곳만 적는다. 누가 눌렀는지(사용자 ID)는 감사 기록(WF-99 → Loki)과 승인 카드에 남는다.
const via = String(p.user_id ?? '').startsWith('kubescope:') ? 'KubeScope' : 'Slack';
// 승인한 카드(Slack 또는 KubeScope 에서 누른 글)의 근거를 PR 에 그대로 옮긴다: PR 만 봐도 왜 이 정책인지 알 수 있게.
// mrkdwn → GitHub 마크다운: *굵게* → **굵게**, <주소|이름> → [이름](주소). 글은 길이를 줄이고 HTML 은 넣지 않는다.
const md = t => String(t ?? '').replace(/<(https?:\/\/[^|>\s]+)\|([^>]+)>/g, '[$2]($1)').replace(/<@([A-Z0-9:a-f-]+)>/g, '사용자')
  .replace(/(^|\s)\*([^*\n]+)\*/g, '$1**$2**').replace(/[<>]/g, ' ').slice(0, 1500);
const blocks = Array.isArray(p.message?.blocks) ? p.message.blocks : [];
const sectionStarting = head => md(blocks.find(b => b?.type === 'section' && String(b.text?.text ?? '').startsWith(head))?.text?.text ?? '');
const link = blocks.flatMap(b => b?.type === 'actions' ? (b.elements ?? []) : []).find(e => e?.action_id === 'policy_link')?.url;
const card = { seen: sectionStarting('*기록에서 본 것*'), plan: sectionStarting('*앞으로 이렇게 막자*'),
  mlflow: typeof link === 'string' && link.startsWith(MLFLOW_UI) ? link : `${MLFLOW_UI}/#/experiments (실험 tetragon-policy)` };
const selector = `  podSelector:\n    matchLabels: { ${GUARD}: enforce }\n`;
let plan;
if (p.template === 'label-enforce') {
  const [ns, workload] = p.values[0].split('/');
  plan = { repo: WORKLOADS, path: `${ns}/${workload}/deployment.yaml`, mode: 'label', title: `${p.values[0]}: 런타임 보호 audit → enforce (제안 ${p.proposal})` };
} else if (p.template === 'exec-allow') {
  // 그 네임스페이스의 그 워크로드(워크로드 라벨 + 보호 라벨)만. 평소 목록 밖 실행을 Post(기록)만 한다. PID 1(컨테이너 시작)은 늘 허용
  const [ns] = p.values[0].split('/');
  const eq = p.values[1].indexOf('='), key = p.values[1].slice(0, eq), val = p.values[1].slice(eq + 1);
  const name = `runtime-guard-learned-${p.proposal}-allow`;
  const paths = p.values.slice(2);
  const doc = `# 학습 제안 ${p.proposal} (${TEMPLATE_KO[p.template]}, ${via} 승인, ${kst}). 워크로드: ${p.values[0]}, 평소 실행 ${paths.length}개\n`
            + `# 제안 번호는 틀과 값의 지문이다. 근거와 승인은 브랜치 policy/${p.proposal} 의 PR 본문에, 학습 기록은 ${card.mlflow}\n`
            + `# 막지 않는다 (Post). 목록 밖 실행은 process_kprobe 로 Loki 에 남고 다음 학습과 알림이 읽는다.\n`
            + `apiVersion: cilium.io/v1alpha1\nkind: TracingPolicyNamespaced\nmetadata:\n  name: ${name}\n  namespace: ${ns}\nspec:\n`
            + `  podSelector:\n    matchLabels:\n      ${key}: ${val}\n    matchExpressions:\n      - { key: ${GUARD}, operator: In, values: [audit, enforce, strict] }\n`
            + `  kprobes:\n    - call: security_bprm_creds_for_exec\n      syscall: false\n      args:\n        - { index: 0, type: linux_binprm }\n      selectors:\n`
            + `        - matchPIDs:\n            - operator: NotIn\n              followForks: false\n              isNamespacePID: true\n              values: [1]\n`
            + `          matchArgs:\n            - index: 0\n              operator: NotEqual\n              values:\n${paths.map(v => `                - ${v}\n`).join('')}`
            + `          matchActions:\n            - action: Post\n`;
  plan = { repo: POLICY, path: `@file:${p.proposal}`, mode: 'create', doc, name, title: `tetragon: 학습 제안 ${p.proposal} (${TEMPLATE_KO[p.template]}: ${p.values[0]}, ${paths.length}개)` };
} else {
  const name = `runtime-guard-learned-${p.proposal}-block`;
  let kprobes;
  if (p.template === 'exec-deny') {
    const values = `[${p.values.map(v => '/' + v).join(', ')}]`;
    const sel = type => `      selectors:\n        - matchArgs:\n            - index: 0\n              operator: Postfix\n              values: ${values}\n          matchActions:\n            - action: Sigkill\n`;
    kprobes = `    - call: security_bprm_creds_for_exec\n      syscall: false\n      args:\n        - { index: 0, type: linux_binprm }\n${sel()}`
            + `    - call: sys_execve # busybox 링크·스크립트는 실제 실행 파일이 달라 시스템 호출에 넘긴 경로로도 본다\n      syscall: true\n      args:\n        - { index: 0, type: string }\n${sel()}`;
  } else {
    // 부모 폴더가 그 경로 자체(Equal)이거나 그 아래(끝에 / 를 붙인 Prefix). "/app" 하나로 Prefix 를 걸면 /apple·/app-data 도 걸린다.
    const dirs = p.values.map(v => v.replace(/\/+$/, ''));
    const exact = `[${dirs.join(', ')}]`, under = `[${dirs.map(d => d + '/').join(', ')}]`;
    const act = `          matchActions:\n            - action: Override\n              argError: -1 # EPERM: 지우기 실패\n            - action: Sigkill\n`;
    const hook = call => `    - call: ${call}\n      syscall: false\n      args:\n        - { index: 0, type: path } # 지워지는 것의 부모 폴더 (전체 경로)\n        - { index: 1, type: dentry }\n      selectors:\n`
      + `        - matchArgs:\n            - index: 0\n              operator: Equal\n              values: ${exact}\n${act}`
      + `        - matchArgs:\n            - index: 0\n              operator: Prefix\n              values: ${under}\n${act}`;
    kprobes = hook('security_path_unlink') + hook('security_path_rmdir');
  }
  const doc = `# 학습 제안 ${p.proposal} (${TEMPLATE_KO[p.template]}, ${via} 승인, ${kst}). 값: ${p.values.join(' ')}\n`
            + `# 제안 번호는 틀과 값의 지문이다. 근거(공격 기록·지난 기록에 걸어 본 결과)와 승인은 브랜치 policy/${p.proposal} 의 PR 본문에, 학습 기록은 ${card.mlflow}\n`
            + `apiVersion: cilium.io/v1alpha1\nkind: TracingPolicy\nmetadata:\n  name: ${name}\nspec:\n${selector}  kprobes:\n${kprobes}`;
  // 제안마다 파일 하나 (연결의 file 이 learned-{name}.yaml 꼴): PR 이 여럿 열려도 서로 충돌하지 않고, 되돌리기는 파일 지우기다
  plan = { repo: POLICY, path: `@file:${p.proposal}`, mode: 'create', doc, name, title: `tetragon: 학습 제안 ${p.proposal} (${TEMPLATE_KO[p.template]}: ${p.values.join(', ')})` };
}
plan.branch = `policy/${p.proposal}`;
plan.body = `정책 제안 학습(ml/policy-learn)이 낸 제안을 ${via} 에서 승인해 올린 PR 입니다.\n\n`
  + `### 제안 \`${p.proposal}\` · ${TEMPLATE_KO[p.template]} · \`${p.values.join('`, `')}\`\n`
  + `제안 번호는 틀과 값으로 만든 지문(sha1 앞 12자리)이라 같은 제안이면 늘 같습니다. 이 번호로 다음이 모두 이어집니다: `
  + `브랜치 \`policy/${p.proposal}\`, 파일 \`learned-${p.proposal}.yaml\`, 정책 \`runtime-guard-learned-${p.proposal}-block\`, `
  + `Slack·KubeScope 의 제안 카드(맨 아래 '제안 ${p.proposal}'), MLflow 모델 tetragon-policy 의 결정 태그 \`decision.${p.proposal}\`.\n\n`
  + (card.seen ? `${card.seen}\n\n` : '')
  + (card.plan ? `${card.plan}\n\n` : '')
  + `- 학습 기록 (근거 전체, proposals.json): ${card.mlflow}\n`
  + `- 머지 전에: 값이 평소 실행을 막지 않는지 한 번 더 보고, 차단 정책은 시험용 Job(라벨 enforce)으로 동작을 확인합니다.\n`
  + (p.template === 'path-delete-deny' ? `- security_path_unlink 의 Override 는 이 커널에서 처음 쓰는 조합입니다. 머지 뒤 TetragonPolicyNotLoaded 알림을 확인합니다.\n` : '')
  + (p.template === 'exec-allow' ? `- 기록만 합니다 (Post). linux_binprm 의 NotEqual 과 matchPIDs 는 이 클러스터에서 처음 쓰는 조합입니다. 머지 뒤 TetragonPolicyNotLoaded 알림과 이 워크로드의 기록을 확인합니다.\n`
    + `- 평소 실행 목록 (${p.values.length - 2}개): ${p.values.slice(2).map(v => '\`' + v + '\`').join(' ')}\n` : '');
return [{ json: { ...p, ok: true, plan } }];
"""

POLICY_BRANCH = """
// main 의 커밋 → 새 브랜치 요청 본문
const p = $('계획').item.json;
if ($json.statusCode !== 200) return [{ json: { ...p, ok: false, note: `저장소 연결 \\`${p.plan.repo}\\` 로 읽지 못했습니다 (${$json.statusCode}: ${String($json.body?.message ?? '').replace(/[`<>*_~|]/g, ' ').slice(0, 200)}). chat-gateway 의 저장소 연결과 GitHub App 설치를 확인하세요.` } }];
return [{ json: { ...p, ok: true, base_sha: $json.body.object.sha } }];
"""
POLICY_EDIT = """
// 브랜치를 만들었으면 파일을 고친다. 브랜치가 이미 있으면(422) 같은 제안의 PR 이 올라가 있는 것이다.
const p = $('브랜치 준비').item.json;
const made = $('브랜치 만들기').item.json.statusCode;
if (made === 422) return [{ json: { ...p, ok: false, note: `브랜치 \\`${p.plan.branch}\\` 가 이미 있습니다. 같은 제안의 PR 이 올라가 있는지 저장소(연결 \\`${p.plan.repo}\\`)에서 확인하세요.` } }];
if (made !== 201) return [{ json: { ...p, ok: false, note: `브랜치를 만들지 못했습니다 (${made}: ${String($('브랜치 만들기').item.json.body?.message ?? '').replace(/[`<>*_~|]/g, ' ').slice(0, 200)}).` } }];
const found = $json.statusCode === 200;
if (!found && !($json.statusCode === 404 && p.plan.mode === 'create')) return [{ json: { ...p, ok: false, note: `파일 \\`${p.plan.path}\\` 을 읽지 못했습니다 (GitHub ${$json.statusCode}).` } }];
const src = found ? Buffer.from($json.body.content, 'base64').toString('utf8') : '';
let out;
if (p.plan.mode === 'label') {
  const hits = src.match(/kube-chatops\\.io\\/runtime-guard: audit\\b/g) ?? [];
  if (hits.length !== 1) return [{ json: { ...p, ok: false, note: `파일 \\`${p.plan.path}\\` 에 \\`kube-chatops.io/runtime-guard: audit\\` 가 ${hits.length}번 있습니다 (정확히 한 번이어야 고칩니다).` } }];
  out = src.replace(/kube-chatops\\.io\\/runtime-guard: audit\\b/, 'kube-chatops.io/runtime-guard: enforce');
} else {
  // 같은 제안의 파일이 이미 있으면(머지된 뒤 다시 승인 등) 고치지 않는다
  if (found) return [{ json: { ...p, ok: false, note: `정책 파일이 이미 있습니다 (제안 \\`${p.proposal}\\`). 같은 정책이 들어가 있습니다.` } }];
  const head = '# 정책 제안 학습이 낸 제안 가운데 사람이 승인한 것 (n8n WF-06 이 제안마다 파일 하나로 올린다). 손으로 쓴 정책은 runtime-guard.yaml 에 둔다.\\n# 되돌리기: 이 파일을 지우는 PR.\\n';
  out = head + p.plan.doc;
}
const via = String(p.user_id ?? '').startsWith('kubescope:') ? 'KubeScope' : 'Slack'; // 사용자 ID 는 커밋에 남기지 않는다
const put = { message: p.plan.title + `\\n\\n${via} 승인, 제안 ${p.proposal}`, content: Buffer.from(out, 'utf8').toString('base64'), branch: p.plan.branch };
if (found) put.sha = $json.body.sha;
return [{ json: { ...p, ok: true, put, pr: { title: p.plan.title, head: p.plan.branch, base: '@default', body: p.plan.body } } }];
"""
POLICY_PR = """
// PR 결과 → 답장과 결정 기록
const p = $('파일 고치기').item.json;
const committed = $('커밋').item.json.statusCode;
if (![200, 201].includes(committed)) throw new Error(`GitHub 커밋 실패 ${committed}: ${JSON.stringify($('커밋').item.json.body).slice(0, 300)}`);
if ($json.statusCode !== 201) return [{ json: { ...p, ok: false, note: `브랜치 \\`${p.plan.branch}\\` 에 커밋은 했지만 PR 을 만들지 못했습니다 (${$json.statusCode}: ${String($json.body?.message ?? '').replace(/[`<>*_~|]/g, ' ').slice(0, 200)}). 저장소에서 직접 PR 을 열어 주세요.` } }];
const n = $json.body.number, url = $json.body.html_url;
return [{ json: { ...p, ok: true, pr_number: n, pr_url: url, decision: `pr:${n}|${p.template}|${p.template === 'exec-allow' ? p.values[0] : p.values.join(',')}`,
  note: `:large_green_circle: *PR 올림* · <@${p.user_id}> 승인으로 <${url}|${String($json.body.base?.repo?.name ?? 'PR').replace(/[`<>*_~|]/g, ' ')}#${n}> 을 올렸습니다.\n*할 일:* PR 을 리뷰하고 머지 (머지하면 CI → Argo CD 로 반영, 그 전에는 아무것도 바뀌지 않습니다)` } }];
"""
POLICY_IGNORE = """
const p = $json;
return [{ json: { ...p, ok: true, decision: `ignored|${p.template}|${p.template === 'exec-allow' ? p.values[0] : p.values.join(',')}`, note: `:white_circle: *무시함* · <@${p.user_id}> 가 제안 ${p.proposal} 을 무시했습니다. 같은 제안은 다시 내지 않습니다.` } }];
"""
POLICY_TAG_BODY = "={{ JSON.stringify({ name: 'tetragon-policy', key: 'decision.' + $json.proposal, value: $json.decision }) }}"
POLICY_DONE = r"""
// 결정을 MLflow 에 남긴 뒤: 답장 + 카드의 버튼을 결과 한 줄로 바꾼다
const p = $('결정 정리').item.json;
const saved = $json.statusCode === 200;
const kst = new Date().toLocaleString('ko-KR', { timeZone: 'Asia/Seoul', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
const status = p.op === 'approve' ? `:large_green_circle: PR #${p.pr_number} 올림 · <@${p.user_id}> 승인 · ${kst}` : `:white_circle: 무시함 · <@${p.user_id}> · ${kst}`;
const src = p.message?.blocks ?? [];
const blocks = src.map(b => b.type === 'actions' && (b.elements ?? []).some(e => String(e.action_id).startsWith('policy_'))
  ? { type: 'context', elements: [{ type: 'mrkdwn', text: status }] } : b);
return [{ json: { channel: p.channel_id, thread_ts: p.thread_id, text: p.note + (saved ? '' : `\n:large_orange_circle: 결정을 MLflow 에 남기지 못했습니다 (${$json.statusCode}). 다음 학습이 같은 제안을 다시 낼 수 있습니다.`),
  card: { channel: p.channel_id, ts: src.length ? (p.message_ts ?? null) : null, text: p.message?.text || `정책 제안 ${p.proposal}`, blocks },
  audit: { flow: 'wf-06-policy', result: p.op === 'approve' ? 'approve:pr' : 'ignore', user_id: p.user_id, proposal: p.proposal, template: p.template, values: p.values, pr: p.pr_number ?? null, repo: p.plan?.repo ?? null } } }];
"""
POLICY_NOTE = """
// 처리하지 못한 것(권한 없음, 값 거절, 브랜치 있음, 연결이 허용하지 않음)을 그대로 알린다
const p = $json;
const why = String(p.note || '처리하지 못했습니다.').replace(/^:[a-z_]+: /, '');
return [{ json: { channel: p.channel_id, thread_ts: p.thread_id, text: `:white_circle: *처리하지 않았습니다* · ${why}`,
  audit: { flow: 'wf-06-policy', result: `${p.op}:stopped`, user_id: p.user_id, role: p.role, proposal: p.proposal ?? null } } }];
"""
AUDIT_06 = """
// 보낸 글마다 감사 한 줄 (정책 제안 카드는 여러 장일 수 있다). 'Slack 글' 의 n 번째 응답은 'Slack 글 정리' 의 n 번째 글이다.
const sent = $('Slack 글 정리').all();
return $input.all().map((it, i) => ({ json: { ...(sent[i]?.json.audit ?? { flow: 'wf-06-policy', result: 'reply' }), slack_status: it.json.statusCode, execution_id: $execution.id } }));
"""
REPO_URL = lambda tail: "={{ '" + GITHUB_API + "/' + $('계획').item.json.plan.repo + '/github" + tail + "' }}"  # noqa: E731
policy = workflow(W, "WF-06 policy (정책 제안 승인과 PR)", [
    webhook(W, "정책 제안", (0, 0), "policy", "hook_mlops"),
    code(W, "제안 카드", (220, 0), POLICY_CARDS),
    node(W, "WF-01 에서 호출", "n8n-nodes-base.executeWorkflowTrigger", 1.1, (0, 400), {"inputSource": "passthrough"}),
    code(W, "요청 정리", (220, 400), POLICY_REQUEST),
    if_true(W, "승인?", (440, 400), "={{ $json.op === 'approve' }}"),
    http(W, "값 읽기", (660, 150), "GET", f"{MLFLOW}/api/2.0/mlflow/registered-models/get?name=tetragon-policy", None, None),
    code(W, "계획", (660, 300), POLICY_PLAN),
    if_true(W, "계획 됨?", (770, 300), "={{ $json.ok }}"),
    http(W, "main 읽기", (880, 300), "GET", "={{ '" + GITHUB_API + "/' + $json.plan.repo + '/github/git/ref/heads/@default' }}", None, "gateway"),
    code(W, "브랜치 준비", (1100, 300), POLICY_BRANCH),
    if_true(W, "저장소 읽힘?", (1320, 300), "={{ $json.ok }}"),
    http(W, "브랜치 만들기", (1540, 200), "POST", REPO_URL("/git/refs"),
         "={{ JSON.stringify({ ref: 'refs/heads/' + $json.plan.branch, sha: $json.base_sha }) }}", "gateway"),
    http(W, "파일 읽기", (1760, 200), "GET", "={{ '" + GITHUB_API + "/' + $('계획').item.json.plan.repo + '/github/contents/' + $('계획').item.json.plan.path }}", None, "gateway"),
    code(W, "파일 고치기", (1980, 200), POLICY_EDIT),
    if_true(W, "고칠 수 있음?", (2200, 200), "={{ $json.ok }}"),
    http(W, "커밋", (2420, 100), "PUT", "={{ '" + GITHUB_API + "/' + $json.plan.repo + '/github/contents/' + $json.plan.path }}", "={{ JSON.stringify($json.put) }}", "gateway"),
    http(W, "PR 만들기", (2640, 100), "POST", REPO_URL("/pulls"), "={{ JSON.stringify($('파일 고치기').item.json.pr) }}", "gateway"),
    code(W, "PR 결과", (2860, 100), POLICY_PR),
    if_true(W, "PR 올림?", (3080, 100), "={{ $json.ok }}"),
    if_true(W, "무시?", (660, 550), "={{ $json.op === 'ignore' }}"),
    code(W, "무시 정리", (880, 500), POLICY_IGNORE),
    code(W, "결정 정리", (3300, 300), PASS),
    http(W, "결정 기록", (3520, 300), "POST", f"{MLFLOW}/api/2.0/mlflow/registered-models/set-tag", POLICY_TAG_BODY, None),
    code(W, "결과 글", (3740, 300), POLICY_DONE),
    http(W, "카드 고치기", (3960, 450), "POST", f"{GATEWAY}/slack/update", CARD_BODY, "gateway"),
    code(W, "못 한 것", (3300, 650), POLICY_NOTE),
    code(W, "Slack 글 정리", (4180, 300), PASS),
    http(W, "Slack 글", (4400, 300), "POST", f"{GATEWAY}/slack/post", POST_SLACK, "gateway"),
    code(W, "감사 기록", (4620, 300), AUDIT_06),
    call_audit(W, "감사 (WF-99)", (4840, 300)),
], links(
    ("정책 제안", "제안 카드"), ("제안 카드", "Slack 글 정리"),
    ("WF-01 에서 호출", "요청 정리"), ("요청 정리", "승인?"),
    ("승인?", "값 읽기", 0), ("승인?", "무시?", 1),
    ("값 읽기", "계획"), ("계획", "계획 됨?"), ("계획 됨?", "main 읽기", 0), ("계획 됨?", "못 한 것", 1), ("main 읽기", "브랜치 준비"), ("브랜치 준비", "저장소 읽힘?"),
    ("저장소 읽힘?", "브랜치 만들기", 0), ("저장소 읽힘?", "못 한 것", 1),
    ("브랜치 만들기", "파일 읽기"), ("파일 읽기", "파일 고치기"), ("파일 고치기", "고칠 수 있음?"),
    ("고칠 수 있음?", "커밋", 0), ("고칠 수 있음?", "못 한 것", 1),
    ("커밋", "PR 만들기"), ("PR 만들기", "PR 결과"), ("PR 결과", "PR 올림?"),
    ("PR 올림?", "결정 정리", 0), ("PR 올림?", "못 한 것", 1),
    ("무시?", "무시 정리", 0), ("무시?", "못 한 것", 1), ("무시 정리", "결정 정리"),
    ("결정 정리", "결정 기록"), ("결정 기록", "결과 글"), ("결과 글", "카드 고치기"), ("결과 글", "Slack 글 정리"),
    ("못 한 것", "Slack 글 정리"),
    ("Slack 글 정리", "Slack 글"), ("Slack 글", "감사 기록"), ("감사 기록", "감사 (WF-99)"),
))

# ---------------- WF-03 actions ----------------
# Slack 조치 버튼 → operator 확인 → 실행.
#   sec_delete_pod  격리 파드 삭제 (격리 라벨이 붙은 파드만)
#   sec_quarantine_pod  위험 세션 파드 격리 (RuntimeSessionCritical 카드. 보호 라벨이 붙은 파드만, 누른 순간 다시 확인 → WF-05)
#   act_restart     Deployment 재시작 (파드 템플릿에 restartedAt 어노테이션. Argo CD 가 관리하지 않는 필드라 되돌려지지 않는다)
#   act_scale       replicas +1  ┐ Argo CD 가 selfHeal 이라 클러스터를 직접 바꾸면 되돌려진다
#   act_rollback    마지막 변경 취소 ┘ → 배포 저장소에 커밋한다 (검사 → release → Argo CD)
# 대상은 코드에 적지 않는다. 네임스페이스는 조치 계정의 RoleBinding 으로, Deployment 는 어노테이션으로 스스로 선언한다:
#   kube-chatops.io/actions: "restart,scale,rollback"   허용할 조치
#   kube-chatops.io/manifest: "demo/demo-app/deployment.yaml"   증설·롤백이 고치는 파일 (배포 저장소 기준 경로)
#   kube-chatops.io/max-replicas: "4"   증설 상한 (없으면 4)
# 안전장치: operator 만, 대상은 허용을 선언한 Deployment 만, 승인은 보고서가 등록한 제안 하나에 묶여 한 번만·1시간 안에만
#   (agent /proposals), 재시작은 5분에 한 번, 증설은 최대 Deployment 가 선언한 값, 롤백은 마지막 변경이 이미 되돌리기면 거절.
# 버튼 값은 제안 id 뿐이라 바꿔 보내도 다른 대상을 고를 수 없다. 모델이 쓴 문장은 실행에 쓰이지 않는다.
W = WF["actions"]
DEPLOY_REPO_API = f"{REPOS}/workloads/github"
ACT_REQ = """
const ev = $json;
const id = ev.action?.id ?? '';
const value = String(ev.action?.value ?? '');
let op = id === 'sec_delete_pod' ? 'delete_pod' : id === 'sec_quarantine_pod' ? 'quarantine_pod' : ['act_restart', 'act_rollback', 'act_scale'].includes(id) ? id.slice(4) : 'unknown', note = '';
let namespace = null, pod = null, proposal = null, alert = null, risk = null, reasons = null;
if (ev.role !== 'operator') { op = 'deny'; note = '조치 버튼은 operator 만 누를 수 있습니다.'; }
else if (op === 'unknown') note = `모르는 조치입니다 (${id}).`;
else if (op === 'delete_pod') {
  // 격리 파드 삭제: 값은 네임스페이스/파드. 격리 라벨이 붙은 파드만 지우므로(다음 단계) 제안에 묶지 않는다.
  [namespace, pod] = value.split('/');
  if (!/^[a-z0-9-]{1,63}$/.test(namespace ?? '') || !/^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$/.test(pod ?? '')) { op = 'deny'; note = '대상이 올바르지 않습니다.'; }
} else if (op === 'quarantine_pod') {
  // 위험 세션 격리: 값은 {ns, pod, alert, risk, reasons} (WF-02 카드가 알림 규칙의 라벨로 만든 것). 대상이 격리해도 되는지는
  // 다음 단계에서 파드를 다시 조회해 본다 (보호 라벨, 이미 격리됨). 위험도·신호는 감사 기록에만 쓴다.
  let v = null;
  try { v = JSON.parse(value); } catch { v = null; }
  namespace = typeof v?.ns === 'string' ? v.ns : null;
  pod = typeof v?.pod === 'string' ? v.pod : null;
  alert = /^[0-9a-f]{1,32}$/.test(String(v?.alert ?? '')) ? v.alert : null;
  risk = /^[01](\\.\\d{1,2})?$/.test(String(v?.risk ?? '')) ? Number(v.risk) : null;
  reasons = /^[a-z,-]{1,120}$/.test(String(v?.reasons ?? '')) ? v.reasons : null;
  if (value.length > 300 || !/^[a-z0-9-]{1,63}$/.test(namespace ?? '') || !/^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$/.test(pod ?? '')) { op = 'deny'; note = '대상이 올바르지 않습니다.'; }
} else {
  // 재시작·증설·롤백: 값은 제안 id 뿐이다. 대상은 agent 에 저장된 제안에서 가져오고, 제안은 한 번만 쓰인다 (제안 사용).
  proposal = (/^p:([0-9a-f]{32})$/.exec(value) ?? [])[1] ?? null;
  if (!proposal) { op = 'deny'; note = '이 버튼은 예전 형식이거나 올바르지 않습니다. 다시 조사한 뒤 새 보고서에서 승인하세요.'; }
}
return [{ json: { ...ev, op, namespace, pod, proposal, deploy: null, note, alert, risk, reasons } }];
"""
PROPOSAL_USE = r"""
// 제안을 쓴 결과. 대상(네임스페이스, 이름)은 여기서 처음 정해진다.
const req = $('요청 정리').item.json;
const res = $json;
const refuse = note => [{ json: { ...req, ok: false, result: 'refused', note } }];
if (res.statusCode === 200 && res.body?.namespace && res.body?.name) return [{ json: { ...req, ok: true, namespace: res.body.namespace, deploy: res.body.name } }];
if (res.statusCode === 409) return refuse(`이미 실행한 승인입니다${res.body?.used_by ? ` (<@${/^kubescope:[0-9a-f-]{36}$/.test(String(res.body.used_by)) ? res.body.used_by : String(res.body.used_by).replace(/[^A-Z0-9]/g, '')}>)` : ''}. 같은 제안은 한 번만 실행합니다.`);
if (res.statusCode === 410) return refuse('이 보고서의 승인은 1시간이 지나 만료됐습니다. 지금 상태가 달라졌을 수 있으니 다시 조사한 뒤 새 보고서에서 승인하세요.');
if (res.statusCode === 404) return refuse('이 보고서의 승인 버튼이 아닙니다.');
return refuse(`승인을 확인하지 못했습니다 (agent ${res.statusCode ?? '연결 실패'}). 잠시 뒤 다시 누르세요.`);
"""
ACT_CHECK = r"""
const req = $('요청 정리').item.json;
const res = $json;
const ok = res.statusCode === 200 && res.body.metadata?.labels?.['__QL__'] === 'true';
const note = res.statusCode === 404 ? `\`${req.pod}\` 는 이미 없습니다.`
  : res.statusCode !== 200 ? `파드 조회 실패 (${res.statusCode}).`
  : ok ? '' : `\`${req.pod}\` 는 격리된 파드가 아니라 지우지 않았습니다.`;
// 지우기 전에 파드의 핵심 정보를 감사 기록에 남긴다 (12-03, 보안 검토 13). 컨테이너 로그는 Loki 에 7일 남는다.
// 라벨·어노테이션 값은 격리 기록(우리가 쓴 것)만 남긴다.
const b = res.body ?? {};
const evidence = ok ? {
  node: b.spec?.nodeName ?? null, started: b.status?.startTime ?? null,
  owner: (b.metadata?.ownerReferences ?? []).map(o => `${o.kind}/${o.name}`),
  containers: [...(b.status?.initContainerStatuses ?? []), ...(b.status?.containerStatuses ?? [])]
    .map(c => ({ name: c.name, image: c.image, image_id: c.imageID, restarts: c.restartCount })),
  quarantine: Object.fromEntries(Object.entries(b.metadata?.annotations ?? {}).filter(([k]) => k.startsWith('security.kube-chatops/'))),
} : null;
return [{ json: { ...req, ok, note, evidence, result: ok ? null : 'refused' } }];
""".replace("__QL__", QUARANTINE_LABEL)
# 지운 쪽 이름: Slack 이면 Slack 사용자 ID, KubeScope 채널이면 KubeScope 사용자 (이름은 KubeScope 감사 기록에 있다)
ACT_DELETED_BY = ("={{ JSON.stringify({ metadata: { annotations: { 'security.kube-chatops/deleted-by': "
                  "(String($json.user_id).startsWith('kubescope:') ? 'KubeScope 사용자' : 'Slack 사용자 ' + String($json.user_id).slice(0, 20))"
                  " + ' (격리 파드 삭제 버튼, n8n)' } } }) }}")
ACT_DONE = r"""
const req = $('확인').item.json;
const ok = $json.statusCode === 200 || $json.statusCode === 202;
return [{ json: { ...req, note: ok ? `격리 파드 \`${req.pod}\` 를 지웠습니다 (<@${req.user_id}>). 같은 Deployment 의 다른 파드는 그대로입니다.` : `격리 파드를 지우지 못했습니다 (쿠버네티스 ${$json.statusCode}). 잠시 뒤 다시 누르세요.`,
  result: ok ? 'deleted' : 'delete_failed', done: ok ? `격리 파드 \`${req.pod}\` 삭제` : null } }];
"""
QUAR_CHECK = r"""
// 위험 세션 격리: 누른 순간 다시 확인한다 (카드는 몇 시간 뒤에도 눌릴 수 있다). 조치 계정으로 파드를 조회한다.
// 파드가 있고, 아직 격리되지 않았고, 보호 라벨(kube-chatops.io/runtime-guard: enforce|audit)이 있어야 WF-05 로 격리한다.
// 조회가 403 이면 그 네임스페이스에 조치 계정의 RoleBinding 이 없는 것이다.
const req = $('요청 정리').item.json;
const res = $json;
const kst = t => { const d = new Date(t); if (isNaN(d)) return '시각 모름'; const k = new Date(d.getTime() + 9 * 3600e3), p = n => String(n).padStart(2, '0');
  return `${k.getUTCMonth() + 1}월 ${k.getUTCDate()}일 ${p(k.getUTCHours())}:${p(k.getUTCMinutes())}`; };
const refuse = note => [{ json: { ...req, ok: false, result: 'refused', note } }];
if (res.statusCode === 404) return refuse(`\`${req.pod}\` 는 이미 없는 파드입니다.`);
if (res.statusCode === 403) return refuse(`\`${req.namespace}\` 네임스페이스에는 조치 권한이 없습니다 (조치 계정의 RoleBinding 이 없음).`);
if (res.statusCode !== 200) return [{ json: { ...req, ok: false, result: 'failed', note: `파드를 조회하지 못했습니다 (쿠버네티스 ${res.statusCode}). 잠시 뒤 다시 누르세요.` } }];
const md = res.body.metadata ?? {};
if (md.labels?.['__QL__'] === 'true') {
  const at = md.annotations?.['security.kube-chatops/quarantined-at'];
  return [{ json: { ...req, ok: false, result: 'refused', quarantined_at: at ?? null, note: `이미 격리됨 · ${at ? kst(at) : '시각 모름'}` } }];
}
if (!['enforce', 'audit'].includes(md.labels?.['__GUARD__'])) return refuse('보호 라벨이 없는 파드라 격리하지 않습니다.');
return [{ json: { ...req, ok: true, reason: `RuntimeSessionCritical (승인: ${req.user_id})`, by: req.user_id } }];
""".replace("__QL__", QUARANTINE_LABEL).replace("__GUARD__", GUARD_LABEL)
QUAR_DONE = r"""
// WF-05 의 결과 → 답장·카드·감사. outcome: quarantined | already | refused | failed
const r = $json;
const ok = r.outcome === 'quarantined';
const deploy = /^[a-z0-9.-]{1,253}$/.test(String(r.deploy ?? '')) ? r.deploy : null;
const note = ok ? `파드 \`${r.pod}\` 를 격리했습니다 (<@${r.user_id}>). 모든 통신이 끊겼고, ${deploy ? `\`${deploy}\` 의 ` : '같은 앱의 '}새 파드가 대신 뜹니다. 격리한 파드는 증거로 남습니다.`
  : r.outcome === 'already' ? `\`${r.pod}\` 는 이미 격리됐습니다.`
  : r.outcome === 'refused' ? `격리하지 않았습니다: ${r.note}`
  : `격리하지 못했습니다: ${r.note}`;
return [{ json: { ...r, deploy, note, result: ok ? 'quarantined' : r.outcome === 'failed' ? 'failed' : 'refused',
  done: ok ? `격리 \`${r.namespace}/${r.pod}\`` : null } }];
"""
ACT_TARGET = r"""
// 이 Deployment 가 이 조치를 허용했는지 본다. 허용은 Deployment 가 어노테이션으로 선언한다 (코드에 대상 목록이 없다).
// 조회가 403 이면 그 네임스페이스에 조치 계정의 RoleBinding 이 없는 것이다.
const req = $('제안 확인').item.json;
const res = $json;
const refuse = note => [{ json: { ...req, ok: false, result: 'refused', note } }];
const tgt = `\`${req.namespace}/${req.deploy}\``;
if (res.statusCode === 403) return refuse(`\`${req.namespace}\` 는 조치 대상 네임스페이스가 아닙니다 (조치 계정의 RoleBinding 이 없음).`);
if (res.statusCode === 404) return refuse(`${tgt} Deployment 가 없습니다.`);
if (res.statusCode !== 200) return refuse(`Deployment 조회 실패 (${res.statusCode}).`);
const ann = res.body.metadata?.annotations ?? {};
const allowed = String(ann['kube-chatops.io/actions'] ?? '').split(',').map(x => x.trim()).filter(Boolean);
if (!allowed.includes(req.op)) return refuse(`${tgt} 는 \`${req.op}\` 조치를 허용하지 않았습니다 (허용: ${allowed.join(', ') || '없음'}). 허용하려면 Deployment 에 어노테이션 \`kube-chatops.io/actions\` 를 넣습니다.`);
let manifest = null, max = 4;
if (req.op !== 'restart') {
  manifest = String(ann['kube-chatops.io/manifest'] ?? '');
  if (!/^[A-Za-z0-9._-]+(\/[A-Za-z0-9._-]+)*\.ya?ml$/.test(manifest) || manifest.includes('..')) return refuse(`${tgt} 에 배포 파일 경로가 없거나 올바르지 않습니다 (어노테이션 \`kube-chatops.io/manifest\`).`);
  // 파드에 어노테이션을 달 수 있는 사람이 다른 파일(보안 정책 등)을 가리키게 하지 못하도록, 그 네임스페이스의 폴더 안만 허용한다.
  // 파일 안에 이 Deployment 가 있는지는 파일을 읽은 뒤(파일 고치기) 다시 본다.
  if (!manifest.startsWith(`${req.namespace}/`)) return refuse(`${tgt} 의 배포 파일 \`${manifest}\` 이 \`${req.namespace}/\` 폴더 밖에 있어 고치지 않습니다.`);
  const n = Number(ann['kube-chatops.io/max-replicas'] ?? 4);
  max = Number.isInteger(n) && n >= 1 && n <= 50 ? n : 4;
}
return [{ json: { ...req, ok: true, manifest, max_replicas: max } }];
"""
RESTART_PLAN = r"""
// 지금 상태를 보고 재시작해도 되는지 정한다. 5분 안에 다시 시작한 적이 있으면 거절 (버튼 연타, 재시작 반복 방지).
const req = $('대상 판단').item.json;
const res = $('Deployment 확인').item.json;
const last = res.body.spec?.template?.metadata?.annotations?.['kubectl.kubernetes.io/restartedAt'];
const ago = last ? (Date.now() - Date.parse(last)) / 60000 : Infinity;
if (ago < 5) return [{ json: { ...req, ok: false, result: 'refused', note: `\`${req.deploy}\` 는 ${Math.round(ago)}분 전에 재시작했습니다. 5분 안에는 다시 하지 않습니다.` } }];
const now = new Date().toISOString();
// 읽은 판(resourceVersion)을 조건으로 건다. 다른 보고서의 재시작 승인이 그 사이 먼저 바꿨으면 API 서버가 409 로 거절한다.
return [{ json: { ...req, ok: true, replicas: res.body.spec?.replicas ?? null,
  patch: { metadata: { resourceVersion: res.body.metadata?.resourceVersion }, spec: { template: { metadata: { annotations: { 'kubectl.kubernetes.io/restartedAt': now, 'kube-chatops/restarted-by': `slack:${req.user_id}` } } } } } } }];
"""
RESTART_DONE = r"""
const req = $('재시작 판단').item.json;
const ok = $json.statusCode === 200;
return [{ json: { ...req, result: ok ? 'restarted' : 'restart_failed', done: ok ? `\`restart\` ${req.namespace}/${req.deploy}` : null,
  note: ok ? `${req.deploy} 재시작 (<@${req.user_id}> 승인) · 파드 ${req.replicas ?? '?'}개를 하나씩 새로 띄웁니다. 1분쯤 걸리고, 끝나면 이 스레드에 결과를 답니다.`
    : $json.statusCode === 409 ? `\`${req.namespace}/${req.deploy}\` 가 방금 바뀌어(다른 승인으로 재시작 중일 수 있음) 재시작하지 않았습니다. 상태를 본 뒤 필요하면 다시 조사하세요.`
    : `${req.deploy} 를 재시작하지 못했습니다 (쿠버네티스 ${$json.statusCode}: ${String($json.body?.message ?? '').replace(/[<>`*_~|]/g, ' ').slice(0, 160)})` } }];
"""
GIT_EDIT = r"""
// 배포 저장소의 deployment.yaml 에서 한 줄만 바꾼다. 증설: replicas +1 (최대 4). 롤백: 이미지 digest 를 직전 커밋의 것으로.
const req = $('대상 판단').item.json;
const MAX_REPLICAS = req.max_replicas;
const cur = $('현재 파일').item.json;
const refuse = note => [{ json: { ...req, ok: false, result: 'refused', note } }];
if (cur.statusCode !== 200) return refuse(`배포 저장소 파일 읽기 실패 (${cur.statusCode}).`);
const src = Buffer.from(cur.body.content, 'base64').toString('utf8');
// 파일을 문서(---)로 나눠, 이 Deployment(종류, 이름, 네임스페이스)의 문서만 고친다. 다른 문서의 replicas 를 바꾸지 않게.
const block = (d, key) => (d.match(new RegExp(`^${key}:[ \\t]*\\n((?:[ \\t]+.*(?:\\n|$)|[ \\t]*\\n)*)`, 'm')) ?? [])[1] ?? '';
const field = (b, key) => (b.match(new RegExp(`^  ${key}:[ \\t]*["']?([^"'\\s#]+)["']?[ \\t]*(?:#.*)?$`, 'm')) ?? [])[1] ?? null;
const isTarget = d => /^kind:[ \t]*Deployment[ \t]*$/m.test(d) && field(block(d, 'metadata'), 'name') === req.deploy
  && [null, req.namespace].includes(field(block(d, 'metadata'), 'namespace'));
const parts = src.split(/(^---[ \t]*$)/m);
const docs = parts.filter((p, i) => i % 2 === 0 && p.trim());
const at = parts.findIndex((p, i) => i % 2 === 0 && isTarget(p));
if (at < 0) return refuse(`배포 파일 \`${req.manifest}\` 에 Deployment \`${req.namespace}/${req.deploy}\` 가 없어 고치지 않습니다.`);
let out, what, message;
if (req.op === 'scale') {
  const doc = parts[at];
  const spec = block(doc, 'spec');
  const m = spec.match(/^(  replicas:[ \t]*)(\d+)[ \t]*$/m);
  if (!m) return refuse('이 Deployment 의 spec 에서 replicas 줄을 찾지 못했습니다.');
  const n = Number(m[2]);
  if (n >= MAX_REPLICAS) return refuse(`\`${req.deploy}\` 는 이미 replicas ${n} 입니다 (최대 ${MAX_REPLICAS}). 더 늘리지 않습니다.`);
  parts[at] = doc.replace(spec, spec.replace(m[0], `${m[1]}${n + 1}`));
  out = parts.join('');
  what = `replicas ${n} → ${n + 1}`;
  message = `${req.namespace}: ${req.deploy} replicas ${n} → ${n + 1} (Slack 승인)`;
} else {
  // 롤백: 파일을 직전 커밋의 내용으로 되돌린다 (이미지든 설정이든 마지막 변경 하나를 취소). 무엇을 되돌리는지 커밋 제목을 보여 준다.
  const prev = $json;
  const pick = $('직전 커밋').item.json;
  if (!pick.prev_sha) return refuse('이 파일의 이전 커밋이 없어 되돌릴 수 없습니다.');
  // 롤백은 "이 파일의 마지막 커밋 취소" 다. 보고서가 올라온 뒤에 파일이 또 바뀌었으면(증설 승인, 수정 커밋) 취소되는 것은
  // 보고서가 문제로 본 변경이 아니라 그 뒤의 변경이다. 보고서가 본 상태와 다르면 실행하지 않는다.
  const changedAt = Date.parse(pick.last_at ?? '') / 1000;
  if (changedAt && changedAt > Number(req.message_ts)) return refuse(`이 보고서가 올라온 뒤에 배포 파일이 바뀌었습니다 ("${pick.last_title}"). 지금 롤백하면 보고서가 본 변경이 아니라 그 변경이 취소되므로 실행하지 않았습니다. 다시 조사한 뒤 새 보고서에서 승인하세요.`);
  // 마지막 변경이 이미 되돌리기면 또 되돌리지 않는다 (고장 난 상태로 돌아간다)
  if (/롤백|되돌|revert/i.test(pick.last_title)) return refuse(`마지막 변경이 이미 되돌리기입니다 ("${pick.last_title}"). 또 되돌리면 그 전 상태로 돌아가므로 실행하지 않았습니다.`);
  if (prev.statusCode !== 200) return refuse(`이전 버전 파일 읽기 실패 (${prev.statusCode}).`);
  // 롤백은 파일 전체를 되돌린다. 다른 리소스까지 되돌리지 않게, 이 Deployment 하나만 든 파일에서만 한다.
  if (docs.length !== 1) return refuse(`배포 파일 \`${req.manifest}\` 에 리소스가 ${docs.length}개 들어 있어 파일 전체를 되돌리지 않습니다. 사람이 직접 되돌리세요.`);
  out = Buffer.from(prev.body.content, 'base64').toString('utf8');
  const before = out.split(/^---[ \t]*$/m).filter(p => p.trim());
  if (before.length !== 1 || !isTarget(before[0])) return refuse(`이전 버전의 \`${req.manifest}\` 가 이 Deployment 하나만 든 파일이 아니라 되돌리지 않습니다.`);
  if (out === src) return refuse('직전 커밋과 내용이 같아 되돌릴 것이 없습니다.');
  const re = /image: \S+@sha256:([0-9a-f]{12})/;
  const img = (src.match(re)?.[1] ?? '') !== (out.match(re)?.[1] ?? '') ? ` (이미지 ${src.match(re)?.[1]} → ${out.match(re)?.[1]})` : ' (이미지는 그대로, 설정 변경 취소)';
  what = `마지막 변경 취소: "${pick.last_title}"${img}`;
  message = `${req.namespace}: ${req.deploy} 직전 상태로 롤백 (Slack 승인)\n\n되돌린 커밋 ${pick.last_sha}: ${pick.last_title}\n되돌아간 상태 ${pick.prev_sha}`;
}
return [{ json: { ...req, ok: true, what, put: { message, content: Buffer.from(out, 'utf8').toString('base64'), sha: cur.body.sha, branch: '@default' } } }];
"""
PREV_REF = r"""
// 이 파일을 바꾼 최근 커밋 2개 중 두 번째(직전 상태)를 고른다.
const req = $('대상 판단').item.json;
const list = Array.isArray($json.body) ? $json.body : [];
return [{ json: { ...req, prev_sha: list[1]?.sha ?? null, last_sha: String(list[0]?.sha ?? '').slice(0, 7),
  last_at: list[0]?.commit?.committer?.date ?? null,
  last_title: String(list[0]?.commit?.message ?? '').split('\n')[0].slice(0, 80) } }];
"""
GIT_DONE = r"""
const req = $('파일 고치기').item.json;
const ok = [200, 201].includes($json.statusCode);
const sha = ok ? $json.body.commit.sha : '';
return [{ json: { ...req, result: ok ? (req.op === 'scale' ? 'scale_committed' : 'rollback_committed') : 'commit_failed',
  done: ok ? `\`${req.op}\` ${req.namespace}/${req.deploy} (${req.what})` : null,
  note: ok ? `${req.deploy} ${req.op === 'scale' ? '1대 늘리기' : '되돌리기'} (<@${req.user_id}> 승인) · ${req.what}. 배포 저장소에 커밋(<${$json.body.commit.html_url}|${sha.slice(0, 7)}>)했고, 검사 → Argo CD 반영까지 3~5분 걸립니다. 5분 뒤 이 스레드에 결과를 답니다.`
    : `배포 저장소에 커밋하지 못했습니다 (GitHub ${$json.statusCode}: ${String($json.body?.message ?? '').replace(/[<>`*_~|]/g, ' ').slice(0, 160)})` } }];
"""
ACT_REPLY = r"""
// 스레드 답장 + 실행한 조치의 버튼을 카드에서 빼고 "누가 언제 승인" 한 줄로 바꾼다 (두 번 누르지 않게).
// 격리 버튼은 하지 않았을 때(이미 격리됨, 보호 라벨 없음, 실패)도 버튼 자리에 이유를 적고 다시 누를 수 없게 한다.
const it = $json;
const quar = it.op === 'quarantine_pod';
let card = null;
if ((it.done || quar) && it.message_ts && (it.message?.blocks ?? []).length) {
  const kst = new Date().toLocaleString('ko-KR', { timeZone: 'Asia/Seoul', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
  const mark = !quar ? `:white_check_mark: ${it.done} · <@${it.user_id}> 승인 · ${kst}`
    : it.done ? `:lock: 격리함 · <@${it.user_id}> · ${kst}` : `:warning: ${String(it.note ?? '격리하지 않았습니다').slice(0, 200)} · <@${it.user_id}> · ${kst}`;
  const out = [];
  for (const b of it.message.blocks) {
    if (b.type !== 'actions') { out.push(b); continue; }
    const rest = (b.elements ?? []).filter(e => !(e.action_id === it.action?.id && String(e.value) === String(it.action?.value)));
    if (rest.length !== (b.elements ?? []).length) out.push({ type: 'context', elements: [{ type: 'mrkdwn', text: mark }] });
    if (rest.length) out.push({ ...b, elements: rest });
  }
  card = { channel: it.channel_id, ts: it.message_ts, text: it.message?.text || '조치 승인', blocks: out };
}
// 실제로 한 조치는 KubeScope 채널에도 (대상의 네임스페이스·이름을 라벨로, 채널 조건이 고른다)
const target = {};
if (it.namespace) target.namespace = String(it.namespace);
if (it.deploy) target.deployment = String(it.deploy);
if (it.pod) target.pod = String(it.pod);
const kubescope = it.done ? { kind: 'bot', title: `조치 · ${String(it.done).slice(0, 200)}`, thread: String(it.thread_id ?? ''), labels: target } : null;
// 결과 머리: 진행 중(효과는 뒤에 확인) · 완료 · 실행 안 함(거절, 이유와 다음에 할 것) · 실패
const r = String(it.result ?? it.op ?? '');
const [icon, word] = ['restarted', 'scale_committed', 'rollback_committed'].includes(r) ? [':large_blue_circle:', '진행 중']
  : ['deleted', 'quarantined'].includes(r) ? [':large_green_circle:', '완료']
  : /failed$/.test(r) ? [':red_circle:', '실패']
  : [':white_circle:', '실행하지 않았습니다'];
const text = it.note ? `${icon} *${word}* · ${it.note}` : '처리했습니다.';
// 격리함: 스레드 한 줄에 다음 할 일과 [격리 파드 지우기] (sec_delete_pod, 격리 라벨이 붙은 파드만 지운다)
const blocks = quar && r === 'quarantined' ? [
  { type: 'section', text: { type: 'mrkdwn', text: `${text}\n*할 일:* 격리 파드의 로그·파일로 증거를 확인한 뒤 [격리 파드 지우기]` } },
  { type: 'actions', elements: [{ type: 'button', style: 'danger', action_id: 'sec_delete_pod', value: `${it.namespace}/${it.pod}`, text: { type: 'plain_text', text: '격리 파드 지우기' },
    confirm: { title: { type: 'plain_text', text: '격리 파드 지우기' }, confirm: { type: 'plain_text', text: '지우기' }, deny: { type: 'plain_text', text: '취소' },
      text: { type: 'mrkdwn', text: `\`${it.pod}\` 를 지웁니다. 파드 안의 파일은 사라집니다 (필요하면 런북의 증거 보관을 먼저). 이미지·노드·격리 기록은 감사 로그에, 컨테이너 로그는 Loki 에 7일 남습니다.` } } }] },
] : null;
// 진행 중인 조치는 뒤에 결과를 본다: 재시작 90초, 커밋(증설·되돌리기)은 Argo CD 반영을 기다려 5분, 격리는 새 파드가 뜨는 30초
const effect = (word === '진행 중' || (quar && r === 'quarantined')) && it.deploy ? { op: quar ? 'quarantine' : it.op, namespace: it.namespace, deploy: it.deploy, what: it.what ?? null,
  replicas: it.replicas ?? null, channel: it.channel_id, thread_ts: it.thread_id, wait: quar ? 30 : it.op === 'restart' ? 90 : 300, at: Date.now() } : null;
return [{ json: { channel: it.channel_id, thread_ts: it.thread_id, text, blocks, card, kubescope, effect,
  audit: { flow: 'wf-03-actions', result: it.result ?? it.op, op: it.op, target: it.pod ? `${it.namespace}/${it.pod}` : it.deploy ? `${it.namespace}/deployment/${it.deploy}` : null,
    detail: it.what ?? null, evidence: it.evidence ?? null, user_id: it.user_id, role: it.role, channel_id: it.channel_id, thread_id: it.thread_id,
    // 격리 버튼: 어느 알림의 어떤 판단이었는지. 정책 제안 학습이 result=quarantined 인 줄을 사람이 정한 공격 세션으로 읽는다
    ...(quar ? { alert: it.alert ?? null, risk: it.risk ?? null, reasons: it.reasons ?? null, quarantined_at: it.quarantined_at ?? null } : {}) } } }];
"""
EFFECT = r"""
// 조치 몇 분 뒤 Deployment 상태로 결과를 본다. 재시작: 새 파드가 다 준비됐나. 증설: replicas 가 늘었나. 되돌리기: 이미지가 바뀌었나.
const ef = $('답장 정리').item.json.effect;
const res = $json;
const d = res.body ?? {};
const want = Number(d.spec?.replicas ?? 0);
const st = d.status ?? {};
const ready = Number(st.readyReplicas ?? 0), updated = Number(st.updatedReplicas ?? 0);
const rolled = (st.observedGeneration ?? 0) >= (d.metadata?.generation ?? 0) && updated === want && ready === want && !st.unavailableReplicas;
let ok = res.statusCode === 200 && rolled, pending = '';
if (res.statusCode === 200 && ef.op === 'scale') {
  const to = Number((String(ef.what ?? '').match(/→ (\d+)/) ?? [])[1] ?? 0);
  if (to && want < to) { ok = false; pending = `아직 replicas ${want} 입니다 (Argo CD 가 반영하기 전).`; }
}
if (res.statusCode === 200 && ef.op === 'rollback') {
  const img = (String(ef.what ?? '').match(/→ ([0-9a-f]{12})/) ?? [])[1];
  const now = (d.spec?.template?.spec?.containers ?? []).map(c => String(c.image)).join(' ');
  if (img && !now.includes(img)) { ok = false; pending = '아직 이전 이미지로 바뀌지 않았습니다 (Argo CD 가 반영하기 전).'; }
}
const mins = Math.max(1, Math.round((Date.now() - ef.at) / 60000));
if (ef.op === 'quarantine') {
  // 격리 뒤 새 파드: ReplicaSet 이 격리한 파드 대신 띄운 파드가 준비됐나
  const text = res.statusCode !== 200 ? `:large_orange_circle: *확인 못 함* · 격리 뒤 ${ef.deploy} 상태를 읽지 못했습니다 (쿠버네티스 ${res.statusCode}). __KC_VIEW__ 에서 새 파드를 확인하세요.`
    : ready >= want ? `:large_green_circle: *새 파드* · ${ef.deploy} ${ready}/${want} 준비됨. 격리한 파드 대신 떴습니다 (${mins}분 뒤 확인).`
    : `:large_orange_circle: *새 파드가 아직 준비되지 않음* · ${ef.deploy} ${ready}/${want} (${mins}분 뒤).\n*할 일:* __KC_VIEW__ 에서 ${ef.namespace}/${ef.deploy} 파드의 이벤트(이미지, 스케줄, 준비 검사)를 확인`;
  return [{ json: { channel: ef.channel, thread_ts: ef.thread_ts, text } }];
}
const name = { restart: '재시작', scale: '1대 늘리기', rollback: '되돌리기' }[ef.op] ?? ef.op;
const text = res.statusCode !== 200 ? `:large_orange_circle: *확인 못 함* · ${ef.deploy} ${name} 뒤 상태를 읽지 못했습니다 (쿠버네티스 ${res.statusCode}). __KC_VIEW__ 에서 직접 확인하세요.`
  : ok ? `:large_green_circle: *완료* · ${ef.deploy} ${name}${ef.op === 'restart' ? '이' : '가'} 끝났습니다. 파드 ${want}개가 모두 준비됐습니다 (${mins}분 뒤 확인).\n원래 알림이 풀리면 알림 글이 해소로 바뀝니다. 증상이 계속되면 \`@봇 다시 조사해줘\` 로 물어보세요.`
  : `:large_orange_circle: *아직 끝나지 않음* · ${ef.deploy} ${name} ${mins}분 뒤: ${pending || `준비된 파드 ${ready}/${want}개 (새 버전 ${updated}개).`}\n*할 일:* __KC_VIEW__ 에서 ${ef.namespace}/${ef.deploy} 파드의 이벤트(이미지, 스케줄, 준비 검사)를 확인`;
return [{ json: { channel: ef.channel, thread_ts: ef.thread_ts, text } }];
"""
AUDIT_03 = """
return [{ json: { ...$('답장 정리').item.json.audit, slack_status: $('답장').item.json.statusCode, execution_id: $execution.id } }];
"""
_DEPLOY_API = f"={{{{ '{K8S}/apis/apps/v1/namespaces/' + $json.namespace + '/deployments/' + $json.deploy }}}}"
_T = "$('대상 판단').item.json"
_FILE = lambda ref: "={{ '" + DEPLOY_REPO_API + "/contents/' + " + _T + ".manifest + '?ref=' + " + ref + " }}"  # noqa: E731
actions = workflow(W, "WF-03 actions (승인 조치)", [
    node(W, "WF-01 에서 호출", "n8n-nodes-base.executeWorkflowTrigger", 1.1, (0, 300), {"inputSource": "passthrough"}),
    code(W, "요청 정리", (220, 300), ACT_REQ),
    if_true(W, "격리 파드 삭제?", (440, 300), "={{ $json.op === 'delete_pod' }}"),
    # 위험 세션 격리 (sec_quarantine_pod): 다시 확인 → WF-05 (자동 격리와 같은 상한·동작) → 결과
    if_true(W, "격리 요청?", (550, 400), "={{ $json.op === 'quarantine_pod' }}"),
    http(W, "격리 대상 조회", (660, 400), "GET",
         f"={{{{ '{K8S}/api/v1/namespaces/' + $json.namespace + '/pods/' + $json.pod }}}}", None, "k8s_actions"),
    code(W, "격리 전 확인", (770, 400), QUAR_CHECK),
    if_true(W, "격리해도 됨?", (880, 400), "={{ $json.ok }}"),
    node(W, "격리 (WF-05)", "n8n-nodes-base.executeWorkflow", 1.2, (990, 400),
         {"workflowId": {"__rl": True, "value": WF["quarantine"], "mode": "id"}, "mode": "each", "options": {"waitForSubWorkflow": True}}),
    code(W, "격리 결과", (1100, 400), QUAR_DONE),
    http(W, "파드 확인", (660, 200), "GET",
         f"={{{{ '{K8S}/api/v1/namespaces/' + $json.namespace + '/pods/' + $json.pod }}}}", None, "k8s_actions"),
    code(W, "확인", (880, 200), ACT_CHECK),
    if_true(W, "격리된 파드?", (1100, 200), "={{ $json.ok }}"),
    # 지우기 직전에 누가 지웠는지 남긴다 (KubeScope 격리 화면이 읽는다). 기록일 뿐이라 실패해도(정책 거절 등) 지우기는 그대로 한다.
    http(W, "지운 쪽 남기기", (1210, 100), "PATCH",
         f"={{{{ '{K8S}/api/v1/namespaces/' + $json.namespace + '/pods/' + $json.pod }}}}", ACT_DELETED_BY, "k8s_actions",
         headers={"Content-Type": "application/merge-patch+json"}),
    http(W, "삭제", (1320, 100), "DELETE",
         f"={{{{ '{K8S}/api/v1/namespaces/' + $('확인').item.json.namespace + '/pods/' + $('확인').item.json.pod }}}}", None, "k8s_actions"),
    code(W, "삭제 결과", (1540, 100), ACT_DONE),
    # 재시작
    if_true(W, "Deployment 조치?", (660, 500), "={{ ['restart', 'scale', 'rollback'].includes($json.op) }}"),
    # 제안을 한 번 쓴다 (연타·동시 승인·버튼 값 위조를 agent DB 의 조건부 update 하나로 막는다). 연결 실패만 다시 시도한다.
    http(W, "제안 사용", (770, 560), "POST", f"{AGENT}/proposals/use",
         "={{ JSON.stringify({ id: $json.proposal, action: $json.op, user_id: $json.user_id, channel: $json.channel_id, message_ts: $json.message_ts }) }}",
         "agent", timeout_ms=10000) | {"retryOnFail": True, "maxTries": 3, "waitBetweenTries": 1000},
    code(W, "제안 확인", (770, 620), PROPOSAL_USE),
    if_true(W, "제안 유효?", (770, 680), "={{ $json.ok }}"),
    http(W, "Deployment 확인", (880, 500), "GET", _DEPLOY_API, None, "k8s_actions"),
    code(W, "대상 판단", (880, 600), ACT_TARGET),
    if_true(W, "허용된 대상?", (880, 700), "={{ $json.ok }}"),
    if_true(W, "재시작?", (1100, 500), "={{ $json.op === 'restart' }}"),
    code(W, "재시작 판단", (1100, 440), RESTART_PLAN),
    if_true(W, "재시작 가능?", (1320, 440), "={{ $json.ok }}"),
    http(W, "재시작", (1540, 380), "PATCH", _DEPLOY_API, "={{ JSON.stringify($json.patch) }}", "k8s_actions",
         headers={"Content-Type": "application/merge-patch+json"}),
    code(W, "재시작 결과", (1760, 380), RESTART_DONE),
    # 증설·롤백 (배포 저장소 커밋)
    http(W, "현재 파일", (1100, 700), "GET", _FILE("'@default'"), None, "gateway"),
    if_true(W, "롤백?", (1320, 700), "={{ $('대상 판단').item.json.op === 'rollback' }}"),
    http(W, "최근 커밋", (1540, 620), "GET",
         "={{ '" + DEPLOY_REPO_API + "/commits?sha=@default&per_page=2&path=' + encodeURIComponent(" + _T + ".manifest) }}", None, "gateway"),
    code(W, "직전 커밋", (1760, 620), PREV_REF),
    http(W, "이전 파일", (1980, 620), "GET", _FILE("($json.prev_sha ?? '@default')"), None, "gateway"),
    code(W, "파일 고치기", (2200, 700), GIT_EDIT),
    if_true(W, "커밋할 것?", (2420, 700), "={{ $json.ok }}"),
    http(W, "커밋", (2640, 640), "PUT",
         "={{ '" + DEPLOY_REPO_API + "/contents/' + $json.manifest }}", "={{ JSON.stringify($json.put) }}", "gateway"),
    code(W, "커밋 결과", (2860, 640), GIT_DONE),
    code(W, "답장 정리", (3080, 300), ACT_REPLY),
    http(W, "답장", (3300, 300), "POST", f"{GATEWAY}/slack/post", POST_SLACK, "gateway"),
    if_true(W, "카드 고칠 것?", (3520, 300), "={{ !!$('답장 정리').item.json.card }}"),
    http(W, "카드 고치기", (3740, 220), "POST", f"{GATEWAY}/slack/update", "={{ JSON.stringify($('답장 정리').item.json.card) }}", "gateway"),
    code(W, "감사 기록", (3960, 300), AUDIT_03),
    call_audit(W, "감사 (WF-99)", (4180, 300)),
    # 진행 중인 조치의 결과 확인 (재시작 90초, 증설·되돌리기 5분 뒤)
    if_true(W, "결과 볼 것?", (4180, 500), "={{ !!$('답장 정리').item.json.effect }}"),
    node(W, "결과 기다리기", "n8n-nodes-base.wait", 1.1, (4400, 500), {"amount": "={{ $('답장 정리').item.json.effect.wait }}", "unit": "seconds"},
         webhookId=nid(W, "effect-wait/hook")),
    http(W, "Deployment 다시 확인", (4620, 500), "GET",
         f"={{{{ '{K8S}/apis/apps/v1/namespaces/' + $('답장 정리').item.json.effect.namespace + '/deployments/' + $('답장 정리').item.json.effect.deploy }}}}", None, "k8s_actions"),
    code(W, "결과 글", (4840, 500), EFFECT),
    http(W, "결과 올리기", (5060, 500), "POST", f"{GATEWAY}/slack/post", "={{ JSON.stringify({ channel: $json.channel, thread_ts: $json.thread_ts, text: $json.text }) }}", "gateway"),
], links(
    ("WF-01 에서 호출", "요청 정리"), ("요청 정리", "격리 파드 삭제?"),
    ("격리 파드 삭제?", "파드 확인", 0), ("격리 파드 삭제?", "격리 요청?", 1),
    ("격리 요청?", "격리 대상 조회", 0), ("격리 요청?", "Deployment 조치?", 1),
    ("격리 대상 조회", "격리 전 확인"), ("격리 전 확인", "격리해도 됨?"), ("격리해도 됨?", "격리 (WF-05)", 0), ("격리해도 됨?", "답장 정리", 1),
    ("격리 (WF-05)", "격리 결과"), ("격리 결과", "답장 정리"),
    ("Deployment 조치?", "제안 사용", 0), ("Deployment 조치?", "답장 정리", 1),
    ("제안 사용", "제안 확인"), ("제안 확인", "제안 유효?"), ("제안 유효?", "Deployment 확인", 0), ("제안 유효?", "답장 정리", 1),
    ("Deployment 확인", "대상 판단"), ("대상 판단", "허용된 대상?"), ("허용된 대상?", "재시작?", 0), ("허용된 대상?", "답장 정리", 1),
    ("파드 확인", "확인"), ("확인", "격리된 파드?"), ("격리된 파드?", "지운 쪽 남기기", 0), ("지운 쪽 남기기", "삭제"), ("격리된 파드?", "답장 정리", 1),
    ("삭제", "삭제 결과"), ("삭제 결과", "답장 정리"),
    ("재시작?", "재시작 판단", 0), ("재시작?", "현재 파일", 1),
    ("재시작 판단", "재시작 가능?"), ("재시작 가능?", "재시작", 0), ("재시작 가능?", "답장 정리", 1),
    ("재시작", "재시작 결과"), ("재시작 결과", "답장 정리"),
    ("현재 파일", "롤백?"), ("롤백?", "최근 커밋", 0), ("롤백?", "파일 고치기", 1),
    ("최근 커밋", "직전 커밋"), ("직전 커밋", "이전 파일"), ("이전 파일", "파일 고치기"),
    ("파일 고치기", "커밋할 것?"), ("커밋할 것?", "커밋", 0), ("커밋할 것?", "답장 정리", 1),
    ("커밋", "커밋 결과"), ("커밋 결과", "답장 정리"),
    ("답장 정리", "답장"), ("답장", "카드 고칠 것?"), ("카드 고칠 것?", "카드 고치기", 0), ("카드 고칠 것?", "감사 기록", 1),
    ("카드 고치기", "감사 기록"), ("감사 기록", "감사 (WF-99)"), ("감사 기록", "결과 볼 것?"),
    ("결과 볼 것?", "결과 기다리기", 0), ("결과 기다리기", "Deployment 다시 확인"), ("Deployment 다시 확인", "결과 글"), ("결과 글", "결과 올리기"),
))

# ---------------- WF-05 quarantine ----------------
# WF-02(자동 격리)와 WF-03(사람이 누른 격리 버튼)이 파드마다 한 번씩 부른다. 파드 하나: 조회 → 상한 확인 → 라벨 바꾸기 → 결과.
# 입력: { namespace, pod, reason, by? }. by 는 누른 사람 (WF-03 만).
W = WF["quarantine"]
_POD = f"={{{{ '{K8S}/api/v1/namespaces/' + $('WF-02 에서 호출').item.json.namespace + '/pods/' + $('WF-02 에서 호출').item.json.pod }}}}"
quarantine = workflow(W, "WF-05 quarantine (파드 격리)", [
    node(W, "WF-02 에서 호출", "n8n-nodes-base.executeWorkflowTrigger", 1.1, (0, 300), {"inputSource": "passthrough"}),
    http(W, "파드 조회", (220, 300), "GET", _POD, None, "k8s_actions"),
    http(W, "격리 수 조회", (440, 300), "GET",
         f"={{{{ '{K8S}/api/v1/namespaces/' + $('WF-02 에서 호출').item.json.namespace + '/pods?labelSelector={QUARANTINE_LABEL}%3Dtrue&limit=50' }}}}", None, "k8s_actions"),
    code(W, "격리 계획", (660, 300), QUARANTINE_PLAN),
    if_true(W, "격리 필요?", (880, 300), "={{ $json.do }}"),
    # 연결이 끊기면(API 서버 재시작 등) 다시 시도한다. 같은 라벨 바꾸기라 두 번 해도 결과가 같다.
    http(W, "격리", (1100, 200), "PATCH", _POD, "={{ JSON.stringify($json.patch) }}",
         "k8s_actions", headers={"Content-Type": "application/merge-patch+json"}) | {"retryOnFail": True, "maxTries": 3, "waitBetweenTries": 2000},
    code(W, "결과", (1320, 300), QUARANTINE_RESULT),
], links(("WF-02 에서 호출", "파드 조회"), ("파드 조회", "격리 수 조회"), ("격리 수 조회", "격리 계획"), ("격리 계획", "격리 필요?"),
         ("격리 필요?", "격리", 0), ("격리 필요?", "결과", 1), ("격리", "결과")))

# ---------------- WF-07 fix (수정안 루프) ----------------
# 1) WF-01 에서 호출: 보고서의 [수정안 만들기](fix_make, 값 = 사건 번호), 진행 글의 [PR 올리기]·[버리기]·[다시 만들기]·[되돌리기]·[다시 고치기](act_fix_*, 값 = 수정안 id).
#    KubeScope 화면(비용·네트워크 정책)의 수정안 요청(fix_request, 값 = KubeScope 가 만든 인계서 JSON)은 Slack 글 없이 agent 에 바로 넘긴다.
#    진행은 KubeScope 수정안 화면에서 본다 (place = {kubescope: 'page'}). 인계서의 모양은 agent 가 다시 검사한다.
#    operator 만. Slack 과 KubeScope 채널(channel.act 를 KubeScope 가 확인, 원래 Slack 글·스레드를 함께 받음)에서. 만들기와 다시 고치기는 스레드에 진행 글을
#    먼저 올리고 그 글을 새 수정안의 자리(place)로 agent 에 넘긴다 (다시 고치기의 옛 진행 글은 "다시 고침" 으로 끝나고 새 글이 이어 간다).
# 2) agent 의 진행 이벤트(webhook fix-event): 자리의 진행 글을 그 상태로 고친다. 준비됨이면 줄 단위 diff 를 스레드에 단다.
#    수정안 한 줄(e.kubescope: 상태·바뀌는 줄·기록·만든 사람)은 gateway 를 거쳐 KubeScope 수정안 화면으로 보낸다 (KubeScope 를 안 쓰면 gateway 가 버림).
#    같은 이벤트를 두 번 받아도 같은 글이 된다 (diff 댓글만 한 번 더 달릴 수 있다).
W = WF["fix"]
FIX_REQ = """
const ev = $json;
const id = String(ev.action?.id ?? ''), value = String(ev.action?.value ?? '');
let op = id === 'fix_make' ? 'make' : id === 'fix_request' ? 'request' : id === 'act_fix_rework' ? 'rework' : /^act_fix_(pr|discard|retry|revert|reverify|revise)$/.test(id) ? 'use' : 'unknown', note = '';
// 화면의 수정안 요청: 값이 인계서다 (8KB 까지). 모양은 agent 가 handoff 검사로 다시 본다
let handoff = null;
if (op === 'request') {
  try { handoff = value.length <= 8192 ? JSON.parse(value) : null; } catch (e) { handoff = null; }
}
// 댓글로 다시 쓰기: 값이 수정안 id 와 고른 댓글이다 (초안 댓글은 KubeScope 에만 있다). 댓글의 모양은 agent 가 다시 확인한다
let run = value, comments = null;
if (id === 'act_fix_revise') {
  let v = null;
  try { v = JSON.parse(value); } catch (e) { v = null; }
  run = String(v?.fix ?? '');
  comments = Array.isArray(v?.comments) ? v.comments.slice(0, 20) : [];
}
if (ev.platform !== 'slack' && ev.platform !== 'kubescope') { op = 'deny'; note = '수정안은 Slack 이나 KubeScope 채널에서 만들고 고를 수 있습니다.'; }
else if (ev.role !== 'operator') { op = 'deny'; note = '수정안 버튼은 operator 만 누를 수 있습니다.'; }
else if (op === 'unknown') { op = 'deny'; note = `모르는 버튼입니다 (${id.slice(0, 40)}).`; }
else if (op === 'make' && !/^[0-9]{1,9}$/.test(value)) { op = 'deny'; note = '사건 번호가 올바르지 않습니다.'; }
else if (op === 'request' && ev.platform !== 'kubescope') { op = 'deny'; note = '화면의 수정안 요청은 KubeScope 에서만 옵니다.'; }
else if (op === 'request' && (!handoff || typeof handoff !== 'object' || Array.isArray(handoff))) { op = 'deny'; note = '수정안 요청의 인계서가 올바르지 않습니다.'; }
else if (comments && ev.platform !== 'kubescope') { op = 'deny'; note = '댓글로 다시 쓰기는 KubeScope 수정안 화면에서 합니다.'; }
else if (comments && !comments.length) { op = 'deny'; note = '고른 댓글이 없습니다.'; }
else if ((op === 'use' || op === 'rework') && !/^[0-9a-f]{12}$/.test(run)) { op = 'deny'; note = '수정안 번호가 올바르지 않습니다.'; }
return [{ json: { ...ev, op, note, incident_id: op === 'make' ? Number(value) : null, fix_run: op === 'use' || op === 'rework' ? run : null, comments, handoff } }];
"""
FIX_RENDER = """
// 진행 이벤트 → 진행 글 (머리 한 줄, 바꾼 내용 한 문장(머리말 없이), 바뀐 곳, 영향, 버튼, 꼬리). 모델이 쓴 이유는 글자만 남긴다.
const e = $json.body ?? $json;
const clip = (t, n) => { const x = String(t ?? '').replace(/[<>]/g, ' ').replace(/\\s+/g, ' ').trim(); return x.length > n ? x.slice(0, n - 1) + '…' : x; };
const code = t => '`' + String(t ?? '').replace(/`/g, "'").slice(0, 160) + '`';
const ICON = { ready: ':large_blue_circle:', pr_open: ':large_blue_circle:', merged: ':large_green_circle:', verified: ':large_green_circle:',
  failed: ':red_circle:', not_target: ':white_circle:', discarded: ':white_circle:', stopped: ':white_circle:', expired: ':white_circle:',
  file_changed: ':large_orange_circle:', not_improved: ':large_orange_circle:', reverted: ':white_circle:', reworked: ':arrows_counterclockwise:' };
const d = e.detail ?? null;
const head = `${ICON[e.state] ?? ':hourglass_flowing_sand:'} *수정안* · ${clip(e.label, 80)}` + (d?.path ? ` · ${code(d.path)}` : '');
const blocks = [{ type: 'section', text: { type: 'mrkdwn', text: head } }];
const lines = [];
// 순서: 머리 → 바꾼 내용 한 문장 → 바뀌는 줄 → 영향·할 일 → 버튼
if (d?.reason) blocks.push({ type: 'section', text: { type: 'mrkdwn', text: clip(d.reason, 200) } });
// 바뀌는 칸 목록(리소스 · 칸 경로)은 길고 읽기 어렵다. 바뀌는 줄을 글에 보여 줄 때는 빼고, 줄이 없을 때만 쓴다.
const showDiff = !!d?.diff && ['checking', 'waiting_ci', 'ready', 'file_changed', 'pr_open'].includes(e.state);
if (!showDiff && d?.changes?.length) lines.push(d.changes.map(c => `• ${code(c)}`).join('\\n') + (d.more_changes ? `\\n• 외 ${d.more_changes}곳` : ''));
if (d?.impact?.length) lines.push(`*영향* ${d.impact.slice(0, 3).map(x => clip(x, 120)).join(' · ')}`);
if (e.error) lines.push(`*이유* ${clip(e.error, 400)}`);
// 나아지지 않은 원인 분석 (agent 가 모은 사실로 LLM 한 번). 나아지지 않음·다시 고침에서만
const r = e.retro ?? null;
if (r && ['not_improved', 'reworked'].includes(e.state)) {
  const ev2 = (r.evidence ?? []).slice(0, 3).map(x => `• ${clip(x.source, 30)}: ${clip(x.summary, 160)}`).join('\\n');
  const metric = r.before || r.after ? `\\n수정 전 ${clip(r.before, 120)} → 반영 뒤 ${clip(r.after, 120)}` : '';
  blocks.push({ type: 'section', text: { type: 'mrkdwn', text: `*원인 분석* · ${clip(r.cause_label, 40)}\\n${clip(r.summary, 400)}${metric}${ev2 ? '\\n' + ev2 : ''}`.slice(0, 2900) } });
  if (e.state === 'not_improved') lines.push(r.can_rework
    ? `*할 일:* 권하는 길은 *${clip(r.recommend_label, 40)}* 입니다. 다음 안: ${clip(r.next_hypothesis, 200)}\\n[다시 고치기] 는 새 수정안을 만들고 PR 전에 다시 묻습니다 (남은 횟수 ${Number(r.rework_left) || 0}). [되돌리기] 는 반영한 변경을 되돌리는 PR 을 올립니다.`
    : '*할 일:* 다시 고칠 안이 없거나 횟수를 다 썼습니다. 되돌릴지 정하고, 더 고치려면 사람이 조사해 주세요.');
} else if (e.state === 'not_improved') lines.push('*할 일:* 원인을 분석하지 못했습니다. 되돌릴지 정해 주세요.');
if (e.state === 'reworked' && /^[0-9a-f]{12}$/.test(String(e.next ?? ''))) lines.push(`새 수정안 ${code(e.next)} 의 진행 글에서 이어 갑니다.`);
if ((e.previous ?? []).length) lines.push(`이어진 시도 ${(e.previous ?? []).length + 1}번째 · 지난 수정안 ${(e.previous ?? []).filter(x => /^[0-9a-f]{12}$/.test(String(x))).map(code).join(', ')}`);
if (e.state === 'ready') lines.push('*할 일:* PR 을 올릴지 정해 주세요. 올리면 그 파일이 그 사이 바뀌지 않았는지 다시 보고, 병합은 저장소에서 사람이 합니다.');
// PR 링크: 저장소 이름과 번호가 형식에 맞을 때만 (모델이 쓴 글이 아니라 agent 가 저장한 값)
const prUrl = n => /^[A-Za-z0-9_.-]+[/][A-Za-z0-9_.-]+$/.test(String(d?.repo ?? '')) && Number.isInteger(Number(n)) && Number(n) > 0
  ? `<https://github.com/${d.repo}/pull/${Number(n)}|PR #${Number(n)}>` : `PR #${n}`;
if (e.state === 'pr_open' && e.pr_number) lines.push(`*할 일:* ${prUrl(e.pr_number)} 을 검토·병합하세요.`);
else if (e.pr_number) lines.push(prUrl(e.pr_number));
// 바뀌는 줄은 쓴 직후(검사 중)부터 글 안에 바로 보여 준다. 사람은 검사를 기다리지 않고 이 안으로 갈지 정한다.
// 글에는 30줄까지. 더 길면 준비됨에서 스레드에 60줄까지 단다.
const FENCE = '`'.repeat(3);
const dl = d?.diff ? String(d.diff).split('\\n') : [];
const fenced = ls => ls.join('\\n').split(FENCE).join('ʼʼʼ');
let cut = false;
if (dl.length && showDiff) {
  let body = fenced(dl.slice(0, 30));
  cut = dl.length > 30 || body.length > 2600;
  if (body.length > 2600) body = body.slice(0, 2600);
  const more = cut ? `\\n… (${dl.length > 30 ? `${dl.length - 30}줄 더, ` : ''}${e.state === 'ready' ? '스레드에' : '준비되면 스레드에'})` : '';
  const note = ['checking', 'waiting_ci'].includes(e.state) ? ' · 검사 중 (통과하면 [PR 올리기] 가 붙습니다)' : '';
  blocks.push({ type: 'section', text: { type: 'mrkdwn', text: `*바뀌는 줄*${note}\\n${FENCE}\\n${body}\\n${FENCE}${more}` } });
}
if (lines.length) blocks.push({ type: 'section', text: { type: 'mrkdwn', text: lines.join('\\n').slice(0, 2900) } });
const LABEL_CONFIRM = { act_fix_pr: '이 수정안을 PR 로 올립니다. 병합 전에는 아무것도 바뀌지 않습니다.',
  act_fix_discard: '이 수정안과 fix 브랜치를 버립니다. 올린 PR 이 있으면 함께 닫힙니다.', act_fix_retry: '바뀐 파일을 기준으로 수정안을 처음부터 다시 만듭니다.',
  act_fix_revert: '반영한 변경을 되돌리는 PR 을 올립니다.', act_fix_rework: '원인 분석을 바탕으로 새 수정안을 만듭니다. 만든 뒤 PR 을 올릴지 다시 정합니다.',
  act_fix_reverify: '지금 자료로 반영 결과를 다시 봅니다. 기준을 지키면 ‘나아짐’ 으로 바뀝니다. 저장소는 바꾸지 않습니다.' };
const btns = (e.buttons ?? []).filter(b => LABEL_CONFIRM[b.action_id] && /^[0-9a-f]{12}$/.test(String(b.value))).map(b => ({
  type: 'button', action_id: b.action_id, value: String(b.value), text: { type: 'plain_text', text: clip(b.text, 30) },
  // 강조는 에이전트가 정한 권하는 버튼 하나 (style 이 없는 옛 에이전트면 PR 올리기만)
  ...(('style' in b ? b.style === 'primary' : b.action_id === 'act_fix_pr') ? { style: 'primary' } : {}),
  confirm: { title: { type: 'plain_text', text: clip(b.text, 30) }, text: { type: 'mrkdwn', text: LABEL_CONFIRM[b.action_id] },
    confirm: { type: 'plain_text', text: '확인' }, deny: { type: 'plain_text', text: '취소' } } }));
if (btns.length) blocks.push({ type: 'actions', elements: btns });
const tail = [e.incident_id ? `사건 #${e.incident_id}` : null, `수정안 ${code(e.fix_run)}`, e.attempts ? `시도 ${e.attempts}번` : null,
  d?.branch ? `브랜치 ${code(d.branch)}` : null].filter(Boolean).join(' · ');
blocks.push({ type: 'context', elements: [{ type: 'mrkdwn', text: tail }] });
const place = e.place ?? {};
// 준비됨이고 글에 다 못 넣었으면: 스레드에 60줄까지 (넘으면 브랜치에서)
let diff = null;
if (e.state === 'ready' && cut && place.channel) {
  const ls = dl;
  const body = fenced(ls.slice(0, 60)) + (ls.length > 60 ? `\\n… (${ls.length - 60}줄 더, 브랜치 ${d.branch} 에서)` : '');
  diff = { channel: place.channel, thread_ts: place.thread_ts ?? place.ts, text: `*${clip(d.path, 120)}* 바뀌는 줄\\n${FENCE}\\n${body}\\n${FENCE}` };
}
return [{ json: { channel: place.channel ?? null, ts: place.ts ?? null, text: head.replace(/[*:`]/g, ''), blocks, diff, kubescope: e.kubescope ?? null,
  audit: { flow: 'wf-07-fix', result: `event:${e.state}`, fix_run: e.fix_run, incident_id: e.incident_id ?? null } } }];
"""
FIX_START_RESULT = """
// 수정안 만들기 결과. 201 이면 진행 이벤트가 진행 글을 고친다. 아니면 이유를 진행 글에 바로 쓴다.
// 화면의 수정안 요청은 진행 글을 올리지 않는다 (Slack 글이 없다)
const req = $('버튼 정리').item.json, post = $('진행 글').isExecuted ? $('진행 글').item.json : {}, res = $json;
const rework = req.op === 'rework';
const why = rework && res.body?.error ? String(res.body.error).slice(0, 200)
  : { 409: '이 사건에 진행 중인 수정안이 있습니다. 그 진행 글을 보세요.', 422: '이 보고서에는 수정 인계서가 없어 수정안을 만들 수 없습니다 (보안 사건이거나 원인이 설정이 아님).',
  503: '수정안 기능이 꺼져 있습니다.', 404: rework ? '없는 수정안입니다.' : '사건 기록이 없습니다.' }[res.statusCode] ?? `agent ${res.statusCode ?? '연결 실패'}`;
const ok = res.statusCode === 201 || res.statusCode === 200;
return [{ json: { ok, channel: req.channel_id, ts: post.body?.ts ?? null,
  text: ok ? '' : `:white_circle: *수정안* · 만들지 않음 · ${why}`,
  audit: { flow: 'wf-07-fix', result: `${req.op}:${ok ? 'queued' : res.statusCode ?? 'error'}`, user_id: req.user_id, incident_id: req.incident_id, from_fix_run: rework ? req.fix_run : null,
    fix_run: res.body?.fix_run?.fix_run ?? res.body?.fix_run ?? null } } }];
"""
FIX_USE_RESULT = """
// 진행 글 버튼 결과. 200 이면 새 상태로 진행 글을 그린다(진행 글 그리기), 아니면 스레드에 이유
const req = $('버튼 정리').item.json, res = $json;
if (res.statusCode === 200) return [{ json: { ok: true, body: res.body.fix_run } }];
const why = res.body?.error ?? res.body?.detail ?? `agent ${res.statusCode ?? '연결 실패'}`;
return [{ json: { ok: false, channel: req.channel_id, thread_ts: req.thread_id, text: `:white_circle: 수정안 버튼을 처리하지 못했습니다: ${String(why).slice(0, 200)}`,
  audit: { flow: 'wf-07-fix', result: `use:${res.statusCode ?? 'error'}`, user_id: req.user_id, fix_run: req.fix_run, action: req.action?.id } } }];
"""
FIX_AUDIT = """
// 어느 갈래에서 왔든 감사 기록 하나
const a = $json.audit ?? (() => { try { return $('진행 글 그리기').item.json.audit; } catch { return null; } })() ?? { flow: 'wf-07-fix', result: 'unknown' };
return [{ json: { ...a, execution_id: $execution.id } }];
"""
fix = workflow(W, "WF-07 fix (수정안)", [
    node(W, "WF-01 에서 호출", "n8n-nodes-base.executeWorkflowTrigger", 1.1, (0, 300), {"inputSource": "passthrough"}),
    code(W, "버튼 정리", (220, 300), FIX_REQ),
    if_true(W, "만들기?", (440, 300), "={{ $json.op === 'make' || $json.op === 'rework' }}"),
    if_true(W, "화면 요청?", (660, 330), "={{ $json.op === 'request' }}"),
    http(W, "진행 글", (660, 200), "POST", f"{GATEWAY}/slack/post",
         "={{ JSON.stringify({ channel: $json.channel_id, thread_ts: $json.thread_id, text: $json.op === 'rework' "
         "? ':hourglass_flowing_sand: *수정안* · 원인 분석을 바탕으로 다시 고치려고 줄 섰습니다' : ':hourglass_flowing_sand: *수정안* · 만들려고 줄 섰습니다' }) }}", "gateway"),
    http(W, "수정안 시작", (880, 200), "POST",
         "={{ $('버튼 정리').item.json.op === 'rework' ? '" + AGENT + "/fixes/' + $('버튼 정리').item.json.fix_run + '/rework' : '" + AGENT + "/fixes' }}",
         "={{ JSON.stringify($('버튼 정리').item.json.op === 'request' "
         "? { handoff: $('버튼 정리').item.json.handoff, user_id: $('버튼 정리').item.json.user_id, place: { kubescope: 'page' } } "
         ": { incident_id: $('버튼 정리').item.json.incident_id, user_id: $('버튼 정리').item.json.user_id, "
         "place: { channel: $('버튼 정리').item.json.channel_id, ts: $json.body?.ts, thread_ts: $('버튼 정리').item.json.thread_id } }) }}", "agent", timeout_ms=15000),
    code(W, "시작 결과", (1100, 200), FIX_START_RESULT),
    if_true(W, "시작 못 함?", (1320, 200), "={{ !$json.ok && !!$json.ts }}"),
    http(W, "진행 글에 이유", (1540, 150), "POST", f"{GATEWAY}/slack/update",
         "={{ JSON.stringify({ channel: $json.channel, ts: $json.ts, text: $json.text }) }}", "gateway"),
    if_true(W, "고르기?", (660, 450), "={{ $json.op === 'use' }}"),
    http(W, "버튼 전달", (880, 450), "POST", "={{ '" + AGENT + "/fixes/' + $json.fix_run + '/use' }}",
         "={{ JSON.stringify({ action_id: $json.action.id, user_id: $json.user_id, ...($json.comments ? { comments: $json.comments } : {}) }) }}", "agent", timeout_ms=30000),
    code(W, "고르기 결과", (1100, 450), FIX_USE_RESULT),
    if_true(W, "고름?", (1320, 450), "={{ $json.ok }}"),
    http(W, "고르기 실패 답장", (1540, 550), "POST", f"{GATEWAY}/slack/post",
         "={{ JSON.stringify({ channel: $json.channel, thread_ts: $json.thread_ts, text: $json.text }) }}", "gateway"),
    http(W, "거절 답장", (660, 650), "POST", f"{GATEWAY}/slack/post",
         "={{ JSON.stringify({ channel: $json.channel_id, thread_ts: $json.thread_id, text: $json.note }) }}", "gateway"),
    webhook(W, "진행 이벤트", (1100, 800), "fix-event", "agent", respond="lastNode"),
    code(W, "진행 글 그리기", (1760, 650), FIX_RENDER),
    http(W, "진행 글 고치기", (1980, 650), "POST", f"{GATEWAY}/slack/update",
         "={{ JSON.stringify({ channel: $json.channel, ts: $json.ts, text: $json.text, blocks: $json.blocks }) }}", "gateway"),
    http(W, "KubeScope 수정안", (2200, 650), "POST", f"{GATEWAY}/kubescope/fixes",
         "={{ JSON.stringify($('진행 글 그리기').item.json.kubescope ?? null) }}", "gateway"),
    if_true(W, "diff 있음?", (2420, 650), "={{ !!$('진행 글 그리기').item.json.diff }}"),
    http(W, "diff 올리기", (2640, 600), "POST", f"{GATEWAY}/slack/post",
         "={{ JSON.stringify($('진행 글 그리기').item.json.diff) }}", "gateway"),
    # 진행 이벤트는 흐름이 끝난 뒤 답한다(lastNode). diff 가 없으면 마지막 노드(IF 거짓)가 항목을 내지 않아
    # n8n 이 "No item to return" 500 을 주던 것 (12-14 운영 시험) → 거짓 쪽도 항목을 내는 끝 노드로 보낸다.
    node(W, "diff 없음", "n8n-nodes-base.noOp", 1, (2640, 700), {}),
    code(W, "감사 기록", (2420, 300), FIX_AUDIT),
    call_audit(W, "감사 (WF-99)", (2640, 300)),
], links(
    ("WF-01 에서 호출", "버튼 정리"), ("버튼 정리", "만들기?"),
    ("만들기?", "진행 글", 0), ("만들기?", "화면 요청?", 1),
    ("화면 요청?", "수정안 시작", 0), ("화면 요청?", "고르기?", 1),
    ("진행 글", "수정안 시작"), ("수정안 시작", "시작 결과"), ("시작 결과", "시작 못 함?"), ("시작 결과", "감사 기록"),
    ("시작 못 함?", "진행 글에 이유", 0),
    ("고르기?", "버튼 전달", 0), ("고르기?", "거절 답장", 1),
    ("버튼 전달", "고르기 결과"), ("고르기 결과", "고름?"),
    ("고름?", "진행 글 그리기", 0), ("고름?", "고르기 실패 답장", 1), ("고르기 실패 답장", "감사 기록"),
    ("진행 이벤트", "진행 글 그리기"), ("진행 글 그리기", "진행 글 고치기"), ("진행 글 고치기", "KubeScope 수정안"), ("KubeScope 수정안", "diff 있음?"),
    ("diff 있음?", "diff 올리기", 0), ("diff 있음?", "diff 없음", 1), ("진행 글 그리기", "감사 기록"),
    ("감사 기록", "감사 (WF-99)"),
))


# ---------------- WF-99 audit ----------------
W = WF["audit"]
ON_ERROR = """
// 다른 워크플로가 실패하면 여기로 온다 (워크플로 설정의 Error Workflow)
const e = $json;
return [{ json: { flow: e.workflow?.name ?? 'unknown', result: 'error', execution_id: e.execution?.id ?? null,
  failed_node: e.execution?.lastNodeExecuted ?? null, error: (e.execution?.error?.message ?? '').slice(0, 500) } }];
"""
ERROR_NOTICE = r"""
// 워크플로가 중간에 실패하면 사용자는 아무 답도 받지 못한다 ("조사하고 있습니다" 가 그대로 남거나 버튼을 눌러도 무응답).
// 어느 스레드였는지는 여기서 알 수 없으므로 알림 채널에 한 줄 올린다. 오류 글은 줄이고 Slack 서식 문자를 뺀다.
const e = $json;
// 같은 흐름의 같은 단계 실패는 30분에 한 번만 알린다. 결과 전달은 실패하면 agent 가 다시 보내므로 같은 실패가 되풀이된다.
const seen = $getWorkflowStaticData('global');
const key = `${e.flow}|${e.failed_node}`;
const now = Date.now();
for (const k of Object.keys(seen)) if (now - seen[k] > 30 * 60e3) delete seen[k];
if (seen[key]) return [];
seen[key] = now;
const msg = String(e.error ?? '').replace(/[<>`*_~|]/g, ' ').slice(0, 200);
const flow = String(e.flow).replace(/[<>`*_~|]/g, ' ');
// 흐름마다 사람이 겪는 일과 할 일 (기술 정보는 꼬리로)
const KO = [
  [/WF-01/, '봇에게 한 질문이나 누른 버튼', '답이 없으면 같은 질문을 다시 하거나 버튼을 다시 누르세요'],
  [/WF-02/, '장애 알림의 조사나 보고서', '알림 스레드에 조사 결과가 없으면 `@봇 다시 조사해줘` 로 요청하세요'],
  [/WF-03/, '조치 버튼(격리·재시작·되돌리기·늘리기·격리 파드 지우기)', '__KC_VIEW__ 에서 대상의 상태를 보고, 되지 않았으면 버튼을 다시 누르세요'],
  [/WF-04/, '모델 학습 결과나 교체·재학습 버튼', '버튼을 다시 누르거나 MLflow 에서 모델 상태를 확인하세요'],
  [/WF-05/, '공격 의심 파드 격리', '__KC_VIEW__ 에서 그 파드가 격리됐는지 보고, 아니면 직접 격리하세요'],
  [/WF-06/, '정책 제안 카드나 PR 버튼', '버튼을 다시 누르거나 저장소에 PR 이 생겼는지 확인하세요'],
];
const [, what, todo] = KO.find(([re]) => re.test(flow)) ?? [null, '자동화 처리', 'n8n 실행 기록에서 실패 단계를 확인하세요'];
return [{ json: { text: `:red_circle: *자동화 실패* · 끝나지 못함: ${what}\n*할 일:* ${todo}\n_${flow} · \`${String(e.failed_node ?? '?').replace(/[<>`*_~|]/g, ' ')}\` 단계 · ${msg} · 실행 ${e.execution_id ?? '?'} · 같은 실패는 30분에 한 번만 알립니다_` } }];
"""
audit = workflow(W, "WF-99 audit (감사 로그)", [
    node(W, "다른 흐름에서 호출", "n8n-nodes-base.executeWorkflowTrigger", 1.1, (0, 100), {"inputSource": "passthrough"}),
    node(W, "흐름 실패", "n8n-nodes-base.errorTrigger", 1, (0, 300), {}),
    code(W, "오류 정리", (220, 300), ON_ERROR),
    http(W, "감사 로그 보내기", (440, 200), "POST", f"{GATEWAY}/audit",
         "={{ JSON.stringify({ ...$json, at: new Date().toISOString() }) }}", "gateway", timeout_ms=10000),
    code(W, "오류 알림 글", (440, 400), ERROR_NOTICE),
    http(W, "오류 알림", (660, 400), "POST", f"{GATEWAY}/slack/post", "={{ JSON.stringify({ text: $json.text }) }}", "gateway", timeout_ms=10000),
], links(("다른 흐름에서 호출", "감사 로그 보내기"), ("흐름 실패", "오류 정리"), ("오류 정리", "감사 로그 보내기"),
         ("오류 정리", "오류 알림 글"), ("오류 알림 글", "오류 알림")), error_wf=False)


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    for wf, fname in ((intake, "wf-01-intake.json"), (investigate, "wf-02-investigate.json"), (actions, "wf-03-actions.json"),
                      (mlops, "wf-04-mlops.json"), (quarantine, "wf-05-quarantine.json"), (policy, "wf-06-policy.json"),
                      (fix, "wf-07-fix.json"), (audit, "wf-99-audit.json")):
        (OUT / fname).write_text(json.dumps(wf, ensure_ascii=False, indent=2) + "\n")
        print(fname, len(wf["nodes"]), "nodes")
