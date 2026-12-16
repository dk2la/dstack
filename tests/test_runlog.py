"""The log parser, as a table: a recorded event stream in, a diagram out."""

import json
from pathlib import Path
from typing import Any

import pytest

from dstack.runlog import LogReader, parse_log

RECORDED = Path(__file__).parent / "fixtures" / "logs"

# What the implement session of the recordings did: two skills, then two sub-agents
# started from the second skill. Its shell commands and file reads are not nodes:
# they are the commands of the node that was at work when they ran.
IMPLEMENT_NODES = [
    ("implement", "session", "implement", "done"),
    ("implement-1", "skill", "mattpocock-skills:tdd", "done"),
    ("implement-2", "skill", "mattpocock-skills:code-review", "done"),
    ("implement-3", "agent", "Standards review of diff", "done"),
    ("implement-4", "agent", "Spec review of diff", "done"),
]
IMPLEMENT_ARROWS = [
    ("implement", "implement-1"),
    ("implement-1", "implement-2"),
    ("implement-2", "implement-3"),
    ("implement-2", "implement-4"),
]
REVIEW_NODES = [
    ("review", "session", "review", "done"),
    ("review-1", "agent", "Standards review of diff", "done"),
]
REVIEW_ARROWS = [("review", "review-1")]

# The spec run recorded on the e2e repo: tickets #7, #8, #9 built side by side, each
# merged in turn, then #10, then the code review's two reviewers and the fixer.
TDD = "mattpocock-skills:tdd"
SPEC_RUN_NODES = [
    ("implement", "session", "implement", "done"),
    ("implement-1", "agent", "Ticket #7: Add word_count", "done"),
    ("implement-2", "agent", "Ticket #8: Add initials", "done"),
    ("implement-3", "agent", "Ticket #9: Add reverse_words", "done"),
    ("implement-4", "skill", TDD, "done"),
    ("implement-5", "skill", TDD, "done"),
    ("implement-6", "skill", TDD, "done"),
    ("implement-7", "agent", "Merge #9: reverse_words into integration", "done"),
    ("implement-8", "agent", "Merge #8: initials into integration", "done"),
    ("implement-9", "agent", "Merge #7: word_count into integration", "done"),
    ("implement-10", "agent", "Ticket #10: Add summarize", "done"),
    ("implement-11", "skill", TDD, "done"),
    ("implement-12", "agent", "Merge #10: summarize into integration", "done"),
    ("implement-13", "skill", "mattpocock-skills:code-review", "done"),
    ("implement-14", "agent", "Review: standards axis", "done"),
    ("implement-15", "agent", "Review: spec axis", "done"),
    ("implement-16", "agent", "Fix: code review findings", "done"),
]
SPEC_RUN_ARROWS = [
    ("implement", "implement-1"),
    ("implement", "implement-2"),
    ("implement", "implement-3"),
    ("implement-3", "implement-4"),
    ("implement-1", "implement-5"),
    ("implement-2", "implement-6"),
    ("implement", "implement-7"),
    ("implement", "implement-8"),
    ("implement", "implement-9"),
    ("implement", "implement-10"),
    ("implement-10", "implement-11"),
    ("implement", "implement-12"),
    ("implement", "implement-13"),
    ("implement-13", "implement-14"),
    ("implement-13", "implement-15"),
    ("implement-13", "implement-16"),
]
EARLY_RESULT_NODES = [
    ("implement", "session", "implement", "done"),
    ("implement-1", "agent", "Ticket #7: Add word_count", "done"),
    ("implement-2", "agent", "Ticket #8: Add initials", "done"),
    ("implement-3", "agent", "Ticket #9: Add reverse_words", "done"),
    ("implement-4", "skill", TDD, "done"),
    ("implement-5", "skill", TDD, "done"),
    ("implement-6", "skill", TDD, "done"),
    ("implement-7", "agent", "Merge #8: initials into integration", "done"),
    ("implement-8", "agent", "Merge #9: reverse_words into integration", "done"),
    ("implement-9", "agent", "Merge #7: word_count into integration", "done"),
    ("implement-10", "agent", "Ticket #10: Add summarize", "done"),
    ("implement-11", "skill", TDD, "done"),
    ("implement-12", "agent", "Merge #10: summarize into integration", "done"),
    ("implement-13", "skill", "mattpocock-skills:code-review", "done"),
    ("implement-14", "agent", "Review: standards axis", "done"),
    ("implement-15", "agent", "Review: spec axis", "done"),
    ("implement-16", "agent", "Fix: unify text type guards", "done"),
]
EARLY_RESULT_ARROWS = [
    ("implement", "implement-1"),
    ("implement", "implement-2"),
    ("implement", "implement-3"),
    ("implement-2", "implement-4"),
    ("implement-3", "implement-5"),
    ("implement-1", "implement-6"),
    *SPEC_RUN_ARROWS[6:],
]


def recorded(name: str) -> bytes:
    return (RECORDED / f"{name}.log").read_bytes()


def stages(diagram: dict[str, Any]) -> dict[str, str]:
    """The statuses of the agent's sessions' stages."""
    return {stage["name"]: stage["status"] for stage in diagram["stages"][:3]}


