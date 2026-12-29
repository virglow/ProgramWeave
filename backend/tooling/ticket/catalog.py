"""只信任与查询及目录层级匹配的公开字段。校验整批后才交给后续步骤。"""
from ticketing.models import QueryResult, Status
from tooling.ticket.contracts import ProgramRow, SessionRow, StationRow, TierRow, ToolError

_KEYS = {ProgramRow: "program_id", StationRow: "station_id", SessionRow: "session_id", TierRow: "tier_id"}


def validate_result(spec, args, result, fields):
    if (not isinstance(result, QueryResult) or not isinstance(result.status, Status)
            or result.source != "mock_program_service" or not isinstance(result.data, list)):
        raise ToolError("invalid_output")
    if result.status == Status.FORBIDDEN:
        raise ToolError("forbidden")
    if result.status == Status.UNAVAILABLE:
        raise ToolError("catalog_unavailable")
    if result.status == Status.NOT_FOUND and result.data:
        raise ToolError("invalid_output")
    if result.status in {Status.NOT_FOUND, Status.MISSING_INFO}:
        # 组合定位可能附带尚不能用于绑定的线索，不能用来授权后续查询。
        return QueryResult(result.status)
    ambiguous = spec.name == "resolve_program_context" and len(result.data) > 1
    if (not result.data or ambiguous != (result.status == Status.AMBIGUOUS)
            or (spec.name == "get_program" and len(result.data) != 1)):
        raise ToolError("invalid_output")
    try:
        rows = [spec.output_schema.model_validate(row).model_dump() for row in result.data]
    except ValueError:
        raise ToolError("invalid_output") from None
    key = _KEYS[spec.output_schema]
    if len({row[key] for row in rows}) != len(rows):
        raise ToolError("invalid_output")
    for row in rows:
        if any(row[k] != args[k] for k in ("program_id", "station_id", "session_id", "city")
               if k in args and k in row):
            raise ToolError("invalid_output")
        if spec.output_schema is SessionRow:
            if any(row[k] != fields[k] for k in ("program_id", "station_id", "city") if fields.get(k)):
                raise ToolError("invalid_output")
            if args.get("on_date") and row["start_at"][:10] != args["on_date"].isoformat():
                raise ToolError("invalid_output")
    return QueryResult(result.status, rows)
