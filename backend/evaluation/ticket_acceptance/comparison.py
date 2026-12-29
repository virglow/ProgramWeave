"""仅在内存中比较业务输出。结果文件只列差异字段和规范文本的摘要。"""
import hashlib
import json

FIELDS = ("status", "intent", "intent_group", "agent_type", "agent_types", "primary_agent",
          "supporting_agents", "execution_mode", "goal_status", "entities", "knowledge_used",
          "citations", "fallback_reasons", "escalated", "error_code", "retryable")


def project(answer, state):
    data = answer.model_dump(mode="json")
    body = answer.response.replace("\r\n", "\n").strip()
    return {**{k: data[k] for k in FIELDS}, "tools_used": sorted(set(answer.tools_used)),
            "response_digest": hashlib.sha256(body.encode()).hexdigest(), "state": state}


def compare(left, right):
    if not left or not right:
        return dict(verdict="invalid", paired=False, differences=[])
    differences = [k for k in left if json.dumps(left[k], sort_keys=True) != json.dumps(right[k], sort_keys=True)]
    paired = left["state"] is not None and right["state"] is not None
    if not paired and "state" in differences:
        differences.remove("state")
    return dict(verdict="failed" if differences else "passed" if paired else "invalid",
                paired=paired, differences=differences)
