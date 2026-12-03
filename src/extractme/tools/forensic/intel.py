"""IOC extraction and optional VirusTotal enrichment."""

from __future__ import annotations

import ipaddress
import json
import os
import re
from typing import Any, Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field

from ..base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec
from .common import RefParams, pick_ref, resolve_input, write_export

IPV4_RE = re.compile(
    r"(?<![\d.])(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}(?![\d.])"
)
IPV6_CANDIDATE_RE = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")
URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
EMAIL_RE = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24}\b")
DOMAIN_RE = re.compile(
    r"(?<![\w@.-])(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,24}(?![\w.-])"
)
SHA256_RE = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{64}(?![0-9A-Fa-f])")
SHA1_RE = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{40}(?![0-9A-Fa-f])")
MD5_RE = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{32}(?![0-9A-Fa-f])")
WINREG_RE = re.compile(
    r"(?i)\b(?:HKEY_(?:LOCAL_MACHINE|CURRENT_USER|CLASSES_ROOT|USERS|CURRENT_CONFIG)|HKLM|HKCU|HKCR|HKU|HKCC)"
    r"(?:\\[^\\\s\"'<>|,;]+)+"
)
MUTEX_RE = re.compile(r"(?i)\b(?:Global|Local)\\[A-Za-z0-9_.{}\-]{3,}")
MUTEX_BASE_RE = re.compile(r"(?i)\\BaseNamedObjects\\[^\s\"'<>|]{3,}")

IOC_ORDER = (
    "url",
    "email",
    "ipv4",
    "ipv6",
    "domain",
    "sha256",
    "sha1",
    "md5",
    "windows_registry",
    "mutex",
)


class IocParams(RefParams):
    text: str = Field("", description="直接分析的文本；为空时读取 evidence_id/id/path")
    limit: int = Field(1000, ge=1, le=100000, description="IOC 总数上限")
    write_json: bool = Field(False, description="写入 exports/<branch>/ioc/*.json")


class VtParams(BaseModel):
    indicator: str = Field(..., min_length=1, description="IP、域名或文件哈希")
    kind: Literal["auto", "ip", "domain", "file"] = Field("auto")
    timeout_sec: int = Field(30, ge=1, le=120)


def _valid_ipv6(value: str) -> bool:
    if "." in value:
        return False
    try:
        return ipaddress.ip_address(value).version == 6
    except ValueError:
        return False


def _url_clean(value: str) -> str:
    return value.rstrip(".,;:!?)]}\"'")


def _extract_text(text: str, limit: int) -> tuple[list[dict[str, str]], bool]:
    items: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    truncated = False

    def add(kind: str, value: str) -> bool:
        nonlocal truncated
        value = value.strip()
        if not value:
            return True
        key = (kind, value)
        if key in seen:
            return True
        if len(items) >= limit:
            truncated = True
            return False
        seen.add(key)
        items.append({"type": kind, "value": value})
        return True

    def scan(kind: str, pattern: re.Pattern[str], *, transform=None) -> None:
        nonlocal truncated
        for match in pattern.finditer(text):
            raw = match.group(0)
            value = transform(raw) if transform is not None else raw
            if value and not add(kind, value):
                return

    scan("url", URL_RE, transform=_url_clean)
    scan("email", EMAIL_RE)
    scan("ipv4", IPV4_RE)
    for match in IPV6_CANDIDATE_RE.finditer(text):
        if not _valid_ipv6(match.group(0)):
            continue
        if not add("ipv6", match.group(0)):
            break
    scan("domain", DOMAIN_RE)
    scan("sha256", SHA256_RE)
    scan("sha1", SHA1_RE)
    scan("md5", MD5_RE)
    scan("windows_registry", WINREG_RE, transform=lambda value: value.rstrip(".,;"))
    scan("mutex", MUTEX_RE)
    scan("mutex", MUTEX_BASE_RE)

    order = {kind: index for index, kind in enumerate(IOC_ORDER)}
    items.sort(key=lambda item: order.get(item["type"], len(order)))
    return items, truncated