def nodes(diagram: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    return [(n["id"], n["kind"], n["label"], n["status"]) for n in diagram["nodes"]]


def edges(diagram: dict[str, Any]) -> list[tuple[str, str]]:
    return [(edge["from"], edge["to"]) for edge in diagram["edges"]]


def command(step: dict[str, Any]) -> str:
    """A tool call step as one line: the tool, and what it was pointed at."""
    return f"{step['tool']}: {step['target']}" if step["target"] else step["tool"]


def commands(diagram: dict[str, Any]) -> dict[str, list[str]]:
    """The tool calls of every node that made any, one line each."""
    ran = {n["id"]: [command(s) for s in n["steps"] if s["type"] == "tool"] for n in diagram["nodes"]}
    return {node: lines for node, lines in ran.items() if lines}


def root(stage: str, status: str) -> tuple[str, str, str, str]:
    return (stage, "session", stage, status)


CASES: list[tuple[str, bool, dict[str, str], list[Any], list[Any], str]] = [
    (
        "implement-only",
        False,
        {"implement": "done", "review": "skipped", "fix": "skipped"},
        [*IMPLEMENT_NODES, root("review", "skipped"), root("fix", "skipped")],
        IMPLEMENT_ARROWS,
        "done",
    ),
    (
        "implement-only",
        True,
        {"implement": "done", "review": "pending", "fix": "pending"},
        [*IMPLEMENT_NODES, root("review", "pending"), root("fix", "pending")],
        IMPLEMENT_ARROWS,
        "running",
    ),
    (
        # The one session reviewed its own change and left a blocking finding.
        "inside-blocking",
        False,
        {"implement": "done", "review": "skipped", "fix": "skipped"},
        [*IMPLEMENT_NODES, root("review", "skipped"), root("fix", "skipped")],
        IMPLEMENT_ARROWS,
        "failed",
    ),
    (
        # The one session reviewed its own change and left only a minor finding.
        "inside-minor",
        False,
        {"implement": "done", "review": "skipped", "fix": "skipped"},
        [*IMPLEMENT_NODES, root("review", "skipped"), root("fix", "skipped")],
        IMPLEMENT_ARROWS,
        "done",
    ),
    (
        "implement-review",
        False,
        {"implement": "done", "review": "done", "fix": "skipped"},
        [*IMPLEMENT_NODES, *REVIEW_NODES, root("fix", "skipped")],
        [*IMPLEMENT_ARROWS, *REVIEW_ARROWS],
        "done",
    ),
    (
        "implement-review-fix",
        False,
        {"implement": "done", "review": "done", "fix": "done"},
        [*IMPLEMENT_NODES, *REVIEW_NODES, root("fix", "done")],
        [*IMPLEMENT_ARROWS, *REVIEW_ARROWS],
        "done",
    ),
    (
        "needs-info",
        False,
        {"implement": "done", "review": "skipped", "fix": "skipped"},
        [root("implement", "done"), root("review", "skipped"), root("fix", "skipped")],
        [],
        "needs-info",
    ),
    (
        # A sub-agent that triggers a skill and starts a sub-agent of its own.
        "nested-agents",
        False,
        {"implement": "done", "review": "skipped", "fix": "skipped"},
        [
            root("implement", "done"),
            ("implement-1", "agent", "Plan the change", "done"),
            ("implement-2", "skill", "mattpocock-skills:research", "done"),
            ("implement-3", "agent", "Search the docs", "done"),
            ("implement-4", "skill", "mattpocock-skills:tdd", "done"),
            root("review", "skipped"),
            root("fix", "skipped"),
        ],
        [
            ("implement", "implement-1"),
            ("implement-1", "implement-2"),
            ("implement-2", "implement-3"),
            ("implement-3", "implement-4"),
        ],
        "done",
    ),
    (
        "failed-agent",
        False,
        {"implement": "done", "review": "skipped", "fix": "skipped"},
        [
            root("implement", "done"),
            ("implement-1", "agent", "Standards review of diff", "failed"),
            ("implement-2", "agent", "Spec review of diff", "done"),
            root("review", "skipped"),
            root("fix", "skipped"),
        ],
        [("implement", "implement-1"), ("implement", "implement-2")],
        "done",
    ),
    (
        "failed-session",
        False,
        {"implement": "failed", "review": "skipped", "fix": "skipped"},
        [
            root("implement", "failed"),
            *IMPLEMENT_NODES[1:],
            root("review", "skipped"),
            root("fix", "skipped"),
        ],
        IMPLEMENT_ARROWS,
        "failed",
    ),
    (
        # No result event, and the run is still going: the sub-agent is at work.
        "interrupted",
        True,
        {"implement": "running", "review": "pending", "fix": "pending"},
        [
            root("implement", "running"),
            ("implement-1", "skill", "mattpocock-skills:tdd", "done"),
            ("implement-2", "agent", "Explore the code", "running"),
            root("review", "pending"),
            root("fix", "pending"),
        ],
        [("implement", "implement-1"), ("implement-1", "implement-2")],
        "running",
    ),
    (
        # The same log once the run is over: what never finished was interrupted.
        "interrupted",
        False,
        {"implement": "failed", "review": "skipped", "fix": "skipped"},
        [
            root("implement", "failed"),
            ("implement-1", "skill", "mattpocock-skills:tdd", "done"),
            ("implement-2", "agent", "Explore the code", "failed"),
            root("review", "skipped"),
            root("fix", "skipped"),
        ],
        [("implement", "implement-1"), ("implement-1", "implement-2")],
        "failed",
    ),
    (
        # The review's result event is cut off mid-line.
        "truncated",
        False,
        {"implement": "done", "review": "failed", "fix": "skipped"},
        [
            *IMPLEMENT_NODES,
            root("review", "failed"),
            REVIEW_NODES[1],
            root("fix", "skipped"),
        ],
        [*IMPLEMENT_ARROWS, *REVIEW_ARROWS],
        "failed",
    ),
    (
        # Stderr text, JSON that is not an object, unknown event types, misshapen events.
        "noisy",
        False,
        {"implement": "done", "review": "done", "fix": "skipped"},
        [*IMPLEMENT_NODES, *REVIEW_NODES, root("fix", "skipped")],
        [*IMPLEMENT_ARROWS, *REVIEW_ARROWS],
        "done",
    ),
    (
        # A real spec run: one session, ticket subagents in the background, several
        # turns and so several result events, the last one the session's answer.
        "spec-run",
        False,
        {"implement": "done", "review": "skipped", "fix": "skipped"},
        [*SPEC_RUN_NODES, root("review", "skipped"), root("fix", "skipped")],
        SPEC_RUN_ARROWS,
        "done",
    ),
    (
        # The same kind of run whose only structured answer came at its first turn's end.
        "spec-run-early-result",
        False,
        {"implement": "done", "review": "skipped", "fix": "skipped"},
        [*EARLY_RESULT_NODES, root("review", "skipped"), root("fix", "skipped")],
        EARLY_RESULT_ARROWS,
        "failed",
    ),
    (
        # Four background sub-agents; the session's turns end while they are at work.
        "parallel-background",
        False,
        {"implement": "done", "review": "skipped", "fix": "skipped"},
        [
            root("implement", "done"),
            *[(f"implement-{n}", "agent", f"Sleeper #{n}", "done") for n in range(1, 5)],
            root("review", "skipped"),
            root("fix", "skipped"),
        ],
        [("implement", f"implement-{n}") for n in range(1, 5)],
        "done",
    ),
    (
        "empty",
        False,
        {"implement": "skipped", "review": "skipped", "fix": "skipped"},
        [root("implement", "skipped"), root("review", "skipped"), root("fix", "skipped")],
        [],
        "unknown",
    ),
    (
        "empty",
        True,
        {"implement": "pending", "review": "pending", "fix": "pending"},
        [root("implement", "pending"), root("review", "pending"), root("fix", "pending")],
        [],
        "running",
    ),
]


@pytest.mark.parametrize(
    "name, live, expected_stages, expected_nodes, expected_edges, outcome",
    CASES,
    ids=[f"{name}-{'live' if live else 'ended'}" for name, live, *_ in CASES],
)
def test_a_recorded_log_gives_its_diagram(
    name: str,
    live: bool,
    expected_stages: dict[str, str],
    expected_nodes: list[tuple[str, str, str, str]],
    expected_edges: list[tuple[str, str]],
    outcome: str,
):
    diagram = parse_log(recorded(name), live=live)

    assert stages(diagram) == expected_stages
    assert nodes(diagram) == expected_nodes
    assert edges(diagram) == expected_edges
    assert diagram["outcome"] == outcome


def test_every_node_says_which_stage_it_belongs_to():
    diagram = parse_log(recorded("implement-review"))

    assert {node["stage"] for node in diagram["nodes"] if node["id"].startswith("implement")} == {
        "implement"
    }
    assert [node["stage"] for node in diagram["nodes"] if node["kind"] == "session"] == [
        "implement",
        "review",
        "fix",
    ]


def test_a_session_stage_names_its_root_node_and_the_stages_after_the_sessions_have_none():
    diagram = parse_log(recorded("implement-review"))

    assert [stage["root"] for stage in diagram["stages"]] == [
        "implement", "review", "fix", None, None, None, None
    ]  # fmt: skip


def test_a_log_cut_anywhere_never_raises_and_only_ever_loses_the_tail():
    whole = recorded("implement-review-fix")
    full = nodes(parse_log(whole, live=True))

    for end in range(0, len(whole), 97):
        partial = [node[:3] for node in nodes(parse_log(whole[:end], live=True))]
        partial = [node for node in partial if node[1] != "session"]

        expected = [node[:3] for node in full if node[1] != "session"]
        assert partial == expected[: len(partial)]


def test_bytes_that_are_not_text_are_skipped():
    damaged = b"\xff\xfe\x00 binary rubbish\n" + recorded("implement-only") + b"\x80\x81"

    assert stages(parse_log(damaged)) == {
        "implement": "done",
        "review": "skipped",
        "fix": "skipped",
    }


def test_a_session_beyond_the_third_adds_nothing():
    extra = recorded("implement-review-fix") + recorded("needs-info")

    assert nodes(parse_log(extra)) == [*IMPLEMENT_NODES, *REVIEW_NODES, root("fix", "done")]


def test_a_start_event_that_lost_its_session_name_still_opens_one_stage():
    named = recorded("implement-only").split(b"\n", 2)[2]
    log = b'{"type": "system", "subtype": "init"}\n' + named

    assert nodes(parse_log(log)) == [
        *IMPLEMENT_NODES,
        root("review", "skipped"),
        root("fix", "skipped"),
    ]


def test_sessions_that_name_themselves_nowhere_are_told_apart_by_their_start_events():
    session = (
        b'{"type": "system", "subtype": "init"}\n'
        b'{"type": "result", "subtype": "success", "is_error": false}\n'
    )

    assert stages(parse_log(session * 2)) == {
        "implement": "done",
        "review": "done",
        "fix": "skipped",
    }


def events(*recorded_events: dict[str, object]) -> bytes:
    return b"\n".join(json.dumps(event).encode() for event in recorded_events)


def session_result(session: str, answer: dict[str, object]) -> dict[str, object]:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "structured_output": answer,
        "session_id": session,
    }


