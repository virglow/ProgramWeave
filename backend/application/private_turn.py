"""Explicitly injected Beta ticket path. No HTTP registration or legacy memory."""
import asyncio
from collections.abc import Callable
from datetime import datetime
from dataclasses import dataclass, replace
import time
from uuid import uuid4

from redis.exceptions import RedisError
from core.concurrency import ConversationBusyError, LeaseLostError
from core.intent_schema import TicketIntentResult
from application.private_receipt import Stop, encode
from application.private_release import Reads, ReadUnavailable
from application.turn_service import TurnResult
from core.private_context import prepare_input
from core.ticket_profile import BETA, V010
from core.private_state import Candidates, State
from auth.session_store import digest
from core.private_candidates import Selection, decide_selection, refers_to_display
from core.private_binding import OrderClues, order_clues
from core.private_pause import PauseDecision, pause_clues, decide_pause
from application.private_pause_turn import finish_pause, retry_guard, without_slot
from memory.private_conversation import ConversationStore
from ticketing.private.owned import LOCAL

_PROMPTS = {
    "private_limit": "请从购票平台官方订单页核对本人订单，不提供座位、购票人或身份资料。",
    "guidance": "请通过平台的帮助入口查看相关指引，当前未核验任何交易状态。",
    "target": "请说明您想查询的售后事项，例如出票或退款进度。",
    "venue": "",
    "catalog": "",
    "public_unknown": "公开信息暂时未知，请补充具体场馆或稍后重试。",
    "unknown": "暂时无法确认，当前进度未知。",
    "replace_conflict": "只能暂存一个问题。保留之前的问题，还是用当前问题替换？",
    "resume_conflict": "恢复之前的问题会结束当前未完成的问题，是否确认恢复？",
    "keep_previous": "已保留之前暂存的问题。",
    "keep_current": "已用当前问题替换之前的暂存。",
    "cancel": "已取消本次切换，保留原有问题。",
    "abandon_previous": "已放弃之前暂存的售后问题，订单未变更。",
    "abandon_current": "已放弃当前售后问题，订单未变更。",
    "abandon_both": "已放弃这两个售后问题，订单未变更。",
    "ask": "请说明要处理哪个问题，或提供需要查询的场馆名称。",
    "ambiguous": "请说明是第几场演出，还是第几笔订单。",
    "sessions": "",
    "public_policy": "",
    "relocate": "请重新指定订单或查询条件。",
    "locate": "请重新提供本人订单号，或让我列出您的订单再选择。",
    "pending": "要查哪一笔？请提供本人订单号，或让我列出本人订单。",
    "empty": "没有找到符合条件的本人订单，请调整查询条件。",
    "timeout": "暂时无法核验，请稍后重试。",
    "resume_timeout": "暂时无法核验，当前进度未知，请稍后重试。",
    "unverified": "暂时无法核验这笔本人订单，请核对订单信息或从本人订单列表选择。",
    "clarify": "请提供需要核对的订单线索。",
}


def _order_lines(receipt):
    lines = [f"查询时点 {receipt['at']}"]
    for row in receipt["rows"]:
        session = datetime.fromisoformat(row["session_time"]).astimezone(LOCAL)
        line = f"{row['position']}. {row['program']} · {row['city']}站 · {session:%Y-%m-%d %H:%M}"
        if "ordered_at" in row:
            placed = datetime.fromisoformat(row["ordered_at"]).astimezone(LOCAL)
            line += f" · 下单时间 {placed:%Y-%m-%d %H:%M:%S}"
            if placed.microsecond:
                line += f".{placed.microsecond:06d}"
        if "tail" in row:
            line += f" · 尾号 {row['tail']}"
        lines.append(line)
    if receipt["truncated"]:
        lines.append("仅显示最近的前五笔，请缩小查询范围（项目、站点或日期）。")
    if receipt["clarify"]:
        lines.append("有些订单暂时无法区分，请补充订单线索。")
    lines.append("请选择要查询的订单序号。")
    return "\n".join(lines)


_LABEL = {"order": "订单场次", "amount": "实付", "payment": "支付", "issuance": "出票",
          "refund": "退款", "settlement": "到账", "scope": "退票规则", "remaining": "剩余张数",
          "quantity": "购买张数", "tickets": "退票条件", "application": "退款申请金额",
          "session": "场次", "order_status": "订单状态", "credit_amount": "到账金额",
          "credit_time": "到账时间", "credit_detail": "到账金额和时间"}