async def ioc_extract(params: IocParams, ctx: ToolContext) -> ToolOutput:
    text = params.text
    source = "text"
    if not text.strip():
        path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
        source = key
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ToolError("EXEC_FAILED", f"读取输入失败: {exc}") from exc
        if len(text) > 32 * 1024 * 1024:
            text = text[: 32 * 1024 * 1024]
    items, truncated = _extract_text(text, params.limit)
    by_type: dict[str, list[str]] = {}
    for item in items:
        by_type.setdefault(item["type"], []).append(item["value"])
    artifacts: list[dict[str, Any]] = []
    if params.write_json:
        stem = source.rsplit("/", 1)[-1].rsplit(".", 1)[0][:60] if source != "text" else "text"
        artifact = write_export(
            ctx,
            f"ioc-{stem}.json",
            json.dumps({"source": source, "items": items}, ensure_ascii=False, indent=2).encode("utf-8"),
            intent="ioc.extract",
            subdir="ioc",
        )
        artifacts.append(artifact)
    return ToolOutput(
        data={
            "source": source,
            "items": items,
            "by_type": by_type,
            "count": len(items),
            "truncated": truncated,
        },
        artifacts=artifacts,
        truncated=truncated,
        warnings=([f"IOC 超过 limit={params.limit}"] if truncated else []),
    )


def _vt_kind(indicator: str, requested: str) -> str:
    if requested != "auto":
        return requested
    try:
        ipaddress.ip_address(indicator)
        return "ip"
    except ValueError:
        pass
    if re.fullmatch(r"[0-9A-Fa-f]{32}|[0-9A-Fa-f]{40}|[0-9A-Fa-f]{64}", indicator):
        return "file"
    if DOMAIN_RE.fullmatch(indicator):
        return "domain"
    raise ToolError("BAD_ARGS", "无法判断 indicator 类型；请显式指定 kind=ip/domain/file")


async def vt_lookup(params: VtParams, ctx: ToolContext) -> ToolOutput:
    api_key = os.environ.get("VT_API_KEY", "").strip()
    if not api_key:
        raise ToolError("PERMISSION", "未设置环境变量 VT_API_KEY，无法查询 VirusTotal")
    kind = _vt_kind(params.indicator.strip(), params.kind)
    endpoint = {"ip": "ip_addresses", "domain": "domains", "file": "files"}[kind]
    url = f"https://www.virustotal.com/api/v3/{endpoint}/{quote(params.indicator.strip(), safe='')}"
    headers = {"x-apikey": api_key, "accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=params.timeout_sec) as client:
            response = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        raise ToolError("EXEC_FAILED", f"VirusTotal 请求失败: {exc}") from exc
    if response.status_code == 404:
        return ToolOutput(
            data={
                "indicator": params.indicator,
                "kind": kind,
                "found": False,
                "status": 404,
            }
        )
    if response.status_code in (401, 403):
        raise ToolError("PERMISSION", f"VirusTotal 拒绝访问（HTTP {response.status_code}）；检查 VT_API_KEY 权限")
    if response.status_code == 429:
        raise ToolError("EXEC_FAILED", "VirusTotal API 限流（HTTP 429），请稍后重试")
    if response.status_code >= 400:
        raise ToolError(
            "EXEC_FAILED",
            f"VirusTotal 返回 HTTP {response.status_code}: {response.text[:500]}",
            status=response.status_code,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise ToolError("EXEC_FAILED", "VirusTotal 返回非 JSON 响应") from exc
    attributes = payload.get("data", {}).get("attributes", {}) if isinstance(payload, dict) else {}
    fields = (
        "last_analysis_stats",
        "last_analysis_date",
        "last_submission_date",
        "first_submission_date",
        "reputation",
        "total_votes",
        "tags",
        "type_description",
        "meaningful_name",
        "names",
        "size",
        "sha256",
        "sha1",
        "md5",
        "country",
        "as_owner",
        "asn",
        "network",
        "regional_internet_registry",
        "registrar",
        "creation_date",
        "last_dns_records",
        "categories",
        "popular_threat_classification",
        "sandbox_verdicts",
    )
    selected = {key: attributes[key] for key in fields if key in attributes}
    return ToolOutput(
        data={
            "indicator": params.indicator,
            "kind": kind,
            "found": True,
            "status": response.status_code,
            "attributes": selected,
            "last_analysis_stats": selected.get("last_analysis_stats"),
        },
        warnings=[] if "last_analysis_stats" in selected else ["响应中没有 last_analysis_stats"],
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="ioc.extract",
            description="从文本/文件提取 IPv4/IPv6、域名、URL、email、MD5/SHA1/SHA256、注册表路径与 mutex，并去重限流。",
            params=IocParams,
            handler=ioc_extract,
            read_only=False,
            pack="forensic",
            timeout_sec=300,
        )
    )
    registry.register(
        ToolSpec(
            name="vt.lookup",
            description="用 VT_API_KEY 查询 VirusTotal v3 的 IP/域名/文件哈希，返回 last_analysis_stats 等。",
            params=VtParams,
            handler=vt_lookup,
            read_only=True,
            pack="forensic",
            needs_network=True,
            timeout_sec=120,
        )
    )
