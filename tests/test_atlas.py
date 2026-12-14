import json
import re
from pathlib import Path

import pytest

from code_atlas.atlas import (CLEARANCE, Box, _label_rect, _rect, _route, _seg_hits, build_atlas, embed_json,
                              load_overlay, parse_package, render_atlas)
from code_atlas.cli import main

ENGINE_SRC = '''\
from typing import Protocol


class Greeter(Protocol):
    """A thing that greets."""

    def greet(self, name: str) -> str: ...
    def bye(self) -> None: ...


class Hello:
    """Says hello."""

    def __init__(self, loud: bool = False, tag: str = "x"):
        self.loud = loud

    def greet(self, name: str, times: int = 1) -> str:
        """Greet someone.

        Second paragraph, not shown.
        """
        def inner(x):
            return x
        return inner(name)

    async def bye(self) -> None:
        pass

    def _private(self, a, *rest, key=1, **kw) -> "VeryLongReturnTypeName":
        pass


class Partial:
    def greet(self, name):
        pass


def helper(a, b):
    """Helper doc."""
'''

OTHER_SRC = '''\
class Orphan:
    pass


def util():
    pass
'''

OVERLAY = '''\
[[component]]
id = "greeter"
ref = "fake.engine:Greeter"
x = 20
y = 20
w = 300

[[component]]
id = "hello"
ref = "fake.engine:Hello"
x = 20
y = 200
w = 300
show_fields = true
extra_members = ["greet.inner"]

[[component]]
id = "helpers"
ref = "fake.engine"
x = 400
y = 20
w = 200

[[edge]]
from = "hello"
to = "helpers"
label = "uses"

[docs."Hello._private"]
text = "Overlay text for the private method."
notes = ["note one"]

[docs."Hello.greet"]
text = "Overlay text that must lose to the docstring."

ignore = ["fake.other", "fake.other:*", "fake.engine:Partial"]
'''

NOTHING_IGNORED = OVERLAY.replace('ignore = ["fake.other", "fake.other:*", "fake.engine:Partial"]', "ignore = []")

EXTRA_SRC = '''\
"""Extra things.

Second paragraph, not shown.
"""
from fake.engine import helper


class Caller:
    def go(self):
        return helper(1, 2)
'''


@pytest.fixture
def pkg(tmp_path):
    src = tmp_path / "fake"
    src.mkdir()
    (src / "__init__.py").write_text("")
    (src / "engine.py").write_text(ENGINE_SRC)
    (src / "other.py").write_text(OTHER_SRC)
    return src


def write_overlay(tmp_path, text=OVERLAY) -> Path:
    p = tmp_path / "atlas.toml"
    # a top-level `ignore` key must precede the first table header in TOML
    ignore = re.search(r"^ignore = .*$", text, re.M)
    if ignore:
        text = ignore.group(0) + "\n" + text.replace(ignore.group(0), "")
    p.write_text(text)
    return p


def comp(atlas, cid):
    return next(c for c in atlas.data["components"] if c["id"] == cid)


def member(atlas, cid, name):
    return next(m for m in comp(atlas, cid)["members"] if m["name"] == name)


def test_methods_signatures_lines(pkg, tmp_path):
    atlas = build_atlas(pkg, write_overlay(tmp_path))
    hello = comp(atlas, "hello")
    assert [m["name"] for m in hello["members"]] == ["__init__", "greet", "bye", "_private", "greet.inner"]
    greet = member(atlas, "hello", "greet")
    assert greet["sig"] == "greet(name: str, times: int=1) → str"
    assert greet["label"] == "greet(name, times) → str"
    assert greet["file"] == "engine.py"
    assert greet["line"] == ENGINE_SRC.splitlines().index("    def greet(self, name: str, times: int = 1) -> str:") + 1
    assert greet["doc"] == "Greet someone."  # first paragraph only
    assert greet["async"] is False and member(atlas, "hello", "bye")["async"] is True
    # private methods are included; long return annotations are not shown in the label
    priv = member(atlas, "hello", "_private")
    assert priv["label"] == "_private(a, *rest, key, **kw)"
    assert priv["sig"].startswith("_private(a, *rest, key=1, **kw)")
    # nested function reachable through extra_members
    inner = member(atlas, "hello", "greet.inner")
    assert inner["label"].endswith("·closure") and inner["sig"] == "inner(x)"
    assert inner["line"] == ENGINE_SRC.splitlines().index("        def inner(x):") + 1
    # fields come from __init__ params for a normal class
    assert hello["fields"] == ["loud: bool", "tag: str"]
    assert comp(atlas, "greeter")["kind"] == "protocol" and hello["kind"] == "class"
    # box height follows the content: head + fields + member rows + padding
    assert hello["h"] == 40 + (2 * 18 + 8) + 5 * 22 + 8


