# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What this project is

`dutyshift` automates the monthly build of an on-call duty roster for hospital doctors. It
collects doctor availability through a survey: a web app with one personal page per doctor (the
default) or a Google Form. It then solves a two-stage mixed-integer linear program (PuLP/CBC) to
decide who works which shift, publishes the result to a shared Google Calendar, and handles
post-publication shift-swap requests. It's operated once a month via `python main.py`, not a
deployed service. That entry point opens a `PyQt5` desktop window: the target month and a
progress panel on top, one tab per pipeline stage below, and a 設定 tab.

**It is for any hospital or department.** Which duties there are, how many doctors each takes on
which days, qualifications, what one doctor may or must do together, the distance between duties,
counts and fairness, the survey's questions, the roster sheet's columns: all of it is a department's
**rules** (設定, `script/rules.py`), edited in the 設定 tab and kept on Drive. Pipeline code works from
a `Rules` object and must not assume any particular duty, title or qualification; new behaviour that
departments may want differently becomes a rule. The built-in default,
`script/rules_template/utokyo_psychiatry.json`, is the author's own department: rosters there are
live, so what it gives must not change by accident.

For a deep-dive (the rules, each tab in detail, the survey web app's architecture and security model,
data model, MILP formulation, Drive layout and CSV conventions, known issues), see
[docs/PROJECT_OVERVIEW.md](docs/PROJECT_OVERVIEW.md). [docs/SETUP_GUIDE_JA.md](docs/SETUP_GUIDE_JA.md)
is the guide for another department's roster maker (in Japanese, no programming knowledge assumed).
Keep both in step when behaviour changes.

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
- `pulp` — the MILP optimizer (PuLP modeling + CBC solver)
- `jpholiday` — Japanese national-holiday lookup, used only to default the "Ask" tab's 祝日
  calendar (and by the 設定 tab's count of slots and `gas/preview.py`'s sample data). Pinned to
  `0.1.10` (not the current `1.0.x` line, which requires Python 3.9+ and breaks import on this
  codebase's pinned Python 3.8.13).
- `pandas`, `numpy` — all data handling
- `google-api-python-client`, `google-auth-oauthlib` — Google Forms/Drive/Calendar/Sheets/Gmail
  APIs. Drive is also the **data store**: doctor roster, per-month CSVs and JSON files, and the
  survey itself all live in a `dutyshift` Drive folder, accessed directly via the API
  (`script/drive_io.py`) — there is no local file mirror. Sheets is used to read the doctor
  roster `config/member` (a native Google Sheet with one tab per month, plus the `weekly` tab),
  to duplicate a tab within it without disturbing its other tabs/formatting, and to create it for
  a new department (`script/drive_io.py::read_gsheet`/`copy_gsheet_tab`/`ensure_gsheet_tab`).
  Gmail is used only to create **drafts** (never sent) of the pipeline's four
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
- `PyQt5` — the GUI layer (`script/gui.py`, `gui_rules.py`, `gui_base.py`), a plain desktop app
  with no notebook/kernel involved. Every pipeline call (Google API round-trips, the MILP solve)
  can take a while, so each button click runs its work on a background `QThread`
  (`Worker`/`run_async` in `script/gui_base.py`) instead of the GUI thread; anything a worker
  needs from a widget is captured into a plain value *before* dispatch, and anything its result
  needs to write back to a widget happens in an `on_success` callback marshaled back onto the GUI
  thread — Qt widgets may only be touched from the thread that owns them. `build_app` also signs in to Google once, right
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

`build_app` (`script/gui.py`) combines everything into one window, all labels in Japanese. On
top: the target month (defaults to next month, the one being prepared) and a **progress panel**
(`script/progress.py::month_status`) — each stage of that month done / to do now / not yet, what
to do next, and warnings (e.g. a roster change not yet on the sheet or calendar); clicking a
stage opens its tab. It refreshes on start-up, on a month change and after every action. Below,
one tab per stage and 設定, each a plain panel with its buttons, a 実行中/完了/失敗 status pill and its
live output log (hidden while empty). The look follows the doctors' page (`script/theme.py`); panels
carry no how-to paragraphs, only a "?" with a tooltip (`make_help`). Every action that reaches
outside the app (publishing the survey, closing it, publishing to the calendar, applying swaps,
re-optimizing after the provisional roster went out) asks for confirmation first (`confirm`):
1. **名簿** — `script/roster.py::prepare_roster`: creates the month's `config/member` tab from the
   nearest prior month if missing (`script/helper.py::ensure_member_sheet`, never overwrites),
   then checks it against the rules: who the survey will ask, in which section and about which
   duties, weekly-schedule rows, emails, limits that can't be read, doctors whose count nothing
   limits. Columns the rules use that the tab lacks can be added with a button
   (`add_missing_columns`). The roster is edited on Drive between checks. **Ask requires this tab
   to exist** — it doesn't copy the roster forward itself, which would leave no moment to fix it.
2. **調査 (Ask)** — `script/form.py::prepare_form`, builds the availability survey in one of two
   modes picked by a toggle on the tab (`mode='webapp'`, the default, or `mode='form'`), and fixes the
   rules for the month (its own `rules.json`). **Web app**: writes
   `dutyshift/result/<year>/<month>/webform.json` (dates, duties, sections with their questions, which
   duties each doctor answers, and each doctor's starting answer — slots their admin-kept weekly
   schedule, the `weekly` tab of `config/member`, rules out start as 不可, everything else 可;
   doctors only correct that calendar and mark 希望) and registers the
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
   (`dutyshift/template/announce.json`; see `script/helper.py::load_email_template`). Days are
   picked here as week-per-row calendar grids (`script/gui.py::_CalendarSelector`): 祝日, which
   starts from the official Japanese holidays via `jpholiday` and the rules' yearly ones (days off
   every week are locked on), and one of days held per duty whose rules have a 指定日 number, which
   starts from its weekly pattern. The deadline is also saved to Drive
   (`dutyshift/result/<year>/<month>/deadline.json`) for the reminder and 回答状況 to reuse.
