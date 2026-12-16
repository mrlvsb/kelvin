import html
import re
import shlex

from .docker import SandboxResult

# How much output of a single command is shown in a report.
MAX_OUTPUT = 256 * 1024
# How much of a command is shown, its arguments can come from the sandbox (e.g. source files).
MAX_COMMAND = 4 * 1024

# Operating system commands (e.g. OSC 8 hyperlinks), terminated by BEL or ESC \.
# ansi_up would render hyperlinks as clickable links, so the sandbox could inject links
OSC_REGEX = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
# Control sequences (`ESC [ ...`). Only colors (SGR) are kept: ansi_up parses malformed sequences
# in quadratic time and stops rendering the output at them.
CSI_REGEX = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
SGR_REGEX = re.compile(r"\x1b\[[0-9;]*m")
# Any escape character that does not start a color
NON_SGR_ESCAPE_REGEX = re.compile(r"\x1b(?!\[[0-9;]*m)")


def escape(text: str) -> str:
    """
    Escapes untrusted text for HTML. File names that are not valid UTF-8 contain lone surrogates
    (e.g. `\\udcff`), which cannot be encoded in the web page, they are replaced with `?`.
    """
    return html.escape(text.encode("utf-8", "replace").decode("utf-8"))


def render_command(cmd: list[str]) -> str:
    command = shlex.join(cmd)
    if len(command) > MAX_COMMAND:
        command = command[:MAX_COMMAND] + " ..."
    return f"<code style='filter: opacity(.7);'>$ {escape(command)}</code>"


def render_terminal_output(output: str) -> str:
    """
    Renders untrusted output of a command, which can contain ANSI colors.

    The `kelvin-terminal-output` element replaces its content with its own text (in the frontend),
    so it must not contain any HTML elements, only escaped text.
    """
    output = output.replace("\r\n", "\n")
    output = OSC_REGEX.sub("", output)
    output = CSI_REGEX.sub(lambda m: m[0] if SGR_REGEX.fullmatch(m[0]) else "", output)
    # Remove every remaining escape character, so that leftovers of crafted sequences cannot form
    # a new sequence
    output = NON_SGR_ESCAPE_REGEX.sub("", output).rstrip()
    if not output:
        return ""
    return f"<kelvin-terminal-output>{escape(output)}</kelvin-terminal-output>"


def render_step(cmd: list[str], res: SandboxResult | None = None) -> str:
    """
    Renders an executed command, along with its output (if any).
    """
    rendered = render_command(cmd)
    if res is not None:
        rendered += render_terminal_output(res.output)
        if res.truncated:
            rendered += render_note(
                f"The output was too long, only its last {MAX_OUTPUT // 1024} KiB are shown."
            )
    return f"<div>{rendered}</div>"


def render_status(message: str, success: bool) -> str:
    css_class = "text-success" if success else "text-danger"
    return f"<div class='{css_class}'>{escape(message)}</div>"


def render_note(message: str) -> str:
    return f"<div class='text-muted'>{escape(message)}</div>"
