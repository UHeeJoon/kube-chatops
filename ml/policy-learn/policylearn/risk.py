"""위험 분류와 정책 틀.

제안은 여기 있는 틀에서만 나온다. 모델(이 코드)이 YAML 을 자유롭게 쓰지 않는다: 틀 이름과 값 목록만 내고,
값은 아래 검사를 통과해야 한다. 같은 검사를 n8n(PR 을 만드는 쪽)이 한 번 더 한다.
"""

from __future__ import annotations

import hashlib
import json
import re

# 실행 파일 이름 → (분류, 가중치). 가중치는 "이 워크로드에서 평소 없던 실행" 일 때의 위험 정도.
_TABLE: dict[str, tuple[float, tuple[str, ...]]] = {
    "privesc": (1.0, ("su", "sudo", "pkexec", "doas", "nsenter", "unshare", "capsh", "setcap", "chroot")),
    "download": (0.9, ("curl", "wget", "nc", "ncat", "netcat", "socat", "ftp", "tftp", "scp", "sftp", "ssh", "telnet", "rsync")),
    "package": (0.9, ("apt", "apt-get", "dpkg", "apk", "pip", "pip3", "npm", "yum", "dnf", "gem")),
    "container": (0.9, ("kubectl", "docker", "crictl", "ctr", "runc")),
    "destructive": (0.9, ("rm", "rmdir", "shred", "dd", "mkfs", "wipefs", "truncate", "unlink")),
    "persistence": (0.8, ("crontab", "at", "systemctl", "service", "useradd", "usermod", "adduser", "passwd", "chpasswd", "ssh-keygen")),
    "recon": (0.8, ("nmap", "masscan", "dig", "nslookup", "tcpdump", "netstat", "ss", "arp", "ifconfig", "ip")),
    "tamper": (0.7, ("chmod", "chown", "chattr", "mount", "umount", "insmod", "modprobe", "rmmod", "ln")),
    "debug": (0.7, ("gdb", "strace", "ltrace", "gcc", "cc", "make", "xxd", "base64")),
    "discovery": (0.4, ("id", "whoami", "uname", "hostname", "ps", "env", "printenv", "find", "which", "ls", "cat", "stat")),
}
CATEGORY: dict[str, tuple[str, float]] = {name: (cat, w) for cat, (w, names) in _TABLE.items() for name in names}
CATEGORY_KO = {"privesc": "권한 상승", "download": "내려받기·원격 접속", "package": "패키지 설치", "container": "컨테이너 도구", "destructive": "지우기",
               "persistence": "지속성", "recon": "정찰", "tamper": "권한·시스템 변조", "debug": "디버그·빌드", "discovery": "둘러보기", "unknown": "분류 없음"}
PROPOSE_WEIGHT = 0.7  # 이 가중치 이상인 분류만 차단을 제안한다. 그 아래(둘러보기, 분류 없음)는 "지켜볼 것" 에만 적는다
# 지우기는 실행 파일(rm)이 아니라 경로로 막는다 (path-delete-deny). rm 자체를 막으면 정상 정리 작업이 죽는다.
BY_PATH = {"rm", "rmdir", "unlink"}

# 절대 막지 않는 실행 파일: 셸(KubeScope 터미널이 쓴다)과 언어 런타임·앱 서버 (막으면 서비스가 죽는다)
FORBIDDEN_EXEC = {"sh", "bash", "dash", "ash", "zsh", "ksh", "busybox", "python", "python3", "java", "node", "php", "ruby", "perl", "go",
                  "uvicorn", "gunicorn", "nginx", "apache2", "httpd", "caddy", "sleep", "env", "timeout", "tini", "dumb-init", "pause"}
FORBIDDEN_PATH = {"/", "/tmp/", "/proc/", "/dev/", "/sys/", "/run/", "/var/", "/var/tmp/", "/home/"}
_EXEC_VALUE = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,31}$")
_PATH_VALUE = re.compile(r"^/[a-z0-9._/-]{1,62}/$")

MAX_VALUES = 8  # 제안 하나의 값 수 (n8n WF-06 의 검사와 같다. 정책 선택자 하나에 들어가는 수)
# 실행 허용 목록 (exec-allow): 값은 [네임스페이스/워크로드, 워크로드 라벨 "키=값", 실행 파일 전체 경로 1~64개]
MAX_ALLOW_PATHS = 64
# 값은 버튼에 다 담지 못해(Slack 2000자, KubeScope 500자) MLflow 등록 모델 태그 values.<제안 id> 에 두고, 승인할 때 n8n 이 읽는다
ALLOW_JSON_MAX = 4500
APP_LABELS = ("app.kubernetes.io/name", "app")
_ALLOW_PATH = re.compile(r"^/[a-zA-Z0-9._/+-]{2,200}$")
_WORKLOAD = re.compile(r"^[a-z0-9-]{1,63}/[a-z0-9.-]{1,253}$")
_LABEL_VALUE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]{0,61}[A-Za-z0-9])?$")

