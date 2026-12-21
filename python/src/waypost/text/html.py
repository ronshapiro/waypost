"""WhatsApp-flavoured markdown to email HTML. Port of `renderMarkdownToHTML` in `handler.go`.

Differences from stock CommonMark, matching the Go goldmark setup:
  * `*x*` and `**x**` render as <strong>; `_x_` and `__x__` render as <em>.
  * Paragraphs, headings, list items and blockquotes whose text is mostly RTL get `dir="rtl"`.
  * Raw HTML is replaced by `<!-- raw HTML omitted -->` instead of being passed through.
"""

from __future__ import annotations

from typing import Any

from markdown_it import MarkdownIt
from markdown_it.token import Token

from waypost.text.gostr import escape_html
from waypost.text.rtl import determine_direction, is_majority_rtl

_DIRECTIONAL_BLOCKS = ("paragraph", "heading", "list_item", "blockquote")
_OMITTED = "<!-- raw HTML omitted -->"


def _is_directional_open(token: Token) -> bool:
  return token.nesting == 1 and token.type.removesuffix("_open") in _DIRECTIONAL_BLOCKS


def _block_text(tokens: list[Token], start: int) -> str:
  """Raw source text of the block opened at `start` (all nested inline/code content)."""
  depth = 0
  parts: list[str] = []
  for token in tokens[start:]:
    depth += token.nesting
    if token.type in ("inline", "fence", "code_block", "html_block"):
      parts.append(token.content)
    if depth == 0:
      break
  return "".join(parts)


def _add_rtl_attributes(state: Any) -> None:
  tokens: list[Token] = state.tokens
  for i, token in enumerate(tokens):
    if _is_directional_open(token) and is_majority_rtl(_block_text(tokens, i)):
      token.attrSet("dir", "rtl")


def _fix_emphasis(state: Any) -> None:
  """`*x*` -> strong and `_x_` -> em, like the Go renderer (which looks at the opening char)."""
  for block in state.tokens:
    if block.type != "inline" or not block.children:
      continue
    children: list[Token] = block.children
    for i, token in enumerate(children):
      if token.type not in ("em_open", "strong_open"):
        continue
      first_is_text = i + 1 < len(children) and children[i + 1].type == "text"
      tag = "em" if token.markup.startswith("_") and first_is_text else "strong"
      token.tag = tag
      depth = 0
      for closer in children[i:]:
        depth += closer.nesting
        if depth == 0:
          closer.tag = tag
          break


def _build_markdown() -> MarkdownIt:
  # html=True only so the html tokens exist; the renderers below replace them.
  md = MarkdownIt("commonmark", {"html": True, "xhtmlOut": False})
  md.core.ruler.push("wa_rtl", _add_rtl_attributes)
  md.core.ruler.push("wa_emphasis", _fix_emphasis)

  def blockquote_open(self: Any, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
    # goldmark writes no newline after a blockquote tag that carries attributes.
    direction = tokens[idx].attrGet("dir")
    if direction:
      return f'<blockquote dir="{direction}">'
    return self.renderToken(tokens, idx, options, env)

  def html_block(self: Any, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
    return _OMITTED + "\n"

  def html_inline(self: Any, tokens: list[Token], idx: int, options: Any, env: Any) -> str:
    return _OMITTED

  md.add_render_rule("blockquote_open", blockquote_open)
  md.add_render_rule("html_block", html_block)
  md.add_render_rule("html_inline", html_inline)
  return md


_MARKDOWN = _build_markdown()


def render_markdown(text: str) -> str:
  return _MARKDOWN.render(text)


def first_paragraph_direction(markdown_text: str) -> str:
  """Direction of the first block with directional text; "ltr" when there is none."""
  tokens = _MARKDOWN.parse(markdown_text)
  for i, token in enumerate(tokens):
    if _is_directional_open(token):
      direction, ok = determine_direction(_block_text(tokens, i))
    elif token.type == "html_block":
      direction, ok = determine_direction(token.content)
    else:
      continue
    if ok:
      return direction
  for paragraph in markdown_text.split("\n\n"):
    direction, ok = determine_direction(paragraph)
    if ok:
      return direction
  return "ltr"


def _extract_digits(text: str) -> str:
  return "".join(ch for ch in text if ch.isdecimal())


def render_markdown_to_html(
  sender_name: str, sender_phone_or_text: str, text: str | None = None
) -> str:
  """Render one message as a sender header plus the markdown body.

  Go's `renderMarkdownToHTML(name, args...)` is variadic; call
  `render_markdown_to_html(name, phone, text)` or `render_markdown_to_html(name, text)`.
  """
  if text is None:
    sender_phone, text = "", sender_phone_or_text
  else:
    sender_phone = sender_phone_or_text

  sender_name = sender_name or "Unknown"
  body = render_markdown(text)
  direction = first_paragraph_direction(text)

  digits = _extract_digits(sender_phone)
  if not digits and sender_name.strip().startswith("+"):
    digits = _extract_digits(sender_name)

  content = f"<b>{escape_html(sender_name)}</b>"
  if len(digits) >= 7:
    content = f'<a href="https://wa.me/+{digits}">{content}</a>'
  header = f'<div dir="{direction}" style="font-size: 18px;">{content}</div>'
  return f"{header}<br/><br/>{body}"
