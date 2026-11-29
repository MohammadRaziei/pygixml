"""
bench_diff.py: tree diff, pygixml.diff against xmldiff.

Two generated corpora (fixed seed, no files needed), each in four sizes,
each as an (old, new) pair where `new` is `old` after a controlled number of
EDITS at the model level (not a regex over the text, which is how an earlier
ad-hoc number went wrong):

  catalog   <item id=..> records: update text, change attribute, delete,
            insert, move. The ids are there, so a matcher that can use keys
            may.
  document  <sec><title/><p/>...</sec> with no ids anywhere: update/insert/
            delete/move a paragraph (also across sections), rename a title.
            Nothing to key on, so every matcher has to work from content.

Every library is measured end to end, XML strings in, edit script out
(parsing included, for all of them). Speed alone would be a bad comparison
because the scripts differ in granularity, so each cell also records:

  actions   how many actions the script has (smaller = more compact)
  correct   True when applying that library's own script to the OLD
            document reproduces the NEW one, checked independently of both
            libraries with lxml's canonical XML (c14n)

Variants: `pygixml` (defaults, keys=("id",)), `pygixml_nokeys` (keys=(),
so it matches by content like xmldiff's default), `xmldiff` (defaults) and
`xmldiff_uniqueattrs` (uniqueattrs=["id"], the catalog's key).

xmldiff is quadratic or worse, so a library is dropped for the larger sizes
of a corpus once its predicted time for the next size exceeds
--max-call-seconds (the cell says so; it is not silently missing).
"""
import argparse
import json
import random
import sys
import time

from timing import DEFAULT_REPEATS, METRIC, timed

CATS = ("tools", "garden", "toys", "books", "audio", "sport", "food", "home")
WORDS = ("alpha beta gamma delta lorem ipsum dolor sit amet parser tree node "
         "markup fast simple robust stream index cache query merge split").split()

SIZES = {
    "catalog": {"small": 100, "medium": 400, "large": 1600, "xlarge": 6400},
    "document": {"small": 25, "medium": 100, "large": 400, "xlarge": 1600},
}
QUICK_SIZES = {
    "catalog": {"small": 100, "medium": 400},
    "document": {"small": 25, "medium": 100},
}
PARAS_PER_SECTION = 8


def _words(rng, n):
    return " ".join(rng.choice(WORDS) for _ in range(n)) + f" {rng.randint(0, 10**6)}"


# ---------------------------------------------------------------- catalog --

def _new_item(rng, ident):
    return {"id": str(ident), "cat": rng.choice(CATS),
            "price": f"{rng.randint(1, 999)}.{rng.randint(10, 99)}",
            "name": _words(rng, 3), "desc": _words(rng, 14)}


def catalog_model(n, rng):
    return [_new_item(rng, i) for i in range(n)]


def catalog_xml(items):
    parts = ["<catalog>"]
    for it in items:
        parts.append(f'<item id="{it["id"]}" cat="{it["cat"]}"><name>{it["name"]}</name>'
                     f'<price>{it["price"]}</price><desc>{it["desc"]}</desc></item>')
    parts.append("</catalog>")
    return "".join(parts)


def edit_catalog(items, rng, n_edits):
    items = [dict(i) for i in items]
    next_id = max(int(i["id"]) for i in items) + 1
    for k in range(n_edits):
        op = k % 5
        if op == 0:      # update text
            items[rng.randrange(len(items))]["desc"] = _words(rng, 14)
        elif op == 1:    # change an attribute
            it = items[rng.randrange(len(items))]
            it["cat"] = rng.choice([c for c in CATS if c != it["cat"]])
        elif op == 2:    # delete
            del items[rng.randrange(len(items))]
        elif op == 3:    # insert
            items.insert(rng.randrange(len(items) + 1), _new_item(rng, next_id))
            next_id += 1
        else:            # move
            it = items.pop(rng.randrange(len(items)))
            items.insert(rng.randrange(len(items) + 1), it)
    return items


# --------------------------------------------------------------- document --

def document_model(n, rng):
    return [{"title": _words(rng, 3), "paras": [_words(rng, 12) for _ in range(PARAS_PER_SECTION)]}
            for _ in range(n)]


def document_xml(secs):
    parts = ["<doc>"]
    for s in secs:
        parts.append("<sec><title>" + s["title"] + "</title>"
                     + "".join(f"<p>{p}</p>" for p in s["paras"]) + "</sec>")
    parts.append("</doc>")
    return "".join(parts)


def edit_document(secs, rng, n_edits):
    secs = [{"title": s["title"], "paras": list(s["paras"])} for s in secs]
    for k in range(n_edits):
        op = k % 5
        s = secs[rng.randrange(len(secs))]
        if op == 0 and s["paras"]:        # update a paragraph
            s["paras"][rng.randrange(len(s["paras"]))] = _words(rng, 12)
        elif op == 1:                     # rename a title
            s["title"] = _words(rng, 3)
        elif op == 2 and len(s["paras"]) > 1:   # delete a paragraph
            del s["paras"][rng.randrange(len(s["paras"]))]
        elif op == 3:                     # insert a paragraph
            s["paras"].insert(rng.randrange(len(s["paras"]) + 1), _words(rng, 12))
        elif s["paras"]:                  # move a paragraph to another section
            p = s["paras"].pop(rng.randrange(len(s["paras"])))
            t = secs[rng.randrange(len(secs))]
            t["paras"].insert(rng.randrange(len(t["paras"]) + 1), p)
    return secs