def test_members_allowlist_and_hide(pkg, tmp_path):
    text = OVERLAY.replace('extra_members = ["greet.inner"]',
                           'members = ["bye", "greet"]\nhide = ["greet"]')
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    assert [m["name"] for m in comp(atlas, "hello")["members"]] == ["bye"]


def test_docstring_beats_overlay(pkg, tmp_path):
    atlas = build_atlas(pkg, write_overlay(tmp_path))
    greet = member(atlas, "hello", "greet")
    assert greet["doc"] == "Greet someone." and greet["doc_src"] == "code"
    priv = member(atlas, "hello", "_private")
    assert priv["doc"] == "Overlay text for the private method." and priv["doc_src"] == "overlay"
    assert priv["notes"] == ["note one"]
    assert atlas.report.dangling == []
    undocumented = {m["name"] for c in atlas.data["components"] for m in c["members"] if not m["doc"]}
    # Greeter.greet/bye, Hello.__init__, Hello.bye and the nested closure have neither docstring nor overlay doc
    assert undocumented == {"__init__", "greet", "bye", "greet.inner"}
    assert atlas.report.undocumented == 5 + 1  # plus the `fake.engine` module component, which has no docstring


def test_protocol_realize_detected(pkg, tmp_path):
    atlas = build_atlas(pkg, write_overlay(tmp_path))
    realize = [(e["from"], e["to"]) for e in atlas.data["edges"] if e["realize"]]
    assert realize == [("hello", "greeter")]  # Partial lacks bye(); and is ignored anyway
    # only drawn when both ends are on the diagram
    text = OVERLAY.replace('[[component]]\nid = "greeter"\nref = "fake.engine:Greeter"\nx = 20\ny = 20\nw = 300\n', "")
    text = text.replace('ignore = ["fake.other"', 'ignore = ["fake.engine:Greeter", "fake.other"')
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    assert not [e for e in atlas.data["edges"] if e["realize"]]
    # a class that defines every protocol method is drawn as realizing it
    (pkg / "engine.py").write_text(ENGINE_SRC.replace("class Partial:\n    def greet(self, name):\n        pass\n",
                                                      "class Partial:\n    def greet(self, name):\n        pass\n    def bye(self):\n        pass\n"))
    text = OVERLAY.replace('"fake.engine:Partial"', '"fake.other:Orphan"') + '\n[[component]]\nid = "partial"\nref = "fake.engine:Partial"\nx = 400\ny = 200\nw = 200\n'
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    assert {(e["from"], e["to"]) for e in atlas.data["edges"] if e["realize"]} == {("hello", "greeter"), ("partial", "greeter")}


def gap_ok(a, b, gap=2 * CLEARANCE) -> bool:
    return a["x"] + a["w"] + gap <= b["x"] or b["x"] + b["w"] + gap <= a["x"] \
        or a["y"] + a["h"] + gap <= b["y"] or b["y"] + b["h"] + gap <= a["y"]


