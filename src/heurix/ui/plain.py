"""Plain terminal rendering for the CLI without optional dependencies."""

from __future__ import annotations

import re
import sys
from contextlib import nullcontext
from types import SimpleNamespace

box = SimpleNamespace(ROUNDED=None, SIMPLE=None)

# Only interpret styles used by our messages. Literal Text (including diffs),
# JSON and escaped values must pass through without markup processing.
_MARKUP = re.compile(r"\\\[|\[/?(?:bold|dim|italic|red|yellow|green|cyan|magenta|white)(?: [a-z]+)?\]")


def escape(value: str) -> str:
    return value.replace("[", r"\[")


def _render(value: object) -> str:
    if not isinstance(value, str):
        return str(value)
    return _MARKUP.sub(lambda m: "[" if m[0] == r"\[" else "", value)


class Text:
    def __init__(self, text: str = "", **style: object):
        self.parts = [text]

    def append(self, text: str, **style: object) -> None:
        self.parts.append(text)

    @classmethod
    def assemble(cls, *parts: tuple[str, str]) -> Text:
        return cls("".join(text for text, _ in parts))

    def __str__(self) -> str:
        return "".join(self.parts)


def Padding(content: Text, padding: tuple[int, int]) -> Text:
    return content


def Group(*items: Text) -> Text:
    return Text("\n".join(map(str, items)))


class Panel:
    def __init__(self, content: object, *, title: str = "", **style: object):
        self.body = (_render(title) + "\n" if title else "") + _render(content)

    @classmethod
    def fit(cls, content: object, *, title: str = "", **style: object) -> Panel:
        return cls(content, title=title)

    def __str__(self) -> str:
        return self.body


class Tree:
    def __init__(self, title: str):
        self.lines = [_render(title)]

    def add(self, label: str) -> None:
        self.lines.append("  " + _render(label))

    def __str__(self) -> str:
        return "\n".join(self.lines)


class Table:
    def __init__(self, *, title: str = "", **style: object):
        self.title = title
        self.headers: list[str] = []
        self.rows: list[list[str]] = []

    @classmethod
    def grid(cls, **style: object) -> Table:
        return cls()

    def add_column(self, header: str = "", **style: object) -> None:
        self.headers.append(header)

    def add_row(self, *cells: object) -> None:
        self.rows.append([_render(cell).replace("\n", " ") for cell in cells])

    def __str__(self) -> str:
        rows = [self.headers, *self.rows] if any(self.headers) else self.rows
        widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
        lines = [self.title] if self.title else []
        for row in rows:
            lines.append("  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip())
        return "\n".join(lines)


class Console:
    def __init__(self, *, stderr: bool = False):
        self.stderr = stderr

    def print(self, value: object = "", *, markup: bool = True, **style: object) -> None:
        print(_render(value) if markup else value, file=sys.stderr if self.stderr else sys.stdout)

    def print_json(self, value: str) -> None:
        self.print(value, markup=False)

    def status(self, message: str) -> nullcontext[None]:
        return nullcontext()

    def input(self, prompt: str) -> str:
        return input(_render(prompt))


class Confirm:
    @staticmethod
    def ask(message: str, *, default: bool, console: Console) -> bool:
        choices = "Y/n" if default else "y/N"
        while True:
            answer = console.input(f"{message} [{choices}]: ").strip().lower()
            if not answer:
                return default
            if answer in {"y", "yes", "n", "no"}:
                return answer.startswith("y")
            console.print("Please answer yes or no.")
