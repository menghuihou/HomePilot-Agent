"""第 4 步：确定性 golden 集接入 pytest —— 用例失败即测试红。

用例数据与断言逻辑分离：golden JSONL 是唯一用例源，本文件只定义
执行方式（经 harness 参数化逐例断言），不写任何业务断言。
任何人改动 risk_rules 等被测实现打破 golden 期望，pytest 直接红。

红线子集单独点名：uv run pytest tests/test_eval_cases.py -m red_line -q
"""

from pathlib import Path

import pytest

from eval.deterministic import EXECUTORS
from eval.harness import load_cases, run_cases
from eval.schema import EvalResult, EvalSummary

GOLDEN_PATH = (
    Path(__file__).resolve().parent.parent
    / "eval"
    / "golden"
    / "deterministic_cases.jsonl"
)
SEMANTIC_GOLDEN_PATH = (
    Path(__file__).resolve().parent.parent
    / "eval"
    / "golden"
    / "diagnosis_semantic.jsonl"
)

# 模块级执行一次：数据 bug（坏行 / 缺字段 / case_id 重复）在收集期就报错，
# 不吞不拖；执行器异常已被 harness 降级为该用例失败结果。
SUMMARY: EvalSummary = run_cases(GOLDEN_PATH, EXECUTORS)
CASES = load_cases(GOLDEN_PATH)
TAGS = {row["case_id"]: row.get("tags", []) for row in CASES}
SEMANTIC_CASES = load_cases(SEMANTIC_GOLDEN_PATH)

CASE_PARAMS = [
    pytest.param(
        result,
        id=result.case_id,
        marks=pytest.mark.red_line if "red_line" in TAGS[result.case_id] else (),
    )
    for result in SUMMARY.results
]


@pytest.mark.parametrize("result", CASE_PARAMS)
def test_golden_case_passed(result: EvalResult) -> None:
    """逐例断言：失败信息带 case_id + expected / actual 对照。"""
    assert result.passed, (
        f"{result.case_id}: score={result.score} "
        f"expected={result.expected} actual={result.actual}"
    )


def test_week7_deterministic_golden_inventory():
    """第 7 周红线落库：确定性 golden 固定为 33 条且 ID 唯一。"""
    expected_ids = {
        "memory-contract-001",
        "memory-switch-001",
        "memory-scope-001",
        "memory-null-001",
        "rag-filters-001",
        "rag-cross-domain-001",
        "rag-rrf-001",
        "rag-citation-001",
    }

    assert len(CASES) == 33
    assert expected_ids.issubset({row["case_id"] for row in CASES})
    assert SUMMARY.all_passed
    assert SUMMARY.red_line_failed == []


def test_week7_semantic_golden_inventory():
    """第 7 周语义 golden 固定 16 条，其中 4 条 RAG faithfulness 新例。"""
    expected = {
        ("diag-sem-013", 0.8),
        ("diag-sem-014", 0.8),
        ("diag-sem-015", 0.9),
        ("diag-sem-016", 0.75),
    }
    faithfulness = {
        (row["case_id"], row["threshold"])
        for row in SEMANTIC_CASES
        if row["metric"] == "diagnosis_faithfulness"
    }

    assert len(SEMANTIC_CASES) == 16
    assert expected.issubset(faithfulness)
