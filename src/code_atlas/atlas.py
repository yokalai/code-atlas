"""Code atlas generator: an interactive component diagram built from Python source.

Everything structural (classes, protocols, methods, signatures, docstrings, line numbers, "implements"
edges) is read with `ast`; the modules are never imported. What code cannot say (where boxes sit, which
components call which, fallback docs for undocumented functions) lives in a hand-maintained TOML overlay
(conventionally docs/atlas.toml). Anything in code that the overlay neither places nor ignores is placed
automatically in a free grid slot near the components it is related to (and reported, with a snippet to pin
it); overlay entries that point at things no longer in code are reported as dangling.
The page template lives in template.html; data is embedded as an escaped JSON blob. Output is deterministic
(no timestamps) so `code-atlas check` can compare bytes.
"""
from __future__ import annotations

import ast
import copy
import heapq
import html
import json
import math
import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

TEMPLATE = Path(__file__).with_name("template.html")

# box geometry (shared with the template's JS: it lays member rows out with the same constants)
HEAD_H, FIELD_ROW_H, FIELD_PAD, ROW_H, BOX_PAD = 40, 18, 8, 22, 8
MONO_ROW_CHAR_W, MONO_FIELD_CHAR_W = 6.9, 6.6  # 11.5px / 11px IBM Plex Mono advance widths
RET_MAX = 14  # show "→ Ret" in a label only when the annotation is shorter than this
AUTO_MIN_W, AUTO_MAX_W = 170, 320   # width range of an auto-placed box
AUTO_ROW_GAP = 40                   # space between the diagram and a new row of auto-placed boxes
MARGIN = 20
SIDES = ("top", "bottom", "left", "right")


# ----------------------------------------------------------------------------------- source model

@dataclass
class Func:
    name: str            # "run"; nested: relative dotted path is the key in the parent's `nested`
    params: list[str]    # parameter names (self/cls dropped), "*args"/"**kw" keep their stars
    ret: str | None
    sig: str             # "run(resume: bool = False) → RunOutcome" (no "async"; see is_async)
    is_async: bool
    file: str            # path relative to the package dir, posix
    line: int
    doc: str | None      # first paragraph of the docstring
    nested: dict[str, Func] = field(default_factory=dict)
    calls: set[str] = field(default_factory=set)   # names called in the body (`f()` -> "f", `x.f()` -> "f")
    source: str = ""     # exact source text, first decorator (or def) line through end_lineno, dedented
    start_line: int = 0  # file line number of the first line of `source`


@dataclass
class Cls:
    name: str
    module: str          # dotted module name
    file: str
    line: int
    kind: str            # "class" | "protocol"
    bases: list[str]
    methods: list[Func]
    fields: list[str]    # annotated attributes ("name: type") for dataclasses/protocols; __init__ params otherwise
    doc: str | None

    @property
    def ref(self) -> str:
        return f"{self.module}:{self.name}"


@dataclass
class Module:
    dotted: str
    file: str
    functions: list[Func]
    classes: list[Cls]
    lines: int
    imports: set[str] = field(default_factory=set)  # dotted names imported (absolute; relative ones resolved)
    doc: str | None = None  # first paragraph of the module docstring


def _first_paragraph(node) -> str | None:
    doc = ast.get_docstring(node)
    if not doc:
        return None
    para = doc.strip().split("\n\n")[0]
    return " ".join(para.split()) or None


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _nested_defs(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Functions defined directly inside fn's body (any statement nesting, but not inside other defs)."""
    found, stack = [], list(fn.body)
    while stack:
        n = stack.pop(0)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.append(n)
        elif not isinstance(n, ast.ClassDef):
            stack[0:0] = list(ast.iter_child_nodes(n))
    return sorted(found, key=lambda d: d.lineno)


def _param_names(args: ast.arguments, drop_first: bool) -> list[str]:
    pos = [*args.posonlyargs, *args.args]
    if drop_first and pos and pos[0].arg in ("self", "cls"):
        pos = pos[1:]
    names = [a.arg for a in pos]
    if args.vararg:
        names.append("*" + args.vararg.arg)
    names += [a.arg for a in args.kwonlyargs]
    if args.kwarg:
        names.append("**" + args.kwarg.arg)
    return names


def _called_names(node) -> set[str]:
    out: set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            if isinstance(n.func, ast.Name):
                out.add(n.func.id)
            elif isinstance(n.func, ast.Attribute):
                out.add(n.func.attr)
    return out


def _imported(tree: ast.Module, dotted: str, is_pkg: bool) -> set[str]:
    out: set[str] = set()
    pkg_parts = dotted.split(".") if is_pkg else dotted.split(".")[:-1]
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            base = pkg_parts[: len(pkg_parts) - (n.level - 1)] if n.level else []
            mod = ".".join([*base, *([n.module] if n.module else [])])
            if mod:
                out.add(mod)
                out |= {f"{mod}.{a.name}" for a in n.names}
    return out


def _slice_source(node, lines: list[str]) -> tuple[str, int]:
    """Source of a def from its first decorator line through end_lineno, with the def's own indentation removed."""
    start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
    chunk = lines[start - 1: node.end_lineno]
    cut = node.col_offset
    out = []
    for ln in chunk:
        lead = len(ln) - len(ln.lstrip(" \t"))
        out.append(ln[min(lead, cut):] if ln.strip() else ln.lstrip(" \t"))
    return "\n".join(out), start


def _make_func(node, file: str, in_class: bool, lines: list[str], prefix: str = "") -> Func:
    args = copy.deepcopy(node.args)
    if in_class and args.args and args.args[0].arg in ("self", "cls") and not args.posonlyargs:
        args.args = args.args[1:]
    elif in_class and args.posonlyargs and args.posonlyargs[0].arg in ("self", "cls"):
        args.posonlyargs = args.posonlyargs[1:]
    ret = ast.unparse(node.returns) if node.returns is not None else None
    sig = f"{node.name}({ast.unparse(args)})" + (f" → {ret}" if ret else "")
    source, start_line = _slice_source(node, lines)
    fn = Func(node.name, _param_names(node.args, in_class), ret, sig, isinstance(node, ast.AsyncFunctionDef),
              file, node.lineno, _first_paragraph(node), calls=_called_names(node), source=source, start_line=start_line)
    for sub in _nested_defs(node):
        child = _make_func(sub, file, False, lines)
        fn.nested[sub.name] = child
        for k, v in child.nested.items():
            fn.nested[f"{sub.name}.{k}"] = v
    return fn


def _class_fields(node: ast.ClassDef, is_dataclass: bool, kind: str) -> list[str]:
    annotated = [f"{s.target.id}: {ast.unparse(s.annotation)}" for s in node.body
                 if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)]
    if is_dataclass or kind == "protocol" or annotated:
        return annotated
    for s in node.body:
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == "__init__":
            pos = [*s.args.posonlyargs, *s.args.args]
            pos = pos[1:] if pos and pos[0].arg in ("self", "cls") else pos
            out = [a.arg + (f": {ast.unparse(a.annotation)}" if a.annotation else "") for a in pos]
            out += [a.arg + (f": {ast.unparse(a.annotation)}" if a.annotation else "") for a in s.args.kwonlyargs]
            return out
    return []


