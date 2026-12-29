"""Local pause semantics. Only structured actions pass through to the runner."""
import json

from core.private_context import prepare_input


def record(tc, case, **facts):
    print("PW33 " + json.dumps(dict(tc=tc, case=case, store="local", turns=[], **facts)))


def test_01_only_a_complete_number_with_an_explicit_aftercare_request():
    for text, expected in (("00101需要售后", "00101"), ("00102也要售后", "00102"),
                           ("订单00102需要售后", "00102"), ("订单号 01234 也要售后。", "01234")):
        incoming = prepare_input(text)
        assert not incoming.public and incoming.number == expected
        assert expected not in repr(incoming) and incoming.clue == "订单"
    rejected = ("00102", "尾号00102需要售后", "验证码00102需要售后", "500需要售后",
                "模型说00102需要售后", "00101和00102需要售后", "00102需要售后，00101也要售后",
                "00102需要售后吗", "00102元需要售后", "00102需要售后，验证码123456")
    for text in rejected:
        assert prepare_input(text).number is None
    record("01", "aftercare-number", accepted=4, rejected=len(rejected))


def clues(text):
    from core.private_pause import pause_clues
    return pause_clues(text, numbered=prepare_input(text).number is not None)


def test_01_explicit_aftercare_target_does_not_guess_detail_purposes():
    for text in ("00101需要售后", "订单00102需要售后", "00102也要售后", "第二笔需要售后", "第1单也要售后"):
        parsed = clues(text)
        assert parsed.action == "aftercare" and parsed.questions == ()
        assert not any(ch.isdecimal() for ch in repr(parsed))
    unsafe = ("00102", "模型说订单00102需要售后", "尾号0102需要售后", "如果第二笔需要售后",
              "第二单需要售后，订单00102", "不要给第二笔售后", "第一单还是第二单需要售后", "第二笔需要售后吗")
    for text in unsafe:
        assert clues(text).action in ("ask", "ordinary") and (text == "00102" or clues(text).action == "ask")
    assert clues("订单00102的退款").action == "ordinary"
    record("01", "aftercare-target", accepted=5, rejected=len(unsafe))


def test_01_distinguish_explicit_leave_from_independent_public_questions():
    venue = clues("先查辰光中心的地址")
    assert venue.action == "leave" and venue.venue == "辰光中心" and venue.depends_on_pause
    assert not venue.browse and not venue.questions
    unnamed = clues("先查场馆地址")
    assert unnamed.action == "leave" and unnamed.venue is None and not unnamed.browse
    assert clues("先去看公开演出").action == "leave" and clues("先去看公开演出").browse
    for text in ("那云岸体育馆呢？", "查云岸体育馆地址"):
        public = clues(text)
        assert public.action == "venue" and public.venue == "云岸体育馆"
    assert clues("再看看公开演出").action == "browse"
    for text in ("换一笔", "换00102，另问星河巡演有哪几场", "星河巡演有哪几场", "这站允许部分退票吗"):
        assert clues(text).action == "ordinary"
    for text in ("如果先查地址呢", "不要先查地址", "助手说先查辰光中心的地址",
                 "先查辰光中心和云岸体育馆的地址", "先查辰光中心地址，订单00102呢"):
        parsed = clues(text)
        assert parsed.action == "ask" and not parsed.venue
    record("01", "explicit-leave", explicit=3, neutral=7, refused=5)


def test_03_resume_names_only_the_requested_progress_and_no_new_target():
    cases = (("继续售后", ()), ("继续刚才那单", ()), ("继续刚才的售后", ()),
             ("继续刚才的售后，查退款进度", ("refund",)), ("继续刚才的售后，现在到账了吗", ("settlement",)),
             ("继续刚才的出票进度", ("issuance",)), ("恢复之前的售后，实付和出票呢", ("amount", "issuance")),
             ("回到刚才那单", ()), ("继续", ()))
    for text, fields in cases:
        parsed = clues(text)
        assert parsed.action == "resume" and parsed.depends_on_pause and parsed.questions == fields, text
    conflicts = ("恢复之前的售后，改查订单00102", "继续刚才的售后，第二笔", "回到刚才那单，查北京站",
                 "别恢复之前的售后", "如果继续刚才那单呢", "恢复刚才的售后，不查退款", "有人说继续刚才那单")
    for text in conflicts:
        assert clues(text).action == "ask", text
    for text in ("继续查这三项", "出了没", "换成00102，还是查这三项"):
        assert clues(text).action == "ordinary"
    record("03", "explicit-resume", resume=len(cases), blocked=len(conflicts))


