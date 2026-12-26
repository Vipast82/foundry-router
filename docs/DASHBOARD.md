# The live dashboard

The tab **Dashboard** of the router's page (`/ui#Dashboard`, since v0.181.402): a moving map of the traffic and panels with
graphs. Everything on it comes from one answer of the router, described further down.

## The page

**The map** shows, from left to right, who asks (programs), the personas, the models and their services, and below them the
tools and the reference data they bring. Counts are of the last 24 hours; a thicker line had more. What runs now has a
thicker edge and moves. A click on a box lights everything before it and after it; a second click ends that. When there are
more boxes than fit, the busiest stay and the rest is one box, "and 34 more", with their numbers added up.

**Style** opens six styles as small pictures: Forge, Reactor, Night City, Glass, Terminal and Metro. They show the same page
and the same panels; each has its own colours, font, order of *Everything* and drawing of the map. Forge is first.
The choice belongs to this browser. *As the router says* gives it up again.
A ready-made layout that nobody changed follows the style; your own layouts stay as they are in every style. Reactor and Night
City leave the model services out of the map (the panel Services has them). In Metro the five busiest personas have a line,
from the program that asks most to the busiest model, with a branch to the busiest tool; every other way is a grey footpath.

**Light and dark** (since v0.181.405). Forge, Glass, Terminal and Metro have both; Reactor and Night City are dark only. The
button beside Style, *Dark* or *Light*, changes the style that is shown and names what the click gives. The first row of the
Style menu has every choice: *Light*, *Dark*, *Same as the device*, which follows the device while the page is open, and *As
the router says*. Each style keeps its own choice in this browser. Where nobody chose, the router's setting holds: as each
style was drawn (Metro light, the others dark), until somebody changes it. Forge is the style of the router's whole page, so there the
same button is the page's own theme button: the menu and the router's other pages, Automation and Setup too, go with it, and the
router's setting does not touch it. The control center has a theme setting of its own.

**Customize** opens the settings of the layout:

| Section | What it does | Kept where |
| --- | --- | --- |
| Layouts | five ready-made ones, and your own by name: save, replace, delete. A changed one says so with "Undo my changes" | your own on the router, for every browser (at most 30); which one is shown, and changes that are not saved, in this browser |
| Spacing | roomy or compact | in the layout |
| Data to show | models, tools, reference data, and each model | in the layout |
| Top of the page and buttons | the router's menu, the title, the speed number, the motion button, the filters of the map, the minimize buttons, the Style button, the light and dark button, the Terminal style's moving line | in the layout |
| Panels | each on or off, and its width (S, M, L, XL). Move one by dragging it, or with its two arrows | in the layout |
| This browser | whether the H key hides and shows the controls | in this browser |
| For every browser | the page that opens first: Overview or Dashboard; the style where nobody chose one; light or dark where nobody chose | on the router |

**Hiding.** *Hide controls*, or the H key, clears the top, Customize and every button, and the router's own menu; one button,
*Show controls*, stays in the corner. The minimize button of a panel puts it in a strip above the panels; a click there brings
it back to its place and width. *Show everything* undoes all hiding and keeps the order and the widths. Customize and Hide
controls have no switch of their own, so there is always a way back. While the controls are hidden, one line still appears
when a model service does not answer; the Title switch turns that off too.

**Wall screen** is a ready layout with large numbers and without controls.

**When something is missing** the panel says it: nothing runs, no data yet, or which source could not be read and since when its
figures are old. When the router does not answer, or not within ten seconds, the page says since when, keeps the last numbers, a little
faded, and stops the motion. It goes on asking, except when the router refuses the key: then *Try again* does.

