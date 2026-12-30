"""Standalone examples for the v0.1.0 selection. No service, model or order data."""

from datetime import date

import pytest

from application.handoff_template import bind, render
from application.private_receipt import Stop
from core.compare_input import Comparison, pair
from core.mixed_intents import split
from core.ticket_profile import ticket_profile
from core.weather_input import fields_for_weather, forecast_day
from tooling.ticket.weather_contract import PROVIDER, declaration, temperatures


QUESTION = "对比上海站320元档两张和北京站460元档一张，预算800元"


def test_versioned_runtime():
    old = ticket_profile("beta")
    current = ticket_profile("v0.1.0")
    assert current.version == "v0.1.0"
    assert old.prefix != current.prefix and old.cookie != current.cookie


@pytest.mark.parametrize("question,codes,private", [
    ("上海站场馆地址，查我的退款进度", ["venue_info"], "查我的退款进度"),
    ("北京明天天气，查我的退款进度", ["weather"], "查我的退款进度"),
    ("北京明天天气，上海后天气温，查我的退款进度", ["weather", "weather"], "查我的退款进度"),
])
def test_separate_public_and_owned_questions(question, codes, private):
    plan = split(question, formal=True)
    assert [q.code for q in plan.public] == codes
    assert plan.private == private and plan.position == len(codes)
    assert not plan.blocked


def test_per_option_counts_and_shared_budget():
    choices = pair(QUESTION)
    assert [(c.city, c.price_fen, c.quantity, c.budget_fen) for c in choices] == [
        ("上海", 32000, 2, 80000), ("北京", 46000, 1, 80000),
    ]


@pytest.mark.parametrize("counts,expected", [
    ("各买两张", (2, 2)),
    ("分别两张和三张", (2, 3)),
])
def test_shared_or_separate_quantities(counts, expected):
    choices = pair(f"比较上海站和北京站{counts}，预算800元")
    assert tuple(c.quantity for c in choices) == expected


def test_one_sided_edit_preserves_the_other_choice():
    original = Comparison(choices=pair(QUESTION), shown_at=1.0)
    left, right = original.edit("北京站改成380元档")
    assert left == original.choices[0]
    assert (right.city, right.price_fen, right.quantity) == ("北京", 38000, 1)
    assert original.choices[1].price_fen == 46000


def test_ask_for_a_second_choice():
    assert pair("比较上海站票价") == ()


def test_handoff_copy_distinguishes_evidence_and_request():
    receipt = dict(handoff_trigger="requested", summary=[
        ("reported", "not_received"), ("verified", "issued"), ("gap", "delivery"),
    ])
    bind(receipt)
    result = render(receipt)
    assert "未接通人工，未建单" in result["copy_text"]
    assert "用户自述：用户反馈暂未收到票" in result["copy_text"]
    assert "已核实：平台已出票" in result["copy_text"]
    assert result["gaps"] and result["gaps"][0] in result["copy_text"]


def test_changed_summary_requires_new_binding():
    receipt = dict(handoff_trigger="requested", summary=[("verified", "issued")])
    bind(receipt)
    receipt["summary"] = [("verified", "issuing")]
    with pytest.raises(Stop):
        render(receipt)


@pytest.mark.parametrize("clause,expected", [
    ("明天上海天气", (("city", "上海"), ("day", "明天"))),
    ("北京后天气温", (("city", "北京"), ("day", "后天"))),
    ("明天天气", ()),
    ("广州明天天气", ()),
    ("不要查北京明天天气", None),
    ("上海站场馆地址", None),
])
def test_weather_needs_explicit_public_fields(clause, expected):
    assert fields_for_weather(clause) == expected


@pytest.mark.parametrize("text,expected", [
    ("明天", date(2028, 1, 1)), ("1月6日", date(2028, 1, 6)),
    ("1月7日", None), ("昨天", None), ("2月31日", None),
])
def test_forecast_window_at_year_boundary(text, expected):
    assert forecast_day(text, date(2027, 12, 31)) == expected


def test_public_tool_contract():
    tool = declaration()
    assert tool["name"] == "city_daily_weather"
    assert tool["annotations"]["readOnlyHint"]
    inputs = tool["inputSchema"]
    assert set(inputs["properties"]) == set(inputs["required"]) == {"city_code", "date"}
    assert not inputs["additionalProperties"]


def test_weather_result_must_match_the_request():
    args = dict(city_code="310000", date="2028-01-02")
    row = dict(args, source=PROVIDER, unit="°C", minimum=3.0, maximum=9.5)
    assert temperatures(row, args, PROVIDER) == (3.0, 9.5)
    for changed in (dict(city_code="110000"), dict(maximum=2), dict(unit="°F")):
        with pytest.raises(ValueError):
            temperatures(row | changed, args, PROVIDER)