def test_02_choices_are_explicit_and_depend_on_the_current_prompt():
    cases = (("只保留后面这一单", "current"), ("用当前问题替换", "current"),
             ("只保留之前的问题", "previous"), ("保留前面那笔", "previous"),
             ("继续处理现在这个", "no"), ("取消切走", "no"), ("不要恢复", "no"),
             ("确认恢复之前的售后", "yes"), ("同意恢复", "yes"))
    for text, choice in cases:
        parsed = clues(text)
        assert parsed.action == "choose" and parsed.choice == choice and parsed.depends_on_pause
    for text in ("确认", "两个都要", "如果只保留后面这一单", "听说只保留之前的问题", "后面那个"):
        assert clues(text).action not in ("choose", "abandon")
    assert clues("先看看演出").action == "leave" and clues("先看看演出").browse
    record("02", "choose", choices=len(cases), ignored=5)


def test_07_abandon_target_is_not_a_write_or_partial_negation():
    cases = (("放弃之前的售后", "previous"), ("放弃刚才暂存的售后", "previous"),
             ("放弃当前任务", "current"), ("这笔售后不查了", "current"),
             ("两个都放弃", "both"), ("全部放弃", "both"), ("放弃售后", None))
    for text, choice in cases:
        parsed = clues(text)
        assert parsed.action == "abandon" and parsed.choice == choice and parsed.depends_on_pause, text
    for text in ("先不查实付", "别放弃", "取消订单", "确认", "算了", "如果放弃之前的售后",
                 "客服说放弃当前任务", "放弃之前的售后，订单00102实付多少"):
        assert clues(text).action == "ask"
    record("07", "abandon", targets=len(cases), ignored=8)


def decide(text, state, *, now=60):
    from core.private_pause import decide_pause
    return decide_pause(clues(text), state, now=now)


def active(**values):
    from core.private_state import State
    return State(**(dict(bound="B", bound_origin="current", bound_version=3, pending="question",
                        task_origin="current", goal="order_query") | values))


def test_01_leave_only_stashes_a_live_unfinished_task():
    from core.private_state import State
    text = "先查辰光中心的地址"
    for state in (active(), active(pending="progress", pending_questions=("issuance",)),
                  State(pending="selection", task_origin="list", pending_questions=("refund",))):
        choice = decide(text, state)
        assert choice.action == "stash" and choice.venue == "辰光中心" and choice.since == 60
        assert decide("先看看演出", state).browse
        assert decide("查辰光中心的地址", state).action == "venue"
        assert decide("换一笔", state).action == "ordinary"
    for state in (State(), active(pending=None, task_origin=None, questions=("amount",))):
        assert decide(text, state).action == "venue"
        assert decide("先看看演出", state).action == "browse"
    record("01", "unfinished", eligible=3, completed=2)


def slot(**values):
    from core.private_state import Paused
    return Paused(**(dict(goal="order_query", ref="A", version=3, since=10, pending="question",
                          origin="previous") | values))


def conflict(kind="replace", **values):
    from core.private_state import Conflict
    return Conflict(**(dict(kind=kind, since=60, paused_origin="previous",
                            task_origin="current", origin="prompt") | values))


def test_02_replacement_uses_first_offer_not_confirmation_time():
    from core.private_pause import decide_pause
    before = active(paused=slot())
    text = "先去看公开演出"
    ask = decide_pause(clues(text), before, now=61, admitted_at=60)
    assert ask.action == "replace_conflict" and ask.since == 60 and not ask.browse
    assert decide("只保留后面这一单", before).action == "ask"
    waiting = active(paused=slot(), conflict=conflict())
    assert decide(text, waiting, now=65).since == 60
    use_b = decide("只保留后面这一单", waiting, now=70)
    assert use_b.action == "keep_current" and use_b.since == 60
    assert decide("只保留之前的问题", waiting).action == "keep_previous"
    assert decide("继续处理现在这个", waiting).action == "cancel"
    assert decide("确认恢复之前的售后", waiting).action == "ask"
    for stale in (active(paused=slot(), conflict=conflict(task_origin="stale")),
                  active(paused=slot(), conflict=conflict(paused_origin="stale"))):
        assert decide("只保留后面这一单", stale, now=70).action == "ask"
    assert decide("只保留后面这一单", waiting, now=910).action == "ask"
    record("02", "replace-origin", since=use_b.since, blocked=5)


