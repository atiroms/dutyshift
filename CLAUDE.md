# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What this project is

`dutyshift` automates the monthly build of an on-call duty roster for hospital doctors. It
collects doctor availability through a survey: a web app with one personal page per doctor (the
default) or a Google Form. It then solves a two-stage mixed-integer linear program (PuLP/CBC) to
decide who works which shift, publishes the result to a shared Google Calendar, and handles
post-publication shift-swap requests. It's operated once a month via `python main.py`, not a
deployed service. That entry point opens a `PyQt5` desktop window: the target month and a
progress panel on top, one tab per pipeline stage below.

For a deep-dive (each tab in detail, the survey web app's architecture and security model, data
model, MILP formulation, Drive layout and CSV conventions, known issues), see
[docs/PROJECT_OVERVIEW.md](docs/PROJECT_OVERVIEW.md). Keep it in step when behaviour changes.

## Scope: ignore `arch/`, `refs/`, and `test/`

`arch/` and `refs/` contain archived, obsolete notebooks and reference material (old per-season
scheduling notebooks, superseded docs). `test/` (`test01.py` … `test19.py`) is 19 undocumented,
ad hoc developer scratch scripts, not a maintained automated test suite (see Testing below). Do
not read, edit, or base new work on files in these directories unless the user explicitly asks
about archived history or these scripts specifically — a refactor elsewhere in `script/` is not
expected to keep `test/` in sync.

## Tech stack

