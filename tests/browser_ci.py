"""真实浏览器 CI 入口，沿用 _browser 模块、Browser 类或基类和 Playwright 导入标识。"""

import re
from pathlib import Path

import pytest


_BROWSER_TEST = re.compile(
    r"^class (?:\w*Browser\w*\(|\w+\([^)\n]*\b\w*Browser\w*\b)"
    r"|^[ \t]*(?:from|import) playwright\b",
    re.MULTILINE,
)


class BrowserGate:
    def __init__(self, modules: list[Path]):
        self.missing = set(modules)
        self.skipped: set[str] = set()

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.missing.difference_update(item.path for item in session.items)

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.skipped:
            self.skipped.add(report.nodeid)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.skipped:
            self.skipped.add(report.nodeid)


def main() -> int:
    directory = Path(__file__).resolve().parent
    modules = [
        path
        for path in sorted(directory.glob("test_*.py"))
        if path.stem.endswith("_browser") or _BROWSER_TEST.search(path.read_text(encoding="utf-8"))
    ]
    if not modules:
        print("No browser regression tests collected")
        return 1
    gate = BrowserGate(modules)
    result = pytest.main(["-v", "-rs", *map(str, modules)], plugins=[gate])
    for path in sorted(gate.missing):
        print(f"No browser regression tests collected: {path.name}")
    for test in sorted(gate.skipped):
        print(f"Browser test skipped: {test}")
    return int(result or bool(gate.missing or gate.skipped))


if __name__ == "__main__":
    raise SystemExit(main())