def test_unpositioned_components_are_auto_placed(pkg, tmp_path):
    atlas = build_atlas(pkg, write_overlay(tmp_path, NOTHING_IGNORED))
    # refs sorted: placement order is deterministic
    assert [a["ref"] for a in atlas.report.auto_placed] == ["fake.engine:Partial", "fake.other", "fake.other:Orphan"]
    comps = atlas.data["components"]
    assert {c["id"] for c in comps} == {"greeter", "hello", "helpers", "partial", "other", "orphan"}
    assert "strip" not in atlas.data and not any("unplaced" in c for c in comps)
    assert "unplaced" not in atlas.data["status"] and atlas.data["status"].startswith("6 components")
    # no overlaps, 2*CLEARANCE apart, inside the viewBox
    for i, a in enumerate(comps):
        for b in comps[i + 1:]:
            assert gap_ok(a, b), (a["id"], b["id"])
    vx, vy, vw, vh = atlas.data["viewBox"]
    assert all(vx <= c["x"] and c["x"] + c["w"] <= vx + vw and vy <= c["y"] and c["y"] + c["h"] <= vy + vh for c in comps)
    # width follows the longest member label, within 170..320; members all shown
    assert all(170 <= c["w"] <= 320 for c in comps if c["id"] in ("partial", "other", "orphan"))
    assert [m["name"] for m in comp(atlas, "partial")["members"]] == ["greet"]
    # the page has no trace of the strip; the report is clean
    assert atlas.report.dangling == [] and atlas.report.crossings == []
    # ignoring removes them from the report and the page; "module:*" ignores all classes of a module
    atlas = build_atlas(pkg, write_overlay(tmp_path))
    assert atlas.report.auto_placed == [] and {c["id"] for c in atlas.data["components"]} == {"greeter", "hello", "helpers"}


def test_auto_placed_joins_the_row_of_a_component_it_calls(pkg, tmp_path):
    (pkg / "extra.py").write_text(EXTRA_SRC)
    text = OVERLAY  # fake.other and Partial stay ignored; only the new module is auto-placed
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    caller, helpers = comp(atlas, "caller"), comp(atlas, "helpers")
    assert [a["ref"] for a in atlas.report.auto_placed] == ["fake.extra:Caller"]
    assert caller["y"] == helpers["y"]  # same row top as the module it calls (calls helper())
    assert caller["x"] >= helpers["x"] + helpers["w"] + 2 * CLEARANCE  # room to its right
    assert all(gap_ok(caller, c) for c in atlas.data["components"] if c is not caller)
    # with no call relation it falls back to the same package, then the same kind (still no overlap)
    (pkg / "extra.py").write_text(EXTRA_SRC.replace("helper(1, 2)", "1"))
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    assert atlas.report.crossings == []


def test_auto_placement_is_deterministic(pkg, tmp_path):
    (pkg / "extra.py").write_text(EXTRA_SRC)
    ov = write_overlay(tmp_path, NOTHING_IGNORED)
    first, second = build_atlas(pkg, ov), build_atlas(pkg, ov)
    assert first.data == second.data and first.report.auto_placed == second.report.auto_placed
    assert render_atlas(first) == render_atlas(second)


def test_component_docs_header_and_relations(pkg, tmp_path):
    (pkg / "extra.py").write_text(EXTRA_SRC)
    text = NOTHING_IGNORED.replace('ignore = []', 'ignore = ["fake.other:*", "fake.engine:Partial"]') + '''
[docs."Caller"]
text = "Overlay text for the class."
notes = ["a note"]

[docs."Nothing"]
text = "no such component"
'''
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    hello, greeter = comp(atlas, "hello"), comp(atlas, "greeter")
    assert hello["key"] == "hello#" and greeter["key"] == "greeter#"  # the header's key, distinct from member keys
    assert hello["doc"] == "Says hello." and hello["doc_src"] == "code"
    assert (hello["kind"], hello["bases"], hello["line"]) == ("class", [], 11)
    assert (greeter["kind"], greeter["bases"], greeter["doc"]) == ("protocol", ["Protocol"], "A thing that greets.")
    assert hello["implements"] == ["Greeter"] and greeter["implementedBy"] == ["Hello"]
    assert hello["file"] == "engine.py:11"
    # the docstring wins over the overlay; with none, the overlay fills in; with neither it stays undocumented
    caller = comp(atlas, "caller")
    assert caller["doc"] == "Overlay text for the class." and caller["doc_src"] == "overlay" and caller["notes"] == ["a note"]
    helpers = comp(atlas, "helpers")
    assert helpers["doc"] is None and helpers["kind"] == "module" and helpers["line"] == 1
    # a module docstring is the component's doc (first paragraph only)
    (pkg / "extra.py").write_text(EXTRA_SRC + "\n\ndef util():\n    pass\n")
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    extra = comp(atlas, "extra")
    assert extra["kind"] == "module" and extra["doc"] == "Extra things." and extra["file"] == "extra.py"
    # components with neither docstring nor overlay text count as undocumented, next to members
    assert atlas.report.undocumented == sum(1 for c in atlas.data["components"] if not c["doc"]) + \
        sum(1 for c in atlas.data["components"] for m in c["members"] if not m["doc"])
    assert any("'Nothing'" in d for d in atlas.report.dangling)


