"""대상 앱을 설정으로 바꾸면 모든 질의가 그 앱만 본다."""

import json
import os
import subprocess
import sys
from pathlib import Path

CODE = """
import json
from app.features import FEATURE_QUERIES
from app.pods import POD_QUERIES
print(json.dumps([*FEATURE_QUERIES.values(), *POD_QUERIES.values()]))
"""


def _queries(**env: str) -> list[str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("ANOMALY_")}
    out = subprocess.run([sys.executable, "-c", CODE], cwd=Path(__file__).parents[1], env={**base, **env}, capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_every_query_reads_only_the_configured_app():
    for q in _queries(ANOMALY_NAMESPACE="shop", ANOMALY_CONTAINER="web"):
        assert q.count('namespace="') == q.count('namespace="shop"') > 0
        assert q.count('container="') == q.count('container="web"')


def test_empty_setting_means_the_default_app():
    assert _queries(ANOMALY_NAMESPACE="", ANOMALY_CONTAINER="") == _queries()
    assert all('namespace="demo"' in q for q in _queries())
