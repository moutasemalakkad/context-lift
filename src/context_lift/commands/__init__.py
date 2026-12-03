# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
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