Python, plus the survey web app's Google Apps Script and HTML/JS in `gas/` (see the `gas/`
bullet below). Python dependencies are pinned in `requirements.txt` (`pip install -r requirements.txt`)
— pinned to the versions this codebase is developed and tested against (Python 3.8.13); re-pin
deliberately, don't let installs silently drift. Core libraries actually imported by the code:
- `pulp`, `ortoolpy` — the MILP optimizer (PuLP modeling + CBC solver)
- `jpholiday` — Japanese national-holiday lookup, used only to default the "Ask"
  tab's Holidays calendar (and by `gas/preview.py`'s sample data). Pinned to `0.1.10` (not the current `1.0.x` line, which requires
  Python 3.9+ and breaks import on this codebase's pinned Python 3.8.13).
- `pandas`, `numpy` — all data handling
- `google-api-python-client`, `google-auth-oauthlib` — Google Forms/Drive/Calendar/Sheets/Gmail
  APIs. Drive is also the **data store**: doctor roster, per-month CSVs and JSON files, and the
  survey itself all live in a `dutyshift` Drive folder, accessed directly via the API
  (`script/drive_io.py`) — there is no local file mirror. Sheets is used to read the doctor
  roster `config/member` (a native Google Sheet with one tab per month, plus the `weekly` tab)
  and to duplicate a tab
  within it without disturbing its other tabs/formatting (`script/drive_io.py::read_gsheet`/
  `copy_gsheet_tab`). Gmail is used only to create **drafts** (never sent) of the pipeline's four
  notification emails: survey announcement, reminder, provisional roster and final roster. See
  `script/form.py::prepare_form`, `script/collect.py::draft_reminder` (with the web app, both
  draft one personal email per doctor via `script/webform.py::draft_personal_emails`), and
  `script/notify.py::draft_dropin_notification`/`draft_fixed_notification` (one Bcc'd
  draft each, via `_draft_notification`).
- Survey web app (`gas/`, no Python dependency): Google Apps Script (`Code.gs`), deployed by
  hand, serves as a JSON API. Doctors open a static copy of its page on GitHub Pages
  (`web/index.html`, built by `gas/build_page.py`, deployed by `.github/workflows/pages.yml` on
  a push to `main`). The script and Python share only Drive files. The same page takes
  the availability survey and, once the roster is out, swap requests (変更申請). See
  `gas/README.md`.
- `PyQt5` — the GUI layer (`script/gui.py`), a plain desktop app with no notebook/kernel
  involved. Every pipeline call (Google API round-trips, the MILP solve) can take a while, so
  each button click runs its work on a background `QThread` (`_Worker`/`_run_async` in
  `script/gui.py`) instead of the GUI thread; anything a worker needs from a widget is captured
  into a plain value *before* dispatch, and anything its result needs to write back to a widget
  happens in an `on_success` callback marshaled back onto the GUI thread — Qt widgets may only
  be touched from the thread that owns them. `build_app` also signs in to Google once, right
  when the window opens (`_start_google_signin`, same background-thread pattern), requesting the
  union of every scope any stage needs (`drive_io.SCOPE_ALL`) so no individual tab's own Google
  call ever has to trigger — or block on — its own separate sign-in; a browser window opens only
  the very first time a machine ever authenticates (or after that grant is revoked) — every run
  after that authenticates silently off the cached local `token.json`. See
  `script/drive_io.py::get_credentials`/`SCOPE_ALL`.

## How it runs

`main.py` is the entry point: `python main.py` opens the `PyQt5` window directly (`script/gui.py::AppState` + `build_app(state)`), no notebook/kernel involved.

On a Mac it can also be opened as an app: `python tools/build_mac_app.py` puts `dutyshift.app` in
`~/Applications` and a link on the Desktop. The app only launches this repo's `main.py` with the
Python environment that built it, so code changes need no rebuild; moving the repo or changing the
environment does. It has no terminal: output goes to `~/Library/Logs/dutyshift.log` (latest run only).

`build_app` (`script/gui.py`) combines every stage into one window, all labels in Japanese. On
top: the target month (defaults to next month, the one being prepared) and a **progress panel**
(`script/progress.py::month_status`) — each stage of that month done / to do now / not yet, what
to do next, and warnings (e.g. a roster change not yet on the sheet or calendar); clicking a
stage opens its tab. It refreshes on start-up, on a month change and after every action. Below,
one tab per stage, each a plain `_panel()` with its buttons, a 実行中/完了/失敗 status pill and its
live output log (hidden while empty). The look follows the doctors' page (`script/theme.py`); panels
carry no how-to paragraphs, only a "?" with a tooltip (`_help`). Every action that reaches outside the app (publishing the survey, closing it,
publishing to the calendar, applying swaps, re-optimizing after the provisional roster went out)
asks for confirmation first (`_confirm`):
1. **名簿** — `script/roster.py::prepare_roster`: creates the month's `config/member` tab from the
   nearest prior month if missing (`script/helper.py::ensure_member_sheet`, never overwrites),
   then checks it: who the survey will ask and in which section, weekly-schedule rows, emails.
   The roster is edited on Drive between checks. **Ask requires this tab to exist** — it no
   longer copies the roster forward itself, which used to leave no moment to fix it first.
2. **調査 (Ask)** — `script/form.py::prepare_form`, builds the availability survey in one of two
   modes picked by a radio toggle on the tab (`mode='webapp'`, the default, or
   `mode='form'`). **Web app**: writes `dutyshift/result/<year>/<month>/webform.json` (dates,
   duties, which section and duties each doctor answers — `ect_subleader` doctors get ECT slots on
   top of their section's — and each doctor's starting answer — slots their
   admin-kept weekly schedule, the `weekly` tab of `config/member`, rules out start as 不可,
   everything else 可; doctors only correct that calendar and mark 希望) and registers the
   month in `dutyshift/config/webform_index.json` (every doctor's permanent access token — one
   URL per doctor for good, the page has a month switcher — plus every published month; only the
   newest is open for answers, and only until it's closed, earlier ones are read-only; a month's
   `swap` flag, set later by `script/swap.py::publish_swap`, opens swap requests on its page, and
   re-running Ask clears it) for the
   Google Apps Script web app in `gas/` (deployed once by hand, its
   `/exec` URL in `config.json`'s `url_webapp` — see `gas/README.md`). Doctors' links point at a
   static copy of the page on GitHub Pages (`config.json`'s `url_page`; `web/index.html`, built
   by `gas/build_page.py` and deployed by `.github/workflows/pages.yml`). That page calls the
   script's JSON API (`doPost`) without cookies, because opening `/exec` directly breaks for
   anyone signed in to several Google accounts (`/u/1/`). `script/webform.py::survey_base_url`
   picks `url_page`, falling back to `url_webapp`. Ask also writes `webform_links.csv`,
   and drafts one personal email per doctor carrying their own URL
   (`script/webform.py`). **Google Form**: creates the availability Google Form
   (every question built from scratch via `forms.batchUpdate`, but the form file itself is a
   Drive **copy** of an empty settings-only template form — `id_template_form`, read fresh from
   Drive, `dutyshift/config/config.json`, on every click; see
   `script/helper.py::load_drive_config` — because Forms API v1's `FormSettings` only exposes
   `quizSettings`/`emailCollectionType`, so the "回答のコピーを回答者に送信" (email the respondent a
   copy of their response) setting can only be enabled by hand once on that template and
   inherited by each copy. The template must stay empty; `prepare_form` refuses to run if it
   isn't, since every item is created at an explicit `location.index`), and drafts (never sends)
   a notification email to active doctors via Gmail, using a required response deadline date
   picker and wording read fresh from Drive
   (`dutyshift/template/announce.json`; see `script/helper.py::load_email_template`). Holidays
   and ECT-cancel — only ever used by this stage — are picked here as two week-per-row calendar
   grids (`script/gui.py::_CalendarSelector`); Holidays defaults to that month's official Japanese
   holidays via `jpholiday`, with weekend cells locked on since weekends are always holidays
   automatically regardless of this selection. The deadline is also saved to Drive
   (`dutyshift/result/<year>/<month>/deadline.json`) for the reminder and 回答状況 to reuse.
3. **回答状況 (Collect)** — `script/collect.py`. Detects which survey the month folder holds
   (`webform.json` → the web app's `webform_response/<id_member>.json` files via
   `script/webform.py::read_webform_responses`; else the Google Form via `_parse_form_responses`;
   both present → error), both readers returning the same shape. Four separate actions:
   `survey_status` (read-only table: who answered, when, ◎/× counts, comments);
   `draft_reminder` (drafts, never sends, a reminder to not-yet-answered doctors — Google Form:
   one Bcc'd draft; web app: one personal draft each with their own URL; wording from
   `dutyshift/template/reminder.json`, deadline from `deadline.json`);
   `collect_availability` (**closes the survey first** — the web app's month gets `closed_at` in
   `webform_index.json` via `script/webform.py::set_webform_closed`, the Google Form stops
   accepting responses — then reads the answers into `availability.csv` & co., so what's
   collected is final; an ECT candidate whose page had no ECT slots counts as 不可 and is named in
   the log); `set_survey_open` (reopen, e.g. for a late answer, then collect again).
4. **割当 (Assign)** — the month's roster as a grid (`script/helper.py::load_assign_view`: dates ×
   duties, doctors' names, per-doctor counts, warnings from `deviation_summary.csv`/
   `closeduty.csv`). Clicking a cell pins a doctor there (menu grouped by their answer ◎/○/×);
   pins are written to `assign_manual.csv` (`write_manual_assign`) when the optimizer runs. Two
   pinned slots that overlap (`ll_avoid_adjacent`) lift that rule only if both are the same
   doctor's, and only for them; the closeness rule (`dict_closeduty`) is lifted for everybody in a
   stretch with 2+ pins, which months like January, with New Year filled by hand, need to be solvable.
   `script/assign.py::optimize_count_and_assign` runs the two-stage MILP. Each run reads and logs
   who leads ECT each day (`script/ect_leader.py`), to keep the leader's team out of ECT当番. Its
   hyperparameters (score-deviation weights, close-duty thresholds, `type_limit`, etc.) are
   editable widgets in a collapsed 詳細設定 section (`_CollapsibleBox`), labeled in Japanese.
   Both stages solve through `script/helper.py::make_solver` (CBC, log suppressed, search-time
   budget, pinned random seeds -- the models are degenerate enough that an unpinned CBC returns a
   different roster every run *and* swings from 42s to 1241s on the same instance), and check
   `warn_if_not_proven_optimal` afterwards, since a solve cut short by the budget still reports
   `LpStatus` `'Optimal'`. When the assignment is infeasible it retries with `type_limit` demoted
   `hard` -> `soft`, then falls back to an elastic two-pass solve that names the slots nobody can
   fill -- see `build_assign_model(..., elastic=True)`.
   They persist via
   `drive_io.read_json`/`write_json`: named presets in `dutyshift/config/solver_presets.json`,
   and an automatic per-month audit record (`dutyshift/result/<year>/<month>/solver_params.json`)
   written on every successful run. The panel seeds its defaults from the nearest prior month's
   audit record on build, falling back to hardcoded defaults if none exists. A successful run
   also updates the sheet and, if the month is already on the calendar, offers the calendar
   changes (below). Re-running after the provisional roster went out asks first, since it
   rebuilds the roster and drops swaps applied since.
5. **通知・公開 (Notify)** — four steps: `script/notify.py::create_assignment_sheet`
   (the human-readable "調整結果" Google Sheet `assignment_<yyyymm>`: same file and link every
   time, each run adds a roster tab `ver.<yyyymmdd>` (`_2`, `_3`, … on the same day) rather than
   touching one that may have been hand-edited, and overwrites the computed `score` tab);
   `draft_dropin_notification` (drafts, never sends, the provisional-roster email linking to that
   sheet, wording from `dutyshift/template/dropin.json`. One draft, Bcc'd to
   everyone; it carries no swap-request link, only words pointing to the doctor's own page, where
   swap requests open from this point, `script/swap.py::publish_swap`); calendar — `preview_calendar` (read-only diff against
   the events already there) shown in a confirmation dialog, then `update_calendar` (publishes only
   the differences, target `id_calendar` read fresh from `dutyshift/config/config.json`; publishing
   also opens swap requests, and events likewise say where to request in words, never a link);
   `draft_fixed_notification` (drafts, never sends, an email
   announcing the finalized roster, drafted the same way, Bcc'd also to the extras configured in
   `dutyshift/config/config.json`'s `l_email_extra_fixed`, wording from
   `dutyshift/template/fixed.json`).
6. **交代 (Replace)** — **independent of the month selector**: from the provisional roster until
   the end of the month, swap requests (from the 変更申請 section of the doctors' survey pages,
   `script/swap.py::read_swap_requests`, and from the old standing Google Form for as long as
   `config.json` has `url_replace_form`; `script/replace.py::read_replacement_requests` merges
   both, the latest per slot wins) can be for this month or next month, so it
   checks both (whichever has a roster) with `check_replacement` and lists every pending swap
   in one table, one checkbox each; rows that can't be applied (no such slot, a name not
   on the roster, a slot that changed hands since the request) are shown but not selectable. Swaps
   between 指定医 and 非指定医 are flagged when they make an on-call doctor necessary or unnecessary
   (`script/swap.py::pairing_warnings`; the page shows the same warning when requesting), as are
   swaps that break the optimizer's overlap or ECT当番 rules (`overlap_warnings`). The check
   also refreshes `swap.json`, the page's copy of the roster, and opens swap requests for a month
   whose roster already went out. Applying runs `replace_assignment` per month, updates each
   month's sheet, and for months already on the calendar shows the calendar changes for
   confirmation before publishing them.

Each tab only wires widgets to `script/*.py` functions. Every `build_*_panel(state)` returns a
plain `QWidget` and can still be shown on its own for debugging one stage.

**Progress record**: steps that leave no file of their own record when they ran in the month
folder's `progress.json` (`script/progress.py::mark_progress`: `assigned`, `replaced`, `sheet`,
`dropin`, `calendar`, `fixed`). The progress panel combines it with the files each stage writes;
`assigned`/`replaced` newer than `sheet`/`calendar` is how an unreflected roster change is
spotted. Months processed before this existed show those steps as 記録なし.

