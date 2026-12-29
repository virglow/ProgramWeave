"""演出目录的输入和输出白名单，日期和金额均由可信调用方转换。"""
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.intent_schema import TicketIntent

Text = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\r\n]+$")]
ProgramId = Annotated[str, Field(pattern=r"^P[0-9]{1,16}$")]
StationId = Annotated[str, Field(pattern=r"^ST[0-9]{1,16}$")]
SessionId = Annotated[str, Field(pattern=r"^S[0-9]{1,16}$")]
Price = Annotated[int, Field(ge=0, lt=2**63)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, str_strip_whitespace=True)

    @model_validator(mode="after")
    def public_text(self):
        for value in self.__dict__.values():
            if isinstance(value, str) and re.search(r"订单|扣款|手机号|身份证号|验证码|\d{7,}", value):
                raise ValueError("公开字段中含敏感文本")
        return self


class ToolError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
        self.retryable = code in {"tool_timeout", "catalog_unavailable"}


class Search(Contract):
    name: Text | None = None
    artist: Text | None = None
    program_type: Text | None = None


class ProgramKey(Contract):
    program_id: ProgramId


class Sessions(Contract):
    station_id: StationId
    on_date: date | None = None


class SessionKey(Contract):
    session_id: SessionId


class Resolve(Contract):
    name: Text | None = None
    program_id: ProgramId | None = None
    station_id: StationId | None = None
    city: Text | None = None
    on_date: date | None = None
    price_fen: Price | None = None


class ProgramRow(ProgramKey):
    name: Text
    artist: Text
    program_type: Text


class StationRow(ProgramKey):
    station_id: StationId
    station_name: Text
    city: Text


class SessionRow(StationRow, ProgramRow):
    session_id: SessionId
    venue_name: Text
    venue_address: Text
    start_at: Text
    sale_start_at: Text

    @model_validator(mode="after")
    def check_times(self):
        start, sale = datetime.fromisoformat(self.start_at), datetime.fromisoformat(self.sale_start_at)
        if not start.tzinfo or not sale.tzinfo or sale >= start:
            raise ValueError("无效的开售时间")
        return self


class TierRow(SessionKey):
    tier_id: str = Field(pattern=r"^T[0-9]{1,16}$")
    tier_name: Text
    price_fen: Price


@dataclass(frozen=True)
class TicketToolSpec:
    name: str
    description: str
    input_schema: type[Contract]
    output_schema: type[Contract]
    allowed_goals: frozenset[TicketIntent]
    allowed_roles: frozenset[str]
    read_only: bool
    retry_safe: bool
    timeout_seconds: float = 3.0
