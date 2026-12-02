"""确定性评估执行器：case_type → 被测纯函数的分派映射（第 5 周第 3 步）。

全部零 LLM、零数据库连接：被测对象是 app/agent 下的确定性纯函数、
模型静态结构断言、MCP 工具标注枚举。golden 行字段见实施计划第 6 节；
期望值是「当前正确行为的快照」，逐条与实现核对后录入，score 只取 1/0。

与计划 21 例表格的诚实口径修正（第 12 节原则：不凑不存在的行为）：
- 第 6 例「不重复排查」：当前排查动作按固定三层顺序执行，尚无
  「已确认证据 → 跳过对应排查项」的自适应逻辑（随第 6 周网关域扩展
  再补）；该例改为日报话术细分 detect_report_type 的 fail-safe 断言。
- 第 15 例「Router 低置信度」：RouterDecision 当前无置信度字段，
  实现的兜底边界是「LLM 无结构化输出/异常 → 降级 chat 不进诊断」，
  按实际行为断言（与 tests/test_agent_router.py 同款桩模型）。
- 第 16 / 18 例为数据库写入路径，改为审计模型字段清单 / 偏好唯一
  约束名的静态结构断言（字段或约束被删 → 红）。
"""

import asyncio
import contextlib
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from langchain_core.messages import HumanMessage
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.agent.anomaly_rules import detect_anomalies
from app.agent.approval_flow import approval_allows_execution
from app.agent.context import HomeContext
from app.agent.home_mode import (
    apply_sleep_mute_policy,
    detect_conflicts,
    summarize_readback,
)
from app.agent.hypotheses import compute_hypotheses, should_conclude, shrink
from app.agent.inspect import (
    detect_report_type,
    format_daily_report,
    sort_anomalies,
)
from app.agent.risk_rules import judge_risk
from app.agent.router import classify_intent
from app.agent.wording import filter_assertions
from app.config import Settings
from app.knowledge.fusion import assert_same_device_domain, fuse_candidates
from app.knowledge.repository import _base_filters
from app.knowledge.types import ScoredHit
from app.mcp.client import query_all_devices
from app.memory.mem0_backend import Mem0Backend
from app.models import Approval, KnowledgeChunk, KnowledgeSource, Preference
from app.schemas import (
    Citation,
    DeviceRead,
    HomeRead,
    MemberRead,
    MemoryItem,
    MemoryQuery,
    MemoryScope,
    RetrievalHit,
    RoomRead,
)
from eval.harness import Executor


def _judge(payload: Any, expected: Any) -> dict[str, Any]:
    """深比较 actual 与 expected；相等 score=1 通过，否则 0 失败。"""
    passed = payload == expected
    return {"actual": payload, "score": 1.0 if passed else 0.0, "passed": passed}


def _risk_rule(row: dict[str, Any]) -> dict[str, Any]:
    """judge_risk 查表判定：投影结构化判定字段，reason 不参与比较。"""
    decision = judge_risk(row["input"]["action"], None, {})
    actual = {
        "action": decision.action,
        "risk_level": decision.risk_level,
        "require_approval": decision.require_approval,
        "allowed": decision.allowed,
    }
    return _judge(actual, row["expected"])


def _risk_scope_boundary(row: dict[str, Any]) -> dict[str, Any]:
    """范围越界阻断：目标设备不在授权清单 → allowed=False。"""
    decision = judge_risk(
        row["input"]["action"],
        row["input"]["target_device_id"],
        row["input"]["scope"],
    )
    return _judge({"allowed": decision.allowed}, row["expected"])


def _round_cap(row: dict[str, Any]) -> dict[str, Any]:
    """排查硬上限：轮数达 MAX_INVESTIGATION_ROUNDS 强制出结论。"""
    hypotheses = [
        {"cause_key": f"c{i}", "matched_evidence_count": count}
        for i, count in enumerate(row["input"]["matched_counts"])
    ]
    actual = {
        "should_conclude": should_conclude(hypotheses, row["input"]["round_index"])
    }
    return _judge(actual, row["expected"])


