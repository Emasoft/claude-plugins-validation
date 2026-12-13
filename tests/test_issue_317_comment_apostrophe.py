r"""Issue #317: an apostrophe inside a comment is not an unclosed string.

Found by a two-tree validator run over llm-externalizer: the lexer-doubt guard
judged every file with a doc comment such as ``the machine's RAM`` doubtful, so
three clearable rows (governor/controller.ts, local-decider.ts) were reported as
CRITICAL again. A real unclosed quote in CODE must still be doubt.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _skillaudit_typescript_context import _lexer_may_misread_strings  # noqa: E402


def test_apostrophe_in_a_doc_comment_is_not_doubt() -> None:
    src = "/** This machine's RAM, for the load projection. */\nconst a = 1;\n"
    assert _lexer_may_misread_strings(src) is False


def test_apostrophe_in_a_line_comment_and_a_block_comment_is_not_doubt() -> None:
    src = "const a = 1; // it's fine\n/*\n * the user's \"quoted\" `text`\n */\nconst b = 2;\n"
    assert _lexer_may_misread_strings(src) is False


def test_an_unclosed_quote_in_code_is_still_doubt() -> None:
    assert _lexer_may_misread_strings("const a = 'unclosed;\nconst b = 2;\n") is True


def test_an_unterminated_template_literal_is_still_doubt() -> None:
    assert _lexer_may_misread_strings("const a = `never closed;\n") is True


def test_slashes_inside_strings_templates_and_regexes_are_not_read_as_comments() -> None:
    # The mask trusts the lexer's comment tokens, so a `//` inside a string, a template
    # or a regex must not be taken for a comment start. Each source is lexed as code.
    assert _lexer_may_misread_strings("const u = \"http://x'\";\nconst b = 1;\n") is False
    assert _lexer_may_misread_strings("const u = `a // it's`;\nconst b = 1;\n") is False
    assert _lexer_may_misread_strings("if (/a\\/\\/b/.test(x)) y();\n") is False


def test_a_real_unclosed_quote_after_a_comment_is_still_doubt() -> None:
    assert _lexer_may_misread_strings("// ok\nconst a = 'oops;\n") is True
