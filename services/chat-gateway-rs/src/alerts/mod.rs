//! 플랫폼 알림(Alertmanager webhook) → 사람이 읽는 Slack 글.
//!
//! 틀은 하나로 고정하고 칸을 채우는 방법만 셋으로 나눈다.
//!   ① 우리가 쓴 규칙: 어노테이션 title(대상 포함 한 줄)·impact(영향)·action(할 일)·value(단위 붙은 지금 값) 를 그대로 쓴다.
//!      title 이 없으면 summary, impact·action 이 없으면 ② 의 묶음 문장.
//!   ② kube-prometheus-stack 기본 규칙(영어): 알림 이름으로 7묶음 중 하나를 고르고, 라벨로 대상을 만든다.
//!      제목·지금 값(기준)·영향·할 일은 catalog.json (규칙 이름별). 표에 없으면 TITLES 의 제목과 묶음 문장.
//!   ③ 둘 다 아니면 같은 틀에 영어 요약을 그대로 넣고 할 일은 "대응 문서 확인".
//! 글: 머리(심각도 + 무슨 일) → 영향·할 일 → 근거 칸(대상, 지금 값, 시작) → 버튼(대응 문서, Grafana, KubeScope) → 꼬리(알림 이름·원문).
//! 해소되면 새 글 대신 원래 글의 머리를 "해소" 로 고친다 (http.rs 가 묶음 → 글 위치를 기억한다).

pub mod catalog;

use std::sync::LazyLock;

use chrono::{DateTime, Datelike, FixedOffset, Timelike, Utc};
use regex::Regex;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};

use crate::py;

const RESOLVED: (&str, &str) = (":large_green_circle:", "해소");

fn sev(severity: &str) -> (&'static str, &'static str) {
    match severity {
        "critical" => (":red_circle:", "장애"),
        "info" => (":large_blue_circle:", "알림"),
        _ => (":large_orange_circle:", "경고"),
    }
}

struct Family {
    pattern: &'static str,
    name: &'static str,
    impact: &'static str,
    action: &'static str,
}

/// ② 묶음. 위에서부터 처음 맞는 것.
const FAMILIES: &[Family] = &[
    Family {
        pattern: r"^Kube(Pod|Container)",
        name: "파드",
        impact: "이 파드가 맡은 요청이 실패하거나 느려질 수 있습니다.",
        action: "KubeScope 에서 파드의 이벤트와 로그(직전 컨테이너 포함)를 확인",
    },
    Family {
        pattern: r"^Kube(Deployment|StatefulSet|DaemonSet|Job|CronJob|Hpa|Pdb|ReplicaSet)",
        name: "워크로드",
        impact: "원하는 수만큼 파드가 떠 있지 않아 이 워크로드를 쓰는 앱이 연결하지 못하거나 느려질 수 있습니다.",
        action: "KubeScope 에서 워크로드의 파드 상태와 이벤트(스케줄 실패, 볼륨, 이미지)를 확인",
    },
    Family {
        pattern: r"^KubePersistentVolume",
        name: "볼륨",
        impact: "가득 차거나 오류가 나면 이 볼륨을 쓰는 파드가 쓰기에 실패합니다.",
        action: "볼륨을 쓰는 앱의 오래된 데이터를 정리하거나 볼륨 크기 늘리기",
    },
    Family {
        pattern: r"^(Node|KubeNode|Kubelet)",
        name: "노드",
        impact: "이 노드의 파드가 쫓겨나거나 새 파드가 뜨지 못할 수 있습니다.",
        action: "노드의 디스크·메모리·kubelet 상태를 확인 (대응 문서 참고)",
    },
    Family {
        pattern: r"^Kube(CPU|Memory|Quota)",
        name: "자원 한도",
        impact: "요청한 자원이 한도에 가까워 새 파드나 확장이 막힐 수 있습니다.",
        action: "자원 요청이 큰 워크로드를 줄이거나 한도를 늘리기",
    },
    Family {
        pattern: r"^(KubeAPI|KubeClient|KubeAggregatedAPI|KubeVersionMismatch|etcd|KubeControllerManager|KubeScheduler)",
        name: "컨트롤 플레인",
        impact: "쿠버네티스 API 호출이 실패하거나 느려 배포·조회가 영향을 받을 수 있습니다.",
        action: "API 서버 로그와 대응 문서를 확인",
    },
    Family {
        pattern: r"^(Prometheus|Alertmanager|TargetDown|ConfigReloader|KubeStateMetrics|Watchdog)",
        name: "모니터링",
        impact: "지표 수집이나 알림 전달이 빠져 다른 문제를 못 볼 수 있습니다.",
        action: "monitoring 네임스페이스의 해당 구성 요소 로그를 확인",
    },
];

