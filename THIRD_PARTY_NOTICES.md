# Third-party notices

Tsumugin itself is licensed under the BSD 3-Clause License ([LICENSE](LICENSE)). The files listed here come
from other projects and stay under their own licences.

## TopasAId

- Source: https://github.com/johnsoevans/topasaid
- Commit: e28dcffd23e526aec8b8347594ff261bf9895ef4 (2026-12-22)
- Location here: [`plugins/tsumugin/third_party/topasaid/`](plugins/tsumugin/third_party/topasaid/)
- Bundled: three workflow-convention documents (English originals), `LICENSE` and `NOTICE`
  - `topas-inp-writer/references/27-rietveld-workflow-conventions.md`
  - `topas-inp-writer/references/29-indexing-workflow-conventions.md`
  - `topas-search-match/references/search-match-conventions.md`
- Changes: a note was added at the top of each of the three documents, and references to files that are not
  bundled were given a `TOPASAID_DIR/…` prefix. Every edit, with the SHA-256 of the original and of the
  bundled version, is recorded in `UPSTREAM.toml` next to them. The rule texts themselves are unchanged.
- Not bundled: the files derived from the TOPAS Technical Reference Manual (not covered by the MIT License,
  see the notice below), the CIF files, the scripts, and everything else in the repository.

These documents are part of the Claude Code plugin in this repository. They are not in the Python packages
(wheel, sdist).

### LICENSE

```text
MIT License

Copyright (c) 2026 TopasAId contributors and Durham University

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### NOTICE (as distributed upstream; it describes the whole upstream repository)

```text
topasAid
Copyright (c) 2026 Durham University (contributions of John S.O. Evans
and Oliver J. Wagstaff) and Alan A. Coelho

Original code and documentation are licensed under the MIT License (see LICENSE).

The files in references/ derived from the TOPAS Technical Reference Manual
remain Copyright (c) Alan A. Coelho and are included with permission. They are
not covered by the MIT License.

CIF files in test_examples/ marked "ICSD-for-WWW" are Copyright FIZ-Karlsruhe.

scripts/topasaid_plotter_assets/ in topas-inp-writer includes Bootstrap 5.3.6 and Bootstrap
Icons 1.11.3, Copyright (c) The Bootstrap Authors, licensed under the MIT License.
```
