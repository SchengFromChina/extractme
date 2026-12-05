"""Environment diagnostics shared by ``extractme doctor`` and the TUI."""

from __future__ import annotations

import importlib.util
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from .config.loader import load_case, load_config
from .config.schema import AppConfig
from .config.secrets import secret_statuses

CORE_MODULES = ["textual", "rich", "httpx", "pydantic", "jinja2", "yaml", "tomli_w", "filelock", "platformdirs"]
OPTIONAL_MODULES = {
    "pytsk3": "磁盘镜像解析（E01/raw）",
    "pyewf": "EWF/E01 容器读取（libewf-python）",
    "yara": "YARA 扫描",
    "pefile": "PE 静态分析",
    "Evtx": "EVTX 解析",
    "regipy": "注册表解析",
    "volatility3": "内存取证（Volatility3）",
    "scapy": "PCAP 原生解析",
}
OPTIONAL_BINARIES = {
    "vol": "Volatility3",
    "vol.py": "Volatility3",
    "fls": "SleuthKit",
    "icat": "SleuthKit",
    "mmls": "SleuthKit",
    "tshark": "Wireshark/tshark",
    "capinfos": "Wireshark",
    "yara": "YARA CLI",
    "rizin": "rizin",
    "ghidraRun": "Ghidra",
    "analyzeHeadless": "Ghidra",
    "qemu-img": "QEMU",
    "java": "JDK",
    "git": "Git（diff3 合并）",
}


@dataclass(frozen=True, slots=True)
class Diagnostic:
    status: str  # ✓ / ✗ / ⚠
    name: str
    detail: str
    required: bool = False

    @property
    def ok(self) -> bool:
        return self.status == "✓"


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def collect_diagnostics(
    config: AppConfig | None = None,
    *,
    case_dir: Path | None = None,
    tty: bool | None = None,
) -> list[Diagnostic]:
    rows: list[Diagnostic] = []
    py_ok = sys.version_info >= (3, 12)
    rows.append(Diagnostic("✓" if py_ok else "✗", "Python", sys.version.split()[0], required=True))
    for name in CORE_MODULES:
        present = _has_module(name)
        rows.append(
            Diagnostic(
                "✓" if present else "✗",
                f"python:{name}",
                "已安装" if present else "缺失（核心依赖）",
                required=True,
            )
        )
    for name, label in OPTIONAL_MODULES.items():
        present = _has_module(name)
        rows.append(Diagnostic("✓" if present else "⚠", f"python:{name}", label if present else f"可选：{label}"))
    for name, label in OPTIONAL_BINARIES.items():
        path = shutil.which(name)
        rows.append(Diagnostic("✓" if path else "⚠", f"bin:{name}", path or f"未安装（{label}，可选）"))
    try:
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.close()
        rows.append(Diagnostic("✓", "sqlite", "WAL 可用", required=True))
    except Exception as exc:
        rows.append(Diagnostic("✗", "sqlite", str(exc), required=True))
    try:
        free_gb = shutil.disk_usage(Path.cwd()).free / (1024**3)
        rows.append(Diagnostic("✓" if free_gb >= 2 else "⚠", "disk", f"{free_gb:.1f} GB 可用"))
    except OSError:
        pass
    is_tty = sys.stdout.isatty() if tty is None else tty
    rows.append(Diagnostic("✓" if is_tty else "⚠", "terminal", "TTY" if is_tty else "非 TTY"))
    if config is None:
        try:
            if case_dir is not None:
                _, config = load_case(case_dir)
            else:
                config = load_config()
        except Exception as exc:
            rows.append(Diagnostic("⚠", "config", str(exc)))
    if config is not None:
        for status in secret_statuses(config):
            provider = config.providers.get(status.provider)
            local = bool(
                provider
                and ("127.0.0.1" in provider.base_url or "localhost" in provider.base_url)
            )
            if status.present:
                detail = f"已设置（{status.source or '未知来源'}）"
            elif local:
                detail = "本地 Provider，无需 Key"
            else:
                detail = f"未设置 {status.env_name or 'API Key'}"
            rows.append(Diagnostic("✓" if status.present or local else "⚠", f"key:{status.provider}", detail))
    return rows


def required_ok(rows: list[Diagnostic]) -> bool:
    return all(row.ok for row in rows if row.required)


def plain_rows(rows: list[Diagnostic]) -> list[tuple[str, str, str]]:
    return [(row.status, row.name, row.detail) for row in rows]