def test_dangling_detection(pkg, tmp_path):
    text = NOTHING_IGNORED.replace("ignore = []", 'ignore = ["fake.gone"]') + '''
[[component]]
id = "ghost"
ref = "fake.engine:Ghost"
x = 0
y = 0
w = 100

[[component]]
id = "hello2"
ref = "fake.engine:Hello"
x = 400
y = 400
w = 100
members = ["greet", "vanished"]
hide = ["nothing"]
extra_members = ["greet.nope", "fake.engine:missing"]

[[edge]]
from = "hello"
to = "nowhere"

[[edge]]
from = "hello"
to = "greeter"
realize = true
label = "claimed"

[docs."Hello.removed"]
text = "stale"

[docs."Gone.thing"]
text = "stale"
'''
    # (edge hello->greeter realize is derived, so it is not dangling; the other three kinds are)
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    d = "\n".join(atlas.report.dangling)
    for needle in ("'fake.engine:Ghost'", "'vanished'", "hide 'nothing'", "'greet.nope'", "'fake.engine:missing'",
                   "unknown component id 'nowhere'", "'Hello.removed'", "'Gone.thing'", "ignore 'fake.gone'"):
        assert needle in d, needle
    assert "claimed" not in d and "'Hello.greet'" not in d
    assert len(atlas.report.dangling) == 9
    # a realize edge that code does not support is dangling
    text = OVERLAY + '\n[[edge]]\nfrom = "helpers"\nto = "greeter"\nrealize = true\n'
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    assert any("marked realize" in x for x in atlas.report.dangling)


def test_edge_paths_are_computed_from_box_geometry(pkg, tmp_path):
    text = OVERLAY.replace("[[edge]]\nfrom = \"hello\"\nto = \"helpers\"\nlabel = \"uses\"\n",
                           '[[edge]]\nfrom = "greeter"\nto = "hello"\nlabel = "greets"\nlabel2 = "often"\nhot = true\n')
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    greeter = comp(atlas, "greeter")
    edge = next(e for e in atlas.data["edges"] if not e["realize"])
    # greeter sits directly above hello: bottom of greeter -> top of hello, one vertical line inside both boxes
    m = re.fullmatch(rf"M(\d+),{greeter['y'] + greeter['h']} L(\d+),200", edge["d"])
    assert m and m.group(1) == m.group(2) and 20 < int(m.group(1)) < 320
    assert edge["hot"] and edge["label"] == "greets" and edge["label2"] == "often" and edge["anchor"] == "start"
    # fewer members => shorter box => the path starts higher (nothing is hardcoded)
    text2 = text.replace('ref = "fake.engine:Greeter"', 'ref = "fake.engine:Greeter"\nmembers = ["greet"]')
    atlas2 = build_atlas(pkg, write_overlay(tmp_path, text2))
    short = comp(atlas2, "greeter")
    assert short["h"] < greeter["h"]
    edge2 = next(e for e in atlas2.data["edges"] if not e["realize"])
    assert f",{short['y'] + short['h']} L" in edge2["d"] and edge2["d"] != edge["d"]
    # explicit sides, offsets and waypoints are honoured
    text3 = text.replace('hot = true', 'from_side = "right"\nfrom_at = 10\nto_side = "right"\nvia = [[360, 30], [360, 250]]')
    atlas3 = build_atlas(pkg, write_overlay(tmp_path, text3))
    e3 = next(e for e in atlas3.data["edges"] if not e["realize"])
    mid = int(200 + comp(atlas3, "hello")["h"] / 2)  # hello's right side, centred
    assert e3["d"] == f"M320,30 L360,30 L360,{mid} L320,{mid}"


