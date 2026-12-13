import pytest

from app import codecheck, codefix
from app.argocd import Owner
from app.fixwork import EditError


def test_image_name():
    assert codefix.image_name("ghcr.io/UHeeJoon/kube-chatops/demo-app@sha256:abc") == "ghcr.io/uheejoon/kube-chatops/demo-app"
    assert codefix.image_name("ghcr.io/o/x:1.2") == "ghcr.io/o/x"
    assert codefix.image_name("localhost:5000/o/x:1") == "localhost:5000/o/x"


def test_workload_images_and_connection():
    owner = Owner("demo-app", "Deployment", "demo", "demo-app")
    manifests = [{"kind": "Service", "metadata": {"name": "demo-app"}},
                 {"kind": "Deployment", "metadata": {"name": "demo-app", "namespace": "demo"},
                  "spec": {"template": {"spec": {"containers": [{"image": "ghcr.io/uheejoon/kube-chatops/demo-app@sha256:1"}]}}}}]
    images = codefix.workload_images(manifests, owner)
    assert images == ["ghcr.io/uheejoon/kube-chatops/demo-app@sha256:1"]
    conns = {"workloads": {"role": "manifests"},
             "demo-code": {"role": "code", "repo": "o/app", "images": {"ghcr.io/uheejoon/kube-chatops/demo-app": "demo/demo-app/"}},
             "off": {"role": "code", "agent": {"usable": False}, "images": {"ghcr.io/uheejoon/kube-chatops/demo-app": "x"}}}
    name, _, prefix = codefix.code_connection(conns, images[0])
    assert (name, prefix) == ("demo-code", "demo/demo-app")
    assert codefix.code_connection(conns, "ghcr.io/o/other@sha256:1") is None
    short = {"demo-code": {"role": "code", "images": {"kube-chatops/demo-app": "demo/demo-app"}}}
    assert codefix.code_connection(short, images[0])[2] == "demo/demo-app"
    assert codefix.code_connection(short, "ghcr.io/x/not-kube-chatops/demo-app@sha256:1") is None


def test_frames_and_pick():
    files = [{"path": "demo/demo-app/app/main.py", "sha": "a", "size": 5000},
             {"path": "demo/demo-app/tests/test_main.py", "sha": "b", "size": 2000},
             {"path": "demo/demo-app/app/util.py", "sha": "c", "size": 100},
             {"path": "demo/demo-app/big.py", "sha": "d", "size": 10**6}]
    assert codefix.frame_paths([{"file": "/app/app/main.py"}], [f["path"] for f in files]) == ["demo/demo-app/app/main.py"]
    picked = codefix.pick(files, [{"file": "/app/app/main.py", "line": 1, "function": "x"}])
    assert picked[:2] == ["demo/demo-app/app/main.py", "demo/demo-app/tests/test_main.py"]
    assert "demo/demo-app/big.py" not in picked


def test_apply():
    contents = {"a/app.py": "x = 1\n"}
    listing = ["a/app.py", "a/other.py"]
    out = {"files": [{"path": "a/app.py", "edits": [{"find": "x = 1", "replace": "x = 2"}], "content": None},
                     {"path": "a/tests/test_x.py", "edits": [], "content": "def test_x():\n    assert True\n"}]}
    files = codefix.apply(out, contents, listing)
    assert files["a/app.py"] == ("x = 1\n", "x = 2\n") and files["a/tests/test_x.py"][0] is None
    with pytest.raises(EditError):
        codefix.apply({"files": [{"path": "a/other.py", "edits": [], "content": "y"}]}, contents, listing)
    with pytest.raises(EditError):
        codefix.apply({"files": [{"path": "a/none.py", "edits": [{"find": "a", "replace": "b"}], "content": None}]}, contents, listing)


def test_new_tests_and_repro():
    files = {"d/app/main.py": ("a\n", "b\n"), "d/tests/test_main.py": ("", "def test_old():\n    pass\n\ndef test_missing_store_returns_503():\n    pass\n")}
    r = codecheck.check_code(files, codecheck.Policy(paths=("d/**",)))
    names = codefix.new_tests(r.diff)
    assert "test_missing_store_returns_503" in names
    assert codefix.repro_ok("success", "", names)[0] is False
    assert codefix.repro_ok("failure", "FAILED tests/test_main.py::test_other", ["test_missing_store_returns_503"])[0] is False
    assert codefix.repro_ok("failure", "FAILED tests/test_main.py::test_missing_store_returns_503 - assert", names)[0] is True
    assert codefix.repro_ok("failure", "x", [])[0] is False
