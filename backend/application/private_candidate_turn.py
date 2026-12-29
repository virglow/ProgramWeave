"""Order selection, binding and independent public facts for the opt-in ticket path."""
import asyncio
from dataclasses import replace

from application.private_turn import Outcome
from application.private_release import ReadUnavailable
from application.private_receipt import Stop, encode
from auth.session_store import digest
from tooling.ticket.private.candidates import valid_filters
from core.ticket_candidates import current_state, select_candidate
from core.ticket_state import TicketConversationState, Filters, TurnDraft
from core.private_state import State
from core.private_context import GOAL_BY_PURPOSE
from core.private_binding import OrderDecision, decide_order


def _details(reads, questions):
    prerequisites = False
    for purpose in reads.plan_details(questions):
        if purpose == "scope" and "tickets" in questions:
            prerequisites = True
        # A credited refund can append settlement after the ticket prerequisites.
        if prerequisites and purpose in {"scope", "tickets", "payment", "issuance"}:
            yield purpose, "refund_check"
        else:
            yield purpose, GOAL_BY_PURPOSE.get(purpose)


class CandidateFlow:
    def __init__(self, programs, *, policy=None, travel=None):
        self.travel = travel
        self.programs = programs
        self.policy = policy

    async def __call__(self, request):
        reads = request.reads
        reads.programs = self.programs
        reads.policy = self.policy
        now = reads.beta.clock()
        state = request.state.effective(now)
        plan = request.pause
        if plan.action in {"replace_conflict", "resume_conflict", "keep_previous", "keep_current",
                           "cancel", "abandon_previous", "abandon_current", "abandon_both"} and not reads.snapshot.receipt:
            return Outcome(plan.action)
        if plan.action == "resume":
            if request.authorize and not request.authorize(plan.questions):
                return Outcome("unverified", status="failed")
            return await self._resume(reads, state, plan.questions)
        if plan.action in {"relocate", "locate"} and not reads.snapshot.receipt:
            return Outcome(plan.action, locating=plan.questions)
        if plan.action in {"stash", "venue", "browse", "ask"} and not reads.snapshot.receipt:
            retained = state.model_copy(update={"protected": True})
            if plan.venue is None and not plan.browse:
                return Outcome("ask", state=retained)
            public = await reads.public_lookup(self.programs, plan.venue)
            if not public:
                return Outcome("public_unknown", status="partial", state=retained)
            return Outcome(public, state=retained)
        # PrivateTurns has matched the original input and both retry counters.
        target = (reads.snapshot.receipt or {}).get("retry_target")
        retry = reads.snapshot.receipt
        if retry and retry.get("billing_format") and retry["kind"] == "timeout" and not target:
            # No switch. PrivateTurns already matched the fingerprint and both revisions.
            retry = None
        if retry is not None and plan.action != "resolve":
            if not reads.snapshot.head["blocked"] or not isinstance(target, dict):
                raise Stop(409, "retry_context_changed")
            action = target.get("action")
            keys = {"action", "questions"}
            if action == "select":
                keys.update(("position", "source", "origin"))
            fields = target.get("questions")
            if (target.keys() != keys or not isinstance(fields, list) or not fields
                    or any(type(p) is not str or p not in GOAL_BY_PURPOSE for p in fields)
                    or len(set(fields)) != len(fields)):
                raise Stop(409, "retry_context_changed")
            questions = tuple(fields)
            if action == "select" and reads.number is None:
                if (type(target["position"]) is not int or not 1 <= target["position"] <= 5
                        or not all(type(target[k]) is str and target[k] for k in ("source", "origin"))):
                    raise Stop(409, "retry_context_changed")
                if not await reads.restore_selection(target):
                    return Outcome("relocate", state=state.model_copy(update={"needs_target": True}))
                choice = OrderDecision("select", target["position"], True, questions)
            elif action == "number" and reads.number:
                choice = OrderDecision("number", switch=True, purposes=questions)
            elif action == "list" and not reads.number and request.order.switch:
                choice = OrderDecision("list", switch=True, purposes=questions)
            else:
                raise Stop(409, "retry_context_changed")
        else:
            choice = decide_order(request.order, state, now=now, numbered=reads.number is not None,
                                  admitted=request.admitted, invalidated=bool(reads.snapshot.head["blocked"]))
        if plan.action == "resolve":
            if choice.action not in {"number", "select"} or not state.paused:
                return Outcome("relocate")
            if not plan.questions and state.paused.questions:
                # No inherited question survived the user's explicit exclusion.
                return Outcome("clarify", state=state, goals=(("order_query", "clarify"),))
            choice = replace(choice, purposes=plan.questions, switch=False)
        elif (choice.action in {"select", "number"} and request.order.denied
              and not request.order.purposes):
            allowed = request.order.inherited(choice.purposes)
            if not allowed:
                # Declining the inherited fields does not undo a change of order.
                retained = state.effective(now, invalidated=True) if choice.switch else state
                return Outcome("clarify", state=retained, switch=choice.switch,
                               goals=(("order_query", "clarify"),))
            choice = replace(choice, purposes=allowed)
        # Listing is the only action this turn. Carried questions must be
        # authorized afresh when a live page position is selected.
        pending_list = (choice.action == "list" and state.needs_target and not choice.switch
                        and request.order.purposes == ("order",) and choice.purposes == state.questions)
        if request.authorize and choice.action in {"list", "number", "select", "bound"}:
            if not request.authorize(request.order.purposes if pending_list else choice.purposes):
                return Outcome("unverified", status="failed", switch=choice.switch)
        if request.authorize and choice.action == "session":
            if not request.authorize((), session=True):
                return Outcome("unverified", status="failed")
        if choice.switch and not target and choice.action in ("select", "number", "list"):
            target = dict(action=choice.action, questions=list(choice.purposes))
            if choice.action == "select":
                target.update(source=state.page.source, origin=state.page.origin,
                              position=choice.position)
        program = request.order.public_program
        count = None
        if program:
            found = await asyncio.to_thread(self.programs.resolve_program_context, name=program)
            if found.data:
                count = len(found.data)
        try:
            outcome = await self._execute(request, state, choice, now)
            # Public turns and clarifications inherit the prior question verbatim.
            if outcome.kind in {"list", "answer", "pending"} and "tickets" in outcome.state.questions:
                requested = request.order.refund_request
                pending_number = state.needs_target and choice.action == "number" and not request.order.switch
                if pending_list or (not request.order.purposes
                                    and (state.pending == "selection" or pending_number)):
                    requested = state.refund_request
                # Routing may already have filled in the inherited purposes.
                if plan.action == "resolve" and plan.inherited:
                    requested = state.paused.refund_request
                outcome = replace(outcome, state=outcome.state.model_copy(update={"refund_request": requested}))
            if outcome.kind in ("answer", "list", "target") and choice.switch:
                outcome = replace(outcome, retry_target=target)
            if program and outcome.kind == "answer":
                return replace(outcome, public_sessions=count,
                               status=outcome.status if count is not None else "partial",
                               public_unavailable=count is None)
            return outcome
        except ReadUnavailable:
            if reads.beta.routing and reads.beta.routing.billing_enabled and plan.action != "resolve":
                reads.discard_facts()
                return Outcome("timeout", status="failed", retryable=True, switch=choice.switch,
                               missing=choice.purposes, retry_target=target,
                               goals=tuple((GOAL_BY_PURPOSE[p], "failed") for p in choice.purposes))
            if not choice.switch:
                raise
            reads.discard_facts()
            return Outcome.unavailable_switch(count, target)

    async def _resume(self, reads, state, questions):
        missing = []
        reads.check_conditions = True
        for purpose, goal in _details(reads, questions or ("target",)):
            if purpose == "target":
                status = await reads.target(resume=True)
            else:
                status = await reads.detail(goal, purpose, resume=True)
            if status == "CONFLICT":
                status = await reads.recheck_pause(purpose)
            if status in {"MISSING", "PARTIAL"}:
                missing.append(purpose)
            elif status != "OK":
                reads.discard_facts()
                return Outcome("relocate" if status == "EXPIRED" else "unverified")
        if missing and not reads.refs:
            return Outcome("unknown", status="partial", missing=tuple(missing))
        goal = GOAL_BY_PURPOSE[questions[0]] if questions else "order_query"
        # A processing refund or unpaid order can be conclusive with null amount fields.
        # Only the verified billing result decides whether to consume the pause.
        resumed = State(bound=reads.refs[0].ref, goal=goal, questions=questions,
                        public_page=state.public_page,
                        refund_request=state.paused.refund_request if "tickets" in questions else None)
        return Outcome("answer" if questions else "target", state=resumed,
                       status="partial" if missing else "success", missing=tuple(missing))

    async def _execute(self, request, state, choice, now):
        clues, reads = request.selection, request.reads
        if choice.action == "public_policy":
            supported = await reads.public_policy(self.policy, clues.programs[0], clues.cities[0])
            return Outcome("public_policy", state=state.model_copy(update={"protected": True}),
                           status="success" if supported else "partial",
                           goals=(("refund_rule", "completed" if supported else "unverified"),))
        if choice.action in ("sessions", "session"):
            return await asyncio.to_thread(self._public, request, choice)
        if choice.action == "ambiguous":
            return Outcome("ambiguous", state=state)
        cleared = state.effective(now, invalidated=True)
        if request.pause.action == "aftercare" and choice.action in {"number", "select"}:
            status = await reads.target(position=choice.position)
            if status != "OK":
                return Outcome("unverified", state=cleared, switch=choice.switch)
            return Outcome("target", switch=choice.switch, state=State(
                bound=reads.refs[0].ref, goal="order_query", public_page=state.public_page,
                paused=cleared.paused if choice.switch else state.paused))
        if choice.action == "pending" or (choice.switch and choice.action == "ask"):
            pending = cleared.model_copy(update=dict(needs_target=True, questions=choice.purposes))
            return Outcome("pending", state=pending, switch=choice.switch)
        if choice.action == "relocate":
            return Outcome("relocate", state=cleared)
        if choice.action == "ask":
            return Outcome("clarify", state=state.model_copy(update={"protected": True}))
        filters = await asyncio.to_thread(self._filters, clues)
        if filters is None:
            return Outcome("clarify", state=cleared)
        if choice.action in ("number", "select", "bound"):
            page = state.page if choice.action == "select" else None
            source = reads.selection_page() if choice.action == "select" else None
            if filters and (not source or source.filters != (digest(encode(filters)),)):
                return Outcome("relocate", state=cleared)
            questions = choice.purposes or ("order",)
            missing = []
            reads.check_conditions = choice.action == "bound"
            for purpose, goal in _details(reads, questions):
                located = bool(reads.refs)
                try:
                    status = await reads.detail(goal, purpose,
                                                position=None if located else choice.position,
                                                bound=choice.action == "bound" and not located,
                                                same_order=located)
                except ReadUnavailable:
                    if not (located and reads.beta.routing and reads.beta.routing.billing_enabled):
                        raise
                    missing.append(purpose)
                    break
                if status in {"MISSING", "PARTIAL"}:
                    missing.append(purpose)
                    continue
                if status != "OK":
                    reads.discard_facts()
                    return Outcome("relocate" if status == "EXPIRED" else "unverified",
                                   state=cleared, switch=choice.switch)
            if not reads.refs:
                if reads.beta.routing and reads.beta.routing.billing_enabled and missing:
                    return Outcome("unknown", state=cleared, switch=choice.switch, missing=tuple(missing),
                                   status="partial")
                return Outcome("unverified", state=cleared, switch=choice.switch)
            if questions == ("scope",) and request.authorize is None:
                await reads.order_policy(self.policy)
            if choice.action == "bound":
                page = state.page
            return Outcome("answer", switch=choice.switch, missing=tuple(missing),
                           status="partial" if missing else "success", state=State(
                bound=reads.refs[0].ref, goal=GOAL_BY_PURPOSE[questions[0]], page=page, questions=questions,
                paused=cleared.paused if choice.switch else state.paused, public_page=state.public_page))
        status = await request.reads.listing(filters)
        if status == "NO_MATCH":
            return Outcome("empty", state=cleared)
        if status != "OK":
            return Outcome("unverified", state=cleared)
        questions = choice.purposes or ("order",)
        purpose = questions[0]
        return Outcome("list", state=cleared.model_copy(update=dict(
            goal=GOAL_BY_PURPOSE[purpose], questions=questions, needs_target=False)),
            list_purpose=purpose, switch=choice.switch)

    def _filters(self, clues):
        if len(clues.programs) > 1 or len(clues.cities) > 1:
            return None
        filters = {}
        if clues.date_filter:
            key, value = clues.date_filter
            filters[key] = value
        if clues.cities:
            filters["city"] = clues.cities[0]
        if clues.programs:
            found = self.programs.search_programs(clues.programs[0])
            if found.status == "UNAVAILABLE":
                raise ReadUnavailable()
            if len(found.data) != 1:
                return None
            program = filters["program_id"] = found.data[0]["program_id"]
            if clues.station and clues.cities:
                matches = self.programs.list_stations(program)
                if matches.status == "UNAVAILABLE":
                    raise ReadUnavailable()
                stations = [row["station_id"] for row in matches.data if row["city"] == filters["city"]]
                if len(stations) > 1:
                    return None
                if stations:
                    filters["station_id"] = stations[0]
        return filters if valid_filters(filters) else None

    def _public(self, request, choice):
        # Only public catalog fields ever reach the existing public selector.
        state, clues = request.state, request.selection
        now, origin = request.reads.beta.clock(), request.reads.request
        intent = "session_query"
        waiting = Outcome("clarify", state=state.model_copy(update={"protected": True}))
        if choice.action == "sessions":
            if len(clues.programs) != 1 or len(clues.cities) > 1:
                return waiting
            filters = Filters(program_name=clues.programs[0], city=next(iter(clues.cities), None))
            found = self.programs.resolve_program_context(name=filters.program_name, city=filters.city or "")
            if not found.data:
                return waiting
            ids = tuple(row["session_id"] for row in found.data)
            public = TicketConversationState(active_intent=intent, filters=filters)
            shown = request.reads.present_sessions(
                TurnDraft(public, intent, origin), self.programs, ids, now=now)
            state = state.model_copy(update={"public_page": shown, "protected": True})
            return Outcome("sessions", state=state)

        page = state.public_page
        if ((clues.cities and clues.cities != (page.filters.city,))
                or (clues.programs and clues.programs != (page.filters.program_name,))
                or (clues.date_filter and clues.date_filter != ("session_date", page.filters.date))):
            return waiting
        public = TicketConversationState(active_intent=intent, candidates=page,
                                         filters=page.filters, resolved=page.scope)
        draft = TurnDraft(current_state(public, now), intent, origin)
        selected = select_candidate(draft, self.programs, {"reference_type":["session"],
                                    "candidate_index":[choice.position]}, now)
        if selected.clarification:
            return waiting
        target = selected.state.resolved.session_id
        request.reads.present_sessions(draft, self.programs, (target,), now=now, position=choice.position)
        return Outcome("sessions", state=state)
