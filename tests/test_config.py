from pathlib import Path

import pytest

from dstack.config import Config, ConfigError, add_repo, load_config

SHIPPED = Path(__file__).parent.parent / "dstack.toml"


def test_missing_file_gives_plan_defaults(tmp_path: Path):
    config = load_config(tmp_path / "dstack.toml")

    assert config == Config(
        repos=[],
        allowlist=["dk2la"],
        poll_interval_seconds=60,
        integration_branch="develop",
        release_branch="master",
        implement_skill="mattpocock-skills:implement",
        implement_spec_skill="mattpocock-skills:implement-spec",
        review_skill="mattpocock-skills:code-review",
        model="claude-opus-5-5",
        implement_model="claude-opus-5-5",
        review_model="claude-opus-5-5",
        fix_model="claude-opus-5-5",
    )


def test_shipped_config_matches_defaults():
    assert load_config(SHIPPED) == Config()


def test_file_values_override_defaults(tmp_path: Path):
    path = tmp_path / "dstack.toml"
    path.write_text('allowlist = ["alice", "bob"]\npoll_interval_seconds = 5\n')

    config = load_config(path)

    assert config.allowlist == ["alice", "bob"]
    assert config.poll_interval_seconds == 5
    assert config.integration_branch == "develop"


def test_each_role_can_run_on_its_own_model(tmp_path: Path):
    path = tmp_path / "dstack.toml"
    path.write_text(
        'model = "claude-fable-5"\nimplement_model = "claude-sonnet-5"\n'
        'review_model = "claude-opus-5-5"\nfix_model = "claude-haiku-5"\n'
    )

    config = load_config(path)

    assert (config.model, config.implement_model, config.review_model, config.fix_model) == (
        "claude-fable-5", "claude-sonnet-5", "claude-opus-5-5", "claude-haiku-5"
    )


def test_a_config_that_still_sets_the_run_time_limit_names_it_as_unknown(tmp_path: Path):
    path = tmp_path / "dstack.toml"
    path.write_text("run_timeout_minutes = 90\n")

    with pytest.raises(ConfigError, match="unknown setting.*run_timeout_minutes"):
        load_config(path)


def test_add_repo_registers_it_and_keeps_comments(tmp_path: Path):
    path = tmp_path / "dstack.toml"
    path.write_text("# my note\nrepos = []\n")

    assert add_repo(path, "dk2la/demo") is True

    assert load_config(path).repos == ["dk2la/demo"]
    assert "# my note" in path.read_text()


def test_add_repo_twice_registers_once(tmp_path: Path):
    path = tmp_path / "dstack.toml"

    add_repo(path, "dk2la/demo")
    assert add_repo(path, "dk2la/demo") is False

    assert load_config(path).repos == ["dk2la/demo"]


def test_unknown_key_is_rejected(tmp_path: Path):
    path = tmp_path / "dstack.toml"
    path.write_text("pol_interval = 5\n")

    with pytest.raises(ConfigError, match="pol_interval"):
        load_config(path)


def test_wrong_type_is_rejected(tmp_path: Path):
    path = tmp_path / "dstack.toml"
    path.write_text('poll_interval_seconds = "fast"\n')

    with pytest.raises(ConfigError, match="poll_interval_seconds"):
        load_config(path)


@pytest.mark.parametrize("value", ['"inside"', '"separate"'])
def test_a_config_that_still_sets_where_the_review_happens_names_it_as_unknown(
    tmp_path: Path, value: str
):
    path = tmp_path / "dstack.toml"
    path.write_text(f"review = {value}\n")

    with pytest.raises(ConfigError, match="unknown setting.*review"):
        load_config(path)
