"""Judge-only interfaces. Never derive an expected answer from a reader."""
import re

from .material import MANIFEST, ROOT, checked, manifest

REVIEW = "7fd32c8f64acaefdcdbf1a5ec0785bbfdbf26244d9966efa7ba2a326597da9c8"


def review(root=ROOT):
    record = checked(root / "grading/review.json", REVIEW)
    if record["inputs"] != MANIFEST or record["version"] != manifest(root)["version"]:
        raise ValueError("mismatched reference version")
    return record


def annotations(root=ROOT):
    index = review(root)
    cases, initial = [checked(root / "grading" / k, index["files"][k])
                      for k in ("cases.json", "initial.json")]
    if {key: len(case["turns"]) for key, case in cases.items()} != manifest(root)["turns"]:
        raise ValueError("incomplete annotations")
    return cases, initial


def expected_case(case_id, *, root=ROOT):
    return annotations(root)[0][case_id]


def evidence_gaps(receipts=None):
    """Presence checklist only. External seal and audit authenticity require independent review."""
    record = review()
    receipts = record["holdout_receipts"] if receipts is None else receipts
    gaps = [] if record["independent_review"] else ["independent_review"]
    for row in manifest()["holdouts"]:
        receipt = receipts.get(row["id"], {})
        if not (row["status"] == "sealed" and row["version"] and
                re.fullmatch("[a-f0-9]{64}", row["digest"] or "") and
                receipt.get("digest") == row["digest"] and receipt.get("version") == row["version"] and
                receipt.get("category") == row["category"] and receipt.get("sealed_at") and
                receipt.get("independent_custodian") and receipt.get("access_audit")):
            gaps.append(row["id"])
    return gaps


def verify_turn(expected, observations):
    """Compare normalized observations, including extra disclosures and missing keys."""
    errors = []

    def compare(left, right, key):
        if type(left) is not type(right):
            errors.append(key)
        elif isinstance(left, dict):
            for name in sorted(left.keys() | right.keys()):
                path = f"{key}.{name}" if key else name
                if name not in left or name not in right:
                    errors.append(path)
                else:
                    compare(left[name], right[name], path)
        elif left != right:
            errors.append(key)

    # Judge-only constraints are never required from the executing side.
    fields = {"forbidden", "counterexample"}
    compare({k: v for k, v in expected.items() if k not in fields},
            {k: v for k, v in observations.items() if k not in fields}, "")
    for name in fields & observations.keys():
        if observations[name] != expected.get(name):
            errors.append(name)
    if "actions" not in errors and set(expected["forbidden"]).intersection(observations.get("actions", [])):
        errors.append("actions")
    return errors
