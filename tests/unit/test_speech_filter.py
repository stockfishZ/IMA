"""Dual-channel speech filter: only crisp conversational prose reaches TTS."""

from __future__ import annotations

import pytest

from ima.audio.speech_filter import filter_for_speech


def test_empty_and_whitespace_inputs_return_empty_string():
    assert filter_for_speech("") == ""
    assert filter_for_speech("   \n\n\t ") == ""


def test_plain_prose_is_preserved_verbatim():
    text = "Bumping R2 to 47k lowers the cutoff. That is a good trade."
    assert filter_for_speech(text) == text


def test_fenced_code_block_is_removed_but_surrounding_prose_kept():
    md = (
        "Here is the change you need.\n\n"
        "```spice\n.param R2=47k\n.ac dec 100 1 1meg\n```\n\n"
        "After that, rerun the simulation."
    )
    out = filter_for_speech(md)
    assert out == "Here is the change you need. After that, rerun the simulation."
    assert ".param" not in out
    assert "```" not in out


def test_tilde_fence_and_unclosed_fence_are_removed():
    assert filter_for_speech("Intro.\n~~~\nsecret = 1\n~~~\nOutro.") == "Intro. Outro."
    out = filter_for_speech("Intro.\n```python\nprint('never spoken')\n")
    assert out == "Intro."


def test_bare_spice_directive_lines_are_removed():
    md = "Set the sweep like this.\n.param R2=47k\n.AC dec 10 1 100k\n.tran 5m\nThen probe the output."
    out = filter_for_speech(md)
    assert out == "Set the sweep like this. Then probe the output."


def test_inline_spice_and_complex_code_spans_are_removed():
    out = filter_for_speech("Add `.param R2=47k` to the schematic and run `ac dec 100 1 1meg` once.")
    assert out == "Add to the schematic and run once."


def test_short_inline_identifiers_keep_their_words_without_backticks():
    out = filter_for_speech("Change `R2` to `47k` and check `LM2596`.")
    assert out == "Change R2 to 47k and check LM2596."
    assert "`" not in out


def test_urls_and_markdown_links():
    md = (
        "See [the datasheet](https://www.ti.com/lit/ds/lm2596.pdf) and also "
        "https://www.digikey.com/en/products/detail/abc?x=1 for stock. Visit www.mouser.com too."
    )
    out = filter_for_speech(md)
    assert "http" not in out and "www." not in out and "digikey" not in out
    assert out.startswith("See the datasheet and also")
    assert "for stock." in out


def test_images_are_dropped_entirely():
    assert filter_for_speech("Look here ![schematic](https://x.io/a.png) for context.") == "Look here for context."


def test_markdown_tables_are_removed():
    md = (
        "Compare the options.\n\n"
        "| Part | Value |\n"
        "| :--- | ---: |\n"
        "| R2 | 47k |\n\n"
        "The larger resistor wins."
    )
    out = filter_for_speech(md)
    assert out == "Compare the options. The larger resistor wins."
    assert "|" not in out


def test_headings_lose_hashes_but_become_spoken_sentences():
    out = filter_for_speech("# Result\nThe cutoff drops.\n\n### Next steps\nRerun it.")
    assert out == "Result. The cutoff drops. Next steps. Rerun it."
    assert "#" not in out


def test_arrow_is_spoken_as_to():
    out = filter_for_speech("Bumping R2 to 47k drops the cutoff from 159 Hz → 33.9 Hz.")
    assert out == "Bumping R2 to 47k drops the cutoff from 159 Hz to 33.9 Hz."
    assert "->" not in filter_for_speech("Move A -> B now.")
    assert filter_for_speech("Move A -> B now.") == "Move A to B now."


def test_emphasis_lists_and_quotes_are_flattened():
    md = "**Important:** use _caution_.\n- first item\n- second item\n1. third item\n> quoted words"
    out = filter_for_speech(md)
    assert out == "Important: use caution. first item. second item. third item. quoted words."
    for marker in ("**", "_caution_", "- ", "> "):
        assert marker not in out


def test_horizontal_rules_and_html_tags_are_removed():
    out = filter_for_speech("Top.\n\n---\n\n<b>Bottom</b>.")
    assert out == "Top. Bottom."


def test_whitespace_is_collapsed():
    out = filter_for_speech("One   two\n\n\n\nthree\t four.")
    assert out == "One two three four."


def test_input_that_is_only_code_returns_empty_string():
    assert filter_for_speech("```\n.param R2=47k\n```") == ""


def test_original_markdown_string_is_not_mutated():
    md = "# T\n```\ncode\n```\nbody"
    before = md
    filter_for_speech(md)
    assert md == before


@pytest.mark.parametrize(
    "line",
    [".param C1=100n", ".ac dec 100 1 1meg", ".tran 10m", ".model D1N4148 D(Is=2.5n)", ".end", ".include lm2596.lib"],
)
def test_each_spice_directive_variant_is_stripped(line: str):
    assert filter_for_speech(f"Before.\n{line}\nAfter.") == "Before. After."


def test_single_line_fenced_block_and_generics_preserved():
    md = "Before.\n```inline```\nUse `Vec<String>` and keep Vgs<Vth and Id>0 intact."
    out = filter_for_speech(md)
    assert "Before." in out
    assert "Vgs<Vth and Id>0" in out


def test_latex_math_is_verbalized_and_currency_preserved():
    shot = r"Right there on the right rail — the load resistor is locked in at $48\,\Omega$."
    out = filter_for_speech(shot)
    assert "48 ohms" in out
    assert "$" not in out and "\\" not in out and "Omega" not in out

    assert filter_for_speech(r"Single ohm is $1\,\Omega$ and divider is $R_1 = 10\,\text{k}\Omega$.") == (
        "Single ohm is 1 ohm and divider is R1 equals 10 kilohms."
    )
    assert filter_for_speech(r"Cap is $10\,\mu\text{F}$ at $25^\circ\text{C}$.") == (
        "Cap is 10 microfarads at 25 degrees Celsius."
    )
    assert filter_for_speech(r"Root $\sqrt{2}$ and ratio $\frac{1}{2\pi R_1 C_1}$.") == (
        "Root square root of 2 and ratio 1 over 2 pi R1 C1."
    )
    assert filter_for_speech(r"Inline \(x^2 + y^2\) and display \[I = V/R\].") == (
        "Inline x squared plus y squared and display I equals V/R."
    )
    assert filter_for_speech(r"$$V_{out} = V_{in} \cdot \frac{R_2}{R_1 + R_2}$$") == (
        "Vout equals Vin times R2 over R1 plus R2."
    )
    # Currency and escaped dollar stay intact
    assert filter_for_speech("Costs $5 and $10, or $19.99.") == "Costs $5 and $10, or $19.99."
    assert filter_for_speech(r"Pay \$48 today.") == "Pay $48 today."
    # Stray markup and trailing unclosed math openers stripped cleanly
    assert filter_for_speech("Check *this* $$ now $$") == "Check this now"
    assert filter_for_speech(r"Trailing opener \[") == "Trailing opener"
    assert filter_for_speech("Trailing dollar $") == "Trailing dollar"
