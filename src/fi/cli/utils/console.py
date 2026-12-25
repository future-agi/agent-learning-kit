"""Console utilities for CLI output."""

import html

from rich.console import Console
from rich.panel import Panel
from rich.text import Text

# Global console instance
console = Console()

# Code points above 0xFF that reorder, break or hide text on a terminal: the Arabic
# letter mark, zero-width space/non-joiner/joiner, LRM and RLM, the line and paragraph
# separators, the bidi embeddings and overrides, the word joiner, the bidi isolates and
# the zero-width no-break space (BOM).
_UNICODE_FORMAT_CHARS = frozenset(
    chr(code)
    for code in (
        0x061C,
        *range(0x200B, 0x2010),
        0x2028,
        0x2029,
        *range(0x202A, 0x202F),
        0x2060,
        *range(0x2066, 0x206A),
        0xFEFF,
    )
)


def terminal_safe(value: object, *, multiline: bool = True) -> str:
    """Return ``value`` as text with control and disguising characters spelled out.

    ``Text`` keeps Rich markup literal but passes ESC and other controls through to
    the terminal. This escapes C0 controls, DEL and C1 controls (0x80-0x9F) as
    ``\\xNN``. It also escapes, as ``\\uXXXX``, the code points that change how the
    text reads without being visible: the bidi marks, embeddings, overrides and
    isolates (U+061C, U+200E, U+200F, U+202A-U+202E, U+2066-U+2069), the line and
    paragraph separators (U+2028, U+2029) and the zero-width characters (U+200B-U+200D,
    U+2060, U+FEFF). When ``multiline`` is true, tab and newline are kept and CRLF
    becomes a newline; any other carriage return is escaped, and so are U+2028 and
    U+2029, since only a newline breaks a line here.
    """
    text = str(value)
    keep = ""
    if multiline:
        text = text.replace("\r\n", "\n")
        keep = "\t\n"
    return "".join(
        f"\\x{ord(ch):02x}"
        if (ch < " " and ch not in keep) or "\x7f" <= ch <= "\x9f"
        else f"\\u{ord(ch):04x}"
        if ch in _UNICODE_FORMAT_CHARS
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