static FAMILY_RES: LazyLock<Vec<(Regex, &'static Family)>> =
    LazyLock::new(|| FAMILIES.iter().filter_map(|f| Regex::new(f.pattern).ok().map(|re| (re, f))).collect());

/// ② 자주 오는 기본 규칙의 한국어 제목 ("{대상}: 제목" 으로 붙는다).
fn titles(name: &str) -> Option<&'static str> {
    Some(match name {
        "KubePodCrashLooping" => "계속 재시작됨",
        "KubePodNotReady" => "준비되지 않음",
        "KubeContainerWaiting" => "컨테이너가 시작하지 못하고 기다림",
        "KubeDeploymentReplicasMismatch" => "원하는 수만큼 뜨지 않음",
        "KubeDeploymentRolloutStuck" => "배포가 진행되지 않음",
        "KubeDeploymentGenerationMismatch" => "바뀐 설정이 반영되지 않음",
        "KubeStatefulSetReplicasMismatch" => "원하는 수만큼 뜨지 않음",
        "KubeStatefulSetGenerationMismatch" => "바뀐 설정이 반영되지 않음",
        "KubeStatefulSetUpdateNotRolledOut" => "업데이트가 끝나지 않음",
        "KubeDaemonSetRolloutStuck" => "일부 노드에 뜨지 않음",
        "KubeDaemonSetNotScheduled" => "일부 노드에 배치되지 않음",
        "KubeDaemonSetMisScheduled" => "뜨면 안 되는 노드에 떠 있음",
        "KubeJobFailed" => "작업이 실패함",
        "KubeJobNotCompleted" => "작업이 오래 끝나지 않음",
        "KubeHpaMaxedOut" => "자동 확장이 최대치에 닿음",
        "KubeHpaReplicasMismatch" => "자동 확장이 원하는 수에 닿지 못함",
        "KubePdbNotEnoughHealthyPods" => "정상 파드가 모자람 (중단 허용 기준 미달)",
        "KubePersistentVolumeFillingUp" => "볼륨이 곧 가득 참",
        "KubePersistentVolumeInodesFillingUp" => "볼륨의 파일 수가 한도에 가까움",
        "KubePersistentVolumeErrors" => "볼륨에 오류가 있음",
        "NodeFilesystemSpaceFillingUp" => "디스크가 곧 가득 찰 것으로 보임",
        "NodeFilesystemAlmostOutOfSpace" => "디스크 여유가 거의 없음",
        "NodeFilesystemFilesFillingUp" => "디스크의 파일 수가 한도에 가까움",
        "NodeMemoryHighUtilization" => "메모리 사용량이 높음",
        "NodeCPUHighUsage" => "CPU 사용량이 높음",
        "NodeClockNotSynchronising" => "시계가 맞춰지지 않음",
        "NodeNetworkReceiveErrs" => "네트워크 수신 오류가 많음",
        "KubeNodeNotReady" => "노드가 준비되지 않음",
        "KubeNodeUnreachable" => "노드에 닿지 않음",
        "KubeletTooManyPods" => "파드 수가 한도에 가까움",
        "KubeMemoryOvercommit" => "노드 한 대가 빠지면 메모리 요청을 감당하지 못함",
        "KubeQuotaAlmostFull" => "자원 할당량이 거의 찼음",
        "KubeQuotaExceeded" => "자원 할당량을 넘음",
        "KubeAPIErrorBudgetBurn" => "API 서버 오류가 많음",
        "KubeClientErrors" => "API 서버 호출 오류가 많음",
        "TargetDown" => "수집 대상이 응답하지 않음",
        "PrometheusRuleFailures" => "알림 규칙 계산이 실패함",
        _ => return None,
    })
}

