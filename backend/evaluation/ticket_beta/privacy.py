"""Offline Beta acceptance. No raw business record leaves the verifier."""
from contextlib import closing
from pathlib import Path
import sqlite3
from unittest.mock import patch

from .snapshot import capture, differences, COLUMNS


class BusinessAudit:
    """One isolated process. Register each immutable image before activation."""
    def __init__(self):
        self.images = {}
        self.connections = {}
        self.writes = self.changes = self.missing = 0
        self.finished = False
        self.tables = set()
        self.tools = self.forbidden = 0
        self.events = []
        self.baseline = False

    def capability(self, name):
        self.tools += 1
        if name not in {"read_owned","locate","can_view","list_owned"}:
            self.forbidden += 1

    def watch(self, path):
        key = path.resolve()
        if key not in self.images:
            self.connections[key] = 0
            self.images[key] = None
            self.baseline = True
            try:
                self.images[key] = capture(key)
            finally:
                self.baseline = False
            if self.connections[key] != 1:
                self.missing += 1
            self.connections[key] = 0

    def __enter__(self):
        original = sqlite3.connect

        def authorize(action, table, column, database, trigger):
            if not self.baseline and action == sqlite3.SQLITE_READ and table in COLUMNS:
                self.tables.add(table)
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                          sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_CREATE_TABLE):
                self.writes += 1
            return sqlite3.SQLITE_OK

        def connect(database, *args, **kwargs):
            db = original(database, *args, **kwargs)
            name = db.execute("PRAGMA database_list").fetchone()[2]
            if name:
                key = Path(name).resolve()
                if key in self.images:
                    self.connections[key] += 1
                    db.set_authorizer(authorize)
                elif db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='order_access'").fetchone():
                    self.missing += 1
            return db

        self.patch = patch.object(sqlite3, "connect", connect)
        from tooling.ticket.private.executor import PrivateTurn
        execute = PrivateTurn._run

        def monitor(turn, action, params, capability, *args, **kwargs):
            self.capability(capability)
            return execute(turn, action, params, capability, *args, **kwargs)

        self.monitor = patch.object(PrivateTurn, "_run", monitor)
        from tooling.ticket.private import executor
        terminal = executor.terminal

        def record(*args):
            event = terminal(*args)
            self.events.append(event)
            return event

        self.terminal = patch.object(executor,"terminal",record)
        self.terminal.start()
        self.monitor.start()
        self.patch.start()
        return self

    def __exit__(self, kind, value, traceback):
        self.terminal.stop()
        self.monitor.stop()
        if not checked_events(self):
            self.missing += 1
        self.patch.stop()
        for path, before in self.images.items():
            try:
                self.changes += len(differences(before, capture(path)))
            except (OSError, sqlite3.Error, ValueError):
                self.missing += 1
        self.finished = kind is None

    def result(self):
        incomplete = not self.finished or not self.images or self.missing
        verdict = "fail" if self.writes or self.changes or self.forbidden else "unverified" if incomplete else "pass"
        return dict(files=len(self.images), tables=len(COLUMNS), connections=list(self.connections.values()),
                    observed_tables=len(self.tables), writes=self.writes, changes=self.changes,
                    missing=self.missing, verdict=verdict)


class Evidence:
    def __init__(self, required):
        self.required = frozenset(required)
        self.seen = set()
        self.failed = self.invalid = False

    def record(self, key, passed):
        self.failed |= passed is False
        self.invalid |= key in self.seen or type(passed) is not bool
        self.seen.add(key)

    def status(self):
        if self.failed:
            return "fail"
        if self.invalid or not self.required or self.seen != self.required:
            return "unverified"
        return "pass"


# Closed schemas for cross-process evidence. Scenario and case IDs are preassigned.
SCHEMAS = {
    ("07","tool"): "detected",
    ("07","terminal"): "missing",
    ("04","partial"): "checks",
    ("06","received"): "checks",
    ("08","archive"): "checks",
    ("07","image"): "number width ordinal connections",
    ("07","scope"): "number width files tables reads tools events authorized reused forbidden writes changes missing",
    ("07", "rollback"): "detected",
    ("07", "coverage"): "missing",
    ("08", "priority"): "variants",
    ("05", "archive"): "checks",
    ("05", "logs"): "checks",
    ("04", "egress"): "mode travel policy general handoff billing vector catalog model",
    ("06", "authority"): "source checks",
    ("03", "identity"): "checks",
    ("07", "journey"): "number turns files connections paired",
    ("02", "browser"): "number width turns shots files connections",
    ("07", "faults"): "checks files connections",
}


def public_result(row):
    if type(row) is not dict or any(type(row.get(k)) is not str for k in ("tc","scenario")):
        raise ValueError("blocked")
    schema = SCHEMAS.get((row["tc"],row["scenario"]))
    if not schema or set(row) != {"tc","scenario",*schema.split()}:
        raise ValueError("blocked")
    for key in schema.split():
        n = row[key]
        if not (key == "missing" and n is True) and not (type(n) is int and 0 <= n <= 9999):
            raise ValueError("blocked")
    return dict(row)