@pytest.mark.parametrize(
    "left_blocking, outcome", [(["a bug"], "failed"), ([], "done"), (["  "], "done")]
)
def test_a_fix_session_that_leaves_blocking_findings_failed_the_run(
    left_blocking: list[str], outcome: str
):
    diagram = parse_log(
        events(
            session_result("s-implement", {"status": "done", "summary": "", "questions": ""}),
            session_result("s-review", {"blocking": ["a bug"], "minor": []}),
            session_result(
                "s-fix", {"unresolved_blocking": left_blocking, "unresolved_minor": ["a nit"]}
            ),
        )
    )

    assert stages(diagram) == {"implement": "done", "review": "done", "fix": "done"}
    assert diagram["outcome"] == outcome


IMPLEMENTED = {"status": "done", "summary": "", "questions": "", "decisions": []}


@pytest.mark.parametrize(
    "left_critical, outcome", [(["a bug"], "failed"), ([], "done"), (["  "], "done")]
)
def test_critical_findings_left_after_the_fix_failed_the_run(
    left_critical: list[str], outcome: str
):
    diagram = parse_log(
        events(
            session_result("s-implement", IMPLEMENTED),
            session_result("s-review", {"critical": ["a bug"], "other": ["a nit"]}),
            session_result("s-fix", {"unresolved_critical": left_critical}),
        )
    )

    assert stages(diagram) == {"implement": "done", "review": "done", "fix": "done"}
    assert diagram["outcome"] == outcome


def test_a_pr_review_with_nothing_critical_skips_the_fix():
    diagram = parse_log(
        events(
            session_result("s-implement", IMPLEMENTED),
            session_result("s-review", {"critical": [], "other": ["a nit"]}),
        )
    )

    assert stages(diagram) == {"implement": "done", "review": "done", "fix": "skipped"}
    assert diagram["outcome"] == "done"


def test_critical_findings_that_never_reached_a_fix_failed_the_run():
    diagram = parse_log(
        events(
            session_result("s-implement", IMPLEMENTED),
            session_result("s-review", {"critical": ["a bug"], "other": []}),
        )
    )

    assert diagram["outcome"] == "failed"


def test_the_review_stage_is_titled_as_the_pr_review():
    diagram = parse_log(recorded("implement-review"))

    assert [stage["title"] for stage in diagram["stages"]][:3] == ["implement", "PR review", "fix"]


def test_findings_in_an_implement_answer_do_not_count_when_a_separate_review_followed():
    diagram = parse_log(
        events(
            session_result(
                "s-implement",
                {"status": "done", "summary": "", "questions": "", "unresolved_blocking": ["a bug"]},
            ),
            session_result("s-review", {"blocking": [], "minor": []}),
        )
    )

    assert diagram["outcome"] == "done"


def test_an_implement_session_that_reports_anything_but_done_failed_the_run():
    diagram = parse_log(events(session_result("s", {"status": "blocked", "summary": "stuck"})))

    assert diagram["outcome"] == "failed"


@pytest.mark.parametrize("live", [False, True])
def test_a_call_logged_after_its_sessions_result_ended_with_the_session(live: bool):
    late_call = call("t1", "Skill", {"skill": "tdd"})
    diagram = parse_log(
        events(session_result("s", {"status": "done", "summary": ""}), late_call), live=live
    )

    assert ("implement-1", "skill", "tdd", "done") in nodes(diagram)


def tickets(diagram: dict[str, Any]) -> dict[str, int]:
    """The ticket number of every node that worked on one ticket."""
    return {n["id"]: n["ticket"] for n in diagram["nodes"] if n["ticket"] is not None}


TICKET_CASES: list[tuple[str, dict[str, int]]] = [
    (
        "spec-run",
        {
            "implement-1": 7, "implement-2": 8, "implement-3": 9,  # the implementers
            "implement-7": 9, "implement-8": 8, "implement-9": 7,  # their mergers
            "implement-10": 10, "implement-12": 10,
        },
    ),
    (
        "spec-run-early-result",
        {
            "implement-1": 7, "implement-2": 8, "implement-3": 9,
            "implement-7": 8, "implement-8": 9, "implement-9": 7,
            "implement-10": 10, "implement-12": 10,
        },
    ),
    # Sub-agents of a single issue run, or not named after a ticket: none.
    ("implement-review-fix", {}),
    ("parallel-background", {}),
]


@pytest.mark.parametrize("name, expected", TICKET_CASES, ids=[name for name, _ in TICKET_CASES])
def test_a_ticket_sub_agent_says_which_ticket_it_worked_on(name: str, expected: dict[str, int]):
    assert tickets(parse_log(recorded(name))) == expected


def test_only_a_description_that_starts_with_the_ticket_names_one():
    log = events(
        call("t1", "Agent", {"description": "Ticket #12: x"}),
        call("t2", "Agent", {"description": "Merge #3: y"}),
        call("t3", "Agent", {"description": "Look at ticket #12"}),
        call("t4", "Agent", {"description": "Ticket #: x"}),
        call("t5", "Skill", {"skill": "Ticket #5: odd"}),
    )

    assert tickets(parse_log(log)) == {"implement-1": 12, "implement-2": 3}


