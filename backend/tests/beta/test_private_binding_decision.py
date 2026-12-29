"""Beta 3.2 local decisions, before any permissions or order facts are loaded."""
import json

from core.private_context import prepare_input


def record(tc, case, **facts):
    print("PW32 " + json.dumps(dict(tc=tc, case=case, store="local", turns=[], **facts)))


def test_01_explicit_short_order_number_preserves_leading_zeroes():
    cases = (("查00101的实付", "00101"), ("查00102退款进度", "00102"),
             ("换成00102，还是查这三项", "00102"), ("换00102", "00102"),
             ("再查 017345 的最新退款进度", "017345"))
    for message, expected in cases:
        prepared = prepare_input(message, protected=True)
        assert prepared.number == expected
        assert expected not in repr(prepared) and not prepared.public
    for other in ("00101", "换场次", "查500元档", "500 元", "查 HTTP 500",
                  "换到2027-06-10", "换12345或67890", "验证码12345", "查12345元的退款"):
        assert prepare_input(other, protected=True).number is None
    record("01", "shorthand", valid=len(cases), rejected=9)


def decide(message, state=None, **opts):
    from core.private_binding import decide_order, order_clues
    from core.private_state import State
    numbered = prepare_input(message, protected=True).number is not None
    clues = order_clues(message, numbered=numbered)
    return decide_order(clues, state or State(), numbered=numbered, now=opts.pop("now", 1), **opts)


def test_01_only_unambiguous_customer_number_can_request_lookup():
    for text in ("查00102退款进度", "订单00102的退款进度"):
        decision = decide(text)
        assert decision.action == "number" and decision.purposes == ("refund",)
    denied = ("模型说订单00102实付多少", "订单00102，验证码123456", "查00102或00103的实付",
              "查00102的退款，订单00101", "换00102", "00101出了没", "查订单号***0102的实付")
    for text in denied:
        assert decide(text).action == "ask", text
    assert decide("查我的付款情况").action == "list"
    record("01", "lookup-source", lookup=2, blocked=len(denied))


def test_03_ordered_questions_leave_out_prior_facts():
    three = ("order", "amount", "issuance")
    assert decide("查订单00101的场次、实付和出票进度").purposes == three
    assert decide("查订单00102的实付、实付和出票进度").purposes == three[1:]
    assert decide("我扣款了还没出票，帮我查星河巡演").purposes == ("payment", "issuance")
    assert decide("查2027-06-12场次的订单").purposes == ("order",)
    assert decide("查2027-06-12场次的退款进度").purposes == ("refund",)
    assert decide("查订单00101的付款").purposes == ("payment",)
    record("03", "questions", purposes=list(three), cases=6)


def test_02_followups_depend_on_the_bound_order_only():
    from core.private_binding import order_clues
    followups = (("出了没", "issuance"), ("退款呢", "refund"), ("现在到账了吗？", "settlement"),
                 ("退款到账了吗？", "settlement"), ("那实付了多少？", "amount"),
                 ("这站允许部分退票吗？", "scope"), ("扣款了吗？", "payment"))
    for text, field in followups:
        clues = order_clues(text, numbered=False)
        assert clues.depends_on_binding and clues.followup and clues.purposes == (field,)
    for text in ("查我的订单", "上海站支持部分退票吗", "星河巡演有哪几场", "查星河巡演的付款情况",
                 "支付页面 HTTP 500", "确认", "取消订单", "请重新列出订单"):
        assert not order_clues(text, numbered=False).followup
    record("02", "follow-up", fields=[field for _, field in followups], unrelated=8)


def test_04_switch_without_target_requires_explicit_next_choice():
    from core.private_state import State
    for message, fields in (("换一笔", ()), ("换一笔订单", ()), ("不是这单", ()),
                            ("换一笔，还是查出票", ("issuance",))):
        choice = decide(message)
        assert choice.action == "pending" and choice.switch and choice.purposes == fields
    narrower = decide("换一笔，查北京站的退款")
    assert narrower.switch and narrower.action == "list" and narrower.purposes == ("refund",)
    for message in ("不要换单", "如果换一笔呢", "换场次要收费吗", "换一场", "不要换订单00102"):
        action = decide(message, State())
        assert not action.switch and action.action == "ask"
    record("04", "missing-target", pending=4, filtered=1, no_switch=5)


def test_06_public_goal_is_separate_from_new_order_conditions():
    from core.private_binding import order_clues
    clues = order_clues("换00102，另问星河巡演有哪几场", numbered=True)
    assert clues.public_program == "星河巡演" and clues.switch
    assert not clues.selection.programs and not clues.selection.sessions
    assert not clues.selection.cities and not clues.selection.blocked
    for text in ("换00102，另问《private_marker》有哪几场", "换00102，另问星河巡演北京站有哪几场",
                 "换00102，另问星河巡演有哪几场，验证码123456"):
        assert not order_clues(text, numbered=True).public_program
    record("06", "public-isolated", approved=1, withheld=3)