_STATUS = {"PROCESSING": "处理中", "CREDITED": "已到账", "ISSUED": "已出票",
           "PAID": "已支付", "FAILED": "失败", "UNPAID": "未支付"}


def _detail_lines(receipt):
    lines = [f"查询时点 {receipt['at']}"]
    for ref, row in zip(receipt["refs"], receipt["rows"], strict=True):
        purpose = ref["purpose"]
        if purpose == "order":
            value = f"{row['program_id']} · 站点 {row['station_id']} · 场次 {row['session_id']}"
        elif purpose == "scope":
            value = "已定位本人订单，适用条件仍待核实。"
        elif purpose in {"amount", "settlement"}:
            key = "paid_fen" if purpose == "amount" else "credited_fen"
            fen = row[key]
            value = f"{fen // 100}.{fen % 100:02d} 元（{key}={fen}）"
            if purpose == "settlement":
                value += f" · 已到账（CREDITED） · {row['credited_at']} · {row['credit_source']}"
        else:
            status = row.get("state")
            value = f"{_STATUS.get(status, status)}（state={status}）"
        lines.append(f"{_LABEL[purpose]} · {value}")
    for purpose in receipt.get("missing", ()):
        lines.append(f"{_LABEL[purpose]}暂时无法确认，结果未知。")
    return "\n".join(lines)


@dataclass(frozen=True)
class Outcome:
    kind: str
    state: State = State()
    status: str = "success"
    retryable: bool = False
    switch: bool = False
    public_sessions: int | None = None
    public_unavailable: bool = False
    list_purpose: str | None = None
    retry_target: dict | None = None
    resume_retry: dict | None = None
    missing: tuple[str, ...] = ()
    locating: tuple[str, ...] = ()
    restricted: bool = False
    lines: tuple[str, ...] = ()
    completed_reads: tuple[str, ...] = ()
    goals: tuple[tuple[str, str], ...] = ()
    summary: tuple[tuple[str, str], ...] = ()
    handoff_trigger: str | None = None
    handoff_refs: tuple[dict, ...] = ()
    reasons: tuple[tuple[str, str], ...] = ()
    guide: str = ""
    channel_station: str | None = None
    sections: tuple[str | None, ...] = ()
    target_order: tuple[dict, ...] = ()
    sources: tuple[str, ...] = ()
    citations: tuple[dict, ...] = ()

    @property
    def ticket_confirmation(self):
        return (self.kind == "answer" and bool(self.state.bound)
                and "tickets" in self.state.questions
                and dict(self.goals).get("refund_check") == "clarify")

    def combined(self, status, *, retry=False, **changes):
        """Only a retryable failure can carry a retry target across branches."""
        retryable = status == "failed" and (self.retryable or retry)
        return replace(self, status=status, retryable=retryable,
                       retry_target=self.retry_target if retryable else None,
                       resume_retry=self.resume_retry if retryable else None, **changes)

    @classmethod
    def unavailable_resume(cls, state):
        return cls("resume_timeout", status="failed", retryable=True,
                   resume_retry=retry_guard(state))

    @classmethod
    def unavailable_switch(cls, count, target):
        if count is not None:
            return cls("unverified", status="partial", switch=True, public_sessions=count)
        return cls("timeout", status="failed", retryable=True, switch=True, retry_target=target)


@dataclass(frozen=True)
class Request:
    state: State
    clue: str
    reads: Reads
    intent: TicketIntentResult
    selection: Selection
    admitted: tuple | None
    order: OrderClues
    pause: PauseDecision
    authorize: Callable[..., bool] | None = None
    mixed_branch: bool = False

    def private_limit(self):
        # Do not read a refused number even to compare it with the old binding.
        switch = self.order.switch or bool(self.state.bound and self.reads.number)
        if self.state.bound and self.selection.positions:
            now = self.reads.beta.clock()
            choice = decide_selection(self.selection, self.state, now=now, admitted=self.admitted)
            if choice.action == "select":
                switch |= self.state.page.order[choice.position - 1] != self.state.bound
            elif choice.action == "relocate" or self.order.correction:
                # Expiry cannot turn a rejected order into the follow-up target.
                switch = True
        return Outcome("private_limit", switch=switch)

    def clarify_orders(self):
        if self.order.switch:
            state = self.state.effective(self.reads.beta.clock(), invalidated=True)
        else:
            state = self.state.model_copy(update={"protected": True})
        return Outcome("clarify", state=state, switch=self.order.switch,
                       guide="请说明先查哪一笔订单，以及要查的事项。")