**Threads**: the memoized Google API clients are shared and httplib2 isn't thread-safe, so every
`_Worker` runs under one lock (`_API_LOCK`); `_run_bg` (quiet read-only lookups for the progress
panel and the tables) queues behind any running action. A function given to `_run_bg` must not
print (its stdout isn't captured).

All runtime data (`config/member` doctor roster, per-month generated CSVs) lives in a
`dutyshift` folder on **Google Drive**, read/written directly via the Drive API
(`script/drive_io.py`) — no local file mirror, no per-machine path guessing. The only thing
still local per machine is `config.local.json` (gitignored; copy
`config.local.example.json` to create it), which holds where that machine's OAuth
`credentials.json`/`token.json` files live. `AppState()` (`script/gui.py`) loads it once, up
front, and every pipeline entry point takes it as its first argument (`config`, replacing the
old `lp_root`). Nothing under the Drive `dutyshift` folder is version-controlled here.

## Key files

| File | Role |
|---|---|
| `main.py` | Entry point; opens the `PyQt5` window (`script/gui.py::AppState` + `build_app(state)`). |
| `tools/build_mac_app.py` | Builds `dutyshift.app` (icon, `Info.plist`, and the launcher compiled from `tools/mac_launcher.c`). |
| `script/gui.py` | `PyQt5` GUI layer (Japanese): `AppState` (shared widgets + cross-panel state, loads `config.local.json` once), the target-month/progress panel, one `build_*_panel()` function per pipeline stage, `build_app()` combining them into the single window `main.py` shows, and the `_Worker`/`_run_async`/`_run_bg` background-thread machinery. Wires widgets to the functions below; contains no pipeline logic itself. |
| `script/theme.py` | How the GUI looks: style sheet, light palette, painted widgets (background sheet, stage buttons, 割当 slots). The month's colours and picture are read from `gas/style.html` and `gas/art.html`, so keep those files' `[data-month]` lines and `<symbol id="art-N">` blocks in that form. |
| `script/progress.py` | Where a month stands (`month_status`, for the progress panel) and the per-month `progress.json` record (`mark_progress`). |
| `script/roster.py` | The 名簿 step: create the month's roster tab and check it before the survey. |
| `script/drive_io.py` | Google Drive-backed data I/O layer: OAuth credential caching/reuse (`get_credentials`/`get_services`), Drive folder resolution/creation, `read_csv`/`write_csv`/`read_gsheet`/`read_json`/`write_json`/`get_file_web_link`/`list_month_folders`, and `prep_drive_paths` (replaces the old local-path resolver `prep_dirs`). No pipeline logic. |
| `script/parameter.py` | Fixed config: duty types, scoring weights, per-title duty eligibility, `str_email_button_html` (shared notification-email button styling). Edited rarely. Google resource IDs and URLs (`id_template_form`, `id_calendar`, `url_webapp`, `url_page`, …) and every notification email's wording live on Drive instead — see `script/helper.py::load_drive_config`/`load_email_template` and the Drive folder layout bullet below. |
| `script/helper.py` | Shared building blocks: calendar prep, roster loading/parsing (`read_member`, `ensure_member_sheet`), `load_drive_config`/`load_email_template` (Drive-backed config/email-template loaders, read fresh on every call), the Stage-1 count-optimization MILP (`optimize_count`), `make_solver`, the 割当 grid's data (`load_assign_view`) and pins (`write_manual_assign`), result extraction/CSV export (all via `script/drive_io.py`). |
| `script/assign.py` | The Stage-2 assignment MILP (`build_assign_model`/`optimize_assign`) and orchestration (`optimize_count_and_assign`), including elastic infeasibility recovery. |
| `script/form.py` | Builds the monthly availability survey: web app (via `script/webform.py`) or Google Form. |
| `script/webform.py` | Web-app survey's Python side: reads the `weekly` tab, builds/publishes `webform.json`, keeps `webform_index.json` (tokens, months, `closed_at`), picks the link address (`survey_base_url`), drafts personal emails, reads `webform_response/*.json`. |
| `gas/` | The web app itself (Google Apps Script: `Code.gs` + `index`/`style`/`art`/`app.html`), deployed by hand; `gas/build_page.py` builds the static page `web/index.html` doctors open (GitHub Pages); `gas/preview.py` renders it locally with sample data. See `gas/README.md`. |
| `tools/app_icon.py` | Draws the icon shared by the Mac app and the survey page; run it to rewrite the page's bookmark icons (`web/*.png`, committed). |
| `web/index.html` | Generated by `gas/build_page.py`, committed, and published to GitHub Pages by `.github/workflows/pages.yml`. Don't edit by hand. |
| `script/ect_leader.py` | Who leads ECT each day, whose team is kept out of ECT当番: Wed/Thu from an external hand-kept Google Sheet (`config.json`'s `id_ect_leader`), other weekdays from the roster's `ect_leader`. |
| `script/swap.py` | Swap requests from the doctors' survey pages: builds/publishes `swap.json` (each slot's holder, 交代候補, on-call warnings), reads `swap_request/*.json`, and holds the on-call pairing rule and the 代理候補 rule shared with the calendar. |
| `script/collect.py` | Survey answers: status table, reminder drafts, close/reopen, and collecting them into an availability matrix. |
| `script/notify.py` | Creates the assignment Google Sheet, drafts drop-in/fixed notification emails, and publishes/diffs the schedule against Google Calendar events. |
| `script/replace.py` | Shift-swap requests on the operator's side: merges page and Google-Form requests, checks and applies them (both the current and the next month). |
| `script/check.py` | Small sanity-check helpers. |

## Conventions to know before editing

- **`date_duty`** is the universal index used everywhere: a string key
  `"<day-of-month>_<duty>"` (e.g. `"14_night"`), indexing the availability matrix, assignment
  matrix, and most PuLP decision variables.
- **`class_duty`** is an aggregation layer above raw duty types (`am`, `pm`, `day`, `night`,
  `emnight`, `ocday`, `ocnight`, `ect`), used for per-doctor count limits — defined in
  `dict_class_duty` in `script/parameter.py`.
- Per-doctor limits in `config/member` are encoded as strings parsed by `split_lim`:
  `"3"` = exact, `"2-4"` = hard range, `"2(1-3)"` = soft target with hard range, `"-"` =
  unconstrained.
- Holidays are passed per-run as a plain list of day-of-month integers (`l_holiday`); weekends
  are always holidays automatically.
- **Drive folder layout**: `dutyshift/config/member` (roster, a native Google Sheet with one
  tab per month, `member_<yyyymm>`, plus a `weekly` tab — each doctor's regular weekly
  unavailability, cells blank / `×` / `×第1,3`, read by `script/webform.py::read_weekly_schedule`); `dutyshift/config/config.json` (`id_template_form`,
  `id_calendar`, `l_email_extra_fixed`, `url_replace_form`, `url_webapp`, `url_page`, `id_ect_leader` — read fresh from Drive by
  `script/helper.py::load_drive_config` on every call and edited directly on Drive, no code
  change needed); `dutyshift/config/webform_index.json` (web-app survey: permanent per-doctor
  tokens and the published months — written by "Ask", see `script/webform.py`);
  `dutyshift/template/<name>.json` (one file
  per notification email — `announce`/`reminder`/`dropin`/`fixed`, each `{subject, body,
  button_label}` — read fresh via `script/helper.py::load_email_template`; like `config.json`,
  there is no code-side default or seeding, so a missing file is an error);
  `dutyshift/result/<year>/<month, zero-padded>/` (e.g. `dutyshift/result/2026/08/`: the live
  per-month CSVs, the survey — `webform.json` + `webform_response/` or the `form_<yyyymm>`
  Google Form — `swap.json` + `swap_request/` (swap requests, see `script/swap.py`),
  `deadline.json`, `progress.json`, `solver_params.json`, and the
  `assignment_<yyyymm>` sheet). Beneath it, `<prefix>_<timestamp>/` folders (`form_`, `clct_`,
  `asgn_`, `rplc_`) hold a timestamped snapshot from each run of a stage that writes results,
  alongside the live copy — the only audit trail this system has. `script/drive_io.py::month_folder_path(year, month)` is the single
  source of truth for that path shape and `prep_drive_paths` resolves/creates it — don't
  hand-build Drive paths elsewhere.
- **Editing `gas/`**: Nothing deploys automatically on the Apps Script side. After changing
  `Code.gs` or an HTML file, it has to be pasted into the Apps Script editor and deployed by hand
  as a **new version of the existing deployment**, so the `/exec` URL in `url_webapp` stays the
  same. After changing `index`/`style`/`art`/`app.html`, also re-run `python gas/build_page.py` and
  commit `web/index.html`; GitHub Pages updates once it reaches `main`. The page runs two ways:
  served by `doGet` with the payload embedded (old `/exec?t=` links), or static with the payload
  fetched through `doPost`. `gas/app.html::boot` handles both, so keep both working. The
  token in the URL is the only credential. The script must only ever return a doctor
  their own data. The one exception is `buildSwap_`: for the doctor's *own* slots it also returns
  colleagues' names, which of them are 交代候補 (as on the shared calendar), and the on-call effect
  of choosing them (which implies who is 指定医) -- never other doctors' duties, answers or requests.
- **ECT availability**: the web app asks each `ect_subleader` doctor about ECT directly (`duties` per
  member in `webform.json`, on top of the section's). `duty.csv` contains `ect` rows only then;
  without them (Google Form, older months) `collect_availability` copies the 'am' answer.
- `script/parameter.py` holds base data only — no precomputed derived globals. Views that used
  to live there as `dict_duty`/`dict_duty_jpn`/`dict_time_duty`/`l_class_duty`/`dict_score_class`
  are now computed on demand, at the point of use, by shared functions in `script/helper.py`:
  `duty_order`/`duty_jpn_labels`/`duty_time_table` (from `dict_duty_info`), `class_duty_names`
  (from `dict_class_duty`), and `score_class_table`/`derive_score_class_constants` (from
  `dict_score_duty` + `dict_class_duty` + `dict_score_classes` — a `{score axis: [class_duty,
  ...]}` mapping — raising `ValueError` if the two can no longer be reconciled). **To change
  scoring weights, edit `dict_score_duty`, not
  `score_class_table`'s output** — the latter is computed, not a knob.

## Testing

`test/` contains 19 undocumented, ad hoc developer scripts (`test01.py`…`test19.py`) — not an
automated test suite. There is no pytest/unittest setup and no test command to run. Treat
changes to the optimizer as needing manual verification (re-run the relevant GUI panel against
real or sample data) rather than assuming test coverage exists. For the survey page,
`python gas/preview.py` renders it (swap requests included, on the earlier month) with sample data
and stubbed server calls (no Google account
needed), and `gas/build_page.py --api <url>` can point the static page at a local mock.
