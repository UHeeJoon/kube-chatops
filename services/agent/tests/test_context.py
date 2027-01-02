"""대화 다듬기: 스레드에 새로 올라온 글, 오래된 턴 줄이기, 같은 조회 알아보기."""

from app.context import KEEP_CHARS, MIN_SAVED, call_key, compact, repeated, unseen

REPORT = {"headline": "주문 API 응답이 느려짐, 원인은 메모리 부족", "causes": [{"title": "컨테이너 메모리 한도 256Mi 가 모자람"}]}


def _user(question):
    return {"role": "user", "content": f"요청 종류: 조사\n\n질문: {question}"}


def _call(i, name="loki__search_logs", args=None, result="x", error=False):
    return [{"role": "assistant", "content": [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "tool_use", "id": i, "name": name, "input": args or {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": i, "content": f"<tool_output>\n{result}\n</tool_output>", "is_error": error}]}]


THREAD = [
    {"role": "user", "content": "요청 종류: 조사\n\n질문: 왜 느려?\n\n스레드의 앞 글:\n<thread>\n봇: 경고 · demo-app 재시작\n</thread>"},
    {"role": "assistant", "content": [{"type": "tool_use", "id": "r", "name": "submit_report", "input": REPORT}]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "r", "content": "보고서를 전달했습니다."}]},
    {"role": "assistant", "content": [{"type": "text", "text": "보고를 마쳤습니다."}]},
]


def test_only_posts_the_agent_has_not_seen_are_kept():
    history = "\n".join([
        "봇(01-02 14:00): 경고 · demo-app 재시작",
        "사람(01-02 14:01): 왜 느려?",
        "봇(01-02 14:02): 장애 · *주문 API 응답이 느려짐, 원인은 메모리 부족* / *할 일:* 재시작 제안",
        "봇(01-02 14:02): *원인과 근거* 1. 컨테이너 메모리 한도 256Mi 가 모자람 (확신 높음, 90%)",
        "(중간 글 3개 생략)",
        "봇(01-02 14:10): *완료* · demo-app 재시작이 끝났습니다",
        "사람(01-02 14:12): 재시작했는데 그대로네",
    ])
    assert unseen(history, THREAD).splitlines() == history.splitlines()[-2:]
    # 사람이 보고서 문장을 옮겨 적은 글은 사람의 말이라 남긴다
    assert unseen("사람: 주문 API 응답이 느려짐, 원인은 메모리 부족 이거 맞아?", THREAD)


def test_short_and_repeated_posts_are_not_mistaken_for_old_ones():
    thread = [{"role": "user", "content": "요청 종류: 조사\n\n질문: 응답이 왜 느려?\n\n스레드의 앞 글:\n<thread>\n봇(01-02 14:00): 경고 · demo-app 재시작\n</thread>"}]
    history = "봇(01-02 14:00): 경고 · demo-app 재시작\n사람(01-02 14:01): 응답이 왜 느려?\n사람(01-02 14:03): 응\n봇(01-02 15:00): 경고 · demo-app 재시작"
    assert unseen(history, thread).splitlines() == history.splitlines()[-2:]


def test_first_run_keeps_everything_and_nothing_new_is_none():
    assert unseen("봇: a\n사람: b", []) == "봇: a\n사람: b"
    assert unseen("", []) is None and unseen(None, THREAD) is None
    assert unseen("사람: 왜 느려?", THREAD) is None


def _turns(n, size):
    out = []
    for t in range(n):
        out += [_user(f"q{t}"), *_call(f"t{t}", args={"n": t}, result="가" * size), {"role": "assistant", "content": [{"type": "text", "text": f"a{t}"}]}]
    return out


def test_old_turns_are_shortened_but_the_last_answered_turn_is_whole():
    msgs = [*_turns(3, MIN_SAVED + KEEP_CHARS * 2), _user("지금 질문")]
    out = compact(msgs)
    assert len(out) == len(msgs) and out[8:] == msgs[8:]  # 바로 앞 턴과 지금 턴은 그대로
    short = out[2]["content"][0]["content"]
    assert len(short) < KEEP_CHARS + 100 and short.startswith("<tool_output>\n") and short.endswith("줄임. 더 필요하면 다시 조회]\n</tool_output>")
    assert [b["type"] for b in out[1]["content"]] == ["tool_use"]  # 오래된 생각 블록은 뺀다
    assert msgs[1]["content"][0]["type"] == "thinking"  # 저장된 대화는 바꾸지 않는다
    # 도구를 오가는 동안 앞부분이 같아야 캐시가 맞는다
    assert compact([*msgs, *_call("now")])[: len(out)] == out


def test_short_threads_are_left_alone():
    for msgs in ([_user("q")], _turns(2, MIN_SAVED * 2), [*_turns(3, 1000), _user("q")]):
        assert compact(msgs) is msgs


def test_repeated_calls_count_only_this_turn_and_only_successes():
    msgs = [_user("앞"), *_call("a", args={"x": 1}), _user("지금"), *_call("b", args={"y": 2, "x": 1}), *_call("c", args={"z": 1}, error=True)]
    assert repeated(msgs) == {call_key("loki__search_logs", {"x": 1, "y": 2})}


def test_question_stored_with_a_scope_note_is_still_recognised():
    thread = [{"role": "user", "content": "요청 종류: 질문\n\n질문: [조회 범위 — 봇 권한. 리소스: demo.]\n파드 몇 개야?"}]
    assert unseen("사람(01-02 14:01): 파드 몇 개야?", thread) is None
