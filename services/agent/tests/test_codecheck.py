from app.codecheck import Policy, check_code, match, split_tests

SRC = "def total(xs):\n    return sum(xs) / len(xs)\n"
FIX = "def total(xs):\n    return sum(xs) / len(xs) if xs else 0\n"
TEST = "from app.calc import total\n\n\ndef test_empty():\n    assert total([]) == 0\n"


def test_fix_with_regression_test_passes_and_splits_tests():
    files = {"app/calc.py": (SRC, FIX), "tests/test_calc.py": (None, TEST)}
    r = check_code(files)
    assert r.ok, r.errors
    assert r.sources == ["app/calc.py"] and r.tests == ["tests/test_calc.py"]
    assert "+    return sum(xs) / len(xs) if xs else 0" in r.diff
    assert list(split_tests(files)) == ["tests/test_calc.py"]


def test_needs_both_code_and_test():
    assert any("재현 테스트" in e for e in check_code({"app/calc.py": (SRC, FIX)}).errors)
    assert any("테스트만으로는" in e for e in check_code({"tests/test_calc.py": (None, TEST)}).errors)


def test_build_ci_dependency_and_secret_files_are_refused():
    for path in (".github/workflows/ci.yml", "web/package.json", "Dockerfile", "go.sum", "deploy/k8s/app.yaml", ".env.local"):
        r = check_code({path: ("a\n", "b\n"), "tests/test_x.py": (None, TEST)})
        assert any(path in e and "바꿀 수 없습니다" in e for e in r.errors), (path, r.errors)


def test_scope_size_deletion_and_secrets():
    p = Policy(paths=("web/src/**",), max_lines=4)
    r = check_code({"api/main.py": (SRC, FIX), "web/src/a.test.ts": (None, "x\n")}, p)
    assert any("다루는 경로가 아닙니다" in e for e in r.errors)
    r = check_code({"web/src/a.ts": ("a\n" * 5, "b\n" * 5), "web/src/a.test.ts": (None, "x\n")}, p)
    assert any("바뀐 줄이" in e for e in r.errors)
    assert any("지울 수 없습니다" in e for e in check_code({"app/x.py": (SRC, None)}).errors)
    leak = FIX + 'API_KEY = "sk-abcdefghijklmnopqrstuv"\n'
    assert any("키·토큰" in e for e in check_code({"app/calc.py": (SRC, leak), "tests/test_calc.py": (None, TEST)}).errors)
    assert any("상대 경로" in e for e in check_code({"../etc/passwd": (None, "x")}).errors)


def test_glob_matches_top_level_too():
    assert match("tests/test_a.py", ("**/tests/**",))
    assert match("Dockerfile", ("**/Dockerfile*",))
    assert not match("src/app.py", ("**/tests/**",))