def side_by_side(diagram: dict[str, Any]) -> list[list[str]]:
    """The sub-agents shown side by side, in groups of more than one."""
    groups: dict[str, list[str]] = {}
    for node in diagram["nodes"]:
        if node["group"] is not None:
            groups.setdefault(node["group"], []).append(node["id"])
    return [members for members in groups.values() if len(members) > 1]


def ids(stage: str, *numbers: int) -> list[str]:
    return [f"{stage}-{n}" for n in numbers]


SIDE_BY_SIDE_CASES: list[tuple[str, list[list[str]]]] = [
    # #7, #8 and #9 started together; each merge, #10 and the fixer ran with no
    # sibling at work; the two reviewers ran together.
    ("spec-run", [ids("implement", 1, 2, 3), ids("implement", 14, 15)]),
    ("spec-run-early-result", [ids("implement", 1, 2, 3), ids("implement", 14, 15)]),
    ("parallel-foreground", [ids("implement", *range(1, 13))]),
    ("parallel-background", [ids("implement", 1, 2, 3, 4)]),
    # Logs of single issue runs: the two reviewers of a code review ran together.
    ("implement-only", [ids("implement", 3, 4)]),
    ("real-run", [ids("implement", 3, 4), ids("review", 1, 2)]),
    # A sub-agent that starts one of its own is not beside it.
    ("nested-agents", []),
]


@pytest.mark.parametrize(
    "name, expected", SIDE_BY_SIDE_CASES, ids=[name for name, _ in SIDE_BY_SIDE_CASES]
)
def test_sub_agents_that_ran_at_the_same_time_are_side_by_side(
    name: str, expected: list[list[str]]
):
    assert side_by_side(parse_log(recorded(name))) == expected


