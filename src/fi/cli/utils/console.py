"""Console utilities for CLI output."""

import html

from rich.console import Console
from rich.panel import Panel
from rich.text import Text

# Global console instance
console = Console()


def terminal_safe(value: object, *, multiline: bool = True) -> str:
    """Return ``value`` as text with terminal control characters shown as ``\\xNN``.

    ``Text`` keeps Rich markup literal but passes ESC and other controls through to
    the terminal. This escapes C0 controls, DEL and C1 controls (0x80-0x9F). When
    ``multiline`` is true, tab and newline are kept and CRLF becomes a newline; any
    other carriage return is escaped.
    """
    text = str(value)
    keep = ""
    if multiline:
        text = text.replace("\r\n", "\n")
        keep = "\t\n"
    return "".join(
        f"\\x{ord(ch):02x}"
        if (ch < " " and ch not in keep) or "\x7f" <= ch <= "\x9f"
        else ch
        for ch in text
    )


def html_safe(value: object) -> str:
    """Return ``value`` as text escaped for HTML element content and quoted attributes.

    Every report field written into an HTML document goes through this helper, so
    ``<``, ``>``, ``&``, ``"`` and ``'`` always render as text.
    """
    return html.escape(str(value), quote=True)


# The message helpers below escape terminal control characters in ``message``: callers
# put run ids, paths, template names and exception text from files into it.


def print_error(message: str, title: str = "Error", *, console: Console = console) -> None:
    """Print an error message with red styling."""
    console.print(Panel(
        Text(terminal_safe(message), style="red"),
        title=f"[red]{title}[/red]",
        border_style="red"
    ))


def print_success(message: str, title: str = "Success", *, console: Console = console) -> None:
    """Print a success message with green styling."""
    console.print(Panel(
        Text(terminal_safe(message), style="green"),
        title=f"[green]{title}[/green]",
        border_style="green"
    ))


def print_warning(message: str, title: str = "Warning", *, console: Console = console) -> None:
    """Print a warning message with yellow styling."""
    console.print(Panel(
        Text(terminal_safe(message), style="yellow"),
        title=f"[yellow]{title}[/yellow]",
        border_style="yellow"
    ))


def print_info(message: str, title: str = "Info") -> None:
    """Print an info message with blue styling."""
    console.print(Panel(
        Text(terminal_safe(message), style="blue"),
        title=f"[blue]{title}[/blue]",
        border_style="blue"
    ))