3. **回答状況 (Collect)** — `script/collect.py`. Detects which survey the month folder holds
   (`webform.json` → the web app's `webform_response/<id_member>.json` files via
   `script/webform.py::read_webform_responses`; else the Google Form via `_parse_form_responses`;
   both present → error), both readers returning the same shape. Four separate actions:
   `survey_status` (read-only table: who answered, when, ◎/△/× counts, comments; clicking a doctor opens
   their page, copies its link or a message, or takes off a forgotten PIN);
   `draft_reminder` (drafts, never sends, a reminder to not-yet-answered doctors — Google Form:
   one Bcc'd draft; web app: one personal draft each with their own URL; wording from
   `dutyshift/template/reminder.json`, deadline from `deadline.json`);
   `collect_availability` (**closes the survey first** — the web app's month gets `closed_at` in
   `webform_index.json` via `script/webform.py::set_webform_closed`, the Google Form stops
   accepting responses — then reads the answers into `availability.csv` & co., so what's
   collected is final; only answers for duties the doctor may take by the present roster count, and
   a doctor whose page didn't have a duty they may take counts as 不可 for it and is named in
   the log); `set_survey_open` (reopen, e.g. for a late answer, then collect again).
4. **割当 (Assign)** — the month's roster as a grid (`script/assign_view.py::load_assign_view`: dates ×
   duties, a chip per doctor, per-doctor counts, warnings: missed targets, what the roster breaks of the
   rules, and why a seat is open, from `script/conflicts.py::RosterCheck`). Clicking a cell pins a doctor there
   (menu grouped by their answer ◎/○/△/×, those who break the fewest rules first, with what they would
   break);
   pins are written to `assign_manual.csv` (`write_manual_assign`) when the optimizer runs. A pinned
   doctor gets the slot whatever the rules say, with a [注意] line for each rule broken. Two
   pinned slots that overlap lift the overlap rule only if both are the same
   doctor's, and only for them; the rules on distance (`close`) are lifted for everybody in a
   stretch with more pins than the rule allows duties, which months like January, with New Year filled
   by hand, need to be solvable.
   `script/assign.py::optimize_count_and_assign` runs the two stages: how many duties each doctor
   gets (`script/count.py`, a fast local search that an exact model then proves best or improves),
   then who takes which slot. Its settings (`PARAMS_DEFAULT`, and the
   weights and distances the rules give, `rule_params`) are editable in a collapsed 詳細設定
   section, labeled in Japanese. Both stages solve through `script/helper.py::make_solver` (CBC, log
   suppressed, search-time budget, pinned random seeds -- the models are degenerate enough that an
   unpinned CBC returns a different roster every run *and* takes wildly different times on the same
   instance), and check whether the result is proven optimal, since a solve cut short by the budget
   still reports `LpStatus` `'Optimal'`. When the assignment is infeasible it retries with
   `type_limit` demoted `hard` -> `soft`, then falls back to an elastic two-pass solve that names the
   slots nobody can fill -- see `assign.py::solve`.
   Settings persist via `drive_io.read_json`/`write_json`: named presets in
   `dutyshift/config/solver_presets.json` (without the settings about single days,
   `L_PARAM_DAY`), and an automatic per-month record
   (`dutyshift/result/<year>/<month>/solver_params.json`) written on every successful run. The tab
   starts from this month's record, else the last earlier month's, else the defaults
   (`month_params`); values that come from the rules are only carried over while the rules still
   say what they said then (`seed_params`), so a change in the 設定 tab always takes effect. A
   successful run also updates the sheet and, if the month is already on the calendar, offers the
   calendar changes (below). Re-running after the provisional roster went out asks first, since it
   rebuilds the roster and drops swaps applied since. Several rosters to choose from (`n_candidate`), putting in
   only the pinned doctors, making only part of the roster anew (`scope`), and 変更履歴 with going back to an
   earlier version are in `script/versions.py`; all of them go on to the sheet and calendar the same way.
