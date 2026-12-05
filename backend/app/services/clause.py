"""条款抽取领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

条款登记成功后由本地模型给出风险评估回执。回执写入与条款登记处于同一原子
事务（见 EXTRA_MODULES）：要么条款与模型评估一起落库，要么一起回滚，不会再
出现「登记成功但风险评估丢失」。模型回执按条款+合同幂等，重复提交原请求只
保留一份模型结果，独立的人工登记不受影响。
"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.risk_result import RiskResultService


class ClauseService(BaseModuleService):
    MODULE = "clause"
    ENTITY = "条款"
    OPERATION_TERM = "条款确认"
    ACTION_HOLD = None
    EXTRA_MODULES = ["risk_result"]
    LIST_FIELDS = ["条款编号", "条款内容", "条款分类", "关联合同", "负责人", "附注"]
    REQUIRED_FIELDS = ["条款编号", "条款内容", "条款分类"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"条款确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def after_create(self, entry):
        from app.model import classify

        text = entry.get("条款内容", "")
        if not text:
            return
        result = classify(text)
        RiskResultService().register_model_result(
            clause_no=entry.get("条款编号", ""),
            contract_no=entry.get("关联合同", ""),
            category=result["category"],
            confidence=result["confidence"],
            owner=entry.get("负责人", ""),
        )
