
from app import graph


def _a(*blocks):
    return {"role": "assistant", "content": list(blocks)}


def _use(name, inp, i="t"):
    return {"type": "tool_use", "id": i, "name": name, "input": inp}


def test_last_handoff_finds_this_runs_handoff():
    h = {"category": "config"}
    msgs = [{"role": "user", "content": "q"}, _a(_use("submit_handoff", h, "1")), {"role": "user", "content": []},
            _a(_use("submit_report", {"status": "ok"}, "2"))]
    assert graph._last_handoff(msgs) == h
    # 같은 응답에서 함께 낸 것
    assert graph._last_handoff([_a(_use("submit_report", {}, "1"), _use("submit_handoff", h, "2"))]) == h


def test_last_handoff_stops_at_previous_turn():
    old = {"category": "backend"}
    msgs = [_a(_use("submit_report", {}, "1"), _use("submit_handoff", old, "2")), {"role": "user", "content": []},
            {"role": "assistant", "content": [{"type": "text", "text": "보고를 마쳤습니다."}]},
            {"role": "user", "content": "다시 조사"}, _a(_use("submit_report", {}, "3"))]
    assert graph._last_handoff(msgs) is None


def test_cut_response_drops_the_half_written_call():
    from types import SimpleNamespace as N

    block = lambda **k: N(to_dict=lambda: k)  # noqa: E731
    half = block(type="tool_use", id="1", name="submit_report", input={"status": "ok"})
    assert graph._content(N(content=[half], stop_reason="max_tokens")) == [{"type": "text", "text": graph.CUT}]
    assert len(graph._content(N(content=[block(type="text", text="a"), half], stop_reason="max_tokens"))) == 1
    assert graph._content(N(content=[half], stop_reason="tool_use"))[0]["name"] == "submit_report"
