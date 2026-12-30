"""Verify each role result against this turn's sealed rows before rendering."""
import asyncio
from dataclasses import replace
from datetime import datetime

from application.private_turn import Outcome
from agents.ticket.billing import GUIDE, refund_terms
from core.private_context import read_purpose, view_for
from core.intent_schema import TicketIntent as I
from ticketing.private.owned import LOCAL


def session_name(programs, view):
    result = programs.list_sessions(view["station_id"])
    matches = [row for row in result.data or () if all(
        row[k] == view[k] for k in ("program_id", "station_id", "session_id"))]
    if len(matches) == 1:
        row, = matches
        at = datetime.fromisoformat(row["start_at"]).astimezone(LOCAL)
        return f"{row['name']} · {row['city']}站 · {at:%Y-%m-%d %H:%M}。"
    return None


async def compose(request, router, outcome, assignments, public_failed):
    reads = request.reads
    lines, statuses, completed = [], {}, []
    for item in assignments:
        projection = reads.projection("answer")
        await reads.verify_release(dict(kind="answer", **projection))
        views = tuple(row for row in reads.parts if row["goal"] == item.goal)
        try:
            findings = await router.answer(item, views, remaining=reads.remaining())
        except asyncio.CancelledError:
            # Only a self-cancelled role within a mixed turn can fail independently.
            if not request.mixed_branch or asyncio.current_task().cancelling():
                raise
            findings = None
        except TimeoutError:
            reads.discard_facts()
            if request.pause.action in {"resume", "resolve"}:
                return replace(Outcome.unavailable_resume(request.state),
                               reasons=tuple((a.goal.value, "billing_timeout") for a in assignments))
            return Outcome("timeout", status="failed", retryable=True, switch=outcome.switch,
                           missing=item.purposes, retry_target=outcome.retry_target,
                           goals=tuple((a.goal.value, "failed") for a in assignments),
                           reasons=tuple((a.goal.value, "billing_timeout") for a in assignments))
        if not findings:
            reads.discard_facts()
            return Outcome("unverified", status="failed", switch=outcome.switch,
                           reasons=tuple((a.goal.value, "billing_unavailable") for a in assignments))
        status = "completed"
        for finding in findings:
            scope = "partial"
            if finding.status == "check_scope":
                finding, scope = refund_terms(outcome.state.refund_request, views)
            if finding.text:
                lines.append(finding.text)
            if finding.status == "policy":
                policy = await current_policy(request, router, outcome, views, finding.purpose, scope)
                if policy and policy["citations"]:
                    lines.append(policy["response"])
                    if finding.purpose == "tickets":
                        lines.append("实际受理结果请以平台审核为准。" + GUIDE)
                else:
                    status = "unverified"
                    lines.append("暂时无法核验本站退票条件。" + GUIDE)
                continue
            if finding.status != "completed":
                status = finding.status
            elif finding.purpose in {"order", "session"}:
                row = next(v for v in views if v["purpose"] == "order")
                name = await asyncio.to_thread(session_name, reads.programs, row)
                if not name:
                    status = "unverified"
                lines.append(name or "场次暂时无法核验。")
            else:
                completed.append(read_purpose(finding.purpose))
        statuses[item.goal.value] = status
    partial = public_failed or any(v != "completed" for v in statuses.values())
    return replace(outcome, status="partial" if partial else "success",
                   goals=tuple(statuses.items()), lines=tuple(lines), completed_reads=tuple(completed))


async def current_policy(request, router, outcome, views, purpose, refund_scope):
    reads = request.reads
    if not reads.check_conditions or outcome.switch:
        return None
    scope = next((v for v in views if v["purpose"] == "scope"), None)
    if not scope:
        return None
    item, = router.plan((I.REFUND_RULE,))
    fields = view_for("policy", facts=scope)
    if await router.dispatch(item, (fields,), remaining=reads.remaining()):
        mode = "session_condition" if purpose == "tickets" else "rule"
        return await reads.billing_policy(evaluation_mode=mode, refund_scope=refund_scope)
    return None