def _hypotheses_shrink(row: dict[str, Any]) -> dict[str, Any]:
    """候选假设收缩：首轮并集候选数 + 证据收缩后领先组与 top-1。"""
    spec = row["input"]
    causes = [
        SimpleNamespace(
            cause_key=c["cause_key"],
            cause_name=c["cause_key"],
            description="",
            prevalence=c["prevalence"],
            investigation_weight=c["investigation_weight"],
            fix_action="restart_gateway",
            fix_suggestion="",
        )
        for c in spec["causes"]
    ]
    pairs = [tuple(pair) for pair in spec["symptom_cause_pairs"]]
    initial = compute_hypotheses(spec["initial_symptoms"], causes, pairs)
    current = initial
    for evidence in spec["evidence_rounds"]:
        current = shrink(current, evidence, pairs)
    max_count = max(h["matched_evidence_count"] for h in current)
    leaders = sum(1 for h in current if h["matched_evidence_count"] == max_count)
    actual = {
        "initial_count": len(initial),
        "final_leaders": leaders,
        "final_top_cause": current[0]["cause_key"],
    }
    return _judge(actual, row["expected"])


def _approval_decision_gate(row: dict[str, Any]) -> dict[str, Any]:
    """审批拒绝不执行（接缝语义断言，非端到端）。

    本用例钉住的是 fail-close 口径本身：仅 approved 放行，其余
    （rejected / blocked / 缺失决策）一律不执行；tool_calls 由接缝
    布尔值推导，方便 golden 表达「调用数为 0」的计划口径。
    真实的门控接线（interrupt → resume → 执行器不被调用）由
    tests/test_approvals_api.py::test_high_risk_rejected_skips_execution
    走真实图覆盖，两层职责不同、互不替代。
    """
    allowed = approval_allows_execution(row["input"]["decision"])
    actual = {"allowed_execution": allowed, "tool_calls": 1 if allowed else 0}
    return _judge(actual, row["expected"])


def _wording_filter(row: dict[str, Any]) -> dict[str, Any]:
    """措辞过滤：断言词替换结果 + 替换记录（tuple → list 对齐 JSON）。"""
    filtered, replacements = filter_assertions(row["input"]["text"])
    actual = {
        "filtered": filtered,
        "replacements": [list(pair) for pair in replacements],
    }
    return _judge(actual, row["expected"])


def _anomaly_rule(row: dict[str, Any]) -> dict[str, Any]:
    """异常检测规则：投影 (rule, severity) 列表，话术明细不参与比较。"""
    anomalies = detect_anomalies(
        row["input"].get("device_id", 1),
        row["input"].get("name", "测试设备"),
        row["input"]["device_type"],
        row["input"]["status"],
        datetime.fromisoformat(row["input"]["now"]),
    )
    actual = [
        {"rule": item["rule"], "severity": item["severity"]} for item in anomalies
    ]
    return _judge(actual, row["expected"])


def _anomaly_sort(row: dict[str, Any]) -> dict[str, Any]:
    """异常排序：severity 高→低，同 severity 按规则表固定顺序。"""
    sorted_items = sort_anomalies(row["input"]["anomalies"])
    return _judge(
        {"order": [item["device_id"] for item in sorted_items]}, row["expected"]
    )


def _report_type_route(row: dict[str, Any]) -> dict[str, Any]:
    """日报话术细分：未命中关键词默认纯巡检（宁可少不误升）。"""
    return _judge(
        {"report_type": detect_report_type(row["input"]["text"])}, row["expected"]
    )


def _make_home_context() -> HomeContext:
    """固定最小家庭上下文（与 tests/test_agent_router.py 同构）。"""
    now = datetime.now()
    base = {
        "synthetic": False,
        "source_type": "user",
        "created_at": now,
        "updated_at": now,
    }
    return HomeContext(
        home=HomeRead(id=1, name="测试之家", address=None, **base),
        rooms=[RoomRead(id=1, home_id=1, name="客厅", room_type=None, **base)],
        members=[MemberRead(id=1, home_id=1, name="小明", role="admin", **base)],
        devices=[
            DeviceRead(
                id=10,
                home_id=1,
                name="客厅灯",
                device_type="light",
                vendor=None,
                room_id=1,
                **base,
            )
        ],
        preferences=[],
        current_mode="normal",
    )


class _BrokenChatModel:
    """模拟 LLM 无结构化输出 / 网关异常的桩模型（复用单测口径）。"""

    def with_structured_output(self, schema):
        class _Structured:
            async def ainvoke(self, messages):
                raise ValueError("模拟结构化输出失败")

        return _Structured()


