"""
Tests for heurix.ui.cliparse, the built-in parser behind `hx`.

The expected parses, messages and exit codes are what typer/click gave for the same input,
so existing scripts and CI steps keep working.
"""

from __future__ import annotations

import pytest

from cli_runner import CliRunner
from heurix.cli import app
from heurix.ui.cliparse import CommandLine, option

runner = CliRunner()
GENERATE_DEFAULTS = {
    "path": ".",
    "explain": True,
    "dry_run": False,
    "diff": False,
    "yes": False,
    "non_interactive": False,
    "k8s": True,
    "side_by_side": False,
    "diff_style": "unified",
    "strict": False,
    "allow_empty": False,
}


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], (None, {})),
        (["generate"], ("generate", GENERATE_DEFAULTS)),
        (["generate", "--path", "a", "--path", "b"], ("generate", {**GENERATE_DEFAULTS, "path": "b"})),
        (["generate", "--path=x"], ("generate", {**GENERATE_DEFAULTS, "path": "x"})),
        (["generate", "-pfoo"], ("generate", {**GENERATE_DEFAULTS, "path": "foo"})),
        (["generate", "-p=foo"], ("generate", {**GENERATE_DEFAULTS, "path": "=foo"})),  # click keeps the '='
        (["generate", "--path", "--yes"], ("generate", {**GENERATE_DEFAULTS, "path": "--yes"})),
        (["generate", "-dy"], ("generate", {**GENERATE_DEFAULTS, "diff": True, "yes": True})),
        (["generate", "--k8s", "--no-k8s"], ("generate", {**GENERATE_DEFAULTS, "k8s": False})),
        (["generate", "--no-explain"], ("generate", {**GENERATE_DEFAULTS, "explain": False})),
        (["check", "-fjson"], ("check", {"path": ".", "security": False, "output_format": "json"})),
        (["init"], ("init", {"path": ".", "hooks": None, "yes": False, "non_interactive": False})),
        (
            ["init", "--hooks", "--no-hooks"],
            ("init", {"path": ".", "hooks": False, "yes": False, "non_interactive": False}),
        ),
    ],
)
def test_parses_like_click(argv: list[str], expected: tuple[object, object]) -> None:
    assert app.parse(argv) == expected


@pytest.mark.parametrize(
    ("argv", "usage", "message"),
    [
        (["generate", "--bogus"], "hx generate [OPTIONS]", "No such option: --bogus"),
        (["generate", "--dryrun"], "hx generate [OPTIONS]", "No such option: --dryrun (Possible options: --dry-run)"),
        (["generate", "--k8"], "hx generate [OPTIONS]", "No such option: --k8 (Possible options: --k8s, --no-k8s)"),
        (["generate", "--pa", "x"], "hx generate [OPTIONS]", "(Possible options: --explain, --help, --path)"),
        (["generate", "-dx"], "hx generate [OPTIONS]", "No such option: -x"),
        (["generate", "a", "b"], "hx generate [OPTIONS]", "Got unexpected extra argument(s) (a b)"),
        (["nope"], "hx [OPTIONS] COMMAND [ARGS]...", "No such command 'nope'."),
        (["generat"], "hx [OPTIONS] COMMAND [ARGS]...", "No such command 'generat'. Did you mean 'generate'?"),
        (["-h"], "hx [OPTIONS] COMMAND [ARGS]...", "No such option: -h"),
        (["--version", "--bogus"], "hx [OPTIONS] COMMAND [ARGS]...", "No such option: --bogus"),
        (["generate", "--bogus", "--help"], "hx generate [OPTIONS]", "No such option: --bogus"),
    ],
)
def test_usage_errors_exit_2_with_usage_and_message(argv: list[str], usage: str, message: str) -> None:
    res = runner.invoke(app, argv)
    assert res.exit_code == 2
    assert res.stdout == ""
    assert f"Usage: {usage}" in res.stderr
    assert "for help." in res.stderr
    assert message in " ".join(res.stderr.split())


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["generate", "--path"], "Option '--path' requires an argument."),
        (["check", "-f"], "Option '-f' requires an argument."),
        (["generate", "--dry-run=1"], "Option '--dry-run' does not take a value."),
    ],
)
def test_option_value_errors_show_only_the_message(argv: list[str], message: str) -> None:
    res = runner.invoke(app, argv)
    assert res.exit_code == 2
    assert "Usage:" not in res.stderr
    assert message in res.stderr


def test_version_and_help_exit_0() -> None:
    for argv in (["--version"], ["-v"], ["-v", "generate"]):
        res = runner.invoke(app, argv)
        assert res.exit_code == 0
        assert res.stdout.strip().startswith("Heurix (hx) version ")

    top = runner.invoke(app, ["--help", "nope"])  # help before the command name wins
    assert top.exit_code == 0
    assert "Usage: hx [OPTIONS] COMMAND [ARGS]..." in top.stdout
    for name in ("generate", "diff", "check", "pin", "scan", "init"):
        assert f"│ {name} " in top.stdout

    cmd = runner.invoke(app, ["generate", "extra", "--help"])  # help is checked before extra arguments
    assert cmd.exit_code == 0
    out = cmd.stdout
    assert "Usage: hx generate [OPTIONS]" in out
    assert "Scan codebase and synthesize deterministic CI/CD and infrastructure YAML" in " ".join(out.split())
    for text in (
        "--path",
        "-p",
        "--no-explain",
        "[default: explain]",
        "[default: .]",
        "[default: unified]",
        "--allow-empty",
    ):
        assert text in out
    assert "[default: k8s]" in out


def test_init_help_shows_no_default_for_unset_hooks() -> None:
    out = runner.invoke(app, ["init", "--help"]).stdout
    assert "--no-hooks" in out
    assert "[default: hooks]" not in out and "[default: no-hooks]" not in out


def test_options_must_cover_every_parameter() -> None:
    cli = CommandLine("t", help="test", version=lambda: None)
    with pytest.raises(TypeError, match="no option declared"):

        @cli.command(option("path", "--path", value=True, help="p"))
        def run(path: str = ".", other: bool = False) -> None: ...


def test_default_action_runs_without_a_command() -> None:
    calls: list[str] = []
    cli = CommandLine("t", help="test", version=lambda: None)
    cli.set_default(lambda: calls.append("default"))

    @cli.command(option("flag", "--flag", help="f"))
    def go(flag: bool = False) -> None:
        calls.append(f"go:{flag}")

    cli([])
    cli(["go", "--flag"])
    assert calls == ["default", "go:True"]


def test_keyboard_interrupt_aborts_with_exit_1() -> None:
    cli = CommandLine("t", help="test", version=lambda: None)

    @cli.command()
    def boom() -> None:
        raise KeyboardInterrupt

    res = runner.invoke(cli, ["boom"])
    assert res.exit_code == 1
    assert "Aborted!" in res.stderr
