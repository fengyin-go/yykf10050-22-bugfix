"""风险评估领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

风险评估有两种来源：
- 模型评估：条款登记后由本地分类模型生成，登记回执按「条款+合同」幂等，
  同一次模型运行的重试/重复提交只会保留一份同源结果；
- 人工登记：经办人独立补录的评估，与模型评估并存、互不覆盖。
两种来源共用同一组评估动作，可分别按「来源」筛选核对。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService

SOURCE_MODEL = "模型评估"
SOURCE_MANUAL = "人工登记"


class RiskResultService(BaseModuleService):
    MODULE = "risk_result"
    ENTITY = "风险评估"
    OPERATION_TERM = "评估确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["评估编号", "条款编号", "关联合同", "风险等级", "置信度值", "来源", "负责人", "附注"]
    REQUIRED_FIELDS = ["评估编号", "条款编号", "风险等级"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"评估确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 人工通过通用登记接口补录时默认标记为人工登记；模型回执走 register_model_result。
        values = dict(values)
        values.setdefault("来源", SOURCE_MANUAL)
        return super()._create_entry(values)

    def register_model_result(
        self, *, clause_no: str, contract_no: str, category: str,
        confidence: float, owner: str = "",
    ) -> dict[str, Any]:
        """接收模型评估登记回执（幂等）。

        同一条款在同一合同下只允许存在一份模型评估：重试或重复提交原请求时
        直接返回既有记录，不再新增同源评估；人工登记与其他合同的模型结果保留。
        必须在调用方的写事务内调用，确保与条款登记原子提交。
        """
        rows = self._model_rows(clause_no, contract_no)
        if rows:
            return rows[0]
        all_rows = self.__rows()
        rid = max((int(row.get("id", 0)) for row in all_rows), default=0) + 1
        entry = {
            "id": rid,
            "评估编号": f"RS-{rid}",
            "条款编号": clause_no,
            "关联合同": contract_no,
            "风险等级": category,
            "置信度值": str(confidence),
            "来源": SOURCE_MODEL,
            "负责人": owner,
            "附注": "",
            "status": self.STATUS_ORDER[0],
            "pending": True,
            "abnormal": confidence < 0.5,
        }
        all_rows.append(entry)
        return entry

    def _model_rows(self, clause_no: str, contract_no: str) -> list[dict[str, Any]]:
        return [
            row for row in self.__rows()
            if row.get("来源", SOURCE_MANUAL) == SOURCE_MODEL
            and row.get("条款编号") == clause_no
            and row.get("关联合同", "") == contract_no
        ]

    def __rows(self) -> list[dict[str, Any]]:
        from app.store import store
        return store.rows(self.MODULE)
