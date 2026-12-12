"""플랫폼 알림(Alertmanager webhook) → 사람이 읽는 Slack 글.

틀은 하나로 고정하고 칸을 채우는 방법만 셋으로 나눈다 (docs: 알림 메시지 개선, 12-10).
  ① 우리가 쓴 규칙: 어노테이션 title(대상 포함 한 줄)·impact(영향)·action(할 일)·value(단위 붙은 지금 값) 를 그대로 쓴다.
     예전 규칙처럼 title 이 없으면 summary, impact·action 이 없으면 ② 의 묶음 문장.
  ② kube-prometheus-stack 기본 규칙(영어): 알림 이름으로 7묶음(파드·워크로드·노드·볼륨·자원 한도·컨트롤 플레인·모니터링)
     중 하나를 고르고, 라벨로 대상을 만든다. 제목·지금 값(기준)·영향·할 일은 alert_catalog.CATALOG (규칙 이름별).
     표에 없으면 TITLES 의 제목과 묶음 문장.
  ③ 둘 다 아니면 같은 틀에 영어 요약을 그대로 넣고 할 일은 "대응 문서 확인".
글: 머리(심각도 + 무슨 일) → 영향·할 일 → 근거 칸(대상, 지금 값, 시작) → 버튼(대응 문서, Grafana, KubeScope) → 꼬리(알림 이름·원문).
해소되면 새 글 대신 원래 글의 머리를 "해소" 로 고친다 (main.py 가 groupKey → 글 위치를 기억한다).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from .alert_catalog import CATALOG, fill, value_of

KST = timezone(timedelta(hours=9))

SEV = {"critical": (":red_circle:", "장애"), "warning": (":large_orange_circle:", "경고"), "info": (":large_blue_circle:", "알림")}
RESOLVED = (":large_green_circle:", "해소")

# ② 묶음: (이름 패턴, 묶음 이름, 영향, 할 일). 위에서부터 처음 맞는 것.
FAMILIES: list[tuple[re.Pattern[str], str, str, str]] = [
    (re.compile(r"^Kube(Pod|Container)"), "파드",
     "이 파드가 맡은 요청이 실패하거나 느려질 수 있습니다.",
     "KubeScope 에서 파드의 이벤트와 로그(직전 컨테이너 포함)를 확인"),
    (re.compile(r"^Kube(Deployment|StatefulSet|DaemonSet|Job|CronJob|Hpa|Pdb|ReplicaSet)"), "워크로드",
     "원하는 수만큼 파드가 떠 있지 않아 이 워크로드를 쓰는 앱이 연결하지 못하거나 느려질 수 있습니다.",
     "KubeScope 에서 워크로드의 파드 상태와 이벤트(스케줄 실패, 볼륨, 이미지)를 확인"),
    (re.compile(r"^KubePersistentVolume"), "볼륨",
     "가득 차거나 오류가 나면 이 볼륨을 쓰는 파드가 쓰기에 실패합니다.",
     "볼륨을 쓰는 앱의 오래된 데이터를 정리하거나 볼륨 크기 늘리기"),
    (re.compile(r"^(Node|KubeNode|Kubelet)"), "노드",
     "이 노드의 파드가 쫓겨나거나 새 파드가 뜨지 못할 수 있습니다.",
     "노드의 디스크·메모리·kubelet 상태를 확인 (대응 문서 참고)"),
    (re.compile(r"^Kube(CPU|Memory|Quota)"), "자원 한도",
     "요청한 자원이 한도에 가까워 새 파드나 확장이 막힐 수 있습니다.",
     "자원 요청이 큰 워크로드를 줄이거나 한도를 늘리기"),
    (re.compile(r"^(KubeAPI|KubeClient|KubeAggregatedAPI|KubeVersionMismatch|etcd|KubeControllerManager|KubeScheduler)"), "컨트롤 플레인",
     "쿠버네티스 API 호출이 실패하거나 느려 배포·조회가 영향을 받을 수 있습니다.",
     "API 서버 로그와 대응 문서를 확인"),
    (re.compile(r"^(Prometheus|Alertmanager|TargetDown|ConfigReloader|KubeStateMetrics|Watchdog)"), "모니터링",
     "지표 수집이나 알림 전달이 빠져 다른 문제를 못 볼 수 있습니다.",
     "monitoring 네임스페이스의 해당 구성 요소 로그를 확인"),
]

# ② 자주 오는 기본 규칙의 한국어 제목 ("{대상}: 제목" 으로 붙는다)
TITLES: dict[str, str] = {
    "KubePodCrashLooping": "계속 재시작됨",
    "KubePodNotReady": "준비되지 않음",
    "KubeContainerWaiting": "컨테이너가 시작하지 못하고 기다림",
    "KubeDeploymentReplicasMismatch": "원하는 수만큼 뜨지 않음",
    "KubeDeploymentRolloutStuck": "배포가 진행되지 않음",
    "KubeDeploymentGenerationMismatch": "바뀐 설정이 반영되지 않음",
    "KubeStatefulSetReplicasMismatch": "원하는 수만큼 뜨지 않음",
    "KubeStatefulSetGenerationMismatch": "바뀐 설정이 반영되지 않음",
    "KubeStatefulSetUpdateNotRolledOut": "업데이트가 끝나지 않음",
    "KubeDaemonSetRolloutStuck": "일부 노드에 뜨지 않음",
    "KubeDaemonSetNotScheduled": "일부 노드에 배치되지 않음",
    "KubeDaemonSetMisScheduled": "뜨면 안 되는 노드에 떠 있음",
    "KubeJobFailed": "작업이 실패함",
    "KubeJobNotCompleted": "작업이 오래 끝나지 않음",
    "KubeHpaMaxedOut": "자동 확장이 최대치에 닿음",
    "KubeHpaReplicasMismatch": "자동 확장이 원하는 수에 닿지 못함",
    "KubePdbNotEnoughHealthyPods": "정상 파드가 모자람 (중단 허용 기준 미달)",
    "KubePersistentVolumeFillingUp": "볼륨이 곧 가득 참",
    "KubePersistentVolumeInodesFillingUp": "볼륨의 파일 수가 한도에 가까움",
    "KubePersistentVolumeErrors": "볼륨에 오류가 있음",
    "NodeFilesystemSpaceFillingUp": "디스크가 곧 가득 찰 것으로 보임",
    "NodeFilesystemAlmostOutOfSpace": "디스크 여유가 거의 없음",
    "NodeFilesystemFilesFillingUp": "디스크의 파일 수가 한도에 가까움",
    "NodeMemoryHighUtilization": "메모리 사용량이 높음",
    "NodeCPUHighUsage": "CPU 사용량이 높음",
    "NodeClockNotSynchronising": "시계가 맞춰지지 않음",
    "NodeNetworkReceiveErrs": "네트워크 수신 오류가 많음",
    "KubeNodeNotReady": "노드가 준비되지 않음",
    "KubeNodeUnreachable": "노드에 닿지 않음",
    "KubeletTooManyPods": "파드 수가 한도에 가까움",
    "KubeMemoryOvercommit": "노드 한 대가 빠지면 메모리 요청을 감당하지 못함",
    "KubeQuotaAlmostFull": "자원 할당량이 거의 찼음",
    "KubeQuotaExceeded": "자원 할당량을 넘음",
    "KubeAPIErrorBudgetBurn": "API 서버 오류가 많음",
    "KubeClientErrors": "API 서버 호출 오류가 많음",
    "TargetDown": "수집 대상이 응답하지 않음",
    "PrometheusRuleFailures": "알림 규칙 계산이 실패함",
}

# 대상: 라벨 중 처음 있는 것 (종류 이름, 라벨)
TARGET_LABELS = [("Deployment", "deployment"), ("StatefulSet", "statefulset"), ("DaemonSet", "daemonset"), ("Job", "job_name"),
                 ("CronJob", "cronjob"), ("HPA", "horizontalpodautoscaler"), ("PDB", "poddisruptionbudget"),
                 ("볼륨", "persistentvolumeclaim"), ("파드", "pod"), ("노드", "node"), ("서비스", "service")]


def esc(v: Any) -> str:
    """Slack mrkdwn 이 해석하는 글자(<, >, &)와 굵게·기울임 기호를 무력화한다. 라벨·어노테이션은 누구든 쓸 수 있는 글이다."""
    return str(v if v is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("*", "∗").replace("`", "'")


def one_line(v: Any, n: int = 300) -> str:
    s = re.sub(r"\s+", " ", str(v or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def kst(t: str | None, with_date: bool = True) -> str:
    d = parse_time(t)
    if d is None:
        return ""
    k = d.astimezone(KST)
    return f"{k.month}월 {k.day}일 {k:%H:%M}" if with_date else f"{k:%H:%M}"


def parse_time(t: str | None) -> datetime | None:
    if not t or t.startswith("0001-"):
        return None
    try:
        return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", t.replace("Z", "+00:00")))
    except ValueError:
        return None


def duration(start: datetime | None, end: datetime | None) -> str:
    if start is None or end is None:
        return ""
    m = max(0, int((end - start).total_seconds() // 60))
    if m < 60:
        return f"{m}분"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}시간 {m}분" if m else f"{h}시간"
    d, h = divmod(h, 24)
    return f"{d}일 {h}시간" if h else f"{d}일"


def family(name: str) -> tuple[str, str, str] | None:
    for pat, fam, impact, action in FAMILIES:
        if pat.search(name):
            return fam, impact, action
    return None


def target(labels: dict[str, str]) -> str:
    ns = labels.get("namespace")
    if re.match(r"^Node", labels.get("alertname", "")):
        # node-exporter 알림: pod·namespace 는 node-exporter 자신이다. 노드 이름(수집 때 붙인 node), 없으면 주소
        node = labels.get("node") or re.sub(r":\d+$", "", labels.get("instance", ""))
        return f"노드 {node}" if node else ""
    for kind, key in TARGET_LABELS:
        if labels.get(key):
            name = labels[key]
            if key == "pod" and labels.get("container"):
                name += f" ({labels['container']})"
            return f"{kind} {ns}/{name}" if ns and key not in ("node",) else f"{kind} {name}"
    if labels.get("job") and labels.get("alertname") == "TargetDown":
        return f"수집 대상 {labels['job']}"
    if labels.get("instance"):
        return labels["instance"]
    return f"네임스페이스 {ns}" if ns else ""


def value_fields(value: str, limit: int = 4) -> list[tuple[str, str]]:
    """value 어노테이션 → 근거 칸 [(이름, 값)]. 줄바꿈이나 " | " 로 나눈 "이름: 값 (비교)" 여러 개.

    이름이 없는 조각은 "지금 값". n8n 의 알림 글(build_workflows.py FMT.valueFields)과 같은 규칙이다.
    """
    out: list[tuple[str, str]] = []
    for part in re.split(r"\n| \| ", str(value or "")):
        part = one_line(part, 160)
        if not part:
            continue
        m = re.match(r"^([^:：\d][^:：]{0,19})[:：]\s+(.+)$", part)  # "18:17" 같은 시각은 이름으로 보지 않는다
        out.append((m.group(1).strip(), m.group(2).strip()) if m else ("지금 값", part))
    return out[:limit]


def describe(alert: dict[str, Any]) -> dict[str, str]:
    """알림 하나 → 칸 채우기. 우리 규칙의 어노테이션 → 묶음 문장·사전 → 영어 요약 순서."""
    lab, ann = alert.get("labels") or {}, alert.get("annotations") or {}
    name = lab.get("alertname", "알림")
    fam = family(name)
    tgt = target(lab)
    entry = CATALOG.get(name)
    short = fill(entry.title, lab) if entry else TITLES.get(name, "")
    if ann.get("title"):
        title = ann["title"]
    elif entry:
        title = f"{tgt}: {short}" if tgt else short
        now_value = value_of(entry, ann.get("description") or ann.get("summary") or "")
        title += f" · {now_value}" if now_value else ""
    elif name in TITLES:
        title = f"{tgt}: {TITLES[name]}" if tgt else TITLES[name]
    elif re.search(r"[가-힣]", ann.get("summary", "")):
        title = ann["summary"]
    else:
        title = f"{name}" + (f" ({tgt})" if tgt else "")
    known = bool(ann.get("title") or entry or name in TITLES or re.search(r"[가-힣]", ann.get("summary", "")))
    impact = ann.get("impact") or (entry.impact if entry else "") or (fam[1] if fam else "")
    action = ann.get("action") or (entry.action if entry else "") or (fam[2] if fam else "")
    if not action:
        action = "대응 문서 확인"
    original = "" if re.search(r"[가-힣]", ann.get("description", "")) and ann.get("title") else one_line(ann.get("description") or ann.get("summary"), 240)
    return {"name": name, "title": one_line(title, 200), "short": short, "impact": one_line(impact, 200), "action": one_line(action, 200),
            "value": str(ann.get("value") or ""), "target": tgt, "family": fam[0] if fam else "", "known": "1" if known else "",
            "runbook": ann.get("runbook_url", ""), "original": "" if re.search(r"[가-힣]", original) else original,
            "untranslated": "" if known else one_line(ann.get("summary") or ann.get("description"), 200)}


def render(group: dict[str, Any], *, grafana_url: str = "", kubescope_url: str = "",
           now: datetime | None = None) -> dict[str, Any]:
    """Alertmanager 묶음 하나 → {text, blocks}. 해소면 머리만 바꾼 같은 모양 (원래 글을 고칠 때 쓴다)."""
    now = now or datetime.now(timezone.utc)
    alerts = group.get("alerts") or []
    resolved = group.get("status") == "resolved"
    firing = [a for a in alerts if a.get("status") == "firing"] or alerts
    first = firing[0] if firing else {"labels": group.get("commonLabels") or {}, "annotations": group.get("commonAnnotations") or {}}
    d = describe(first)
    lab = first.get("labels") or {}
    icon, word = RESOLVED if resolved else SEV.get(lab.get("severity", ""), SEV["warning"])
    ns = None if re.match(r"^Node", d["name"]) else lab.get("namespace")  # node-exporter 알림의 namespace 는 exporter 자신
    targets = [describe(a)["target"] for a in firing]
    targets = [t for i, t in enumerate(targets) if t and t not in targets[:i]]
    starts = [s for s in (parse_time(a.get("startsAt")) for a in alerts) if s]
    start = min(starts) if starts else None
    ends = [e for e in (parse_time(a.get("endsAt")) for a in alerts) if e]
    end = max(ends) if resolved and ends else now

    title = d["title"]
    if len(targets) > 1:
        title = f"{d['short'] or (d['title'] if d['known'] else d['name'])} · {', '.join(targets[:3])}" + (f" 외 {len(targets) - 3}개" if len(targets) > 3 else "")
    title = esc(one_line(title, 200))
    # 머리 한 줄 전체를 굵게 (title 은 esc 로 * 를 바꿔 두어 굵게가 중간에 끊기지 않는다)
    head = f"{word} · {title}" + (f" ({esc(ns)})" if ns and ns not in title else "")
    window = window_of(alerts)
    if resolved:
        head += f" · {kst(group_end(alerts, now), with_date=False)} 해소" + ("" if window else f" ({duration(start, end)})")
    head = f"{icon} *{head}*"
    blocks: list[dict[str, Any]] = [{"type": "section", "text": {"type": "mrkdwn", "text": head}}]

    if not resolved:
        body = []
        if d["impact"]:
            body.append(f"*영향:* {esc(d['impact'])}")
        body.append(f"*할 일:* {esc(d['action'])}")
        if d["untranslated"]:
            body.append(esc(d["untranslated"]))
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(body)}})
    fields = [(esc(k), esc(v)) for k, v in value_fields(d["value"])]
    if targets:
        fields.append(("대상", esc(", ".join(targets[:3]) + (f" 외 {len(targets) - 3}개" if len(targets) > 3 else ""))))
    if start:
        fields.append(("시작", f"{kst(start.isoformat())} · {duration(start, end)}째" if not resolved and not window else kst(start.isoformat())))
    if fields:
        blocks.append({"type": "section", "fields": [{"type": "mrkdwn", "text": f"*{k}*\n{v}"} for k, v in fields[:10]]})

    buttons = []
    if d["runbook"].startswith("http"):
        buttons.append({"type": "button", "action_id": "alert_runbook", "url": d["runbook"], "text": {"type": "plain_text", "text": "대응 문서"}})
    if kubescope_url:
        buttons.append({"type": "button", "action_id": "alert_kubescope", "url": kubescope_url, "text": {"type": "plain_text", "text": "KubeScope"}})
    if grafana_url:
        buttons.append({"type": "button", "action_id": "alert_grafana", "url": f"{grafana_url.rstrip('/')}/alerting/list?search={quote(d['name'])}",
                        "text": {"type": "plain_text", "text": "Grafana"}})
    if buttons and not resolved:
        blocks.append({"type": "actions", "elements": buttons})
    tail = f"`{esc(d['name'])}`" + (f" · {esc(d['family'])}" if d["family"] else "")
    tail += " · 원문과 확인 명령은 스레드에" if d["known"] and details(group) else ""
    if not d["known"]:
        tail += " · 아직 한국어 설명이 없는 알림입니다"
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": tail[:2900]}]})
    text = f"{word} · {one_line(title, 150)}"
    return {"text": text, "blocks": blocks}


def group_end(alerts: list[dict[str, Any]], now: datetime) -> str:
    ends = [e for e in (parse_time(a.get("endsAt")) for a in alerts) if e]
    return (max(ends) if ends else now).isoformat()


def window_of(alerts: list[dict[str, Any]]) -> str:
    """"지난 N분 동안 몇 건" 을 세는 규칙의 창 (어노테이션 window, 예: 15분). 이런 알림은 한 번 생기면 창만큼 울려 있다가
    풀리므로, 울린 시간을 문제가 이어진 시간으로 쓰지 않는다."""
    for a in alerts:
        w = str((a.get("annotations") or {}).get("window") or "").strip()
        m = re.fullmatch(r"(\d+)\s*(m|h|분|시간)", w)
        if m:
            return f"{m.group(1)}{'분' if m.group(2) in ('m', '분') else '시간'}"
    return ""


def thread_note(group: dict[str, Any], now: datetime | None = None) -> str:
    """원래 글의 스레드에 남기는 한 줄 (해소 시각, 대상 수 변화)."""
    now = now or datetime.now(timezone.utc)
    alerts = group.get("alerts") or []
    if group.get("status") == "resolved":
        if window := window_of(alerts):
            return f":large_green_circle: {kst(group_end(alerts, now))} 해소 · {window} 동안 새로 생기지 않았습니다"
        starts = [s for s in (parse_time(a.get("startsAt")) for a in alerts) if s]
        return f":large_green_circle: {kst(group_end(alerts, now))} 해소 · {duration(min(starts) if starts else None, parse_time(group_end(alerts, now)))} 동안 이어졌습니다"
    firing = [a for a in alerts if a.get("status") == "firing"]
    return f":large_orange_circle: 아직 계속됨 · 대상 {len(firing)}개 · {kst(now.isoformat(), with_date=False)} 기준"


# 설명에 확인 명령이 있는지 (우리 규칙은 이런 설명만 스레드에 둔다)
COMMAND = re.compile(r"\b(kubectl|curl|vault|argocd|promtool)\b|`")


def details(group: dict[str, Any]) -> str:
    """처음 올린 글의 스레드 댓글: 본문에 없는 정보만. 더할 것이 없으면 빈 문자열 (댓글을 달지 않는다).

    - 기본 규칙(영어): 규칙의 설명(확인 명령 등)과 대상별 라벨.
    - 우리 규칙(title 이 있는 것): 영향·할 일이 이미 본문에 있으므로 description 은 확인 명령이 있을 때만.
      대상이 머리에 다 보이지 않을 때(4개 이상)만 대상 목록.
    """
    out: list[str] = []
    seen: set[str] = set()
    alerts = (group.get("alerts") or [])[:10]
    for a in alerts:
        ann, lab = a.get("annotations") or {}, a.get("labels") or {}
        desc = one_line(ann.get("description"), 600)
        if ann.get("title"):
            if len(alerts) > 3 and (t := target(lab)):
                out.append(f"• {esc(t)}")
            if desc and COMMAND.search(desc) and desc not in seen:  # 확인 명령이 있는 설명만 (영향·할 일을 되풀이하는 글은 뺀다)
                seen.add(desc)
                out.insert(0, f"• {esc(desc)}")
            continue
        if desc and desc not in seen:
            seen.add(desc)
            out.append(f"• {esc(desc)}")
        keys = [k for k in ("namespace", "pod", "container", "node", "job", "instance", "service") if lab.get(k)]
        if keys:
            out.append("    " + " · ".join(f"{k}=`{esc(lab[k])}`" for k in keys))
    if not out:
        return ""
    return "*자세히*\n" + "\n".join(out)[:3500]