/// 대상: 라벨 중 처음 있는 것 (종류 이름, 라벨).
const TARGET_LABELS: &[(&str, &str)] = &[
    ("Deployment", "deployment"),
    ("StatefulSet", "statefulset"),
    ("DaemonSet", "daemonset"),
    ("Job", "job_name"),
    ("CronJob", "cronjob"),
    ("HPA", "horizontalpodautoscaler"),
    ("PDB", "poddisruptionbudget"),
    ("볼륨", "persistentvolumeclaim"),
    ("파드", "pod"),
    ("노드", "node"),
    ("서비스", "service"),
];

static EMPTY: LazyLock<Map<String, Value>> = LazyLock::new(Map::new);

fn obj<'a>(v: &'a Value, key: &str) -> &'a Map<String, Value> {
    v.get(key).and_then(Value::as_object).unwrap_or(&EMPTY)
}

fn s<'a>(m: &'a Map<String, Value>, key: &str) -> &'a str {
    m.get(key).and_then(Value::as_str).unwrap_or("")
}

fn has_hangul(s: &str) -> bool {
    s.chars().any(|c| ('가'..='힣').contains(&c))
}

/// Slack mrkdwn 이 해석하는 글자(<, >, &)와 굵게·기울임 기호를 무력화한다. 라벨·어노테이션은 누구든 쓸 수 있는 글이다.
pub fn esc(v: &str) -> String {
    v.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;").replace('*', "∗").replace('`', "'")
}

pub fn one_line(v: &str, n: usize) -> String {
    let s = py::collapse_spaces(v);
    let s = py::strip(&s);
    if py::char_len(s) <= n { s.to_string() } else { format!("{}…", py::take(s, n.saturating_sub(1))) }
}

static FRACTION: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(r"(\.\d{6})\d+").ok());

pub fn parse_time(t: &str) -> Option<DateTime<FixedOffset>> {
    if t.is_empty() || t.starts_with("0001-") {
        return None;
    }
    let t = t.replace('Z', "+00:00");
    let t = match FRACTION.as_ref() {
        Some(re) => re.replace(&t, "$1").into_owned(),
        None => t,
    };
    let d = DateTime::parse_from_rfc3339(&t).ok()?;
    // Python 은 마이크로초까지만 본다
    d.with_nanosecond(d.nanosecond() / 1000 * 1000)
}

fn kst_of(d: &DateTime<FixedOffset>, with_date: bool) -> String {
    let k = d.with_timezone(&FixedOffset::east_opt(9 * 3600).unwrap_or(*d.offset()));
    if with_date {
        format!("{}월 {}일 {:02}:{:02}", k.month(), k.day(), k.hour(), k.minute())
    } else {
        format!("{:02}:{:02}", k.hour(), k.minute())
    }
}

pub fn kst(t: Option<&str>, with_date: bool) -> String {
    t.and_then(parse_time).map(|d| kst_of(&d, with_date)).unwrap_or_default()
}

fn duration(start: Option<DateTime<FixedOffset>>, end: Option<DateTime<FixedOffset>>) -> String {
    let (Some(start), Some(end)) = (start, end) else { return String::new() };
    let d = end.signed_duration_since(start);
    let micros = d.num_microseconds().unwrap_or_else(|| d.num_seconds().saturating_mul(1_000_000));
    let m = micros.div_euclid(60_000_000).max(0);
    if m < 60 {
        return format!("{m}분");
    }
    let (h, m) = (m / 60, m % 60);
    if h < 24 {
        return if m > 0 { format!("{h}시간 {m}분") } else { format!("{h}시간") };
    }
    let (d, h) = (h / 24, h % 24);
    if h > 0 { format!("{d}일 {h}시간") } else { format!("{d}일") }
}

fn family(name: &str) -> Option<&'static Family> {
    FAMILY_RES.iter().find(|(re, _)| re.is_match(name)).map(|(_, f)| *f)
}

static PORT: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(r":\d+$").ok());

