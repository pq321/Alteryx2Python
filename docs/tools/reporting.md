# Reporting Tools

## Local conversion

- Report Text supports scoped RTF text styles and foreground colors. Basic Table, vertical Layout (per record, group, or run), and supported Legacy Charts pass structured fragments between tools.
- Legacy Chart supports bounded Pie, Column, Bar, Line, Stacked, and Area configurations. A separate legend is available as the `Legend` field. Rendering is deterministic; it does not reproduce Designer's output pixel-for-pixel.
- HTML Render and Email accept tables, text, embedded PNG charts, and literal HTML. XLSX Render accepts only Basic table fragments. PDF Render accepts tables, styled text, and PNGs; it paginates tables and scales large images to the printable area.
- Install the `local` extra for Pillow chart rendering and ReportLab PDF rendering. Workflows that do not use those features do not import the optional libraries.

## Deferred

- PDF rejects literal HTML, page headers and footers, section breaks, and characters unavailable in its standard fonts. Use HTML when those report features are required.
- DOCX and standalone PNG Render, maps, general Report Image, and interactive Plotly rendering remain out of scope.
- Exact Alteryx report-snippet binary formats remain out of scope for the Python baseline.
