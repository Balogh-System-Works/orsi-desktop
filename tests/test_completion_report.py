"""The completion report states facts. It can never withhold or replace an answer.

Replaces tests/test_verification_gate.py and tests/test_balanced_completion.py.
docs/completion-architecture.md maps each earlier expectation to its successor.
"""
from app.capabilities.contracts import CapabilityErrorCode as Code
from app.orchestration.completion_report import CompletionLog, requested_checks
from tests.support.receipts import assessment, browser, command, edit, page, receipt, review, shell

GOOD = dict(passed=True, inspection_complete=True)


def asked(request):
    return {(check.kind, check.name) for check in requested_checks(request)}


def clean(report):
    return not (report.failures or report.notes or report.reminders)


def test_only_the_users_own_instructions_request_a_check():
    test, build, ui, pdf, book = ("test", ""), ("build", ""), ("ui", ""), ("document", ".pdf"), ("document", ".xlsx")
    for request, expected in {
        "Run pytest.": {test},
        "Create a PDF and run tests.": {test},
        "Create a web app and a PDF manual. Run tests and run the build.": {test, build},
        "Create a PDF. Verify it.": {pdf},
        "Create a PDF. All checks must pass.": {pdf},
        "Create a PDF. Verification is mandatory.": {pdf},
        "Make sure all tests pass before you finish.": {test},
        "The PDF must be verified.": {pdf},
        "Do not finish until every page of the PDF has been reviewed.": {pdf},
        "Create report.pdf. Verify report.pdf and check the UI.": {("document", "report.pdf"), ui},
        "Fix it. Do not skip tests. Run the tests.": {test},
        "Don't run tests yet but verify the workbook.": {book},
        'Create a PDF. Run the tests. Example: "Skip tests."': {test},
        # None of these is an instruction to check something.
        "Create a web app, a PDF and an Excel workbook.": set(),
        "Build a landing page and write tests for the parser.": set(),
        "Why did you fail to verify the workbook?": set(),
        "How do I run unit tests?": set(),
        "Create an app that lets users review PDFs.": set(),
        "Users must be verified by email.": set(),
        "Create a page.\n> Run the tests.\n```\nrun the build\n```": set(),
        "Verify the PDF. Skip verification.": set(),
        "Run the build without running tests.": {build},
    }.items():
        assert asked(request) == expected, request


def test_reading_tasks_are_not_verification_unless_the_run_changed_something():
    for request in ("Review the PDF and summarize it.", "Check the website for opening hours.", "Review my code."):
        assert clean(review(request)), request
        assert review(request, edit()).reminders, request
    assert review("Check forecast.xlsx.").reminders and review("Check the page in the browser.").reminders


def test_unrequested_checks_never_cost_a_request():
    """Former gate: a source edit alone demanded a test run, and a file type demanded an inspection."""
    for request in ("Fix the issue.", "Create a PDF, a workbook and a web app."):
        for calls in ((), (edit(),), (edit("C:/app/widget.tsx"), shell("book.save('forecast.xlsx')"))):
            assert clean(review(request, *calls))


def test_requested_check_is_enforced_until_it_has_a_current_result():
    request = "Fix the issue. Run the tests."
    assert review(request, edit()).reminders
    assert review(request, command(), edit()).reminders  # A confirmed later source change
    assert review(request, edit(), command(kind="build")).reminders  # Not the requested check
    assert clean(review(request, edit(), command()))
    assert clean(review(request, edit(), command(), edit("C:/app/README.md", "log"), shell("git commit -m done")))


def test_which_operations_make_an_earlier_check_outdated():
    build, ui = command(kind="build", key="build"), browser(**GOOD)
    for path, outdated in {"C:/app/README.md": False, "C:/app/docs/TEST_REPORT.md": False,
                           "C:/app/verification_report.txt": False, "C:/app/manual.pdf": False,
                           "C:/other/app.py": False, "C:/application/x.py": False,
                           "C:/app/styles.css": True, "C:/app/app.js": True, "C:/app/data.txt": True}.items():
        report = review("Run the tests.", command(), build, ui, edit(path))
        assert bool(report.reminders) is outdated and len(report.notes) == (3 if outdated else 0), path
    # A command is an unknown. It is neither proof of a change nor a reason to pay again.
    for text in ("git status --short", "Get-ChildItem", "python benchmark.py", "git commit -am done", "del styles.css"):
        assert clean(review("Run the tests.", command(), build, ui, shell(text))), text


def test_document_freshness_comes_from_the_file():
    calls = page(1, document_stamp="s"), assessment(1), page(2, document_stamp="s"), assessment(2), shell("rebuild")
    same = review("Verify forecast.xlsx", *calls, current=lambda output: True)
    assert clean(same) and same.unchanged == {"page1", "page2"}
    replaced = review("Verify forecast.xlsx", *calls, current=lambda output: False)
    assert replaced.reminders and "changed after its last check" in replaced.notes[0] and not replaced.unchanged


def test_page_coverage_is_reported_and_enforced_only_when_exhaustive():
    first = page(1), assessment(1)
    partial = review("Verify forecast.xlsx", *first)
    assert partial.notes == ["forecast.xlsx: 1 of 2 pages were visually reviewed."] and not partial.reminders
    every = review("Review every page of forecast.xlsx", *first)
    assert "remaining pages" in every.reminders[0] and every.notes == partial.notes
    assert clean(review("Review every page of forecast.xlsx", *first, page(2), assessment(2)))
    # Another revision, a foreign image, undelivered pixels and conflicting totals prove no coverage.
    foreign = assessment(1)
    foreign.result.output["image_id"] = "other-thread"
    odd = page(1)
    odd.result.output["page_count"] = 3
    for calls, delivered in (((*first, page(2, "b"), assessment(2)), None),
                             ((page(1), foreign, page(2), assessment(2)), None),
                             ((odd, assessment(1), page(2), assessment(2)), None),
                             ((*first, page(2), assessment(2)), {})):
        extra = {} if delivered is None else {"deliveries": delivered}
        report = review("Review every page of forecast.xlsx", *calls, **extra)
        assert report.reminders and report.notes


