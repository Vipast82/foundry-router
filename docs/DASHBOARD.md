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

**The style on the router's other pages** (since v0.181.410). *On the router's other pages too*, at the end of the Style menu,
gives the colours and fonts of the style that is shown to every tab of the router's page, Automation, Setup and the Control
center. It is off until somebody switches it on. Only colours and fonts change: tables, forms and the order of a page stay. Good,
warning and bad keep their own green, yellow and red, in a light or a dark version as the style is. The page's Light and Dark
button then changes the style's version, and is switched off where a style has only one. High contrast in the Control center
stays high contrast. The switch belongs to this browser; Customize, *For every browser*, has the same one for the browsers where nobody
chose. The sign-in page, the pages for other accounts and the Foundry Client's own page stay Forge.

**A closer look** (since v0.181.408). The buttons under the title open three more pages in the same style. A click on a name
that is underlined with dots leads to the same place: a running request to its journey, a model to Engines, a tool server to
Tools. A box of the map has *Look closer*. The browser's Back button leads back, and the address of a page can be kept, for example
`/ui#Dashboard/journey/<request>`.

| Page | What it shows |
| --- | --- |
| Engines | a card for every model that runs or ran in the last 24 hours: its speed on a dial with a mark at the usual one, seats, the longest prompt beside what the model can take, how much of the prompts its service had in memory, and what it works on now. Below, one model over the last 30 minutes or 24 hours: writing speed, reading speed or time until the first word. A gap means that nothing ended or nothing was measured |
| Journey | one request from start to end on one time axis: prepared by the router, waiting, reading, writing, tools, helpers. A click on a step shows its figures. *Play* runs through it in at most 12 seconds and the slider goes to any moment. While a request runs, its journey grows |
| Tools | every tool server by the hours of the clock, stronger for more calls, with a marked corner where one failed. A click on an hour, or on the name for the whole day, shows who called, how long it took and what failed; from there a call leads to its request. Below, the reference data: how often each kind was used, and who used it last |

*Hide controls*, the H key and the minimize buttons work there too. The panels of these pages keep their place and size, and Customize
is on the dashboard only. The page buttons have a switch in Customize; with it off, a detail page still has *Back to the dashboard*.

What the router does not know is not shown: which part of a prompt was instructions, chat or a web page; for which request a
program called a tool by itself; and the memory of a graphics card. A request whose lines were cleared (Logs settings) has no journey.

**Customize** opens the settings of the layout:

| Section | What it does | Kept where |
| --- | --- | --- |
| Layouts | five ready-made ones, and your own by name: save, replace, delete. A changed one says so with "Undo my changes" | your own on the router, for every browser (at most 30); which one is shown, and changes that are not saved, in this browser |
| Spacing | roomy or compact | in the layout |
| Data to show | models, tools, reference data, and each model | in the layout |
| Top of the page and buttons | the router's menu, the title, the speed number, the motion button, the filters of the map, the minimize buttons, the Style button, the light and dark button, the page buttons, the Terminal style's moving line | in the layout |
| Panels | each on or off, its width (S, M, L, XL, or column by column) and its height (row by row, or *Fit*). Move one by dragging it (any place of it), or with its two arrows | in the layout |
| This browser | whether the H key hides and shows the controls | in this browser |
| For every browser | the page that opens first: Overview or Dashboard; the style where nobody chose one; light or dark where nobody chose | on the router |

**Moving a panel** (since v0.181.423) needs no Customize: drag it by its title bar. With a finger, press the title bar for a
moment first; a finger that moves at once scrolls the page. The panel under the pointer has a line on the side where the moved
one goes, and near the edge of the window the page scrolls along. Esc, or a drop outside the panels, leaves everything as it was. After a
drop, *Undo* at the bottom of the page puts back the whole layout as it was before, for eight seconds. The place is kept in this browser like
any other change of the layout. With the keyboard the arrows in Customize do the same. The panels of the detail pages, and all of them while
the controls are hidden, keep their place.

**The size of a panel** (since v0.181.427). Drag its right edge, its lower edge or the corner; with a finger the corner. A frame shows
the new size: 3 to 12 columns, 2 to 24 rows. Esc and *Undo* work as for moving, and a double click on an edge gives the height back to the
content. With the keyboard, Customize has the same steps as buttons. A width that would be too narrow to read in a small window takes more
columns there, and the frame does not go below that; on a phone every panel has the whole width and the height of its content, and there
is no size to set.

