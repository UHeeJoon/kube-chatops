"""작업 실패를 나누는 규칙 (DB 없이)."""

def test_usage_limit_is_found_inside_task_groups():
    from app.jobs import usage_limited

    class ApiError(Exception):
        def __init__(self, status_code, message):
            super().__init__(message)
            self.status_code, self.message = status_code, message

    hit = ApiError(400, "You have reached your specified API usage limits. You will regain access on 2027-01-01 at 00:00 UTC.")
    assert usage_limited(hit)
    assert usage_limited(ExceptionGroup("tg", [ExceptionGroup("inner", [hit])]))
    try:
        try:
            raise hit
        except ApiError as e:
            raise RuntimeError("wrapped") from e
    except RuntimeError as wrapped:
        assert usage_limited(wrapped)
    assert not usage_limited(ApiError(400, "compiled grammar is too large"))
    assert not usage_limited(RuntimeError("usage limits"))