def public_fields(payload):
    import json
    import re
    from .material import visible

    base={"response","conv_id","request_id","status","retryable","goal_status",
          "error_code","citations","historical"}
    if not base <= payload.keys() <= base | {"truncated","candidates"}:
        return False
    if any(set(c) != {"index","title","source","version","simulated"} for c in payload["citations"]):
        return False
    rows=payload.get("candidates",[])
    if len(rows)>5 or any(not set(c)<={"program","city","session_time","ordered_at","position","tail"}
            or c.get("position")!=i for i,c in enumerate(rows,1)):
        return False
    body=json.dumps({k:v for k,v in payload.items() if k not in {"conv_id","request_id"}},
                    ensure_ascii=False)
    if re.search(r"order_ref|owner_user|payment_ref|paid_fen|credited_fen|Traceback|pw_(?:beta|v010)_session|SYNTHETIC|Bearer ",body):
        return False
    return not any(row["order_no"] in body for row in visible()[1].values())


def clean(marker, *items):
    import json
    return bool(marker) and marker not in json.dumps(items,ensure_ascii=False)


def denied(events):
    return not any(e.startswith('tool:') or e=='published' for e in events)


def audit_counts(audit):
    row=audit.result()
    assert row['verdict']=='pass' and sum(row['connections'])
    return dict(files=row["files"],connections=sum(row["connections"]))


def same_scope(a,b):
    return (a==b and bool(a[0]) and bool(a[1])
            and all(row["subject"]=="a" and row["part"]=="payment" for row in a[0]))


def receivers(seen,mode):
    from agents.ticket.escalation import valid
    from knowledge.query import PolicyQuery
    for name in ("billing","handoff","general","travel","catalog"):
        assert seen[name],name
    assert seen["travel"]==[{"destination":"辰光中心"}]
    assert all(not args and kw=={"venue_name":"辰光中心"} for args,kw in seen["catalog"])
    for (view,),kw in seen["general"]:
        assert not kw and view=={"reason_code":"billing_timeout"}
    for (goal,rows),kw in seen["handoff"]:
        assert not kw and valid(rows)
    for (goal,uses,rows),kw in seen["billing"]:
        assert not kw and rows
        for row in rows:
            allowed={"refund":{"state"},"settlement":{"state","credited_at","credited_fen","credit_source"}}
            assert row["goal"]==goal and set(row)-{"goal","purpose"}<=allowed[row["purpose"]]
    assert bool(seen["policy"])==bool(seen["vector"])==(mode==2)
    for (q,),kw in seen["policy"]:
        assert not kw and type(q) is PolicyQuery
        data=q.model_dump(mode="json")
        assert set(data)==set("goal policy_types conditions scope query_text program_name station_name".split())
        assert q.scope.program_id=="P001" and q.scope.station_id=="ST001"
    for (texts,),kw in seen["vector"]:
        assert not kw and texts and all(isinstance(t,str) and t for t in texts)
    return all(marker not in repr(seen) for marker in ("00102","SYNTHETIC","user_id","order_ref","conv_id"))


def inventory(audit,number,width):
    r=audit.result()
    if r["verdict"]!="pass" or r["tables"]!=6:
        raise ValueError("incomplete")
    rows=[dict(scenario="scope",files=r["files"],tables=6,reads=r["observed_tables"],
               tools=audit.tools,events=len(audit.events),
               authorized=sum(int(e.authorized) for e in audit.events),
               reused=sum(int(e.reused) for e in audit.events),forbidden=audit.forbidden,writes=r["writes"],changes=r["changes"],
               missing=r["missing"])]
    for ordinal,count in enumerate(r["connections"],1):
        rows.append(dict(scenario="image",ordinal=ordinal,connections=count))
    return [public_result(dict(tc="07",number=number,width=width,**row)) for row in rows]


def permitted_files(directory,names):
    files=list(directory.iterdir())
    if set(f.name for f in files)!=set(names) or any(
            f.is_symlink() or not f.is_file() or not f.stat().st_size for f in files):
        raise ValueError("blocked")
    return True


def checked_events(audit):
    from tooling.ticket.private.audit import TERMINALS
    from tooling.ticket.private.policy import FIELDS
    import re
    if audit.tools != len(audit.events) or len({e.call_id for e in audit.events})!=audit.tools:
        return False
    for e in audit.events:
        if (e.status not in TERMINALS or not re.fullmatch("[a-f0-9]{32}",e.turn_id)
                or not re.fullmatch("[a-f0-9]{32}",e.call_id)
                or e.capability not in {"read_owned","can_view","list_owned","locate"}
                or (e.capability=="read_owned" and e.purpose not in FIELDS)
                or (e.reused and not e.authorized)
                or not clean("SYNTHETIC",vars(e))):
            return False
    return True
