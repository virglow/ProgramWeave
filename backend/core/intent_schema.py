"""3.1 识别器的输入输出。这里的实体都尚未经过业务服务核验。"""
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from core.intent_recognizer import UrgencyLevel

DICTIONARY = Path(__file__).resolve().parents[1] / "config/ticket_intents.json"


class TicketIntent(StrEnum):
    GREETING = "greeting"
    SERVICE_GUIDE = "service_guide"
    TECHNICAL_LOGIN = "technical_login"
    TECHNICAL_ERROR = "technical_error"
    FEEDBACK = "feedback"
    PROGRAM_SEARCH = "program_search"
    STATION_QUERY = "station_query"
    SESSION_QUERY = "session_query"
    TICKET_PRICE = "ticket_price"
    SALE_TIME = "sale_time"
    VENUE_INFO = "venue_info"
    PROGRAM_COMPARE = "program_compare"
    PURCHASE_RULE = "purchase_rule"
    REAL_NAME_RULE = "real_name_rule"
    ATTENDEE_CHANGE = "attendee_change"
    ENTRY_RULE = "entry_rule"
    TICKET_CREDENTIAL = "ticket_credential"
    REFUND_RULE = "refund_rule"
    REFUND_FEE_RULE = "refund_fee_rule"
    RESCHEDULE_RULE = "reschedule_rule"
    EVENT_CHANGE = "event_change"
    ORDER_QUERY = "order_query"
    PAYMENT_STATUS = "payment_status"
    ISSUANCE_STATUS = "issuance_status"
    REFUND_STATUS = "refund_status"
    REFUND_CHECK = "refund_check"
    ORDER_CANCEL = "order_cancel"
    COMPLAINT = "complaint"
    HUMAN_HANDOFF = "human_handoff"
    OTHER = "other"


class Definition(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    group: Literal["general", "program", "policy", "billing", "escalation"]
    description: str = Field(min_length=1)
    examples: list[str] = Field(min_length=5, max_length=8)


def load_dictionary(path: Path = DICTIONARY):
    definitions = TypeAdapter(dict[TicketIntent, Definition]).validate_json(path.read_bytes())
    if set(definitions) != set(TicketIntent) - {TicketIntent.OTHER}:
        raise ValueError("票务字典与意图枚举不一致")
    examples = [sample for definition in definitions.values() for sample in definition.examples]
    if not all(examples) or len(set(examples)) != len(examples):
        raise ValueError("票务模板不能为空或重复")
    return definitions


class IntentContext(BaseModel):
    """调用方提供已校验、未过期的状态。pending_action 仅表示唯一待确认动作。"""
    model_config = ConfigDict(extra="forbid", frozen=True)
    user_id: str = ""
    conv_id: str = ""
    active_intent: TicketIntent | None = None
    candidate_ids: tuple[str, ...] = ()
    pending_action: Literal["order_cancel"] | None = None
    state_version: str = ""
    summary: str = Field(default="", max_length=800)


@dataclass
class TicketIntentResult:
    intent: TicketIntent
    intent_group: str
    confidence: float
    intent_confidence: float
    entities: dict[str, list[str | int]]
    source_scores: dict[str, float]
    source_predictions: dict[str, TicketIntent]
    embedding_source: str
    urgency: UrgencyLevel = UrgencyLevel.LOW
    dialogue_acts: list[str] = field(default_factory=list)
    secondary_intents: list[TicketIntent] = field(default_factory=list)
    restrictions: list[str] = field(default_factory=list)
    corrections: list[str] = field(default_factory=list)
    needs_clarification: bool = False
    clarification_reason: str = ""
    degraded: bool = False
    cache_hit: bool = False
    latency_ms: float = 0.0
    reasoning: str = ""


@dataclass(frozen=True)
class Prediction:
    intent: TicketIntent = TicketIntent.OTHER
    score: float = 0.0
    failed: bool = False
