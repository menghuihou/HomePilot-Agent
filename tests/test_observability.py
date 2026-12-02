"""HTTP span 过滤规则测试：Langfuse 只保留 Agent 决策相关链路。"""

import pytest
from opentelemetry.util.http import parse_excluded_urls

from app.observability import HTTP_SPAN_EXCLUDED_KINDS, HTTP_SPAN_EXCLUDED_URLS


@pytest.mark.parametrize(
    "url",
    [
        "http://testserver/health",
        "http://testserver/homes",
        "http://testserver/homes?limit=20",
        "http://testserver/homes/123/devices",
        "http://testserver/devices/123/events",
        "http://testserver/llm/demo",
        "http://testserver/docs",
        "http://testserver/openapi.json",
    ],
)
def test_non_agent_http_urls_are_excluded(url: str) -> None:
    """CRUD / 探活 / 文档接口不生成 FastAPI HTTP span。"""
    excluded = parse_excluded_urls(HTTP_SPAN_EXCLUDED_URLS)

    assert excluded.url_disabled(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://testserver/chat",
        "http://testserver/chat/stream",
        "http://testserver/approvals/thread-1/decision",
        "http://testserver/inspections/run",
    ],
)
def test_core_agent_http_urls_remain_traced(url: str) -> None:
    """核心 Agent 接口的 server span 保留，便于串联 LangGraph 子图。"""
    excluded = parse_excluded_urls(HTTP_SPAN_EXCLUDED_URLS)

    assert not excluded.url_disabled(url)


def test_asgi_lifecycle_spans_are_disabled() -> None:
    """GET /homes http send 这类 ASGI 子 span 不应导出到 Langfuse。"""

    assert set(HTTP_SPAN_EXCLUDED_KINDS) == {"receive", "send"}
