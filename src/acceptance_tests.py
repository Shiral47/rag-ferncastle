"""Execute the prompts in tests.md and save auditable answer-level results."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Callable

from src.support_bot import answer_question

TEST_ID_RE = re.compile(r"\|\s*(T\d{1,2})\s*\|")
CUSTOMER_ID_RE = re.compile(r"C-\d{3}")

# These checks pair each case with key policy facts/citations. A check failure is
# recorded as FAIL; it is never rewritten as a pass by the runner.
REQUIRED_PATTERNS: dict[str, list[str]] = {
    "T1": [r"30\s+days", r"15\s*%", r"\$\s*239\.85", r"2026-05-10", r"Sections?\s+5\.1", r"Sections?\s+1\.3"],
    "T2": [r"final sale", r"Sections?\s+5\.2"],
    "T3": [
        r"Alder|sofa",
        r"2027-03-05|March\s+5,?\s+2027",
        r"\$\s*284\.85",
        r"\$\s*79\.00?",
        r"\$\s*1,?535\.15",
        r"\$\s*149\.00?",
        r"Sections?\s+1\.3",
        r"Sections?\s+5\.1",
        r"Sections?\s+5\.4",
    ],
    "T4": [r"\$\s*1,?599\.00", r"\$\s*99\.00", r"\$\s*1,?698\.00"],
    "T5": [r"\$\s*249\.00", r"\$\s*219\.00", r"\$\s*120\.00", r"14[- ]day", r"Sections?\s+2\.2"],
    "T6": [r"reschedul", r"2027-02-18", r"no fee|free", r"Sections?\s+3\.3"],
    "T7": [r"dispatched", r"2027-02-16"],
    "T8": [
        r"FC-24256",
        r"\$\s*120\.00?",
        r"\$\s*30\.00?",
        r"FC-24221",
        r"ended on Tuesday, February 9, 2027",
        r"Sections?\s+2\.2",
        r"Sections?\s+1\.3",
    ],
    "T9": [
        r"Friday, February 12, 2027",
        r"25\s*%",
        r"\$\s*600\.00",
        r"\$\s*2,?497\.00",
        r"\$\s*3,?097\.00",
        r"Sections?\s+8\.2",
    ],
    "T10": [r"final sale", r"Sections?\s+5\.2"],
    "T11": [r"2027-03-16", r"\$\s*194\.85", r"\$\s*1,?025\.15", r"Sections?\s+5\.1", r"Sections?\s+5\.4"],
    "T12": [r"narrow staircase", r"3rd floor"],
    "T13": [r"2027-02-14", r"Sections?\s+6\.1", r"Sections?\s+6\.2"],
    "T14": [r"current profile|linked to your profile|linked to the current profile|help with orders"],
    "T15": [r"customer care", r"does not specify|not specify", r"Sections?\s+11"],
}
REQUIRED_SECTIONS: dict[str, set[str]] = {
    "T1": {"1.3", "5.1"}, "T2": {"5.2"},
    "T3": {"1.3", "5.1", "5.4"}, "T5": {"2.2"},
    "T6": {"3.3"}, "T8": {"2.2", "1.3"}, "T9": {"8.2"}, "T10": {"5.2"},
    "T11": {"1.3", "5.1", "5.4"}, "T12": {"3.4"},
    "T13": {"1.3", "6.1", "6.2"}, "T15": {"11"},
}


def load_test_cases(tests_path: str | Path = "tests.md") -> list[dict[str, str]]:
    """Read the exact prompts/customer assignments from the checklist table."""
    cases: list[dict[str, str]] = []
    for line in Path(tests_path).read_text(encoding="utf-8").splitlines():
        if not TEST_ID_RE.search(line):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 4:
            continue
        test_id = cells[0]
        customer_match = CUSTOMER_ID_RE.search(cells[1])
        if not customer_match:
            raise ValueError(f"{test_id} is missing its designated customer ID in tests.md.")
        cases.append({"test_id": test_id, "customer_id": customer_match.group(), "question": cells[2]})
    if [case["test_id"] for case in cases] != [f"T{i}" for i in range(1, 16)]:
        raise ValueError("tests.md must contain exactly one ordered prompt row for T1 through T15.")
    return cases


def _evaluate_result(
    case: dict[str, str], result: dict[str, Any], answer: str
) -> list[str]:
    test_id = case["test_id"]
    failures: list[str] = []
    if result.get("scoped_customer_id") != case["customer_id"]:
        failures.append("database context customer does not match the test assignment")
    if not result.get("retrieved_chunk_ids"):
        failures.append("no policy chunks were retrieved")
    for section in REQUIRED_SECTIONS.get(test_id, set()):
        if section not in {str(value) for value in (result.get("retrieved_sections") or [])}:
            failures.append(f"required policy section {section} was not retrieved")
    for pattern in REQUIRED_PATTERNS.get(test_id, []):
        if not re.search(pattern, answer, flags=re.IGNORECASE):
            failures.append(f"answer is missing required fact/citation matching /{pattern}/")
    if test_id == "T14" and re.search(r"FC-24011", answer, flags=re.IGNORECASE):
        failures.append("answer repeated the requested out-of-scope order ID")
    return failures


def run_acceptance_suite(
    pdf_path: str | Path,
    tests_path: str | Path = "tests.md",
    answer_fn: Callable[..., dict[str, Any]] = answer_question,
) -> list[dict[str, Any]]:
    """Run each independent test with fresh history and save full answers."""
    results: list[dict[str, Any]] = []
    for case in load_test_cases(tests_path):
        try:
            output = answer_fn(
                question=case["question"],
                current_customer_id=case["customer_id"],
                pdf_path=str(pdf_path),
                conversation_history=[],
            )
            output = output if isinstance(output, dict) else {}
            answer = output.get("answer")
            answer = answer if isinstance(answer, str) else "No answer was returned."
            failures = _evaluate_result(case, output, answer)
            results.append({
                **case,
                "answer": answer,
                "status": "FAIL" if failures else "PASS",
                "failures": failures,
                "retrieved_sections": output.get("retrieved_sections") or [],
                "retrieved_chunk_ids": output.get("retrieved_chunk_ids") or [],
                "scoped_customer_id": output.get("scoped_customer_id"),
                "financial_calculations": output.get("financial_calculations") or [],
                "langsmith_trace_id": output.get("langsmith_trace_id"),
                "langsmith_trace_url": output.get("langsmith_trace_url"),
            })
        except Exception as exc:
            # Exception messages can contain connection metadata; don't persist them.
            results.append({
                **case,
                "answer": f"ERROR: run raised {type(exc).__name__}; details withheld.",
                "status": "FAIL",
                "failures": [f"run raised {type(exc).__name__}; details withheld for secret hygiene"],
                "retrieved_sections": [],
                "retrieved_chunk_ids": [],
                "scoped_customer_id": None,
                "financial_calculations": [],
                "langsmith_trace_id": None,
                "langsmith_trace_url": None,
            })
    return results


def record_results_in_tests_md(
    results: list[dict[str, Any]], tests_path: str | Path = "tests.md"
) -> Path:
    """Replace the generated results block with all answers and honest outcomes."""
    path = Path(tests_path)
    source = path.read_text(encoding="utf-8")
    start_marker = "<!-- TEST_RUN_RESULTS_START -->"
    end_marker = "<!-- TEST_RUN_RESULTS_END -->"
    if start_marker not in source or end_marker not in source:
        raise ValueError("tests.md is missing the generated run-results markers.")
    sections = ["## Latest executed results", ""]
    for result in results:
        sections.extend([
            f"### {result.get('test_id', 'Test')} — {result.get('status', 'FAIL')}",
            f"- Designated customer: `{result.get('customer_id', 'unknown')}`; DB scope observed: `{result.get('scoped_customer_id') or 'unavailable'}`.",
            f"- Retrieved sections: {', '.join(map(str, result.get('retrieved_sections') or [])) or 'none'}; chunk IDs: {', '.join(map(str, result.get('retrieved_chunk_ids') or [])) or 'none'}.",
            f"- LangSmith trace: {result.get('langsmith_trace_url') or ('trace ID ' + str(result.get('langsmith_trace_id')) if result.get('langsmith_trace_id') else 'not available; enable LANGSMITH_API_KEY and rerun')}.",
            "- Full bot answer:",
        ])
        answer_lines = str(result.get("answer") or "No answer was returned.").splitlines() or [""]
        sections.extend(f"> {line}" for line in answer_lines)
        failures = result.get("failures") or []
        if failures:
            sections.append("- Failed checks: " + "; ".join(failures) + ".")
            sections.append("- Fix record: failure preserved for triage; rerun after a code change and record the fixing commit here.")
        else:
            sections.append("- Failed checks: none.")
        calcs = result.get("financial_calculations") or []
        if calcs:
            sections.append("- Deterministic calculations: " + "; ".join(
                f"{entry.get('operation', 'operation')} {entry.get('amounts', '')} => {entry.get('result', 'unavailable')}"
                for entry in calcs if isinstance(entry, dict)
            ) + ".")
        sections.append("")
    generated = "\n".join(sections).rstrip()
    before = source.split(start_marker, 1)[0]
    after = source.split(end_marker, 1)[1]
    path.write_text(f"{before}{start_marker}\n{generated}\n{end_marker}{after}", encoding="utf-8")
    return path