GENRES = {
    "catalog": (catalog_model, catalog_xml, edit_catalog),
    "document": (document_model, document_xml, edit_document),
}


def make_pair(genre, n, edit_rate, seed=4321):
    model, to_xml, edit = GENRES[genre]
    rng = random.Random(f"{seed}/{genre}/{n}")
    old = model(n, rng)
    n_records = n * (PARAS_PER_SECTION if genre == "document" else 1)
    edits = max(5, int(n_records * edit_rate))
    new = edit(old, rng, edits)
    return to_xml(old), to_xml(new), edits


# -------------------------------------------------------------- libraries --

def _c14n(text_or_tree, strip_blank=False):
    """Canonical XML of a string or lxml tree. strip_blank drops whitespace-only text:
    pygixml's serializer indents, and the generated corpora contain no meaningful
    whitespace-only text, so dropping it cannot hide a real difference."""
    from lxml import etree
    if isinstance(text_or_tree, (str, bytes)):
        parser = etree.XMLParser(remove_blank_text=True) if strip_blank else None
        tree = etree.fromstring(text_or_tree, parser)
    else:
        tree = text_or_tree
    return etree.tostring(tree, method="c14n")


def _libraries():
    """name -> (diff(old_xml, new_xml) -> script, apply(old_xml, script) -> canonical bytes)."""
    libs = {}
    try:
        import pygixml

        def pyg_diff(keys):
            def run(old, new):
                return pygixml.diff(pygixml.parse_string(old), pygixml.parse_string(new), keys=keys)
            return run

        def pyg_apply(old, script):
            doc = pygixml.parse_string(old)
            pygixml.patch(doc, script)
            return _c14n(doc.root.to_string(), strip_blank=True)

        libs["pygixml"] = (pyg_diff(("id",)), pyg_apply)
        libs["pygixml_nokeys"] = (pyg_diff(()), pyg_apply)
    except ImportError:
        pass

    try:
        from lxml import etree
        from xmldiff import main as xd

        def xd_diff(options):
            def run(old, new):
                return xd.diff_texts(old, new, diff_options=options)
            return run

        def xd_apply(old, script):
            return _c14n(xd.patch_tree(script, etree.fromstring(old)))

        libs["xmldiff"] = (xd_diff({}), xd_apply)
        libs["xmldiff_uniqueattrs"] = (xd_diff({"uniqueattrs": ["id"]}), xd_apply)
    except ImportError:
        pass
    return libs


def _cell(diff, apply, old, new, repeats):
    t0 = time.perf_counter()
    script = diff(old, new)
    first = time.perf_counter() - t0
    try:
        correct = apply(old, script) == _c14n(new)
    except Exception as e:  # a script that cannot be applied is a result
        correct = f"apply failed: {e!r}"
    reps = repeats if first < 0.5 else (3 if first < 10 else 1)
    seconds = timed(lambda: diff(old, new), reps) if reps > 1 else first
    return {"available": True, "seconds": seconds, "actions": len(script),
            "correct": correct, "repeats": reps}


def run(repeats, edit_rate, max_call_seconds, sizes):
    libs = _libraries()
    results = []
    last = {}   # (genre, lib) -> (n, seconds of the last call)
    for genre, by_size in sizes.items():
        for size, n in by_size.items():
            old, new, edits = make_pair(genre, n, edit_rate)
            row = {"genre": genre, "size": size, "n": n, "edits": edits,
                   "bytes": len(old.encode("utf-8")), "diff": {}}
            for name, (diff, apply) in libs.items():
                prev = last.get((genre, name))
                if prev and prev[1] * (n / prev[0]) ** 2 > max_call_seconds:
                    row["diff"][name] = {
                        "available": False,
                        "error": f"skipped: predicted over {max_call_seconds:g}s per call (quadratic from {prev[1]:.1f}s at n={prev[0]})"}
                    continue
                try:
                    cell = _cell(diff, apply, old, new, repeats)
                    row["diff"][name] = cell
                    last[(genre, name)] = (n, cell["seconds"])
                except Exception as e:
                    row["diff"][name] = {"available": False, "error": repr(e)}
                print(f"bench_diff: {genre}/{size} {name}: "
                      f"{row['diff'][name].get('seconds', row['diff'][name].get('error'))}", file=sys.stderr)
            results.append(row)
    return {
        "operation_notes": {
            "diff": "two XML strings in, edit script out (parsing included for every library)",
            "actions": "length of the script: smaller is more compact, but granularity differs between libraries",
            "correct": "the library's own script applied to the old document reproduces the new one (lxml c14n)",
        },
        "edit_rate": edit_rate,
        "repeats": repeats,
        "metric": METRIC,
        "results": results,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("output", help="path to write diff.json")
    p.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    p.add_argument("--edit-rate", type=float, default=0.02, help="edits per record (default 2%%)")
    p.add_argument("--max-call-seconds", type=float, default=60.0)
    p.add_argument("--quick", action="store_true", help="two small sizes per corpus, for a smoke run")
    a = p.parse_args()
    out = run(a.repeats, a.edit_rate, a.max_call_seconds, QUICK_SIZES if a.quick else SIZES)
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    print(f"bench_diff: {len(out['results'])} corpus entries -> {a.output}", file=sys.stderr)
