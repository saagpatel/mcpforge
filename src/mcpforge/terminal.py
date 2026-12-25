"""What the command line prints. Text from outside (paths, plans, messages of other programs)
can hold control characters that a terminal obeys, and brackets that Rich reads as markup."""

import logging
import re
from collections.abc import Iterable

import click
from rich.console import Console, ConsoleOptions, RenderableType
from rich.markup import escape
from rich.segment import Segment


def visible(text: str) -> str:
    """Control characters as text, so that a terminal shows them and does not obey them."""
    text = text.replace("\r\n", "\n")
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", lambda found: ascii(found[0])[1:-1], text)


def shown(text: object) -> str:
    """Text from outside, for use inside Rich markup: exactly as it is, and harmless."""
    return escape(visible(str(text)))


class Terminal(Console):
    """A Rich console that prints no control character of any text, also of text that did not
    go through `shown`. Rich's own ones, for colors and progress, come later and stay."""

    def render(
        self, renderable: RenderableType, options: ConsoleOptions | None = None
    ) -> Iterable[Segment]:
        for segment in super().render(renderable, options):
            yield segment if segment.control else segment._replace(text=visible(segment.text))


class Commands(click.Group):
    """The same for the errors that click prints."""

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