async def _ignore(step):
    pass


class PrivateTurns:
    def __init__(self, identity, live, records, keys, run, source, *, clock=time.time,
                 recognizer=None, observe=_ignore, version="beta.1", mode="ticket", routing=None,
                 review_finding=None, channels=tuple, mixed=None, transport=False, profile=BETA):
        self.transport = transport
        self.delivery_head = None
        self.turn_deadline = None
        self.expected_view = None
        self.mixed = mixed
        self.channels = channels
        self.routing = routing
        self.review_finding = review_finding
        self.identity, self.live, self.run, self.source = identity, live, run, source
        self.store = ConversationStore(records, keys, identity, clock, profile=profile)
        self.keys, self.clock, self.observe = keys, clock, observe
        self.version, self.mode = version, mode
        self.recognizer = recognizer

    @classmethod
    async def from_login(cls, auth, token, conversation, keys, run, source, **options):
        """Only a server-side adapter may supply the cookie. No sliding renewal."""
        from tooling.ticket.private import Identity
        from memory.private_store import RedisRecords

        sessions = auth.sessions
        profile = options.get("profile", BETA)
        if (profile not in (BETA, V010) or sessions.profile != profile or sessions.prefix != profile.prefix
                or options.get("version", BETA.version) != profile.version
                or options.get("mode", "ticket") != "ticket"):
            raise Stop(403, "wrong_version")

        async def live():
            account = await auth.recheck(token)
            return Identity.from_account(account, conversation, now=sessions.clock())

        identity = await live()
        if identity is None:
            raise Stop(401, "login_expired")
        records = RedisRecords(sessions.redis, login_key=sessions.auth_key(token), login=identity.login)
        return cls(identity, live, records, keys, run, source, **options)

    async def _authenticated(self):
        try:
            current = await self.live()
        except Exception:
            raise Stop(503, "auth_unavailable") from None
        if current is None:
            raise Stop(401, "login_expired")
        if current != self.identity:
            raise Stop(403, "wrong_conversation")
        return current

    async def enroll(self, remaining=28800):
        await self._authenticated()
        await self.store.enroll(remaining)

    async def execute(self, turn):
        try:
            return await self._execute(turn)
        except Stop:
            raise
        except (RedisError, OSError, LeaseLostError, ConversationBusyError, RuntimeError):
            raise Stop(503, "turn_unavailable") from None
        except (KeyError, ValueError, TypeError):
            raise Stop() from None

    async def _execute(self, turn):
        deadline = self.turn_deadline or time.monotonic() + 50
        who = await self._authenticated()
        if (turn.user_id, turn.conv_id) != (who.user, who.conversation):
            raise Stop(403, "wrong_conversation")
        store = self.store
        client = turn.client_request_id
        parts = store.scope, client, turn.message, self.version, self.mode
        await store.owns()
        billing = self.routing and self.routing.billing_enabled
        message = turn.message
        if self.version == V010.version:
            from core.private_intents import normalize_decline
            message = normalize_decline(message)
        if billing:
            from core.billing_input import normalize
            message = normalize(message)
        mixed = None
        if self.mixed:
            from core.mixed_intents import normalize_condition, split
            message = normalize_condition(message)
            mixed = split(message, formal=self.version == V010.version)
            if mixed:
                message = mixed.private
        prepared = prepare_input(message)
        # Capture the display and binding seen on arrival. The local goal
        # parser may discover an implicit dependency only after admission.
        routed = self.routing is not None
        order = None if routed else order_clues(turn.message, numbered=prepared.number is not None)
        pause = pause_clues(message if mixed else turn.message, numbered=prepared.number is not None)
        entered = self.clock()
        dependent = routed or order.depends_on_binding or (prepared.number is not None and not order.purposes)
        refers = refers_to_display(turn.message)
        generation, admitted, basis = await store.admission(
            client, contextual=dependent or pause.depends_on_pause or refers)
        await self.observe("waiting")
        async with store.locked() as lease:
            await self._authenticated()
            snap = await store.load(client)
            request_id = uuid4().hex
            reads = Reads(self, None, request_id, deadline)
            old = snap.receipt
            if old:
                self.keys.match(old, *parts)
                if old.get("mixed_format") != (1 if self.mixed else None):
                    raise Stop(409, "answer_unavailable")
                if old.get("handoff_format") != self.handoff_format:
                    raise Stop(409, "answer_unavailable")
                if old.get("billing_format") != (1 if billing else None):
                    raise Stop(409, "answer_unavailable")
                if old["status"] != "failed" or not old["retryable"]:
                    await self.observe("replay")
                    return await self._release(reads, old, lease, snap.raw, client)
                base = old.get("base_revision"), old.get("invalidation_seq")
                if (any(type(v) is not int or v < 0 for v in base) or base != (snap.r, snap.e)
                        or (snap.head["work"] and snap.head["work"]["until"] <= self.clock())):
                    raise Stop(409, "retry_context_changed")
                if old["kind"] == "resume_timeout" or "resume_retry" in old:
                    if (old["kind"] != "resume_timeout" or "retry_target" in old
                            or encode(old.get("resume_retry")) != encode(retry_guard(snap.state))):
                        raise Stop(409, "retry_context_changed")
                # An overlapping caller did not request another attempt of the
                # failure just published by the current lease holder.
                if generation != await store.generation(client):
                    return await self._release(reads, old, lease, snap.raw, client)
            elif self.transport:
                if self.expected_view is None:
                    valid = not (snap.r or snap.e or snap.head["index"])
                else:
                    valid = self.expected_view == store.view(snap.head, self.version, self.mode)
                if not valid:
                    raise Stop(409, "retry_context_changed")
            if self.version == V010.version and self.mixed and snap.state.comparison:
                updated = snap.state.comparison.edit(turn.message)
                if updated:
                    from core.mixed_intents import comparison_plan
                    mixed = comparison_plan(updated)
                    message = mixed.private
                    prepared = prepare_input(message)
                    pause = pause_clues(message, numbered=False)
            if prepared.public and snap.state.protected:
                prepared = prepare_input(turn.message, protected=True)
            trace = []
            scope = encode([store.scope, self.version, self.mode, snap.r, snap.e])
            public = snap.state.effective(self.clock()).public_page if prepared.public else None
            intent = await prepared.identify(self.recognizer, scope=scope, emit=trace.append,
                                             candidates=public.ordered_ids if public else ())
            if routed:
                from application.private_routing import align_intent, route_turn
                if billing:
                    from core.billing_input import questions
                    from core.private_intents import identify_with_reads
                    facts, read_text = identify_with_reads(message, formal=self.version == V010.version)
                    denied = "denial" in facts.acts
                    facts = questions(read_text if denied else message, facts, snap.state,
                                      prepared.number, confirm=bool(self.mixed) and not denied)
                else:
                    from core.private_intents import identify
                    facts = identify(message)
                # A number with a lookup verb alone still selects the pending question.
                if (facts.denied and prepared.number and not snap.state.bound
                        and (snap.state.page or snap.state.needs_target)
                        and facts.purposes == ("order",) and facts.order.selection.purpose is None):
                    from core.private_intents import resume_questions
                    facts = resume_questions(facts, ())
                order = replace(facts.order, denied=facts.denied)
                dependent = (order.depends_on_binding or (prepared.number is not None and not order.purposes)
                             or bool(snap.state.handoff_source))
                intent = align_intent(intent, facts)
            await self.observe(trace[0])
            access = Reads(self, prepared.number, request_id, deadline, snapshot=snap)
            public_sections = ()
            recovery_result = None
            try:
                plan = decide_pause(pause, snap.state, now=self.clock(), admitted_at=entered)
                if (plan.action == "ordinary" and snap.state.locating and not order.switch
                        and not (routed and (facts.goals or facts.restrictions) and not facts.purposes)
                        and not order.selection.blocked and (prepared.number or order.selection.positions
                                                             or order.selection.only)
                        and decide_selection(order.selection, snap.state, now=self.clock(),
                                             numbered=prepared.number is not None,
                                             admitted=admitted).action in {"number", "select", "relocate"}):
                    # The selection parser clears purpose for a number alone, even
                    # with a query verb. Explicit details remain an order query.
                    placeholder = order.purposes == ("order",) and (
                        not prepared.number or order.selection.purpose is None)
                    inherit = placeholder or not order.purposes
                    questions = snap.state.paused.questions if inherit else order.purposes
                    if inherit:
                        dependent = True
                        questions = order.inherited(questions)
                    plan = PauseDecision("resolve", questions=questions, inherited=inherit)
                    if routed and inherit:
                        from core.private_intents import resume_questions
                        facts = resume_questions(facts, questions)
                        order = facts.order
                        intent = align_intent(intent, facts)
                recovering = plan.action in {"resume", "resolve"}
                if old and recovering != ("resume_retry" in old):
                    raise Stop(409, "retry_context_changed")
                if not old and ((pause.depends_on_pause and basis != snap.state.task_basis(snap.e))
                                or ((dependent or refers) and basis and basis[-1] != snap.state.locating)
                                or (dependent and (not basis or basis[0] != snap.state.binding_basis(snap.e)))):
                    plan = PauseDecision("ask")
                    recovering = False
                    retained = snap.state.model_copy(update={"protected": True})
                    if snap.head["blocked"]:
                        retained = retained.model_copy(update={"needs_target": True})
                    decision = Outcome("clarify", state=retained)
                else:
                    try:
                        request = Request(snap.state, prepared.clue, access, intent,
                                          order.selection, admitted, order, plan)
                        if self.routing is None:
                            decision = await self.run(request)
                        else:
                            from application.private_routing import restricted_fields
                            from core.mixed_intents import conflict, conflicting_position
                            ambiguous = bool(self.mixed and (conflicting_position(message, order, snap.state)
                                                             or conflict(message, order)))
                            if mixed:
                                from application.mixed_turn import combine, execute
                                if ambiguous:
                                    mixed = replace(mixed, blocked=True)
                                private, public_sections = await execute(
                                    self.mixed, mixed, self.routing, facts, request, self.run)
                                if recovering:
                                    recovery_result = private
                                policy = access.projection(private.kind)["policy"] or {}
                                decision = combine(mixed, private, public_sections, request_id,
                                                   private_goals=facts.goals if mixed.private else (),
                                                   offset=len(policy.get("citations", ())))
                            elif self.handoff_format or ambiguous:
                                from application.handoff_turn import coordinate
                                decision = await coordinate(self.routing, facts, request, self.run, message,
                                                            blocked=ambiguous)
                            elif self.routing.billing_enabled and restricted_fields(turn.message):
                                decision = request.private_limit()
                            else:
                                decision = await route_turn(self.routing, facts, request, self.run)
                            if facts.restrictions:
                                decision = replace(decision, restricted=True)
                                if self.mixed:
                                    goals = dict(decision.goals)
                                    goals.update(dict.fromkeys(facts.restrictions, "restricted"))
                                    decision = replace(decision, goals=tuple(goals.items()),
                                                       status="partial" if "completed" in goals.values()
                                                       else decision.status)
                    except ReadUnavailable:
                        if not recovering:
                            raise
                        access.discard_facts()
                        decision = Outcome.unavailable_resume(snap.state)
                projection = access.projection(decision.kind)
                state = access.verified_state(decision)
                if routed and decision.status == "failed" and decision.kind in {"unverified", "target", "answer"}:
                    # A failed recipient issues no task transition. The store
                    # still invalidates a failed switch in its atomic commit.
                    state = snap.state
                else:
                    # Independent public clarification must not undo a verified recovery.
                    state = finish_pause(snap.state, plan, recovery_result or decision,
                                         state, request_id, access.parts)
            finally:
                await access.close()
            if (decision.kind not in {*_PROMPTS, "answer", "list", "mixed", "handoff"}
                    or (not decision.state.protected and (snap.state.protected or not prepared.public
                                                           or decision.state.bound or decision.state.page
                                                           or decision.state.paused or decision.state.goal or projection["refs"]))
                    or type(decision.retryable) is not bool or type(decision.switch) is not bool
                    or decision.status != "failed" and decision.retryable):
                raise Stop()
            if self.version == V010.version and not decision.goals:
                decision = single_goal(decision, order, plan)
            count = decision.public_sessions
            if count is not None and (type(count) is not int or count < 0 or
                                      not (decision.kind == "unverified" and decision.status == "partial"
                                           or decision.kind == "answer" and decision.status != "failed")):
                raise Stop()
            receipt = self._receipt(decision, projection, request_id, parts)
            await self.observe("precommit")
            needs_slot = recovering or (snap.state.paused is not None and plan.action in {
                "keep_current", "keep_previous", "locate", "replace_conflict", "resume_conflict",
                "abandon_previous", "abandon_both", "cancel"})

            def expired():
                return needs_slot and not snap.state.effective(self.clock()).paused

            try:
                if not expired():
                    await reads.verify_release(receipt)
                await self.observe("authorized")
                # A change already visible here must be verified. There is no distributed transaction.
                await self._authenticated()
                if (not expired() and reads.verified_source is not None
                        and (self.transport or reads.verified_source is not self.source())):
                    await reads.verify_release(receipt)
            except Stop as exc:
                # The draft is closed. Only confirmed permission loss can remove
                # the slot. Interrupted turns never issue a replacement receipt.
                if recovering and exc.error_code == "answer_unavailable":
                    decision = Outcome("unverified")
                    state = without_slot(snap.state)
                elif recovering and isinstance(exc, ReadUnavailable):
                    decision = Outcome.unavailable_resume(snap.state)
                    state = snap.state
                elif decision.switch and isinstance(exc, ReadUnavailable):
                    decision = Outcome.unavailable_switch(count, decision.retry_target)
                    state = snap.state.effective(self.clock(), invalidated=True)
                else:
                    raise
                receipt = self._receipt(decision, access.projection(decision.kind), request_id, parts)
                await self._authenticated()
            # No await between the last slot check and preparing the atomic commit.
            if self.transport:
                await self.observe("publishing")
                self.source()
            if expired():
                state = snap.state.effective(self.clock())
                if routed and (recovering or public_sections):
                    from application.handoff_turn import expired_recovery
                    decision = expired_recovery(decision, state, plan.questions, facts, message)
                else:
                    decision = Outcome("relocate")
                if public_sections:
                    decision = combine(mixed, decision, public_sections, request_id)
                    state = decision.state
                receipt = self._receipt(decision, access.projection(decision.kind), request_id, parts)
            if decision.list_purpose is not None:
                if decision.kind != "list" or access.list_scope is None:
                    raise Stop()
                visible = tuple(r["ref"] for r in receipt["refs"] if r["purpose"] == "list")
                receipt["at"] = self.clock()
                receipt["scope"] = digest(access.list_scope)
                receipt["list_purpose"] = decision.list_purpose
                receipt["questions"] = list(state.questions)
                page = Candidates(order=visible, shown=receipt["at"], origin=request_id,
                                  filters=(receipt["scope"],), source=digest(client),
                                  purpose=decision.list_purpose, questions=state.questions)
                state = state.model_copy(update={"page": page})
            if mixed and any(q.choice for q in mixed.public):
                from application.compare_turn import remember
                state = remember(state, mixed, decision.target_order, request_id, self.clock())
            state = state.effective(self.clock())
            if self.version == V010.version:
                # Only a fresh anomaly about the bound order can seed a single follow-up.
                keep = (decision.kind == "answer" and state.bound
                        and decision.handoff_trigger in {"timeout", "conflict", "manual_review"}
                        and any(k == "verified" for k, _ in decision.summary))
                state = state.model_copy(update={"handoff_source": digest(client) if keep else None})
            if receipt.get("handoff_format"):
                from application.handoff_channels import choose
                choose(receipt, self.channels, self.clock(), decision.channel_station)
                if receipt.get("handoff_trigger"):
                    from application.handoff_template import bind
                    bind(receipt)
                    self._result(receipt)
            if time.monotonic() >= deadline:
                raise Stop(503, "verification_timeout")
            head = await store.commit_if_current(snap, client, receipt, state, lease, switch=decision.switch,
                                                 protected=not prepared.public or decision.state.protected,
                                                 transport=(self.version, self.mode) if self.transport else None)
            await self.observe("published")
            return await self._release(reads, receipt, lease, head)

    @property
    def handoff_format(self):
        if self.routing and self.version == V010.version:
            return 2
        if self.routing and self.routing.escalation_enabled:
            return 1
        return None

    def _receipt(self, decision, projection, request_id, parts):
        mode = {"mixed":"parallel", "clarify":"clarify", "unverified":"restricted"}.get(decision.kind,"single")
        receipt = dict(execution_mode=mode, public_sessions=decision.public_sessions,
                       mark=self.keys.fingerprint(*parts), public_unavailable=decision.public_unavailable,
                       missing=list(decision.missing), status=decision.status, retryable=decision.retryable,
                       kind=decision.kind, id=request_id, at=self.clock(), **projection)
        if self.routing and self.routing.billing_enabled:
            receipt.update(billing_format=1, goal_status=dict(decision.goals))
            if decision.kind == "answer":
                if not decision.lines or not decision.goals:
                    raise Stop()
                receipt.update(rows=[], billing_lines=list(decision.lines))
            if decision.kind == "private_limit":
                receipt.update(execution_mode="restricted", goal_status={"order_query": "restricted"})
            elif decision.kind == "unverified" and not decision.goals:
                receipt["goal_status"] = {"order_query": "unverified"}
        if self.handoff_format:
            receipt["handoff_format"] = self.handoff_format
            if decision.handoff_trigger:
                receipt["handoff_trigger"] = decision.handoff_trigger
                if decision.handoff_refs:
                    if decision.kind != "guidance" or receipt["refs"] or receipt["rows"]:
                        raise Stop()
                    receipt.update(kind="handoff", refs=list(decision.handoff_refs),
                                   required=list(decision.handoff_refs))
            if decision.goals:
                receipt["goal_status"] = dict(decision.goals)
            if decision.guide:
                receipt["guide"] = decision.guide
            if decision.reasons:
                receipt["fallback_reasons"] = dict(decision.reasons)
            if decision.summary:
                receipt["summary"] = [list(pair) for pair in decision.summary]
        if self.mixed:
            receipt["mixed_format"] = 1
            if decision.sections:
                receipt.update(sections=list(decision.sections), sources=list(decision.sources),
                               public_citations=list(decision.citations),
                               execution_mode="parallel",
                               goal_status=dict(decision.goals))
                if self.version == V010.version and len(decision.goals) == 1:
                    receipt["execution_mode"] = "single"
        if decision.restricted:
            receipt["restricted"] = True
            if decision.kind == "guidance":
                receipt["execution_mode"] = "restricted"
        if decision.retry_target is not None and decision.status == "failed":
            if not decision.switch or not decision.retryable:
                raise Stop()
            receipt["retry_target"] = decision.retry_target
        if decision.resume_retry is not None:
            if decision.switch or not decision.retryable or decision.kind != "resume_timeout":
                raise Stop()
            receipt["resume_retry"] = decision.resume_retry
        if decision.locating:
            receipt["locating"] = list(decision.locating)
        if self.version == V010.version and receipt.get("goal_status"):
            # Canonical JSON sorts object keys. Persist the ordered array after
            # applying restrictions, including ties within a single order.
            rows = decision.target_order
            metadata = {row["goal"]: row for row in rows}
            position = rows[0]["private_index"] if rows else None
            order = []
            for i, goal in enumerate(receipt["goal_status"]):
                index = position if position is not None else i
                row = metadata.get(goal, dict(goal=goal, index=index, occurrences=[index + 1]))
                order.append(row)
            receipt["target_order"] = sorted(order, key=lambda row: row["index"])
        if not receipt.get("handoff_trigger"):
            self._result(receipt)
        return receipt

    async def _release(self, reads, receipt, lease, head, replay_client=None):
        await reads.verify_release(receipt)
        await self._authenticated()
        store = self.store
        until = None
        if replay_client is not None:
            until = await store.recheck_receipt(head, replay_client, receipt)
        await store.records.verify(store.prefix, lease, store.scope, head)
        if until is not None and self.clock() >= until:
            raise Stop()
        if "channel" in receipt:
            from application.handoff_channels import recheck
            recheck(receipt, self.channels, self.clock())
        result = self._result(receipt)
        if self.transport:
            self.delivery_head = head
        await self.observe("delivered")
        return result

    def _result(self, receipt):
        count = receipt.get("public_sessions")
        prompt = _PROMPTS.get(receipt["kind"], "")
        if receipt.get("billing_format") and receipt["kind"] in {"timeout", "resume_timeout"}:
            from agents.ticket.billing import GUIDE, LABELS
            topic = "、".join(LABELS.get(p, "订单") for p in receipt["missing"])
            prompt = f"本次暂时无法核验{topic or '本人订单'}，请稍后重试。" + GUIDE
        if receipt.get("billing_format") and receipt["kind"] == "unknown":
            from agents.ticket.billing import unknown
            prompt = "\n".join(unknown(p) for p in receipt["missing"])
        if receipt["kind"] == "locate" and receipt.get("locating"):
            prompt = "继续查询" + "、".join(_LABEL[p] for p in receipt["locating"]) + "。" + prompt
        if receipt["kind"] in {"sessions", "venue", "catalog"}:
            prompt = "\n".join(receipt["public_lines"])
        if receipt.get("scope") and receipt["kind"] == "list":
            prompt = _order_lines(receipt)
        elif (receipt["kind"] == "answer" and receipt["rows"]
              and all(r["purpose"] in _LABEL for r in receipt["refs"])):
            prompt = _detail_lines(receipt)
        elif receipt["rows"]:
            prompt = f"查询时点 {receipt['at']} · {encode(receipt['rows'])}"
            if receipt["truncated"]:
                prompt += " · 仅显示前五笔"
        policy = receipt.get("policy")
        if policy:
            prompt = f"查询时点 {receipt['at']} · {policy['response']}"
        if receipt.get("billing_format") and receipt["kind"] == "answer":
            at = datetime.fromtimestamp(receipt["at"], LOCAL)
            prompt = "\n".join((f"查询时点 {at:%Y-%m-%d %H:%M:%S}", *receipt["billing_lines"]))
        if count is not None:
            prompt = f"共 {count} 场。" + prompt
        if receipt.get("public_unavailable"):
            prompt += "场次信息暂时无法确认。"
        if receipt.get("restricted"):
            limit = "本服务只提供查询与指引，不执行取消、退款或其他交易操作。"
            prompt = limit if receipt["kind"] == "guidance" else prompt + "\n" + limit
        if receipt.get("guide") and not receipt.get("fallback_reasons"):
            prompt += "\n" + receipt["guide"]
        if receipt.get("fallback_reasons"):
            from agents.ticket.escalation import OFFICIAL
            if receipt["kind"] in {"timeout", "resume_timeout", "unverified", "guidance"} and not receipt.get("restricted"):
                prompt = ""
            prompt = (prompt + "\n" if prompt else "") + receipt["guide"]
            if not receipt.get("handoff_trigger") and not any(
                    receipt["goal_status"].get(g) == "completed" for g in ("human_handoff", "complaint")):
                prompt += "\n" + OFFICIAL
        if receipt.get("handoff_trigger"):
            from application.handoff_template import render
            if receipt["kind"] == "guidance" and not receipt.get("restricted") and not receipt.get("guide"):
                prompt = ""
            prompt = (prompt + "\n" if prompt else "") + render(receipt)["copy_text"]
        elif receipt.get("handoff_format") and any(
                receipt.get("goal_status", {}).get(g) == "completed" for g in ("complaint", "human_handoff")):
            from agents.ticket.escalation import render
            if receipt["kind"] == "guidance" and not receipt.get("restricted") and not receipt.get("guide"):
                prompt = ""
            prompt = (prompt + "\n" if prompt else "") + render(
                receipt["goal_status"], receipt.get("summary", ()), receipt.get("channel"))
        if receipt.get("sections"):
            prompt = "\n".join(prompt if part is None else part for part in receipt["sections"])
        return TurnResult(conv_id=self.identity.conversation, request_id=receipt["id"],
                          citations=(policy["citations"] if policy else []) + receipt.get("public_citations", []),
                          knowledge_used=bool(policy and policy["citations"] or receipt.get("public_citations")),
                          goal_status=receipt.get("goal_status", {}),
                          fallback_reasons=receipt.get("fallback_reasons", {}),
                          response=prompt, status=receipt["status"],
                          retryable=receipt["retryable"], execution_mode=receipt["execution_mode"], intent="other", agent_type="ticket",
                          escalated=False, latency_ms=0)


def single_goal(decision, order, pause):
    """Keep a single requested action visible on the formal receipt and on replay."""
    selection = order.selection
    session = len(selection.positions) == 1 and selection.positions[0][0] == "场"
    clarify = decision.kind in {"clarify", "ask", "target", "locate", "relocate", "pending"}
    if decision.kind == "unverified" and decision.status == "failed" and session:
        goal, status = "session_query", "failed"
    elif decision.kind == "unverified" and decision.status == "failed" and pause.venue:
        goal, status = "venue_info", "failed"
    elif clarify and order.purposes == ("issuance",):
        goal, status = "issuance_status", "clarify"
    elif decision.kind == "sessions":
        goal, status = "session_query", "completed"
    elif decision.kind in {"venue", "catalog", "public_unknown"}:
        goal = "program_search" if pause.browse else "venue_info"
        status = "unverified" if decision.kind == "public_unknown" else "completed"
    elif clarify and session:
        goal, status = "session_query", "clarify"
    else:
        return decision
    return replace(decision, goals=((goal, status),))