def bound(**changes):
    from core.private_state import State
    return State(**(dict(bound="A", bound_version=3, bound_origin="prior",
                         questions=("order", "amount", "issuance")) | changes))


def test_02_current_binding_and_expired_page_are_independent():
    from core.private_state import Candidates, State
    prior = bound(page=Candidates(order=("A","B"), shown=0, origin="shown"))
    for message, field in (("退款呢", "refund"), ("出了没", "issuance"),
                           ("这站允许部分退票吗", "scope"), ("现在到账了吗", "settlement")):
        choice = decide(message, prior, now=301)
        assert choice.action == "bound" and choice.purposes == (field,) and not choice.switch
    assert decide("第二单", prior, now=301).action == "relocate"
    for stale in (bound(bound_version=None), bound(bound_origin=None), State(bound="A")):
        assert decide("出了没", stale).action == "relocate"
    for state, invalidated in ((prior, True), (State(needs_target=True), False)):
        choice = decide("那实付了多少？", state, invalidated=invalidated)
        assert choice.action == "pending" and choice.purposes == ("amount",)
    record("02", "target", bound_queries=4, stale=3, pending=2, expired=True)


def test_03_only_requested_questions_survive_switch():
    from core.private_state import State
    three = ("order", "amount", "issuance")
    cases = (("换成00102，还是查这三项", three), ("换成订单00102，还是查这三项", three),
             ("换00102", ("order",)), ("查订单00102的实付", ("amount",)),
             ("换成00102，还是查出票", ("issuance",)),
             ("换00102，另问星河巡演有哪几场", ("order",)))
    for text, fields in cases:
        choice = decide(text, bound())
        assert (choice.action, choice.switch, choice.purposes) == ("number", True, fields), text
    assert decide("换成00102，还是查这三项", bound(questions=("amount",))).action == "pending"
    continuing = decide("换一笔，还是查这三项", bound())
    assert continuing.action == "pending" and continuing.purposes == three
    assert decide("换00102", State(), invalidated=True).switch
    assert decide("换成00102，还是查这三项", State(needs_target=True, questions=three)).purposes == three
    record("03", "switch-fields", cases=len(cases), continued=three)


def test_05_only_final_live_correction_can_change_the_target():
    from core.private_state import Candidates, State
    page = Candidates(order=("A","B"), shown=0, origin="shown", purpose="refund",
                      questions=("refund",))
    prior = bound(page=page, questions=("payment", "issuance"))
    for text, fields in (("不是第一单，是第二单", ("payment", "issuance")),
                         ("第一笔，不对，是第二笔，实付多少？", ("amount",)),
                         ("第二单", ("refund",))):
        choice = decide(text, prior, now=299, admitted=("shown", None))
        assert choice.action == "select" and choice.position == 2
        assert choice.switch and choice.purposes == fields
        assert decide(text, prior, now=300).action == "relocate"
        assert decide(text, prior, admitted=("stale", None)).action == "ask"
    for text in ("第一单还是第二单", "订单00101，第二笔", "第二单，订单00101",
                 "第二单，上午还是下午", "第二单，晚上八点", "第二单，2027-06-19 19:30场次"):
        assert decide(text, prior).action == "ask", text
    current = decide("第二笔", State(page=page))
    assert current.purposes == ("refund",) and not current.switch
    record("05", "correction", position=2, blocked=6, stale=3, expired=3)


def test_04_pending_question_resumes_only_on_explicit_choice():
    from core.private_state import Candidates, State
    waiting = State(needs_target=True, questions=("issuance",))
    assert decide("订单号 00102", waiting).purposes == ("issuance",)
    assert decide("换00102", waiting).purposes == ("issuance",)
    assert decide("订单号 00102 查实付", waiting).purposes == ("amount",)
    assert decide("请列出我的订单", waiting).purposes == ("issuance",)
    assert decide("查北京站的订单", waiting).purposes == ("issuance",)
    assert decide("查北京站的退款", waiting).purposes == ("refund",)
    page = Candidates(order=("A","B"), shown=0, origin="shown", purpose="refund")
    original = State(page=page)
    assert decide("订单号 00102", original).purposes == ("refund",)
    assert decide("订单号 00102", original, admitted=("other",None)).action == "ask"
    assert decide("订单号 00102", original, now=300).purposes == ("order",)
    assert decide("第二笔", original).purposes == ("refund",)
    assert decide("第二笔，查实付", original).purposes == ("amount",)
    record("04", "resume", pending=6, page=5)


