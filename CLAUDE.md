# CLAUDE.md

## UI style: the Strategy Panel look

Every page, dashboard, viewer or tool UI built for this repo, including throwaway apps under
`private/research/`, follows the Strategy Panel's look. Its source of truth is:
- `src/atjte/panel/theme.py`: GREEN / RED / AMBER / DIM and the number helpers
- `src/atjte/panel/app.py` (`CSS`): the Textual screens
- `src/atjte/panel/web_templates/app_index.html` and `web_static/panel_chart.js`: the browser side and the charts

For browser pages, link the shared stylesheet `private/research/_shared/atj.css` rather than writing a new
palette. It mirrors the panel. If the panel's colours change, update it to match.
The panel serves an identical copy at `src/atjte/panel/web_static/atj.css` (the web panel, `/web`, links it);
change both together (`tests/test_panel_webapp.py` checks they are the same).

**Palette**
| Role | Colour |
|---|---|
| Page and pane background | `#1a1a1a` |
| Top bar | `#303030` |
| Fields, grid lines, scrollbar track | `#262626` |
| Dividers | `#333333` |
| Pane border | `#555555` |
| Primary text | `#ededed` |
| Table cells | `#d4d4d4` |
| Pane titles, axis labels | `#b3b3b3` |
| Headers, notes | `#9e9e9e` |
| Disabled, empty | `#6b6b6b` |
| Accent green: positive, live, focus, titles | `#00ffc2` |
| Selected / on / primary button background | `#11463a` |
| Scrollbar thumb, bars | `#00a37c` |
| Red: negative, errors | `#ff6b6b` |
| Amber: warnings, stale, second series | `#fbbf24` |
| Candles | up `#4f8a7c`, down `#8a4f4f` |

**Type**: `"Roboto Mono", Consolas, monospace`, 12px (charts 11px), with tabular numbers.

**Layout**
- A `#303030` top bar holds the page name and nav on the left, and **"ATJ Research"** in bold green on the right.
- Pages with several views use **tabs** in the top bar, after the page name (`.tabs` in `atj.css`): dim names,
  and the open tab bold green with a 2px green underline. The open tab is kept in the URL hash.
- Under the top bar, one strip of live figures and controls.
- Content sits in **panes**: a 1px `#555555` rounded border, with the title set into the top border in `#b3b3b3`.
  The border and title turn green when the pane is focused or active.
- Do not use cards with fills, shadows or uppercase headings.

**Tables**
- Headers are `#9e9e9e`, weight 400, with a `#333333` rule underneath.
- Numbers are right-aligned and labels left-aligned.
- Excluded or inactive rows use the dim colour.
- A total row has a `#555555` top rule and bold text.

**Numbers**
- A missing value is `—` (em dash). A minus sign is `−` (U+2212).
- Signed values show `+`/`−`, green when ≥ 0 and red when < 0.
- Ages read `12s`, `5 min`, `1.5 h`, `2.0 d`.

**Controls**
- Buttons are `#11463a` with bold green text. Danger buttons are `#6b1f1f` with `#ffd6d6` text.
- Choices are segmented controls: the options are joined, and the chosen one is filled `#11463a` with green text.
- Inputs are `#262626` and turn `#11463a` on focus.

**Charts**
- Background `#1a1a1a`, grid `#262626`, axis text `#b3b3b3`, borders `#555555`, price scale on the right.
- The first series is green and the second amber. Further series take `--s3…--s10` from `atj.css`.
- A zero line or band is dashed `#555555`.

**Status**: a dot that is green when live and red when down. Stale values are amber.
