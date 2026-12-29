"""Pinned visible files only. No grading imports, labels or holdout input paths."""
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path

DATA = Path(__file__).resolve().parents[3] / "datasets/ticketing"
ROOT = DATA / "acceptance/beta_v1"
MANIFEST = "d163ded67ab80dd56a8ba627d8fb69e81c422a3d73701d93d40d4cf0686838c3"


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate input key")
    return result


def checked(path, digest):
    try:
        raw = path.read_bytes().replace(b"\r\n", b"\n")
    except OSError:
        raise ValueError("missing input") from None
    if path.is_symlink() or sha256(raw).hexdigest() != digest:
        raise ValueError("unexpected file or revision")
    return json.loads(raw, object_pairs_hook=_unique)


def manifest(root=ROOT):
    return checked(root / "manifest.json", MANIFEST)


CLOCK = datetime.fromisoformat(manifest()["clock"])


def visible(root=ROOT):
    index = manifest(root)
    directory = root / "visible"
    if directory.is_symlink() or not directory.is_dir() or {p.name for p in directory.iterdir()} != index["inputs"].keys():
        raise ValueError("unexpected visible contents")
    for filename, digest in index["public"].items():
        checked(DATA / "v1" / filename, digest)
    cases, orders = [checked(directory / name, index["inputs"][name])
                     for name in ("cases.json", "orders.json")]
    if cases.keys() != set(index["visible"]) | set(index["controls"]):
        raise ValueError("case IDs do not match")
    for key, case in cases.items():
        seen = {}
        last = -1
        if len(case["turns"]) != index["turns"][key] or not set(case["orders"]) <= orders.keys():
            raise ValueError("incomplete case")
        for row in case["turns"]:
            rid = row["request"]
            signature = row["actor"], row["message"]
            if (row["seconds"] < last or (rid in seen) != row.get("retry", False)
                    or seen.get(rid, signature) != signature
                    or not set(row.get("replace", [])) <= orders.keys()):
                raise ValueError("invalid event order or retry")
            seen[rid] = signature
            last = row["seconds"]
    return cases, orders