pub fn target(labels: &Map<String, Value>) -> String {
    let ns = s(labels, "namespace");
    if s(labels, "alertname").starts_with("Node") {
        // node-exporter 알림: pod·namespace 는 node-exporter 자신이다. 노드 이름(수집 때 붙인 node), 없으면 주소
        let node = match s(labels, "node") {
            "" => PORT.as_ref().map(|re| re.replace(s(labels, "instance"), "").into_owned()).unwrap_or_default(),
            n => n.to_string(),
        };
        return if node.is_empty() { String::new() } else { format!("노드 {node}") };
    }
    for (kind, key) in TARGET_LABELS {
        let v = s(labels, key);
        if v.is_empty() {
            continue;
        }
        let mut name = v.to_string();
        let container = s(labels, "container");
        if *key == "pod" && !container.is_empty() {
            name.push_str(&format!(" ({container})"));
        }
        return if !ns.is_empty() && *key != "node" { format!("{kind} {ns}/{name}") } else { format!("{kind} {name}") };
    }
    let job = s(labels, "job");
    if !job.is_empty() && s(labels, "alertname") == "TargetDown" {
        return format!("수집 대상 {job}");
    }
    let instance = s(labels, "instance");
    if !instance.is_empty() {
        return instance.to_string();
    }
    if ns.is_empty() { String::new() } else { format!("네임스페이스 {ns}") }
}

static VALUE_SPLIT: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(r"\n| \| ").ok());
static VALUE_FIELD: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(r"^([^:：\d][^:：]{0,19})[:：]\s+(.+)$").ok());

/// value 어노테이션 → 근거 칸 [(이름, 값)]. 줄바꿈이나 " | " 로 나눈 "이름: 값 (비교)" 여러 개.
/// 이름이 없는 조각은 "지금 값". n8n 의 알림 글(build_workflows.py FMT.valueFields)과 같은 규칙이다.
pub fn value_fields(value: &str) -> Vec<(String, String)> {
    let Some(split) = VALUE_SPLIT.as_ref() else { return vec![] };
    let mut out = Vec::new();
    for part in split.split(value) {
        let part = one_line(part, 160);
        if part.is_empty() {
            continue;
        }
        // "18:17" 같은 시각은 이름으로 보지 않는다
        match VALUE_FIELD.as_ref().and_then(|re| re.captures(&part)) {
            Some(c) => out.push((
                py::strip(c.get(1).map_or("", |m| m.as_str())).to_string(),
                py::strip(c.get(2).map_or("", |m| m.as_str())).to_string(),
            )),
            None => out.push(("지금 값".to_string(), part)),
        }
    }
    out.truncate(4);
    out
}

pub struct Described {
    pub name: String,
    pub title: String,
    pub short: String,
    pub impact: String,
    pub action: String,
    pub value: String,
    pub target: String,
    pub family: String,
    pub known: bool,
    pub runbook: String,
    pub original: String,
    pub untranslated: String,
}

impl Described {
    pub fn to_value(&self) -> Value {
        json!({"name": self.name, "title": self.title, "short": self.short, "impact": self.impact, "action": self.action,
               "value": self.value, "target": self.target, "family": self.family, "known": if self.known { "1" } else { "" },
               "runbook": self.runbook, "original": self.original, "untranslated": self.untranslated})
    }
}

/// 알림 하나 → 칸 채우기. 우리 규칙의 어노테이션 → 묶음 문장·사전 → 영어 요약 순서.
pub fn describe(alert: &Value) -> Described {
    let lab = obj(alert, "labels");
    let ann = obj(alert, "annotations");
    let name = lab.get("alertname").and_then(Value::as_str).unwrap_or("알림").to_string();
    let fam = family(&name);
    let tgt = target(lab);
    let entry = catalog::get(&name);
    let short = match entry {
        Some(e) => catalog::fill(&e.title, lab),
        None => titles(&name).unwrap_or("").to_string(),
    };
    let ann_text = |k: &str| py::text_or_empty(ann.get(k));
    let summary = s(ann, "summary");
    let title = if py::truthy(ann.get("title")) {
        ann_text("title")
    } else if let Some(e) = entry {
        let mut t = if tgt.is_empty() { short.clone() } else { format!("{tgt}: {short}") };
        let desc = match ann_text("description") {
            d if !d.is_empty() => d,
            _ => ann_text("summary"),
        };
        let now_value = catalog::value_of(e, &desc);
        if !now_value.is_empty() {
            t.push_str(&format!(" · {now_value}"));
        }
        t
    } else if let Some(t) = titles(&name) {
        if tgt.is_empty() { t.to_string() } else { format!("{tgt}: {t}") }
    } else if has_hangul(summary) {
        summary.to_string()
    } else if tgt.is_empty() {
        name.clone()
    } else {
        format!("{name} ({tgt})")
    };
    let known = py::truthy(ann.get("title")) || entry.is_some() || titles(&name).is_some() || has_hangul(summary);
    let pick = |ann_key: &str, from_entry: Option<&str>, from_fam: Option<&str>| {
        let a = ann_text(ann_key);
        if !a.is_empty() {
            return a;
        }
        match from_entry {
            Some(e) if !e.is_empty() => e.to_string(),
            _ => from_fam.unwrap_or("").to_string(),
        }
    };
    let impact = pick("impact", entry.map(|e| e.impact.as_str()), fam.map(|f| f.impact));
    let mut action = pick("action", entry.map(|e| e.action.as_str()), fam.map(|f| f.action));
    if action.is_empty() {
        action = "대응 문서 확인".into();
    }
    let desc_or_summary = match ann_text("description") {
        d if !d.is_empty() => d,
        _ => ann_text("summary"),
    };
    let original =
        if has_hangul(s(ann, "description")) && py::truthy(ann.get("title")) { String::new() } else { one_line(&desc_or_summary, 240) };
    let summary_or_desc = match ann_text("summary") {
        d if !d.is_empty() => d,
        _ => ann_text("description"),
    };
    Described {
        title: one_line(&title, 200),
        short,
        impact: one_line(&impact, 200),
        action: one_line(&action, 200),
        value: ann_text("value"),
        target: tgt,
        family: fam.map(|f| f.name.to_string()).unwrap_or_default(),
        known,
        runbook: s(ann, "runbook_url").to_string(),
        original: if has_hangul(&original) { String::new() } else { original },
        untranslated: if known { String::new() } else { one_line(&summary_or_desc, 200) },
        name,
    }
}