The page asks every two seconds and draws at most 30 pictures a second, none while nothing moves or while the page is not in
sight. (The Terminal's line of figures runs until you pause the motion.) It loads nothing from the internet: the fonts of the styles are files of the router (`/ui/fonts/<name>`), and a browser
loads one only when its style is shown.

**The fonts** are Chakra Petch, Oxanium, Manrope, JetBrains Mono and Overpass, unchanged files from the collection
github.com/google/fonts at commit ba5b6e57f9ba58c967fbe54dafb5eaa12fcc77c9. Each is free under the SIL Open Font License 1.1;
its licence with the copyright line lies beside it (`ui/static/fonts/OFL-<font>.txt`) and is part of the package.

**A new style** is an entry in `ui/static/dash_looks.js` (its order, where the boxes stand, how the map is drawn), a block of
the same name in `ui/static/styles.css`, and its name in `STYLES` of `dash_store.py`. **A second version** of one is its word in `modes` there and a second block,
`[data-look="<name>"][data-mode="<light or dark>"]`, that sets every colour of the first; the drawing asks `C.light`. `tests/test_dash_looks_v402.py` holds
every version of every style to the same rules: text at least 4.5 to 1 and lines at least 3 to 1 on every ground, the kinds of traffic told
apart by people who see no red or no green too, no box of the map over another at any size, and a drawing for every state of the data.

`GET /admin/api/dash/layouts` answers `{layouts: [{name, layout, at}], max}`. `POST` to it saves `{name, layout}`, with
`replace: true` over one of the same name; `POST /admin/api/dash/layouts/delete` takes `{name}`. A layout is
`{panels: [[name, width, height]], mini, gone, off, compact, wall}` and holds known names and sizes only.
`GET` and `POST /admin/api/dash/settings`: `{first_page, style, mode}`, where `mode` is `own`, `light`, `dark` or `device`; what a `POST` leaves out stays as it is.

## `GET /admin/api/dash`

An admin address like the rest of `/admin/api`. One answer of at most 60 KB, kept for one second, so several open
screens cost what one costs. Nothing of it runs while nobody asks.

| Field | What it is | Where it comes from |
| --- | --- | --- |
| `requests` | the running calls: who, persona, model, phase, seconds, tokens written so far, tokens a second | memory |
| `tools_now` | the tool calls that run, and who started each (`from`) | memory |
| `models`, `tps`, `series` | every model with traffic: its speed now, its usual speed, its seats; ten minutes of speed, a point for ten seconds | the count below |
| `services` | the model services and the tool servers | the router's own checks; for a tool server the last day's calls |
| `map` | the boxes and lines of the traffic map: `nodes`, and `edges` as `[from, to, kind, count, live, last used]`, where from and to are places in `nodes` | the last 24 hours and what runs now |
| `day` | the last 24 hours: requests by the hour, tokens by persona, tools and their servers by the hour, reference data by the hour, how long the first word took and how those waits are spread | the logs: read once, then only their new rows |
| `usage`, `slots`, `queue`, `engines`, `disk`, `events` | subscription use, Studio slots, sprints, what the engines say, the router's disk, the last events | each on its own timer |
| `sources` | how old each slow figure is (`at`), what went wrong (`error`), and whether one takes long (`late`) | |

**Reference data** goes by the names of the tool servers and tools: web pages, reference books, and media that was made;
learned rules and past work come from the note in each request's record. A server with an unusual name is left out.

A list that was cut says by how much: `models_more`, `series_more` (speed lines that are not in "the others" either), and,
only when it happened, `services_more` and `slots_more`.

A figure that is not there is `null`, never 0. A source that fails keeps its last figures and says so.

**Lines of tool calls.** A tool the router runs for a persona starts at the persona. A tool that a program calls through
Foundry-MCP starts at the program: the router does not know for which of its chats. The router's own model research
has a box of its own. **Graphics memory** is in none of the figures: no engine reports it.

## Words while they are written

The router counts each piece of a streamed answer as it passes it on (`foundry_router/livecount.py`): a number in memory
per running call, and what each model wrote in each second of the last ten minutes. No text is kept and nothing is written
to disk. The unit is a token at four bytes of text, because a cloud model says its real number only at the end. An answer
asked for in one piece is counted when it is there; until then its model has no speed (`null`), unless its engine
reports one.

A speed is shown only where the stream gives one. When an answer arrives in one go, or a part of it was hidden thinking, the
time between its first and last piece says nothing about how fast it was written. A hidden part is recognised when the
server gives its number, and otherwise when more than half of the tokens never passed by. Such a call is kept with its times and
`timing_src` = `burst`, without a writing speed. The tokens over the whole call (`eff_tps`) are kept for every call.
