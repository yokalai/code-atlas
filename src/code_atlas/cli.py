"""`code-atlas` command line: init / build / check / serve.

    code-atlas init    write a starter overlay listing the classes found in the package
    code-atlas build   write the page (default docs/atlas.html) and print the drift report
    code-atlas check   write nothing; exit 1 if the page is stale, the overlay has dangling entries, or arrows cross boxes
    code-atlas serve   local web app: rebuilds from source on every load and reloads open tabs when a .py file
                       or the overlay changes
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import subprocess
import sys
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from code_atlas import __version__
from code_atlas.atlas import Atlas, build_atlas, render_atlas

DEFAULT_OVERLAY = Path("docs") / "atlas.toml"
DEFAULT_OUT = Path("docs") / "atlas.html"

# Directories never scanned (matched against every folder name below --src), plus any folder starting with "."
# and any *.egg-info. Test files are skipped by name as well.
SKIP_DIRS = frozenset({
    "tests", "test", "docs", "examples", "build", "dist", "venv", "env", "node_modules", "site-packages",
    "__pycache__", "__pypackages__",
})
SKIP_FILE_SUFFIXES = ("_test.py",)
SKIP_FILE_PREFIXES = ("test_",)
SKIP_FILES = frozenset({"conftest.py"})

# Injected only into the served page: poll /version and reload when the source changes.
LIVE_JS = """<script>
{ let v = null;
  setInterval(async () => {
    try {
      const r = await fetch('/version', {cache: 'no-store'});
      const t = await r.text();
      if (v !== null && t !== v) location.reload();
      v = t;
    } catch (e) {}
  }, 1500); }
