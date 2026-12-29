"""
Minimal command-line parser and rich help for `hx`.

Replaces typer/click with the subset Heurix uses: one level of subcommands, boolean flags,
on/off flag pairs (``--k8s/--no-k8s``) and string options. Parsing follows click's rules so
existing invocations behave the same: no abbreviations, ``--opt=value`` and ``-ovalue`` forms,
clustered short flags (``-dy``), value options that take the next word even if it starts
with ``-``, parse errors before ``--help``, and exit code 2 for usage errors.
"""

from __future__ import annotations

import codecs
import difflib
import inspect
import io
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from rich import box
from rich.console import Console, Group
from rich.markup import escape
from rich.padding import Padding
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

USAGE_ERROR = 2


@dataclass(frozen=True)
class Option:
    """A command option. ``flags`` set it on (or take a value); ``off_flags`` set it to False."""

    dest: str
    flags: tuple[str, ...]
    help: str
    takes_value: bool = False
    off_flags: tuple[str, ...] = ()

    @property
    def names(self) -> tuple[str, ...]:
        return (*self.flags, *self.off_flags)


def option(dest: str, *flags: str, help: str, value: bool = False, off: Sequence[str] = ()) -> Option:
    return Option(dest=dest, flags=tuple(flags), help=help, takes_value=value, off_flags=tuple(off))


_HELP = Option(dest="help", flags=("--help",), help="Show this message and exit.")


@dataclass
class Command:
    name: str
    func: Callable[..., Any]
    options: list[Option]
    defaults: dict[str, Any] = field(default_factory=dict)

    @property
    def doc(self) -> str:
        return inspect.cleandoc(self.func.__doc__ or "")


class UsageError(Exception):
    def __init__(self, message: str, *, command: Command | None = None, show_usage: bool = True):
        super().__init__(message)
        self.message = message
        self.command = command
        self.show_usage = show_usage


def _replace_unencodable_output() -> None:
    """Print ``?`` for symbols a non-UTF-8 stdout cannot represent (redirected output on Windows) instead of crashing."""
    stream = sys.stdout
    if not isinstance(stream, io.TextIOWrapper) or codecs.lookup(stream.encoding).name == "utf-8":
        return
    # Any other handler was chosen by the user through PYTHONIOENCODING.
    if stream.errors in ("strict", "surrogateescape"):
        stream.reconfigure(errors="replace")


