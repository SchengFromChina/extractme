from __future__ import annotations

from types import SimpleNamespace

import pytest

from extractme.audit.ledger import AuditLedger
from extractme.case import create_case
from extractme.config.loader import load_case
from extractme.events import EventBus
from extractme.evidence.service import EvidenceService
from extractme.workspace.registry import Registry
from extractme.workspace.service import WorkspaceService


@pytest.fixture
def case_env(tmp_path):
    paths = create_case(tmp_path, "CASE-2026-001", goal="test goal")
    _, config = load_case(paths.root)
    bus = EventBus(paths.events_jsonl, "CASE-2026-001")
    ledger = AuditLedger(paths.ledger, "CASE-2026-001")
    registry = Registry(paths.registry_db)
    workspace = WorkspaceService(paths, config, bus=bus, ledger=ledger, registry=registry)
    evidence = EvidenceService(paths, registry=registry, ledger=ledger, bus=bus)
    env = SimpleNamespace(
        paths=paths,
        config=config,
        bus=bus,
        ledger=ledger,
        registry=registry,
        workspace=workspace,
        evidence=evidence,
        meta=load_case(paths.root)[0].case,
    )
    yield env
    workspace.close()
