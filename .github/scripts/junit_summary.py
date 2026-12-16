"""
Turn pytest JUnit XML results into a readable GitHub Actions report.

Used by .github/workflows/tests.yml. For every results file it:

* writes a Markdown table of passed / failed / skipped counts to the job
  summary page (the file named by $GITHUB_STEP_SUMMARY), followed by each
  failing test with the first lines of its error, and
* prints an ``::error`` workflow command per failure, which GitHub shows
  as an annotation on the failing line in the "Files changed" view.

Run pytest with ``-o junit_family=xunit1`` so the XML includes file and line.
Only the standard library is used. Usage:

    python .github/scripts/junit_summary.py test-results/*.xml
"""

from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_DETAIL_LINES = 25


def _escape_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    return _escape_data(text).replace(":", "%3A").replace(",", "%2C")


def summarise(path: Path) -> tuple[list[str], list[str], bool]:
    """Return (markdown lines, annotation commands, all_passed) for one JUnit file."""
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))

    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    failures: list[tuple[str, str, str | None, str | None]] = []
    seconds = 0.0
    for suite in suites:
        seconds += float(suite.get("time", 0) or 0)
        for case in suite.iter("testcase"):
            name = f"{case.get('classname', '')}::{case.get('name', '')}".strip(":")
            problem = case.find("failure")
            if problem is None:
                problem = case.find("error")
            if problem is not None:
                counts["failed" if problem.tag == "failure" else "errors"] += 1
                detail = (problem.get("message") or "") + "\n" + (problem.text or "")
                failures.append((name, detail.strip(), case.get("file"), case.get("line")))
            elif case.find("skipped") is not None:
                counts["skipped"] += 1
            else:
                counts["passed"] += 1

    ok = counts["failed"] == 0 and counts["errors"] == 0
    md = [
        f"### {'✅' if ok else '❌'} {path.stem}",
        "",
        "| Passed | Failed | Errors | Skipped | Time |",
        "|---:|---:|---:|---:|---:|",
        f"| {counts['passed']} | {counts['failed']} | {counts['errors']} | {counts['skipped']} | {seconds:.1f}s |",
        "",
    ]
    annotations = []
    for name, detail, file, line in failures:
        lines = detail.splitlines()
        shown = "\n".join(lines[:MAX_DETAIL_LINES]) + ("\n…" if len(lines) > MAX_DETAIL_LINES else "")
        md += [f"<details><summary><code>{name}</code></summary>", "", "```text", shown, "```", "</details>", ""]
        location = ""
        if file:
            location = f"file={_escape_property(file)}"
            if line and line.isdigit():
                location += f",line={int(line) + 1}"  # JUnit lines are 0-based
            location += ","
        first = lines[0] if lines else "Test failed"
        annotations.append(f"::error {location}title={_escape_property(name)}::{_escape_data(first)}")
    return md, annotations, ok


def main(paths: list[str]) -> int:
    files = [Path(p) for p in paths if Path(p).exists()]
    if not files:
        print("::warning title=No test results::No JUnit XML files were found; did pytest run?")
        return 0

    report = ["## Test results", ""]
    for path in files:
        md, annotations, _ = summarise(path)
        report += md
        for command in annotations:
            print(command)

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as out:
            out.write("\n".join(report) + "\n")
    else:
        print("\n".join(report))
    return 0  # pytest's own exit code decides whether the job fails


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