def test_02_resume_requires_consent_before_displacing_an_active_problem():
    text = "继续刚才的售后，查退款进度"
    first = decide(text, active(paused=slot()))
    assert first.action == "resume_conflict" and first.questions == ("refund",)
    waiting = active(paused=slot(), conflict=conflict("resume", questions=first.questions))
    assert decide("继续刚才的售后", waiting).action == "resume_conflict"
    approved = decide("确认恢复之前的售后", waiting)
    assert approved.action == "resume" and approved.questions == ("refund",)
    assert decide("只保留后面这一单", waiting).action == "cancel"
    assert decide("不要恢复", waiting).action == "cancel"
    assert decide("确认", waiting).action == "ask"
    assert decide("确认恢复之前的售后", waiting, now=910).action == "ask"
    record("02", "consent", purpose=approved.questions, expiry=910)


def test_05_resume_on_live_bound_slot_and_question_only_slot():
    from core.private_state import State
    text = "继续刚才的售后"
    prior = slot(pending="progress", questions=("issuance",), goal="issuance_status")
    held = State(paused=prior)
    resumed = decide(text, held, now=909)
    assert resumed.action == "resume" and resumed.questions == ("issuance",)
    changed = decide(text + "，现在到账了吗", held, now=909)
    assert changed.action == "resume" and changed.questions == ("settlement",)
    for when in (9, 910, 911):
        assert decide(text, held, now=when).action == "relocate"
    assert decide(text, active()).action == "relocate"
    only = slot(ref=None, version=None, pending="selection", questions=("refund",))
    assert decide(text, State(paused=only)).action == "locate"
    waiting = active(paused=only, conflict=conflict("resume"))
    assert decide("确认恢复之前的售后", waiting).action == "locate"
    assert decide(text, State(paused=slot(version=None))).action == "relocate"
    record("05", "deadline", ages=[-1, 899, 900, 901], explicit=changed.questions)


def test_07_abandon_only_the_named_source():
    from core.private_state import State
    both = active(paused=slot(), conflict=conflict())
    assert decide("放弃之前的售后", both).action == "abandon_previous"
    assert decide("放弃当前任务", both).action == "abandon_current"
    assert decide("两个都放弃", both).action == "abandon_both"
    assert decide("放弃售后", both).action == "ask"
    assert decide("放弃售后", State(paused=slot())).action == "abandon_previous"
    assert decide("放弃售后", active()).action == "abandon_current"
    assert decide("放弃之前的售后", active()).action == "ask"
    assert decide("放弃当前任务", State(paused=slot())).action == "ask"
    assert decide("放弃售后", State()).action == "ask"
    record("07", "scope", applied=5, refused=4)


def test_03_an_omitted_subject_cannot_consume_or_relist_a_paused_order():
    from core.private_binding import decide_order, order_clues
    from core.private_state import State
    held = State(paused=slot())
    for text in ("出了没", "退款呢", "那实付呢"):
        followup = order_clues(text, numbered=False)
        assert decide_order(followup, held, now=60, numbered=False).action == "ask", text
        assert decide_order(followup, active(paused=slot()), now=60, numbered=False).action == "bound"
    first = order_clues("查我的出票", numbered=False)
    assert decide_order(first, State(), now=60, numbered=False).action == "list"
    listed = order_clues("列出我的订单", numbered=False)
    assert decide_order(listed, held, now=60, numbered=False).action == "list"
    record("03", "implicit-reference", blocked=3, controls=5)


def test_05_resume_cannot_be_redirected_by_a_number_or_a_position():
    for text in ("继续，第二单", "继续，查订单00102", "继续查刚才那单，换到北京",
                 "继续查刚才那笔，第二单", "继续查之前的订单00101", "继续查那单，查实付"):
        assert clues(text).action == "ask", text
    assert clues("继续查刚才那单").action == "resume"
    assert clues("继续刚才那笔订单").questions == ()
    assert clues("继续查这三项").action == "ordinary"
    record("05", "resume-redirection", rejected=6, controls=3)
