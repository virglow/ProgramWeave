"""Derive the single pause slot from the admitted action and proven turn data."""
from application.private_receipt import Stop
from core.private_state import Conflict, Paused, State


def retry_guard(state):
    slot = state.paused
    if not slot or not slot.origin:
        raise Stop(409, "retry_context_changed")
    return dict(origin=slot.origin, until=slot.since + 900, task=state.task_origin,
                prompt=state.conflict.origin if state.conflict else None)


def without_slot(state):
    return state.model_copy(update=dict(paused=None, conflict=None, locating=None))


def _park(old, since):
    if not old.pending or not old.task_origin or not old.goal:
        raise Stop()
    goal = old.goal
    if old.pending == "progress":
        goal = {"refund": "refund_status", "issuance": "issuance_status",
                "tickets": "refund_check"}[old.pending_questions[0]]
    return Paused(goal=goal, ref=old.bound, version=old.bound_version,
                  refund_request=old.refund_request if "tickets" in old.pending_questions else None,
                  origin=old.task_origin, pending=old.pending,
                  questions=old.pending_questions, since=since)


def finish_pause(old, plan, outcome, state, origin, parts):
    """Only this transition issues a task origin or a first departure time."""
    # Restoring the previous private task must not roll back a delivered catalog page.
    if state.public_page and state.public_page.source_request_id == origin:
        old = old.model_copy(update={"public_page": state.public_page})
    # Drivers may carry their input through, never manufacture provenance.
    if (state.paused is not None and state.paused != old.paused
            or state.conflict is not None and state.conflict != old.conflict
            or state.locating is not None and state.locating != old.locating
            or state.pending and (state.pending, state.task_origin, state.pending_questions)
            != (old.pending, old.task_origin, old.pending_questions)):
        raise Stop()
    if plan.action == "abandon_previous":
        if old.bound or old.pending:
            return without_slot(old)
        return State(needs_target=True, public_page=old.public_page)
    if plan.action in {"abandon_current", "abandon_both"}:
        return State(needs_target=True, public_page=old.public_page,
                     paused=old.paused if plan.action == "abandon_current" else None)
    if plan.action in {"replace_conflict", "resume_conflict"}:
        conflict = Conflict(kind=plan.action.split("_")[0], since=plan.since,
                            paused_origin=old.paused.origin, task_origin=old.task_origin,
                            origin=origin, questions=plan.questions)
        return old.model_copy(update=dict(conflict=conflict))
    if plan.action in {"keep_previous", "keep_current"}:
        slot = old.paused if plan.action == "keep_previous" else _park(old, plan.since)
        return State(paused=slot, public_page=old.public_page)
    if plan.action == "cancel":
        return old.model_copy(update=dict(conflict=None))
    if old.conflict and outcome.kind in {"sessions", "public_policy", "venue", "catalog", "public_unknown"}:
        return state.model_copy(update=dict(conflict=None))
    if plan.action == "stash":
        if old.paused or outcome.kind not in {"venue", "catalog", "public_unknown", "ask"}:
            raise Stop()
        return State(paused=_park(old, plan.since), public_page=old.public_page)
    if plan.action in {"resume", "resolve"}:
        # Only the selected order's questions determine whether the slot is consumed.
        # A separate field refusal or failed contact cannot undo a verified answer.
        from core.private_context import GOAL_BY_PURPOSE
        goals = dict(outcome.goals)
        resolved = (outcome.status == "partial" and state.bound and state.bound_version
                    and set(outcome.missing).issubset(outcome.completed_reads) and plan.questions
                    and all(goals.get(GOAL_BY_PURPOSE[q]) == "completed"
                            or (q == "tickets" and q in state.questions
                                and goals.get("refund_check") == "clarify")
                            for q in plan.questions))
    if plan.action == "resume":
        if outcome.kind == "unverified" and any(reason == "billing_unavailable" for _, reason in outcome.reasons):
            # No negative ownership finding. The public result can still commit.
            return old
        if outcome.kind in {"unverified", "relocate"}:
            return without_slot(old)
        if outcome.status != "success" and not resolved:
            return old
        if (not old.paused or not old.paused.ref or state.bound != old.paused.ref
                or state.bound_version != old.paused.version or outcome.kind not in {"target", "answer"}):
            raise Stop()
    if plan.action in {"locate", "relocate"}:
        if plan.action == "locate":
            # A fresh selection must answer exactly the question in the prompt.
            # Retain the original origin and clock, including across a new list.
            slot = old.paused
            if plan.questions != slot.questions:
                from core.private_context import GOAL_BY_PURPOSE
                slot = slot.model_copy(update=dict(questions=plan.questions,
                                                   goal=GOAL_BY_PURPOSE[plan.questions[0]],
                                                   refund_request=None))
            return old.model_copy(update=dict(protected=True, locating=slot.origin, paused=slot,
                                              page=None, conflict=None))
        return old.model_copy(update=dict(protected=True))
    if plan.action == "resolve":
        if outcome.kind != "answer" or (outcome.status != "success" and not resolved):
            return old
        state = without_slot(state)
    if old.locating and outcome.list_purpose and not outcome.switch:
        return old.model_copy(update=dict(page=None, questions=state.questions))
    if old.paused and not state.paused and plan.action not in {"resume", "resolve"} and not outcome.switch:
        if outcome.kind != "answer" or not state.bound or state.bound != old.paused.ref:
            raise Stop()
    if outcome.kind == "target":
        if plan.action not in {"aftercare", "resume"} or not state.bound:
            raise Stop()
        return state.model_copy(update=dict(pending="question", task_origin=origin))
    if outcome.kind == "answer" and state.bound:
        if (not outcome.switch and state.questions == ("scope",)
                and old.bound_origin == state.bound_origin and old.pending):
            return state.model_copy(update=dict(pending=old.pending, task_origin=old.task_origin,
                                                refund_request=old.refund_request,
                                                pending_questions=old.pending_questions))
        if ("tickets" in state.questions and outcome.status == "partial"
                and dict(outcome.goals).get("refund_check") in {"clarify", "unverified"}):
            return state.model_copy(update=dict(pending="progress", task_origin=origin,
                                                pending_questions=("tickets",)))
        waiting = tuple(dict.fromkeys(row["purpose"] for row in parts
                        if row.get("purpose") in {"issuance", "refund"}
                        and row.get("goal") != "refund_check" and row.get("state") == "PROCESSING"))
        if waiting:
            return state.model_copy(update=dict(pending="progress", task_origin=origin,
                                                pending_questions=waiting))
    if outcome.list_purpose:
        return state.model_copy(update=dict(pending="selection", task_origin=origin,
                                            pending_questions=state.questions))
    return state
