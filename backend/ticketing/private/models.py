"""Types for synthetic order snapshots and scoped reads."""
import re
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from hashlib import sha256
from typing import Mapping, Annotated, Generic, Literal, TypeVar

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

Key = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]
Amount = Annotated[int, Field(ge=0, lt=2**63)]
Positive = Annotated[int, Field(gt=0, lt=2**63)]


class NoMatchingOrder(Exception):
    """Only a trusted, already account-scoped provider can certify an empty set."""


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)


def instant(value: str) -> str:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                        r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value):
        raise ValueError("invalid timestamp")
    try:
        utc = datetime.fromisoformat(value).astimezone(timezone.utc)
    except OverflowError:
        raise ValueError("timestamp out of range") from None
    return utc.isoformat(timespec="microseconds").replace("+00:00", "Z")


Instant = Annotated[str, AfterValidator(instant)]


class Record(StrictModel):
    order_ref: Key
    updated_at: Instant


class Access(Record):
    source: Literal["mock_access"]
    owner_user_id: Key
    access_version: Positive
    visible_fields: list[str]


class Item(Record):
    source: Literal["mock_order"]
    record_version: Positive
    item_ref: Key
    tier_id: Key
    quantity: Positive
    ticket_type: Key | None = None
    face_unit_fen: Amount | None = None
    deal_unit_fen: Amount | None = None
    allocated_discount_fen: Amount | None = None
    refunded_qty: Amount | None = None
    pending_refund_qty: Amount | None = None


class Payment(Record):
    source: Literal["mock_payment"]
    record_version: Positive
    payment_ref: Key
    state: Literal["PAID", "UNPAID"]
    paid_fen: Amount | None = None


class Issuance(Record):
    source: Literal["mock_issuance"]
    record_version: Positive
    issuance_ref: Key
    state: Literal["PROCESSING", "ISSUED", "FAILED"]
    issued_face_total_fen: Amount | None = None


class Refund(Record):
    source: Literal["mock_refund"]
    record_version: Positive
    refund_ref: Key
    item_ref: Key | None = None
    quantity: Positive | None = None
    state: Literal["APPLIED", "PROCESSING", "FAILED", "CREDITED"]
    requested_fen: Amount | None = None
    credited_fen: Amount | None = None
    credited_at: Instant | None = None
    credit_source: Literal["mock_settlement"] | None = None


class Order(Record):
    source: Literal["mock_order"]
    order_no: Key
    program_id: Key
    station_id: Key
    session_id: Key
    created_at: Instant
    order_state: Literal["OPEN", "CANCELLED"]
    business_version: Positive
    access: Access
    items: list[Item]
    issuances: list[Issuance] = Field(default_factory=list, max_length=1)
    refunds: list[Refund] = Field(default_factory=list)
    payments: list[Payment] = Field(default_factory=list, max_length=1)


class Bundle(StrictModel):
    version: int = Field(ge=1, le=1)
    simulated: bool = Field(exclude=True)
    orders: list[Order]


def catalog_digest(path):
    # Only sealed public catalogs can be paired with a private snapshot.
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal")):
        raise ValueError("catalog is not sealed")
    return sha256(path.read_bytes()).hexdigest()


@dataclass(frozen=True)
class Snapshot:
    path: Path
    catalog: Path
    catalog_digest: str
    revisions: Mapping[tuple[str, str], tuple[str, int, str]] = field(repr=False)
    retired: frozenset[tuple[str, str]] = field(repr=False)


@dataclass(frozen=True)
class AccessDecision:
    outcome: str


@dataclass(frozen=True)
class OrderRef:
    ref: str = field(repr=False)
    access_version: int


@dataclass(frozen=True)
class Evidence:
    source: str
    updated_at: str
    version: int


T = TypeVar("T")


@dataclass(frozen=True)
class ReadResult(Generic[T]):
    outcome: str
    value: T | None = field(default=None, repr=False)
    business_version: int | None = None
    missing_fields: tuple[str, ...] = ()
    evidence: tuple[Evidence, ...] = ()


@dataclass(frozen=True)
class Part:
    table: str
    key: str
    source: str
    fields: tuple[str, ...]
    states: tuple[str, ...] = ()


PARTS = {
    "refund": Part("refunds", "refund_ref", "mock_refund",
                   ("state", "quantity", "requested_fen", "credited_fen", "credited_at", "credit_source"),
                   ("APPLIED", "PROCESSING", "FAILED", "CREDITED")),
    "issuance": Part("issuances", "issuance_ref", "mock_issuance", ("state", "issued_face_total_fen"),
                     ("PROCESSING", "ISSUED", "FAILED")),
    "payment": Part("payments", "payment_ref", "mock_payment", ("state", "paid_fen"), ("UNPAID", "PAID")),
    "order": Part("orders", "order_ref", "mock_order",
                  ("program_id", "station_id", "session_id", "created_at", "order_state")),
    "item": Part("order_items", "item_ref", "mock_order", ("tier_id", "quantity", "ticket_type",
                  "face_unit_fen", "deal_unit_fen", "allocated_discount_fen", "refunded_qty", "pending_refund_qty")),
}
ALL_FIELDS = frozenset(f"{name}.{key}" for name, spec in PARTS.items() for key in spec.fields) | {"order.number_tail"}