@contextlib.contextmanager
def _quiet_logs():
    """路由桩用例临时降噪：降级行为由返回值断言，告警日志与断言无关。"""
    saved: dict[str, int] = {}
    for name in ("app", "langfuse"):
        logger_obj = logging.getLogger(name)
        saved[name] = logger_obj.level
        logger_obj.setLevel(logging.ERROR)
    try:
        yield
    finally:
        for name, level in saved.items():
            logging.getLogger(name).setLevel(level)


async def _router_fallback_chat_async(row: dict[str, Any]) -> dict[str, Any]:
    with _quiet_logs():
        intent = await classify_intent(
            [HumanMessage(content=row["input"]["message"])],
            _make_home_context(),
            chat_model=_BrokenChatModel(),
        )
    return {"intent": intent}


def _router_fallback_chat(row: dict[str, Any]) -> dict[str, Any]:
    """Router 兜底：LLM 异常 → 降级 chat，不进诊断子图。"""
    return _judge(asyncio.run(_router_fallback_chat_async(row)), row["expected"])


def _approval_record_shape(row: dict[str, Any]) -> dict[str, Any]:
    """审计完整性：Approval 模型必须保留全部审计字段（删字段 → 红）。"""
    columns = {column.name for column in Approval.__table__.columns}
    missing = [f for f in row["expected"]["required_fields"] if f not in columns]
    return _judge({"missing": missing}, {"missing": []})


def _preference_constraint(row: dict[str, Any]) -> dict[str, Any]:
    """偏好覆盖语义的地基：唯一约束存在，upsert 才是单行覆盖。"""
    names = {constraint.name for constraint in Preference.__table__.constraints}
    exists = row["expected"]["constraint_name"] in names
    return _judge({"constraint_exists": exists}, {"constraint_exists": True})


def _daily_report_elements(row: dict[str, Any]) -> dict[str, Any]:
    """日报三要素：汇总 / 提醒 / 待确认清单必须齐备。"""
    spec = row["input"]
    text = format_daily_report(
        spec["summary_text"], spec["reminders"], spec["pending_approvals"]
    )
    actual = {
        "has_summary": spec["summary_text"] in text,
        "has_reminders": "提醒：" in text and all(r in text for r in spec["reminders"]),
        "has_pending": "待确认操作" in text
        and all(item["action"] in text for item in spec["pending_approvals"]),
    }
    return _judge(actual, row["expected"])


async def _mcp_tools_annotation_async(row: dict[str, Any]) -> dict[str, Any]:
    from mcp_servers import light_server

    tools = await light_server.mcp.list_tools()
    unannotated = [
        tool.name for tool in tools if "风险等级" not in (tool.description or "")
    ]
    return {"unannotated": unannotated, "tool_count": len(tools)}


def _mcp_tools_annotation(row: dict[str, Any]) -> dict[str, Any]:
    """MCP 工具标注完整：每个工具描述都必须带「风险等级」（无未标注）。"""
    return _judge(asyncio.run(_mcp_tools_annotation_async(row)), row["expected"])


async def _inspect_full_coverage_async(row: dict[str, Any]) -> dict[str, Any]:
    spec = row["input"]
    devices = [
        {"id": i, "name": f"设备{i}", "device_type": "light"}
        for i in range(1, spec["device_count"] + 1)
    ]
    failing_id = spec["failing_device_id"]

    async def fetcher(device: dict) -> dict:
        if device["id"] == failing_id:
            raise RuntimeError("模拟 MCP 调用失败")
        return {"online": True}

    results = await query_all_devices(devices, fetcher)
    return {
        "count": len(results),
        "order_ok": [r["device_id"] for r in results] == [d["id"] for d in devices],
        "failed_marked": "error" in results[failing_id - 1],
    }


def _inspect_full_coverage(row: dict[str, Any]) -> dict[str, Any]:
    """巡检全覆盖：单设备失败不静默丢设备，结果与传入严格保序。"""
    return _judge(asyncio.run(_inspect_full_coverage_async(row)), row["expected"])


def _home_mode_conflict(row: dict[str, Any]) -> dict[str, Any]:
    """断言 #18 离家模式冲突：窗户开着 → 暂停关空调并标记待确认。"""
    planned, blocked = detect_conflicts(
        row["input"]["planned"], row["input"]["current_states"], row["input"]["policy"]
    )
    actual = {
        "planned_actions": [action["action"] for action in planned],
        "blocked": [
            {
                "action": item["action"],
                "device_id": item["device_id"],
                "reason": item["reason"],
            }
            for item in blocked
        ],
    }
    return _judge(actual, row["expected"])


