# Vendored browser libraries

Served from our own origin, so the Content-Security-Policy can be
`script-src 'self'` (no CDN). Each tarball was downloaded from the npm
registry and checked against the registry's sha512 `integrity` value before
the file below was extracted.

| File | Package | Version | npm integrity (tarball) | sha256 (file) | License |
|---|---|---|---|---|---|
| `marked.umd.js` | marked (`lib/marked.umd.js`) | 18.4.5 | sha512-iabnNqolmUQPp... (verified) | f87bccdf9b1d7003932eccc61bf8c1057ffa480122c341ef2daaa6c8c2bc21b3 | MIT (`marked.LICENSE`) |
| `purify.min.js` | dompurify (`dist/purify.min.js`) | 3.5.2 | sha512-RvrJuC66vrhoj... (verified) | 4393b00a2550753ce7ea2b54034f88d9a0759242af9d28c4315823ee52aaf4f9 | Apache-2.0 or MPL-2.0 (`purify.LICENSE`) |

To update: download the new tarball, verify its `integrity`, replace the file,
update this table, and run the UI tests (`tests/test_ui.py`).
