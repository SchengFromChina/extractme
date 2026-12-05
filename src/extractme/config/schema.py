"""Pydantic configuration schema (DESIGN.md §9)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class AppSection(BaseModel):
    model_config = ConfigDict(extra="allow")
    language: str = "zh-CN"
    timezone: str = "UTC"
    data_dir: str = ""
    log_level: str = "INFO"
    last_dir: str = ""
    recent_cases: list[str] = Field(default_factory=list)


class ModelRoles(BaseModel):
    model_config = ConfigDict(extra="allow")
    planner: str = "deepseek/deepseek-reasoner"
    worker: str = "deepseek/deepseek-chat"
    reviewer: str = "opencode/deepseek-v4.1-flash"
    reporter: str = "deepseek/deepseek-chat"


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="allow")
    base_url: str
    api_key_env: str = ""
    wire: Literal["openai-chat", "openai-responses", "anthropic"] = "openai-chat"
    timeout_sec: int = 120
    enabled: bool = True
    headers: dict[str, str] = Field(default_factory=dict)
    models: dict[str, Any] = Field(default_factory=dict)


class TuiSection(BaseModel):
    model_config = ConfigDict(extra="allow")
    layout: str = "tree-lr"
    node_width: int = 28
    mouse: bool = True
    show_pruned: Literal["ghost", "hide"] = "ghost"
    refresh_fps: int = 20
    compact: bool = False
    theme: str = "default"
    inspector_width: int = 42
    event_pane_height: int = 10


class WorkspaceSection(BaseModel):
    model_config = ConfigDict(extra="allow")
    root: str = "work"
    lease_ttl_sec: int = 120
    conflict: Literal["diff3", "quarantine", "ask"] = "diff3"
    watch_external: bool = True
    max_history_mb: int = 8
    immutable_mb: int = 16


class BranchesSection(BaseModel):
    model_config = ConfigDict(extra="allow")
    max_live: int = 5
    max_fanout: int = 3
    max_depth: int = 6
    max_switches: int = 3
    review_every_steps: int = 4
    switch_margin: float = 0.12
    hysteresis: int = 2
    auto_add: bool = True
    auto_prune: bool = False
    prefer_fork_over_rewind: bool = True


class BudgetSection(BaseModel):
    model_config = ConfigDict(extra="allow")
    default_tokens: int = 120_000
    default_usd: float = 2.0
    warn_at: float = 0.80


class SecuritySection(BaseModel):
    model_config = ConfigDict(extra="allow")
    evidence_readonly: bool = True
    path_jail: bool = True
    bash_mode: Literal["normal", "strict"] = "normal"
    network: Literal["allow", "deny"] = "allow"
    redact_before_cloud: bool = False
    require_confirm: list[str] = Field(
        default_factory=lambda: ["prune", "rollback", "final_report", "delete_artifact"]
    )


class AuditSection(BaseModel):
    model_config = ConfigDict(extra="allow")
    full_content: bool = False


class ForensicsSection(BaseModel):
    model_config = ConfigDict(extra="allow")
    volatility_path: str = ""
    tshark_path: str = ""
    ghidra_path: str = ""
    yara_rules_dir: str = ""
    sleuthkit_path: str = ""
    qemu_img_path: str = ""
    strings_path: str = ""


class McpServerConfig(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str
    transport: Literal["stdio", "http"] = "stdio"
    command: str = ""
    args: list[str] = Field(default_factory=list)
    url: str = ""
    env: dict[str, str] = Field(default_factory=dict)
    enabled: bool = False
    acl: list[str] = Field(default_factory=list)
    timeout_sec: int = 120


class McpSection(BaseModel):
    model_config = ConfigDict(extra="allow")
    enabled: bool = True
    servers: list[McpServerConfig] = Field(default_factory=list)


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="allow")
    app: AppSection = Field(default_factory=AppSection)
    default: ModelRoles = Field(default_factory=ModelRoles)
    providers: dict[str, ProviderConfig] = Field(
        default_factory=lambda: {
            "deepseek": ProviderConfig(
                base_url="https://api.deepseek.com/v1", api_key_env="DEEPSEEK_API_KEY"
            ),
            "opencode": ProviderConfig(
                base_url="https://opencode.ai/zen/v1", api_key_env="OPENCODE_API_KEY"
            ),
            "openai": ProviderConfig(
                base_url="https://api.openai.com/v1", api_key_env="OPENAI_API_KEY"
            ),
            "local": ProviderConfig(
                base_url="http://127.0.0.1:11434/v1", api_key_env="OLLAMA_API_KEY"
            ),
        }
    )
    tui: TuiSection = Field(default_factory=TuiSection)
    workspace: WorkspaceSection = Field(default_factory=WorkspaceSection)
    branches: BranchesSection = Field(default_factory=BranchesSection)
    budget: BudgetSection = Field(default_factory=BudgetSection)
    security: SecuritySection = Field(default_factory=SecuritySection)
    audit: AuditSection = Field(default_factory=AuditSection)
    forensics: ForensicsSection = Field(default_factory=ForensicsSection)
    mcp: McpSection = Field(default_factory=McpSection)

    def resolved_data_dir(self) -> Path:
        import platformdirs

        raw = self.app.data_dir or platformdirs.user_data_dir("extractme")
        return Path(raw).expanduser().resolve()

    def model_for(self, role: str) -> tuple[str, str]:
        ref = getattr(self.default, role, self.default.worker)
        provider, _, model = ref.partition("/")
        if not model:
            provider, model = "deepseek", provider
        return provider, model

    def provider(self, name: str) -> ProviderConfig:
        try:
            return self.providers[name]
        except KeyError as exc:
            raise KeyError(f"未配置 Provider: {name}（可选: {', '.join(self.providers)}）") from exc


class CaseMeta(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    name: str = ""
    examiner: str = ""
    timezone: str = "UTC"
    created_at: str = ""
    description: str = ""
    goal: str = ""
    evidence: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        import re

        if not re.fullmatch(r"CASE-\d{4}-\d{3,}", value):
            raise ValueError("案件 ID 必须形如 CASE-YYYY-NNN")
        return value


class CaseConfig(BaseModel):
    model_config = ConfigDict(extra="allow")
    case: CaseMeta
    app: AppSection | None = None
    default: ModelRoles | None = None
    providers: dict[str, ProviderConfig] | None = None
    tui: TuiSection | None = None
    workspace: WorkspaceSection | None = None
    branches: BranchesSection | None = None
    budget: BudgetSection | None = None
    security: SecuritySection | None = None
    audit: AuditSection | None = None
    forensics: ForensicsSection | None = None
    mcp: McpSection | None = None
