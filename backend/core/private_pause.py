"""Local pause requests and decisions. Never include raw identifiers or free text."""
from dataclasses import dataclass
import re

from core.entity_extractor import extract_entities
from core.private_binding import order_clues
from core.private_context import AFTERCARE_NUMBER


@dataclass(frozen=True)
class PauseClues:
    action: str
    venue: str | None = None
    choice: str | None = None
    questions: tuple[str, ...] = ()
    browse: bool = False

    @property
    def depends_on_pause(self):
        return self.action in {"leave", "choose", "resume", "abandon"}


_AFTERCARE_POSITION = re.compile(r"第\s*[一二三四五两1-5]\s*[单笔]\s*(?:需要|也要)售后[。！!]?")
_BROWSE = re.compile(r"(先)?(?:去|再)?(?:看|查|浏览)(?:看|一下)?(?:公开)?演出")
_VENUE = re.compile(r"(先)?(?:查|看|问|查一下|看看)?(.{0,32}?)的?(?:地址|路线)")
_PROGRESS = r"(?:退款到账|到账|退款|出票|出了没|实付|付款|支付|扣款|付了多少)(?:进度|情况|状态|了|多少|了吗|呢)*"
_RESUME = re.compile(
    r"(?:继续|恢复|回到)(?:查?(?:刚才|之前|原来|刚刚))?(?:暂存)?的?"
    r"(?:(?:那|这)(?:一)?(?:笔|单|个订单)(?:订单)?的?)?(?:售后(?:问题|任务)?|问题|任务)?"
    rf"(?:[，, ]*(?:再)?(?:查|看)?(?:一下)?(?:现在)?(?P<fields>{_PROGRESS}(?:[和及、]{_PROGRESS})*))?"
)
_CHOICE = re.compile(
    r"(?P<previous>只?保留(?:之前|原来|前面|暂存|前者)(?:的|那一?|这一?)?(?:笔|单|问题|售后|任务)?)"
    r"|(?P<current>只?保留(?:后面|当前|现在|后者)(?:的|那一?|这一?)?(?:笔|单|问题|售后|任务)?"
    r"|用当前(?:的)?(?:问题|任务)替换)"
    r"|(?P<yes>(?:确认|同意)恢复(?:之前的售后|之前的问题|之前的任务)?)"
    r"|(?P<no>继续处理现在这个|取消切走|取消恢复|不要恢复|不恢复|先不恢复)"
)
_ABANDON = re.compile(
    r"(?P<previous>只?放弃(?:之前|刚才暂存|刚才|暂存|前面)的?(?:售后|任务|问题)(?:问题|任务)?)"
    r"|(?P<current>只?放弃(?:当前|现在|后面|这笔)的?(?:售后|任务|问题)(?:问题|任务)?|这笔售后不查了)"
    r"|(?P<both>(?:两个都放弃|全部放弃|放弃全部)(?:售后|任务|问题)?)"
    r"|放弃(?:售后|任务|售后问题)"
)


def _public(text):
    if browsing := _BROWSE.fullmatch(text):
        return PauseClues("leave" if browsing[1] else "browse", browse=True)
    address = _VENUE.fullmatch(text)
    if address and address[2] in ("", "场馆"):
        return PauseClues("leave" if address[1] else "venue")
    # Only exact catalog names are allowed through. Never forward an arbitrary
    # substring, even if it contains the name of a known venue.
    venues = extract_entities(text).get("venue_name", ())
    if len(venues) == 1:
        venue = venues[0]
        if address and address[2] == venue:
            return PauseClues("leave" if address[1] else "venue", venue=venue)
        if text == "那" + venue + "呢":
            return PauseClues("venue", venue=venue)
    return PauseClues("ask")


