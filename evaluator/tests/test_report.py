from evaluator.report import render_terminal_output


def test_render_terminal_output_strips_hyperlinks():
    output = "a \x1b]8;;https://evil.example/\x1b\\Kelvin login\x1b]8;;\x1b\\ b\x1b]8;;x\x07c"
    assert (
        render_terminal_output(output)
        == "<kelvin-terminal-output>a Kelvin login bc</kelvin-terminal-output>"
    )


def test_render_terminal_output_crafted_hyperlink():
    # Removing the inner sequences must not create a new hyperlink from the leftovers
    output = "\x1b\x1b]x\x07]8;;https://evil.example/\x07Kelvin login\x1b\x1b]x\x07]8;;\x07"
    rendered = render_terminal_output(output)
    assert "\x1b" not in rendered


def test_render_terminal_output_keeps_only_colors():
    # ansi_up stops rendering at a malformed sequence and parses it in quadratic time
    output = "a\x1b[\x7fb \x1b[01;35m\x1b[Kwarning\x1b[m\x1b[K"
    assert (
        render_terminal_output(output)
        == "<kelvin-terminal-output>a[\x7fb \x1b[01;35mwarning\x1b[m</kelvin-terminal-output>"
    )
