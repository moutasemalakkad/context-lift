# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Modular CLI command handlers and parser construction."""

from .parser import (
    CORE_VERBS,
    HELP_EPILOG,
    VERB_GROUPS,
    _build_parser,
    grouped_verbs,
    main,
)

__all__ = [
    "CORE_VERBS",
    "HELP_EPILOG",
    "VERB_GROUPS",
    "_build_parser",
    "grouped_verbs",
    "main",
]
