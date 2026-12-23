import pytest

from company import tools


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://localhost:8080/", "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.5/", "http://192.168.1.1/", "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://0.0.0.0/",
    "file:///etc/passwd", "ftp://example.com/",
])
def test_private_and_non_http_urls_are_blocked(url):
    with pytest.raises(ValueError):
        tools._public_url(url)


@pytest.mark.parametrize("ref", ["--output=/tmp/x", "-p", "HEAD; rm -rf /", "a b"])
def test_git_diff_rejects_options_and_odd_refs(ref, monkeypatch):
    monkeypatch.setattr(tools.config, "REPOS", {"demo": "."})
    with pytest.raises(ValueError):
        tools.git_diff("demo", ref)


@pytest.mark.parametrize("target", ["m42 & calc", "m42|whoami", "$(id)", "m42\"", "x" * 65])
def test_skyrender_rejects_shell_characters(target):
    with pytest.raises(ValueError):
        tools.skyrender_render(target)


def test_template_runs_without_a_shell(monkeypatch):
    seen = {}
    monkeypatch.setattr(tools.subprocess, "run", lambda args, **kw: seen.update(args=args, kw=kw))
    tools._run_template("skyrender --hq {target}", "{target}", "NGC 7000", timeout=5)
    assert seen["args"] == ["skyrender", "--hq", "NGC 7000"]
    assert "shell" not in seen["kw"]


def test_redirect_to_private_address_is_blocked(monkeypatch):
    class Hop:
        is_redirect = True
        headers = {"location": "http://169.254.169.254/latest/meta-data/"}
    monkeypatch.setattr(tools.requests, "get", lambda *a, **kw: Hop())
    monkeypatch.setattr(tools, "_public_url", lambda u: (_ for _ in ()).throw(ValueError("blocked")) if "169.254" in u else None)
    with pytest.raises(ValueError):
        tools._get("https://example.com/")