fn alerts_of(group: &Value) -> Vec<&Value> {
    group.get("alerts").and_then(Value::as_array).map(|a| a.iter().collect()).unwrap_or_default()
}

fn status_of(a: &Value) -> &str {
    a.get("status").and_then(Value::as_str).unwrap_or("")
}

fn times(alerts: &[&Value], key: &str) -> Vec<DateTime<FixedOffset>> {
    alerts.iter().filter_map(|a| a.get(key).and_then(Value::as_str).and_then(parse_time)).collect()
}

fn utc(now: DateTime<Utc>) -> DateTime<FixedOffset> {
    now.fixed_offset()
}

/// Alertmanager 묶음 하나 → {text, blocks}. 해소면 머리만 바꾼 같은 모양 (원래 글을 고칠 때 쓴다).
pub fn render(group: &Value, grafana_url: &str, kubescope_url: &str, now: DateTime<Utc>) -> Value {
    let now = utc(now);
    let alerts = alerts_of(group);
    let resolved = group.get("status").and_then(Value::as_str) == Some("resolved");
    let mut firing: Vec<&Value> = alerts.iter().copied().filter(|a| status_of(a) == "firing").collect();
    if firing.is_empty() {
        firing.clone_from(&alerts);
    }
    let common = json!({"labels": group.get("commonLabels").filter(|v| py::is_true(v)).cloned().unwrap_or(json!({})),
                        "annotations": group.get("commonAnnotations").filter(|v| py::is_true(v)).cloned().unwrap_or(json!({}))});
    let first = firing.first().copied().unwrap_or(&common);
    let d = describe(first);
    let lab = obj(first, "labels");
    let (icon, word) = if resolved { RESOLVED } else { sev(s(lab, "severity")) };
    // node-exporter 알림의 namespace 는 exporter 자신
    let ns = if d.name.starts_with("Node") { "" } else { s(lab, "namespace") };
    let mut targets: Vec<String> = Vec::new();
    for a in &firing {
        let t = describe(a).target;
        if !t.is_empty() && !targets.contains(&t) {
            targets.push(t);
        }
    }
    let start = times(&alerts, "startsAt").into_iter().min();
    let ends = times(&alerts, "endsAt");
    let end = if resolved { ends.iter().max().copied().unwrap_or(now) } else { now };
    let more = |targets: &[String]| {
        let shown = targets.iter().take(3).cloned().collect::<Vec<_>>().join(", ");
        if targets.len() > 3 { format!("{shown} 외 {}개", targets.len() - 3) } else { shown }
    };

    let mut title = d.title.clone();
    if targets.len() > 1 {
        let lead = if !d.short.is_empty() {
            d.short.clone()
        } else if d.known {
            d.title.clone()
        } else {
            d.name.clone()
        };
        title = format!("{lead} · {}", more(&targets));
    }
    let title = esc(&one_line(&title, 200));
    // 머리 한 줄 전체를 굵게 (title 은 esc 로 * 를 바꿔 두어 굵게가 중간에 끊기지 않는다)
    let mut head = format!("{word} · {title}");
    if !ns.is_empty() && !title.contains(ns) {
        head.push_str(&format!(" ({})", esc(ns)));
    }
    let window = window_of(&alerts);
    if resolved {
        head.push_str(&format!(" · {} 해소", kst_of(&group_end(&alerts, now), false)));
        if window.is_empty() {
            head.push_str(&format!(" ({})", duration(start, Some(end))));
        }
    }
    let head = format!("{icon} *{head}*");
    let mut blocks = vec![json!({"type": "section", "text": {"type": "mrkdwn", "text": head}})];

    if !resolved {
        let mut body = Vec::new();
        if !d.impact.is_empty() {
            body.push(format!("*영향:* {}", esc(&d.impact)));
        }
        body.push(format!("*할 일:* {}", esc(&d.action)));
        if !d.untranslated.is_empty() {
            body.push(esc(&d.untranslated));
        }
        blocks.push(json!({"type": "section", "text": {"type": "mrkdwn", "text": body.join("\n")}}));
    }
    let mut fields: Vec<(String, String)> = value_fields(&d.value).into_iter().map(|(k, v)| (esc(&k), esc(&v))).collect();
    if !targets.is_empty() {
        fields.push(("대상".into(), esc(&more(&targets))));
    }
    if let Some(st) = start {
        let when = if !resolved && window.is_empty() {
            format!("{} · {}째", kst_of(&st, true), duration(Some(st), Some(end)))
        } else {
            kst_of(&st, true)
        };
        fields.push(("시작".into(), when));
    }
    if !fields.is_empty() {
        let fs: Vec<Value> = fields.iter().take(10).map(|(k, v)| json!({"type": "mrkdwn", "text": format!("*{k}*\n{v}")})).collect();
        blocks.push(json!({"type": "section", "fields": fs}));
    }

    let mut buttons = Vec::new();
    if d.runbook.starts_with("http") {
        buttons.push(
            json!({"type": "button", "action_id": "alert_runbook", "url": d.runbook, "text": {"type": "plain_text", "text": "대응 문서"}}),
        );
    }
    if !kubescope_url.is_empty() {
        buttons.push(json!({"type": "button", "action_id": "alert_kubescope", "url": kubescope_url, "text": {"type": "plain_text", "text": "KubeScope"}}));
    }
    if !grafana_url.is_empty() {
        let url = format!("{}/alerting/list?search={}", grafana_url.trim_end_matches('/'), py::quote(&d.name));
        buttons
            .push(json!({"type": "button", "action_id": "alert_grafana", "url": url, "text": {"type": "plain_text", "text": "Grafana"}}));
    }
    if !buttons.is_empty() && !resolved {
        blocks.push(json!({"type": "actions", "elements": buttons}));
    }
    let mut tail = format!("`{}`", esc(&d.name));
    if !d.family.is_empty() {
        tail.push_str(&format!(" · {}", esc(&d.family)));
    }
    if d.known && !details(group).is_empty() {
        tail.push_str(" · 원문과 확인 명령은 스레드에");
    }
    if !d.known {
        tail.push_str(" · 아직 한국어 설명이 없는 알림입니다");
    }
    blocks.push(json!({"type": "context", "elements": [{"type": "mrkdwn", "text": py::take(&tail, 2900)}]}));
    json!({"text": format!("{word} · {}", one_line(&title, 150)), "blocks": blocks})
}

