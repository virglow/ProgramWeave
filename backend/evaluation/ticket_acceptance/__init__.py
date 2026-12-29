"""Alpha 验收清单。仅加载已冻结的输入和预期，不运行评测。"""
from .loader import load_acceptance_plan, select_acceptance_cases

__all__ = ["load_acceptance_plan", "select_acceptance_cases"]
