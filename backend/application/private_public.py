"""Server-only public lookups during a pause. No order or conversation parameters."""
from core.entity_extractor import extract_entities
from core.intent_schema import TicketIntent
from core.private_context import view_for
from ticketing.repository import BROWSE_LIMIT
from tooling.ticket.catalog import validate_result
from tooling.ticket.contracts import Contract, ProgramRow, SessionRow, Text, TicketToolSpec, ToolError


class Venue(Contract):
    venue_name: Text


_VENUE = TicketToolSpec("venue_sessions", "按场馆名查询地址", Venue, SessionRow,
                        frozenset({TicketIntent.VENUE_INFO}), frozenset({"program"}), True, True)
_BROWSE = TicketToolSpec("browse_programs", "浏览公开演出", Contract, ProgramRow,
                         frozenset({TicketIntent.PROGRAM_SEARCH}), frozenset({"program"}), True, True)


def lookup(programs, venue):
    try:
        if venue is None:
            rows = validate_result(_BROWSE, {}, programs.browse_programs(), {}).data
            if not 0 < len(rows) <= BROWSE_LIMIT:
                return None
            return dict(kind="catalog", lines=[f"{row['name']} · {row['program_type']}" for row in rows],
                        sources=["catalog:v1"])
        fields = view_for("program", facts={"venue_name": venue})
        args = Venue.model_validate(fields).model_dump()
        if extract_entities(venue).get("venue_name") != [venue]:
            return None
        result = programs.venue_sessions(**args)
        rows = validate_result(_VENUE, args, result, fields).data
    except (ValueError, PermissionError, ToolError, OSError):
        return None
    if not rows or any(row["venue_name"] != venue for row in rows):
        return None
    if len({row["venue_address"] for row in rows}) != 1:
        return None
    row = rows[0]
    return dict(kind="venue", lines=[f"{venue}，{row['venue_address']}。"],
                sources=[row["session_id"] + ":v1"])
