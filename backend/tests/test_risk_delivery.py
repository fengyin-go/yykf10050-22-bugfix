# 条款登记 -> 风险评估交付链路测试
# 覆盖：模型回执原子落库、重启可回查、重复提交幂等、人工独立登记并存、
# 落库前挂起与重试冲突、另一合同同编号条款、两种来源分别走评估动作、失败整体回滚。
from __future__ import annotations

import threading

import pytest

from app.services import SERVICES
from app.services.risk_result import RiskResultService, SOURCE_MANUAL, SOURCE_MODEL
from app.store import store


CLAUSE_TEXT = "乙方应无条件赔偿甲方由此产生的全部损失"


@pytest.fixture()
def fresh_db(tmp_path):
    original_path = store.path
    db_path = tmp_path / "risk_delivery.sqlite3"
    store.reopen(db_path)
    try:
        yield db_path
    finally:
        store.reopen(original_path)


def _register_clause(clause_no="CLAU-1001", contract_no="CONT-1001", owner="法务甲"):
    return SERVICES["clause"].create_entry({
        "条款编号": clause_no,
        "条款内容": CLAUSE_TEXT,
        "条款分类": "赔偿责任",
        "关联合同": contract_no,
        "负责人": owner,
    })


def _model_rows(clause_no, contract_no):
    risk = SERVICES["risk_result"]
    items, _ = risk.list_entries(
        filters={"条款编号": clause_no, "关联合同": contract_no, "来源": SOURCE_MODEL},
        size=200,
    )
    return items


