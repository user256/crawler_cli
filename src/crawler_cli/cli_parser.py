"""An argument parser whose errors never repeat what was typed.

Arguments are parsed before any secret is registered, so argparse's own
messages could print a password given to the wrong or a misspelt option.
"""

from __future__ import annotations

import argparse
import difflib
from collections.abc import Iterator, Sequence
from typing import Any, NoReturn

# Messages that argparse builds from option names alone.
_NAMES_ONLY = ("the following arguments are required: ", "one of the arguments ")


def _safe_message(message: str) -> str:
    if message.startswith("unrecognized arguments: "):
        return "unrecognized arguments (not shown)"
    if message.startswith("ambiguous option: "):
        typed, _, matches = message.removeprefix("ambiguous option: ").rpartition(" could match ")
        return f"ambiguous option: {typed.partition('=')[0].split(' ')[0]} could match {matches}"
    if message.startswith(_NAMES_ONLY):
        return message
    if message.startswith("argument "):
        argument, _, reason = message.partition(": ")
        if reason.startswith(("expected ", "not allowed with argument ")):
            return message
        _, found, choices = reason.rpartition(" (choose from ")
        if reason.startswith("invalid choice: ") and found:
            return f"{argument}: invalid choice (choose from {choices}"
        return f"{argument}: invalid value"
    return "invalid arguments"


def _option_names(parser: argparse.ArgumentParser) -> Iterator[str]:
    for action in parser._actions:
        yield from (name for name in action.option_strings if name.startswith("--"))
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from _option_names(child)


def _unknown_message(unknown: Sequence[str], known: set[str]) -> str:
    """Count the unknown arguments and suggest known options; print nothing typed.

    A value can look like an option (``--headr --s3cret``), so no token is safe
    to show.
    """
    suggestions: dict[str, None] = {}
    for token in unknown:
        if token.startswith("--"):
            for name in difflib.get_close_matches(token.partition("=")[0], sorted(known), n=1, cutoff=0.8):
                suggestions[name] = None
    noun = "argument" if len(unknown) == 1 else "arguments"
    message = f"{len(unknown)} {noun} not recognised (not shown)"
    if suggestions:
        message += f"; did you mean {', '.join(suggestions)}?"
    return message


class SafeArgumentParser(argparse.ArgumentParser):
    """``add_subparsers`` builds its parsers with this class too."""

    def parse_args(self, args: Any = None, namespace: Any = None) -> Any:
        parsed, unknown = self.parse_known_args(args, namespace)
        if unknown:
            super().error(_unknown_message(unknown, set(_option_names(self))))
        return parsed

    def error(self, message: str) -> NoReturn:
        super().error(_safe_message(message))
