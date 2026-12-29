"""票务聊天与评测共用的离线客户端。仅模拟超时，不创建 SDK 或网络连接。"""
from core.performance import record_event


class OfflineClient:
    @property
    def messages(self):
        return self

    async def create(self, **kwargs):
        record_event("simulated_llm_timeout")
        raise TimeoutError("offline test")

    async def close(self):
        pass


def offline_client():
    return OfflineClient()