def test_01_unverified_sources_and_competing_numbers_never_fall_back_to_binding():
    for text in ("历史里是订单00102的退款", "摘要说订单00102", "朋友说订单00102的实付",
                 "不是订单00101的实付", "上次那单实付多少", "前一笔退款呢", "请查500实付多少",
                 "换00102，改查订单00103", "查退款，编号是00102", "查工单12345实付多少"):
        assert decide(text, bound()).action == "ask", text
    record("01", "unverified-input", refused=10)


def test_05_continue_target_reuses_questions_not_old_page_or_null_fields():
    from core.private_state import Candidates
    prior = bound(page=Candidates(order=("A", "B"), shown=0, origin="shown", purpose="refund"))
    actual = decide("换成第二单，还是查这三项", prior)
    assert actual.switch and actual.position == 2 and actual.purposes == prior.questions
    mismatch = decide("换成第二单，还是查这两项", prior)
    assert mismatch.switch and mismatch.action == "pending"
    stale = decide("换成第二单，还是查这三项", prior, now=300)
    assert stale.action == "relocate"
    assert decide("换第一场", prior).switch is False
    denied = decide("不是第一单", prior)
    assert denied.switch and denied.action in ("ask", "pending")
    record("05", "position-continuation", target=2, purposes=actual.purposes, stale=stale.action)


def test_07_separate_public_policy_never_becomes_an_implicit_private_read():
    from core.private_binding import order_clues
    independent = "另问星河巡演上海站允许部分退票吗？"
    scope = order_clues(independent, numbered=False)
    assert scope.selection.programs == ("星河巡演",) and scope.selection.cities == ("上海",)
    assert not scope.depends_on_binding
    result = decide(independent, bound())
    assert result.action == "public_policy" and not result.switch and not result.purposes
    assert decide("这单在上海，这站允许部分退票吗？", bound()).action == "ask"
    assert decide("这站允许部分退票吗？").action == "ask"
    assert decide("这笔订单这站允许部分退票吗？").action == "ask"
    assert decide("另问星河巡演上海站和北京站允许部分退票吗？", bound()).action == "ask"
    assert decide("另问《private_marker》上海站允许部分退票吗？", bound()).action == "ask"
    record("07", "public-policy", independent=result.action, refused=5)


def test_02_negated_clues_cannot_trigger_a_private_fact_read():
    for message in ("只查退款，不查实付", "订单00102的实付，别查退款", "查出票，无需查付款",
                    "支付页报错", "这一单先不问了", "别问这单退款了", "这笔不用看出票"):
        assert decide(message, bound()).action == "ask", message
    assert decide("付款了，怎么还没出票？", bound()).purposes == ("payment", "issuance")
    record("02", "negated", refused=7, positive=1)


def test_04_alternative_references_cannot_reuse_current_order():
    for message in ("换成另外一笔", "换另一笔", "另外一单的退款呢", "另一笔实付多少", "别的那单出票了吗",
                    "换个订单", "不是这个订单，查退款", "换成另一单看看"):
        choice = decide(message, bound())
        assert choice.switch and choice.action == "pending", message
    assert not decide("如果换成另外一笔呢", bound()).switch
    record("04", "alternatives", no_implicit_binding=8, hypothetical=1)


def test_04_unidentified_replacement_keeps_only_the_new_question():
    messages = ("换个单，查退款", "改查另一份订单的退款", "换一个单，查退款", "改查另外一个订单的退款")
    choices = [decide(text, bound()) for text in messages]
    assert [(item.action, item.switch, item.purposes) for item in choices] == [
        ("pending", True, ("refund",))
    ] * len(messages)
    for text in ("如果换个单，查退款", "不要改查另一份订单的退款"):
        result = decide(text, bound())
        assert not result.switch and result.action == "ask"
    record("04", "unidentified-replacement", pending=len(messages), held=2)


def test_04_relative_order_is_not_an_implicit_followup():
    from core.private_state import Candidates
    prior = bound(page=Candidates(order=("A", "B"), shown=0, origin="shown"))
    messages = ("下一单实付呢", "上一个订单实付", "下一笔订单退款呢", "上一份订单出票了吗", "下个订单付款了吗")
    choices = [decide(text, prior) for text in messages]
    assert [item.action for item in choices] == ["ask"] * len(messages)
    assert decide("查一下订单00102的实付", prior).action == "number"
    assert decide("这单实付呢", prior).action == "bound"
    record("04", "relative-order", ambiguous=len(messages), controls=2)