</script>
</body>"""


@dataclass
class Config:
    src: Path                   # the package folder (or repo root) to scan
    root: Path                  # repo root: the source path shown on the page is relative to it
    overlay: Path
    out: Path
    title: str | None = None
    package_name: str | None = None


# ------------------------------------------------------------------------------------ discovery

def find_root(start: Path | None = None) -> Path:
    """Git top-level of start (default cwd); else its nearest ancestor holding pyproject.toml; else start itself."""
    start = Path(start or Path.cwd()).resolve()
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=start, capture_output=True, text=True,
                             check=True).stdout.strip()
        if top:
            return Path(top).resolve()
    except (OSError, subprocess.CalledProcessError):
        pass
    for d in (start, *start.parents):
        if (d / "pyproject.toml").exists():
            return d
    return start


def infer_src(root: Path) -> Path:
    """The one package folder under root: src/<pkg>/ if there is exactly one, else a single top-level package."""
    def packages(parent: Path) -> list[Path]:
        if not parent.is_dir():
            return []
        return sorted(d for d in parent.iterdir()
                      if d.is_dir() and (d / "__init__.py").exists() and not _skipped_dir(d.name))

    for parent in (root / "src", root):
        found = packages(parent)
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            names = ", ".join(d.relative_to(root).as_posix() for d in found)
            raise ValueError(f"several packages found ({names}); choose one with --src PATH")
    raise ValueError(f"no package found under {root}; pass --src PATH")


def _skipped_dir(name: str) -> bool:
    return name in SKIP_DIRS or name.startswith(".") or name.endswith(".egg-info")


def _skipped(rel: Path) -> bool:
    name = rel.name
    return (any(_skipped_dir(p) for p in rel.parts[:-1]) or name in SKIP_FILES
            or name.startswith(SKIP_FILE_PREFIXES) or name.endswith(SKIP_FILE_SUFFIXES))


def collect_files(src: Path) -> list[Path]:
    """The .py files under src (paths relative to it): git-tracked plus untracked-not-ignored when src is in a git
    repo, else every .py found on disk. Tests, caches, virtualenvs, docs and examples folders are skipped."""
    src = Path(src)
    names: list[str] = []
    try:
        out = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard", "--", "*.py"], cwd=src,
                             capture_output=True, check=True).stdout
        names = [n for n in out.decode("utf-8").split("\0") if n]
    except (OSError, subprocess.CalledProcessError):
        pass
    files = [Path(n) for n in names]
    if not files:
        files = [p.relative_to(src) for p in src.rglob("*.py")]
    return sorted(f for f in files if (src / f).is_file() and not _skipped(f))


def source_label(src: Path, root: Path, package: str) -> str:
    """The path shown under the page title: src relative to the repo root, or the package name when they coincide."""
    try:
        rel = src.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return package
    return package if rel == "." else rel


def _display(path: Path) -> str:
    """A path as short as is clear: relative to the current directory when it lies below it."""
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return str(path)


def resolve_config(args: argparse.Namespace) -> Config:
    root = find_root()
    src = Path(args.src).resolve() if args.src else infer_src(root)
    if not src.is_dir():
        raise FileNotFoundError(f"source folder not found: {src}")
    return Config(src, root, Path(args.overlay) if args.overlay else root / DEFAULT_OVERLAY,
                  Path(getattr(args, "out", None) or root / DEFAULT_OUT), args.title, args.package_name)


# ---------------------------------------------------------------------------------------- build

def build(cfg: Config) -> tuple[str, Atlas]:
    """Return (page html, atlas); the atlas carries the drift report."""
    if not cfg.overlay.exists():
        raise FileNotFoundError(f"overlay not found: {cfg.overlay} (create one with `code-atlas init`)")
    package = cfg.package_name or cfg.src.name
    atlas = build_atlas(cfg.src, cfg.overlay, package_name=package, title=cfg.title,
                        source_label=source_label(cfg.src, cfg.root, package), files=collect_files(cfg.src))
    atlas.report.overlay = _display(cfg.overlay)
    return render_atlas(atlas), atlas


def version(cfg: Config) -> str:
    """Fingerprint of everything the page is built from (source files, overlay, title)."""
    h = hashlib.sha1()
    h.update(f"{cfg.title}\0{cfg.package_name}\0".encode())
    for f in collect_files(cfg.src):
        h.update(f.as_posix().encode())
        h.update((cfg.src / f).read_bytes())
    if cfg.overlay.exists():
        h.update(cfg.overlay.read_bytes())
    return h.hexdigest()[:16]


def cmd_build(cfg: Config) -> int:
    page, atlas = build(cfg)
    print(atlas.report.format())
    cfg.out.parent.mkdir(parents=True, exist_ok=True)
    cfg.out.write_bytes(page.encode("utf-8"))
    print(f"atlas: wrote {_display(cfg.out)}")
    return 0


def cmd_check(cfg: Config) -> int:
    page, atlas = build(cfg)
    report = atlas.report
    report.stale = not cfg.out.exists() or cfg.out.read_bytes() != page.encode("utf-8")
    print(report.format())
    if report.stale:
        print(f"atlas: STALE {_display(cfg.out)} — run `code-atlas build` to regenerate")
    else:
        print(f"atlas: {_display(cfg.out)} is up to date")
    return 1 if report.stale or report.dangling or report.crossings else 0


_INIT_HEADER = """\
# Overlay for code-atlas: what code cannot say (where boxes sit, which components call which, fallback docs).
# Everything structural (classes, methods, signatures, docstrings) is read from the source.
#   code-atlas build    regenerate the page        code-atlas serve    live preview
#   code-atlas check    fail on a stale page, dangling entries below, or arrows crossing boxes
# Move boxes by editing x / y / w. Add arrows with [[edge]] tables, e.g.
#
#   [[edge]]
#   from = "<component id>"
#   to = "<component id>"
#   label = "calls"
#
# Refs never to be auto-placed go in `ignore` ("pkg.module", "pkg.module:Class", "pkg.module:*").
"""


def cmd_init(cfg: Config, force: bool) -> int:
    if cfg.overlay.exists() and not force:
        raise ValueError(f"{cfg.overlay} already exists (use --force to overwrite)")
    package = cfg.package_name or cfg.src.name
    atlas = build_atlas(cfg.src, {}, package_name=package, source_label=source_label(cfg.src, cfg.root, package),
                        files=collect_files(cfg.src))
    placed = atlas.report.auto_placed
    lines = [_INIT_HEADER, f"title = {json.dumps(cfg.title or atlas.title)}", "ignore = []", "", "[page]",
             '# default = "Component.member"   # the method opened when the page loads', ""]
    for a in placed:
        lines += ["[[component]]", f'id = "{a["id"]}"', f'ref = "{a["ref"]}"', f"x = {a['x']}", f"y = {a['y']}",
                  f"w = {a['w']}", ""]
    cfg.overlay.parent.mkdir(parents=True, exist_ok=True)
    cfg.overlay.write_text("\n".join(lines), encoding="utf-8")
    print(f"atlas: wrote {_display(cfg.overlay)} with {len(placed)} components; next: `code-atlas build`")
    return 0


# ---------------------------------------------------------------------------------------- serve

def make_handler(cfg: Config) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/version":
                return self._send(200, "text/plain", version(cfg))
            if path not in ("/", "/index.html", "/atlas.html"):
                return self._send(404, "text/plain", "not found")
            try:
                page, atlas = build(cfg)
            except Exception as e:  # show the error instead of a dead tab; the poller reloads once fixed
                body = ("<!doctype html><title>atlas error</title><pre style='padding:20px;color:#a8382a'>"
                        f"atlas build failed:\n\n{html.escape(f'{type(e).__name__}: {e}')}</pre>{LIVE_JS}")
                return self._send(500, "text/html", body)
            print(atlas.report.format(), flush=True)
            self._send(200, "text/html", page.replace("</body>", LIVE_JS, 1))

        def _send(self, code: int, ctype: str, body: str):
            data = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):  # keep the console to the drift report
            pass

    return Handler


def cmd_serve(cfg: Config, host: str, port: int, open_browser: bool) -> int:
    if not cfg.overlay.exists():
        raise FileNotFoundError(f"overlay not found: {cfg.overlay} (create one with `code-atlas init`)")
    httpd = ThreadingHTTPServer((host, port), make_handler(cfg))
    url = f"http://{host}:{httpd.server_address[1]}/"
    print(f"atlas: serving {url}  (rebuilds on load, auto-reloads on source change; Ctrl-C to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


# ------------------------------------------------------------------------------------------ main

def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="code-atlas", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"code-atlas {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--src", metavar="PATH", help="package folder to scan (default: the one package under ./src or the repo root)")
    common.add_argument("--overlay", metavar="PATH", help=f"overlay TOML (default: {DEFAULT_OVERLAY.as_posix()} under the repo root)")
    common.add_argument("--title", help="page title (default: the overlay's `title`, else '<package> Code Atlas')")
    common.add_argument("--package-name", metavar="NAME", help="package name used in dotted refs (default: the --src folder name)")
    out = argparse.ArgumentParser(add_help=False)
    out.add_argument("--out", metavar="PATH", help=f"output page (default: {DEFAULT_OUT.as_posix()} under the repo root)")

    sub.add_parser("init", parents=[common], help="write a starter overlay listing the classes found in the package") \
        .add_argument("--force", action="store_true", help="overwrite an existing overlay")
    sub.add_parser("build", parents=[common, out], help="write the page and print the drift report")
    sub.add_parser("check", parents=[common, out], help="exit 1 if the page is stale, the overlay has dangling entries, or arrows cross boxes")
    s = sub.add_parser("serve", parents=[common], help="live local web app that rebuilds on every load")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--no-open", action="store_true", help="do not open a browser tab")
    return p


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        cfg = resolve_config(args)
        if args.cmd == "init":
            return cmd_init(cfg, args.force)
        if args.cmd == "build":
            return cmd_build(cfg)
        if args.cmd == "check":
            return cmd_check(cfg)
        return cmd_serve(cfg, args.host, args.port, not args.no_open)
    except (ValueError, FileNotFoundError) as e:
        print(f"code-atlas: error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