5. **通知・公開 (Notify)** — four steps: `script/notify.py::create_assignment_sheet`
   (the human-readable "調整結果" Google Sheet `assignment_<yyyymm>`: same file and link every
   time, each run adds a roster tab `ver.<yyyymmdd>` (`_2`, `_3`, … on the same day) rather than
   touching one that may have been hand-edited, and overwrites the computed `score` tab; the
   columns are the rules' `sheet`);
   `draft_dropin_notification` (drafts, never sends, the provisional-roster email linking to that
   sheet, wording from `dutyshift/template/dropin.json`. One draft, Bcc'd to
   everyone; it carries no swap-request link, only words pointing to the doctor's own page, where
   swap requests open from this point, `script/swap.py::publish_swap`); calendar —
   `preview_calendar` (read-only diff against the events already there) shown in a confirmation
   dialog, then `update_calendar` (publishes only the differences, target `id_calendar` read fresh
   from `dutyshift/config/config.json`, a blank one meaning the department uses no calendar, and
   one calendar per department; publishing also opens swap requests, and events likewise say where
   to request in words, never a link);
   `draft_fixed_notification` (drafts, never sends, an email
   announcing the finalized roster, drafted the same way, Bcc'd also to the extras configured in
   `dutyshift/config/config.json`'s `l_email_extra_fixed`, wording from
   `dutyshift/template/fixed.json`). Below them, 印刷・共有 (`script/export.py`): a one-page PDF, a CSV, and a
   picture or text on the clipboard.
6. **交代 (Replace)** — **independent of the month selector**: from the provisional roster until
   the end of the month, swap requests (from the 変更申請 section of the doctors' survey pages,
   `script/swap.py::read_swap_requests`, and from the old standing Google Form for as long as
   `config.json` has `url_replace_form`; `script/replace.py::read_replacement_requests` merges
   both, the latest per slot wins) can be for this month or next month, so it
   checks both (whichever has a roster) with `check_replacement` and lists every pending swap
   in one table, one checkbox each; rows that can't be applied (no such slot, a name not
   on the roster, a slot that changed hands since the request) are shown but not selectable. Swaps
   that leave a slot without a qualification it needs, or make a back-up (on-call) doctor necessary or
   unnecessary, are flagged (`script/swap.py::pairing_warnings`; the page shows the same warning when
   requesting), as are swaps that break the rules the optimizer keeps (`overlap_warnings`). The check
   also refreshes `swap.json`, the page's copy of the roster, and opens swap requests for a month
   whose roster already went out. Applying runs `replace_assignment` per month, updates each
   month's sheet, and for months already on the calendar shows the calendar changes for
   confirmation before publishing them.