**No panel scrolls.** A panel is as high as its content until somebody sets a height, and panels beside each other end at the same line. It
gets higher at once when there is more to show, and lower after a minute, so that the page does not jump. A long list shows the rows that
fit whole and then, for example, *9 more*, which opens the page with all of them; where no page has them all (Services, Tokens by
persona, What just happened) the panel itself opens, and *Show fewer* shuts it. In a narrow window the map has one line of boxes below the
other, at most three in each. On the pages Engines, Journey and Tools the panel itself has the whole list: there *N more* opens it in
place, and *Show fewer* shuts it. Of a request that still runs the last steps are seen, and *N earlier* opens the others (at most the
last 200 until it ends). A row that has the keyboard's focus, and the request or step you chose, stay in sight.

**Cached share, 30 days** (since v0.181.432) is in no layout until you add it: Customize, Panels. *Show everything* leaves it out too. It asks the
history file the first question of Monitor, History: for each connection how much of what it read came from the cache, all 30 days together
and the last day, with a line from 0 to 100% by the day. A day without a figure is a gap, and a day that stands alone a dot. *2 low days* are days more than 20
points under the connection's middle day. Under it stand the connections that never reported a cache. With the history switched off, or with nothing in it yet, the
panel says so. It asks when it is shown and then every half hour, five minutes after an answer that failed, and not at all while it is off, minimized or the page is
left. A release before v0.181.432 shows a saved layout without this panel, and with the sizes of v0.181.426.

**Wide and tall windows.** A layout has two arrangements: one for a window that is wider than high, one for a window that is higher
than wide. Order, sizes, and which panels are on or minimized belong to the one that is shown; changing it leaves the other alone. Until
somebody changes the tall one, the page works it out of the wide one: the map across the top, the others in rows that fill the width.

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
`{panels: [[name, width, height]], mini, tall, gone, off, compact, wall}` and holds known names and sizes only. A height of 0 is "as high as
its content"; `tall` is `{panels, mini}`, or `null` while nobody changed it. A layout without `tall` comes from a release before v0.181.427. The
router also keeps each one in the form that those releases read, so going back keeps the layouts for wide windows.
`GET` and `POST /admin/api/dash/settings`: `{first_page, style, mode, pages}`, where `mode` is `own`, `light`, `dark` or `device` and `pages` is true for the style on the other pages too; what a `POST` leaves out stays as it is.

The detail pages are in `ui/static/dash_deep.js`. Each is an entry in `VIEWS` (its panels, what it asks for and how often) and a
drawing per panel in `BODY`; they use the variables of the style only, so a new style needs nothing for them.

## The addresses of the detail pages

All are `GET`, admin addresses like the rest, read on the second database connection, and asked only while their page is open.

| Address | Answer |
| --- | --- |
| `/admin/api/dash/engines` | `engines`: for each model of the last 24 hours its calls, the tokens asked and `kept` in memory, the longest prompt, `room` (what the model can take) and `where` it runs: `plan`, `own`, `paid` or empty |
| `/admin/api/dash/engine?model=&backend=&minutes=` | one model over 30 or 1440 minutes: `write`, `read` and `first` as a list of points, the middle answer of each, `null` where there is none; `ended` counts the answers |
| `/admin/api/dash/requests` | `ended`: the 40 requests that ended last |
| `/admin/api/dash/journey?id=` | one request: `steps` in seconds from its start, `s` its length, `live` while it runs, `end` how it ended (empty: not recorded). 404 when nothing is known of it |
| `/admin/api/dash/tools` | `servers` with 24 `hours` and `failed`, `refs` (who used each kind of reference data last, from the newest 2000 calls), `kinds` with their count, hours and last use |
| `/admin/api/dash/calls?server=&hour=` | one tool server: sums by tool and the newest 200 calls, of one hour or of all 24 |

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
learned rules and past work come from the note in each request's record. For these two it also says in how many conversations
they were: one conversation of a sprint has many calls. A server with an unusual name is left out.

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
