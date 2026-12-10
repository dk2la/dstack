from dstack.github import Issue
from dstack.watcher import blockers, eligible_issues


def ready(number: int, *, author: str = "dk2la", body: str = "", created: str = "") -> Issue:
    return Issue(
        number=number,
        title=f"Issue {number}",
        body=body,
        author=author,
        labels=("ready-for-agent",),
        created_at=created or f"2026-01-{number:02d}T00:00:00Z",
    )


def numbers(issues: list[Issue]) -> list[int]:
    return [issue.number for issue in issues]


def nothing_resolved(_: int) -> bool:
    return False


def test_picks_the_oldest_issue_first():
    issues = [
        ready(3, created="2026-03-01T00:00:00Z"),
        ready(7, created="2026-01-01T00:00:00Z"),
        ready(5, created="2026-02-01T00:00:00Z"),
    ]

    picked = eligible_issues(issues, ["dk2la"], nothing_resolved, limit=3)

    assert numbers(picked) == [7, 5, 3]


def test_stops_at_the_limit():
    issues = [ready(1), ready(2), ready(3)]

    assert numbers(eligible_issues(issues, ["dk2la"], nothing_resolved, limit=1)) == [1]


def test_ignores_authors_outside_the_allowlist():
    issues = [ready(1, author="stranger"), ready(2, author="dk2la")]

    assert numbers(eligible_issues(issues, ["dk2la"], nothing_resolved, limit=5)) == [2]


def test_allowlist_ignores_letter_case():
    issues = [ready(1, author="DK2la")]

    assert numbers(eligible_issues(issues, ["dk2la"], nothing_resolved, limit=5)) == [1]


def test_ignores_issues_without_the_ready_label():
    unlabelled = Issue(number=1, title="x", author="dk2la", labels=("bug",))

    assert eligible_issues([unlabelled], ["dk2la"], nothing_resolved, limit=5) == []


def test_skips_an_issue_whose_blocker_is_unresolved():
    issues = [ready(1, body="Do the thing.\n\nBlocked by #9"), ready(2)]

    assert numbers(eligible_issues(issues, ["dk2la"], nothing_resolved, limit=5)) == [2]


def test_takes_an_issue_once_its_blocker_is_resolved():
    issues = [ready(1, body="Blocked by #9")]

    picked = eligible_issues(issues, ["dk2la"], lambda n: n == 9, limit=5)

    assert numbers(picked) == [1]


def test_every_blocker_must_be_resolved():
    issues = [ready(1, body="Blocked by #8\nblocked by #9")]

    assert eligible_issues(issues, ["dk2la"], lambda n: n == 8, limit=5) == []


def test_a_skipped_issue_does_not_use_up_the_limit():
    issues = [ready(1, body="Blocked by #9"), ready(2)]

    assert numbers(eligible_issues(issues, ["dk2la"], nothing_resolved, limit=1)) == [2]


def test_blockers_tolerates_a_colon_or_the_word_issue():
    assert blockers("Blocked by: #5") == [5]
    assert blockers("blocked by issue #6") == [6]
    assert blockers("**Blocked by** #7") == [7]


def test_blockers_reads_lists_and_ignores_other_references():
    body = "See #4 for context.\nBlocked by #12, #13 and #14.\nBLOCKED BY #20"

    assert blockers(body) == [12, 13, 14, 20]
