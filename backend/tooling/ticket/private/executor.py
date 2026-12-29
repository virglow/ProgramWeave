"""One server-owned turn per execution, even on retries."""
from dataclasses import dataclass
from time import monotonic
import re
from uuid import uuid4

from ticketing.private.owned import LIST_FIELDS, OwnedReader
from ticketing.private.models import OrderRef
from ticketing.private.repository import Association, ProvenRead

from .audit import TERMINALS, terminal
from .candidates import project, valid_filters
from .contracts import Disclosure, Identity, Reference, Result
from .validation import validated
from .policy import FIELDS, GOALS
from .runtime import Runtime, budgets


def _refusal(decision):
    return Result(decision.outcome if decision.outcome in {"DENIED", "TIMEOUT"} else "UNAVAILABLE")


def _valid_reference(ref, identity, *, selection=False, target=False):
    if (type(ref) is not Reference or ref.identity != identity or type(ref.ref) is not str
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", ref.ref)
            or type(ref.version) is not int or not 0 < ref.version < 2**63
            or type(ref.fields) is not frozenset or type(ref.purpose) is not str):
        return False
    if target:
        return ref.purpose == "target" and not ref.fields
    if ref.purpose == "truncation":
        return not selection and ref.fields == LIST_FIELDS
    if ref.purpose == "list":
        return ref.fields in (LIST_FIELDS, LIST_FIELDS | {"order.number_tail"})
    return ref.purpose in FIELDS and ref.fields == frozenset(FIELDS[ref.purpose][1])


class PrivateTools:
    def __init__(self, current, live_identity, *, enabled=False, reader_type=OwnedReader,
                 clock=monotonic, pool=None, tool_timeout=3, role_timeout=15, turn_timeout=50):
        if not isinstance(reader_type, type) or not issubclass(reader_type, OwnedReader):
            raise ValueError("expected the server configured owned reader")
        self.clock = clock
        self.pool = pool
        self.budgets = budgets(tool_timeout, role_timeout, turn_timeout)
        self.reader_type = reader_type
        self.current = current
        self.live_identity = live_identity
        self.enabled = enabled

    def start(self, context):
        return PrivateTurn(self, context)


