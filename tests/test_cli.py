import json
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from code_atlas.atlas import build_atlas
from code_atlas.cli import (Config, collect_files, infer_src, main, make_handler, source_label, version)
from test_atlas import ENGINE_SRC, NOTHING_IGNORED, OVERLAY, STACK, pkg, write_overlay  # noqa: F401  (pkg is a fixture)


def run_cli(pkg, tmp_path, cmd="build", *extra, overlay=None):
    out = tmp_path / "out" / "atlas.html"
    argv = [cmd, "--src", str(pkg), "--overlay", str(overlay or write_overlay(tmp_path)), *extra]
    if cmd in ("build", "check"):
        argv += ["--out", str(out)]
    return main(argv), out


def test_build_writes_page_then_check(pkg, tmp_path, capsys):
    rc, out = run_cli(pkg, tmp_path)
    assert rc == 0 and out.exists()
    printed = capsys.readouterr().out
    assert "components" in printed and "auto-placed" not in printed and "wrote" in printed
    assert "<title>fake Code Atlas</title>" in out.read_text()

    rc, _ = run_cli(pkg, tmp_path, "check")  # fresh
    assert rc == 0 and "up to date" in capsys.readouterr().out

    (pkg / "engine.py").write_text(ENGINE_SRC + "\n\ndef added():\n    pass\n")  # code drifted
    rc, _ = run_cli(pkg, tmp_path, "check")
    assert rc == 1 and "STALE" in capsys.readouterr().out

    run_cli(pkg, tmp_path)  # regenerate
    capsys.readouterr()
    rc, _ = run_cli(pkg, tmp_path, "check")
    assert rc == 0


def test_check_missing_output_and_dangling(pkg, tmp_path, capsys):
    rc, out = run_cli(pkg, tmp_path, "check")  # nothing written yet
    assert rc == 1 and not out.exists() and "STALE" in capsys.readouterr().out
    bad = write_overlay(tmp_path, OVERLAY + '\n[docs."Nope.nothing"]\ntext = "x"\n')
    rc, _ = run_cli(pkg, tmp_path, overlay=bad)  # build still writes
    assert rc == 0 and "dangling" in capsys.readouterr().out
    rc, _ = run_cli(pkg, tmp_path, "check", overlay=bad)  # fresh, but dangling -> fail
    printed = capsys.readouterr().out
    assert rc == 1 and "up to date" in printed and "'Nope.nothing'" in printed


def test_check_fails_on_crossing_arrows(pkg, tmp_path, capsys):
    text = STACK.replace('label = "greets"', 'via = [[120, 235]]\nlabel = "greets"')
    ov = write_overlay(tmp_path, text)
    rc, out = run_cli(pkg, tmp_path, overlay=ov)
    assert rc == 0 and out.exists()  # build still writes the page
    capsys.readouterr()
    rc, _ = run_cli(pkg, tmp_path, "check", overlay=ov)
    printed = capsys.readouterr().out
    assert rc == 1 and "up to date" in printed and "crosses" in printed
    ok = write_overlay(tmp_path, STACK)  # the same layout without the bad waypoint
    assert run_cli(pkg, tmp_path, overlay=ok)[0] == 0
    capsys.readouterr()
    assert run_cli(pkg, tmp_path, "check", overlay=ok)[0] == 0


def test_auto_placed_snippet_names_the_overlay(pkg, tmp_path, capsys):
    ov = write_overlay(tmp_path, NOTHING_IGNORED)
    for cmd in ("build", "check"):  # check is stale on the first pass (nothing written yet), which is fine here
        run_cli(pkg, tmp_path, cmd, overlay=ov)
        printed = capsys.readouterr().out
        assert f"auto-placed (pin in {ov} to fix the spot): fake.other:Orphan at x=" in printed
        orphan = next(a for a in build_atlas(pkg, ov).report.auto_placed if a["ref"] == "fake.other:Orphan")
        snippet = f'[[component]]\n  id = "orphan"\n  ref = "fake.other:Orphan"\n  x = {orphan["x"]}\n  y = {orphan["y"]}\n  w = {orphan["w"]}'
        assert snippet in printed
    assert run_cli(pkg, tmp_path, "check", overlay=ov)[0] == 0  # auto-placed components never fail check


def test_missing_overlay_and_src_are_errors(pkg, tmp_path, capsys):
    rc = main(["build", "--src", str(pkg), "--overlay", str(tmp_path / "none.toml"), "--out", str(tmp_path / "o.html")])
    assert rc == 2 and "overlay not found" in capsys.readouterr().err
    rc = main(["build", "--src", str(tmp_path / "nope"), "--overlay", str(write_overlay(tmp_path))])
    assert rc == 2 and "source folder not found" in capsys.readouterr().err


def test_title_flag_and_overlay_title(pkg, tmp_path):
    ov = write_overlay(tmp_path, 'title = "From <Overlay>"\n' + OVERLAY)
    rc, out = run_cli(pkg, tmp_path, overlay=ov)
    assert rc == 0 and "<title>From &lt;Overlay&gt;</title>" in out.read_text()
    rc, out = run_cli(pkg, tmp_path, "build", "--title", "Flag & Title", overlay=ov)  # the flag wins
    page = out.read_text()
    assert "<title>Flag &amp; Title</title>" in page and "<h1>Flag &amp; Title</h1>" in page


