"""app.config 가 뜨는 데 필요한 가짜 값. 시험은 바깥(Claude API, MCP 서버)을 부르지 않는다."""

import os

for key, value in {"API_TOKEN": "t" * 40, "ANTHROPIC_API_KEY": "test", "PG_PASSWORD": "test"}.items():
    os.environ.setdefault(key, value)
