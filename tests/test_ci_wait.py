from dstack.github import wait_for_ci


class Clock:
    """Time that only moves when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def run(statuses: list[str], *, expect_checks: bool, timeout: float = 600):
    clock = Clock()
    remaining = iter(statuses)
    last = statuses[-1]
    return wait_for_ci(
        lambda: next(remaining, last),  # type: ignore[arg-type, return-value]
        expect_checks=expect_checks,
        timeout_seconds=timeout,
        appear_seconds=90,
        poll_seconds=15,
        sleep=clock.sleep,
        clock=clock,
    )


def test_repo_without_workflows_has_no_ci():
    assert run(["none"], expect_checks=False) == "none"


def test_waits_for_pending_checks_to_pass():
    assert run(["pending", "pending", "green"], expect_checks=True) == "green"


def test_reports_failed_checks():
    assert run(["pending", "red"], expect_checks=True) == "red"


def test_a_first_green_is_not_trusted_until_it_holds():
    assert run(["green", "pending", "red"], expect_checks=True) == "red"


def test_waits_for_checks_that_are_slow_to_appear():
    assert run(["none", "none", "pending", "green"], expect_checks=True) == "green"


def test_gives_up_on_checks_that_never_appear():
    assert run(["none"], expect_checks=True) == "none"


def test_times_out_on_checks_that_never_finish():
    assert run(["pending"], expect_checks=True, timeout=60) == "timeout"
