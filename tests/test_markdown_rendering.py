from __future__ import annotations

import unittest
from pathlib import Path

from ui.render.markdown import render_markdown


class MarkdownRenderingTests(unittest.TestCase):
    def test_markdown_image_renders_as_image(self) -> None:
        html = render_markdown("![surprised](https://example.com/meme.gif)")

        self.assertIn("<img ", html)
        self.assertIn('src="https://example.com/meme.gif"', html)
        self.assertIn('alt="surprised"', html)
        self.assertIn('loading="lazy"', html)
        self.assertNotIn("<a href=", html)

    def test_bare_direct_image_url_renders_as_image(self) -> None:
        html = render_markdown("https://cdn.example.com/reaction.webp?size=small")

        self.assertIn("<img ", html)
        self.assertIn('src="https://cdn.example.com/reaction.webp?size=small"', html)
        self.assertIn('alt=""', html)

    def test_image_markdown_to_page_url_renders_debug_placeholder(self) -> None:
        html = render_markdown(
            "![same picture](https://imgflip.com/memegenerator/Theyre-The-Same-Picture)"
        )

        self.assertIn("message-image-shell image-error", html)
        self.assertIn("Image URL is not direct media", html)
        self.assertIn("https://imgflip.com/memegenerator/Theyre-The-Same-Picture", html)
        self.assertNotIn("<img ", html)

    def test_regular_link_to_image_file_stays_link(self) -> None:
        html = render_markdown("[reaction](https://example.com/meme.jpg)")

        self.assertIn('<a href="https://example.com/meme.jpg">reaction</a>', html)
        self.assertNotIn("<img ", html)

    def test_image_attributes_are_escaped(self) -> None:
        html = render_markdown(
            '![a "quote" & tag](https://example.com/meme.png?x=1&y=2)'
        )

        self.assertIn('alt="a &quot;quote&quot; &amp; tag"', html)
        self.assertIn('src="https://example.com/meme.png?x=1&amp;y=2"', html)

    def test_text_entities_are_decoded_before_display_escape(self) -> None:
        html = render_markdown("I can&#39;t find &amp; fix &lt;this&gt;")

        self.assertIn("I can&#x27;t find &amp; fix &lt;this&gt;", html)
        self.assertNotIn("&amp;#39;", html)
        self.assertNotIn("&amp;amp;", html)
        self.assertNotIn("&amp;lt;", html)

    def test_double_escaped_text_entities_are_decoded_before_display_escape(self) -> None:
        html = render_markdown("I can&amp;#39;t find &amp;amp; fix &amp;lt;this&amp;gt;")

        self.assertIn("I can&#x27;t find &amp; fix &lt;this&gt;", html)
        self.assertNotIn("&amp;#39;", html)
        self.assertNotIn("&amp;amp;", html)
        self.assertNotIn("&amp;lt;", html)

    def test_qt_transcript_csp_allows_remote_images(self) -> None:
        template = Path("ui/render/chat_template.html").read_text(encoding="utf-8")

        self.assertIn("img-src", template)
        self.assertIn("https:", template)


if __name__ == "__main__":
    unittest.main()