def test_a_sub_agent_started_once_one_of_its_siblings_finished_is_not_beside_them():
    log = events(
        call("t1", "Agent", {"description": "A"}),
        call("t2", "Agent", {"description": "B"}),
        {"type": "user", "session_id": "s",
         "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
        call("t3", "Agent", {"description": "C"}),  # B is still at work
        call("t4", "Agent", {"description": "D"}),
    )

    assert side_by_side(parse_log(log)) == [ids("implement", 1, 2), ids("implement", 3, 4)]


def test_a_spec_answered_done_with_a_ticket_left_unmerged_failed():
    """The pipeline fails a spec whose session says done while a ticket did not land."""
    final = b'"number":10,"merged":true,"note":"summarize"'
    log = recorded("spec-run")
    assert final in log

    diagram = parse_log(log.replace(final, b'"number":10,"merged":false,"note":"summarize"'))

    assert diagram["outcome"] == "failed"


def test_only_sub_agents_are_ever_side_by_side():
    diagram = parse_log(recorded("spec-run"))

    assert {n["kind"] for n in diagram["nodes"] if n["group"] is not None} == {"agent"}


def first_lines(name: str, count: int) -> bytes:
    """A recorded log as it stood while being written: its first `count` events."""
    return b"".join(recorded(name).splitlines(keepends=True)[:count])


def test_a_background_sub_agent_is_at_work_until_its_task_notification():
    """A background sub-agent's call is answered at once ("Async agent launched"); it is
    done only when the notification of its task arrives."""
    # Tickets #7, #8, #9 have loaded their skill; none has handed back yet.
    diagram = parse_log(first_lines("spec-run", 400), live=True)

    assert stages(diagram)["implement"] == "running"
    assert nodes(diagram) == [
        root("implement", "running"),
        ("implement-1", "agent", "Ticket #7: Add word_count", "running"),
        ("implement-2", "agent", "Ticket #8: Add initials", "running"),
        ("implement-3", "agent", "Ticket #9: Add reverse_words", "running"),
        ("implement-4", "skill", TDD, "done"),
        ("implement-5", "skill", TDD, "done"),
        ("implement-6", "skill", TDD, "done"),
        root("review", "pending"),
        root("fix", "pending"),
    ]


def test_a_sub_agent_whose_task_did_not_complete_failed():
    log = events(
        call("t1", "Agent", {"description": "Ticket #7: x", "run_in_background": True}),
        {"type": "system", "subtype": "task_started", "session_id": "s", "tool_use_id": "t1",
         "task_type": "local_agent", "is_backgrounded": True},
        {"type": "user", "session_id": "s",
         "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "Async agent launched"}]}},
        {"type": "system", "subtype": "task_notification", "session_id": "s", "tool_use_id": "t1",
         "status": "killed"},
    )

    assert nodes(parse_log(log, live=True))[1] == ("implement-1", "agent", "Ticket #7: x", "failed")


def background_ticket(call_id: str, number: int) -> bytes:
    return events(
        call(call_id, "Agent", {"description": f"Ticket #{number}: x", "run_in_background": True}),
        {"type": "system", "subtype": "task_started", "session_id": "s", "tool_use_id": call_id,
         "task_type": "local_agent", "is_backgrounded": True},
    ) + b"\n"


def test_a_turn_that_ends_while_sub_agents_work_does_not_end_them_or_the_session():
    """With background sub-agents a session ends one turn per notification: each turn has
    its result event, and a new turn of the same session starts with another init event."""
    turn_ended = events(session_result("s", {"status": "in_progress"})) + b"\n"
    next_turn = events({"type": "system", "subtype": "init", "session_id": "s"}) + b"\n"
    log = background_ticket("t1", 7) + turn_ended + next_turn

    diagram = parse_log(log, live=True)

    assert stages(diagram)["implement"] == "running"
    assert nodes(diagram)[1] == ("implement-1", "agent", "Ticket #7: x", "running")


def test_the_session_ends_with_its_last_turn():
    done: dict[str, object] = {"type": "system", "subtype": "task_notification", "session_id": "s",
            "tool_use_id": "t1", "status": "completed"}
    log = background_ticket("t1", 7) + events(
        session_result("s", {"status": "in_progress"}),
        {"type": "system", "subtype": "init", "session_id": "s"},
        done,
        session_result("s", {"status": "done"}),
    )

    diagram = parse_log(log, live=True)

    assert stages(diagram)["implement"] == "done"
    assert nodes(diagram)[1] == ("implement-1", "agent", "Ticket #7: x", "done")


IMPLEMENT_COMMANDS = {
    "implement": ["Bash: git status"],  # before any skill: the session's own
    "implement-1": ["Read: /work/src/app.py"],
    "implement-2": ["StructuredOutput"],  # the main session's, not the sub-agents' started since
    "implement-3": ["Bash: git diff develop"],
    "implement-4": ["Bash: gh issue view 7"],
}

COMMAND_CASES: list[tuple[str, bool, dict[str, list[str]]]] = [
    ("implement-only", False, IMPLEMENT_COMMANDS),
    (
        "implement-review-fix",
        False,
        {**IMPLEMENT_COMMANDS, "review-1": ["Bash: git diff"], "fix": ["Bash: uv run pytest"]},
    ),
    ("needs-info", False, {"implement": ["Bash: gh issue view 7"]}),
    # Inside a sub-agent, a command belongs to the sub-agent until it triggers a skill.
    ("nested-agents", False, {"implement-3": ["Bash: grep -r parse docs"]}),
    # The log records nothing inside these sub-agents: nodes with no commands.
    ("failed-agent", False, {}),
    ("interrupted", True, {"implement-2": ["Bash: ls"]}),
    ("noisy", False, {**IMPLEMENT_COMMANDS, "review-1": ["Bash: git diff"]}),
    ("empty", False, {}),
]


@pytest.mark.parametrize(
    "name, live, expected",
    COMMAND_CASES,
    ids=[f"{name}-{'live' if live else 'ended'}" for name, live, _ in COMMAND_CASES],
)
def test_a_recorded_log_gives_every_nodes_commands(
    name: str, live: bool, expected: dict[str, list[str]]
):
    assert commands(parse_log(recorded(name), live=live)) == expected


def test_every_node_has_a_step_list_even_when_it_did_nothing():
    diagram = parse_log(recorded("failed-agent"))

    assert [node["steps"] for node in diagram["nodes"]] == [[], [], [], [], []]


def call(
    call_id: str, tool: object, arguments: object, parent: str | None = None
) -> dict[str, object]:
    block = {"type": "tool_use", "id": call_id, "name": tool, "input": arguments}
    return {
        "type": "assistant",
        "session_id": "s",
        "parent_tool_use_id": parent,
        "message": {"content": [block]},
    }


def test_a_nodes_commands_are_in_the_order_they_ran():
    diagram = parse_log(
        events(
            call("t1", "Skill", {"skill": "tdd"}),
            call("t2", "Bash", {"command": "uv run pytest"}),
            call("t3", "Edit", {"file_path": "src/app.py", "old_string": "a", "new_string": "b"}),
            call("t4", "Bash", {"command": "uv run pytest"}),
        )
    )

    assert commands(diagram) == {
        "implement-1": ["Bash: uv run pytest", "Edit: src/app.py", "Bash: uv run pytest"]
    }


def test_a_command_goes_to_the_node_last_triggered_where_it_ran():
    diagram = parse_log(
        events(
            call("t1", "Skill", {"skill": "tdd"}),
            call("t2", "Agent", {"description": "Explore"}),
            call("t3", "Bash", {"command": "in the sub-agent"}, parent="t2"),
            call("t4", "Bash", {"command": "in the main session"}),
            call("t5", "Skill", {"skill": "research"}, parent="t2"),
            call("t6", "Bash", {"command": "in the sub-agent's skill"}, parent="t2"),
            call("t7", "Skill", {"skill": "code-review"}),
            call("t8", "Bash", {"command": "after the second skill"}),
            call("t9", "Bash", {"command": "in a sub-agent never seen"}, parent="lost"),
            call("t10", "Agent", {"description": "Search"}, parent="t2"),
            call("t11", "Bash", {"command": "in the sub-agent's sub-agent"}, parent="t10"),
            # A skill's call id is not a sub-agent: nothing runs "inside" it.
            call("t12", "Bash", {"command": "under a skill's call id"}, parent="t7"),
        )
    )

    assert commands(diagram) == {
        "implement": ["Bash: in a sub-agent never seen", "Bash: under a skill's call id"],
        "implement-1": ["Bash: in the main session"],
        "implement-2": ["Bash: in the sub-agent"],
        "implement-3": ["Bash: in the sub-agent's skill"],
        "implement-4": ["Bash: after the second skill"],
        "implement-5": ["Bash: in the sub-agent's sub-agent"],
    }


@pytest.mark.parametrize(
    "tool, arguments, line",
    [
        ("Bash", {"command": "git status", "description": "Show status"}, "Bash: git status"),
        ("Read", {"file_path": "/work/a.py", "limit": 20}, "Read: /work/a.py"),
        ("Write", {"file_path": "/work/a.py", "content": "x = 1"}, "Write: /work/a.py"),
        ("NotebookEdit", {"notebook_path": "/work/a.ipynb"}, "NotebookEdit: /work/a.ipynb"),
        ("Grep", {"pattern": "def parse", "path": "src"}, "Grep: def parse"),
        ("Glob", {"pattern": "**/*.py"}, "Glob: **/*.py"),
        ("WebSearch", {"query": "stream json"}, "WebSearch: stream json"),
        ("WebFetch", {"url": "https://example.com", "prompt": "Sum"}, "WebFetch: https://example.com"),
        # A command of several lines is still one line.
        ("Bash", {"command": "cd /work &&\n  uv run\tpytest"}, "Bash: cd /work && uv run pytest"),
        ("Bash", {"command": "echo " + "x" * 500}, "Bash: echo " + "x" * 154 + "…"),
        # An overlong tool name is cut the same way.
        ("mcp__" + "x" * 500, {}, "mcp__" + "x" * 74 + "…"),
        # Nothing worth a summary: the tool's name alone.
        ("StructuredOutput", {"status": "done"}, "StructuredOutput"),
        ("Bash", {"command": "   "}, "Bash"),
        ("Bash", {"command": 7}, "Bash"),
        ("Bash", "not arguments", "Bash"),
        ("Bash", None, "Bash"),
    ],
)
def test_a_command_is_the_tools_name_and_one_line_about_its_input(
    tool: str, arguments: object, line: str
):
    assert commands(parse_log(events(call("t1", tool, arguments)))) == {"implement": [line]}


def test_a_call_that_names_no_tool_is_not_a_step():
    diagram = parse_log(
        events(call("t1", None, {"command": "ls"}), call("t2", ["Bash"], {}), call("t3", " ", {}))
    )

    assert commands(diagram) == {}


def what_happened(diagram: dict[str, Any]) -> dict[str, list[str]]:
    """Every node's steps, without what can still change while a call waits for its answer."""
    return {
        n["id"]: [s["text"] if s["type"] == "message" else command(s) for s in n["steps"]]
        for n in diagram["nodes"]
    }


@pytest.mark.parametrize("name, step", [("implement-review-fix", 97), ("spec-run", 4099)])
def test_a_log_cut_anywhere_only_ever_loses_the_last_steps(name: str, step: int):
    whole = recorded(name)
    full = what_happened(parse_log(whole, live=True))

    for end in range(0, len(whole), step):
        for node, done in what_happened(parse_log(whole[:end], live=True)).items():
            assert done == full[node][: len(done)]


def read_in_pieces(data: bytes, size: int, *, live: bool = False) -> dict[str, Any]:
    """The diagram of a log that reached the reader `size` bytes at a time."""
    reader, consumed = LogReader(), 0
    for end in [*range(size, len(data), size), len(data)]:
        consumed += reader.feed(data[consumed:end])
        reader.diagram(live=live)  # looking at a run does not change what is read next
    return reader.diagram(live=live)


RECORDINGS = sorted(path.stem for path in RECORDED.glob("*.log"))


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("size", [1, 7, 100, 4096])
@pytest.mark.parametrize("name", RECORDINGS)
def test_reading_a_log_in_pieces_gives_the_diagram_of_reading_it_at_once(
    name: str, size: int, live: bool
):
    data = recorded(name)

    assert read_in_pieces(data, size, live=live) == parse_log(data, live=live)


def test_a_last_line_still_being_written_is_left_for_the_next_read():
    first = events(call("t1", "Bash", {"command": "ls"})) + b"\n"
    second = events(call("t2", "Bash", {"command": "pwd"})) + b"\n"
    reader = LogReader()

    consumed = reader.feed(first + second[:20])

    assert consumed == len(first)
    assert commands(reader.diagram(live=True)) == {"implement": ["Bash: ls"]}
    reader.feed(second)
    assert commands(reader.diagram(live=True)) == {"implement": ["Bash: ls", "Bash: pwd"]}


def test_a_last_event_lacking_only_its_line_end_is_read_once():
    data = events(call("t1", "Bash", {"command": "ls"})) + b"\n"
    reader = LogReader()

    consumed = reader.feed(data.rstrip(b"\n"))
    consumed += reader.feed(data[consumed:])

    assert consumed == len(data)
    assert commands(reader.diagram()) == {"implement": ["Bash: ls"]}


def test_a_diagram_asked_for_while_the_run_was_not_live_does_not_end_the_run():
    reader = LogReader()
    reader.feed(recorded("interrupted"))

    assert stages(reader.diagram(live=False))["implement"] == "failed"
    assert stages(reader.diagram(live=True))["implement"] == "running"


def test_the_active_node_is_the_last_one_to_receive_a_command_in_the_running_stage():
    diagram = parse_log(
        events(
            call("t1", "Bash", {"command": "git status"}),
            call("t2", "Skill", {"skill": "tdd"}),
            call("t3", "Agent", {"description": "Explore"}),
            call("t4", "Read", {"file_path": "/work/a.py"}, parent="t3"),
            call("t5", "Bash", {"command": "uv run pytest"}),
        ),
        live=True,
    )

    assert diagram["active"] == {"node": "implement-1", "step": 0}
    assert command(steps_of(diagram, "implement-1")[0]) == "Bash: uv run pytest"


def test_a_running_stage_whose_nodes_ran_nothing_yet_has_no_active_node():
    diagram = parse_log(events(call("t1", "Skill", {"skill": "tdd"})), live=True)

    assert stages(diagram)["implement"] == "running"
    assert diagram["active"] is None


def test_the_active_node_moves_to_the_stage_that_is_running():
    command = {**call("t1", "Bash", {"command": "uv run pytest"}), "session_id": "fix-session"}
    data = recorded("implement-review") + events(command)

    assert parse_log(data, live=True)["active"] == {"node": "fix", "step": 0}


@pytest.mark.parametrize("name", RECORDINGS)
def test_a_run_that_has_ended_has_no_active_node(name: str):
    assert parse_log(recorded(name), live=False)["active"] is None


def test_a_live_run_between_two_sessions_has_no_active_node():
    assert parse_log(recorded("implement-review"), live=True)["active"] is None


# ---- Real runs: logs the agent runner wrote, cut down to what the parser reads. ----
# `real-run` is a whole run of three sessions; `real-usage-limit` is a run whose first
# session was refused at once. Tool inputs are shortened and tool results dropped.

REAL_RUN_NODES = [
    ("implement", "session", "implement", "done"),
    ("implement-1", "skill", "mattpocock-skills:tdd", "done"),
    ("implement-2", "skill", "mattpocock-skills:code-review", "done"),
    ("implement-3", "agent", "Standards review of issue 17", "done"),
    ("implement-4", "agent", "Spec review of issue 17", "done"),
    ("review", "session", "review", "done"),
    ("review-1", "agent", "Standards review of diff", "done"),
    ("review-2", "agent", "Spec review of diff", "done"),
    ("fix", "session", "fix", "done"),
]


def test_a_real_run_gives_its_diagram():
    diagram = parse_log(recorded("real-run"))

    assert diagram["outcome"] == "done"
    assert stages(diagram) == {"implement": "done", "review": "done", "fix": "done"}
    assert nodes(diagram) == REAL_RUN_NODES
    assert edges(diagram) == [
        ("implement", "implement-1"),
        ("implement-1", "implement-2"),
        ("implement-2", "implement-3"),
        ("implement-2", "implement-4"),
        ("review", "review-1"),
        ("review", "review-2"),
    ]


def test_a_real_log_records_the_commands_run_inside_a_sub_agent():
    """The spec's open question: the saved logs hold a sub-agent's own tool calls,
    each naming the call that started the sub-agent, so a sub-agent has commands."""
    diagram = parse_log(recorded("real-run"))

    ran = {node["id"]: len(node["steps"]) for node in diagram["nodes"] if node["kind"] == "agent"}
    assert ran == {"implement-3": 4, "implement-4": 5, "review-1": 6, "review-2": 7}
    assert commands(diagram)["implement-4"][1] == "Bash: git diff HEAD~1...HEAD"


def test_a_real_run_refused_at_its_first_request_failed_without_any_work():
    diagram = parse_log(recorded("real-usage-limit"))

    assert diagram["outcome"] == "failed"
    assert stages(diagram) == {"implement": "failed", "review": "skipped", "fix": "skipped"}
    assert nodes(diagram) == [root("implement", "failed"), root("review", "skipped"), root("fix", "skipped")]


# ---- Steps: what each node did, in order, for the steps panel. ----


def answer(
    call_id: str, output: object, *, is_error: bool = False, parent: str | None = None
) -> dict[str, object]:
    block = {"type": "tool_result", "tool_use_id": call_id, "content": output, "is_error": is_error}
    return {
        "type": "user",
        "session_id": "s",
        "parent_tool_use_id": parent,
        "message": {"content": [block]},
    }


def at(event: dict[str, object], timestamp: str) -> dict[str, object]:
    return {**event, "timestamp": timestamp}


def steps_of(diagram: dict[str, Any], node: str) -> list[dict[str, Any]]:
    return next(n["steps"] for n in diagram["nodes"] if n["id"] == node)


def test_a_tool_call_is_a_step_with_its_tool_target_status_duration_and_output():
    diagram = parse_log(
        events(
            at(call("t1", "Bash", {"command": "uv run pytest"}), "2026-12-15T22:51:29.755Z"),
            at(answer("t1", "3 passed\n"), "2026-12-15T22:51:32.714Z"),
        )
    )

    assert steps_of(diagram, "implement") == [
        {
            "type": "tool",
            "tool": "Bash",
            "target": "uv run pytest",
            "status": "done",
            "duration_ms": 2959,
            "output": "3 passed\n",
            "trimmed": False,
        }
    ]


def said(*blocks: dict[str, object], parent: str | None = None) -> dict[str, object]:
    return {
        "type": "assistant",
        "session_id": "s",
        "parent_tool_use_id": parent,
        "message": {"content": list(blocks)},
    }


def test_what_the_agent_said_is_a_step_in_order_and_its_thinking_is_not():
    diagram = parse_log(
        events(
            said({"type": "thinking", "thinking": "Hmm.", "signature": ""}),
            said({"type": "text", "text": "Reading the issue."}),
            call("t1", "Bash", {"command": "gh issue view 7"}),
            said({"type": "text", "text": "  "}, {"type": "text", "text": "Now the tests.\nThen code."}),
            call("t2", "Agent", {"description": "Explore"}),
            said({"type": "text", "text": "Looking around."}, parent="t2"),
        )
    )

    assert [(s["type"], s.get("text") or s.get("tool")) for s in steps_of(diagram, "implement")] == [
        ("message", "Reading the issue."),
        ("tool", "Bash"),
        ("message", "Now the tests.\nThen code."),
    ]
    assert steps_of(diagram, "implement-1") == [{"type": "message", "text": "Looking around."}]


def test_a_tool_call_answered_with_an_error_failed_and_shows_what_it_said():
    diagram = parse_log(
        events(
            call("t1", "Read", {"file_path": "/work/gone.py"}),
            answer("t1", [{"type": "text", "text": "File does not exist."}], is_error=True),
        )
    )

    assert steps_of(diagram, "implement") == [
        {
            "type": "tool",
            "tool": "Read",
            "target": "/work/gone.py",
            "status": "failed",
            "duration_ms": None,  # the log has no times
            "output": "File does not exist.",
            "trimmed": False,
        }
    ]


def test_a_very_long_output_is_cut_and_marked_trimmed():
    lines = "".join(f"line {n}\n" for n in range(10_000))
    diagram = parse_log(events(call("t1", "Bash", {"command": "seq"}), answer("t1", lines)))

    [step] = steps_of(diagram, "implement")
    assert step["trimmed"] is True
    assert lines.startswith(step["output"])
    assert 10_000 < len(step["output"]) < len(lines)


def test_a_tool_call_waiting_for_its_answer_is_running_while_the_run_is_live():
    log = events(call("t1", "Bash", {"command": "uv run pytest"}))

    [step] = steps_of(parse_log(log, live=True), "implement")
    assert (step["status"], step["output"]) == ("running", None)


def test_a_tool_call_never_answered_in_a_run_that_ended_failed():
    log = events(call("t1", "Bash", {"command": "uv run pytest"}))

    [step] = steps_of(parse_log(log, live=False), "implement")
    assert step["status"] == "failed"


def test_a_real_sub_agent_has_what_it_said_and_ran_with_outputs_and_durations():
    """The spec run recorded on the e2e repo: ticket #7's sub-agent, in its own words."""
    diagram = parse_log(recorded("spec-run"))

    said_first, listed, viewed = steps_of(diagram, "implement-1")[:3]
    assert said_first == {
        "type": "message",
        "text": "I'll implement ticket #7 of spec #6. Let me start by understanding the task "
        "and verifying my worktree setup.",
    }
    assert (listed["tool"], listed["target"], listed["status"], listed["duration_ms"]) == (
        "Bash", "pwd && git branch -a", "done", 210
    )
    assert "* worktree-agent-ae348fd48eb2eb137" in listed["output"]
    assert (viewed["target"], viewed["duration_ms"]) == ("gh issue view 6 -R dk2la/dstack-e2e-test", 1061)
    assert viewed["output"].startswith("title:\tSpec: more text helpers\n")


# ---- Spend and Context fill, on a whole real run as the agent runner wrote it. ----
# `real-run-whole` is the run `real-run` was cut down from, kept whole: every message
# with its usage, every event with its time, every session's result. Each assistant
# message is logged once per content block, all copies carrying the same usage.


def spend(diagram: dict[str, Any], node_id: str) -> dict[str, Any]:
    return next(node for node in diagram["nodes"] if node["id"] == node_id)["spend"]


def tokens(spent: dict[str, Any]) -> tuple[int, int, int]:
    return (spent["input_tokens"], spent["output_tokens"], spent["cache_read_tokens"])


def test_a_nodes_tokens_are_those_of_the_messages_it_sent_each_counted_once():
    diagram = parse_log(recorded("real-run-whole"))

    # The implement session's own two messages before its first skill took over (its
    # output tokens are also what its messages lacked: see the test below).
    implement = spend(diagram, "implement")
    assert (implement["input_tokens"], implement["cache_read_tokens"]) == (4, 35405)
    # The standards reviewer's three messages, told apart by the call that started it.
    assert tokens(spend(diagram, "implement-3")) == (6, 45, 70337)


def test_a_sessions_output_tokens_add_up_to_what_its_results_report():
    """The log carries each message as it streamed, with only the first few of its output
    tokens; the session's result reports them all. What is missing goes to the session
    itself: its skills keep what their messages carried, its sub-agents are not in it."""
    diagram = parse_log(recorded("real-run-whole"))

    def output(*ids: str) -> int:
        return sum(spend(diagram, id)["output_tokens"] for id in ids)

    assert output("implement", "implement-1", "implement-2") == 20476
    assert output("review") == 4458
    assert output("fix") == 10760
    # The sub-agents' own messages are not in their session's result.
    assert tokens(spend(diagram, "implement-3")) == (6, 45, 70337)


def test_a_sessions_turns_each_add_the_output_their_result_reports():
    diagram = parse_log(recorded("spec-run"))

    # The session itself and the code review skill it ran; the other skills ran inside
    # the tickets' sub-agents.
    main = ("implement", "implement-13")
    assert sum(spend(diagram, id)["output_tokens"] for id in main) == 2350 + 2234 + 4540


def test_a_nodes_steps_and_duration_are_counted():
    diagram = parse_log(recorded("real-run-whole"))

    # A session took the time its result reports; a sub-agent, the time its task's
    # notification reports. The session said one thing and ran three commands.
    assert (spend(diagram, "implement")["steps"], spend(diagram, "implement")["duration_ms"]) == (4, 654307)
    assert (spend(diagram, "implement-3")["steps"], spend(diagram, "implement-3")["duration_ms"]) == (4, 157341)
    # A skill lasts from its start until the next skill takes over where it ran
    # (21:44:17.518 to 21:49:07.149), or until the last event there.
    assert spend(diagram, "implement-1")["duration_ms"] == 289631
    assert spend(diagram, "implement-2")["duration_ms"] == 353674


def test_a_node_of_a_log_without_times_has_no_duration():
    diagram = parse_log(events(call("t1", "Skill", {"skill": "tdd"}), call("t2", "Bash", {"command": "ls"})))

    assert spend(diagram, "implement-1")["duration_ms"] is None
    assert spend(diagram, "implement-1")["steps"] == 1


def test_a_session_carries_its_api_equivalent_cost_and_skills_and_sub_agents_none():
    diagram = parse_log(recorded("real-run-whole"))

    costs = {node["id"]: node["spend"]["cost_usd"] for node in diagram["nodes"]}
    assert costs["implement"] == pytest.approx(3.878229)
    assert costs["review"] == pytest.approx(2.3002896)
    assert costs["fix"] == pytest.approx(1.416779)
    assert {cost for node, cost in costs.items() if node not in STAGE_NAMES} == {None}


STAGE_NAMES = ("implement", "review", "fix")


def test_a_session_with_turns_carries_the_cost_its_last_result_reports():
    """A session's results each report the session's whole cost so far."""
    diagram = parse_log(recorded("parallel-background"))

    assert spend(diagram, "implement")["cost_usd"] == pytest.approx(0.3385629)


def test_the_run_carries_the_sum_of_its_nodes_spend():
    diagram = parse_log(recorded("real-run-whole"))

    run = diagram["spend"]
    assert run["cost_usd"] == pytest.approx(3.878229 + 2.3002896 + 1.416779)
    assert run["duration_ms"] == 654307 + 217003 + 255950
    assert tokens(run) == (
        sum(node["spend"]["input_tokens"] for node in diagram["nodes"]),
        sum(node["spend"]["output_tokens"] for node in diagram["nodes"]),
        sum(node["spend"]["cache_read_tokens"] for node in diagram["nodes"]),
    )
    assert run["steps"] == sum(len(node["steps"]) for node in diagram["nodes"])


def test_a_run_whose_sessions_reported_nothing_has_no_cost_and_no_tokens():
    diagram = parse_log(recorded("implement-only"))

    assert diagram["spend"]["cost_usd"] is None
    assert tokens(diagram["spend"]) == (0, 0, 0)


def context(diagram: dict[str, Any], node_id: str) -> dict[str, Any] | None:
    return next(node for node in diagram["nodes"] if node["id"] == node_id)["context"]


def test_sessions_and_sub_agents_carry_the_context_fill_of_their_last_message():
    diagram = parse_log(recorded("real-run-whole"))

    # input + cache read + cache creation tokens of the last message sent there, over
    # the context window the session's result reports.
    assert context(diagram, "implement") == {"tokens": 2 + 91468 + 514, "context_window": 1_000_000, "fill": 0.091984}
    assert context(diagram, "review") == {"tokens": 2 + 37821 + 14156, "context_window": 1_000_000, "fill": 0.051979}
    assert context(diagram, "fix") == {"tokens": 2 + 57576 + 489, "context_window": 1_000_000, "fill": 0.058067}
    # A sub-agent's own messages, not its caller's.
    assert context(diagram, "implement-3") == {"tokens": 2 + 46392 + 3659, "context_window": 1_000_000, "fill": 0.050053}
    assert context(diagram, "implement-4") == {"tokens": 2 + 49714 + 942, "context_window": 1_000_000, "fill": 0.050658}


def test_a_skill_has_no_context_fill_of_its_own():
    diagram = parse_log(recorded("real-run-whole"))

    assert context(diagram, "implement-1") is None
    assert context(diagram, "implement-2") is None


def test_a_sub_agent_on_another_model_is_measured_against_that_models_window():
    """The result names the model without the date its messages carry."""
    diagram = parse_log(recorded("parallel-background"))

    assert context(diagram, "implement") == {"tokens": 3, "context_window": 200_000, "fill": 0.000015}
    assert context(diagram, "implement-1") == {"tokens": 10, "context_window": 200_000, "fill": 0.00005}


def message(tokens: int, model: str = "claude-sonnet-4-6", parent: str | None = None) -> dict[str, object]:
    return {
        "type": "assistant",
        "session_id": "s",
        "parent_tool_use_id": parent,
        "message": {
            "id": f"msg-{tokens}",
            "model": model,
            "content": [{"type": "text", "text": "working"}],
            "usage": {"input_tokens": tokens, "cache_read_input_tokens": 0, "output_tokens": 1},
        },
    }


def result_with_window(window: int) -> dict[str, object]:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "session_id": "s",
        "total_cost_usd": 0.5,
        "modelUsage": {"claude-sonnet-4-6": {"contextWindow": window}},
    }


def test_before_its_result_a_session_is_measured_against_a_window_of_a_million():
    live = parse_log(events(message(50_000)), live=True)
    ended = parse_log(events(message(50_000), result_with_window(200_000)))

    assert context(live, "implement") == {"tokens": 50_000, "context_window": 1_000_000, "fill": 0.05}
    assert context(ended, "implement") == {"tokens": 50_000, "context_window": 200_000, "fill": 0.25}


def test_a_message_claude_made_up_itself_does_not_count_as_context():
    synthetic = message(0, model="<synthetic>")

    diagram = parse_log(events(message(50_000), synthetic), live=True)

    assert context(diagram, "implement") == {"tokens": 50_000, "context_window": 1_000_000, "fill": 0.05}


def test_a_session_that_sent_nothing_has_no_context_fill():
    assert context(parse_log(recorded("real-usage-limit")), "implement") is None


def test_the_run_carries_the_context_fill_of_its_main_session_the_one_last_at_work():
    whole = recorded("real-run-whole")
    # Cut inside the review session, while its sub-agents work.
    during_review = whole[: whole.index(b"Show test diff and project config")]

    assert parse_log(whole)["context"] == context(parse_log(whole), "fix")
    live = parse_log(during_review, live=True)
    assert live["context"] == context(live, "review")
    assert live["context"] == {"tokens": 2 + 37251 + 570, "context_window": 1_000_000, "fill": 0.037823}


def test_a_run_with_no_session_has_no_context_fill():
    assert parse_log(b"")["context"] is None


def test_a_real_log_cut_anywhere_only_ever_loses_spend():
    whole = recorded("real-run-whole")
    full = {node["id"]: node["spend"] for node in parse_log(whole, live=True)["nodes"]}

    for end in range(0, len(whole), 25_013):
        for node in parse_log(whole[:end], live=True)["nodes"]:
            spent = node["spend"]
            assert spent["input_tokens"] <= full[node["id"]]["input_tokens"]
            assert spent["output_tokens"] <= full[node["id"]]["output_tokens"]
            assert spent["cache_read_tokens"] <= full[node["id"]]["cache_read_tokens"]
            assert spent["steps"] <= full[node["id"]]["steps"]


def test_a_session_cut_before_its_result_has_no_cost_and_lasts_as_long_as_its_events_show():
    whole = recorded("real-run-whole")
    cut = whole[: whole.rfind(b"\n", 0, whole.index(b'"type":"result"')) + 1]

    diagram = parse_log(cut)

    implement = spend(diagram, "implement")
    assert implement["cost_usd"] is None
    # From its first event, a hook at 21:44:03.782, to its last, at 21:55:00.837.
    assert implement["duration_ms"] == 657055
    assert context(diagram, "implement") == {"tokens": 91984, "context_window": 1_000_000, "fill": 0.091984}
    assert diagram["spend"]["cost_usd"] is None


# -- the pipeline's own order: push + PR comes before the PR review -------------


def real_merged_up_to(last: str) -> bytes:
    """The recorded single-issue run on the e2e repo, merged end to end, cut after the
    first line holding `last`."""
    lines = recorded("real-run-merged").splitlines(keepends=True)
    end = next(index for index, line in enumerate(lines) if last.encode() in line)
    return b"".join(lines[: end + 1])


def all_stages(diagram: dict[str, Any]) -> dict[str, str]:
    return {stage["name"]: stage["status"] for stage in diagram["stages"]}


def test_a_live_run_that_opened_its_pull_request_still_has_its_pr_review_and_fix_to_come():
    """The pipeline pushes and opens the pull request before the PR review runs."""
    diagram = parse_log(real_merged_up_to('"stage": "pr", "status": "done"'), live=True)

    assert all_stages(diagram) == {
        "implement": "done", "review": "pending", "fix": "pending",
        "pr": "done", "ci": "pending", "merge": "pending", "release": "pending",
    }  # fmt: skip


def test_a_live_run_whose_pr_review_is_at_work_still_has_its_fix_to_come():
    diagram = parse_log(real_merged_up_to("git rev-parse origin/develop"), live=True)

    assert all_stages(diagram)["review"] == "running"
    assert all_stages(diagram)["fix"] == "pending"


def test_a_real_run_merged_end_to_end_skipped_only_the_fix_and_the_ci_it_did_not_have():
    diagram = parse_log(recorded("real-run-merged"))

    assert diagram["outcome"] == "done"
    assert all_stages(diagram) == {
        "implement": "done", "review": "done", "fix": "skipped",
        "pr": "done", "ci": "skipped", "merge": "done", "release": "done",
    }  # fmt: skip
