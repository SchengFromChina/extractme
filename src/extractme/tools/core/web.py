"""Read-only web fetch for threat-intel lookups."""

from __future__ import annotations

import re
from html.parser import HTMLParser

import httpx
from pydantic import BaseModel, Field

from ..base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self._skip += 1
        if tag in {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "pre"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"} and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(html)
    except Exception:
        return html
    text = "".join(parser.parts)
    return re.sub(r"\n{3,}", "\n\n", text)


class WebParams(BaseModel):
    url: str = Field(description="http(s) URL")
    timeout_sec: int = Field(30, ge=1, le=120)
    max_chars: int = Field(20000, ge=1000, le=200000)
    raw_html: bool = False


async def web_tool(params: WebParams, ctx: ToolContext) -> ToolOutput:
    if not params.url.lower().startswith(("http://", "https://")):
        raise ToolError("BAD_ARGS", "只允许 http/https URL")
    headers = {"User-Agent": "ExtractMe/0.1 (DFIR analysis)"}
    try:
        async with httpx.AsyncClient(timeout=params.timeout_sec, follow_redirects=True) as client:
            response = await client.get(params.url, headers=headers)
    except httpx.HTTPError as exc:
        raise ToolError("EXEC_FAILED", f"请求失败: {exc}") from exc
    content_type = response.headers.get("content-type", "")
    body = response.text
    if "html" in content_type and not params.raw_html:
        body = html_to_text(body)
    truncated = len(body) > params.max_chars
    body = body[: params.max_chars]
    return ToolOutput(
        data={
            "url": str(response.url),
            "status": response.status_code,
            "content_type": content_type,
            "text": body,
        },
        truncated=truncated,
        warnings=[] if response.status_code < 400 else [f"HTTP {response.status_code}"],
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="web",
            description="只读抓取网页/API（威胁情报查询用）；HTML 自动转文本。",
            params=WebParams,
            handler=web_tool,
            read_only=True,
            pack="core",
            needs_network=True,
            timeout_sec=150,
        )
    )
