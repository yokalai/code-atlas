# code-atlas

code-atlas turns a Python package into one self-contained, interactive HTML page: a UML-style component diagram where every box is a class, protocol or module with its methods listed inside. Click a method to read its docstring and source. It has no runtime dependencies (standard library only, Python 3.11+).

The idea is to get **structure from code and layout/intent from a small overlay**. Classes, methods, signatures, docstrings, line numbers, source text and "implements protocol" links are read with `ast` (your code is never imported or run). What code cannot say, such as where boxes sit, which components call which, and fallback docs for undocumented functions, lives in a short hand-written TOML file. A drift report keeps the two honest: anything in code the overlay does not place is auto-placed and reported, anything in the overlay that no longer exists in code is reported as dangling, and `code-atlas check` turns both the stale page and the dangling entries into a failing exit code.

Output is deterministic (no timestamps), so the generated page can be committed and compared byte for byte.

See [`examples/atlas.html`](examples/atlas.html) (a toy order pipeline, source in [`examples/shop`](examples/shop), overlay in [`examples/atlas.toml`](examples/atlas.toml)) and [`docs/atlas.html`](docs/atlas.html) (code-atlas mapping itself).

## Quick start

```sh
pip install git+https://github.com/yoyotk21/code-atlas

cd your-repo
code-atlas init     # writes docs/atlas.toml listing every class found
code-atlas build    # writes docs/atlas.html
code-atlas serve    # live preview at http://127.0.0.1:8765/, reloads when a .py file or the overlay changes
```

`--src` is inferred when the repo has exactly one package (`src/<pkg>/` or a top-level folder with an `__init__.py`); otherwise pass `--src path/to/package`. Edit `docs/atlas.toml` to move boxes (`x`, `y`, `w`), add arrows (`[[edge]]`), pick which methods to show, and ignore what you do not want drawn.

## CLI

```
code-atlas init   [--src PATH] [--overlay PATH] [--title T] [--package-name N] [--force]
code-atlas build  [--src PATH] [--overlay PATH] [--out PATH] [--title T] [--package-name N]
code-atlas check  [--src PATH] [--overlay PATH] [--out PATH] [--title T] [--package-name N]
code-atlas serve  [--src PATH] [--overlay PATH] [--title T] [--package-name N]
                  [--host H] [--port N] [--no-open]
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--src PATH` | the single package under `src/` or the repo root | Folder to scan. Can be a package folder or a repo root. |
| `--overlay PATH` | `docs/atlas.toml` (under the repo root) | The overlay. Must exist (except for `init`, which creates it). |
| `--out PATH` | `docs/atlas.html` (under the repo root) | The generated page (`build`, `check`). |
| `--title T` | the overlay's top-level `title`, else `"<package> Code Atlas"` | Page `<title>` and heading. |
| `--package-name N` | name of the `--src` folder | First part of every dotted ref (`N.module:Class`). Use it when the folder is not the package's name, e.g. a repo root called `my-repo` or `checkout-1.2`. |
| `--port N` / `--host H` | `8765` / `127.0.0.1` | `serve` only. |
| `--no-open` | off | `serve` only: do not open a browser tab. |
| `--force` | off | `init` only: overwrite an existing overlay. |

"Repo root" is the git top-level of the current directory, else the nearest ancestor with a `pyproject.toml`, else the current directory. The path shown under the page title is `--src` relative to it.

Commands:

- **`init`** writes a starter overlay: a `title`, an empty `ignore`, and one `[[component]]` per class (and per module with top-level functions), already positioned without overlap. It refuses to overwrite an existing file without `--force`.
- **`build`** writes the page and prints the drift report.
- **`check`** writes nothing. It exits **1** if the output file is missing or differs from what would be generated, if the overlay has dangling entries, or if an arrow touches a box that is not one of its endpoints; otherwise 0. Errors such as a missing overlay or a TOML syntax error exit 2.
- **`serve`** runs a small local web server. Every load of `/` rebuilds the page from the current source and overlay. The served page polls `/version` (a hash of the sources and the overlay) and reloads itself when it changes. A failing build shows the error in the tab instead of a dead page, and the tab recovers once you fix it. The drift report is printed to the terminal on each build.

### Which files are scanned

Inside a git repo: tracked plus untracked-but-not-ignored `*.py` files under `--src`. Outside git: every `*.py` found on disk. Either way these are skipped: any folder named `tests`, `test`, `docs`, `examples`, `build`, `dist`, `venv`, `env`, `node_modules`, `site-packages`, `__pycache__`, `__pypackages__`, any folder starting with `.` or ending in `.egg-info`, and files named `test_*.py`, `*_test.py` or `conftest.py`. (Folder names are matched below `--src` only.) Anything else you do not want drawn goes in the overlay's `ignore`.

## Overlay reference

The overlay is a TOML file read with the standard `tomllib`. Top-level keys (`title`, `ignore`) must appear before the first `[table]`. Unknown keys are ignored. Wrong types for required keys raise an error that names the entry.

```toml
title = "My Service"
ignore = ["pkg.types:*", "pkg.helpers"]

[page]
default = "Engine.run"

[[component]]
id = "engine"
ref = "pkg.engine:Engine"
x = 280
y = 20
w = 300

[[edge]]
from = "engine"
to = "store"
label = "save(run)"
hot = true

[docs."Engine.run"]
text = "The turn loop."
notes = ["ends: done, max_turns"]
```