class PrivateTurn:
    def __init__(self, tools, context):
        self.tools = tools
        self._context = context
        self._events = []
        self._turn_id = uuid4().hex
        self._invalid = False
        self._handles = {}
        self._target = None
        self._cache = {}
        self._used = []
        self._runtime = Runtime(tools, self._discard)

    def _discard(self):
        self._target = None
        self._handles.clear()
        self._cache.clear()
        self._used.clear()

    def close(self, access=None):
        if access is None or access._turn is self:
            self._runtime.close()

    def drain(self):
        self._runtime.drain()

    @property
    def context(self):
        return self._context

    def events(self):
        with self._runtime.lock:
            return tuple(self._events)

    def _identity(self, call):
        identity = self.context.identity
        if self._invalid or self.tools.enabled is not True or not isinstance(identity, Identity):
            return "DENIED"
        if not all(type(x) is str and x.strip() for x in
                   (identity.user, identity.login, identity.conversation, self.context.request)):
            return "DENIED"
        try:
            call.identity_checks += 1
            live = self.tools.live_identity()
        except Exception:
            return "UNAVAILABLE"
        if not isinstance(live, Identity) or live != identity:
            with self._runtime.lock:
                self._invalid = True
                self._discard()
            return "DENIED"
        return "OK"

    def _reader(self, call):
        def current():
            # Recheck on the worker when the reader actually opens its source.
            call.guard()
            if self._invalid or self.tools.current() is not call.snapshot:
                raise OSError
            call.guard()
            return call.snapshot
        return self.tools.reader_type(current, guard=call.guard)

    def _run(self, action, params, capability, role="system", purpose=None):
        def work(call):
            call.guard()
            status = "INVALID" if params else self._identity(call)
            if status != "OK":
                return Result(status)
            call.guard()
            result = action(call)
            call.guard()
            if result.status in {"OK", "PARTIAL", "ALLOWED", "NO_MATCH"}:
                status = self._identity(call)
                if status != "OK":
                    return Result(status)
                call.guard()
                if call.snapshot is not None and self.tools.current() is not call.snapshot:
                    return Result("UNAVAILABLE" if capability == "can_view" else "CONFLICT")
            return result

        def finish(call, result):
            if type(result.status) is not str or result.status not in TERMINALS:
                result = Result("CONFLICT")
            if self._invalid and result.status in {"OK", "PARTIAL", "NO_MATCH", "ALLOWED"}:
                result = Result("DENIED")
            self._events.append(terminal(call, self._turn_id, capability, role, self.context.goal,
                                         purpose, result.status))
            return self._finish(call, result)

        return self._runtime.run(work, finish)

    def _finish(self, call, result):
        if result.status in {"UNAVAILABLE", "CONFLICT", "DENIED", "MISSING", "PARTIAL"}:
            self._cache.clear()
        if call.publish and result.status == "OK":
            call.publish()
        if result.status in {"OK", "PARTIAL"}:
            self._used.extend(call.dependencies)
        return result

    def list_owned(self, filters, **params):
        return self._run(lambda call: self._list(call, filters), params, "list_owned")

    def _list(self, call, filters):
        ctx = self.context
        if ctx.number is not None or ctx.selected is not None or not ctx.purposes & GOALS.get(ctx.goal, frozenset()):
            return Result("DENIED")
        filters = filters.copy() if type(filters) is dict else filters
        if not valid_filters(filters):
            return Result("INVALID")
        call.authorized = True
        call.snapshot = self.tools.current()
        call.mark("list")
        records = self._reader(call).list_owned(ctx.identity.user, dict(filters))
        result = project(records, ctx.identity, filters, call.snapshot)
        if result.status == "OK":
            dependencies = result.refs
            if result.truncated:
                extra = records.value[5].order
                dependencies += (Reference(ctx.identity, extra.ref, extra.access_version, LIST_FIELDS, "truncation"),)
            call.dependencies = dependencies
            decision = self._permission(call, dependencies)
            if decision.status != "ALLOWED":
                return decision
        return result

    def locate(self, **params):
        return self._run(self._locate, params, "locate")

    def _locate(self, call):
        target_only = self.context.goal == "target" and self.context.purposes == frozenset({"target"})
        if not target_only and not self.context.purposes & GOALS.get(self.context.goal, frozenset()):
            return Result("DENIED")
        number = self.context.number
        selected = self.context.selected
        if selected is not None:
            restore = target_only and _valid_reference(selected, self.context.identity, target=True)
            if (number is not None
                    or not restore and not _valid_reference(selected, self.context.identity, selection=True)
                    or target_only and not restore and selected.purpose != "list"):
                return Result("INVALID")
            call.authorized = True
            call.snapshot = self.tools.current()
            call.mark("permission")
            reader = self._reader(call)
            if restore:
                decision = reader.check_target(self.context.identity.user, selected.ref, selected.version)
            else:
                decision = reader.check_access(
                    subject=self.context.identity.user, ref=selected.ref,
                    fields=selected.fields, expected_access_version=selected.version)
            if decision.outcome != "ALLOWED":
                return _refusal(decision)
            if target_only:
                return self._issue_target(call, OrderRef(selected.ref, selected.version))
            handle = object()
            call.publish = lambda: self._handles.update({handle: OrderRef(selected.ref, selected.version)})
            return Result("OK", handle=handle)
        if type(number) is not str or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", number):
            return Result("INVALID")
        call.snapshot = snap = self.tools.current()
        call.authorized = True
        call.mark("locate")
        result = self._reader(call).resolve_ref(
            subject=self.context.identity.user, order_no=number)
        if result.outcome != "OK":
            if result.outcome in {"UNVERIFIED", "NO_MATCH", "DENIED"}:
                return Result("UNVERIFIED")
            return Result(result.outcome if result.outcome in {"TIMEOUT", "UNAVAILABLE"} else "CONFLICT")
        target = result.value
        if (type(target) is not OrderRef or type(target.access_version) is not int
                or type(result) is not ProvenRead
                or result.links != (Association(self.context.identity.user, target.ref,
                                                target.access_version, target.ref),)
                or snap.revisions.get(("numbers", number), (None,))[0] != target.ref
                or snap.revisions.get(("order_access", target.ref), (None, None))[1] != target.access_version):
            return Result("CONFLICT")
        if target_only:
            return self._issue_target(call, target)
        handle = object()
        call.publish = lambda: self._handles.update({handle: result.value})
        return Result("OK", handle=handle)

    def _issue_target(self, call, target):
        revisions = call.snapshot.revisions
        business = revisions.get(("orders", target.ref), (None, None))[1]
        if (type(business) is not int or business <= 0
                or revisions.get(("order_access", target.ref), (None, None))[1] != target.access_version):
            return Result("CONFLICT")
        proof = Reference(self.context.identity, target.ref, target.access_version, frozenset(), "target")
        handle = object()

        def publish():
            self._target = handle, proof, call.snapshot

        call.dependencies = (proof,)
        call.publish = publish
        return Result("OK", handle=handle, business_version=business)

    def verified_target(self, handle):
        """Only a live, target-only execution can attest the object needing clarification."""
        with self._runtime.lock:
            if self._target is None or self._runtime.clock() >= self._runtime.deadline:
                return None
            issued, proof, snapshot = self._target
            if handle is issued and snapshot is self.tools.current():
                return proof
            return None

    def disclosure(self, kind):
        """Server-only inventory captured alongside a projected private answer."""
        with self._runtime.lock:
            return Disclosure(kind, tuple(dict.fromkeys(self._used)))

    def _permission(self, call, refs):
        call.mark("permission")
        checks = [(r.ref, r.version, r.fields) for r in refs]
        decision = self._reader(call).check_many(self.context.identity.user, checks)
        return Result(decision.outcome if decision.outcome in {"ALLOWED", "DENIED"} else "UNAVAILABLE")

    def can_view(self, refs, scope):
        def replay(call):
            if (type(scope) is not Disclosure or scope.kind not in {"answer", "list", "mixed", "handoff", "target"}
                    or type(refs) is not tuple or not refs or refs != scope.refs):
                return Result("DENIED")
            target = scope.kind == "target"
            if ((target and len(refs) != 1)
                    or any(not _valid_reference(r, self.context.identity, target=target) for r in refs)):
                return Result("DENIED")
            call.authorized = True
            call.snapshot = self.tools.current()
            if target:
                call.mark("permission")
                decision = self._reader(call).check_target(self.context.identity.user, refs[0].ref, refs[0].version)
                return Result("ALLOWED") if decision.outcome == "ALLOWED" else _refusal(decision)
            return self._permission(call, refs)
        return self._run(replay, {}, "can_view")

    def for_role(self, role, goal, purpose):
        return RoleAccess(self, role, goal, purpose)

    def _read(self, call, access, handle, purpose):
        ctx = self.context
        if (type(handle) is not object or type(purpose) is not str
                or any(type(x) is not str for x in (access.role, access.goal, access.purpose))
                or access.role != "billing" or access.goal != ctx.goal or access.purpose != purpose
                or purpose not in GOALS.get(ctx.goal, ()) or purpose not in ctx.purposes
                or handle not in self._handles):
            return Result("DENIED")
        with self._runtime.lock:
            call.guard()
            ref = self._handles[handle]
        part, fields = FIELDS[purpose]
        call.snapshot = snap = self.tools.current()
        reader = self._reader(call)
        args = dict(subject=ctx.identity.user, ref=ref.ref, fields=fields,
                    expected_access_version=ref.access_version)
        call.mark("permission")
        decision = reader.check_access(**args)
        if decision.outcome != "ALLOWED":
            return _refusal(decision)
        call.authorized = True
        call.dependencies = (Reference(ctx.identity, ref.ref, ref.access_version, frozenset(fields), purpose),)
        key = (access, ref, part, fields)
        with self._runtime.lock:
            call.guard()
            cached = self._cache.get(key)
        if cached is not None and cached[0] is snap and self.tools.current() is snap:
            call.reused = True
            return cached[1]
        if self.tools.current() is not snap:
            return Result("CONFLICT")
        status = self._identity(call)
        if status != "OK":
            return Result(status)
        call.mark(part)
        reply = reader.read_proven(part=part, **args)
        result = validated(reply, snap, part=part, **args)
        if result.status in {"OK", "PARTIAL"}:
            if self.tools.current() is not snap:
                return Result("CONFLICT")
            call.mark("permission")
            final = self._reader(call).check_access(**args)
            if final.outcome != "ALLOWED":
                return _refusal(final)
            if self.tools.current() is not snap:
                return Result("CONFLICT")
            call.publish = lambda: self._cache.update({key: (snap, result)})
        return result


@dataclass(frozen=True, eq=False, repr=False)
class RoleAccess:
    _turn: PrivateTurn
    role: str
    goal: str
    purpose: str

    def read_owned(self, ref, purpose, **params):
        return self._turn._run(lambda call: self._turn._read(call, self, ref, purpose), params,
                               "read_owned", self.role, purpose)
