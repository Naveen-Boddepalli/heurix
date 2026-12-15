"""
Test helper: run the `hx` entry point in-process and capture its output, like click's CliRunner.

stdin is replaced with an empty, non-interactive stream, so prompts take their defaults;
``env`` sets environment variables for the run only.
"""

from __future__ import annotations

import io
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass


@dataclass
class Result:
    exit_code: int
    stdout: str
    stderr: str
    exception: BaseException | None

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


class CliRunner:
    def invoke(
        self,
        app: Callable[[Sequence[str]], object],
        args: Sequence[str] | None = None,
        *,
        input: str | None = None,
        env: Mapping[str, str | None] | None = None,
        catch_exceptions: bool = True,
    ) -> Result:
        out, err = io.StringIO(), io.StringIO()
        saved = sys.stdin, sys.stdout, sys.stderr
        saved_env = {key: os.environ.get(key) for key in env or {}}
        for key, value in (env or {}).items():  # None removes the variable, as in click
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        sys.stdin, sys.stdout, sys.stderr = io.StringIO(input or ""), out, err
        exit_code, exception = 0, None
        try:
            app(list(args or []))
        except SystemExit as exc:
            if isinstance(exc.code, int):
                exit_code = exc.code
            elif exc.code is not None:
                print(exc.code, file=sys.stderr)
                exit_code = 1
            if exit_code:
                exception = exc
        except Exception as exc:
            if not catch_exceptions:
                raise
            exit_code, exception = 1, exc
        finally:
            sys.stdin, sys.stdout, sys.stderr = saved
            for key, value in saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        return Result(exit_code, out.getvalue(), err.getvalue(), exception)
