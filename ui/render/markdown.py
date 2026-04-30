from __future__ import annotations

import html
import re
from urllib.parse import urlsplit


FENCE_RE = re.compile(r"^```(?P<lang>[A-Za-z0-9_+-]*)\s*$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
ORDERED_RE = re.compile(r"^(?P<number>\d+)\.\s+(?P<content>.*)$")
UNORDERED_RE = re.compile(r"^[-*+]\s+(?P<content>.*)$")
TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?(\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")
INLINE_CODE_RE = re.compile(r"`([^`]+)`")
IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
DIRECT_MEDIA_EXTENSIONS = (".gif", ".jpg", ".jpeg", ".png", ".webp", ".avif")
BARE_IMAGE_URL_RE = re.compile(
    r"\bhttps?://[^\s<>()]+\.(?:gif|jpe?g|png|webp|avif)(?:\?[^\s<>()]*)?",
    re.IGNORECASE,
)
STRONG_RE = re.compile(r"\*\*(.+?)\*\*")
EM_RE = re.compile(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)")


def render_markdown(markdown_text: str) -> str:
    text = markdown_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    blocks: list[str] = []
    index = 0

    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped:
            index += 1
            continue

        fence_match = FENCE_RE.match(line)
        if fence_match:
            index, block = _consume_code_block(lines, index, fence_match.group("lang"))
            blocks.append(block)
            continue

        heading_match = HEADING_RE.match(line)
        if heading_match:
            level = len(heading_match.group(1))
            blocks.append(f"<h{level}>{_render_inline(heading_match.group(2).strip())}</h{level}>")
            index += 1
            continue

        if _is_table_start(lines, index):
            index, block = _consume_table(lines, index)
            blocks.append(block)
            continue

        if stripped.startswith(">"):
            index, block = _consume_blockquote(lines, index)
            blocks.append(block)
            continue

        if ORDERED_RE.match(line):
            index, block = _consume_list(lines, index, ordered=True)
            blocks.append(block)
            continue

        if UNORDERED_RE.match(line):
            index, block = _consume_list(lines, index, ordered=False)
            blocks.append(block)
            continue

        index, block = _consume_paragraph(lines, index)
        blocks.append(block)

    return "\n".join(blocks) if blocks else ""


def _consume_code_block(lines: list[str], start_index: int, language: str) -> tuple[int, str]:
    index = start_index + 1
    code_lines: list[str] = []
    while index < len(lines):
        if lines[index].startswith("```"):
            index += 1
            break
        code_lines.append(lines[index])
        index += 1
    code = _unescape_html_entities("\n".join(code_lines))
    language_label = html.escape(language.strip() or "text")
    escaped = html.escape(code)
    block = f"""
<div class="code-block" data-language="{language_label}">
  <div class="code-toolbar">
    <span class="code-language">{language_label}</span>
    <button class="copy-code-button" type="button">Copy</button>
  </div>
  <pre data-language="{language_label}"><code class="language-{language_label}">{escaped}</code></pre>
</div>
""".strip()
    return index, block


def _consume_blockquote(lines: list[str], start_index: int) -> tuple[int, str]:
    index = start_index
    quote_lines: list[str] = []
    while index < len(lines):
        stripped = lines[index].strip()
        if not stripped.startswith(">"):
            break
        quote_lines.append(stripped[1:].lstrip())
        index += 1
    content = _render_inline("\n".join(quote_lines)).replace("\n", "<br>")
    return index, f"<blockquote>{content}</blockquote>"


def _consume_list(lines: list[str], start_index: int, *, ordered: bool) -> tuple[int, str]:
    index = start_index
    items: list[str] = []
    pattern = ORDERED_RE if ordered else UNORDERED_RE
    start_number: int | None = None
    while index < len(lines):
        if not lines[index].strip():
            next_index = index + 1
            while next_index < len(lines) and not lines[next_index].strip():
                next_index += 1
            if next_index < len(lines) and pattern.match(lines[next_index]):
                index = next_index
                continue
            break
        match = pattern.match(lines[index])
        if not match:
            break
        if ordered and start_number is None:
            start_number = int(match.group("number"))
        items.append(f"<li>{_render_inline(match.group('content').strip())}</li>")
        index += 1
    tag = "ol" if ordered else "ul"
    if ordered and start_number not in {None, 1}:
        return index, f'<{tag} start="{start_number}">{"".join(items)}</{tag}>'
    return index, f"<{tag}>{''.join(items)}</{tag}>"


def _consume_paragraph(lines: list[str], start_index: int) -> tuple[int, str]:
    index = start_index
    parts: list[str] = []
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped:
            break
        if FENCE_RE.match(line) or HEADING_RE.match(line) or stripped.startswith(">") or ORDERED_RE.match(line) or UNORDERED_RE.match(line):
            break
        if _is_table_start(lines, index):
            break
        parts.append(line)
        index += 1
    paragraph = _render_inline("\n".join(parts)).replace("\n", "<br>")
    return index, f"<p>{paragraph}</p>"


def _is_table_start(lines: list[str], index: int) -> bool:
    if index + 1 >= len(lines):
        return False
    return "|" in lines[index] and bool(TABLE_SEPARATOR_RE.match(lines[index + 1]))


def _consume_table(lines: list[str], start_index: int) -> tuple[int, str]:
    header_cells = _split_table_row(lines[start_index])
    index = start_index + 2
    body_rows: list[list[str]] = []
    while index < len(lines):
        if "|" not in lines[index] or not lines[index].strip():
            break
        body_rows.append(_split_table_row(lines[index]))
        index += 1

    header_html = "".join(f"<th>{_render_inline(cell)}</th>" for cell in header_cells)
    body_html = "".join(
        "<tr>" + "".join(f"<td>{_render_inline(cell)}</td>" for cell in row) + "</tr>"
        for row in body_rows
    )
    table_html = f"<table><thead><tr>{header_html}</tr></thead><tbody>{body_html}</tbody></table>"
    return index, table_html


def _split_table_row(row: str) -> list[str]:
    trimmed = row.strip().strip("|")
    return [cell.strip() for cell in trimmed.split("|")]


def _render_inline(text: str) -> str:
    placeholders: list[str] = []

    def stash(raw: str) -> str:
        placeholders.append(raw)
        return f"@@INLINE{len(placeholders) - 1}@@"

    text = _unescape_html_entities(text)
    working = INLINE_CODE_RE.sub(lambda match: stash(f"<code>{html.escape(_unescape_html_entities(match.group(1)))}</code>"), text)
    escaped = html.escape(working)
    escaped = IMAGE_RE.sub(lambda match: stash(_render_image(match.group(2), match.group(1))), escaped)
    escaped = STRONG_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = EM_RE.sub(r"<em>\1</em>", escaped)
    escaped = LINK_RE.sub(
        lambda match: (
            stash(
                f'<a href="{html.escape(_unescape_html_entities(match.group(2)), quote=True)}">'
                f"{match.group(1)}</a>"
            )
        ),
        escaped,
    )
    escaped = BARE_IMAGE_URL_RE.sub(lambda match: stash(_render_image(match.group(0), "")), escaped)

    for idx, placeholder in enumerate(placeholders):
        escaped = escaped.replace(f"@@INLINE{idx}@@", placeholder)
    return escaped


def _render_image(src: str, alt: str) -> str:
    source = _unescape_html_entities(src).strip()
    if not source.lower().startswith(("http://", "https://")):
        return html.escape(source)
    if not _is_direct_media_url(source):
        return _render_image_placeholder("Image URL is not direct media", source)
    return (
        f'<img src="{html.escape(source, quote=True)}" '
        f'alt="{html.escape(_unescape_html_entities(alt), quote=True)}" '
        'loading="lazy" referrerpolicy="no-referrer">'
    )


def _unescape_html_entities(text: str) -> str:
    previous = str(text)
    for _ in range(3):
        current = html.unescape(previous)
        if current == previous:
            return current
        previous = current
    return previous


def _is_direct_media_url(source: str) -> bool:
    try:
        path = urlsplit(source).path.lower()
    except ValueError:
        return False
    return path.endswith(DIRECT_MEDIA_EXTENSIONS)


def _render_image_placeholder(reason: str, source: str) -> str:
    escaped_source = html.escape(source)
    href = html.escape(source, quote=True)
    return (
        '<span class="message-image-shell image-error">'
        f'<span class="message-image-placeholder">{html.escape(reason)}: '
        f'{escaped_source} <a href="{href}" target="_blank" rel="noreferrer">Open URL</a>'
        "</span></span>"
    )