class CommandLine:
    """``hx``: global ``--version``/``--help``, a default action, and subcommands."""

    def __init__(self, prog: str, help: str, version: Callable[[], None]):
        self.prog = prog
        self.help = help
        self.version = version
        self.commands: dict[str, Command] = {}
        self.default: Callable[[], Any] | None = None
        self.global_options = [
            Option(dest="version", flags=("--version", "-v"), help="Show version."),
            _HELP,
        ]

    def command(self, *options: Option) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register ``func`` as a subcommand named after it; option defaults come from its signature."""

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            params = inspect.signature(func).parameters
            defaults = {opt.dest: params[opt.dest].default for opt in options}
            missing = set(params) - set(defaults)
            if missing:
                raise TypeError(f"{func.__name__}: no option declared for {sorted(missing)}")
            self.commands[func.__name__] = Command(func.__name__, func, list(options), defaults)
            return func

        return decorator

    def set_default(self, func: Callable[[], Any]) -> Callable[[], Any]:
        """Run ``func`` when no subcommand is given."""
        self.default = func
        return func

    # -- parsing ------------------------------------------------------------

    def parse(self, argv: Sequence[str]) -> tuple[str | None, dict[str, Any]]:
        """Return ``(command name or None, params)``; prints help/version or usage errors and exits."""
        try:
            return self._parse(list(argv))
        except UsageError as err:
            self._print_error(err)
            raise SystemExit(USAGE_ERROR) from None

    def _parse(self, argv: list[str]) -> tuple[str | None, dict[str, Any]]:
        index = 0
        seen: list[str] = []
        while index < len(argv) and argv[index].startswith("-") and argv[index] not in ("-", "--"):
            token = argv[index]
            dest = self._global_dest(token)
            if dest is None:
                raise UsageError(self._no_such_option(token, self.global_options))
            seen.append(dest)
            index += 1
        if index < len(argv) and argv[index] == "--":
            index += 1
        for dest in seen:  # eager options run in the order given, after the whole group parses
            if dest == "help":
                self.print_help()
                raise SystemExit(0)
            if dest == "version":
                self.version()
                raise SystemExit(0)
        if index >= len(argv):
            return None, {}
        name = argv[index]
        command = self.commands.get(name)
        if command is None:
            message = f"No such command '{name}'."
            close = difflib.get_close_matches(name, list(self.commands))
            if close:
                message += f" Did you mean '{close[0]}'?"
            raise UsageError(message)
        return name, self._parse_command(command, argv[index + 1 :])

    def _global_dest(self, token: str) -> str | None:
        for opt in self.global_options:
            if token in opt.flags:
                return opt.dest
        if token.startswith("-") and not token.startswith("--") and len(token) > 2:
            # clustered short flags: every one must be a known global flag
            dests = [self._global_dest(f"-{ch}") for ch in token[1:]]
            return dests[-1] if all(dests) else None
        return None

    def _parse_command(self, command: Command, args: list[str]) -> dict[str, Any]:
        options = [*command.options, _HELP]
        by_name = {name: opt for opt in options for name in opt.names}
        params = dict(command.defaults)
        extra: list[str] = []
        wants_help = False
        index = 0

        def take_value(opt_name: str) -> str:
            nonlocal index
            if index >= len(args):
                raise UsageError(f"Option '{opt_name}' requires an argument.", command=command, show_usage=False)
            value = args[index]
            index += 1
            return value

        while index < len(args):
            token = args[index]
            index += 1
            if token == "--":
                extra.extend(args[index:])
                break
            if token.startswith("--"):
                name, has_value, inline = token.partition("=")
                opt = by_name.get(name)
                if opt is None:
                    raise UsageError(self._no_such_option(name, options), command=command)
                if opt is _HELP:
                    if has_value:
                        raise UsageError(f"Option '{name}' does not take a value.", command=command, show_usage=False)
                    wants_help = True
                elif opt.takes_value:
                    params[opt.dest] = inline if has_value else take_value(name)
                elif has_value:
                    raise UsageError(f"Option '{name}' does not take a value.", command=command, show_usage=False)
                else:
                    params[opt.dest] = name not in opt.off_flags
            elif token.startswith("-") and token != "-":
                for pos in range(1, len(token)):
                    short = f"-{token[pos]}"
                    opt = by_name.get(short)
                    if opt is None:
                        raise UsageError(f"No such option: {short}", command=command)
                    if opt.takes_value:
                        rest = token[pos + 1 :]
                        params[opt.dest] = rest if rest else take_value(short)
                        break
                    params[opt.dest] = short not in opt.off_flags
            else:
                extra.append(token)

        if wants_help:
            self.print_command_help(command)
            raise SystemExit(0)
        if extra:
            raise UsageError(f"Got unexpected extra argument(s) ({' '.join(extra)})", command=command)
        return params

    @staticmethod
    def _no_such_option(name: str, options: list[Option]) -> str:
        long_names = [n for opt in options for n in opt.names if n.startswith("--")]
        close = sorted(difflib.get_close_matches(name, long_names)) if name.startswith("--") else []
        message = f"No such option: {name}"
        if close:
            message += f" (Possible options: {', '.join(close)})"
        return message

    # -- running ------------------------------------------------------------

    def __call__(self, argv: Sequence[str] | None = None) -> None:
        args = sys.argv[1:] if argv is None else list(argv)
        _replace_unencodable_output()
        try:
            name, params = self.parse(args)
            if name is None:
                if self.default is not None:
                    self.default()
            else:
                self.commands[name].func(**params)
        except (KeyboardInterrupt, EOFError):
            Console(stderr=True).print("\nAborted!", highlight=False, markup=False)
            raise SystemExit(1) from None
        except BrokenPipeError:
            raise SystemExit(1) from None

    # -- help and errors ----------------------------------------------------

    def _usage(self, command: Command | None) -> str:
        return f"{self.prog} {command.name} [OPTIONS]" if command else f"{self.prog} [OPTIONS] COMMAND [ARGS]..."

    def _print_error(self, err: UsageError) -> None:
        out = Console(stderr=True)
        if err.show_usage:
            out.print(f"Usage: {self._usage(err.command)}", highlight=False, markup=False)
            help_cmd = f"{self.prog} {err.command.name} --help" if err.command else f"{self.prog} --help"
            out.print(f"Try '{help_cmd}' for help.", highlight=False, markup=False)
        out.print(
            Panel(Text(err.message), title="Error", title_align="left", border_style="red", box=box.ROUNDED),
            highlight=False,
        )

    def _header(self, usage: str, description: str) -> Group:
        return Group(
            Text(""),
            Padding(Text.assemble(("Usage: ", "yellow"), (usage, "bold")), (0, 1)),
            Text(""),
            Padding(Text(description), (0, 1)),
            Text(""),
        )

    def print_help(self) -> None:
        out = Console()
        out.print(self._header(self._usage(None), self.help))
        out.print(self._options_panel(self.global_options, {}))
        commands = Table.grid(padding=(0, 2))
        commands.add_column(style="bold cyan", no_wrap=True)
        commands.add_column()
        for command in self.commands.values():
            commands.add_row(command.name, command.doc)
        out.print(Panel(commands, title="Commands", title_align="left", border_style="dim", box=box.ROUNDED))

    def print_command_help(self, command: Command) -> None:
        out = Console()
        description = " ".join(line.strip() for line in command.doc.splitlines() if line.strip())
        out.print(self._header(self._usage(command), description))
        out.print(self._options_panel([*command.options, _HELP], command.defaults))

    @staticmethod
    def _options_panel(options: list[Option], defaults: dict[str, Any]) -> Panel:
        table = Table.grid(padding=(0, 2))
        table.add_column(style="bold cyan", no_wrap=True)
        table.add_column(style="bold green", no_wrap=True)
        table.add_column(style="bold cyan", no_wrap=True)
        table.add_column(style="yellow", no_wrap=True)
        table.add_column()
        for opt in options:
            longs = [f for f in opt.flags if f.startswith("--")]
            shorts = [f for f in opt.flags if not f.startswith("--")]
            help_text = Text(opt.help)
            default = defaults.get(opt.dest)
            shown = None
            if opt.takes_value and default not in (None, ""):
                shown = str(default)
            elif opt.off_flags and isinstance(default, bool):
                shown = (longs[0] if default else opt.off_flags[0]).lstrip("-")
            if shown is not None:
                help_text.append(f"\n[default: {escape(shown)}]", style="dim")
            table.add_row(
                ", ".join(longs),
                ", ".join(shorts),
                ", ".join(opt.off_flags),
                "<str>" if opt.takes_value else "<bool>",
                help_text,
            )
        return Panel(table, title="Options", title_align="left", border_style="dim", box=box.ROUNDED)