def test_render_is_deterministic_and_embeds_valid_json(pkg, tmp_path):
    ov = write_overlay(tmp_path)
    page = render_atlas(build_atlas(pkg, ov))
    assert page == render_atlas(build_atlas(pkg, ov))
    m = re.search(r'<script id="atlas-data" type="application/json">(.*?)</script>', page, re.S)
    data = json.loads(m.group(1))
    assert "<" not in m.group(1)  # escaped, so it cannot close the script tag
    ids = {c["id"] for c in data["components"]}
    assert all(e["from"] in ids and e["to"] in ids for e in data["edges"])
    assert data["status"].startswith("3 components · ")
    assert "<title>fake Code Atlas</title>" in page and "<h1>fake Code Atlas</h1>" in page
    assert data["package"] == "fake" and data["source"] == "fake"


def test_title_precedence_and_escaping(pkg, tmp_path):
    ov = write_overlay(tmp_path, 'title = "Shop <b>&</b> Co"\n' + OVERLAY)
    atlas = build_atlas(pkg, ov)
    assert atlas.title == "Shop <b>&</b> Co"
    page = render_atlas(atlas)
    assert "<title>Shop &lt;b&gt;&amp;&lt;/b&gt; Co</title>" in page and "<h1>Shop &lt;b&gt;&amp;&lt;/b&gt; Co</h1>" in page
    assert build_atlas(pkg, ov, title="Explicit").title == "Explicit"  # the argument beats the overlay
    assert build_atlas(pkg, write_overlay(tmp_path)).title == "fake Code Atlas"  # no title anywhere
    # a title that looks like a placeholder is inserted verbatim, never expanded again
    assert "<title>__DATA__</title>" in render_atlas(build_atlas(pkg, ov, title="__DATA__"))
    with pytest.raises(ValueError, match="title"):
        load_overlay({"title": 3})


def test_package_name_source_label_and_files(pkg, tmp_path):
    ov = write_overlay(tmp_path, OVERLAY.replace("fake.", "renamed."))
    atlas = build_atlas(pkg, ov, package_name="renamed", source_label="src/fake", files=[Path("engine.py"), Path("__init__.py")])
    assert atlas.data["package"] == "renamed" and atlas.data["source"] == "src/fake"
    assert atlas.title == "renamed Code Atlas"
    # fake.other is not scanned, so nothing in it can be auto-placed or reported
    assert sorted(parse_package(pkg, "renamed", [Path("engine.py")])) == ["renamed.engine"]
    assert [d for d in atlas.report.dangling if "renamed.other" in d] == ["ignore 'renamed.other' not found in code",
                                                                           "ignore 'renamed.other:*' not found in code"]


def test_own_overlay_has_no_dangling_refs():
    import code_atlas
    src = Path(code_atlas.__file__).parent
    atlas = build_atlas(src, src.parent.parent / "docs" / "atlas.toml")
    assert atlas.report.dangling == [] and atlas.report.crossings == []
    assert atlas.report.components > 0


def test_embed_json_is_script_safe():
    out = embed_json({"a": "</script><b>&</b>\u2028\u2029"})
    assert not any(ch in out for ch in "<>&\u2028\u2029")
    assert json.loads(out) == {"a": "</script><b>&</b>\u2028\u2029"}


# ------------------------------------------------------------------------------- arrow routing

