"""The two dependency lists must not drift apart."""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _name(spec: str) -> str:
    return re.split(r"[\s<>=!~;\[]", spec.strip(), maxsplit=1)[0].lower().replace("_", "-")


def test_requirements_and_pyproject_list_the_same_distributions():
    required = {
        _name(line) for line in (ROOT / "requirements.txt").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    declared = {_name(dep) for dep in project["dependencies"]}
    for extra in project.get("optional-dependencies", {}).values():
        declared |= {_name(dep) for dep in extra}
    assert required == declared


def test_the_postgres_driver_is_a_runtime_dependency():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert "psycopg2-binary" in {_name(dep) for dep in project["dependencies"]}
