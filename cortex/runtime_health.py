"""Read-only health checks for Cortex's shared Python runtime."""

from __future__ import annotations

import importlib
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from importlib.metadata import distribution
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class HealthCheck:
    ok: bool
    detail: str


def _one_line(text: str) -> str:
    return "; ".join(line.strip() for line in text.splitlines() if line.strip())


def _venv_python(location: Path) -> str | None:
    """Return the interpreter for the venv containing ``location``."""
    try:
        location = location.resolve()
    except OSError:
        return None

    for parent in (location, *location.parents):
        if not (parent / "pyvenv.cfg").is_file():
            continue
        for relative in (Path("bin/python"), Path("Scripts/python.exe")):
            candidate = parent / relative
            if candidate.is_file():
                return str(candidate)
    return None


def _active_distribution_python(
    distribution_for: Callable[[str], Any],
    search_paths: Iterable[str] | None = None,
) -> str:
    """Resolve the venv backing Cortex's active distribution or import path."""
    locations: list[Path] = []
    try:
        locations.append(Path(distribution_for("hermes-cortex").locate_file("")))
    except Exception:  # noqa: BLE001 - metadata backends can fail independently
        pass

    locations.extend(Path(path) for path in (sys.path if search_paths is None else search_paths) if path)
    for location in locations:
        if python := _venv_python(location):
            return python
    return sys.executable


def embedding_stack_health(
    *,
    import_module: Callable[[str], Any] = importlib.import_module,
) -> HealthCheck:
    """Prove that Chroma and SentenceTransformers can both be imported."""
    for module_name in ("chromadb", "sentence_transformers"):
        try:
            import_module(module_name)
        except Exception as exc:  # noqa: BLE001 - third-party imports can fail in many ways
            return HealthCheck(
                ok=False,
                detail=f"{module_name}: {type(exc).__name__}: {exc}",
            )
    return HealthCheck(ok=True, detail="chromadb and sentence_transformers imports ok")


def _hermes_pm_accounts_for_report(python: str, report: str) -> bool:
    """Accept only overrides verified by Hermes against this generation's lock."""
    # Resolving the interpreter symlink would lead to base Python, not the venv.
    venv = Path(python).parent.parent
    lock = venv.parent / "workspace" / "uv.lock"
    try:
        if not lock.is_file():
            return False
        config = (venv / "pyvenv.cfg").read_text(encoding="utf-8")
        if "hermes-pm-built = true" not in config.splitlines():
            return False
        from pm.pip_check import unexpected_incompatibilities

        # None means incomplete/unparseable output, not a clean report.
        return unexpected_incompatibilities(report, lock) == []
    except (ImportError, OSError, ValueError, KeyError, TypeError):
        return False


def pip_check_health(
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    find_executable: Callable[[str], str | None] = shutil.which,
    distribution_for: Callable[[str], Any] = distribution,
    search_paths: Iterable[str] | None = None,
) -> HealthCheck:
    """Run pip's installed-distribution consistency check without mutating state."""
    active_python = _active_distribution_python(distribution_for, search_paths)
    try:
        result = run(
            [active_python, "-m", "pip", "check"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return HealthCheck(ok=False, detail=f"{type(exc).__name__}: {exc}")

    combined_output = (result.stdout or "") + "\n" + (result.stderr or "")
    if result.returncode != 0 and "No module named pip" in combined_output:
        uv = find_executable("uv")
        if uv:
            try:
                result = run(
                    [uv, "pip", "check", "--no-config", "--color", "never",
                     "--python", active_python],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return HealthCheck(ok=False, detail=f"{type(exc).__name__}: {exc}")
            report = (result.stdout or "") + "\n" + (result.stderr or "")
            if result.returncode == 1 and _hermes_pm_accounts_for_report(active_python, report):
                return HealthCheck(
                    ok=True, detail=f"Hermes PM locked overrides only: {_one_line(report)}"
                )

    detail = _one_line(result.stdout or result.stderr)
    if not detail:
        detail = f"pip check exited {result.returncode} without output"
    return HealthCheck(ok=result.returncode == 0, detail=detail)