TEMPLATES = {
    "label-enforce": "워크로드의 보호 라벨을 audit → enforce 로 (도구·패키지 실행 차단 시작)",
    "exec-deny": "보호 대상(enforce) 파드에서 이 실행 파일들을 종료",
    "path-delete-deny": "보호 대상(enforce) 파드에서 이 경로 아래 지우기를 거부하고 종료",
    "exec-allow": "한 워크로드에서 평소 실행 목록 밖의 실행을 기록 (막지 않음)",
}


def classify(binary_name: str) -> tuple[str, float]:
    """(분류, 가중치). python3.12 같은 버전 꼬리는 떼고 본다."""
    name = binary_name.lower()
    if name in CATEGORY:
        return CATEGORY[name]
    stem = re.sub(r"[\d.]+$", "", name)
    return CATEGORY.get(stem, ("unknown", 0.2))


def exec_value_ok(name: str) -> bool:
    stem = re.sub(r"[\d.]+$", "", name)
    return bool(_EXEC_VALUE.fullmatch(name)) and name not in FORBIDDEN_EXEC and stem not in FORBIDDEN_EXEC


def path_value_ok(path: str) -> bool:
    return bool(_PATH_VALUE.fullmatch(path)) and path not in FORBIDDEN_PATH and ".." not in path and "//" not in path


def allow_path_ok(path: str) -> bool:
    return bool(_ALLOW_PATH.fullmatch(path)) and ".." not in path and "//" not in path and not path.endswith("/")


def selector_ok(sel: str) -> bool:
    key, eq, value = sel.partition("=")
    return bool(eq) and key in APP_LABELS and bool(_LABEL_VALUE.fullmatch(value))


def validate_allow(values: list[str]) -> str | None:
    """exec-allow 값: [네임스페이스/워크로드, 워크로드 라벨, 경로…]. 경로는 겹치지 않고 정렬돼 있어야 한다 (같은 목록이면 같은 제안 id)."""
    if len(values) < 3 or len(values) > MAX_ALLOW_PATHS + 2 or not all(isinstance(v, str) for v in values):
        return f"값은 워크로드, 라벨, 경로 1~{MAX_ALLOW_PATHS}개여야 한다"
    workload, sel, paths = values[0], values[1], values[2:]
    bad = ([workload] if not _WORKLOAD.fullmatch(workload) else []) + ([sel] if not selector_ok(sel) else []) + [p for p in paths if not allow_path_ok(p)]
    if bad:
        return f"받을 수 없는 값: {', '.join(bad[:5])}"
    if paths != sorted(set(paths)):
        return "경로는 겹치지 않고 정렬돼 있어야 한다"
    if len(json.dumps(values, separators=(",", ":"))) > ALLOW_JSON_MAX:
        return f"값이 너무 길다 (MLflow 태그 하나에 담는 {ALLOW_JSON_MAX}자 넘음)"
    return None


def validate(template: str, values: list[str]) -> str | None:
    """틀과 값이 받아들일 수 있는 모양이 아니면 그 이유."""
    if template not in TEMPLATES:
        return f"모르는 틀: {template}"
    if template == "exec-allow":
        return validate_allow(values)
    if not values or len(values) > MAX_VALUES or len(set(values)) != len(values):
        return f"값은 1~{MAX_VALUES}개, 겹치지 않아야 한다"
    if template == "exec-deny":
        bad = [v for v in values if not exec_value_ok(v)]
    elif template == "path-delete-deny":
        bad = [v for v in values if not path_value_ok(v)]
    else:  # label-enforce: 값은 네임스페이스/워크로드 하나
        bad = [v for v in values if not re.fullmatch(r"[a-z0-9-]{1,63}/[a-z0-9.-]{1,253}", v)] or (values[1:] and values)
    return f"받을 수 없는 값: {', '.join(map(str, bad))}" if bad else None


def proposal_id(template: str, values: list[str]) -> str:
    """같은 제안은 언제 만들어도 같은 id (중복 제안·중복 PR 을 막는 열쇠)."""
    return hashlib.sha1(f"{template}|{'|'.join(sorted(values))}".encode()).hexdigest()[:12]
