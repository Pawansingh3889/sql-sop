"""Tests for action.yml schema, hardening, argument construction, and CLI smoke test."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
ACTION_YML = REPO_ROOT / "action.yml"
BASH_PATH = shutil.which("bash")

requires_bash = pytest.mark.skipif(BASH_PATH is None, reason="bash is not available")


def _load_action() -> dict:
    return yaml.safe_load(ACTION_YML.read_text(encoding="utf-8"))


def _get_run_step(action: dict) -> dict:
    for step in action["runs"]["steps"]:
        if step.get("name") == "Run sql-sop":
            return step
    raise AssertionError("Could not find 'Run sql-sop' step in action.yml")


def _default_action_env(action: dict) -> dict[str, str]:
    """Build the env dict for 'Run sql-sop' using each input's declared default."""
    inputs = action["inputs"]
    run_step = _get_run_step(action)
    env: dict[str, str] = {}
    for env_key, expr in run_step["env"].items():
        match = re.fullmatch(r"\$\{\{\s*inputs\.([a-zA-Z0-9_-]+)\s*\}\}", str(expr))
        assert match is not None, f"Unexpected env expression for {env_key}: {expr!r}"
        input_name = match.group(1)
        env[env_key] = str(inputs[input_name]["default"])
    return env


def _run_action_script_with_stub(
    tmp_path: Path,
    env_overrides: dict[str, str] | None = None,
) -> list[str]:
    """Run the extracted 'Run sql-sop' bash script against a stub `sql-sop` binary."""
    assert BASH_PATH is not None
    action = _load_action()
    run_step = _get_run_step(action)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    dump_path = tmp_path / "argv.json"
    helper = bin_dir / "_dump_argv.py"
    helper.write_text(
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(dump_path)!r}).write_text("
        "json.dumps(sys.argv[1:]), encoding='utf-8')\n",
        encoding="utf-8",
    )
    stub = bin_dir / "sql-sop"
    stub.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(helper))} "$@"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)

    env = os.environ.copy()
    env.update(_default_action_env(action))
    if env_overrides:
        env.update(env_overrides)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"

    proc = subprocess.run(
        [BASH_PATH, "-e", "-c", run_step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Action script failed: {proc.stderr}"
    return json.loads(dump_path.read_text(encoding="utf-8"))


# Schema & #115 hardening checks --------------------------------------------


def test_action_declares_dbt_format_and_output_inputs():
    action = _load_action()
    inputs = action["inputs"]

    expected = {
        "dbt": "false",
        "format": "terminal",
        "output": "",
    }
    for name, default in expected.items():
        assert name in inputs, f"Missing input {name!r} in action.yml"
        assert inputs[name]["required"] is False
        assert inputs[name]["default"] == default
        assert inputs[name].get("description")


def test_action_never_interpolates_inputs_in_run_blocks():
    action = _load_action()
    for step in action["runs"]["steps"]:
        run_block = step.get("run")
        if run_block is None:
            continue
        assert "${{ inputs." not in run_block
        assert not re.search(r"\$\{\{\s*inputs\.", run_block), (
            f"Step {step.get('name')!r} interpolates inputs directly in run:"
        )


def test_action_maps_every_declared_input_into_run_step_env():
    action = _load_action()
    run_step = _get_run_step(action)
    env_values = {str(v).strip() for v in run_step.get("env", {}).values()}

    for input_name in action["inputs"]:
        expected_expr = f"${{{{ inputs.{input_name} }}}}"
        assert expected_expr in env_values, (
            f"Declared input {input_name!r} is not mapped into 'Run sql-sop' env:"
        )


# Bash argument construction & injection checks -----------------------------


@requires_bash
def test_action_script_default_inputs(tmp_path: Path):
    argv = _run_action_script_with_stub(tmp_path)
    assert argv == ["check", ".", "--severity", "warning", "--format", "terminal"]
    assert "--dbt" not in argv
    assert "--output" not in argv


@requires_bash
def test_action_script_dbt_true_appends_flag(tmp_path: Path):
    argv = _run_action_script_with_stub(tmp_path, {"DBT": "true"})
    assert argv == ["check", ".", "--severity", "warning", "--dbt", "--format", "terminal"]


@requires_bash
@pytest.mark.parametrize("bad_value", ["false", "1", "$(touch pwned)"])
def test_action_script_dbt_non_true_ignored_and_not_evaluated(tmp_path: Path, bad_value: str):
    argv = _run_action_script_with_stub(tmp_path, {"DBT": bad_value})
    assert "--dbt" not in argv
    assert not (tmp_path / "pwned").exists()


@requires_bash
def test_action_script_format_and_output_preserve_spaces(tmp_path: Path):
    argv = _run_action_script_with_stub(
        tmp_path,
        {"FORMAT": "sarif", "OUTPUT": "reports/sql sop.sarif"},
    )
    assert argv == [
        "check",
        ".",
        "--severity",
        "warning",
        "--format",
        "sarif",
        "--output",
        "reports/sql sop.sarif",
    ]


@requires_bash
def test_action_script_empty_format_and_output_omitted(tmp_path: Path):
    argv = _run_action_script_with_stub(tmp_path, {"FORMAT": "", "OUTPUT": ""})
    assert argv == ["check", ".", "--severity", "warning"]
    assert "--format" not in argv
    assert "--output" not in argv


@requires_bash
@pytest.mark.parametrize(
    ("env_key", "flag"),
    [
        ("FORMAT", "--format"),
        ("OUTPUT", "--output"),
    ],
)
def test_action_script_metacharacters_not_evaluated(
    tmp_path: Path, env_key: str, flag: str
):
    payload = "$(touch pwned)"
    argv = _run_action_script_with_stub(tmp_path, {env_key: payload})
    idx = argv.index(flag)
    assert argv[idx + 1] == payload
    assert not (tmp_path / "pwned").exists()


# End-to-end CLI smoke test through the Action script -----------------------


@requires_bash
def test_action_script_end_to_end_dbt_sarif_output(tmp_path: Path):
    assert BASH_PATH is not None
    action = _load_action()
    run_step = _get_run_step(action)

    project_dir = tmp_path / "dbt_proj"
    models_dir = project_dir / "models"
    models_dir.mkdir(parents=True)
    (project_dir / "dbt_project.yml").write_text(
        "name: demo\nversion: '1.0.0'\nconfig-version: 2\n"
        "profile: demo\nmodel-paths: ['models']\n",
        encoding="utf-8",
    )
    (models_dir / "m.sql").write_text(
        "SELECT id FROM {{ ref('stg_orders') }} LIMIT 10;\n",
        encoding="utf-8",
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "sql-sop"
    shim.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m sql_guard "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)

    out_sarif = tmp_path / "out.sarif"
    env = os.environ.copy()
    env.update(_default_action_env(action))
    env.update(
        {
            "PATHS": str(models_dir),
            "DBT": "true",
            "FORMAT": "sarif",
            "OUTPUT": str(out_sarif),
        }
    )
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    existing_pypath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        f"{REPO_ROOT}{os.pathsep}{existing_pypath}" if existing_pypath else str(REPO_ROOT)
    )

    proc = subprocess.run(
        [BASH_PATH, "-e", "-c", run_step["run"]],
        cwd=project_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Unexpected exit {proc.returncode}: {proc.stderr}"
    assert out_sarif.exists()

    sarif_doc = json.loads(out_sarif.read_text(encoding="utf-8"))
    assert sarif_doc["version"] == "2.1.0"
    rule_ids = [result["ruleId"] for result in sarif_doc["runs"][0]["results"]]
    assert "DBT001" in rule_ids
