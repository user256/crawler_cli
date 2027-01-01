"""An argument parser whose errors never repeat what was typed.

Arguments are parsed before any secret is registered, so argparse's own
messages could print a password given to the wrong or a misspelt option.
"""

from __future__ import annotations

import argparse
import re
from typing import NoReturn

# Only these shapes are shown for an unknown argument; anything else may be a value.
_OPTION_NAME = re.compile(r"--[a-z][a-z0-9-]*|-[A-Za-z]")
# Messages that argparse builds from option names alone.
_NAMES_ONLY = ("the following arguments are required: ", "one of the arguments ")


def _safe_message(message: str) -> str:
    if message.startswith("unrecognized arguments: "):
        names = [token.partition("=")[0] for token in message.split()[2:]]
        shown = " ".join(name for name in names if _OPTION_NAME.fullmatch(name))
        return f"unrecognized arguments: {shown}" if shown else "unrecognized arguments (values not shown)"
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


class SafeArgumentParser(argparse.ArgumentParser):
    """``add_subparsers`` builds its parsers with this class too."""

    def error(self, message: str) -> NoReturn:
        super().error(_safe_message(message))
