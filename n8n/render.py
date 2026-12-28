"""워크플로 JSON 의 자리표시자를 설치 값으로 채운다. 차트를 쓰지 않는 배포에서 쓴다 (차트는 같은 일을 템플릿에서 한다).

사용: python3 n8n/render.py site.json 나갈폴더

site.json 의 키는 아래 KEYS 다. 빠진 값은 빈 문자열이고, 모르는 키는 거절한다.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

KEYS = {
    "agent_url": "__KC_AGENT_URL__",
    "gateway_url": "__KC_GATEWAY_URL__",
    "kubescope_ui": "__KC_KUBESCOPE_UI__",
    "mlflow_url": "__KC_MLFLOW_URL__",
    "mlflow_ui": "__KC_MLFLOW_UI__",
    "model_predict_url": "__KC_MODEL_PREDICT_URL__",
    "mlops": "__KC_MLOPS__",
    "roles": "__KC_ROLES__",
    "view": "__KC_VIEW__",
}
UNSAFE = re.compile(r"[\"'`\\$\x00-\x1f]")


def render(text: str, site: dict[str, str]) -> str:
    unknown = set(site) - set(KEYS)
    if unknown:
        raise ValueError(f"모르는 값: {', '.join(sorted(unknown))}")
    for key, token in KEYS.items():
        value = str(site.get(key, "")) or ("클러스터" if key == "view" else "")
        if UNSAFE.search(value):
            raise ValueError(f"{key} 에 쓸 수 없는 글자가 있습니다")
        text = text.replace(token, value)
    left = re.findall(r"__KC_[A-Z_]+__", text)
    if left:
        raise ValueError(f"채우지 못한 자리: {', '.join(sorted(set(left)))}")
    json.loads(text)
    return text


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    values, out = json.loads(Path(sys.argv[1]).read_text()), Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)
    for f in sorted((Path(__file__).parent / "workflows").glob("*.json")):
        (out / f.name).write_text(render(f.read_text(), values))
        print(f.name)