fn group_end(alerts: &[&Value], now: DateTime<FixedOffset>) -> DateTime<FixedOffset> {
    times(alerts, "endsAt").into_iter().max().unwrap_or(now)
}

static WINDOW: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(r"^(\d+)\s*(m|h|분|시간)$").ok());

/// "지난 N분 동안 몇 건" 을 세는 규칙의 창 (어노테이션 window, 예: 15분). 이런 알림은 한 번 생기면 창만큼 울려 있다가
/// 풀리므로, 울린 시간을 문제가 이어진 시간으로 쓰지 않는다.
fn window_of(alerts: &[&Value]) -> String {
    for a in alerts {
        let w = py::text_or_empty(obj(a, "annotations").get("window"));
        if let Some(c) = WINDOW.as_ref().and_then(|re| re.captures(py::strip(&w))) {
            let n = c.get(1).map_or("", |m| m.as_str());
            let unit = if matches!(c.get(2).map(|m| m.as_str()), Some("m" | "분")) { "분" } else { "시간" };
            return format!("{n}{unit}");
        }
    }
    String::new()
}

/// 원래 글의 스레드에 남기는 한 줄 (해소 시각, 대상 수 변화).
pub fn thread_note(group: &Value, now: DateTime<Utc>) -> String {
    let now = utc(now);
    let alerts = alerts_of(group);
    if group.get("status").and_then(Value::as_str) == Some("resolved") {
        let end = group_end(&alerts, now);
        let window = window_of(&alerts);
        if !window.is_empty() {
            return format!(":large_green_circle: {} 해소 · {window} 동안 새로 생기지 않았습니다", kst_of(&end, true));
        }
        let start = times(&alerts, "startsAt").into_iter().min();
        return format!(":large_green_circle: {} 해소 · {} 동안 이어졌습니다", kst_of(&end, true), duration(start, Some(end)));
    }
    let firing = alerts.iter().filter(|a| status_of(a) == "firing").count();
    format!(":large_orange_circle: 아직 계속됨 · 대상 {firing}개 · {} 기준", kst_of(&now, false))
}