def test_unreviewed_capture_is_not_presented_as_a_visual_review():
    report = review("Verify forecast.xlsx", page(1))
    assert "no visual review was recorded" in report.notes[0] and "project.assess" in report.reminders[0]
    blind = review("Verify forecast.xlsx", page(1), vision=False)
    assert blind.notes == report.notes and not blind.reminders


def test_other_targets_cannot_cover_a_requested_file():
    done = page(1), assessment(1), page(2), assessment(2)
    for request in ("Verify other.xlsx", "Verify forecast.xlsx and other.xlsx"):
        report = review(request, *done)
        assert len(report.reminders) == 1 and report.reminders[0].startswith("other.xlsx"), request


def test_failures_lead_and_every_cause_is_distinguished():
    inspect = {"kind": "document", "project_path": "C:/app/book.xlsx"}
    failed = lambda code=None, **output: receipt("check", "project.inspect", inspect, output or None, error=code)
    for call, words, corrected in (
        (failed(Code.INVALID_ARGUMENTS), "could not start with the given arguments", True),
        (failed(Code.PERMISSION_DENIED), "was not permitted", False),
        (failed(Code.TIMED_OUT), "timed out", False),
        (failed(Code.CANCELLED), "was cancelled", False),
        (failed(passed=False, failure_kind="office_renderer_unavailable"), "renderer was unavailable", False),
        (failed(passed=False, failure_kind="browser_launch_failed"), "could not start", False),
    ):
        report = review("Verify book.xlsx", call)
        assert not report.failures and words in report.notes[0] and bool(report.reminders) is corrected, words
        # The same gap in a check nobody asked for is stated once and costs nothing.
        assert not review("Create a workbook.", call).reminders
    # A call rejected before it started says nothing about work nobody asked to check.
    assert clean(review("Create a workbook.", failed(Code.INVALID_ARGUMENTS)))
    broken = review("Create a workbook.", failed(passed=False, failure_kind="office_open_failed"))
    assert "could not be opened" in broken.failures[0] and not broken.reminders
    missing = review("Verify book.xlsx", tools=set())
    assert missing.notes == ["book.xlsx: no check result was recorded."] and not missing.reminders


def test_genuine_failures_survive_unrelated_work():
    for calls in ((command(code=1),), (command(code=1), shell()), (command(code=1), edit("C:/app/README.md"))):
        report = review("Fix the code.", edit(), *calls)
        assert report.failures == ["Tests: the last recorded check failed with exit code 1."] and not report.reminders
    later = review("Fix the code.", command(code=1), edit())
    assert "changed afterwards and not checked again" in later.failures[0]
    assert clean(review("Fix the code.", command(code=1), edit(), command(key="again")))
    first = page(1), assessment(1, "defect")
    report = review("Create a workbook.", *first, page(2), assessment(2))
    assert report.failures == ["forecast.xlsx: the visual review recorded a defect on page 1."]


def test_only_a_read_only_question_about_a_page_leaves_a_failed_assertion_to_the_answer():
    failed = browser(passed=False, inspection_complete=True)
    assert clean(review("Does the heading say Welcome?", failed))
    for report in (review("Does the heading say Welcome?", edit(), failed), review("Check the UI.", failed)):
        assert report.failures == ["UI: the last recorded check failed."]
    assert review("Why is this broken?", command(code=1)).failures  # Tests and builds are never omitted


def test_the_latest_attempt_decides_and_an_old_pass_is_not_reused():
    lost = browser("bad", passed=False, inspection_complete=False, failure_kind="preview_http_error", http_status=404)
    report = review("Check the website in the browser.", browser(**GOOD), lost)
    assert "HTTP 404" in report.notes[0] and "HTTP 404" in report.reminders[0]
    assert clean(review("Check the website in the browser.", lost, browser(**GOOD)))
    timeout = receipt("later", "project.verify", {"kind": "test", "project_path": "C:/app"}, error=Code.TIMED_OUT)
    report = review("Run pytest.", command(), timeout)
    assert "timed out" in report.notes[0] and not report.reminders  # Another long run is the user's decision


def test_tests_run_in_the_shell_need_no_repeat_but_are_not_certified():
    report = review("Run the tests.", edit(), shell("python -m unittest discover tests"))
    assert not report.reminders and report.notes == ["Tests: no check result was recorded."]


def test_presentation_keeps_the_whole_answer_and_no_private_text():
    report = review("Create a workbook.", command(code=1), page(1), assessment(1), shell())
    shown = report.present("Use the demo account.")
    assert shown.startswith("**Failed checks**\n- Tests") and "Use the demo account.\n\n**Verification notes**" in shown
    assert "private" not in shown and "C:/" not in shown and "project." not in shown
    assert len(report.present("x" * 1_000_000)) == 1_000_000


def test_one_reminder_per_run_survives_checkpoints_and_new_receipts():
    report, log = review("Run the tests.", edit()), CompletionLog()
    assert log.decide(report, 1) is True
    log = CompletionLog(log.snapshot())
    assert [log.decide(report, count) for count in range(2, 12)] == [False] * 10
    assert len(log.decisions) == 7 and log.decisions[-1].decision == "qualified"
    # A checkpoint of the former correction loop already spent its request.
    assert CompletionLog({"decisions": (), "retries": 1}).decide(report, 1) is False
    assert CompletionLog({"decisions": (), "retries": 0}).decide(report, 1) is True
