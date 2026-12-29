"""限定技术分句的场景、症状和 HTTP 码。只保留规范化线索。"""
import re
from dataclasses import dataclass

SCENES = ("支付页面", "登录页面", "购票页面", "订单页面")
SYMPTOMS = ("转圈", "白屏", "打不开", "闪退", "卡住", "超时", "崩溃", "收不到验证码", "登录失败")
LOGIN = r"登[录陆].{0,10}(?:失败|不上|未认证|报|401|异常)|(?:无法|不能)登[录陆]|收不到验证码|验证码.{0,5}收不到"
PAGE = r"打不开|白屏|闪退|卡住|崩溃|报错|服务器错误|页面异常|连接超时|转圈|(?:页面|界面|详情页).{0,8}(?:超时|出错|异常)"
_SCENE = re.compile(r"(支付|付款|登录|登陆|购票|下单|订单)(?:页面|界面|详情页)")
_ALIASES = {"付款": "支付", "登陆": "登录", "下单": "购票"}
_PAUSE = re.compile(
    rf"({_SCENE.pattern})\s*[，,]\s*(?=(?:一直|突然|总是|提示)?(?:报|HTTP|错误码|401|打不开|白屏|转圈|超时|卡住|闪退|崩溃))",
    re.I,
)
_PAYING = re.compile(
    r"(?:支付|付款)(?:\s*[￥¥]?\d+(?:\.\d+)?\s*元?)?(?:时|过程中|的时候|\s*报(?:错|\s*HTTP|\s*\d))", re.I
)
_ERROR = re.compile(r"(?<![\d.])([45]\d{2})(?!\d|\.\d|\s*(?:元|块|票?档|rmb|cny))", re.I)


def join_scene_and_fault(text):
    return _PAUSE.sub(r"\1", text)


def error_codes(text):
    """逐个数字判断，其他分句的报错不能改变当前票价的含义。"""
    for match in _ERROR.finditer(text):
        before = text[max(0, match.start() - 24):match.start()].rstrip()
        after = text[match.end():match.end() + 12].lstrip()
        if re.search(r"(?:[￥¥]|票价|预算|金额|订单号?)$", before):
            continue
        if match[1] == "401" and re.search(r"登[录陆][^，,。！？]{0,10}(?:提示|显示|未认证)$", before):
            yield match[1]
        elif re.search(r"(?:HTTP|错误码|状态码|报错|报|error(?:_code)?)\s*[:：#]?$", before, re.I) or (
            after.startswith(("错误", "报错", "故障"))
        ):
            yield match[1]


@dataclass(frozen=True)
class TechnicalClue:
    goal: str
    scene: str
    code: str
    symptoms: tuple[str, ...]


def technical_clues(text):
    for clause in re.split(r"[，,。；;！!？?\n]|另外|顺便|以及", join_scene_and_fault(text)):
        if re.match(r"\s*(?:不是|不问|不用查|不要查|别查|不查)", clause):
            continue
        code = next(error_codes(clause), "")
        login = re.search(LOGIN, clause)
        if not (login or code or re.search(PAGE, clause)):
            continue
        scene = "支付页面" if _PAYING.search(clause) else ""
        for match in _SCENE.finditer(clause):
            if clause[:match.start()].endswith("不是") or clause[match.end():].startswith(("正常", "没问题")):
                continue
            scene = _ALIASES.get(match[1], match[1]) + "页面"
        normalized = re.sub(r"验证码.{0,5}收不到", "收不到验证码", clause)
        symptoms = tuple(s for s in SYMPTOMS if s in normalized)
        yield TechnicalClue("technical_login" if login else "technical_error", scene, code, symptoms)
