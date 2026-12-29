"""容器本地只读观察。只读取本次登录已提交的指定回执及关联状态，不注册 HTTP 接口。"""
import json
import os
import re
import sys
from uuid import UUID

from redis import Redis

from auth.session_store import digest
from core.ticket_state import TicketConversationState
from evaluation.ticket_tasks.assertions import state_view
from memory.conversation_memory import MemoryManager

TRACE = ("policy_scopes", "policy_retrievals", "policy_decisions", "policy_answers", "tool_calls", "skill_events")


def observe(db, auth, client, message, response):
    conv, rid = response["conv_id"], response["request_id"]
    if (not re.fullmatch("[0-9a-f]{64}", auth) or str(UUID(conv)) != conv
            or not all(re.fullmatch("[0-9a-f]{32}", key) for key in (client, rid))):
        raise ValueError("identity")
    session = json.loads(db.get("pw:auth:" + auth))
    uid = session["user_id"]
    if uid != "U001" or db.get("pw:conv:" + digest(conv)) != session["session_id"]:
        raise ValueError("ownership")
    memory = MemoryManager
    receipt = json.loads(db.get(memory.receipt_key(uid, conv, client)))
    if receipt != {"message": message, "response": response}:
        raise ValueError("receipt")
    trace = json.loads(db.get("trace:" + rid))
    if trace["request_id"] != rid:
        raise ValueError("trace")
    for event in trace.get("skill_events", []):
        event.pop("request_id", None)
    for call in trace.get("tool_calls", []):
        call.pop("call_id", None)
    state = TicketConversationState.model_validate_json(db.get(memory._ticket_state_key(uid, conv)))
    return dict(trace={k: trace[k] for k in TRACE if k in trace}, state=state_view(state),
                revision=state.revision, history=db.llen(memory._wm_key(uid, conv)))


if __name__ == "__main__":
    with Redis.from_url(os.environ["REDIS_URL"], decode_responses=True, socket_timeout=5) as db:
        print(json.dumps(observe(db, **json.load(sys.stdin))))