/// 설명에 확인 명령이 있는지 (우리 규칙은 이런 설명만 스레드에 둔다).
static COMMAND: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(r"\b(kubectl|curl|vault|argocd|promtool)\b|`").ok());

/// 처음 올린 글의 스레드 댓글: 본문에 없는 정보만. 더할 것이 없으면 빈 글 (댓글을 달지 않는다).
/// - 기본 규칙(영어): 규칙의 설명(확인 명령 등)과 대상별 라벨.
/// - 우리 규칙(title 이 있는 것): 영향·할 일이 이미 본문에 있으므로 description 은 확인 명령이 있을 때만.
///   대상이 머리에 다 보이지 않을 때(4개 이상)만 대상 목록.
pub fn details(group: &Value) -> String {
    let mut out: Vec<String> = Vec::new();
    let mut seen: Vec<String> = Vec::new();
    let alerts: Vec<&Value> = alerts_of(group).into_iter().take(10).collect();
    for a in &alerts {
        let ann = obj(a, "annotations");
        let lab = obj(a, "labels");
        let desc = one_line(&py::text_or_empty(ann.get("description")), 600);
        if py::truthy(ann.get("title")) {
            let t = target(lab);
            if alerts.len() > 3 && !t.is_empty() {
                out.push(format!("• {}", esc(&t)));
            }
            // 확인 명령이 있는 설명만 (영향·할 일을 되풀이하는 글은 뺀다)
            if !desc.is_empty() && COMMAND.as_ref().is_some_and(|re| re.is_match(&desc)) && !seen.contains(&desc) {
                out.insert(0, format!("• {}", esc(&desc)));
                seen.push(desc);
            }
            continue;
        }
        if !desc.is_empty() && !seen.contains(&desc) {
            out.push(format!("• {}", esc(&desc)));
            seen.push(desc);
        }
        let keys: Vec<&str> = ["namespace", "pod", "container", "node", "job", "instance", "service"]
            .into_iter()
            .filter(|k| py::truthy(lab.get(*k)))
            .collect();
        if !keys.is_empty() {
            let parts: Vec<String> = keys.iter().map(|k| format!("{k}=`{}`", esc(&py::text_or_empty(lab.get(*k))))).collect();
            out.push(format!("    {}", parts.join(" · ")));
        }
    }
    if out.is_empty() {
        return String::new();
    }
    format!("*자세히*\n{}", py::take(&out.join("\n"), 3500))
}

/// 묶음 이름 → 글 위치를 찾는 열쇠. groupKey 가 없으면 groupLabels (Python 의 json.dumps(sort_keys=True) 와 같은 글).
pub fn group_id(group: &Value) -> String {
    let src = if py::truthy(group.get("groupKey")) {
        group.get("groupKey").map(py::pystr).unwrap_or_default()
    } else {
        let labels = group.get("groupLabels").filter(|v| py::is_true(v)).cloned().unwrap_or(json!({}));
        py::dumps(&labels, true, true)
    };
    let hash = Sha256::digest(src.as_bytes());
    hash.iter().take(12).map(|b| format!("{b:02x}")).collect()
}