class TestModelAssessmentDelivery:
    def test_unconditional_compensation_is_high_risk_and_persisted(self, fresh_db):
        entry, missing = _register_clause()
        assert missing == [] and entry is not None

        risk = SERVICES["risk_result"]
        items, total = risk.list_entries(filters={"条款编号": "CLAU-1001"}, size=200)
        assert total == 1
        result = items[0]
        assert result["来源"] == SOURCE_MODEL
        assert result["风险等级"] == "高"          # 无条件 + 赔偿 命中高风险词
        assert result["关联合同"] == "CONT-1001"
        assert result["status"] == "草稿"

    def test_model_assessment_survives_restart(self, fresh_db):
        _register_clause()
        # 模拟进程重启：重新打开同一个数据库文件，已告知登记成功的模型评估必须仍可回查。
        store.reopen()
        items, total = SERVICES["risk_result"].list_entries(
            filters={"条款编号": "CLAU-1001"}, size=200)
        assert total == 1
        assert items[0]["风险等级"] == "高"
        assert items[0]["来源"] == SOURCE_MODEL

    def test_duplicate_submission_keeps_single_model_result(self, fresh_db):
        first, _ = _register_clause()
        second, _ = _register_clause()  # 丢回执后的重试 / 重复提交原请求
        assert first is not None and second is not None

        rows = _model_rows("CLAU-1001", "CONT-1001")
        assert len(rows) == 1
        # 重试返回的是同一份同源评估，不产生新编号。
        all_items, total = SERVICES["risk_result"].list_entries(
            filters={"条款编号": "CLAU-1001"}, size=200)
        assert total == 1
        assert all_items[0]["评估编号"] == rows[0]["评估编号"]

    def test_manual_entry_coexists_with_model_result(self, fresh_db):
        _register_clause()
        # 另一位经办人独立补录一份人工评估。
        manual, missing = SERVICES["risk_result"].create_entry({
            "评估编号": "RS-MANUAL-1",
            "条款编号": "CLAU-1001",
            "关联合同": "CONT-1001",
            "风险等级": "中",
            "置信度值": "0.8",
            "负责人": "法务乙",
        })
        assert missing == [] and manual is not None
        assert manual["来源"] == SOURCE_MANUAL

        items, total = SERVICES["risk_result"].list_entries(
            filters={"条款编号": "CLAU-1001"}, size=200)
        assert total == 2
        assert {row["来源"] for row in items} == {SOURCE_MODEL, SOURCE_MANUAL}
        # 再次重试原登记：模型结果仍只有一份，人工补录不消失。
        _register_clause()
        items, total = SERVICES["risk_result"].list_entries(
            filters={"条款编号": "CLAU-1001"}, size=200)
        assert total == 2
        assert sorted(row["来源"] for row in items) == [SOURCE_MANUAL, SOURCE_MODEL]

    def test_hang_before_persist_then_retry_keeps_both_records(self, fresh_db, monkeypatch):
        """模型判定落库前挂起：人工登记在写锁上等待；重试后模型与人工评估都必须交付。"""
        release = threading.Event()
        entered = threading.Event()
        original = RiskResultService.register_model_result

        def hung_register(self, **kwargs):
            entered.set()
            assert release.wait(timeout=10), "模型回执挂起未被释放"
            return original(self, **kwargs)

        monkeypatch.setattr(RiskResultService, "register_model_result", hung_register)

        errors: list[Exception] = []

        def model_request():
            try:
                _register_clause()
            except Exception as exc:  # pragma: no cover - 失败时在主线程断言
                errors.append(exc)

        model_thread = threading.Thread(target=model_request, daemon=True)
        model_thread.start()
        assert entered.wait(timeout=5), "模型回执没有进入挂起点"

        manual_done = threading.Event()

        def manual_request():
            try:
                # 同一数据库的写事务被挂起的模型登记持有写锁，这里会阻塞而不是覆盖。
                entry, missing = SERVICES["risk_result"].create_entry({
                    "评估编号": "RS-MANUAL-2",
                    "条款编号": "CLAU-1001",
                    "关联合同": "CONT-1001",
                    "风险等级": "低",
                    "置信度值": "0.9",
                    "负责人": "法务乙",
                })
                assert missing == [] and entry is not None
            finally:
                manual_done.set()

        manual_thread = threading.Thread(target=manual_request, daemon=True)
        manual_thread.start()
        assert not manual_done.wait(timeout=1), "人工登记不应在写锁释放前落库"

        release.set()  # 模型判定恢复，原登记事务提交
        model_thread.join(timeout=10)
        manual_thread.join(timeout=10)
        assert manual_done.is_set()
        assert errors == []

        # 模拟丢回执后的重试：不再产生第二份同源模型评估。
        monkeypatch.undo()
        retry, missing = _register_clause()
        assert missing == [] and retry is not None

        items, total = SERVICES["risk_result"].list_entries(
            filters={"条款编号": "CLAU-1001"}, size=200)
        assert total == 2
        sources = sorted(row["来源"] for row in items)
        assert sources == [SOURCE_MANUAL, SOURCE_MODEL]
        assert len(_model_rows("CLAU-1001", "CONT-1001")) == 1

    def test_same_clause_number_in_another_creates_distinct_model_results(self, fresh_db):
        _register_clause(clause_no="CLAU-2002", contract_no="CONT-A")
        _register_clause(clause_no="CLAU-2002", contract_no="CONT-B")

        rows_a = _model_rows("CLAU-2002", "CONT-A")
        rows_b = _model_rows("CLAU-2002", "CONT-B")
        assert len(rows_a) == 1 and len(rows_b) == 1
        assert rows_a[0]["评估编号"] != rows_b[0]["评估编号"]

        all_items, total = SERVICES["risk_result"].list_entries(
            filters={"条款编号": "CLAU-2002"}, size=200)
        assert total == 2
        assert {row["关联合同"] for row in all_items} == {"CONT-A", "CONT-B"}
        assert all(row["来源"] == SOURCE_MODEL for row in all_items)

    def test_both_sources_confirm_with_original_actions(self, fresh_db):
        _register_clause()
        manual, _ = SERVICES["risk_result"].create_entry({
            "评估编号": "RS-MANUAL-3", "条款编号": "CLAU-1001",
            "关联合同": "CONT-1001", "风险等级": "中", "置信度值": "0.7",
        })
        risk = SERVICES["risk_result"]
        items, _ = risk.list_entries(filters={"条款编号": "CLAU-1001"}, size=200)
        model_entry = next(row for row in items if row["来源"] == SOURCE_MODEL)
        manual_entry = next(row for row in items if row["来源"] == SOURCE_MANUAL)
        assert manual_entry["id"] == manual["id"]

        for entry in (model_entry, manual_entry):
            confirmed, message = risk.run_action(entry["id"], "评估确认")
            assert confirmed is not None, message
            assert confirmed["status"] == "已确认"
            assert confirmed["pending"] is False
            assert confirmed["来源"] == entry["来源"]  # 动作不改变来源，可分别核对

        # 来源筛选仍能把两种交付分开核对。
        _, model_total = risk.list_entries(filters={"来源": SOURCE_MODEL}, size=200)
        _, manual_total = risk.list_entries(filters={"来源": SOURCE_MANUAL}, size=200)
        assert model_total >= 1 and manual_total >= 1

    def test_failure_rolls_back_clause_and_risk_together(self, fresh_db, monkeypatch):
        def boom(self, **kwargs):
            raise RuntimeError("模型回执暂不可用")

        monkeypatch.setattr(RiskResultService, "register_model_result", boom)
        with pytest.raises(RuntimeError):
            _register_clause()

        clauses, clause_total = SERVICES["clause"].list_entries(
            filters={"条款编号": "CLAU-1001"}, size=200)
        assert clause_total == 0
        _, risk_total = SERVICES["risk_result"].list_entries(
            filters={"条款编号": "CLAU-1001"}, size=200)
        assert risk_total == 0  # 不允许返回无从接续的成功
