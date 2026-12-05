"""Command line interface (DESIGN.md §11)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .case import CasePaths, create_case, list_cases
from .config.loader import init_user_config, load_case
from .config.schema import AppConfig, ModelRoles
from .config.secrets import resolve_api_key
from .diagnostics import collect_diagnostics, plain_rows, required_ok


def _print_table(rows: list[tuple[str, str, str]]) -> None:
    width = max((len(row[0]) for row in rows), default=8)
    for status, name, detail in rows:
        print(f"{status}  {name:<{width}}  {detail}")


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.dir).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    (target / "cases").mkdir(exist_ok=True)
    path = init_user_config(force=args.force)
    print(f"已初始化目录: {target}")
    print(f"用户配置: {path}")
    print("下一步: 直接运行 extractme 打开首页，或 extractme case new --name CASE-2026-001 --base cases")
    return 0


def cmd_case_new(args: argparse.Namespace) -> int:
    base = Path(args.base).expanduser().resolve()
    base.mkdir(parents=True, exist_ok=True)
    paths = create_case(
        base,
        args.name,
        examiner=args.examiner,
        timezone=args.timezone,
        description=args.description,
        goal=args.goal,
    )
    print(f"已创建案件: {paths.root}")
    print(f"证据目录: {paths.evidence}")
    print(f"下一步: 将证据放入 evidence/ 后运行 extractme tui --case \"{paths.root}\"")
    print("或直接运行 extractme 打开首页，输入目标开始分析。")
    return 0


def cmd_case_list(args: argparse.Namespace) -> int:
    cases = list_cases(Path(args.base).expanduser().resolve())
    if not cases:
        print("没有案件。")
        return 0
    rows = []
    for paths in cases:
        try:
            meta = load_case(paths.root)[0].case
            rows.append((meta.id, meta.name, meta.created_at, str(paths.root)))
        except Exception as exc:
            rows.append(("?", "?", str(exc), str(paths.root)))
    width = max(len(row[0]) for row in rows)
    for case_id, name, created, root in rows:
        print(f"{case_id:<{width}}  {created}  {name}  {root}")
    return 0


def cmd_evidence_add(args: argparse.Namespace) -> int:
    from .audit.ledger import AuditLedger
    from .events import EventBus
    from .evidence.service import EvidenceService
    from .workspace.registry import Registry

    paths = CasePaths.open(Path(args.case))
    meta = load_case(paths.root)[0].case
    registry = Registry(paths.registry_db)
    try:
        service = EvidenceService(
            paths,
            registry=registry,
            ledger=AuditLedger(paths.ledger, meta.id),
            bus=EventBus(paths.events_jsonl, meta.id),
        )
        record = service.add(
            args.path,
            kind=args.kind,
            note=args.note,
            external=args.external,
        )
        print(f"Evidence: {record.id}")
        print(f"Path: {record.path}")
        if record.access_path and record.access_path != record.path:
            print(f"Access path: {record.access_path}")
        print(f"Kind: {record.kind}")
        print(f"Size: {record.size}")
        print(f"SHA-256: {record.sha256}")
        if record.external:
            print("Mode: external in-place read-only reference (image not copied)")
    finally:
        registry.close()
    return 0


def cmd_tui(args: argparse.Namespace) -> int:
    from .tui.app import ExtractMeApp

    case = getattr(args, "case", "") or ""
    home_dir = getattr(args, "dir", None)
    if not case:
        app = ExtractMeApp(None, goal=args.goal, fake=args.fake, home_dir=home_dir)
    else:
        app = ExtractMeApp(Path(case), goal=args.goal, fake=args.fake, home_dir=home_dir)
    app.run()
    return 0


def cmd_home(args: argparse.Namespace) -> int:
    from .tui.app import ExtractMeApp

    app = ExtractMeApp(None, goal=args.goal, fake=args.fake, home_dir=args.dir)
    app.run()
    return 0


def _fake_provider():
    from .providers.fake import FakeProvider, FakeTurn

    def responder(req):
        system = req.messages[0].content if req.messages else ""
        if "# ExtractMe Planner" in system:
            payload = {
                "nodes": [
                    {
                        "title": "证据与工作区检查",
                        "goal": "检查证据清单与工作区状态，确认可分析范围。",
                        "acceptance": "输出证据清单与工作区状态。",
                        "skill": "chain-of-custody",
                        "tools": ["evidence.list", "ws_status", "read"],
                        "budget_tokens": 30000,
                    },
                    {
                        "title": "初筛与发现汇总",
                        "goal": "按可用证据做初筛，汇总发现与 IOC。",
                        "acceptance": "形成可复核的发现列表。",
                        "skill": "disk-image-triage",
                        "tools": ["evidence.list", "ws_status", "read", "grep"],
                        "budget_tokens": 30000,
                    },
                ]
            }
            return FakeTurn(text=json.dumps(payload, ensure_ascii=False))
        if "# ExtractMe Reviewer" in system:
            return FakeTurn(
                text=json.dumps(
                    {
                        "review_id": "",
                        "tree_revision": 0,
                        "summary": "离线演示：节点完成，无树操作。",
                        "evidence": [],
                        "scores": {},
                        "ops": [],
                    },
                    ensure_ascii=False,
                )
            )
        return FakeTurn(text="<FINAL> 离线演示完成：已检查当前可用证据与工作区状态。证据引用见工作区与审计账本。")

    return FakeProvider(responder=responder)


def _missing_keys(config: AppConfig) -> list[str]:
    missing = []
    for role in ("planner", "worker", "reviewer", "reporter"):
        provider_name, model = config.model_for(role)
        provider = config.provider(provider_name)
        key = resolve_api_key(provider_name, provider)
        local = "127.0.0.1" in provider.base_url or "localhost" in provider.base_url
        if not key and not local:
            missing.append(f"{role}: {provider_name}/{model}（{provider.api_key_env or '未设置 api_key_env'}）")
    return missing


async def _console_confirm(action: str, detail: dict[str, Any]) -> bool:
    if not sys.stdin.isatty():
        return False
    answer = await asyncio.to_thread(
        input, f"需要确认 [{action}] {json.dumps(detail, ensure_ascii=False)[:300]} (y/N): "
    )
    return answer.strip().lower() in {"y", "yes"}


def cmd_run(args: argparse.Namespace) -> int:
    if not args.case:
        print("需要 --case 指定案件目录。")
        return 2
    from .orchestration.orchestrator import Orchestrator
    from .providers.registry import ProviderRegistry

    case_dir = Path(args.case)
    _, config = load_case(CasePaths.open(case_dir).root)
    providers = None
    if args.fake:
        fake = _fake_provider()
        config = config.model_copy(
            update={
                "default": ModelRoles(
                    planner="fake/fake",
                    worker="fake/fake",
                    reviewer="fake/fake",
                    reporter="fake/fake",
                )
            }
        )
        providers = ProviderRegistry(config, providers={"fake": fake})
    else:
        missing = _missing_keys(config)
        if missing:
            print("Provider 未配置完整，缺少 API Key：")
            for item in missing:
                print(f"  - {item}")
            print("可设置环境变量，或使用 --fake 运行离线演示。")
            return 2
        providers = ProviderRegistry(config)
    orchestrator = Orchestrator(
        case_dir,
        config=config,
        providers=providers,
        confirm=None if args.yes else _console_confirm,
        auto_confirm=args.yes,
    )
    formats = ("md", "html") if args.report == "both" else (args.report,)

    async def execute():
        try:
            return await orchestrator.run(
                args.goal or None,
                max_nodes=args.max_nodes,
                auto_report=not args.no_report,
                formats=formats,
            )
        finally:
            await orchestrator.aclose()

    result = asyncio.run(execute())
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"案件: {result.case_id}")
        print(f"节点: {result.nodes_total} · 完成 {result.committed} · 失败 {result.failed} · 剪枝 {result.pruned}")
        print(f"Token: {result.tokens} · 费用: ${result.cost_usd:.6f}")
        if result.report_paths:
            print("报告:")
            for path in result.report_paths:
                print(f"  - {path}")
        if result.error:
            print(f"错误: {result.error}")
    return 0 if not result.error else 1


def cmd_report(args: argparse.Namespace) -> int:
    from .orchestration.orchestrator import Orchestrator
    from .providers.registry import ProviderRegistry

    if not args.case:
        print("需要 --case 指定案件目录。")
        return 2
    _, config = load_case(CasePaths.open(args.case).root)
    fake = _fake_provider()
    config = config.model_copy(
        update={
            "default": ModelRoles(
                planner="fake/fake", worker="fake/fake", reviewer="fake/fake", reporter="fake/fake"
            )
        }
    )
    providers = ProviderRegistry(config, providers={"fake": fake})
    orchestrator = Orchestrator(
        args.case,
        config=config,
        providers=providers,
        confirm=None if args.yes else _console_confirm,
        auto_confirm=args.yes,
    )
    formats = ("md", "html") if args.format == "both" else (args.format,)
    try:
        paths = asyncio.run(orchestrator.generate_report(confirm=not args.yes, summary=args.summary, formats=formats))
    finally:
        orchestrator.close()
    if not paths:
        print("报告未生成（未确认）。使用 --yes 自动确认。")
        return 1
    for path in paths:
        print(path)
    return 0


def cmd_audit_verify(args: argparse.Namespace) -> int:
    from .audit.ledger import AuditLedger

    target = Path(args.case).expanduser().resolve()
    ledger_path = target / "audit" / "ledger.jsonl" if target.is_dir() else target
    if not ledger_path.exists():
        print(f"账本不存在: {ledger_path}")
        return 2
    ledger = AuditLedger(ledger_path, target.name)
    result = ledger.verify()
    if result.ok:
        print(f"审计链校验通过：{result.count} 条记录，digest={ledger.digest()}")
        return 0
    print(f"审计链校验失败：seq={result.error_seq} {result.error}")
    return 1


def cmd_replay(args: argparse.Namespace) -> int:
    from .audit.events import read_events, replay_summary

    target = Path(args.events).expanduser().resolve()
    if target.is_dir():
        candidates = [
            target / "events.jsonl",
            target / ".extractme" / "events.jsonl",
            target / "audit" / "events.jsonl",
        ]
        target = next((candidate for candidate in candidates if candidate.exists()), candidates[0])
    if not target.exists():
        print(f"事件文件不存在: {target}")
        return 2
    summary = replay_summary(target)
    print(f"事件数: {summary['count']} · {summary['first']} → {summary['last']}")
    for event_type, count in summary["types"].items():
        print(f"  {event_type:<24} {count}")
    if args.limit:
        for event in read_events(target)[-args.limit :]:
            print(f"{event.ts} [{event.type}] {json.dumps(event.payload, ensure_ascii=False)[:200]}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    case_dir = Path(args.case).expanduser().resolve() if args.case else None
    rows = collect_diagnostics(case_dir=case_dir)
    _print_table(plain_rows(rows))
    print()
    print("提示：外部工具缺失不影响核心流程；证据解析优先使用 Python 原生实现。")
    if args.install:
        print("安装建议（本命令不会自动安装，请逐项确认）：")
        print("  uv sync --extra forensic")
        print("  winget install Wireshark.Wireshark")
        print("  winget install Python.Python.3.12")
        print("  # Volatility3: uv pip install volatility3")
        print("  # SleuthKit / Ghidra / rizin: 从官网下载并加入 PATH")
    return 0 if required_ok(rows) else 1


def cmd_mcp_serve(args: argparse.Namespace) -> int:
    if not args.case:
        print("MCP serve 需要 --case 以复用工作区/证据服务。")
        return 2
    try:
        from .mcp.server import McpServer
    except ImportError as exc:
        print(f"MCP 服务端模块不可用: {exc}")
        return 2
    from .orchestration.orchestrator import Orchestrator
    from .providers.registry import ProviderRegistry

    orchestrator = Orchestrator(
        args.case,
        providers=ProviderRegistry(load_case(Path(args.case))[1]),
        auto_confirm=False,
    )
    registry = orchestrator.tools
    root = orchestrator.tree.get(orchestrator.tree.root or "")
    server = McpServer(
        registry,
        lambda: orchestrator._node_context(root),
        allow_write=args.allow_write,
    )
    try:
        if args.transport == "stdio":
            server.serve_stdio_sync()
        else:
            server.serve_http(host=args.host, port=args.port, block=True)
    except KeyboardInterrupt:
        return 0
    finally:
        orchestrator.close()
    return 0


def cmd_version(args: argparse.Namespace) -> int:
    print(f"ExtractMe {__version__}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="extractme", description="ExtractMe 电子取证智能体")
    parser.add_argument("--version", action="version", version=f"ExtractMe {__version__}")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("init", help="初始化项目/用户配置")
    p.add_argument("dir", nargs="?", default=".")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_init)

    case = sub.add_parser("case", help="案件管理")
    case_sub = case.add_subparsers(dest="case_command")
    p = case_sub.add_parser("new", help="新建案件")
    p.add_argument("--name", required=True)
    p.add_argument("--base", default="cases")
    p.add_argument("--examiner", default="")
    p.add_argument("--timezone", default="UTC")
    p.add_argument("--description", default="")
    p.add_argument("--goal", default="")
    p.set_defaults(func=cmd_case_new)
    p = case_sub.add_parser("list", help="列出案件")
    p.add_argument("--base", default="cases")
    p.set_defaults(func=cmd_case_list)

    evidence = sub.add_parser("evidence", help="证据管理")
    evidence_sub = evidence.add_subparsers(dest="evidence_command")
    p = evidence_sub.add_parser("add", help="登记证据（--external 原位只读引用，不复制）")
    p.add_argument("path")
    p.add_argument("--case", required=True)
    p.add_argument("--external", action="store_true", help="原位只读引用，不复制镜像")
    p.add_argument("--kind", default=None)
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_evidence_add)

    p = sub.add_parser("home", help="启动首页（opencode 风格）")
    p.add_argument("--dir", default=None, help="工作目录")
    p.add_argument("--goal", default="")
    p.add_argument("--fake", action="store_true", help="离线演示 Provider")
    p.set_defaults(func=cmd_home)

    p = sub.add_parser("tui", help="启动 TUI（无 --case 时进入首页）")
    p.add_argument("--case", default="")
    p.add_argument("--dir", default=None, help="首页工作目录")
    p.add_argument("--goal", default="")
    p.add_argument("--fake", action="store_true", help="离线演示 Provider")
    p.set_defaults(func=cmd_tui)

    p = sub.add_parser("run", help="无头模式运行分析")
    p.add_argument("goal", nargs="?", default="")
    p.add_argument("--case", required=True)
    p.add_argument("--yes", action="store_true", help="自动确认破坏性操作")
    p.add_argument("--fake", action="store_true", help="离线演示 Provider")
    p.add_argument("--max-nodes", type=int, default=24)
    p.add_argument("--no-report", action="store_true")
    p.add_argument("--report", choices=["md", "html", "both"], default="both")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("report", help="生成报告")
    p.add_argument("case")
    p.add_argument("--format", choices=["md", "html", "both"], default="both")
    p.add_argument("--summary", default=None)
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("audit", help="审计账本")
    audit_sub = p.add_subparsers(dest="audit_command")
    p2 = audit_sub.add_parser("verify", help="校验哈希链")
    p2.add_argument("case")
    p2.set_defaults(func=cmd_audit_verify)

    p = sub.add_parser("replay", help="回放事件")
    p.add_argument("events")
    p.add_argument("--limit", type=int, default=0)
    p.set_defaults(func=cmd_replay)

    p = sub.add_parser("doctor", help="环境检查")
    p.add_argument("--install", action="store_true")
    p.add_argument("--case", default="")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("mcp", help="MCP 服务")
    mcp_sub = p.add_subparsers(dest="mcp_command")
    p2 = mcp_sub.add_parser("serve", help="启动内置 MCP 服务")
    p2.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    p2.add_argument("--host", default="127.0.0.1")
    p2.add_argument("--port", type=int, default=8765)
    p2.add_argument("--allow-write", action="store_true")
    p2.add_argument("--case", default="")
    p2.set_defaults(func=cmd_mcp_serve)
    return parser


SUBCOMMANDS = {
    "init",
    "case",
    "evidence",
    "home",
    "tui",
    "run",
    "report",
    "audit",
    "replay",
    "doctor",
    "mcp",
}


def main(argv: list[str] | None = None) -> int:
    if sys.platform == "win32" and sys.stdout.isatty():
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream.encoding and stream.encoding.lower().replace("-", "") != "utf8":
                stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, OSError):
            pass
    parser = build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw:
        if os.environ.get("EXTRACTME_NO_TUI") or not (sys.stdin.isatty() and sys.stdout.isatty()):
            parser.print_help()
            return 0
        raw = ["home"]
    elif raw[0] not in SUBCOMMANDS and not raw[0].startswith("-"):
        candidate = Path(raw[0]).expanduser()
        if candidate.exists():
            if candidate.is_file() and candidate.name == "case.toml":
                raw = ["tui", "--case", str(candidate.parent), *raw[1:]]
            elif candidate.is_dir() and (candidate / "case.toml").exists():
                raw = ["tui", "--case", raw[0], *raw[1:]]
            else:
                raw = ["home", "--dir", raw[0], *raw[1:]]
    args = parser.parse_args(raw)
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    if args.command == "case" and not getattr(args, "case_command", None):
        parser.parse_args(["case", "--help"])
        return 0
    if args.command == "audit" and not getattr(args, "audit_command", None):
        parser.parse_args(["audit", "--help"])
        return 0
    if args.command == "mcp" and not getattr(args, "mcp_command", None):
        parser.parse_args(["mcp", "--help"])
        return 0
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130
    except Exception as exc:
        if os.environ.get("EXTRACTME_DEBUG"):
            raise
        print(f"错误: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
