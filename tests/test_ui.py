"""Static checks that keep the UI compatible with a strict CSP and XSS-safe."""

import re
from pathlib import Path

UI = Path(__file__).resolve().parent.parent / "ui"


def test_no_inline_handlers_or_inline_scripts():
    html = (UI / "index.html").read_text()
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)  # onclick=, onerror= ...
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html)  # every script has a src
    assert "style=" not in html


def test_no_third_party_scripts():
    html = (UI / "index.html").read_text()
    sources = re.findall(r'<script[^>]*\bsrc="([^"]+)"', html)
    assert sources and all(src.startswith("/") for src in sources)


def test_model_output_is_sanitised_before_it_becomes_html():
    js = (UI / "app.js").read_text()
    assignments = re.findall(r"\.innerHTML\s*=\s*(.+)", js)
    assert assignments, "renderMarkdown should set innerHTML"
    assert all(a.strip().startswith("DOMPurify.sanitize(") for a in assignments)
    assert "textContent = markdown" in js  # the fallback when the libraries are missing


def test_vendored_libraries_are_present():
    assert (UI / "vendor" / "purify.min.js").stat().st_size > 10_000
    assert (UI / "vendor" / "marked.umd.js").stat().st_size > 10_000
    assert "DOMPurify" in (UI / "vendor" / "purify.min.js").read_text()[:2000]