### Top level

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `title` | string | `"<package> Code Atlas"` | Page title and heading. `--title` overrides it. |
| `ignore` | list of strings | `[]` | Refs that are never auto-placed: `"pkg.module"` (that module's top-level functions), `"pkg.module:Class"`, or `"pkg.module:*"` (every class in the module). Patterns that match nothing in code are dangling. |

### `[page]`

| Key | Type | Meaning |
| --- | --- | --- |
| `default` | string | A member key, `"Component.member"`, meant as the method shown by default. It is checked against the diagram (missing: dangling) and written into the page data. |
| `lede`, `caption` | string | Passed through into the page data. |

The bundled page template does not currently act on `[page]` values.

### `[[component]]` (a box)

| Key | Type | Required | Default | Meaning |
| --- | --- | --- | --- | --- |
| `id` | string | yes | | Unique id used by edges. |
| `ref` | string | yes | | `"pkg.module:Class"` for a class or protocol, `"pkg.module"` for a module's top-level functions. The same `ref` may be placed more than once (use `members` to show different slices). |
| `x`, `y`, `w` | number | yes | | Position of the top-left corner and width, in diagram pixels. Height follows from the content. |
| `label` | string | no | class / module name | Display name. |
| `members` | list of strings | no | all methods, in source order | Ordered allowlist of members to show. `[]` shows none. |
| `hide` | list of strings | no | `[]` | Members to drop. |
| `extra_members` | list of strings | no | `[]` | Extra rows: `"outer.inner"` is a function nested in one of the component's members (tagged `·closure`); `"pkg.module:func"` is a top-level function of another module (tagged `·module`). |
| `cols` | integer | no | `1` | Member columns. |
| `show_fields` | boolean | no | `false` | List fields: annotated attributes for dataclasses, protocols and annotated classes, otherwise the `__init__` parameters. (Auto-placed classes always show fields.) |

### `[[edge]]` (an arrow)

Paths are computed from box geometry on every run and never stored.

| Key | Type | Required | Meaning |
| --- | --- | --- | --- |
| `from`, `to` | string | yes | Component ids. Unknown ids, or `from == to`, are dangling. |
| `label`, `label2` | string | no | One or two label lines. |
| `hot` | boolean | no | Draw in the accent colour. |
| `from_side`, `to_side` | `"top"`, `"bottom"`, `"left"`, `"right"` | no | Force the side an arrow leaves / enters. Default: chosen automatically. |
| `from_at`, `to_at` | number | no | Anchor offset in pixels along that side. Default: endpoints sharing a side are spread evenly. |
| `via` | list of `[x, y]` | no | Waypoints the path must pass through. |
| `realize` | boolean | no | Only tunes the routing (`via`, sides, label, ...) of a derived "implements" arrow. If code does not show that implementation, the entry is dangling. |

### `[docs."Name.member"]` (fallback docs)

Used only where code has no docstring. A docstring in code always wins. `Name` is a class name, a module's last name part, or a component `id`; `"Name"` alone documents the box itself.

| Key | Type | Meaning |
| --- | --- | --- |
| `text` | string | The doc text. |
| `notes` | list of strings | Notes shown under it. |

Nested members use dots: `[docs."Engine.run.helper"]`. A docs key that matches no member in code is dangling.

## How it works

**Parsing.** Every file is parsed with `ast`. For each module: its docstring (first paragraph), top-level functions and classes; for each class: bases as written, kind (`protocol` if a base is `Protocol`), docstring, fields and methods (async included); for each function: a short label, full signature, first docstring paragraph, line numbers and the exact source text (from the first decorator through the last line).

**Auto-placement.** A class, or a module with top-level functions, that the overlay neither places nor ignores gets a box automatically, in a free slot on the grid the existing boxes form, at least 20 px from every other box. It goes near the components it is related to: first by call relations (a name it calls is a member of the other box, or the reverse), then by the same package folder, then by the same kind. It is reported with a ready-to-paste `[[component]]` snippet; pasting it pins the box. Auto-placed boxes never fail `check`.

**Implements edges.** A non-protocol class is drawn as implementing a `Protocol` when it defines every (non-dunder) method the protocol declares, whether or not it inherits from it (structural typing). The dashed arrow is drawn only when both boxes are on the diagram. You cannot add one by hand, only tune a derived one with `realize = true`.

**Routing.** Arrows are routed orthogonally around every box except their endpoints, with the fewest bends first, then the shortest path, avoiding running along other arrows. If no clean route exists (for example a `via` point inside a box), the plain elbow is drawn and the arrow is reported.

**Drift report.** `build`, `check` and `serve` print: component and method counts, how many are undocumented, a snippet for each auto-placed box, **dangling** overlay entries (a component `ref`, `members` / `hide` / `extra_members` name, `ignore` pattern, docs key, edge endpoint, `realize` claim or `page.default` that no longer matches code) and **routing problems** (an arrow crosses, or passes within 10 px of, a box). Dangling entries and routing problems are also listed on the page.

## CI

```yaml
- run: pip install git+https://github.com/yoyotk21/code-atlas
- run: code-atlas check   # fails on a stale page, dangling overlay entries, or arrows crossing boxes
```

If your files live elsewhere, pass the flags: `code-atlas check --src src/mypkg --overlay docs/atlas.toml --out docs/atlas.html`. Run `code-atlas build` and commit the result to fix a stale page.

### Pre-commit

A local hook that keeps the page in sync with the code:

```yaml
repos:
  - repo: local
    hooks:
      - id: code-atlas
        name: code-atlas check
        entry: code-atlas check
        language: system
        pass_filenames: false
        files: '\.py$|atlas\.toml$'
```

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e . pytest
.venv/bin/pytest
.venv/bin/code-atlas check --src src/code_atlas --overlay docs/atlas.toml --out docs/atlas.html
.venv/bin/code-atlas check --src examples/shop --overlay examples/atlas.toml --out examples/atlas.html
```

## License

MIT
