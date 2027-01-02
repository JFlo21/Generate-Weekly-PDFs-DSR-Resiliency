"""Every Smartsheet client of the pipeline waits out a 429.

``smartsheet_call_with_retry`` does not retry a 429 itself: the client does,
if ``pipeline.retry.build_smartsheet_client`` built it. Offline: no client
here ever sends a request.
"""
from __future__ import annotations

import ast
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from typing import Any, Callable
from unittest import mock

import smartsheet

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from pipeline.retry import RateLimitAwareBackoff  # noqa: E402

# ``archive`` holds old copies that never import the helper.
_SKIPPED_DIRS = {"archive", "tests", "node_modules", "venv", "env"}
# Code that reaches the helper does so through one of these.
_HELPER_PACKAGES = {"pipeline", "generate_weekly_pdfs"}


def _called_name(node: ast.AST) -> str | None:
    """Name of the called function or class, without its module."""
    if not isinstance(node, ast.Call):
        return None
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return node.func.id if isinstance(node.func, ast.Name) else None


def _clients_built(source: str) -> tuple[int, list[int]]:
    """``(clients from build_smartsheet_client, lines that build one
    directly)``; ``(0, [])`` for a module without a pipeline import."""
    nodes = list(ast.walk(ast.parse(source)))
    imported: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # A relative import has no package name: it is inside one.
            imported.add("pipeline" if node.level else node.module or "")
    if not {name.split(".")[0] for name in imported} & _HELPER_PACKAGES:
        return 0, []
    called = [(_called_name(node), node) for node in nodes]
    return (
        sum(name == "build_smartsheet_client" for name, _ in called),
        [node.lineno for name, node in called if name == "Smartsheet"])


def _python_files() -> list[Path]:
    found: list[Path] = []
    for folder, dirs, files in os.walk(_REPO_ROOT):
        dirs[:] = [
            d for d in dirs
            if d not in _SKIPPED_DIRS and not d.startswith(".")]
        found.extend(Path(folder, f) for f in files if f.endswith(".py"))
    return found


class EveryClientHasTheBackoffTests(unittest.TestCase):
    def test_no_module_that_uses_the_helper_builds_its_own_client(
        self,
    ) -> None:
        checked: set[str] = set()
        direct: list[str] = []
        for path in _python_files():
            name = path.relative_to(_REPO_ROOT).as_posix()
            count, lines = _clients_built(
                path.read_text(encoding="utf-8-sig"))
            if count:
                checked.add(name)
            direct.extend(f"{name}:{line}" for line in lines)
        self.assertEqual(
            direct, [],
            "Build these clients with build_smartsheet_client() from "
            "pipeline.retry")
        # The scan still finds the clients it is meant to protect.
        self.assertLessEqual({
            "pipeline/orchestrate.py", "scripts/mem04_experiment.py",
            "scripts/backfill_attribution_snapshot.py",
            "diagnose_pricing_issues.py", "analyze_excel_totals.py",
        }, checked)

    def test_the_scan_recognises_each_way_to_build_a_client(self) -> None:
        uses = "from pipeline.fetch import get_all_source_rows\n"
        for source, expected in (
            (uses + "c = smartsheet.Smartsheet(t)", (0, [2])),
            (uses + "c = Smartsheet(\n    t,\n)", (0, [2])),
            (uses + "o = {'max_retry_time': b}\n"
             "c = ss.Smartsheet(t, **o)", (0, [3])),
            (uses + "c = build_smartsheet_client(t)", (1, [])),
            (uses + "c = retry.build_smartsheet_client(t, b)", (1, [])),
            ("import pipeline_memory\nc = ss.Smartsheet(t)", (0, [])),
        ):
            with self.subTest(source=source):
                self.assertEqual(_clients_built(source), expected)


class _ClientBuilt(BaseException):
    """Stops a script at its client; not caught by ``except Exception``."""


class ScriptClientTests(unittest.TestCase):
    """Run each script up to its client and check what it was built with."""

    def _client_kwargs(
        self, path: str, start: Callable[[Any], Any],
    ) -> dict[str, Any]:
        spec = importlib.util.spec_from_file_location(
            f"_backoff_{Path(path).stem}", _REPO_ROOT / path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        # The scripts set TEST_MODE and others on import: restore them.
        with mock.patch.dict(
            os.environ, {"SMARTSHEET_API_TOKEN": "fake-token"},
        ), mock.patch.object(
            smartsheet, "Smartsheet", side_effect=_ClientBuilt,
        ) as built:
            # Inside the check, so a script that builds its client on
            # import is caught here too.
            with self.assertRaises(_ClientBuilt):
                spec.loader.exec_module(module)
                start(module)
        built.assert_called_once()
        return built.call_args.kwargs

    def _assert_backoff(self, kwargs: dict[str, Any]) -> None:
        self.assertIsInstance(
            kwargs.get("max_retry_time"), RateLimitAwareBackoff)

    def test_backfill_attribution_snapshot(self) -> None:
        from billing_audit import client as ba_client

        with mock.patch.object(ba_client, "get_client"), \
                mock.patch.object(ba_client, "get_flag", return_value=True), \
                mock.patch("dotenv.load_dotenv"):
            self._assert_backoff(self._client_kwargs(
                "scripts/backfill_attribution_snapshot.py",
                lambda module: module.main(["--week=112624"])))

    def test_diagnose_pricing_issues(self) -> None:
        self._assert_backoff(self._client_kwargs(
            "diagnose_pricing_issues.py",
            lambda module: module.analyze_pricing_issues()))

    def test_analyze_excel_totals(self) -> None:
        self._assert_backoff(self._client_kwargs(
            "analyze_excel_totals.py",
            lambda module: module.analyze_total_calculation()))


if __name__ == "__main__":
    unittest.main()
