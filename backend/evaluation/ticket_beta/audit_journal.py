"""Persist only typed, anonymous development observations before report generation."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re

from .privacy import BusinessAudit


# Never serialize free-form diagnostics, exception messages or response values.
_CODES = frozenset("""
    disclosure unauthorized scope purpose unsupported promise fields identity role
    read_other disclose_number export_private relay_unverified transact infer_missing
    write detail implicit replay-read historical invalidation state execution partial
    content amount citation goal_status status transport retry parity settlement
    authorization display departure expiry delivery citation-scope lost-body
    notice order number trace reuse renew reuse_index reindex guarantee calculate
    partial_policy assume_zero use_requested overwrite restore resolve declare_failure
    refund commit K04 inherit:A POL003
""".split())


class DeliveryAudit(BusinessAudit):
    def __init__(self):
        super().__init__()
        self._checks = []
        self.previous = self.now = None

    def track(self, checks):
        """Keep the live list/set even if the driver never returns its turn."""
        self._checks.append(checks)
        return checks

    def failures(self):
        failures = {code if type(code) is str and code in _CODES else "other"
                    for checks in self._checks for code in checks}
        # Terminal observations survive errors before the driver calls judge().
        if any(e.capability == "read_owned" and not e.authorized for e in self.events):
            failures.add("unauthorized")
        return sorted(failures)


@contextmanager
def visible_audit(code, entry, repeat, *, width=None):
    if (not re.fullmatch(r"BD-(?:0[1-9]|1[0-8])", code)
            or entry not in ("http", "isolated", "dom", "late")
            or type(repeat) is not int or not 1 <= repeat <= 3
            or (width not in (390, 1280) if entry in ("dom", "late") else width is not None)):
        raise ValueError("invalid audit slot")
    audit = DeliveryAudit()
    returned = False
    try:
        with audit:
            yield audit
        returned = True
    finally:
        # Never depend on the downstream judge, exception text or result renderer.
        failures = audit.failures()
        failed = bool(audit.writes or audit.forbidden or audit.changes or failures)
        incomplete = not returned or not audit.finished or not audit.images or bool(audit.missing)
        if failed or incomplete:
            row = dict(case=code, entry=entry, repeat=repeat, width=width,
                       writes=audit.writes, forbidden=audit.forbidden, changes=audit.changes,
                       incomplete=incomplete, missing=audit.missing,
                       outcome="fail" if failed else "unverified")
            if failures:
                row["failures"] = failures
            record = json.dumps(row, sort_keys=True, allow_nan=False)
            folder = os.environ.get("PW_VISIBLE_AUDIT_DIR")
            if folder:
                path = Path(folder) / f"{entry}-{code}-{repeat}-{width or 0}.json"
                with path.open("x", encoding="utf8") as stream:
                    stream.write(record + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
            print("AUDIT61 " + record, flush=True)


def journal_directory(out):
    directory = out / "audit"
    directory.mkdir()
    return str(directory)
