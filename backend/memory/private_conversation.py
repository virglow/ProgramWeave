"""One conversation owns one signed head. A missing payload is never a cache miss."""
from dataclasses import dataclass
from uuid import uuid4
from math import isfinite
import re

from application.private_receipt import Stop, encode
from auth.session_store import digest
from core.private_state import Candidates, State
from memory.private_store import DAY
from core.ticket_profile import BETA


@dataclass(frozen=True, repr=False)
class Snapshot:
    raw: str
    head: dict
    state: State
    messages: tuple
    receipt: dict | None

    @property
    def r(self):
        return self.head["r"]

    @property
    def e(self):
        return self.head["e"]


class ConversationStore:
    def __init__(self, records, keys, identity, clock, *, profile=BETA):
        self.records, self.keys, self.clock = records, keys, clock
        self.prefix = profile.prefix + digest(identity.conversation)
        self.scope = digest(encode([identity.user, identity.login, identity.conversation]))
        self.head_key = self.prefix + ":head"

    async def enroll(self, remaining):
        raw = self.keys.seal(self.scope, dict(schema=1, protected=False, r=0, e=0, work=None, blocked=None, index={}))
        await self.records.create(self.prefix, self.scope, raw, remaining)
        await self.owns()

    async def owns(self):
        if await self.records.get(self.prefix+":owner") != self.scope:
            raise Stop(403, "wrong_conversation")

    def locked(self):
        return self.records.lock(self.prefix)

    async def _read(self, pointer):
        key = self.prefix + ":" + pointer["key"]
        return self.keys.open(key, await self.records.get(key))

    def _head(self, raw):
        head = self.keys.open(self.scope, raw)
        if (set(head) != {"schema","protected","r","e","work","blocked","index"}
                or type(head["protected"]) is not bool
                or any(type(head[k]) is not int or head[k]<0 for k in ("schema","r","e"))
                or head["schema"] != 1 or type(head["index"]) is not dict
                or (head["work"] is None) != (head["r"] == 0)):
            raise Stop()
        block = head["blocked"]
        if block is not None and encode(block) != encode(dict(
                revision=head["r"],sequence=head["e"],work=head["work"])):
            raise Stop()
        return head

    @staticmethod
    def _active(pointer, kind, now):
        if pointer is None:
            return False
        if (type(pointer) is not dict or set(pointer)!={"key","until"}
                or not isinstance(pointer["key"],str)
                or not re.fullmatch(kind+r":[a-f0-9]{32}",pointer["key"])
                or type(pointer["until"]) not in (int,float) or not isfinite(pointer["until"])):
            raise Stop()
        return now < pointer["until"]

    async def admission(self, client, *, contextual):
        """Observe all admission dependencies on the same signed head."""
        head = self._head(await self.records.get(self.head_key))
        now = self.clock()
        generation = head["index"].get(digest(client))
        if not contextual or self._active(generation, "receipt", now):
            return generation, None, None
        state = State()
        if self._active(head["work"], "work", now):
            payload = await self._read(head["work"])
            state = State.model_validate_json(encode(payload["state"])).checked().effective(
                now, invalidated=head["blocked"] is not None)
        return generation, state.display_sources(), state.task_basis(head["e"])

    async def generation(self, client):
        raw = await self.records.get(self.head_key)
        return self._head(raw)["index"].get(digest(client))

    async def recheck_receipt(self, raw, client, receipt):
        pointer = self._head(raw)["index"].get(digest(client))
        if not self._active(pointer, "receipt", self.clock()) or await self._read(pointer) != receipt:
            raise Stop()
        return pointer["until"]

    async def handoff_receipt(self, snap, version, mode):
        """Only the preceding committed work in this conversation can supply a summary."""
        pointer = snap.head["index"].get(snap.state.handoff_source)
        if not self._active(pointer, "receipt", self.clock()):
            return None
        old = await self._read(pointer)
        if (old.get("transport_view") != self.view(snap.head, version, mode)
                or old["kind"] != "answer" or not 0 <= self.clock() - old["at"] < 600
                or not old["refs"] or old["refs"] != old["required"]
                or any((r["ref"], r["version"]) != (snap.state.bound, snap.state.bound_version)
                       for r in old["refs"])):
            return None
        return old

    async def retry_page(self, snap, target):
        """Resolve the pinned selection for this retry only, never restore a work page."""
        pointer = snap.head["index"].get(target["source"])
        if not self._active(pointer, "receipt", self.clock()):
            return None
        old = await self._read(pointer)
        if (old["id"] != target["origin"] or old["kind"] != "list"
                or type(target["position"]) is not int):
            raise Stop(409, "retry_context_changed")
        if not 0 <= self.clock() - old["at"] < 300:
            return None
        return Candidates(order=tuple(r["ref"] for r in old["refs"] if r["purpose"]=="list"),
                          shown=old["at"], source=target["source"], origin=old["id"],
                          filters=(old["scope"],), purpose=old["list_purpose"],
                          questions=tuple(old.get("questions", ())))

    async def selected_reference(self, snap, position, identity, *, page=None):
        """Only the active page can point at a signed, matching display receipt."""
        from tooling.ticket.private.contracts import Reference

        page = page or snap.state.page
        if not page or not page.source or not 1 <= position <= len(page.order):
            raise Stop()
        pointer = snap.head["index"].get(page.source)
        if not self._active(pointer, "receipt", self.clock()):
            raise Stop()
        receipt = await self._read(pointer)
        refs, rows = receipt["refs"], receipt["rows"]
        count = len(page.order)
        if (receipt["kind"] != "list" or receipt["id"] != page.origin
                or receipt.get("list_purpose") != page.purpose
                or receipt.get("questions", []) != list(page.questions)
                or receipt["at"] != page.shown or (receipt["scope"],) != page.filters
                or receipt["refs"] != receipt["required"] or len(rows) != count
                or len(refs) != count + int(receipt["truncated"])
                or receipt["truncated"] and (count != 5 or refs[-1]["purpose"] != "truncation")):
            raise Stop()
        for i, key in enumerate(page.order):
            if (rows[i]["position"] != i + 1 or refs[i]["purpose"] != "list"
                    or refs[i]["ref"] != key):
                raise Stop()
        ref = refs[position - 1]
        return Reference(identity, ref["ref"], ref["version"], frozenset(ref["fields"]), "list")

    async def trace(self, client):
        await self.owns()
        pointer = await self.generation(client)
        if self._active(pointer, "receipt", self.clock()):
            return await self._read({"key": pointer["key"].replace("receipt:", "trace:", 1)})

    async def load(self, client):
        await self.owns()
        raw = await self.records.get(self.head_key)
        head = self._head(raw)
        receipt = None
        pointer = head["index"].get(digest(client))
        now = self.clock()
        if self._active(pointer, "receipt", now):
            receipt = await self._read(pointer)
        state, messages = State(protected=False), ()
        work = head["work"]
        if self._active(work, "work", now):
            try:
                payload = await self._read(work)
                if (type(payload["e"]) is not int or payload["r"] != head["r"]
                        or payload["e"] > head["e"]
                        or (payload["e"] < head["e"]) != (head["blocked"] is not None)):
                    raise Stop()
                state = State.model_validate_json(encode(payload["state"])).checked().effective(
                    now, invalidated=head["blocked"] is not None)
                messages = tuple(payload["messages"])
                if set(messages) - {"question", "success", "partial"}:
                    raise Stop()
            except (Stop, ValueError, KeyError, TypeError):
                if receipt and receipt.get("retryable") is True:
                    raise Stop(409, "retry_context_changed") from None
                raise Stop() from None
        if head["protected"]:
            state = state.model_copy(update={"protected":True})
        return Snapshot(raw, head, state, messages, receipt)

    def view(self, head, version, mode):
        # The work pointer covers immutable binding, display and pause provenance.
        basis = encode([head["r"], head["e"], head["work"], head["blocked"]])
        return self.keys.fingerprint(self.scope, "view", basis, version, mode)[1]

    async def commit_if_current(self, snap, client, receipt, state, lease, *, switch=False, protected=True,
                                transport=None):
        now, blobs = self.clock(), {}
        def stage(kind, value):
            key = kind + ":" + uuid4().hex
            blobs[key] = self.keys.seal(self.prefix+":"+key, value)
            return dict(key=key, until=now+DAY)

        head = snap.head.copy()
        head["protected"] |= protected
        if receipt["status"] != "failed":
            history = (*snap.messages, "question", receipt["status"])[-20:]
            head["r"] += 1
            head["blocked"] = None
            head["work"] = stage("work", dict(state=State.model_validate(state).checked().model_dump(), messages=history,
                                               r=head["r"], e=head["e"]))
        else:
            if switch:
                head["e"] += 1
                head["blocked"] = dict(revision=head["r"], sequence=head["e"], work=head["work"])
            if receipt["retryable"]:
                receipt = dict(receipt, base_revision=head["r"], invalidation_seq=head["e"])
        index = {k:v for k,v in head["index"].items() if self._active(v, "receipt", now)}
        if transport:
            receipt = dict(receipt, transport_view=self.view(head, *transport))
        pointer = stage("receipt", receipt)
        index[digest(client)] = pointer
        trace = pointer["key"].replace("receipt:", "trace:", 1)
        blobs[trace] = self.keys.seal(self.prefix+":"+trace, dict(
            status=receipt["status"], kind=receipt["kind"], r=head["r"], e=head["e"]))
        head["index"] = index
        after = self.keys.seal(self.scope, head)
        await self.records.publish(self.prefix, lease, self.scope, snap.raw, after, blobs, DAY)
        return after