def _make_class(node: ast.ClassDef, module: str, file: str, lines: list[str]) -> Cls:
    bases = [ast.unparse(b) for b in node.bases]
    is_protocol = any(b == "Protocol" or b.endswith(".Protocol") or b.startswith(("Protocol[", "typing.Protocol["))
                      for b in bases)
    is_dc = any(ast.unparse(d).split("(")[0].split(".")[-1] == "dataclass" for d in node.decorator_list)
    kind = "protocol" if is_protocol else "class"
    methods = [_make_func(s, file, True, lines) for s in node.body if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return Cls(node.name, module, file, node.lineno, kind, bases, methods, _class_fields(node, is_dc, kind),
               _first_paragraph(node))


def _dotted(pkg: str, rel: Path) -> str:
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join([pkg, *parts])


def parse_package(src: Path, package_name: str | None = None, files: Iterable[Path] | None = None) -> dict[str, Module]:
    """Parse the .py files under src (AST only). Returns modules keyed by dotted name, in path order.

    The package name (first part of every dotted name) defaults to src's folder name. `files` limits the scan
    to those paths (relative to src, or absolute below it); the default is every .py under src.
    """
    src = Path(src)
    pkg = package_name or src.name
    modules: dict[str, Module] = {}
    if files is None:
        paths = [p for p in src.rglob("*.py") if "__pycache__" not in p.parts]
    else:
        paths = [src / f for f in files]  # an absolute f replaces src
    for path in sorted(paths):
        rel = path.relative_to(src)
        text = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError as e:
            raise ValueError(f"cannot parse {rel.as_posix()}: {e}") from e
        dotted, file = _dotted(pkg, rel), rel.as_posix()
        lines = text.split("\n")
        funcs = [_make_func(n, file, False, lines) for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        classes = [_make_class(n, dotted, file, lines) for n in tree.body if isinstance(n, ast.ClassDef)]
        modules[dotted] = Module(dotted, file, funcs, classes, len(text.splitlines()),
                                 _imported(tree, dotted, path.name == "__init__.py"), _first_paragraph(tree))
    return modules


# --------------------------------------------------------------------------------------- overlay

@dataclass
class Overlay:
    components: list[dict]
    edges: list[dict]
    docs: dict[str, dict]
    ignore: list[str]
    page: dict
    title: str | None = None


def _need(d: dict, key: str, what: str, types=(int, float)):
    if key not in d or isinstance(d[key], bool) or not isinstance(d[key], types):
        raise ValueError(f"overlay {what}: missing or invalid {key!r}")
    return d[key]


def load_overlay(path_or_data) -> Overlay:
    if isinstance(path_or_data, dict):
        raw = path_or_data
    else:
        path = Path(path_or_data)
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise ValueError(f"overlay {path}: {e}") from e
    comps = raw.get("component", [])
    for i, c in enumerate(comps):
        what = f"component #{i + 1}"
        _need(c, "id", what, (str,))
        _need(c, "ref", what, (str,))
        for k in ("x", "y", "w"):
            _need(c, k, what)
    edges = raw.get("edge", [])
    for i, e in enumerate(edges):
        what = f"edge #{i + 1}"
        _need(e, "from", what, (str,))
        _need(e, "to", what, (str,))
        for k in ("from_side", "to_side"):
            if k in e and e[k] not in SIDES:
                raise ValueError(f"overlay {what}: {k} must be one of {', '.join(SIDES)}")
    title = raw.get("title")
    if title is not None and not isinstance(title, str):
        raise ValueError("overlay: 'title' must be a string")
    return Overlay(comps, edges, raw.get("docs", {}), list(raw.get("ignore", [])), raw.get("page", {}), title)


# ------------------------------------------------------------------------------- label / geometry

def _fit_label(fn: Func, max_chars: int, hint: str = "") -> str:
    """`run(resume) → Ret ·hint`, shortened to max_chars: drop the return type, then the hint, then params."""
    ret = fn.ret if fn.ret and fn.ret != "None" and len(fn.ret) < RET_MAX else None

    def build(params: list[str], with_ret: bool, with_hint: bool, ellipsis: bool = False) -> str:
        inner = ", ".join(params + (["…"] if ellipsis else []))
        return (f"{fn.name}({inner})" + (f" → {ret}" if with_ret and ret else "")
                + (f"  ·{hint}" if with_hint and hint else ""))

    for with_ret, with_hint in ((True, True), (False, True), (False, False)):
        s = build(fn.params, with_ret, with_hint)
        if len(s) <= max_chars:
            return s
    for n in range(len(fn.params) - 1, -1, -1):
        s = build(fn.params[:n], False, False, ellipsis=True)
        if len(s) <= max_chars:
            return s
    return build([], False, False, ellipsis=bool(fn.params))


def _fit_text(s: str, max_chars: int) -> str:
    return s if len(s) <= max_chars else s[: max(1, max_chars - 1)] + "…"


@dataclass
class Box:
    id: str
    x: float
    y: float
    w: float
    h: float

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2


def _auto_sides(a: Box, b: Box) -> tuple[str, str]:
    gx = max(b.x - (a.x + a.w), a.x - (b.x + b.w))
    gy = max(b.y - (a.y + a.h), a.y - (b.y + b.h))
    if gx > 0 or gy > 0:
        # side by side only when clearly so; diagonal neighbours connect top-to-bottom (diagrams read downwards)
        horizontal = gx > 0 and (gy <= 0 or gx > 2 * gy)
    else:
        horizontal = abs(b.cx - a.cx) >= abs(b.cy - a.cy)
    if horizontal:
        return ("right", "left") if b.cx >= a.cx else ("left", "right")
    return ("bottom", "top") if b.cy >= a.cy else ("top", "bottom")


def _anchor(box: Box, side: str, off: float) -> tuple[float, float]:
    if side == "top":
        return (box.x + off, box.y)
    if side == "bottom":
        return (box.x + off, box.y + box.h)
    if side == "left":
        return (box.x, box.y + off)
    return (box.x + box.w, box.y + off)


def _route(p, s1: str, q, s2: str, via: list | None) -> list[tuple[float, float]]:
    """Orthogonal polyline from p (leaving side s1) to q (entering side s2)."""
    h1, h2 = s1 in ("left", "right"), s2 in ("left", "right")
    if via:
        pts = [p, *[(float(v[0]), float(v[1])) for v in via], q]
        out = [pts[0]]
        horiz = h1
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            if a[0] != b[0] and a[1] != b[1]:
                first_horizontal = (not h2) if i == len(pts) - 2 else horiz
                out.append((b[0], a[1]) if first_horizontal else (a[0], b[1]))
                horiz = not first_horizontal
            else:
                horiz = a[1] == b[1]
            out.append(b)
    elif h1 and h2:
        if s1 != s2:
            mid = (p[0] + q[0]) / 2
            out = [p, (mid, p[1]), (mid, q[1]), q]
        else:
            edge = (max if s1 == "right" else min)(p[0], q[0]) + (MARGIN if s1 == "right" else -MARGIN)
            out = [p, (edge, p[1]), (edge, q[1]), q]
    elif not h1 and not h2:
        if s1 != s2:
            mid = (p[1] + q[1]) / 2
            out = [p, (p[0], mid), (q[0], mid), q]
        else:
            edge = (max if s1 == "bottom" else min)(p[1], q[1]) + (MARGIN if s1 == "bottom" else -MARGIN)
            out = [p, (p[0], edge), (q[0], edge), q]
    elif h1:
        out = [p, (q[0], p[1]), q]
    else:
        out = [p, (p[0], q[1]), q]
    return _simplify(out)


def _simplify(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Drop repeated and collinear points."""
    out: list[tuple[float, float]] = []
    for p in pts:
        if out and out[-1] == p:
            continue
        while len(out) >= 2 and ((out[-2][0] == out[-1][0] == p[0]) or (out[-2][1] == out[-1][1] == p[1])):
            out.pop()
        out.append(p)
    return out


def _num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:.1f}"


def _path_d(pts: list[tuple[float, float]]) -> str:
    return "M" + " L".join(f"{_num(x)},{_num(y)}" for x, y in pts)


# ---------------------------------------------------------------------------- obstacle-aware routing
#
# Every edge is routed on a sparse grid whose lines are the (inflated) edges of all boxes, the middles of the gaps
# between boxes and the anchor / waypoint coordinates. An A* search over (grid node, heading) finds the path that
# avoids every box except the edge's own two endpoints, with fewest bends first and shortest length second.
# Edges already routed are soft obstacles: lying on top of one costs extra, but is not forbidden.

CLEARANCE = 10          # arrows keep this far from every box that is not one of their endpoints
BEND_COST = 1000.0      # one bend outweighs any detour on a page this size, so bends are minimised first
OVERLAP_W, OVERLAP_SEP = 4.0, 6   # extra cost per px running within OVERLAP_SEP of a parallel, already routed segment
TIGHT_W = 0.4           # extra cost per px running within 2*CLEARANCE of a box: prefer the middle of a channel
STUBS = (CLEARANCE, 6, 3)         # first segment out of / into a box before the path may turn (shrinks when cramped)
_DIR = ((1, 0), (0, 1), (-1, 0), (0, -1))                      # right, down, left, up
_OUT = {"right": 0, "bottom": 1, "left": 2, "top": 3}          # heading when leaving a box through that side
_EPS = 1e-6

Rect = tuple[float, float, float, float]
Point = tuple[float, float]


def _rect(b: Box, margin: float = 0.0) -> Rect:
    return (b.x - margin, b.y - margin, b.x + b.w + margin, b.y + b.h + margin)


def _seg_hits(a: Point, b: Point, r: Rect) -> bool:
    """Does the axis-aligned segment a-b run through the open interior of r? Touching or grazing the border is fine."""
    x0, y0, x1, y1 = r
    if a[1] == b[1]:
        lo, hi = sorted((a[0], b[0]))
        return y0 + _EPS < a[1] < y1 - _EPS and max(lo, x0) < min(hi, x1) - _EPS
    lo, hi = sorted((a[1], b[1]))
    return x0 + _EPS < a[0] < x1 - _EPS and max(lo, y0) < min(hi, y1) - _EPS


def _in_rect(p: Point, r: Rect) -> bool:
    return r[0] + _EPS < p[0] < r[2] - _EPS and r[1] + _EPS < p[1] < r[3] - _EPS


def _overlap_penalty(a: Point, b: Point, routed: list[tuple[Point, Point]]) -> float:
    total = 0.0
    horiz = a[1] == b[1]
    lo, hi = sorted((a[0], b[0]) if horiz else (a[1], b[1]))
    for c, d in routed:
        if (c[1] == d[1]) != horiz:
            continue
        if abs((c[1] - a[1]) if horiz else (c[0] - a[0])) >= OVERLAP_SEP:
            continue
        clo, chi = sorted((c[0], d[0]) if horiz else (c[1], d[1]))
        total += max(0.0, min(hi, chi) - max(lo, clo))
    return total * OVERLAP_W


def _gap_mids(intervals: list[tuple[float, float]]) -> list[float]:
    """Middle of every free gap between the (merged) intervals: the natural channels between boxes."""
    mids, end = [], None
    for lo, hi in sorted(intervals):
        if end is not None and lo > end:
            mids.append((end + lo) / 2)
        end = hi if end is None else max(end, hi)
    return mids


def _search(start: Point, sdir: int | None, goal: Point, gdir: int | None, rects: list[Rect], tight: list[Rect],
            routed: list[tuple[Point, Point]], shifts: bool = False) -> tuple[list[Point], float] | None:
    """A* over grid nodes and headings from start to goal; sdir/gdir pin the heading at either end (None = free)."""
    if any(_in_rect(start, r) or _in_rect(goal, r) for r in rects):
        return None
    xs = {r[0] for r in rects} | {r[2] for r in rects} | {start[0], goal[0], (start[0] + goal[0]) / 2}
    ys = {r[1] for r in rects} | {r[3] for r in rects} | {start[1], goal[1], (start[1] + goal[1]) / 2}
    xs |= set(_gap_mids([(r[0], r[2]) for r in rects]))
    ys |= set(_gap_mids([(r[1], r[3]) for r in rects]))
    if shifts:  # side-step channels next to already routed segments
        for a, b in routed:
            if a[1] == b[1]:
                ys |= {a[1] - 2 * OVERLAP_SEP, a[1] + 2 * OVERLAP_SEP}
            else:
                xs |= {a[0] - 2 * OVERLAP_SEP, a[0] + 2 * OVERLAP_SEP}
    X, Y = sorted(xs), sorted(ys)
    xi, yi = {v: i for i, v in enumerate(X)}, {v: i for i, v in enumerate(Y)}
    gi, gj = xi[goal[0]], yi[goal[1]]
    step_memo: dict[tuple[int, int, int], float | None] = {}

    def step_cost(i: int, j: int, d: int) -> float | None:
        key = (i, j, d)
        if key not in step_memo:
            ni, nj = i + _DIR[d][0], j + _DIR[d][1]
            if not (0 <= ni < len(X) and 0 <= nj < len(Y)):
                step_memo[key] = None
            else:
                a, b = (X[i], Y[j]), (X[ni], Y[nj])
                if any(_seg_hits(a, b, r) for r in rects):
                    step_memo[key] = None
                else:
                    length = abs(a[0] - b[0]) + abs(a[1] - b[1])
                    step_memo[key] = length + _overlap_penalty(a, b, routed) \
                        + (TIGHT_W * length if any(_seg_hits(a, b, r) for r in tight) else 0.0)
        return step_memo[key]

    def h(i: int, j: int) -> float:
        return abs(X[i] - goal[0]) + abs(Y[j] - goal[1])

    si, sj = xi[start[0]], yi[start[1]]
    best: dict[tuple[int, int, int], float] = {}
    parent: dict[tuple[int, int, int], tuple[int, int, int] | None] = {}
    heap: list = []
    counter = 0
    for d in ([sdir] if sdir is not None else range(4)):
        best[(si, sj, d)] = 0.0
        parent[(si, sj, d)] = None
        heap.append((h(si, sj), counter, 0.0, si, sj, d, False))
        counter += 1
    heapq.heapify(heap)
    while heap:
        _, _, g, i, j, d, done = heapq.heappop(heap)
        if done:
            state, pts = (i, j, d), []
            while state is not None:
                pts.append((X[state[0]], Y[state[1]]))
                state = parent[state]
            return _simplify(pts[::-1]), g
        if g > best.get((i, j, d), float("inf")):
            continue
        if (i, j) == (gi, gj):
            total = g + (BEND_COST if gdir is not None and d != gdir else 0.0)
            heapq.heappush(heap, (total, counter, total, i, j, d, True))
            counter += 1
        for nd in (d, (d + 1) % 4, (d + 3) % 4):
            c = step_cost(i, j, nd)
            if c is None:
                continue
            ng = g + c + (BEND_COST if nd != d else 0.0)
            ni, nj = i + _DIR[nd][0], j + _DIR[nd][1]
            if ng < best.get((ni, nj, nd), float("inf")):
                best[(ni, nj, nd)] = ng
                parent[(ni, nj, nd)] = (i, j, d)
                heapq.heappush(heap, (ng + h(ni, nj), counter, ng, ni, nj, nd, False))
                counter += 1
    return None


def _bends(pts: list[Point]) -> int:
    return max(0, len(pts) - 2)


def _stubbed(p: Point, side: str, s: float) -> Point:
    dx, dy = _DIR[_OUT[side]]
    return (p[0] + dx * s, p[1] + dy * s)


def _route_one(fb: Box, tb: Box, s1: str, s2: str, p: Point, q: Point, via: list | None,
               others: list[Box], routed: list[tuple[Point, Point]]) -> tuple[list[Point], float] | None:
    """Best obstacle-free path between anchors p and q (leaving s1, entering s2), or None."""
    tight = [_rect(b, 2 * CLEARANCE) for b in (*others, fb, tb)]  # also keeps jogs away from their own boxes
    for stub in STUBS:
        rects = [_rect(b, CLEARANCE) for b in others] + [_rect(fb, stub), _rect(tb, stub)]
        pp, qq = _stubbed(p, s1, stub), _stubbed(q, s2, stub)
        if not any(_in_rect(pp, r) or _in_rect(qq, r) for r in rects):
            break
    else:
        return None
    chain: list[tuple[Point, int | None, int | None]] = []  # (start, start heading, end heading) per leg
    way = [pp, *[(float(v[0]), float(v[1])) for v in (via or [])], qq]
    for k in range(len(way) - 1):
        chain.append((way[k], _OUT[s1] if k == 0 else None, (_OUT[s2] + 2) % 4 if k == len(way) - 2 else None))
    pts: list[Point] = [p]
    cost = 0.0
    for k, (a, sd, gd) in enumerate(chain):
        soft = routed + _segments(pts)
        best = _search(a, sd, way[k + 1], gd, rects, tight, soft)
        if best is None:
            return None
        if _overlap_penalty_path(best[0], soft) > 0:  # lies on another edge: try again with side-step channels
            alt = _search(a, sd, way[k + 1], gd, rects, tight, soft, shifts=True)
            if alt is not None and alt[1] < best[1] - _EPS:
                best = alt
        pts += best[0]
        cost += best[1]
    pts.append(q)
    return _simplify(pts), cost


def _segments(pts: list[Point]) -> list[tuple[Point, Point]]:
    return list(zip(pts, pts[1:]))


def _overlap_penalty_path(pts: list[Point], routed: list[tuple[Point, Point]]) -> float:
    return sum(_overlap_penalty(a, b, routed) for a, b in zip(pts, pts[1:]) if a != b)


def _label_rect(text: str, lx: float, ly: float, anchor: str) -> Rect:
    width = 6 * len(text)  # rough extent of 11px sans text
    left = lx - (width / 2 if anchor == "middle" else width if anchor == "end" else 0)
    return (left - 2, ly - 13, left + width + 2, ly + 5)


def _label_options(pts: list[Point], has2: bool):
    """Candidate label positions: along the longest segments first, beside the line, then on the other side of it."""
    segs = sorted((s for s in _segments(pts) if s[0] != s[1]),
                  key=lambda s: -(abs(s[0][0] - s[1][0]) + abs(s[0][1] - s[1][1])))
    for t in (0.5, 0.25, 0.75):
        for a, b in segs:
            mx, my = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
            if a[1] == b[1]:
                yield {"lx": mx, "ly": a[1] - 8, "anchor": "middle", **({"ly2": a[1] + 18} if has2 else {})}
                yield {"lx": mx, "ly": a[1] + 18, "anchor": "middle", **({"ly2": a[1] + 32} if has2 else {})}
            else:
                yield {"lx": a[0] + 10, "ly": my - (4 if has2 else 0), "anchor": "start",
                       **({"ly2": my + 10} if has2 else {})}
                yield {"lx": a[0] - 10, "ly": my - (4 if has2 else 0), "anchor": "end",
                       **({"ly2": my + 10} if has2 else {})}


def _label_pos(pts: list[Point], has2: bool, label: str = "", label2: str = "", boxes: list[Box] | None = None) -> dict:
    """Place labels beside the longest segment (above a horizontal one, right of a vertical one), clear of boxes."""
    first = None
    for pos in _label_options(pts, has2):
        first = first or pos
        rects = [_label_rect(label, pos["lx"], pos["ly"], pos["anchor"])] if label else []
        if label2:
            rects.append(_label_rect(label2, pos["lx"], pos.get("ly2", pos["ly"]), pos["anchor"]))
        if not any(r[0] < b.x + b.w and b.x < r[2] and r[1] < b.y + b.h and b.y < r[3] for r in rects for b in boxes or []):
            return pos
    return first or {"lx": pts[0][0], "ly": pts[0][1] - 8, "anchor": "middle"}


def _crossings(pts: list[Point], others: list[Box]) -> list[tuple[Box, bool]]:
    """Boxes the path runs through (True) or comes closer to than CLEARANCE (False), in box order."""
    out = []
    for b in others:
        inner, outer = _rect(b), _rect(b, CLEARANCE)
        if any(_seg_hits(x, y, inner) for x, y in zip(pts, pts[1:])):
            out.append((b, True))
        elif any(_seg_hits(x, y, outer) for x, y in zip(pts, pts[1:])):
            out.append((b, False))
    return out


def _route_edges(raw: list[dict], boxes: dict[str, Box], names: dict[str, str] | None = None
                 ) -> tuple[list[dict], list[str]]:
    """Choose sides, spread endpoints that share a side, route around the other boxes, and place labels.

    Returns the edges (in input order) and the problems: edges that still touch a box that is not their endpoint."""
    names = names or {}
    sides = []
    for e in raw:
        auto = _auto_sides(boxes[e["from"]], boxes[e["to"]])
        sides.append((e.get("from_side", auto[0]), e.get("to_side", auto[1])))

    # endpoints without an explicit offset that share (box, side) are spread evenly along that side
    groups: dict[tuple[str, str], list[tuple[float, int, str]]] = {}
    for i, e in enumerate(raw):
        for end, other, side in (("from", "to", sides[i][0]), ("to", "from", sides[i][1])):
            if f"{end}_at" in e:
                continue
            ob = boxes[e[other]]
            groups.setdefault((e[end], side), []).append(((ob.cx if side in ("top", "bottom") else ob.cy), i, end))
    offsets: dict[tuple[int, str], float] = {}
    for (cid, side), items in groups.items():
        length = boxes[cid].w if side in ("top", "bottom") else boxes[cid].h
        for k, (_, i, end) in enumerate(sorted(items)):
            offsets[(i, end)] = round(length * (k + 1) / (len(items) + 1))

    def anchor_at(i: int, end: str, side: str, auto_side: str, used: dict) -> float:
        e, box = raw[i], boxes[raw[i][end]]
        if f"{end}_at" in e:
            return e[f"{end}_at"]
        if side == auto_side:
            return offsets[(i, end)]
        length = box.w if side in ("top", "bottom") else box.h
        taken = used.get((box.id, side), [])
        for frac in (0.5, 0.25, 0.75, 0.125, 0.875):  # an alternative side: first free slot
            if all(abs(length * frac - t) > 12 for t in taken):
                return round(length * frac)
        return round(length / 2)

    used: dict[tuple[str, str], list[float]] = {}
    for (cid, side), items in groups.items():
        used[(cid, side)] = [offsets[(i, end)] for _, i, end in items]
    for i, e in enumerate(raw):
        for end in ("from", "to"):
            if f"{end}_at" in e:
                used.setdefault((e[end], sides[i][0 if end == "from" else 1]), []).append(e[f"{end}_at"])

    # route the hand-placed edges first, then short before long, so long ones bend around what is already there
    order = sorted(range(len(raw)), key=lambda i: (
        0 if any(k in raw[i] for k in ("via", "from_side", "to_side")) else 1,
        abs(boxes[raw[i]["from"]].cx - boxes[raw[i]["to"]].cx) + abs(boxes[raw[i]["from"]].cy - boxes[raw[i]["to"]].cy), i))
    routed: list[tuple[Point, Point]] = []
    paths: dict[int, list[Point]] = {}
    problems: list[str] = []
    for i in order:
        e = raw[i]
        fb, tb = boxes[e["from"]], boxes[e["to"]]
        others = [b for b in boxes.values() if b is not fb and b is not tb]
        auto = sides[i]
        combos = [auto]
        for s1 in ([e["from_side"]] if "from_side" in e else SIDES):
            for s2 in ([e["to_side"]] if "to_side" in e else SIDES):
                if (s1, s2) != auto:
                    combos.append((s1, s2))
        cands = []  # (bends, cost, points, from side, to side, from offset, to offset)
        for n, (s1, s2) in enumerate(combos):
            if n == 1 and cands and _bends(cands[0][2]) <= 2:
                break  # the preferred sides gave a tidy route; only look at other sides when it did not
            op, oq = anchor_at(i, "from", s1, auto[0], used), anchor_at(i, "to", s2, auto[1], used)
            r = _route_one(fb, tb, s1, s2, _anchor(fb, s1, op), _anchor(tb, s2, oq), e.get("via"), others, routed)
            if r is not None:
                cands.append((_bends(r[0]), r[1], r[0], s1, s2, op, oq))
        if cands:
            _, _, pts, s1, s2, op, oq = min(cands, key=lambda c: (c[0], c[1]))
            used.setdefault((e["from"], s1), []).append(op)
            used.setdefault((e["to"], s2), []).append(oq)
        else:  # no clean route exists: draw the plain elbow and let the report flag it
            s1, s2 = auto
            p = _anchor(fb, s1, anchor_at(i, "from", s1, auto[0], used))
            q = _anchor(tb, s2, anchor_at(i, "to", s2, auto[1], used))
            pts = _route(p, s1, q, s2, e.get("via"))
        paths[i] = pts
        routed += _segments(pts)
        for b, through in _crossings(pts, others):
            what = "crosses" if through else f"passes within {CLEARANCE}px of"
            problems.append(f"edge {e['from']} -> {e['to']} {what} {names.get(b.id, b.id)}")

    out = []
    for i, e in enumerate(raw):
        pts = paths[i]
        d = {"from": e["from"], "to": e["to"], "d": _path_d(pts), "hot": bool(e.get("hot")),
             "realize": bool(e.get("realize")), "points": pts}
        label, label2 = e.get("label"), e.get("label2")
        if label or label2:
            if not label:  # only label2: treat it as the label
                label, label2 = label2, None
            pos = _label_pos(pts, bool(label and label2), label, label2 or "", list(boxes.values()))
            d["label"] = label
            if label2:
                d["label2"] = label2
            d.update(pos)
        out.append(d)
    return out, problems


# ----------------------------------------------------------------------------------- the atlas

@dataclass
class Report:
    components: int = 0
    methods: int = 0
    undocumented: int = 0
    auto_placed: list[dict] = field(default_factory=list)  # {"ref", "id", "x", "y", "w", "near"} per auto-placed component
    dangling: list[str] = field(default_factory=list)
    crossings: list[str] = field(default_factory=list)  # arrows that touch a box that is not their endpoint
    stale: bool | None = None  # only set by check()
    overlay: str = "the overlay"  # how report messages refer to the overlay file

    def status(self) -> str:
        parts = [f"{self.components} components", f"{self.methods} methods"]
        if self.undocumented:
            parts.append(f"{self.undocumented} undocumented")
        return " · ".join(parts)

    def format(self) -> str:
        lines = [f"atlas: {self.status()}"]
        for a in self.auto_placed:
            lines += [f"auto-placed (pin in {self.overlay} to fix the spot): {a['ref']} at x={_num(a['x'])}, y={_num(a['y'])}",
                      "  [[component]]", f"  id = \"{a['id']}\"", f"  ref = \"{a['ref']}\"",
                      f"  x = {_num(a['x'])}", f"  y = {_num(a['y'])}", f"  w = {_num(a['w'])}"]
            if a["near"]:
                lines.append(f"  # placed near {a['near']}")
        if self.dangling:
            lines.append(f"dangling overlay entries ({len(self.dangling)}):")
            lines += [f"  - {d}" for d in self.dangling]
        if self.crossings:
            lines.append(f"arrow routing problems ({len(self.crossings)}; move boxes or add `via` in {self.overlay}):")
            lines += [f"  - {c}" for c in self.crossings]
        return "\n".join(lines)


@dataclass
class Atlas:
    data: dict
    report: Report
    title: str = "Code Atlas"


def _ignored(ref: str, patterns: list[str]) -> bool:
    mod = ref.split(":")[0]
    return ref in patterns or (":" in ref and f"{mod}:*" in patterns)


def _member_pool(entity: Cls | Module, modules: dict[str, Module], extras: list[str], dangling: list[str],
                 cid: str) -> dict[str, tuple[Func, str]]:
    """Everything a component could show: its own methods/functions, then extra_members."""
    own = entity.methods if isinstance(entity, Cls) else entity.functions
    pool: dict[str, tuple[Func, str]] = {f.name: (f, "") for f in own}
    for ex in extras:
        if ":" in ex:  # "pkg.engine:_validate" — a top-level function of another module
            mod, _, fname = ex.partition(":")
            fn = next((f for f in modules[mod].functions if f.name == fname), None) if mod in modules else None
            if fn is None:
                dangling.append(f"component {cid!r}: extra_members {ex!r} not found in code")
            else:
                pool[fname] = (fn, "module")
        else:  # "_run_agent.call_read" — a function nested in one of the component's own members
            outer, _, rest = ex.partition(".")
            fn = pool[outer][0].nested.get(rest) if outer in pool and rest else None
            if fn is None:
                dangling.append(f"component {cid!r}: extra_members {ex!r} not found in code")
            else:
                pool[ex] = (fn, "closure")
    return pool


def build_atlas(src: Path, overlay, package_name: str | None = None, title: str | None = None,
                source_label: str | None = None, files: Iterable[Path] | None = None) -> Atlas:
    """Parse the package at src, apply the overlay (a path or an already-parsed dict), and build the page data and drift report.

    package_name overrides the name inferred from src's folder; title overrides the overlay's `title` (default
    "<package> Code Atlas"); source_label is the path shown under the title (default: the package name);
    files limits the scan to those .py files (see parse_package).
    """
    src = Path(src)
    pkg = package_name or src.name
    modules = parse_package(src, pkg, files)
    ov = load_overlay(overlay)
    classes = {c.ref: c for m in modules.values() for c in m.classes}
    dangling: list[str] = []

    # ---- placed components
    comps: list[dict] = []          # JSON-ready component dicts, overlay order
    pools: dict[str, dict[str, tuple[Func, str]]] = {}
    names: dict[str, str] = {}      # component id -> entity name used in docs keys ("Engine", "record")
    entity_of: dict[str, Cls | Module] = {}
    placed_refs: set[str] = set()
    seen_ids: set[str] = set()
    for c in ov.components:
        cid, ref = c["id"], c["ref"]
        if cid in seen_ids:
            raise ValueError(f"overlay: duplicate component id {cid!r}")
        seen_ids.add(cid)
        entity: Cls | Module | None = classes.get(ref) if ":" in ref else modules.get(ref)
        if entity is None:
            dangling.append(f"component {cid!r}: ref {ref!r} not found in code")
            continue
        placed_refs.add(ref)
        entity_of[cid] = entity
        pool = _member_pool(entity, modules, list(c.get("extra_members", [])), dangling, cid)
        pools[cid] = pool
        names[cid] = entity.name if isinstance(entity, Cls) else entity.dotted.rsplit(".", 1)[-1]
        order = list(pool)
        if "members" in c:
            order = []
            for m in c["members"]:
                if m in pool:
                    order.append(m)
                else:
                    dangling.append(f"component {cid!r}: member {m!r} not found in code")
        for m in c.get("hide", []):
            if m not in pool:
                dangling.append(f"component {cid!r}: hide {m!r} not found in code")
        order = [m for m in order if m not in set(c.get("hide", []))]
        comps.append(_component_json(
            cid, c.get("label") or names[cid], entity, c, order, pool,
            cols=int(c.get("cols", 1)), show_fields=bool(c.get("show_fields"))))

    # ---- auto-placed: in code, neither in the overlay nor ignored
    auto_entities: list[Cls | Module] = []
    for m in modules.values():
        if m.functions and m.dotted not in placed_refs and not _ignored(m.dotted, ov.ignore):
            auto_entities.append(m)
        for cl in m.classes:
            if cl.ref not in placed_refs and not _ignored(cl.ref, ov.ignore):
                auto_entities.append(cl)
    for pat in ov.ignore:
        mod = pat[:-2] if pat.endswith(":*") else pat.split(":")[0]
        if mod not in modules or (":" in pat and not pat.endswith(":*") and pat not in classes):
            dangling.append(f"ignore {pat!r} not found in code")
    auto_placed: list[dict] = []
    used_ids = set(seen_ids)
    obstacles = [Box(c["id"], c["x"], c["y"], c["w"], c["h"]) for c in comps]
    for ent in sorted(auto_entities, key=_entity_ref):
        ref = _entity_ref(ent)
        cid = _auto_id(ent, used_ids)
        used_ids.add(cid)
        pool = _member_pool(ent, modules, [], [], cid)
        names[cid] = ent.name if isinstance(ent, Cls) else ent.dotted.rsplit(".", 1)[-1]
        near_ids, why = _related(ent, entity_of, modules, {c["id"]: c["kind"] for c in comps})
        cdict = _component_json(cid, names[cid], ent, {"x": 0, "y": 0, "w": _auto_width(ent, pool, names[cid])},
                                list(pool), pool, cols=1, show_fields=isinstance(ent, Cls))
        cdict["x"], cdict["y"] = _auto_slot(cdict["w"], cdict["h"], obstacles, [b for b in obstacles if b.id in near_ids])
        obstacles.append(Box(cid, cdict["x"], cdict["y"], cdict["w"], cdict["h"]))
        entity_of[cid], pools[cid] = ent, pool
        comps.append(cdict)
        auto_placed.append({"ref": ref, "id": cid, "x": cdict["x"], "y": cdict["y"], "w": cdict["w"],
                            "near": ", ".join(names[i] for i in sorted(near_ids)[:6]) + (f" ({why})" if near_ids else "")})

    # ---- boxes, edges
    boxes = {c["id"]: Box(c["id"], c["x"], c["y"], c["w"], c["h"]) for c in comps}
    raw_edges: list[dict] = []
    derived = _derive_realize(comps, entity_of)
    by_id = {c["id"]: c for c in comps}
    for impl, proto in derived:
        by_id[impl]["implements"].append(by_id[proto]["name"])
        by_id[proto]["implementedBy"].append(by_id[impl]["name"])
    overlay_realize = {(e["from"], e["to"]): e for e in ov.edges if e.get("realize")}
    for e in ov.edges:
        if e["from"] == e["to"]:
            dangling.append(f"edge {e['from']!r} → {e['to']!r}: endpoints are the same component")
            continue
        bad = [x for x in (e["from"], e["to"]) if x not in seen_ids]
        if bad:
            dangling.append(f"edge {e['from']!r} → {e['to']!r}: unknown component id {bad[0]!r}")
            continue
        if any(x not in boxes for x in (e["from"], e["to"])):
            continue  # endpoint component is itself dangling (already reported)
        if e.get("realize") and (e["from"], e["to"]) not in derived:
            dangling.append(f"edge {e['from']!r} → {e['to']!r}: marked realize but code does not show it")
            continue
        if e.get("realize"):
            continue  # merged below with the derived edge
        raw_edges.append(e)
    for pair in derived:
        raw_edges.append({**overlay_realize.get(pair, {}), "from": pair[0], "to": pair[1], "realize": True})

    # ---- docs: overlay fallbacks
    _apply_docs(comps, ov.docs, names)
    all_comp_members = {(names[c["id"]], m["name"]) for c in comps for m in c["members"]}
    all_comp_members |= {(cid, m) for cid, pool in pools.items() for m in pool}
    all_comp_members |= {(names[cid], m) for cid, pool in pools.items() for m in pool}
    for key in ov.docs:
        if not _doc_key_exists(key, all_comp_members, modules, classes):
            dangling.append(f"docs key {key!r}: no such member in code")

    # ---- routing and bounds
    main_boxes = list(boxes.values())
    edges, crossings = _route_edges(raw_edges, boxes, {c["id"]: c["name"] for c in comps})
    xs = [b.x for b in main_boxes] + [b.x + b.w for b in main_boxes]
    ys = [b.y for b in main_boxes] + [b.y + b.h for b in main_boxes]
    for e in edges:
        xs += [p[0] for p in e["points"]]
        ys += [p[1] for p in e["points"]]
        e.pop("points")
        for text, key in ((e.get("label"), "ly"), (e.get("label2"), "ly2")):
            if text:  # rough label extent (11px sans), so labels never fall outside the viewBox
                width = 6 * len(text)
                left = e["lx"] - (width / 2 if e["anchor"] == "middle" else 0)
                xs += [left, left + width]
                ys += [e[key] - 11, e[key] + 3]
    x0, y0 = (min(xs) - MARGIN, min(ys) - MARGIN) if xs else (0, 0)
    view_box = [_int(x0), _int(y0), _int((max(xs) + MARGIN) - x0) if xs else 800,
                _int((max(ys) + MARGIN) - y0) if ys else 400]

    # ---- default doc target
    default = None
    if ov.page.get("default"):
        default = _find_member_key(comps, ov.page["default"], names)
        if default is None:
            dangling.append(f"page default {ov.page['default']!r}: no such member on the diagram")

    placed_members = [m for c in comps for m in c["members"]]
    report = Report(components=len(comps), methods=len(placed_members),
                    undocumented=sum(1 for m in placed_members if not m["doc"]) + sum(1 for c in comps if not c["doc"]),
                    auto_placed=auto_placed,
                    dangling=dangling, crossings=crossings)
    data = {
        "package": pkg,
        "source": source_label or pkg,
        "lines": sum(m.lines for m in modules.values()),
        "viewBox": view_box,
        "components": comps,
        "edges": edges,
        "status": report.status(),
        "dangling": dangling + crossings,  # the page lists both under one heading
        "page": {"lede": ov.page.get("lede"), "caption": ov.page.get("caption"), "default": default},
    }
    return Atlas(data, report, title or ov.title or f"{pkg} Code Atlas")


def _entity_ref(ent: Cls | Module) -> str:
    return ent.ref if isinstance(ent, Cls) else ent.dotted


def _auto_id(ent: Cls | Module, used: set[str]) -> str:
    """Id for an auto-placed component: the module's last part / the lower-cased class name, else derived from the ref."""
    base = ent.name.lower() if isinstance(ent, Cls) else ent.dotted.rsplit(".", 1)[-1]
    cid = base if base not in used else _entity_ref(ent).replace(":", ".").replace(".", "_").lower()
    n, out = 2, cid
    while out in used:
        out, n = f"{cid}{n}", n + 1
    return out


def _auto_width(ent: Cls | Module, pool: dict[str, tuple[Func, str]], name: str) -> int:
    """Wide enough for the longest member label (and the header), in steps of 10, within AUTO_MIN_W..AUTO_MAX_W."""
    longest = max((len(_fit_label(fn, 10 ** 6, hint)) for fn, hint in pool.values()), default=0)
    need = longest * MONO_ROW_CHAR_W + 27
    head = 24 + 7.5 * (len(name) + (9 if isinstance(ent, Module) else 0)) + (70 if isinstance(ent, Cls) and ent.kind == "protocol" else 0)
    return int(min(AUTO_MAX_W, max(AUTO_MIN_W, math.ceil(max(need, head) / 10) * 10)))


def _own_names(ent: Cls | Module) -> set[str]:
    own = ent.methods if isinstance(ent, Cls) else ent.functions
    return {f.name for f in own if not _is_dunder(f.name)} | ({ent.name} if isinstance(ent, Cls) else set())


def _own_calls(ent: Cls | Module) -> set[str]:
    own = ent.methods if isinstance(ent, Cls) else ent.functions
    return set().union(*(f.calls for f in own)) if own else set()


def _module_name(ent: Cls | Module) -> str:
    return ent.module if isinstance(ent, Cls) else ent.dotted


def _related(ent: Cls | Module, others: dict[str, Cls | Module], modules: dict[str, Module],
             kinds: dict[str, str]) -> tuple[set[str], str]:
    """Ids of the placed components `ent` belongs with, and why. In order: call relations (a name `ent` calls is a
    member of the other, or the reverse; those whose module also imports the other win), then the same package
    folder, then the same kind. Nothing at all: no ids (the slot search then looks at the whole diagram)."""
    mine, my_calls, my_mod = _own_names(ent), _own_calls(ent), _module_name(ent)
    linked: set[str] = set()
    loose: set[str] = set()
    for oid, o in others.items():
        if not (my_calls & _own_names(o) or _own_calls(o) & mine):
            continue
        om = _module_name(o)
        if om == my_mod or om in modules[my_mod].imports or my_mod in modules[om].imports:
            linked.add(oid)
        else:
            loose.add(oid)
    if linked or loose:
        return linked or loose, "calls"
    pkg = my_mod.rpartition(".")[0]
    same_pkg = {oid for oid, o in others.items() if _module_name(o).rpartition(".")[0] == pkg}
    if same_pkg:
        return same_pkg, "same package"
    kind = "module" if isinstance(ent, Module) else ent.kind
    same_kind = {oid for oid in others if kinds.get(oid) == kind}
    return same_kind, "same kind"


def _auto_slot(w: float, h: float, boxes: list[Box], related: list[Box]) -> tuple[float, float]:
    """A free slot for a w x h box: at least 2*CLEARANCE from every box, on the grid the boxes already form
    (a row's top y, a column's x, right of a box, under a box, or a new row below everything), closest to
    the related boxes' centroid. Ties break by y, then x."""
    gap = 2 * CLEARANCE
    if not boxes:
        return (MARGIN, MARGIN)
    anchor = related or boxes
    gx, gy = sum(b.cx for b in anchor) / len(anchor), sum(b.cy for b in anchor) / len(anchor)
    tops, rel_tops = {b.y for b in boxes}, {b.y for b in related}
    lefts = {b.x for b in boxes}
    rights = {b.x + b.w + gap for b in boxes}
    bottom = max(b.y + b.h for b in boxes) + AUTO_ROW_GAP
    cands = [(x, y, 0) for y in tops for x in lefts | rights]
    cands += [(x, y, 1) for x in lefts for y in {b.y + b.h + gap for b in boxes} | {bottom}]

    def free(x: float, y: float) -> bool:
        return not any(x < b.x + b.w + gap and b.x < x + w + gap and y < b.y + b.h + gap and b.y < y + h + gap for b in boxes)

    best = None
    for x, y, kind in cands:
        if not free(x, y):
            continue
        cost = math.hypot(x + w / 2 - gx, y + h / 2 - gy) + (0 if y in rel_tops else 60 if y in tops else 120) + 30 * kind
        key = (round(cost, 3), y, x)
        if best is None or key < best:
            best = key
    return (best[2], best[1])


def _int(v: float) -> int | float:
    return int(v) if float(v).is_integer() else round(v, 1)


def _component_json(cid: str, label: str, entity: Cls | Module, c: dict, order: list[str],
                    pool: dict[str, tuple[Func, str]], cols: int, show_fields: bool) -> dict:
    w = c["w"]
    cols = max(1, cols)
    col_w = (w - 12) / cols
    max_chars = max(8, int((col_w - 14) // MONO_ROW_CHAR_W))
    members = []
    for name in order:
        fn, hint = pool[name]
        members.append({
            "k": f"{cid}:{name}", "name": name, "label": _fit_label(fn, max_chars, hint), "sig": fn.sig,
            "async": fn.is_async, "file": fn.file, "line": fn.line, "start_line": fn.start_line, "source": fn.source,
            "doc": fn.doc, "doc_src": "code" if fn.doc else None, "notes": [],
        })
    fields = []
    if show_fields and isinstance(entity, Cls):
        fmax = max(8, int((w - 24) // MONO_FIELD_CHAR_W))
        fields = [_fit_text(f, fmax) for f in entity.fields]
    fields_h = len(fields) * FIELD_ROW_H + FIELD_PAD if fields else 0
    n_rows = -(-len(members) // cols)
    return {
        "id": cid, "key": f"{cid}#", "name": label, "kind": ("module" if isinstance(entity, Module) else entity.kind),
        "doc": entity.doc, "doc_src": "code" if entity.doc else None, "notes": [],
        "bases": list(entity.bases) if isinstance(entity, Cls) else [],
        "line": entity.line if isinstance(entity, Cls) else 1, "implements": [], "implementedBy": [],
        "file": f"{entity.file}:{entity.line}" if isinstance(entity, Cls) else entity.file,
        "x": c["x"], "y": c["y"], "w": w, "h": HEAD_H + fields_h + n_rows * ROW_H + BOX_PAD,
        "cols": cols, "fields": fields, "fieldsH": fields_h, "members": members,
    }


def _apply_docs(comps: list[dict], docs: dict[str, dict], names: dict[str, str]) -> None:
    """Fill components and members that have no docstring from the overlay [docs] table (docstrings always win)."""
    for c in comps:
        if not c["doc"]:
            entry = docs.get(names[c["id"]]) or docs.get(c["id"])
            if entry and isinstance(entry, dict) and entry.get("text"):
                c["doc"], c["doc_src"] = entry["text"], "overlay"
                c["notes"] = [str(n) for n in entry.get("notes", [])]
        for m in c["members"]:
            if m["doc"]:
                continue
            entry = docs.get(f"{names[c['id']]}.{m['name']}") or docs.get(f"{c['id']}.{m['name']}")
            if entry and isinstance(entry, dict) and entry.get("text"):
                m["doc"], m["doc_src"] = entry["text"], "overlay"
                m["notes"] = [str(n) for n in entry.get("notes", [])]


def _find_member_key(comps: list[dict], key: str, names: dict[str, str]) -> str | None:
    for c in comps:
        for m in c["members"]:
            if key in (f"{names[c['id']]}.{m['name']}", f"{c['id']}.{m['name']}"):
                return m["k"]
    return None


def _doc_key_exists(key: str, comp_members: set[tuple[str, str]], modules: dict[str, Module],
                    classes: dict[str, Cls]) -> bool:
    owner, _, path = key.partition(".")
    if not path:  # a component: [docs."Name"]
        return any(c.name == owner for c in classes.values()) or any(m.dotted.rsplit(".", 1)[-1] == owner for m in modules.values())
    if (owner, path) in comp_members:
        return True
    root, _, rest = path.partition(".")
    for cl in classes.values():
        if cl.name == owner:
            fn = next((m for m in cl.methods if m.name == root), None)
            if fn and (not rest or rest in fn.nested):
                return True
    for m in modules.values():
        if m.dotted.rsplit(".", 1)[-1] == owner:
            fn = next((f for f in m.functions if f.name == root), None)
            if fn and (not rest or rest in fn.nested):
                return True
    return False


def _derive_realize(comps: list[dict], entity_of: dict[str, Cls | Module]) -> list[tuple[str, str]]:
    """(implementer id, protocol id) for placed pairs where the class defines every method the protocol declares."""
    out = []
    protocols = [(c["id"], entity_of[c["id"]]) for c in comps
                 if isinstance(entity_of[c["id"]], Cls) and entity_of[c["id"]].kind == "protocol"]
    for pid, proto in protocols:
        need = {m.name for m in proto.methods if not _is_dunder(m.name)}
        if not need:
            continue
        for c in comps:
            impl = entity_of[c["id"]]
            if c["id"] != pid and isinstance(impl, Cls) and impl.kind != "protocol" \
                    and need <= {m.name for m in impl.methods}:
                out.append((c["id"], pid))
    return out


# ------------------------------------------------------------------------------------------ render

def embed_json(data: dict) -> str:
    """JSON safe to place inside <script type="application/json">: no raw <, >, & or line separators."""
    s = json.dumps(data, ensure_ascii=False)
    return (s.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
             .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def render_atlas(atlas: Atlas) -> str:
    """Fill template.html: the HTML-escaped title and the atlas data as an escaped JSON blob."""
    page = TEMPLATE.read_text(encoding="utf-8")
    fill = {"__TITLE__": html.escape(atlas.title), "__DATA__": embed_json(atlas.data)}
    return re.sub(r"__TITLE__|__DATA__", lambda m: fill[m.group(0)], page)  # one pass: filled text is never rescanned
