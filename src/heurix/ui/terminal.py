"""Select one renderer for the whole CLI. Only the optional rich extra needs styling libraries."""

from __future__ import annotations

from importlib.util import find_spec
from typing import TYPE_CHECKING

if TYPE_CHECKING or find_spec("rich") is not None:
    from rich import box
    from rich.console import Console, Group
    from rich.markup import escape
    from rich.padding import Padding
    from rich.panel import Panel
    from rich.prompt import Confirm
    from rich.table import Table
    from rich.text import Text
    from rich.tree import Tree
else:
    from heurix.ui.plain import Confirm, Console, Group, Padding, Panel, Table, Text, Tree, box, escape

__all__ = ["Confirm", "Console", "Group", "Padding", "Panel", "Table", "Text", "Tree", "box", "escape"]
