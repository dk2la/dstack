"""Read and write dstack.toml, and locate dstack's directories."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

import tomlkit

REPO_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
REVIEW_MODES = ("inside", "separate")
DEFAULT_MODEL = "claude-opus-5-5"


class ConfigError(Exception):
    """dstack.toml is malformed."""


@dataclass
class Config:
    repos: list[str] = field(default_factory=list)
    allowlist: list[str] = field(default_factory=lambda: ["dk2la"])
    poll_interval_seconds: int = 60
    integration_branch: str = "develop"
    release_branch: str = "master"
    implement_skill: str = "mattpocock-skills:implement"
    review_skill: str = "mattpocock-skills:code-review"
    review: str = "inside"  # where the review happens: one of REVIEW_MODES
    model: str = DEFAULT_MODEL  # the main session: implements a single issue
    implement_model: str = DEFAULT_MODEL  # subagents that build a spec's tickets
    review_model: str = DEFAULT_MODEL  # every review session
    fix_model: str = DEFAULT_MODEL  # every fix session


def project_root() -> Path:
    """The dstack home repo: where dstack.toml, skills/ and runs/ live."""
    override = os.environ.get("DSTACK_ROOT")
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parents[2]


def config_path() -> Path:
    return project_root() / "dstack.toml"


def runs_dir() -> Path:
    return project_root() / "runs"


def state_dir() -> Path:
    """Private clones, worktrees and the watcher lock."""
    override = os.environ.get("DSTACK_HOME")
    return Path(override).expanduser() if override else Path.home() / ".dstack"


def load_config(path: Path) -> Config:
    if not path.exists():
        return Config()
    try:
        data = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path}: {error}") from error

    defaults = Config()
    known = {f.name for f in fields(Config)}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ConfigError(f"{path}: unknown setting(s): {', '.join(unknown)}")

    for key, value in data.items():
        expected = type(getattr(defaults, key))
        if type(value) is not expected:
            raise ConfigError(f"{path}: {key} must be a {_type_name(expected)}")
        if expected is list and not all(isinstance(item, str) for item in value):
            raise ConfigError(f"{path}: {key} must be a list of strings")
        if expected is int and value <= 0:
            raise ConfigError(f"{path}: {key} must be positive")
    for repo in data.get("repos", []):
        if not REPO_PATTERN.match(repo):
            raise ConfigError(f"{path}: {repo!r} is not an owner/repo name")
    review = data.get("review", defaults.review)
    if review not in REVIEW_MODES:
        raise ConfigError(f'{path}: review must be "inside" or "separate", not {review!r}')
    return Config(**data)


def add_repo(path: Path, repo: str) -> bool:
    """Register a repo, keeping the file's comments. False if it was already there."""
    document = tomlkit.parse(path.read_text()) if path.exists() else tomlkit.document()
    repos = document.get("repos")
    if repos is None:
        repos = tomlkit.array()
        document["repos"] = repos
    if repo in repos:
        return False
    repos.append(repo)
    path.write_text(tomlkit.dumps(document))
    return True


def _type_name(kind: type) -> str:
    return {int: "whole number", str: "string", list: "list of strings"}[kind]
