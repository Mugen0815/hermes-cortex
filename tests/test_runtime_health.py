"""Tests for read-only runtime dependency health checks."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cortex.runtime_health import embedding_stack_health, pip_check_health


def test_embedding_stack_health_reports_transitive_import_failure() -> None:
    def broken_import(_name: str):
        raise ModuleNotFoundError("missing opentelemetry exporter helper")

    result = embedding_stack_health(import_module=broken_import)

    assert result.ok is False
    assert result.detail == "chromadb: ModuleNotFoundError: missing opentelemetry exporter helper"


def test_embedding_stack_health_reports_sentence_transformers_failure() -> None:
    def broken_import(name: str):
        if name == "sentence_transformers":
            raise ImportError("broken model stack")
        return object()

    result = embedding_stack_health(import_module=broken_import)

    assert result.ok is False
    assert result.detail == "sentence_transformers: ImportError: broken model stack"


def test_embedding_stack_health_reports_success() -> None:
    result = embedding_stack_health(import_module=lambda _name: object())

    assert result.ok is True
    assert result.detail == "chromadb and sentence_transformers imports ok"


def test_pip_check_health_reports_broken_requirements() -> None:
    def broken_run(*_args, **_kwargs):
        return subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="grpc exporter requires sdk==1.44.0\nsecond problem\n",
            stderr="",
        )

    result = pip_check_health(run=broken_run)

    assert result.ok is False
    assert result.detail == "grpc exporter requires sdk==1.44.0; second problem"


def test_pip_check_health_reports_success() -> None:
    def clean_run(*_args, **_kwargs):
        return subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="No broken requirements found.\n",
            stderr="",
        )

    result = pip_check_health(run=clean_run)

    assert result.ok is True
    assert result.detail == "No broken requirements found."


def test_pip_check_health_uses_active_distribution_environment_when_launcher_has_no_pip(
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []
    environment = tmp_path / "venv"
    site_packages = environment / "lib" / "python3.14" / "site-packages"
    python = environment / "bin" / "python"
    site_packages.mkdir(parents=True)
    python.parent.mkdir()
    python.touch()
    (environment / "pyvenv.cfg").write_text("home = managed\n", encoding="utf-8")

    class Distribution:
        @staticmethod
        def locate_file(_path: str) -> Path:
            return site_packages

    def run(command, **_kwargs):
        calls.append(command)
        if len(calls) == 1:
            return subprocess.CompletedProcess(
                args=command,
                returncode=1,
                stdout="",
                stderr="target-python: No module named pip\n",
            )
        return subprocess.CompletedProcess(
            args=command,
            returncode=0,
            stdout="Checked 120 packages in 2ms\nAll installed packages are compatible\n",
            stderr="",
        )

    result = pip_check_health(
        run=run,
        find_executable=lambda name: "/usr/bin/uv" if name == "uv" else None,
        distribution_for=lambda name: Distribution() if name == "hermes-cortex" else None,
    )

    assert result.ok is True
    assert calls[0][0] == str(python)
    assert calls[1][:3] == ["/usr/bin/uv", "pip", "check"]
    assert calls[1][-1] == str(python)
    assert "All installed packages are compatible" in result.detail


def test_pip_check_health_finds_managed_environment_when_metadata_points_to_source(
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []
    source_checkout = tmp_path / "source"
    environment = tmp_path / "managed-venv"
    site_packages = environment / "lib" / "python3.14" / "site-packages"
    python = environment / "bin" / "python"
    source_checkout.mkdir()
    site_packages.mkdir(parents=True)
    python.parent.mkdir()
    python.touch()
    (environment / "pyvenv.cfg").write_text("home = managed\n", encoding="utf-8")

    class SourceDistribution:
        @staticmethod
        def locate_file(_path: str) -> Path:
            return source_checkout

    def run(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(
            args=command,
            returncode=0,
            stdout="No broken requirements found.\n",
            stderr="",
        )

    result = pip_check_health(
        run=run,
        distribution_for=lambda name: SourceDistribution()
        if name == "hermes-cortex"
        else None,
        search_paths=[str(source_checkout), str(site_packages)],
    )

    assert result.ok is True
    assert calls[0][0] == str(python)


@pytest.mark.parametrize(
    ("verdict", "expected_ok"),
    [([], True), (["unexpected requirement"], False), (None, False)],
    ids=["locked-overrides", "unrelated-mismatch", "truncated-report"],
)
def test_managed_uv_check_defers_to_the_active_generation_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: list[str] | None, expected_ok: bool
) -> None:
    generation = tmp_path / "generation"
    venv = generation / "venv"
    python = venv / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    marker = venv / "pyvenv.cfg"
    marker.write_text("hermes-pm-built = true\n", encoding="utf-8")
    lock = generation / "workspace" / "uv.lock"
    lock.parent.mkdir()
    lock.touch()
    report = "Found 1 incompatibility\n"
    mismatch = "The package `consumer` requires `lib==1`, but `2` is installed\n"
    checked = []

    def evaluate(output: str, selected_lock: Path):
        checked.append((output, selected_lock))
        return verdict

    monkeypatch.setitem(
        sys.modules, "pm.pip_check", SimpleNamespace(unexpected_incompatibilities=evaluate)
    )

    def run(command, **_kwargs):
        if command[0] == str(python):
            return subprocess.CompletedProcess(command, 1, "", "No module named pip")
        assert command[:3] == ["uv", "pip", "check"]
        assert command[-2:] == ["--python", str(python)]
        return subprocess.CompletedProcess(command, 1, report, mismatch)

    def check():
        return pip_check_health(
            run=run,
            find_executable=lambda name: name,
            distribution_for=lambda _: None,
            search_paths=[str(venv)],
        )

    result = check()
    assert result.ok is expected_ok
    assert checked == [(report + "\n" + mismatch, lock)]
    if expected_ok:
        assert "locked overrides" in result.detail
        assert mismatch.strip() in result.detail

    # A nearby lock alone must not grant an exception to a plain interpreter.
    marker.write_text("home = system\n", encoding="utf-8")
    assert not check().ok
    assert len(checked) == 1
    marker.write_text("hermes-pm-built = true\n", encoding="utf-8")
    lock.unlink()
    assert not check().ok
    assert len(checked) == 1