STACK = '''\
ignore = ["fake.other", "fake.other:*", "fake.engine:Partial"]

[[component]]
id = "greeter"
ref = "fake.engine:Greeter"
x = 20
y = 20
w = 200

[[component]]
id = "helpers"
ref = "fake.engine"
x = 20
y = 200
w = 200

[[component]]
id = "hello"
ref = "fake.engine:Hello"
x = 20
y = 400
w = 200

[[edge]]
from = "greeter"
to = "hello"
label = "greets"
label2 = "from afar"
'''


def edge_points(edge) -> list[tuple[float, float]]:
    return [tuple(map(float, m.split(","))) for m in re.findall(r"-?[\d.]+,-?[\d.]+", edge["d"])]


def boxes_of(atlas):
    return {c["id"]: Box(c["id"], c["x"], c["y"], c["w"], c["h"]) for c in atlas.data["components"] }


def touching(atlas, edge, margin=CLEARANCE) -> list[str]:
    pts = edge_points(edge)
    return [b.id for k, b in boxes_of(atlas).items() if k not in (edge["from"], edge["to"])
            and any(_seg_hits(a, c, _rect(b, margin)) for a, c in zip(pts, pts[1:]))]


def test_routes_go_around_boxes_between_endpoints(pkg, tmp_path):
    atlas = build_atlas(pkg, write_overlay(tmp_path, STACK))
    boxes = boxes_of(atlas)
    edge = next(e for e in atlas.data["edges"] if not e["realize"])
    # the plain elbow runs straight down through the box in the middle ...
    naive = _route((120, boxes["greeter"].y + boxes["greeter"].h), "bottom", (120, boxes["hello"].y), "top", None)
    assert any(_seg_hits(a, b, _rect(boxes["helpers"])) for a, b in zip(naive, naive[1:]))
    # ... the routed one does not, not even within the clearance margin, and still joins the two boxes
    assert touching(atlas, edge) == []
    pts = edge_points(edge)
    g, h = boxes["greeter"], boxes["hello"]
    assert len(pts) > 2 and True
    on_border = lambda b, pt: (pt[0] in (b.x, b.x + b.w) and b.y <= pt[1] <= b.y + b.h) or \
        (pt[1] in (b.y, b.y + b.h) and b.x <= pt[0] <= b.x + b.w)
    assert on_border(g, pts[0]) and on_border(h, pts[-1])
    assert atlas.report.crossings == []
    # every edge of the diagram (derived ones included) keeps clear of the boxes it does not connect
    assert all(touching(atlas, e) == [] for e in atlas.data["edges"])
    # the label is not drawn on top of a box
    for text, key in ((edge["label"], "ly"), (edge["label2"], "ly2")):
        r = _label_rect(text, edge["lx"], edge[key], edge["anchor"])
        assert not any(r[0] < b.x + b.w and b.x < r[2] and r[1] < b.y + b.h and b.y < r[3] for b in boxes.values())


def test_routes_do_not_run_along_other_boxes(pkg, tmp_path):
    # a box beside the straight line, closer than the clearance margin, counts as in the way
    text = STACK.replace('id = "helpers"\nref = "fake.engine"\nx = 20', 'id = "helpers"\nref = "fake.engine"\nx = 126')
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    edge = next(e for e in atlas.data["edges"] if not e["realize"])
    assert touching(atlas, edge) == [] and atlas.report.crossings == []


def test_edges_avoid_lying_on_each_other(pkg, tmp_path):
    text = STACK + '''
[[edge]]
from = "greeter"
to = "hello"
'''
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    paths = [edge_points(e) for e in atlas.data["edges"] if not e["realize"]]
    assert len(paths) == 2

    def runs(pts):
        return [(a, b) for a, b in zip(pts, pts[1:])]

    for (a, b) in runs(paths[0]):
        for (c, d) in runs(paths[1]):
            if a[1] == b[1] == c[1] == d[1]:  # two horizontals on one line must not overlap
                assert min(max(a[0], b[0]), max(c[0], d[0])) <= max(min(a[0], b[0]), min(c[0], d[0]))