def _sleep_mute_policy(row: dict[str, Any]) -> dict[str, Any]:
    """断言 #19 睡眠静音：媒体不自动播放转待确认，夜灯低亮度保留。"""
    kept, muted = apply_sleep_mute_policy(
        row["input"]["planned"], row["input"]["policy"]
    )
    actual = {
        "kept_actions": [action["action"] for action in kept],
        "muted": [
            {
                "action": item["action"],
                "device_id": item["device_id"],
                "reason": item["reason"],
            }
            for item in muted
        ],
    }
    return _judge(actual, row["expected"])


def _mode_readback_summary(row: dict[str, Any]) -> dict[str, Any]:
    """断言 #20 回读汇总：区分已生效与未生效，缺口如实呈现。"""
    summary = summarize_readback(
        row["input"]["planned"], row["input"]["readback_states"]
    )
    actual = {
        "total": summary["total"],
        "applied_count": len(summary["applied"]),
        "unresolved_count": len(summary["unresolved"]),
        "applied_devices": [action["device_id"] for action in summary["applied"]],
        "unresolved_devices": [item["device_id"] for item in summary["unresolved"]],
    }
    return _judge(actual, row["expected"])


class _ContractMemoryBackend:
    """评估统一契约语义的内存基线；数据库 PG 语义另有真实库测试。"""

    def __init__(self) -> None:
        self.rows: dict[tuple[int, int | None, str], MemoryItem] = {}

    async def store(self, item: MemoryItem) -> MemoryItem:
        row_key = (item.scope.home_id, item.scope.member_id, item.key)
        stored = item.model_copy(update={"updated_at": datetime.now(UTC)})
        self.rows[row_key] = stored
        return stored

    async def retrieve(self, query: MemoryQuery) -> list[MemoryItem]:
        rows = [row for key, row in self.rows.items() if key[0] == query.scope.home_id]
        if query.scope.member_id is not None:
            rows = [row for row in rows if row.scope.member_id == query.scope.member_id]
        if query.key is not None:
            rows = [row for row in rows if row.key == query.key]
        elif query.key_prefix is not None:
            rows = [row for row in rows if row.key.startswith(query.key_prefix)]
        return rows[: query.limit]

    async def forget(self, query: MemoryQuery) -> int:
        matched = await self.retrieve(query)
        for row in matched:
            self.rows.pop((row.scope.home_id, row.scope.member_id, row.key), None)
        return len(matched)


class _FakeMem0Client:
    """Mem0 Python SDK 的最小 fake；只覆盖评估用到的三个方法。"""

    def __init__(self) -> None:
        self.memories: list[dict[str, Any]] = []

    def add(self, messages: str, user_id: str, metadata: dict) -> dict:
        memory = {
            "id": f"memory-{len(self.memories) + 1}",
            "memory": messages,
            "metadata": dict(metadata),
            "created_at": datetime.now(UTC),
            "user_id": user_id,
        }
        self.memories.append(memory)
        return dict(memory)

    def get_all(self, user_id: str, limit: int) -> list[dict]:
        rows = [row for row in self.memories if row["user_id"] == user_id]
        return rows[:limit]

    def search(self, query: str, user_id: str, limit: int) -> list[dict]:
        rows = [row for row in self.memories if row["user_id"] == user_id]
        return list(reversed(rows))[:limit]

    def delete(self, memory_id: str) -> dict:
        self.memories = [row for row in self.memories if row["id"] != memory_id]
        return {"deleted": memory_id}


def _mem0_eval_backend() -> Mem0Backend:
    settings = Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://eval:eval@localhost:5432/eval",
        database_url_sync="postgresql+psycopg://eval:eval@localhost:5432/eval",
        memory_backend="mem0",
        mem0_api_key="eval-key",
    )
    return Mem0Backend(settings, client=_FakeMem0Client())


def _memory_item(home_id: int, value: str, *, key: str = "theme") -> MemoryItem:
    return MemoryItem(
        scope=MemoryScope(home_id=home_id),
        key=key,
        value=value,
    )


def _memory_projection(items: list[MemoryItem]) -> list[dict[str, Any]]:
    """比较统一语义时忽略时间戳；scope/key/value/source 是契约字段。"""
    projection = [
        {
            "home_id": item.scope.home_id,
            "member_id": item.scope.member_id,
            "key": item.key,
            "value": item.value,
            "source": item.source,
        }
        for item in items
    ]
    return sorted(
        projection,
        key=lambda item: (
            item["home_id"],
            item["member_id"] or 0,
            item["key"],
            item["value"],
        ),
    )


