"""每个运行环境持有自己的角色实例。未注册的能力不能由旧角色补位。"""
from typing import get_args

from core.ticket_context import Role


class RoleRegistry:
    def __init__(self, *agents):
        self._agents = {}
        for agent in agents:
            if agent.role not in get_args(Role) or agent.role in self._agents:
                raise ValueError("未知或重复的票务角色")
            self._agents[agent.role] = agent

    def get(self, role):
        return self._agents.get(role)

    @property
    def roles(self):
        return tuple(self._agents)