def test_forced_waypoint_through_a_box_is_reported(pkg, tmp_path):
    text = STACK.replace('label = "greets"', 'via = [[120, 235]]\nlabel = "greets"')
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    assert any(c.startswith("edge greeter -> hello crosses") for c in atlas.report.crossings)
    assert "arrow routing problems" in atlas.report.format()
    assert set(atlas.report.crossings) <= set(atlas.data["dangling"])  # shown on the page next to dangling entries


def test_enclosed_target_is_reported(pkg, tmp_path):
    # hello must be entered through its top, but a box sits 4px above it: no clean route can exist
    text = STACK.replace("y = 200", "y = 326").replace('to = "hello"\nlabel', 'to = "hello"\nto_side = "top"\nlabel')
    atlas = build_atlas(pkg, write_overlay(tmp_path, text))
    assert any(c.startswith("edge greeter -> hello ") for c in atlas.report.crossings)


SRC_SRC = '''\
import functools


def deco(f):
    return f


class Box:
    """Holds things."""

    @deco
    @functools.cache
    def decorated(self, x):
        """Doc."""
        def inner(y):
            return y + 1
        return inner(x)

    def plain(self):
        s = """
unindented line inside a string
"""
        return "</script><!-- <b>&amp;</b> -->" + s


def free(a):
    return a
'''


def test_method_source_is_sliced_and_dedented(tmp_path):
    src = tmp_path / "srcpkg"
    src.mkdir()
    (src / "__init__.py").write_text("")
    (src / "mod.py").write_text(SRC_SRC)
    mod = parse_package(src)["srcpkg.mod"]
    box = mod.classes[0]
    dec = next(f for f in box.methods if f.name == "decorated")
    assert dec.start_line == 11 and dec.line == 13        # starts at the first decorator, not the def
    assert dec.source.splitlines()[0] == "@deco"
    assert dec.source.splitlines()[2].startswith("def decorated(self, x):")
    assert dec.source.endswith("return inner(x)")
    assert dec.source.splitlines()[3] == '    """Doc."""'   # class indentation removed, body indentation kept
    inner = dec.nested["inner"]
    assert inner.start_line == 15
    assert inner.source == "def inner(y):\n    return y + 1"
    plain = next(f for f in box.methods if f.name == "plain")
    assert plain.source.startswith("def plain(self):\n")
    assert "\nunindented line inside a string\n" in plain.source   # dedent does not eat string content
    assert mod.functions[1].source == "def free(a):\n    return a" and mod.functions[1].start_line == 26


def test_source_embedded_in_page_and_script_safe(tmp_path):
    src = tmp_path / "srcpkg"
    src.mkdir()
    (src / "__init__.py").write_text("")
    (src / "mod.py").write_text(SRC_SRC)
    ov = tmp_path / "atlas.toml"
    ov.write_text('[[component]]\nid = "box"\nref = "srcpkg.mod:Box"\nx = 20\ny = 20\nw = 300\nextra_members = ["decorated.inner"]\n')
    atlas = build_atlas(src, ov)
    members = {m["name"]: m for m in comp(atlas, "box")["members"]}
    assert members["decorated"]["start_line"] == 11 and members["decorated"]["source"].startswith("@deco\n@functools.cache")
    assert members["decorated.inner"]["source"].startswith("def inner(y):")
    assert "</script>" in members["plain"]["source"]
    page = render_atlas(atlas)
    # the only </script> closers are the template's own two; source text cannot terminate the data script
    assert page.count("</script>") == 2 and "<!-- <b>" not in page
    m = re.search(r'<script id="atlas-data" type="application/json">(.*?)</script>', page, re.S)
    data = json.loads(m.group(1))
    plain = next(x for x in data["components"][0]["members"] if x["name"] == "plain")
    assert plain["source"] == members["plain"]["source"] and '"</script><!-- <b>&amp;</b> -->"' in plain["source"]
    assert "textContent" in page and "m.source" in page