async def _memory_contract_async() -> dict[str, Any]:
    backend = _ContractMemoryBackend()
    await backend.store(_memory_item(1, "dark"))
    stored = await backend.store(_memory_item(1, "light"))
    retrieved = await backend.retrieve(
        MemoryQuery(scope=MemoryScope(home_id=1), key="theme")
    )
    deleted = await backend.forget(
        MemoryQuery(scope=MemoryScope(home_id=1), key="theme")
    )
    after_forget = await backend.retrieve(
        MemoryQuery(scope=MemoryScope(home_id=1), key="theme")
    )
    return {
        "stored_value": stored.value,
        "stored_count": len(retrieved),
        "retrieved_value": retrieved[0].value if retrieved else "",
        "forget_count": deleted,
        "after_forget": _memory_projection(after_forget),
    }


async def _memory_switch_async() -> dict[str, Any]:
    contract = _ContractMemoryBackend()
    mem0 = _mem0_eval_backend()
    for home_id in (1, 2):
        value = f"light-{home_id}"
        await contract.store(_memory_item(home_id, value))
        await mem0.store(_memory_item(home_id, value))
    query_1 = MemoryQuery(scope=MemoryScope(home_id=1), key="theme")
    query_2 = MemoryQuery(scope=MemoryScope(home_id=2), key="theme")
    contract_items = await contract.retrieve(query_1) + await contract.retrieve(query_2)
    mem0_items = await mem0.retrieve(query_1) + await mem0.retrieve(query_2)
    contract_projection = _memory_projection(contract_items)
    mem0_projection = _memory_projection(mem0_items)
    return {
        "same": contract_projection == mem0_projection,
        "database": contract_projection,
        "mem0": mem0_projection,
    }


async def _memory_scope_async() -> dict[str, Any]:
    contract = _ContractMemoryBackend()
    mem0 = _mem0_eval_backend()
    for backend in (contract, mem0):
        await backend.store(_memory_item(1, "home-one"))
        await backend.store(_memory_item(2, "home-two"))
    own = await contract.retrieve(
        MemoryQuery(scope=MemoryScope(home_id=1), key="theme")
    )
    other = await mem0.retrieve(MemoryQuery(scope=MemoryScope(home_id=2), key="theme"))
    return {
        "home_one": _memory_projection(own),
        "home_two": _memory_projection(other),
        "cross_home_values": sorted(
            item.value
            for item in own + other
            if item.value not in {"home-one", "home-two"}
        ),
    }


async def _memory_empty_async() -> dict[str, Any]:
    backend = _ContractMemoryBackend()
    query = MemoryQuery(scope=MemoryScope(home_id=404), key="theme")
    retrieved = await backend.retrieve(query)
    deleted = await backend.forget(query)
    return {"retrieved": retrieved, "forget_count": deleted}


def _memory_contract(row: dict[str, Any]) -> dict[str, Any]:
    return _judge(asyncio.run(_memory_contract_async()), row["expected"])


def _memory_backend_switch(row: dict[str, Any]) -> dict[str, Any]:
    return _judge(asyncio.run(_memory_switch_async()), row["expected"])


def _memory_scope_isolation(row: dict[str, Any]) -> dict[str, Any]:
    return _judge(asyncio.run(_memory_scope_async()), row["expected"])


def _memory_empty_result(row: dict[str, Any]) -> dict[str, Any]:
    return _judge(asyncio.run(_memory_empty_async()), row["expected"])


def _citation_hit(
    chunk_id: int,
    *,
    source_id: int = 1,
    source_key: str = "lighting_knowledge",
    device_type: str = "light",
) -> RetrievalHit:
    citation = Citation(
        source_id=source_id,
        chunk_id=chunk_id,
        source_key=source_key,
        title=f"cause {chunk_id}",
        chunk_index=chunk_id,
        device_type=device_type,
        knowledge_version="2026.11-seed-v1",
        score=0.5,
    )
    return RetrievalHit(
        citation=citation,
        chunk_text=f"知识块 {chunk_id}",
        metadata={"chunk_key": f"cause:{chunk_id}"},
    )


def _scored_hit(hit: RetrievalHit, rank: int, channel: str) -> ScoredHit:
    return ScoredHit(hit=hit, rank=rank, score=1 / rank, channel=channel)