def pause_clues(message, *, numbered):
    text = message.strip().rstrip("？?。！!")
    if abandoned := _ABANDON.fullmatch(text):
        return PauseClues("abandon", choice=abandoned.lastgroup)
    if "放弃" in text or text in {"算了", "确认", "取消订单", "先不查实付"}:
        return PauseClues("ask")
    if choice := _CHOICE.fullmatch(text):
        return PauseClues("choose", choice=choice.lastgroup)
    if "保留" in text or "替换" in text:
        return PauseClues("ask")
    if not numbered and (resumed := _RESUME.fullmatch(text)):
        fields = resumed["fields"]
        return PauseClues("resume", questions=order_clues(fields, numbered=False).purposes if fields else ())
    if re.search(r"恢复|回到|继续(?:[，,]|查?(?:刚才|之前|原来|刚刚|暂存|售后|那单|那笔|第|订单))", text):
        return PauseClues("ask")
    if any(marker in text for marker in ("地址", "路线", "公开演出")) or _BROWSE.fullmatch(text) or (
            text.startswith("那") and text.endswith("呢") and extract_entities(text).get("venue_name")):
        return _public(text)
    if "售后" in text:
        if (numbered and AFTERCARE_NUMBER.fullmatch(text)
                or not numbered and _AFTERCARE_POSITION.fullmatch(text)):
            return PauseClues("aftercare")
        return PauseClues("ask")
    return PauseClues("ordinary")


@dataclass(frozen=True)
class PauseDecision:
    action: str
    venue: str | None = None
    questions: tuple[str, ...] = ()
    since: float | None = None
    browse: bool = False
    inherited: bool = False


def _resume(slot, questions):
    if not slot or not slot.origin or not slot.pending:
        return PauseDecision("relocate")
    if not slot.ref and not slot.version and slot.pending == "selection":
        return PauseDecision("locate", questions=questions or slot.questions)
    if not slot.ref or not slot.version or slot.pending == "selection":
        return PauseDecision("relocate")
    return PauseDecision("resume", questions=questions or slot.questions)


def decide_pause(clues, state, *, now, admitted_at=None):
    """Decide with live state. Only the original request time can start a pause."""
    state = state.effective(now)
    since = now if admitted_at is None else admitted_at
    conflict = state.conflict
    slot = state.paused
    if clues.action == "abandon":
        current = bool(state.pending or state.bound)
        choice = clues.choice
        if choice == "both" and (slot or current):
            return PauseDecision("abandon_both")
        if slot and (choice == "previous" or not choice and not current):
            return PauseDecision("abandon_previous")
        if current and (choice == "current" or not choice and not slot):
            return PauseDecision("abandon_current")
        return PauseDecision("ask")
    if clues.action == "resume":
        if slot and state.pending:
            asked = clues.questions
            if conflict and conflict.kind == "resume":
                asked = asked or conflict.questions
                since = conflict.since
            return PauseDecision("resume_conflict", questions=asked or slot.questions, since=since)
        return _resume(slot, clues.questions)
    if clues.action == "choose":
        if not conflict or not state.pending or not 0 <= now - conflict.since < 900:
            return PauseDecision("ask")
        if clues.choice == "no":
            return PauseDecision("cancel")
        if conflict.kind == "resume":
            if clues.choice == "current":
                return PauseDecision("cancel")
            if clues.choice == "yes":
                return _resume(slot, conflict.questions)
        if conflict.kind == "replace":
            if clues.choice == "current":
                return PauseDecision("keep_current", since=conflict.since)
            if clues.choice == "previous":
                return PauseDecision("keep_previous")
        return PauseDecision("ask")
    if clues.action in {"venue", "browse", "leave"}:
        if clues.action == "leave" and state.pending and state.task_origin:
            if conflict and conflict.kind == "replace":
                since = conflict.since
            if not 0 <= now - since < 900:
                return PauseDecision("ask")
            if state.paused:
                return PauseDecision("replace_conflict", since=since)
            return PauseDecision("stash", venue=clues.venue, since=since, browse=clues.browse)
        return PauseDecision("browse" if clues.browse else "venue", venue=clues.venue, browse=clues.browse)
    return PauseDecision(clues.action)