def test_package_name_flag(pkg, tmp_path, capsys):
    ov = write_overlay(tmp_path, OVERLAY.replace("fake.", "other_name."))
    rc, out = run_cli(pkg, tmp_path, "build", "--package-name", "other_name", overlay=ov)
    assert rc == 0 and "dangling" not in capsys.readouterr().out
    page = out.read_text()
    assert "<title>other_name Code Atlas</title>" in page and '"package": "other_name"' in page
    assert run_cli(pkg, tmp_path, "check", "--package-name", "other_name", overlay=ov)[0] == 0
    # without the flag the refs are dangling: the package is called "fake"
    assert run_cli(pkg, tmp_path, "check", overlay=ov)[0] == 1


def test_init_writes_starter_overlay_that_checks_clean(pkg, tmp_path, capsys):
    ov = tmp_path / "docs" / "atlas.toml"
    assert main(["init", "--src", str(pkg), "--overlay", str(ov)]) == 0
    text = ov.read_text()
    assert 'title = "fake Code Atlas"' in text and 'ref = "fake.engine:Hello"' in text and 'ref = "fake.other:Orphan"' in text
    assert main(["init", "--src", str(pkg), "--overlay", str(ov)]) == 2  # refuses to overwrite
    assert "already exists" in capsys.readouterr().err
    assert main(["init", "--src", str(pkg), "--overlay", str(ov), "--force", "--title", "Mine"]) == 0
    assert 'title = "Mine"' in ov.read_text()
    capsys.readouterr()
    assert run_cli(pkg, tmp_path, overlay=ov)[0] == 0
    printed = capsys.readouterr().out
    assert "auto-placed" not in printed and "dangling" not in printed  # every class is pinned
    assert run_cli(pkg, tmp_path, "check", overlay=ov)[0] == 0


# ------------------------------------------------------------------------------ file selection

def test_collect_files_skips_tests_caches_and_venvs(pkg):
    for rel in ("tests/test_x.py", "test/y.py", "__pycache__/z.py", ".venv/lib/w.py", "sub/conftest.py", "sub/test_a.py",
                "sub/b_test.py", "docs/d.py", "sub/real.py", "pkg.egg-info/e.py"):
        f = pkg / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("")
    assert [f.as_posix() for f in collect_files(pkg)] == ["__init__.py", "engine.py", "other.py", "sub/real.py"]


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True)


def test_collect_files_in_git_uses_tracked_plus_untracked_not_ignored(tmp_path):
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / ".gitignore").write_text("ignored.py\n")
    for n in ("tracked.py", "untracked.py", "ignored.py", "gone.py"):
        (repo / "app" / n).write_text("")
    git(repo, "init", "-q")
    git(repo, "add", "-f", "app/tracked.py", "app/gone.py")
    (repo / "app" / "gone.py").unlink()  # tracked but deleted
    (repo / "app" / "ignored.py").write_text("")
    assert [f.as_posix() for f in collect_files(repo / "app")] == ["tracked.py", "untracked.py"]


def test_infer_src(tmp_path):
    with pytest.raises(ValueError, match="no package"):
        infer_src(tmp_path)
    (tmp_path / "src" / "one").mkdir(parents=True)
    (tmp_path / "src" / "one" / "__init__.py").write_text("")
    assert infer_src(tmp_path) == tmp_path / "src" / "one"
    (tmp_path / "src" / "two").mkdir()
    (tmp_path / "src" / "two" / "__init__.py").write_text("")
    with pytest.raises(ValueError, match="several packages.*src/one.*src/two"):
        infer_src(tmp_path)


def test_source_label(tmp_path):
    (tmp_path / "src" / "p").mkdir(parents=True)
    assert source_label(tmp_path / "src" / "p", tmp_path, "p") == "src/p"
    assert source_label(tmp_path, tmp_path, "p") == "p"  # src is the repo root itself
    assert source_label(tmp_path / "src" / "p", tmp_path / "elsewhere", "p") == "p"


# ------------------------------------------------------------------------------------- serve

@pytest.fixture
def server(pkg, tmp_path):
    cfg = Config(pkg, tmp_path, write_overlay(tmp_path), tmp_path / "atlas.html")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield cfg, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def get(url):
    try:
        with urllib.request.urlopen(url) as r:
            return r.status, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8")


def test_serve_page_and_version(server, pkg):
    cfg, base = server
    status, page = get(base + "/")
    assert status == 200 and "<title>fake Code Atlas</title>" in page and "fetch('/version'" in page
    status, v1 = get(base + "/version")
    assert status == 200 and v1 == version(cfg) and get(base + "/version?x=1")[1] == v1
    (pkg / "engine.py").write_text(ENGINE_SRC + "\n\ndef added():\n    pass\n")  # a source change moves the version
    v2 = get(base + "/version")[1]
    assert v2 != v1
    cfg.overlay.write_text(cfg.overlay.read_text() + "\n# touched\n")  # so does an overlay change
    assert get(base + "/version")[1] not in (v1, v2)
    assert get(base + "/nope")[0] == 404


def test_serve_shows_build_error_page_with_poller(server):
    cfg, base = server
    cfg.overlay.write_text("this is not toml <")
    status, body = get(base + "/")
    assert status == 500 and "atlas build failed" in body and "fetch('/version'" in body
    assert "<pre" in body and body.count("<script>") == 1  # the message is escaped, not injected
    cfg.overlay.write_text(OVERLAY)  # fixed: the same URL builds again
    assert get(base + "/")[0] == 200
