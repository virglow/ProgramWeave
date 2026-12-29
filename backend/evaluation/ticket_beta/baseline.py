"""Visible, offline development runs only. Never load or authorize held-out data."""
from collections import Counter
from math import ceil
from statistics import mean, median

from .grading import annotations
from .material import manifest, visible

ENTRIES = ("http", "isolated")


def plan(mode="visible"):
    if mode != "visible":
        raise ValueError("formal execution disabled")
    index = manifest()
    cases, _ = visible()
    grades, _ = annotations()
    ids = index["visible"]
    if (set(ids) != {f"BD-{i:02}" for i in range(1, 19)}
            or Counter(ids.values()) != Counter({x["category"]: 3 for x in index["holdouts"]})
            or set(ids).intersection(index["controls"])):
        raise ValueError("unexpected plan")
    for key in ids:
        for step, expected in zip(cases[key]["turns"], grades[key]["turns"], strict=True):
            if not (step["message"] and step["actor"] == expected["subject"]
                    and {"facts", "actions", "evidence", "forbidden", "final", "target", "reply"} <= expected.keys()):
                raise ValueError("incomplete turn")
    return {key: index["turns"][key] for key in ids}

def verdict(failures, gaps):
    return "fail" if failures else "invalid" if gaps else "pass"


def summarize(ids, rows, run, entry):
    if not ids or len(ids) != len(set(ids)) or entry not in ENTRIES:
        raise ValueError("invalid population")
    slots = {}
    for r in rows:
        key = r["case"], r["repeat"]
        if (r["run"] != run or r["entry"] != entry or key in slots or key[0] not in ids
                or type(key[1]) is not int or not 1 <= key[1] <= 3
                or r["outcome"] not in ("pass", "fail", "invalid")):
            raise ValueError("foreign or duplicate observation")
        slots[key] = r["outcome"]
    scores, triples = [], []
    for case in ids:
        results = [slots.get((case, i)) for i in range(1, 4)]
        valid = [x for x in results if x in ("pass", "fail")]
        if valid:
            scores.append(valid.count("pass") / len(valid))
        if len(valid) == 3:
            triples.append(valid.count("pass") == 3)
    counts = Counter(slots.values())
    n, m, s = len(ids)*3, len(rows)-counts["invalid"], counts["pass"]
    return {"N": n, "M": m, "S": s, "executed": len(rows), "missing": n-len(rows),
            "invalid": counts["invalid"], "failed": counts["fail"], "S/M": s/m if m else None,
            "S/N": s/n, "M/N": m/n, "pass^1": mean(scores) if scores else None,
            "pass^3": mean(triples) if triples else None, "eligible": len(scores),
            "triples": len(triples), "coverage": len(triples)/len(ids)}

def metrics(rows):
    from .visible_checks import FALLBACK
    times = sorted(t["ms"] for row in rows for t in row["turns"])
    valid = [r for r in rows if r["outcome"] in {"pass", "fail"}]
    fallback = [r for r in valid if int(r["case"][-2:]) in FALLBACK]
    totals = {k: sum(t[k] for row in valid for t in row["turns"])
              for k in ("tools", "reused", "goals", "completed", "policy", "cited")}
    return dict(totals, fallback=len(fallback), fallback_pass=sum(r["outcome"]=="pass" for r in fallback),
                turns=len(times), p50=median(times) if times else None,
                p95=times[ceil(.95*len(times))-1] if times else None)
