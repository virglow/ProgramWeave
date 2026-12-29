from dataclasses import dataclass, field
from enum import StrEnum


class Status(StrEnum):
    SUCCESS = "SUCCESS"
    AMBIGUOUS = "AMBIGUOUS"
    MISSING_INFO = "MISSING_INFO"
    NOT_FOUND = "NOT_FOUND"
    FORBIDDEN = "FORBIDDEN"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True)
class QueryResult:
    status: Status
    data: list[dict] = field(default_factory=list)
    source: str = "mock_program_service"
