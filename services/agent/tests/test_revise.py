"""댓글로 다시 쓰기: 앞 초안을 지키고, 댓글마다 답하고, 실패하면 되돌아간다."""

from app import progress as pg
from app import revise as rv

C = [{"id": 3, "text": "3Gi 로 <b>해</b> 주세요", "path": "v.yaml", "quote": "+  memory: 2Gi"}, {"id": 5, "text": "주석도"}]


def ready(**work):
    return {"id": "0123456789ab", "state": "ready", "kind": "config", "branch": "fix/0123456789ab", "base_sha": "b0", "patch": "--- a\n+++ b\n@@ -1 +1 @@\n-x\n+y\n",
            "content_hash": "h0", "attempts": 2, "handoff": {}, "place": {"channel": "C0123", "ts": "1.2"},
            "history": [{"to": "queued"}, {"to": "checking"}, {"to": "waiting_ci"}, {"to": "ready"}],
            "work": {"app": "loki", "source": {"kind": "values"}, "commit": "c0", "base_commit": "m0", "title": "한도", "cost_usd": 0.2, **work}}


def started(n=0):
    run = ready(**({"revisions": n} if n else {}))
    f = rv.start(run, C)
    return run, {**run, **f, "state": "writing", "history": [*run["history"], {"to": "writing"}]}


def test_comments_shape():
    assert rv.comments(C) == C
    many = [{"id": i, "text": "x"} for i in range(1, 22)]
    for bad in (None, [], {}, [{"id": 1}], [{"id": True, "text": "x"}], [{"id": 0, "text": "x"}], [{"id": 1, "text": " "}], [C[0], C[0]], many, [{"id": 1, "text": "x" * 20_001}]):
        assert rv.comments(bad) is None


def test_start_keeps_the_draft_and_writes_to_a_new_branch():
    old, run = started()
    assert run["branch"] == "fix/0123456789ab-r1" and run["attempts"] == 0 and rv.active(run)
    assert "commit" not in run["work"] and run["work"]["title"] == "한도" and run["work"]["app"] == "loki"
    assert old["work"]["commit"] == "c0"  # 원래 것은 바꾸지 않는다
    assert rv.branches(run) == ["fix/0123456789ab-r1", "fix/0123456789ab"]


def test_failure_restores_the_same_draft_with_cost_and_round():
    old, run = started()
    run["work"].update(commit="c9", cost_usd=0.5, title="새 제목")
    back = rv.restore(run, "CI 실패")
    assert {k: back[k] for k in rv.ROW} == {k: old[k] for k in rv.ROW}
    assert back["work"] == {**old["work"], "cost_usd": 0.5, "revisions": 1} and "CI 실패" in back["error"]
    again = {**run, **back, "state": "ready"}
    assert rv.can(again) and rv.start(again, C)["branch"].endswith("-r2")
    assert not rv.can({**again, "work": {**back["work"], "revisions": rv.MAX_REVISIONS}})
    assert rv.leftovers({**again, "kind": "code"}) == ["fix/0123456789ab-r1", "fix/0123456789ab-r1-repro"]
    assert rv.leftovers(ready()) == []


def test_every_comment_gets_one_answer():
    _, run = started()
    out = {"replies": [{"comment": 3, "done": True, "text": "3Gi 로  올림"}, {"comment": 99, "done": True, "text": "모르는 댓글"}]}
    run["work"].update(rv.replies(out, run, str))
    done = {**run, **rv.finish(run), "state": "ready"}
    assert done["work"]["review"] == {"round": 1, "replies": [{"comment": 3, "done": True, "text": "3Gi 로 올림"},
                                                               {"comment": 5, "done": False, "text": "챗봇이 이 댓글에 답하지 않았습니다"}]}
    assert "kept" not in done["work"] and "revise" not in done["work"]
    assert pg.kubescope(done)["review"]["round"] == 1
    assert "review" not in pg.kubescope(ready())  # 옛 KubeScope 는 모르는 칸을 거절한다
    assert rv.replies(out, ready(), str) == {}


def test_prompt_marks_comments_as_data_and_masks():
    _, run = started()
    text = rv.prompt("BASE", run, lambda t: t.replace("memory", "••••"))
    assert text.startswith("BASE") and "</review_comments>" in text and "<b>" not in text and "memory" not in text and "+y" in text
    assert rv.prompt("BASE", ready(), str) == "BASE" and rv.system("S", ready()) == "S" and rv.system("S", run) != "S"
    base = {"required": ["edits"], "properties": {"edits": {}}}
    assert "replies" in rv.schema(base, run)["required"] and rv.schema(base, ready()) is base and base["required"] == ["edits"]


def test_button_is_only_on_kubescope_and_old_checks_do_not_count():
    run = {**ready(), "repo": "o/h"}
    assert "act_fix_revise" in [a["id"] for a in pg.kubescope(run)["actions"]]
    assert "act_fix_revise" not in [b["action_id"] for b in pg.event(run)["buttons"]]
    _, w = started()
    assert {c["result"] for c in pg.report(w)["checks"]} == {"wait"} and {c["result"] for c in pg.report(run)["checks"]} == {"pass"}