7. **集計 (Statistics)** — `script/stats.py`: duties per doctor over several months, with overtime and allowances
   where the rules give any, and the month's time sheet, both as CSV. Read-only.
8. **設定 (Rules)** — `script/gui_rules.py`: edits the rules, either the **standard** ones
   (`config/rules.json`, used by every month published from then on) or **one month's own**
   (`result/<year>/<month>/rules.json` with `month_only`). Every edit is checked at once
   (`rules.py::validate`: errors block saving, warnings don't). Templates, file export/import, and a
   last page, 準備・接続先, for a department that is just starting: what is missing on Drive, a button
   to create it from the rules (`script/first_setup.py`), and `config.json`'s fields.

Each tab only wires widgets to `script/*.py` functions. Every `build_*_panel(state)` returns a
plain `QWidget` and can still be shown on its own for debugging one stage.

**Progress record**: steps that leave no file of their own record when they ran in the month
folder's `progress.json` (`script/progress.py::mark_progress`: `assigned`, `replaced`, `sheet`,
`dropin`, `calendar`, `fixed`). The progress panel combines it with the files each stage writes;
`assigned`/`replaced` newer than `sheet`/`calendar` is how an unreflected roster change is
spotted. Months processed before this existed show those steps as 記録なし.

**Threads**: the memoized Google API clients are shared and httplib2 isn't thread-safe, so every
`Worker` (`script/gui_base.py`) runs under one lock (`_API_LOCK`); `run_bg` (quiet read-only lookups
for the progress panel and the tables) queues behind any running action. A function given to
`run_bg` must not print (its stdout isn't captured).

All runtime data (`config/member` doctor roster, per-month generated CSVs) lives in a
`dutyshift` folder on **Google Drive**, read/written directly via the Drive API
(`script/drive_io.py`) — no local file mirror, no per-machine path guessing. The only thing
still local per machine is `config.local.json` (gitignored; copy
`config.local.example.json` to create it), which holds where that machine's OAuth
`credentials.json`/`token.json` files live and, for somebody making several departments' rosters
with one account, the Drive folder's name (`root_folder`, default `dutyshift`). `AppState()`
(`script/gui.py`) loads it once, up front, and every pipeline entry point takes it as its first
argument (`config`). Nothing under the Drive `dutyshift` folder is version-controlled here.

## Key files

| File | Role |
|---|---|
| `main.py` | Entry point; opens the `PyQt5` window (`script/gui.py::AppState` + `build_app(state)`). |
| `script/rules.py` | A department's rules: what they can say (module docstring), filling in, checking (`validate`), the `Rules` class with the views of them the pipeline needs, and which ones a month goes by (`load_rules`). |
| `script/rules_template/` | Complete rule sets to start from. `utokyo_psychiatry.json` is also the built-in default. |
| `script/gui.py` | `PyQt5` GUI layer (Japanese): `AppState` (shared widgets + cross-panel state, loads `config.local.json` once), the target-month/progress panel, one `build_*_panel()` function per pipeline stage, and `build_app()` combining them into the single window `main.py` shows. Wires widgets to the functions below; contains no pipeline logic itself. |
| `script/gui_rules.py` | The 設定 tab: pages of forms and tables that edit a rules dict in place, each with its own small field descriptions. |
| `script/gui_base.py` | What the tabs are built from: background threads (`Worker`, `run_async`, `run_bg`), dialogs (`confirm`, `choose`, `inform`), panels, buttons, tables, `make_help`. |
| `script/theme.py` | How the GUI looks: style sheet, light palette, painted widgets (background sheet, stage buttons, 割当 slots). The month's colours and picture are read from `gas/style.html` and `gas/art.html`, so keep those files' `[data-month]` lines and `<symbol id="art-N">` blocks in that form. |
| `script/progress.py` | Where a month stands (`month_status`, for the progress panel) and the per-month `progress.json` record (`mark_progress`). |
| `script/first_setup.py` | A new department's start: what is missing on Drive, creating the roster sheet and the email templates from the rules, and `config.json`'s fields. |
| `script/drive_io.py` | Google Drive-backed data I/O layer: OAuth credential caching/reuse (`get_credentials`/`get_services`), Drive folder resolution/creation, `read_csv`/`write_csv`/`read_gsheet`/`read_json`/`write_json`/`get_file_web_link`/`list_month_folders`, and `prep_drive_paths`. No pipeline logic. |
| `script/parameter.py` | The few constants that are the same for every department: weekday names, the notification emails' button, the calendar's retries. Not the place for anything a department may want differently. |
| `script/helper.py` | Shared building blocks: the solver (`make_solver`), the roster of doctors (`read_member`, `split_lim`, `score_groups`, `ensure_member_sheet`), `load_drive_config`/`load_email_template` (read fresh from Drive on every call), the month's calendar and slots (`prep_calendar`, `read_slots`), earlier months (`prep_assign_previous`, `past_score`), pins (`write_manual_assign`), and the result CSVs (`save_results`). |
| `script/roster.py` | The 名簿 step: create the month's roster tab and check it before the survey. |
| `script/form.py` | Builds the monthly availability survey: web app (via `script/webform.py`) or Google Form. |
| `script/webform.py` | Web-app survey's Python side: reads the `weekly` tab, builds/publishes `webform.json`, keeps `webform_index.json` (tokens, months, `closed_at`), picks the link address (`survey_base_url`), drafts personal emails, reads `webform_response/*.json`. |
| `script/collect.py` | Survey answers: status table, reminder drafts, close/reopen, and collecting them into an availability matrix. |
| `script/count.py` | The optimizer's first stage: how many duties of each kind every doctor gets (`plan_counts`), by a fast local search and then an exact model that proves or improves it. |
| `script/assign.py` | The second stage, who takes which slot (`build_assign_model`, `solve` with its recovery from contradicting limits), and the whole run (`optimize_count_and_assign`). |
| `script/conflicts.py` | What a roster breaks of the rules, whoever made it (`RosterCheck`): warnings, who could take a slot, why nobody can; and what the roster of doctors says about single doctors (`doctor_facts`). |
| `script/versions.py` | The month's other rosters: those to choose from, earlier ones, and changing single slots without the optimizer. |
| `script/assign_view.py` | What the 割当 tab shows, in one read (`load_assign_view`). |
| `script/stats.py` | The 集計 tab: counts over several months, the time sheet, CSV files. |
| `script/export.py` | The roster to print or pass on: PDF, picture, text. |
| `script/ect_leader.py` | The rules' `leader`: whose team is kept out of a duty that day (by default ECT当番). From the roster's column, and for some weekdays from an external hand-kept Google Sheet (`config.json`'s `id_ect_leader`). |
| `script/notify.py` | Creates the assignment Google Sheet, drafts drop-in/fixed notification emails, and publishes/diffs the schedule against Google Calendar events. |
| `script/swap.py` | Swap requests from the doctors' survey pages: builds/publishes `swap.json` (each slot's holder, 交代候補, what each choice would break), reads `swap_request/*.json`, and holds the rules on what a swap may break and the 代理候補 rule shared with the calendar. |
| `script/replace.py` | Shift-swap requests on the operator's side: merges page and Google-Form requests, checks and applies them (both the current and the next month). `rewrite_roster` is how any change but the optimizer's makes a roster the month's. |
| `script/check.py` | Small sanity-check helpers. |
| `gas/` | The web app itself (Google Apps Script: `Code.gs` + `index`/`style`/`art`/`app.html`), deployed by hand; `gas/build_page.py` builds the static page `web/index.html` doctors open (GitHub Pages); `gas/preview.py` renders it locally with sample data. See `gas/README.md`. |
| `web/index.html` | Generated by `gas/build_page.py`, committed, and published to GitHub Pages by `.github/workflows/pages.yml`. Don't edit by hand. |
| `tools/build_mac_app.py` | Builds `dutyshift.app` (icon, `Info.plist`, and the launcher compiled from `tools/mac_launcher.c`). |
| `tools/app_icon.py` | Draws the icon shared by the Mac app and the survey page; run it to rewrite the page's bookmark icons (`web/*.png`, committed). |

## Conventions to know before editing

- **Nothing department-specific in code.** No duty, title, qualification or number of doctors may
  be named in `script/` or `gas/`, except where data from before the rules is read or written
  (`DICT_REPLACE_DUTY` in `script/replace.py`, `ask_designation` and the like in `webform.json`). Ask
  the month's `Rules` instead: `rules.l_duty`, `rules.staff`, `rules.member_duties(member)`,
  `rules.forbidden_groups()`, …. A new choice is a new field of the rules, which takes: a default in `_GENERAL`/`_ITEM` that leaves saved rules meaning what they meant
  (`normalize` fills it in), the docstring of `script/rules.py`, a check in `validate` if it can be
  wrong, a field in `script/gui_rules.py`, and, if it names duties or the like, an entry in
  `_reference_lists` so that renaming and deleting them keeps up.
- **Which rules a month uses** (`load_rules`): its own `rules.json`, written when its survey is
  published, so a change of the standard leaves months under way alone; for a month published
  before rules existed, the built-in default; else the standard. Get them once per action with
  `month_rules(dp)` and pass them on. What they say about each slot (number of doctors, scores,
  classes) is worked out anew every time (`Rules.annotate`), not read back from `date_duty.csv`.
- **`date_duty`** is the universal index used everywhere: a string key
  `"<day-of-month>_<duty>"` (e.g. `"14_night"`) for a *slot*, indexing the availability matrix and
  the optimizer's variables. In a finished roster (`assign_date_duty.csv`, swaps, the calendar) each
  doctor of a slot has a *seat*: `"14_night"`, then `"14_night_2"`, `"14_night_3"`. Convert with
  `slot_of`/`seat_key`/`split_date_duty` from `script/rules.py`, never by hand; anything looking up a
  slot by a seat's key goes wrong only for departments with two doctors in a slot. Duty keys are
  letters and digits only for the same reason.
- **Classes** (`rules.classes`) group duties for counting: each is a limit column of the roster, e.g.
  `night_wd` = 当直 on weekdays. **Axes** (`rules.axes`) score duties for fairness: who is compared
  with whom is the roster's `grp_<axis>` column. Both may split a duty by kind of day, `"night:wd"` /
  `"night:hd"`.
- Per-doctor limits in `config/member` are strings read by `parse_limit`: `"3"` = exact,
  `"2-4"` = range, `"2(1-3)"` = the same with the doctor's own target, `"-"` or blank =
  unconstrained. `〜` works too: Google Sheets turns a typed `1-3` into a date.
- **Holidays** are passed per run as a plain list of day-of-month integers (`l_holiday`), on top of
  the rules' days off every week and every year. A holiday on a day that isn't off anyway goes by
  the rules' 祝 column (`Rules.day_kind`).
- **New rules are off by default** and must leave a department that doesn't use them with the very same model:
  add variables and constraints only if the rule is there. A rule about who is on duty goes into the model
  (`assign.py`) *and* into `conflicts.py::RosterCheck.problems`, which everything that warns is built on.
- **Answers** are 0 / 1 / 2 and, where `ask_reluctant` is on, 0.5 (△; 3 in the page's files): test for
  `> 0`, don't cast to `int`.
- **Pins win over every rule**, and the log says which one each breaks. A rule added to the
  optimizer must be lifted for pinned slots too, or one pin makes the whole month infeasible, and
  note that in the model's `l_lifted` (`script/assign.py`), which is what the log is written from.
- **Drive folder layout** (the folder's name is `config.local.json`'s `root_folder`):
  - `config/member`: the roster, a native Google Sheet with one tab per month, `member_<yyyymm>`
    (the column keys are in row 4), plus a `weekly` tab — each doctor's regular weekly unavailability,
    cells blank / `×` / `×第1,3`, read by `script/webform.py::read_weekly_schedule`.
  - `config/rules.json`: the standard rules; `config/rules_history/` keeps every version saved.
  - `config/config.json`: `id_template_form`, `id_calendar`, `l_email_extra_fixed`, `url_replace_form`,
    `url_webapp`, `url_page`, `id_ect_leader` — read fresh from Drive by
    `script/helper.py::load_drive_config` on every call; edited in 設定 → 準備・接続先 or directly on
    Drive.
  - `config/webform_index.json`: the web-app survey's permanent per-doctor tokens and the
    published months, written by "Ask".
  - `config/webform_pin.json`: hashes of the PINs doctors locked their page with, written by the web app.
  - `config/solver_presets.json`: the 割当 tab's named settings.
  - `template/<name>.json`: one file per notification email — `announce`/`reminder`/`dropin`/`fixed`,
    each `{subject, body, button_label}` — read fresh via `load_email_template`. Like for
    `config.json`, a missing file is an error, not a silent default; 準備・接続先 creates starting ones.
  - `result/<year>/<month, zero-padded>/` (e.g. `result/2026/08/`): the month's `rules.json`, the live
    CSVs, the survey — `webform.json` + `webform_response/` or the `form_<yyyymm>` Google Form —
    `swap.json` + `swap_request/` + `swap_consent.json`, `deadline.json`, `progress.json`,
    `solver_params.json`, `candidates.json` (rosters to choose from), and the `assignment_<yyyymm>` sheet. Beneath it, `<prefix>_<timestamp>/` folders (`form_`, `clct_`,
    `asgn_`, `rplc_`) hold a timestamped snapshot from each run of a stage that writes results,
    alongside the live copy — the only audit trail this system has, and what 変更履歴 lists
    (`note.json` in each says what made it).

  `script/drive_io.py::month_folder_path(year, month)` is the single source of truth for that path
  shape and `prep_drive_paths` resolves/creates it — don't hand-build Drive paths elsewhere.
- **Editing `gas/`**: Nothing deploys automatically on the Apps Script side. After changing
  `Code.gs` or an HTML file, it has to be pasted into the Apps Script editor and deployed by hand
  as a **new version of the existing deployment**, so the `/exec` URL in `url_webapp` stays the
  same. After changing `index`/`style`/`art`/`app.html`, also re-run `python gas/build_page.py` and
  commit `web/index.html`; GitHub Pages updates once it reaches `main`. The page runs two ways:
  served by `doGet` with the payload embedded (old `/exec?t=` links), or static with the payload
  fetched through `doPost`. `gas/app.html::boot` handles both, so keep both working. The page, the
  deployed script and the month's data are updated at different times: any of them may be older than
  the others, so add fields, don't change what existing ones mean (`webform.json` and the answers
  still carry `ask_designation`, `designation`, … next to `questions`, `answers` for that reason). The
  token in the URL is the only credential. The script must only ever return a doctor
  their own data. The one exception is `buildSwap_`: for the doctor's *own* slots it also returns
  colleagues' names, which of them are 交代候補 (as on the shared calendar), and what choosing them
  would do to the qualifications the slot needs (which implies who has them) -- never other doctors'
  duties, answers or requests, except where the rules say so: with `swap_exchange` the slots a
  colleague could give in return, with `swap_consent` a colleague's request to this very doctor.
  Every new server function also needs its action in `doPost`, an entry in the shim of
  `gas/build_page.py` and one in the mock of `gas/preview.py`.
- **Duties that take a qualification** (`require`, by default ECT当番) are asked of each doctor who has
  it (`duties` per member in `webform.json`, on top of the section's). The Google Form can't ask by
  doctor: there, and in months from before the page asked, `duty.csv` has no such rows and
  `collect_availability` takes the answer given for the duty named in `form_same_as`.

## Testing

`test/` contains 19 undocumented, ad hoc developer scripts (`test01.py`…`test19.py`) — not an
automated test suite. There is no pytest/unittest setup and no test command to run. Treat
changes to the optimizer as needing manual verification (re-run the relevant GUI panel against
real or sample data) rather than assuming test coverage exists. `config.local.json` on the
maintainer's machine leads to the real department's Drive, calendar and Gmail: to try out a change,
run the pipeline functions with stand-ins for the Google clients (`script.drive_io.get_services`), or
point `root_folder` at a folder made for the purpose. Check a change against the other templates as
well (`simple`, `two_doctors`), not only the default one: two doctors in a slot, other titles, no
qualification at all. For the survey page, `python gas/preview.py` renders it (swap requests
included, on the earlier month) with sample data and stubbed server calls (no Google account
needed; `--rules two_doctors` for another department's), and `gas/build_page.py --api <url>` can point
the static page at a local mock.