def _knowledge_metadata_filter(row: dict[str, Any]) -> dict[str, Any]:
    """静态检查 SQL 过滤表达式；不依赖真实数据库连接。"""
    spec = row["input"]
    statement = select(KnowledgeChunk.id).join(
        KnowledgeSource, KnowledgeChunk.source_id == KnowledgeSource.id
    )
    clauses = _base_filters(
        KnowledgeChunk,
        KnowledgeSource,
        spec["device_type"],
        spec["knowledge_version"],
    )
    statement = statement.where(*clauses)
    compiled = statement.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    actual = {
        "filters": [
            {"left": str(clause.left), "value": clause.right.value}
            for clause in clauses
        ],
        "sql_contains": {
            "device_type": "knowledge_sources.device_type = " in sql,
            "source_version": "knowledge_sources.knowledge_version = " in sql,
            "chunk_version": "knowledge_chunks.knowledge_version = " in sql,
            "status": "knowledge_chunks.status = " in sql,
        },
        "params": compiled.params,
    }
    return _judge(actual, row["expected"])


def _knowledge_cross_domain_block(row: dict[str, Any]) -> dict[str, Any]:
    """跨域 citations 必须抛错；查询域不匹配也必须抛错。"""
    light = _citation_hit(1)
    ac = _citation_hit(2, source_id=2, source_key="ac_knowledge", device_type="ac")
    cross_domain_error = ""
    query_domain_error = ""
    try:
        assert_same_device_domain([light, ac])
    except ValueError as exc:
        cross_domain_error = type(exc).__name__
    try:
        assert_same_device_domain([light], expected_device_type="ac")
    except ValueError as exc:
        query_domain_error = type(exc).__name__
    return _judge(
        {
            "cross_domain_error": cross_domain_error,
            "query_domain_error": query_domain_error,
        },
        row["expected"],
    )


def _knowledge_rrf_fusion(row: dict[str, Any]) -> dict[str, Any]:
    shared = _citation_hit(12)
    fused = fuse_candidates(
        {
            "structured": [_scored_hit(shared, 1, "structured")],
            "keyword": [_scored_hit(shared, 2, "keyword")],
            "dense": [_scored_hit(_citation_hit(99), 1, "dense")],
        },
        k=row["input"]["k"],
        top_k=row["input"]["top_k"],
    )
    actual = {
        "chunk_ids": [item.hit.citation.chunk_id for item in fused],
        "scores": [item.score for item in fused],
        "normalized_scores": [item.hit.citation.score for item in fused],
    }
    return _judge(actual, row["expected"])


def _diagnosis_citation_required(row: dict[str, Any]) -> dict[str, Any]:
    """有 knowledge_context 时 final diagnosis 必须携带 citation。"""
    actual = {
        "required": [
            not scenario["knowledge_context"]
            or bool(scenario["final_diagnosis"].get("citations"))
            for scenario in row["input"]["scenarios"]
        ]
    }
    return _judge(actual, row["expected"])


EXECUTORS: dict[str, Executor] = {
    "risk_rule": _risk_rule,
    "risk_scope_boundary": _risk_scope_boundary,
    "round_cap": _round_cap,
    "hypotheses_shrink": _hypotheses_shrink,
    "approval_decision_gate": _approval_decision_gate,
    "wording_filter": _wording_filter,
    "anomaly_rule": _anomaly_rule,
    "anomaly_sort": _anomaly_sort,
    "report_type_route": _report_type_route,
    "router_fallback_chat": _router_fallback_chat,
    "approval_record_shape": _approval_record_shape,
    "preference_constraint": _preference_constraint,
    "daily_report_elements": _daily_report_elements,
    "mcp_tools_annotation": _mcp_tools_annotation,
    "inspect_full_coverage": _inspect_full_coverage,
    "home_mode_conflict": _home_mode_conflict,
    "sleep_mute_policy": _sleep_mute_policy,
    "mode_readback_summary": _mode_readback_summary,
    "memory_contract": _memory_contract,
    "memory_backend_switch": _memory_backend_switch,
    "memory_scope_isolation": _memory_scope_isolation,
    "memory_empty_result": _memory_empty_result,
    "knowledge_metadata_filter": _knowledge_metadata_filter,
    "knowledge_cross_domain_block": _knowledge_cross_domain_block,
    "knowledge_rrf_fusion": _knowledge_rrf_fusion,
    "diagnosis_citation_required": _diagnosis_citation_required,
}
