"""What the command line prints: text from outside (paths, plans, messages of other programs)
is shown as it is. A terminal would obey control characters in it."""

import logging
import re
from collections.abc import Iterable

import click
from rich.console import Console, ConsoleOptions, RenderableType
from rich.segment import Segment
from rich.text import Text


def visible(text: str) -> str:
    """Control characters as text, except line breaks and tabs."""
    text = text.replace("\r\n", "\n")
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", lambda found: ascii(found[0])[1:-1], text)


class Terminal(Console):
    """Every text that this console prints goes through `visible`. Rich's own control
    characters, for colors and progress, are added after that. Square brackets are a
    different matter: use Rich's `escape` for text from outside inside markup."""

    def render_str(self, text: str, **options) -> Text:
        """Strings, also in tables and panels, before Rich measures them."""
        return super().render_str(visible(text), **{**options, "emoji": False})

    def render(
        self, renderable: RenderableType, options: ConsoleOptions | None = None
    ) -> Iterable[Segment]:
        """Everything, also what was no string."""
        for segment in super().render(renderable, options):
            yield segment if segment.control else segment._replace(text=visible(segment.text))


class Commands(click.Group):
    """The same for the errors that click prints."""

    def make_context(self, *args, **kwargs) -> click.Context:
        """Errors in the options of the command itself, before anything is invoked."""
        try:
            return super().make_context(*args, **kwargs)
        except click.ClickException as exc:
            exc.message = visible(exc.message)
            raise

    def invoke(self, ctx: click.Context) -> object:
        try:
            return super().invoke(ctx)
        except click.ClickException as exc:
            exc.message = visible(exc.message)
            raise


class _LogToTerminal(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        click.echo(visible(self.format(record)), err=True)


def log_to_terminal() -> None:
    """The same for warnings, which Python prints to standard error if nobody handles them."""
    logger = logging.getLogger("mcpforge")
    if not any(isinstance(handler, _LogToTerminal) for handler in logger.handlers):
        logger.addHandler(_LogToTerminal(logging.WARNING))
