# dutyshift — Project Overview

This is a deep-dive reference for the `dutyshift` codebase, for anyone about to change it. It
describes what the code does today (January 2027), not what it should do. For gaps and pain
points, see [Known issues / improvement ideas](#known-issues--improvement-ideas) at the end.
[CLAUDE.md](../CLAUDE.md) is the shorter working guide. Where the two disagree, the code is right.
For setting the app up for a department, see [SETUP_GUIDE_JA.md](SETUP_GUIDE_JA.md) (in Japanese).

> **Scope note:** `arch/` and `refs/` hold archived, obsolete material (old per-season
> notebooks, old reference docs). `test/` holds ad hoc scratch scripts. All three are left out of
> this document.

## Purpose & context

`dutyshift` automates the monthly process of building an on-call duty roster for the doctors of a
hospital department. It was written for the department of psychiatry at the University of Tokyo
Hospital, and is used there every month. Since January 2027 nothing about that department is
fixed in code any more: every choice is part of a department's [rules](#a-departments-rules), so
any other hospital or department can use it. Every text doctors or the operator see is in
Japanese. Each month it:

1. Prepares that month's doctor roster, a tab in a Google Sheet.
2. Asks each doctor which duty slots they're available for. By default this is a web app: one
   permanent personal page per doctor, pre-filled from their regular weekly schedule. The
   alternative is a Google Form.
3. Closes the survey and collects the answers.
4. Solves a two-stage optimization to decide who works which slot. It balances workload
   fairness against doctors' stated availability and preferences, under the department's rules.
5. Shares the result: a human-readable Google Sheet, a provisional-roster email, events on a
   shared Google Calendar, and a final-roster email. Emails are only ever drafted, never sent.
6. Applies shift-swap ("replacement") requests that doctors submit from their own survey
   page, from the provisional roster until the end of the month.

There is no server and no database. The operator, one person per department, uses a `PyQt5` desktop
window (`python main.py`). Google Drive is the data store. The doctors' survey page is a static
page on GitHub Pages, backed by a Google Apps Script web app.

## Tech stack

**Python** (pinned in `requirements.txt`, Python 3.8.13; `pip install -r requirements.txt`). Re-pin
deliberately; don't let installs drift.

- **[PuLP](https://github.com/coin-or/pulp)**: MILP modeling, solved with CBC. This is the
  optimization engine. On Apple Silicon also `brew install cbc`: pulp 2.6.0 bundles an
  x86_64-only CBC, and `script/helper.py::make_solver` prefers a native `cbc` when one is
  installed.
- **pandas / numpy**: all data handling. Nearly every intermediate result is a DataFrame keyed
  by `date_duty` (rows) and/or member ID (columns).
- **google-api-python-client / google-auth / google-auth-oauthlib**:
  - Drive: the data store (see [Data storage](#data-storage)).
  - Sheets: reads the roster `config/member` and its `weekly` tab, copies a month tab forward,
    creates both for a new department, and writes the assignment sheet. Covered by the Drive
    scope; no scope of its own.
  - Forms: builds the Google-Form survey (form mode) and reads its responses, plus the old standing
    swap-request form.
  - Calendar: publishes the roster and diffs it against existing events.
  - Gmail: drafts only, via `gmail.compose`. The "never send" guarantee comes from this
    codebase never calling a send endpoint, not from the scope.
- **PyQt5**: the GUI (`script/gui.py`, `gui_rules.py`, `gui_base.py`, `theme.py`). See
  [The desktop app](#the-desktop-app).
- **[jpholiday](https://pypi.org/project/jpholiday/)**: Japanese national holidays. It sets the
  default for the 調査 tab's 祝日 calendar, and is used for the 設定 tab's count of slots and for
  `gas/preview.py`'s sample data. Pinned to `0.1.10`, since `jpholiday>=1.0` needs Python 3.9+.

**Survey web app** (`gas/`, no Python dependency):

- **Google Apps Script** (`Code.gs`), deployed by hand as a web app ("Execute as: Me",
  "Anyone"). It reads and writes the same Drive files as Python and answers a small JSON API.
- **HTML/CSS/JS** (`index.html`, `style.html`, `art.html`, `app.html`): the answer page, plain ES5-style
  JavaScript with no framework and no build step beyond inlining.
- **GitHub Pages + GitHub Actions**: `gas/build_page.py` turns those files into one static
  page, `web/index.html`. `.github/workflows/pages.yml` publishes `web/` when it changes on
  `main`.

## Repo layout

| Path | What it is |
|---|---|
| `main.py` | Entry point (`python main.py`): opens the PyQt5 window. Run every month; a normal month needs no code change. |
| `tools/` | `build_mac_app.py` (with `mac_launcher.c`) builds `dutyshift.app`, a double-clickable launcher for `main.py`; `app_icon.py` draws the icons. |
| `script/` | All pipeline logic, plus the GUI (see the [module map](#script-module-map)). |
| `script/rules_template/` | Complete sets of rules to start from: `utokyo_psychiatry.json` (also the built-in default), `simple.json`, `two_doctors.json`. |
| `script/assets/` | Small pictures of the GUI. |
| `gas/` | The survey web app: `Code.gs`, `index`/`style`/`art`/`app.html`, `appsscript.json`, `build_page.py`, `preview.py`, and `README.md` (setup and deployment). |
| `web/index.html` | Generated by `gas/build_page.py` and committed. GitHub Pages serves it. Don't edit it by hand. It calls one department's script, so another department builds its own. |
| `web/*.png` | The page's bookmark and home-screen icons, written by `tools/app_icon.py` (the same drawing as the Mac app's icon) and committed. |
| `.github/workflows/pages.yml` | Publishes `web/` to GitHub Pages on a push to `main` (or by hand from the Actions tab). |
| `docs/PROJECT_OVERVIEW.md` | This document. |
| `docs/SETUP_GUIDE_JA.md` | How another department starts using the app, for its roster maker. |
| `CLAUDE.md` | Working guide for Claude Code (and a compact summary for people). |
| `requirements.txt` | Pinned Python dependencies. |
| `config.local.example.json` | Template for each machine's gitignored `config.local.json` (where that machine's OAuth files live, and the Drive folder's name). |
| `README.md`, `LICENSE` | Project blurb; CC BY-NC 4.0. |
| `.gitignore` | Also ignores `config.local.json`, `config/` (credentials), `gas/preview.html`, `.clasp.json`, and `local/` (local working files with personal data, never versioned). |
| `arch/`, `refs/`, `test/` | Out of scope (see the note above). |

All runtime data lives **outside this repo**, in a `dutyshift` folder on Google Drive. That
includes the rules, the roster, survey answers, per-month CSVs and configuration. There is no local
mirror.

## Monthly workflow

The month being prepared is normally **next** month, so it's the GUI's default target. A month
goes through these stages. The GUI's progress panel tracks them: done, to do now, or not yet.

| Stage | Tab | What happens | Recorded by |
|---|---|---|---|
| 名簿 | 名簿 | The month's roster tab exists and has been checked. | tab `member_<yyyymm>` |
| 調査公開 | 調査 | The survey is published, the month's rules are fixed, and the announcement is drafted. | `webform.json` or Google Form `form_<yyyymm>` |
| 回答受付 | 回答状況 | Doctors answer, the operator watches progress and drafts reminders. | survey open/closed state |
| 取り込み | 回答状況 | The survey is closed and its answers collected. | `availability.csv` |
| 割当 | 割当 | The optimizer is run (repeatedly, with pins and tuning), and single slots are changed. | `assign_date_duty.csv`, `progress.json: assigned` |
| 確認依頼 | 通知・公開 | The sheet is created and the provisional-roster email drafted. | `progress.json: sheet`, `dropin` |
| カレンダー | 通知・公開 | The roster is published to the calendar (使いません in a department without one). | `progress.json: calendar` |
| 確定通知 | 通知・公開 | The final-roster email is drafted. | `progress.json: fixed` |
| (swaps) | 交代 | Swap requests for this or next month are applied. | `progress.json: replaced` |

From the moment the provisional roster goes out until the end of that month, swap requests can
arrive for **both** the current and the next month. The 交代 tab therefore always looks at both,
whatever month is selected. After a swap, the assignment sheet and (if already published) the
calendar must catch up. The app does that as part of applying, and the progress panel warns when
a roster change has not reached them yet.

## A department's rules

Everything a department may want to decide for itself is in one JSON document, its **rules** (設定).
`script/rules.py` defines it: the module docstring lists every field, `_GENERAL`/`_ITEM` the values
of whatever is left out, `validate` what can't be right. Pipeline code works from the `Rules` class,
which wraps the document with the views the steps need (who may take which duty, which days a duty is
held on, which duties overlap, scores, classes, the roster's columns). No other module knows a duty,
a title or a qualification by name.

### What they say

| Section | Decides |
|---|---|
| `general` | Title and place of the roster, name of the survey, contact, text at the top of a Google Form; days off every week and every year; when scores start adding up; whether duties at the same time are ruled out for one doctor; how much a doctor's own target counts, and an even spread over the month's halves; whether the roster has the days doctors start and leave; which features the doctors' page has (△, a cap on 不可 and a reason for it, a PIN; for swaps: consent, exchanges, a deadline, the order of colleagues, a calendar file). |
| `duties` | The slots (枠): name, hours (also into the next day, or starting after midnight), **how many doctors on each weekday, on weekday holidays, and on days picked by hand** (`"1"`, `"2"`, `"1-2"`: the second one if possible, `"0-1"`: if possible, blank: not held), weeks of the month, duties it stands in for, **qualifications every doctor in it needs** (`require`) or **some of them** (`need`), being needed only when nobody in other duties has a qualification (`backup_for`/`backup_without`, e.g. on-call for a doctor who isn't a 指定医), which part of the weekly schedule rules it out; how many hours of overtime and what allowance it counts as, and its code in the time sheet. |
| `qualifications` | Each is a TRUE/FALSE column of the roster. |
| `questions` | Yes/no questions of the survey; an answer may limit how many duties the doctor gets that month. |
| `titles` | Which duties each title takes, under which section of the survey, with which questions, and whether it counts as full-time. |
| `classes` | Groups of duties to count, each a limit column of the roster (`"3"`, `"1-3"`, `"2(1-3)"`), e.g. nights on weekdays. `target`: whether the optimizer shares them out evenly (`even`), aims at the lower limit (`low`), or just keeps to the limits (`range`). |
| `axes` | Scores to keep even: how much each duty counts (also by kind of day), how much an uneven month or total matters. Each has a `grp_<key>` column of the roster saying who is compared with whom. |
| `overlap` | Duties one doctor can't have together, on one day or the next (`forbid`), better not (`avoid`), must (`same`), or may though they overlap in time (`allow`). |
| `close` | At most so many of some duties within so many days: always (`forbid_days`), and if possible (`avoid_days`). With `by_member`, the roster's `gap_<key>` column can give a doctor another number of days. |
| `pairs` | Doctors not to be in one slot, or on duty on one day (`forbid`, `avoid`), or to be there together (`prefer`, `same`). Who: names written in a column of the roster. |
| `mix` | Who is on duty on one day: at most so many of some doctors (by title or qualification), and only with one of certain others there. |
| `hours`, `weekend` | A limit on a month's expected overtime; a number of weekends without duty. Each doctor can have another value in a column of the roster. |
| `leader` | Keep the team of the day's leader out of one duty (by default ECT当番), and where the leader is written down. |
| `weekly_slots`, `sheet` | The parts of a day in the `weekly` tab; the roster sheet's columns. |

Templates: `script/rules_template/utokyo_psychiatry.json` is what used to be fixed in code and is the
built-in default. `simple.json` has one doctor by day on days off and one every night, all alike.
`two_doctors.json` has two, one of them a specialist, the same pair day and night on days off, and a
specialist on call.

### Which ones a month uses

`load_rules(..., publish)` decides:

1. The month's own `result/<yyyy>/<mm>/rules.json`. Publishing the survey writes it, so a later change
   of the standard leaves months under way alone.
2. If the month was published before rules existed (it has `date_duty.csv` but no `rules.json`): the
   built-in default.
3. Else the standard rules, `config/rules.json`. Every version saved is also kept in
   `config/rules_history/`.
4. Without those: the built-in default. So a department that never opens the 設定 tab keeps
   getting what the code used to do.

Publishing (again) takes the standard rules, unless the month's are marked `month_only`: saved for
that month on purpose, with the 設定 tab's `N月だけ`.

A month's rules can be changed after its survey is out. What depends on them is worked out anew at
every step, not read back from files (`Rules.annotate` for each slot's number of doctors, scores and
classes), so numbers, distances, limits and eligibility take effect at the next optimization. Slots
themselves are fixed by `date_duty.csv`: a duty added later, or other days, need the survey published
again. A duty taken out of the rules drops out of the month.

### Adding a choice

A new field needs: its default in `_GENERAL` or `_ITEM`, chosen so that saved rules keep meaning what
they meant; the docstring of `script/rules.py`; a check in `validate` if it can be wrong; a field
in `script/gui_rules.py`; if it refers to duties, qualifications or questions, an entry in
`_reference_lists`, so that renaming or deleting those keeps up. And of course the code that goes by
it, in the optimizer usually in three places: the model (`assign.py`), the plan of counts
(`count.py`), and `conflicts.py::RosterCheck`, from which the warnings, the lists of who could take a
slot and the swap checks come.

Every choice added in January 2027 (`pairs`, `mix`, `hours`, `weekend`, `by_member`, `weight_halves`,
`use_period`, and the features of the doctors' page) is off by default, so a department that doesn't touch
them gets the very same model, and roster, as before.

### What can't be set

- Rosters for anything but a calendar month.
- Hours really worked. Overtime is an estimate from the hours each duty counts as.
- Shift rosters that include ordinary working days (two or three shifts).
- Several departments in one window, accounts and roles: one Google account, one folder, one department.
- The wording of emails, in the GUI: it is in `template/*.json` on Drive.

## The desktop app

On a Mac, `python tools/build_mac_app.py` (run once) creates `dutyshift.app` in `~/Applications`,
linked on the Desktop. It launches this repo's `main.py` with the Python environment that built it,
so only moving the repo or changing that environment calls for a rebuild. Output of the latest run
is in `~/Library/Logs/dutyshift.log`.

`python main.py` calls `script/gui.py::AppState()` and `build_app(state)`. Every label is in
Japanese. The window has:

- **Top: target month and progress panel** (`build_common_params_panel`). The month in large type
  (default: next month; click it to pick another, or use ‹ › and the 今月/翌月 shortcuts), with
  that month's colour and picture. Beside it, the next action in words. Below, one button per stage, from
  `script/progress.py::month_status`. Done stages carry a ✓, the one to do now is white, and later ones are faded. Each
  has a detail line (e.g. `0/29 回答・受付中`, a timestamp, or 記録なし). Clicking one opens
  its tab. Warnings appear in orange under the next action: answers collected
  while the survey is still open, a roster change not yet on the sheet or calendar, no sheet
  yet. The panel refreshes on start-up, on a month change, after every action, and on ↻. Without a
  roster sheet on Drive, the next action points to 設定 → 準備・接続先.
- **Below: one tab per stage, and 設定.** Each stage's tab is a plain `make_panel()` with action
  buttons, a 実行中/完了/失敗 status pill, and an output log that shows what the pipeline function
  prints (hidden while empty). What a tab does beyond its button labels is behind its "?".

The look is the doctors' page's, in `script/theme.py`: a white sheet on the month's colour. Colours
and pictures are read from `gas/style.html` and `gas/art.html`. The app is always light, whatever
macOS's appearance.

Every action that reaches outside the app asks for confirmation first (`confirm`, with
Japanese button labels): publishing the survey, closing or reopening it, publishing to the
calendar, applying swaps, and re-optimizing after the provisional roster went out.

### Tabs

**名簿** (`build_roster_panel` → `script/roster.py::prepare_roster`). If the month's
`member_<yyyymm>` tab doesn't exist, it is created from the nearest earlier month
(`script/helper.py::ensure_member_sheet`; skips gaps, never overwrites). The tab then checks the
active doctors against the rules and shows a table: title, survey section, duties they may take,
weekly-schedule status (`×n枠`, `×なし` or `未登録`) and email. It lists issues: columns the rules
use that the tab doesn't have (足りない列を追加 adds them), a title the rules don't know, a limit that
can't be read, doctors whose count nothing keeps in check (no limit, and nobody to be compared with),
no weekly row, no email, two doctors of one name, or weekly rows for doctors not on the roster. The roster is edited on Drive
(名簿シートを開く) and re-checked. The 調査 stage refuses to run until this tab exists, so there is
always a moment to fix the roster before doctors see it.

**調査** (`build_form_panel` → `script/form.py::prepare_form`). Inputs:
- Survey mode: Web アプリ (default) or Google Form.
- Response deadline: a date picker, default today + 7 days, formatted `M/D(曜)`.
- Week-per-row calendar grids (`_CalendarSelector`): 祝日, which starts from the official holidays
  and the rules' yearly ones, with the days off every week locked on; and one of 実施日 for each duty
  whose rules allow days to be picked by hand, which starts from its weekly pattern and follows the
  祝日 until changed.

It builds the month's calendar and duty slots (`date_duty.csv` and co.), saves the month's rules,
publishes the survey, and drafts the announcement:
- **Web app**: `script/webform.py::publish_webform` writes `webform.json`, registers the month
  in `webform_index.json` (issuing tokens to doctors who have none), and writes
  `webform_links.csv`. Doctors with a qualification are also asked about the duties that take it.
  It then drafts one personal email per doctor carrying their own URL
  (`draft_personal_emails`, template `announce`, which may use `{name}`).
- **Google Form**: copies an empty settings-only template form (`id_template_form` in
  `config.json`) and builds every question from scratch with `forms.batchUpdate`. The copy is
  needed because Forms API v1 can't set 「回答のコピーを回答者に送信」. `prepare_form` refuses a
  template that has items, since every item is created at an explicit `location.index`. It
  then drafts one email Bcc'd to active doctors.

The deadline is saved to `deadline.json` for the reminder and the 回答状況 tab. Re-running
調査 for a month republishes it: in web-app mode the tokens stay, the starting answers are
rebuilt, and a closed month is reopened.

**回答状況** (`build_collect_panel` → `script/collect.py`). It works out which survey the month
holds: `webform.json` means the web app, the `form_<yyyymm>` Google Form means form mode, and
both present is an error (trash the unused one). Both readers return the same shape. Actions:
- `survey_status` (read-only, loads when the tab is shown): one row per surveyed doctor with
  answered yes/no, submitted at, ◎ count, △ count (if the survey has it), × count and comment, plus the
  open/closed state and the deadline. Clicking a doctor opens a menu: open their page (e.g. to enter an
  answer for them), copy its URL or a message with it to paste into a chat, and take off a forgotten PIN
  (`webform.py::reset_pin`).
- `draft_reminder`: drafts a reminder to doctors who haven't answered (template `reminder`). In
  web-app mode that is one personal draft each with their URL; in form mode, one Bcc'd draft.
- `collect_availability`: **closes the survey first**, so what is collected is final, then reads
  the newest answer per doctor. It writes `availability.csv`, `availability_ratio.csv`,
  `availability_duty.csv`, `availability_member.csv`, `info.csv` and `member.csv`. It prints the
  doctors who never answered, free-text requests, and mismatches between an answer and the roster
  where a question is about a qualification. Only answers for duties a doctor may take by the
  roster as it is now count. A doctor whose page lacked a duty they may take (e.g. made a candidate
  after publishing) counts as 不可 for it and is named in the log. A duty the survey didn't ask
  about (`form_same_as`: Google Form, and the default department's months up to 2027/1) takes the
  answer for the duty it goes by on the same day.
- `set_survey_open(..., True)`: reopens the survey, e.g. for a late answer. Collect again
  afterwards.

**割当** (`build_assign_panel` → `script/assign.py::optimize_count_and_assign`).
- 割当を読み込む loads `script/assign_view.py::load_assign_view`: a dates × duties grid with a chip for
  every doctor of a slot, coloured and marked by that doctor's own answer for it
  (◎/○/△/×, as on their page; orange outline for a pin, red 未定 for seats left open, dashed for empty ones), a per-doctor
  count table (with expected overtime, where the rules limit it), and warnings in Japanese: seats nobody
  was found for and why (how many doctors answered 不可, are too close to another duty, …), missed targets
  (`deviation_summary.csv`), and every rule the roster as it is now breaks (`RosterCheck.problems`).
- **Pinning**: clicking a cell opens a menu of doctors grouped by their answer for that slot:
  ◎ 希望, ○ 可, △ できれば避けたい, and a submenu of × 不可・回答なし. In each group those who would break the
  fewest rules come first, then those with the fewest duties; what they would break stands next to the
  name (！: a rule that is to be kept), in full in the tooltip (`RosterCheck.who_could`). Choosing one pins them, as many as the slot takes
  doctors; 固定を外す and 固定をすべて外す undo pins. Pins are staged in memory and written to
  `assign_manual.csv` (`write_manual_assign`) only when the roster is changed. A pin whose doctor has lost the
  slot since (a swap, an earlier version restored) is let go (`release_manual_assign`).
- **Several rosters to choose from**: with 作る案の数 (`n_candidate`) above 1, the optimizer also looks for
  rosters that differ from the best one. They are listed with figures to compare (`versions.py::roster_figures`);
  clicking one shows it in the grid, この案を使う makes it the month's (`use_candidate`).
- **一部だけ直す** changes part of the roster and leaves the rest: put in the pinned doctors only
  (`versions.py::change_seats`, no optimizer), or let the optimizer fill the open seats, or make chosen days or
  chosen doctors' duties anew (`optimize_count_and_assign(..., scope)`).
- **変更履歴** lists the month's snapshots that hold a roster, what made each and what it changed
  (`list_versions`), and can make one of them the roster again (`restore_version`).
- **詳細設定** (collapsed, `_OptimizerSettings`) holds the optimizer's settings: the weight of each
  score, this month's and added up, and the days of each rule on distance (both start from the
  rules); the objective's weights; `type_limit` (soft/hard/ignore); the time limit; and single
  slots that need a full-time doctor, stay open, or take another number of doctors this month.

  It starts from this month's last run (`solver_params.json`), else the last earlier month's, else
  the defaults (`assign.py::month_params`). A value that comes from the rules is carried over only
  while the rules still say what they said at that run (`seed_params`), so changing the rules always
  takes effect; 「設定」タブの値に戻す drops what was set here. Settings about single slots are never
  carried over to another month. Named presets live in `config/solver_presets.json`.
- **最適化を実行**:
  1. If the provisional roster already went out, or swaps were applied, it asks first.
     Re-optimizing rebuilds the whole roster, so slots to keep should be pinned beforehand.
  2. It writes pins, runs both stages, and records `solver_params.json`. The log lists each
     day's leader where the rules have one, with a [注意] line where the leader can't be told, and
     every rule the pins break.
  3. It refreshes the assignment sheet.
  4. It previews the calendar diff. If the month is already on the calendar and something
     changed, it offers to publish (`_publish_calendar`).

**通知・公開** (`build_notify_panel` → `script/notify.py`). It has four numbered steps:
1. 調整結果シートを更新 (`create_assignment_sheet`): the Google Sheet `assignment_<yyyymm>` in the
   month folder. It's the same file, at the same link, every time. Each run adds a roster tab
   `ver.<yyyymmdd>` (`_2`, `_3`, … on the same day), leaving earlier tabs alone because they may
   have been hand-edited. It overwrites the computed `score` tab. The columns are the rules'
   `sheet`; neighbouring columns showing the very same duty are merged.
2. 確認依頼（暫定版） (`draft_dropin_notification`): the provisional-roster email,
   linking to the sheet, with a correction deadline. Template `dropin`. One draft,
   Bcc'd to every active doctor. It carries no swap-request link: the wording points doctors to
   変更申請 on the page they used for the survey. Drafting it opens swap requests for the month
   there (`publish_swap`).
3. カレンダー: `preview_calendar` diffs the roster against the events
   already there (read-only). A dialog lists the additions, removals and changes, and only then
   does `update_calendar` publish the differences. See [the calendar](#the-shared-calendar).
4. 確定通知 (`draft_fixed_notification`): the final-roster email, drafted the same way,
   Bcc'd also to `config.json`'s `l_email_extra_fixed`. Template `fixed`.

Below them, **印刷・共有** (`script/export.py`) makes something to pass on, without sending it: a PDF on one A4 page, a
CSV, and a picture or plain text on the clipboard.

**交代** (`build_replace_panel` → `script/replace.py`). This tab ignores the month selector. It
covers this month and next month (`_swap_months`), whichever has a roster.
1. 交代申請を確認 first brings `swap.json` up to date for months whose roster already went out, then
   reads the requests (`read_replacement_requests`): each month's `swap_request/` files from the
   doctors' pages, and the standing Google Form (`dutyshift/result/replacement/replacement`) for as
   long as `config.json` has `url_replace_form`.
2. It runs `check_replacement` for each month. For each seat, the latest request wins,
   and requests already reflected in the roster drop out.
3. The table shows every pending request with its month, slot, current → new doctor,
   who asked, their comment and a note, one checkbox each. Rows that can't be applied are shown but
   can't be selected: no such slot that day, a name not on the roster, or a slot that changed
   hands after the request. 担当なし (a blank name on the Google Form) means "leave the slot empty".
   Swaps that break a rule get a warning, not a block: what they do to the qualifications a slot or
   its on-call duty needs (`script/swap.py::pairing_warnings`), and the other rules the optimizer
   keeps (`overlap_warnings`: duties that overlap or must go to one doctor, across month ends too,
   who may take a duty, the leader's team; `company_warnings`: who is on duty with whom, overtime, weekends
   off, who still works here). It is judged again for the ticked rows only, and
   listed in the confirmation dialog. Where the rules ask for consent, the note says whether the other
   doctor agreed, and rows without it start unticked. An exchange of two slots is two rows (`pair`) that are
   ticked and applied together, or not at all.
4. 選択した交代を適用して反映 runs `replace_assignment` per month, refreshes each month's sheet,
   and for months already on the calendar shows the calendar diff for confirmation before
   publishing.

**集計** (`build_stats_panel` → `script/stats.py`). Counts over any number of months (up to 24; at first from
where the scores start adding up to the target month): each doctor's duties in all, per month on the roster, on weekdays and
holidays, and by duty, with a bar in each cell to compare them, plus overtime and allowances where
the rules give any. Every month is counted by its own rules. 集計を CSV に保存 writes the table, 勤怠表を CSV に保存 the target
month by doctor and day with the duties' codes, to copy into an attendance system. Nothing here changes anything on Drive.

**設定** (`script/gui_rules.py::build_rules_panel`). Edits the rules in place, as a copy in memory
(`_Editor`) until 保存.
- 標準 / N月だけ: whose rules. Saving the standard ones while the target month is already published
  asks whether that month should use them too.
- Pages: 基本, 枠, 資格・職名・質問, 兼務・間隔, 回数・公平さ, 先生のページ, 勤務表・週間予定. Lists of items are
  editable tables (`ItemTable`: a cell is text, a number, or a menu of things to tick); the chosen duty's
  details are a form below the table. Each column is a small `Field` (how to show it, how to take what
  was typed, or what to open instead). Keys change everywhere they are referred to (`rename_key`).
- 枠 also says how many slots the rules give the target month.
- Every edit is checked at once (`validate`): errors (✕) block saving, warnings (⚠) don't.
- その他: start over from a template, give a month the standard rules back, export to and import
  from a JSON file.
- 準備・接続先 (`script/first_setup.py`) is for a department that is just starting: what is missing on
  Drive, a button that creates it from the rules (roster sheet with sample rows, `weekly` tab, the four
  email templates, `config.json`; nothing that exists is touched), and `config.json`'s fields. Pasted
  addresses of Google files are reduced to their ids.

### Threads and Google sign-in

Every Google round-trip and the MILP solve run off the GUI thread (`script/gui_base.py`):
- `Worker` is a `QThread`, started by `run_async`. Inputs are read from widgets before
  dispatch. Results come back to the GUI thread in an `on_success` callback, because Qt widgets
  may only be touched by their own thread.
- The memoized Google API clients are shared, and httplib2 is not thread-safe, so every worker
  holds one global lock, `_API_LOCK`.
- `run_bg` runs quiet read-only lookups (the progress panel, tables, defaults) and queues behind
  any running action. A function given to `run_bg` must not print, since its stdout isn't
  captured.
- On quit, the app waits for running workers, and asks first if the 設定 tab has unsaved changes.

At start-up `_start_google_signin` authenticates once with `drive_io.SCOPE_ALL`, the union of
every scope. That way no tab ever triggers, or blocks on, its own consent flow, and an
interactive grant never narrows an earlier one. A browser opens only on a machine's first
sign-in (or after the grant is revoked). Afterwards the cached `token.json` is refreshed
silently (`script/drive_io.py::get_credentials`). Individual calls still pass their own
least-privilege scope list to `get_services`.

### `script/` module map

| Module | Lines | Role |
|---|---|---|
| `script/rules.py` | 896 | A department's [rules](#a-departments-rules): the document, its checks, the `Rules` class, and where a month's are kept. |
| `script/gui.py` | 1941 | The window and its stage tabs. It wires widgets to the functions below and holds no pipeline logic. |
| `script/gui_rules.py` | 1222 | The 設定 tab. |
| `script/gui_base.py` | 425 | What the tabs are built from: threads, dialogs, panels, tables, small widgets. |
| `script/theme.py` | 436 | The app's look: style sheet, palette, painted widgets, and the month's colours and pictures read from `gas/`. |
| `script/progress.py` | 196 | `month_status` (the progress panel's data, read-only) and the per-month `progress.json` record (`mark_progress`, best-effort). |
| `script/first_setup.py` | 198 | `setup_status`, `create_setup_files`, `save_drive_config`: what a new department needs on Drive. |
| `script/roster.py` | 147 | `prepare_roster`: create and check the month's roster tab; `add_missing_columns`. |
| `script/form.py` | 302 | `prepare_form`: calendar and duty slots, then the web-app or Google-Form survey, then the announcement draft. |
| `script/webform.py` | 425 | The web app's Python side: `read_weekly_schedule`, `build_webform_spec`, `update_webform_index`, `set_webform_closed`, `publish_webform`, `survey_base_url`/`member_url`, `draft_personal_emails`, `read_webform_responses`, `read_webform_tokens`. |
| `script/collect.py` | 336 | `survey_status`, `draft_reminder`, `collect_availability`, `set_survey_open`, and the Google-Form response parser `_parse_form_responses`. |
| `script/count.py` | 551 | [Stage 1](#stage-1--how-many-each-scriptcountpy): how many duties each doctor gets (`plan_counts`). |
| `script/assign.py` | 926 | [Stage 2](#stage-2--who-takes-which-slot-scriptassignpy): who can take what (`prep_slots`), the model (`build_assign_model`), solving and recovery (`solve`), the run as a whole (`optimize_count_and_assign`), and its settings (`month_params`). `scope`/`kept_doctors`: making only part of the roster anew; `next_roster`: others to choose from. |
| `script/conflicts.py` | 410 | What a roster breaks of the rules, whoever made it. `RosterCheck`: `problems` (all of a roster), `who_could` (who could take a slot, and what each would break), `why_nobody`. `doctor_facts`: what the roster of doctors says for the rules on single doctors. |
| `script/versions.py` | 226 | The month's other rosters: those to choose from (`save_found`, `read_candidates`, `use_candidate`) and earlier ones (`list_versions`, `restore_version`); `change_seats`. |
| `script/assign_view.py` | 123 | What the 割当 tab shows: `load_assign_view`, `rule_warnings`, `unfilled_warnings`, `roster_counts`. |
| `script/stats.py` | 98 | The 集計 tab: `count_month`, `period_table`, `attendance_table`, `save_table` (CSV). |
| `script/export.py` | 96 | The roster as a PDF, a picture or text: `read_month_table`, `save_month_pdf`, `month_image`, `month_text`. |
| `script/helper.py` | 682 | Shared building blocks: <ul><li>`make_solver`, `warn_if_not_proven_optimal`</li><li>the roster: `read_member_tab`, `complete_member`, `read_member`, `ensure_member_sheet`, `parse_limit`/`split_lim`, `score_groups`</li><li>`load_drive_config`, `load_email_template`, `read_form_response` (shared Form-response reader)</li><li>the month: `prep_calendar`, `read_slots`, `parse_slots` (slots typed by hand)</li><li>pins: `read_manual_assign`, `write_manual_assign`, `release_manual_assign`</li><li>earlier months: `prep_assign_previous`, `past_score`</li><li>results: `assignment_table`, `save_results`, `print_candidates`</li></ul> |
| `script/notify.py` | 442 | `create_assignment_sheet`, `draft_dropin_notification`, `preview_calendar`, `update_calendar`, `draft_fixed_notification`, plus calendar helpers (`list_duty`, `compare_event`, `event_body`). |
| `script/replace.py` | 258 | `read_replacement_requests`, `check_replacement`, `check_swap_rules`, `replace_assignment`, and `rewrite_roster`, through which every change of a roster other than the optimizer's goes. |
| `script/swap.py` | 387 | Swap requests from the personal pages: `publish_swap`/`build_swap_spec` (`swap.json`), `read_swap_requests`; the shared rules `pairing_warnings`, `overlap_warnings`, `company_warnings` and `swap_candidates` (代理候補, also used by the calendar). |
| `script/ect_leader.py` | 172 | The rules' `leader`: who leads each day (`read_leaders`), from the roster or an external hand-kept sheet. |
| `script/drive_io.py` | 819 | The Drive data layer. <ul><li>OAuth: `get_credentials`, `get_services`, scope lists</li><li>folder resolution and caching: `DriveFolderCache`, `check_gdrive_path`, …</li><li>`read_csv`/`write_csv`, `read_member_matrix_csv`, `read_json`/`write_json`</li><li>Sheets: `read_gsheet`, `list_gsheet_tabs`, `copy_gsheet_tab`, `ensure_gsheet_tab`, `append_gsheet_columns`, `next_gsheet_tab_name`</li><li>`get_file_web_link`, `list_month_folders`</li><li>`month_folder_path`, `prep_drive_paths`</li></ul> No pipeline logic. |
| `script/parameter.py` | 23 | Constants that are the same for every department: weekday names, the emails' button, the calendar's retries. |
| `script/check.py` | 22 | `availability_duty.csv`/`availability_member.csv`, for people to look things up in. |

## The survey web app

### Architecture

```
doctor's browser ──GET──▶ GitHub Pages: web/index.html (static, no data, no token)
        │
        └─POST (fetch, no cookies)─▶ Apps Script /exec: doPost ──▶ Drive (dutyshift/…)
                                                                     ▲
operator's PyQt5 app (script/webform.py, collect.py, swap.py) ───────┘
```

Apps Script and Python never call each other. They only share Drive files: `webform_index.json`,
`webform.json`, `webform_response/`, `swap.json`, `swap_request/`, `swap_consent.json` and `webform_pin.json` (see [Data storage](#data-storage)).
Each department deploys a script and publishes a page of its own.

**Why the static page.** The web app can serve the page itself (`doGet`, `<url_webapp>?t=…`).
But when a doctor's browser is signed in to several Google accounts, Google rewrites that
address to `/macros/u/1/s/…/exec` and shows 「現在、ファイルを開くことができません」. The static
page calls the API with `credentials: 'omit'`, so no Google cookies are sent and the rewrite
never happens. The request is a "simple" CORS request: a POST of a text/plain JSON body, so
there's no preflight. Apps Script answers with a 302 to a `script.googleusercontent.com` echo
URL, and both hops carry `Access-Control-Allow-Origin: *`. The page also sets
`referrer: no-referrer` and `noindex`.

**Links.** A doctor's URL is `<url_page>?t=<token>` (with `&ym=<yyyymm>` picking a month; the
default is the newest month they're in). It is the same URL every month. `script/webform.py::
survey_base_url` uses `config.json`'s `url_page`, falling back to `url_webapp`. The
`/exec?t=…` links sent before the static page existed still work, because `doGet` stays.

**What the page says comes from the rules.** `webform.json` carries the duties' names and short
names, the sections with their yes/no questions (`questions`: key, label and the words for yes and
no), and the survey's name; `swap.json` carries the swap warnings in words (`warn_text`). Nothing in
`gas/` names a duty or a qualification.

**Old and new together.** The page (GitHub Pages), the script (deployed by hand) and a month's data
are each updated at their own time, so any may be older than the others. Every combination works:
- `webform.json` and the saved answers keep what an older script or page goes by (`ask_designation`,
  `ask_assign_twice`, `designation`, `assign_twice`) next to `questions` and `answers`.
- A month published before the questions were part of the rules only says which of those two it
  asks; `Code.gs::questions_` fills in the rest.
- What the rules can switch on (△, the cap on 不可, the PIN, consent, …) is in `options` of `webform.json` and
  `swap.json`. `Code.gs` passes on to the page what it knows itself, as `features` and fields of `swap`, and the page offers
  nothing else. With an older script such a feature simply doesn't appear.
- A `Code.gs` from before January 2027 knows only those two questions: it neither shows nor saves
  others. So deploy the new one before publishing a month with questions of its own.

### `gas/Code.gs`

- `doPost(e)` is the JSON API. The body is `{action: 'payload', t, ym?}`,
  `{action: 'submit', t, ym, answer}`, `{action: 'swap', t, ym, request}`,
  `{action: 'swap_cancel', t, ym, slot}`, `{action: 'swap_reply', t, ym, key, reply}` or
  `{action: 'pin', t, ym, pin}`. `t` is the token, or `token~PIN` on a page locked with a PIN. The reply is always HTTP 200 with
  `{ok: true, result}` or `{ok: false, error}`, where `error` is a message meant for the
  doctor.
- `doGet(e)` serves the page with the payload embedded (an HtmlService template). It's kept for
  old links.
- `getPayload(token, ym)` returns one doctor's month. `loadContext_` checks the token's shape
  (`[A-Za-z0-9_-]{16,64}`), finds the doctor in `webform_index.json`, picks the month, and reads
  `webform.json`. `buildPayload_` slices out only that doctor's section, duties, starting answer
  and previous submission. The duties are the member's own `duties`, or the section's for months
  published before duties that take a qualification were asked about. A doctor is never sent other
  doctors' tokens, answers or duties; colleagues' names appear only as choices for swapping their
  own slots (below).
- `submitResponse(ym, token, answer)` takes the script lock and accepts only the open month. It
  re-validates everything (`validateAnswer_`; the page is not trusted):
  - every slot of the doctor's duties must have 0/1/2, or 3 (△) where the month allows it;
  - no more days made 不可 than `max_ng_days`, not counting those the weekly schedule rules out;
  - every question of their section must be answered yes or no;
  - the free-text request is capped at 2000 characters.

  It then writes `webform_response/<id_member>.json` (latest) and a timestamped copy in
  `webform_response/history/`.
- **PIN** (`setPin`, `checkPin_`): a doctor may lock their page with 4–8 digits. `config/webform_pin.json` holds a
  salted HMAC per doctor. Without the right one, `getPayload` returns only `{pin_required, token,
  message}`, and every other action fails. Five wrong tries lock the page for 15 minutes (script cache). The roster maker takes off
  a forgotten one in the 回答状況 tab.
- `isOpen_`: a month is editable only if it is the newest in the index and has no `closed_at`.
- Errors: a "user error" message is passed to the doctor; anything else is logged and replaced by
  a generic message.
- Settings: if the department's folder isn't a top-level My Drive folder called `dutyshift`, set the
  Script Property `DUTYSHIFT_FOLDER_ID`. Month-folder ids are cached for 6 hours, and looked up
  again once the folder is in the trash. Anything in the trash is passed over (`first_`).

### The page (`index.html` / `style.html` / `app.html`)

**Boot** (`app.html::boot`): if a payload is embedded (`doGet`), use it. Otherwise read `t`/`ym`
from the URL and fetch the payload, showing 読み込み中… and then the page, or an error box.
In the static build, `google.script.run` is a small shim over `fetch`, so `app.html` itself
doesn't know which way it was loaded.

**What a doctor sees:**
- A coloured header: the month with a picture of its seasonal event (`art.html`) and
  its own theme colour (`style.html`, `[data-month]`), the doctor's name, the deadline and status (提出済み, 未提出, or
  変更が未提出 in orange), and a month switcher (受付中 marks the month open for answers,
  変更申請可 one open for swap requests).
- Below it one white sheet, drawn like the app icon. Once the roster is out it starts with the
  変更申請 section (below).
- A calendar of the slots they may take. Each slot starts at ○ (可) or × (不可, ruled out by
  their registered weekly schedule), or at their previous answer.
- Their section's yes/no questions, if any, then a comments box.
- Where the rules have them: how many days are made 不可 of how many allowed, a field for the reason, and a section to
  set a PIN.
- A bottom bar with the count of ◎/○/△/× slots and 提出する. The button
  reads 提出済み and rests until something changes.

The page deliberately has no how-to texts.

**Editing:**
- Tapping a slot cycles ○ → × → ◎ → ○ (with △: ○ → △ → × → ◎ → ○).
- Tapping a date steps the whole day: every slot takes the first slot's next value.
- A mouse drag paints the value the first touched slot turns into.
- 元に戻す, shown once something differs, resets to the starting values.
- Leaving with unsaved changes asks first.
- What is sent includes `overridden`, the slots that differ from the starting values.

**Read-only months** (earlier months, or the newest one after it's closed) show the answer
without the editing controls. 変更申請 still works there.

### Swap requests (変更申請)

The section appears on a month's page once Python has opened it (`"swap": true` on the month's
index entry, set by the 確認依頼 draft, a calendar publish or 交代申請を確認) and stays until the end
of that month, independently of whether the survey itself is closed.

- It lists the doctor's **own** slots. For each they pick who takes over. Every active doctor can be
  picked, since doctors may have agreed between themselves; the calendar's 代理候補 are grouped first.
  A back-up (on-call) slot can also be given up (担当なし). To trade slots, each doctor requests their
  own, unless the rules allow exchanges: then one request names the slot to take in return.
- The rules can also: order the colleagues by what they would break (`swap_sort`), close requests some days
  before the duty (`swap_days_before`), and offer the doctor's own duties as an `.ics` file (`page_ics`, made in the
  browser).
- **Consent** (`swap_consent`): the request also goes to `swap_consent.json`, one entry per seat (and `<seat>#oc` for an
  on-call doctor named along with it). The colleague sees it on their own page, whose month switcher says 承諾の依頼 N 件, and
  answers with `replySwap`. Changing or cancelling the request withdraws it. The answer is a note for the operator, not a
  condition; nobody is notified.
- Where a qualification matters for the slot, picking somebody says what that does: a slot left
  without a qualified doctor it needs, or a back-up doctor becoming necessary or unnecessary. If one
  is needed and that slot is empty, the doctor can name who takes it.
- `submitSwap` / `cancelSwap` (`doPost` actions `swap` / `swap_cancel`) re-check that the doctor
  holds the slot, then write `swap_request/<id_member>.json` and a history copy. One request per slot;
  a new one replaces it. Nothing changes in the roster until the operator applies it.
- `swap.json` holds each seat's doctor, options and `since` (when a swap of it was last applied).
  Requests older than `since` are done with. It is rewritten after an applied swap, a
  re-optimization, and on every 交代申請を確認.
- Re-running 調査 for the month clears `swap`, closing the section until one of the steps above
  opens it again.

### Build, preview, deploy

- `python gas/build_page.py` inlines the HTML, adds the fetch shim and head tags, and writes
  `web/index.html`. The API URL comes from `url_webapp` on Drive and the page's first title from
  the rules, or both by hand: `--api <url> --name <name>`.
  Re-run it after changing any of the HTML files, then get `web/index.html` onto `main`.
- `python gas/preview.py [--ym 202701 --section 5 --previous] [--rules two_doctors]` renders the page
  with sample data and stubbed server calls into `gas/preview.html` (gitignored). `--rules` takes a
  template's name or a file exported from the 設定 tab. No Google account is needed.
- Apps Script is **deployed by hand**. Paste the files into the editor, then use Deploy →
  Manage deployments → edit → **New version**. A *new deployment* would change the `/exec` URL
  and break every link. See `gas/README.md`; clasp can replace the copy-and-paste.

### Security model

The token in the URL is the only credential: about 128 random bits, issued once per doctor
(`secrets.token_urlsafe`). The `/exec` URL is public (it is inside `web/index.html` in a public
repo). Without a valid token it returns only an error. To revoke a leaked link, delete the
doctor's entry from `webform_index.json`'s `members` and re-run 調査: they get a new token.
The schedule data is confidential (not to be shared outside the department), which is why
nothing but tokens and the operator's Drive ever holds it.
What a valid token shows about colleagues is limited to choices for the doctor's own slots: the
active doctors' names, who is a 代理候補 (as on the shared calendar), and what choosing them does to
the qualifications the slot needs (which implies who has them). Two settings add to that: with exchanges,
which slots each colleague has that the doctor could take (the shared calendar shows the same), and with consent, a
colleague's request to this doctor. Ordering by broken rules gives only an order, not the reasons.

## Data model

**Doctor / member**: one row per doctor in a `member_<yyyymm>` tab of the `config/member` Google
Sheet. Row 4 holds the column keys; the rows above are headings for people, columns without a key
are ignored. Read by `read_member` (`complete_member` fills in and normalizes). The columns are
what `Rules.member_columns()` says:
- `id_member`, `name_jpn`, `name_jpn_full`, `email`, `title_short` (one of the rules' titles), `active`;
- one TRUE/FALSE column per qualification of the rules (by default `designation`, 指定医, and
  `ect_subleader`);
- one column per class of duties holding a limit, parsed by `parse_limit`:
  - `"3"`: exact count
  - `"2-4"`: range (`2〜4` works too: Google Sheets turns a typed `2-4` into a date)
  - `"2(1-3)"`: the same with the doctor's own target, 2, which counts as much as the rules'
    `weight_wish` says (0 in the default department)
  - `"-"` or blank: unconstrained
- one `grp_<axis>` column per score: doctors with the same number are compared with each other, `-`
  or blank with nobody. A missing or entirely blank column: everybody with everybody;
- the leader's team and weekday columns, if the rules have a leader;
- what the rules on single doctors use: names of other doctors (`pairs`), numbers (`gap_<close rule>`, the limit of hours,
  weekends off), dates (`date_from`, `date_to`). Blank: the rules' own value.

A column the rules use but the tab lacks means: nobody has the qualification, no limit.

**Weekly schedule**: the `weekly` tab of the same sheet, kept by the operator; doctors never see
it. Each row holds `id_member`, `氏名`, `職名`, then one column per weekday and slot of the rules'
`weekly_slots` (by default `月AM`, `月PM`, `月当直`, …, `日当直`). A cell is one of:
- blank: available;
- `×`: unavailable every week;
- `×第1,3`: unavailable on the 1st and 3rd such weekday of the month only.

`read_weekly_schedule` stops on a cell it can't read. A duty is ruled out when any of the slots it
needs (its `weekly`) is. Weekday holidays ignore the schedule. A doctor's starting answer is fixed
when 調査 runs.

**Survey sections**: titles with the same `section` are asked the same. A doctor whose title the
rules don't know is not surveyed. Duties that `require` a qualification depend on the person, so in the
web app every doctor who has it gets those slots on top of their section's (`duties` on each member of
`webform.json`). The Google Form can't do that and doesn't ask.

**Leaders**: the rules' `leader` names a duty the team of the day's leader stays out of (by default
ECT当番), the roster column with the weekday each leads, and the weekdays that come from a Google
Sheet kept by others instead (`config.json`'s `id_ect_leader`; tabs `FY<fiscal year>水曜日`/`木曜日`),
read afresh by each optimization and swap check. There a row per date names the leader, whoever
follows the last arrow (`→鈴木`) winning; or a header rule (`基本：1、３週高橋、2、4、５週田中`, the nth
such weekday of the month) applies unless a row overrides it. A leader who can't be told (blank
successor, unknown name, missing tab) is a warning, and no team is excluded that day.

**Slots and seats.** A *slot* is a duty on a day, `"<day-of-month>_<duty>"` (e.g. `"14_night"`), called
`date_duty` throughout: the row index of the availability matrix and of most PuLP variables, and the
key of web-app answers. Where a slot takes several doctors, a finished roster has one row, a *seat*,
per doctor: `"14_night"`, `"14_night_2"`, …. `slot_of`, `seat_key` and `split_date_duty` convert.

**Availability codes**: 0 = 不可 (×), 1 = 可 (○), 2 = 希望 (◎); NaN = no answer. できれば避けたい (△) is 3 in the page's
answers, where codes only name a choice, and 0.5 in `availability.csv`, where they are in order.

**Calendar / holidays**: `l_holiday` (day-of-month ints, as picked in the 調査 tab) plus the rules'
days off every week and every year make the calendar (`Rules.calendar_table`). How many doctors a duty
takes on a day is its `staff` entry for the weekday, or for 祝 on a holiday that isn't off anyway; 指定日
counts on days picked by hand that have no entry of their own. A duty's `weeks` limit it to some
weeks, and a duty `replaces` others on its days.

**Scores**: each axis gives each duty a weight (in the default department e.g. `ampm`: am/pm 0.5;
`daynight`: day/night 1, emnight 1.5). They are summed for the month (`score_current.csv`) and from
the rules' `score_start` on (`score_total.csv`, `past_score`): `{"month": 4}` starts anew every April,
`{"year": 2027, "month": 1}` adds up from there for good.

## Optimization engine

`script/assign.py::optimize_count_and_assign` runs two stages: first how many duties of each kind
every doctor should get (the plan), then who takes which slot (the roster). Splitting them keeps
both tractable: fairness is a matter of sums, the rest a matter of dates.

Beforehand `prep_slots` works out, for each slot, who can take it: doctors who answered 可/希望,
whose title and qualifications allow it, and who aren't on the team of the day's leader; plus
whoever is pinned there. Seats nobody can take are set aside and come out 未定 (`skipped`), so one
impossible slot doesn't make the month infeasible. Each such case is named in the log.
`reachable_limits` lowers a lower limit nobody could reach with their answers.

### Stage 1 — how many each (`script/count.py`)

Minimizes, over all axes, the sum of score differences between any two doctors who are compared
with each other, this month's and added up, within the roster's limits (`plan_counts`).

Slots that scores and counts can't tell apart (all ordinary weekday nights, say) form one `Group`, and
the unknowns are how many seats of each group a doctor gets. Besides limits it takes into account
- how many slots of the group the doctor answered 可/希望 for;
- seats that must go to somebody with a qualification (`need`);
- slots one doctor takes together (`same`), counted as one;
- the doctor's own target, if the rules give it weight.

There are two steps (`CountProblem` each): ordinary duties first, then the back-up duties. How many of
those are needed follows from how many of their main duties went to qualified doctors.

Each step (`optimize_count`) searches first and proves afterwards:
1. `Search` improves a plan by handing single seats over or trading them, and restarts from the best
   one so far, 10,000 moves in all (about 2 s for 30 doctors).
2. `solve_exactly` gives the best plan found to CBC as a starting point for an exact model, with
   bounds on how even a score can be at best (`_add_bounds`, which CBC would take very long to find by
   itself), for at most 20 s. Either it proves that nothing is better, or finds something better, or
   the log says that it couldn't tell.

The exact model alone isn't enough: where many doctors are in the same position, as in a department's
first month, a great many plans are equally good, and it takes minutes or hours to get through them.

If the limits can't all be met, they are broken as little as possible (`relax`), and `_explain` says
which totals don't add up. A tiny extra cost (`COST_TIE`) picks, among equally even plans, one that
asks little of doctors who can take few slots, since those are the likeliest to fail in stage 2.

The result is a target per doctor and class: the planned count for classes the optimizer shares out
(`even`), the doctor's lower limit for `low`, none for `range`.

### Stage 2 — who takes which slot (`script/assign.py`)

One binary variable per slot and doctor who can take it (`build_assign_model`).

**Constraints:**
- **Doctors per slot**: the rules' number, or a range. In a range every seat beyond the minimum left
  empty costs `c_fill`.
- **Qualifications**: at least `need` of the doctors in a slot have it. `require` is already part of who
  can take the slot.
- **Back-up duties** are taken exactly when somebody is in their main duties but nobody with the
  qualification. Otherwise they come out `unnecessary`.
- **Limits** per doctor and class as `type_limit` says: `hard`, `soft` (each duty beyond costs
  `c_cnt_limit`) or `ignore`. Missing the stage 1 target costs `c_cnt_deviation` per duty.
- **Answers that limit the month** (`max_yes`/`max_no` of a question).
- **Full-time doctors** in slots the operator names.
- **Overlap**: at most one duty of each `forbid` group, and of any two held at the same time, for one
  doctor; `avoid` groups cost; slots of a `same` group get the same doctors (the smaller slot's all
  in the larger).
- **Distance** (`close`): at most `max` within `forbid_days` days; over the wider `avoid_days`, each
  one beyond costs `c_closeduty`. Slots one doctor takes together count once.

- **Company** (`pairs`, `mix`), **hours** and **weekends off**: constraints for `forbid`/`same`, costs (`c_rule`, for hours
  `c_cnt_limit`) for the rest. `weight_halves` costs for each doctor with two or more duties more in one half of the month.

Overlap and distance look back into the previous month's roster (`prep_assign_previous`).

**Pins** (`assign_manual.csv`) win over every rule: the variable is fixed to 1 and whatever stands in
the way gives way, for that doctor. Two pinned slots that overlap lift the overlap rule only if both
are the *same* doctor's. The distance rule is lifted for everybody in a stretch with more pinned slots
than it allows duties: that is typically one, like New Year, with too few doctors to keep it. The log
names each rule broken and whose pins did it: `prep_slots` for who may take a slot,
`reachable_limits` for the roster's limits, `link_slots` for "same doctor" rules, and `print_lifted`,
from what the model noted down in `l_lifted`, for the rest. Pins that can't be used (a slot left
open, a doctor no longer on the roster) are named too.

**Objective** (minimized): the sum of
- slots given to a doctor who answered 可, not 希望 (`c_assign_suboptimal`, 0.00001);
- duties off target (`c_cnt_deviation`, 0.1), with a little more per duty beyond a doctor's first, so
  that misses are spread out (`COST_FAR_OFF`);
- duties beyond the limits (`c_cnt_limit`, 1.0): a stated limit matters more than the target;
- duties close together, and overlaps to avoid (`c_closeduty`, 0.00001, times the rule's weight);
- seats that may stay empty and do (`c_fill`, 0.2);
- back-up duties pinned on days that don't need them (`COST_BACKUP_UNNEEDED`, 10);
- slots given to a doctor who answered △ (`c_reluctant`, 0.001), and the "if possible" rules on company, weekends and halves
  (`c_rule`, 0.001).

**Part of a roster** (`scope`): the seats to keep are fixed like pins, but are not reported as such. **Several rosters**
(`n_candidate`): after the best one, `next_roster` solves again with every roster found so far ruled out together with
those close to it, so that each differs from the others in a fair share of its seats.

**Recovery from rules that can't all be kept** (`solve`):

1. If the model is infeasible with `type_limit='hard'`, retry with `soft`.
2. If that fails too, solve an elastic model (`elastic=True`) in which every slot has seats that may
   stay unfilled. It runs as two lexicographic passes:
   - minimize what stays unfilled only (rather a back-up duty than the duty itself; rather an open seat
     than one without the qualified doctor it needs);
   - keep that minimum and optimize the real objective.

   Two passes avoid calibrating a big-M weight. Unfilled seats end up `skipped` in
   `assign_date_duty.csv`, and the 割当 grid shows them as 未定.

Results are written only after both stages succeed.

**Solver**: CBC through `script/helper.py::make_solver`, with:
- the log suppressed;
- a search-time budget (`SOLVER_TIME_LIMIT`, 600 s, checked between nodes, so not a hard
  wall-clock limit; stage 1 takes at most 20 s of it per step);
- pinned random seeds.

Seeds matter for more than reproducibility. Both models are heavily degenerate, so an unpinned
CBC returns a different roster each run and its runtime swings. On one 50-doctor count instance,
the pinned solve reached the optimum in 41 s; unpinned runs took 42 s, 1087 s (with a worse
result) and 1241 s. A solve stopped by the budget still reports `LpStatus` `'Optimal'`, so
`warn_if_not_proven_optimal` checks `sol_status` and logs a warning.

## The shared calendar

One event per duty and doctor on `config.json`'s `id_calendar`, with the doctor invited by email.
A blank `id_calendar` means the department uses none, and the steps about it are skipped.

- The title is the duty's name. The description names the doctor, the 代理候補 (who answered 可/希望 and
  don't have the slot; where a qualification matters, those like this doctor first, the others in
  parentheses) and where to request a swap: the doctor's own page, in words and never as a link (for
  a Google-Form month, which has no such page, the rules' contact).
- Each event carries hidden properties (`dutyshift_slot`, `dutyshift_member`, `dutyshift_duty`) that say
  which slot and doctor it is for and what the rules said about the duty: name, hours, place.
  `compare_event` goes by them, so a renamed duty or other hours show up as changes. Events from
  before January 2027 are recognized by their title and the 「…先生ご担当」 their description starts
  with, and stay as they are until their doctor changes.
- Anything else on the calendar is left alone. But the properties don't say which department an event
  belongs to, so **every department needs a calendar of its own**.
- A duty belongs to the day it counts as, also when it starts after midnight.
- Existing events keep their old text, so January 2027's still link to the old swap form.

## External integrations

- **Google Drive**: the data store (below). Every read and write goes through
  `script/drive_io.py` (Python) or `DriveApp` (Apps Script).
- **Google Sheets**: `config/member` (roster tabs + `weekly`); `assignment_<yyyymm>` (the shared
  roster sheet); the leaders' sheet, read only.
- **Google Forms**:
  - The availability form in form mode. `_parse_form_responses` matches Japanese question-text
    substrings.
  - The standing swap-request form (superseded by the web app's 変更申請; read while
    `url_replace_form` is set), `dutyshift/result/replacement/replacement`. Its question
    titles 交代する日付 / 交代する業務 / 交代後の担当者（敬称略） are read verbatim.
- **Google Calendar**: [above](#the-shared-calendar).
- **Gmail**: four kinds of drafts, never sent: announcement, reminder, provisional roster and
  final roster. Scopes: `SCOPE_DRIVE_FORMS_GMAIL` for 調査 and 回答状況, `SCOPE_DRIVE_GMAIL` for
  the two notify drafts.
- **Google Apps Script**: the survey web app (see [above](#the-survey-web-app)).
- **GitHub Pages / Actions**: hosting of `web/index.html`.
- **OAuth**: per-user `InstalledAppFlow` (`get_credentials`). File locations come from
  `config.local.json`. Credentials never go to Drive or git. Each department registers its own OAuth
  client; Google Cloud's "personal" audience needs no review and its sign-in doesn't expire weekly,
  unlike an external app in testing (see the setup guide).

## Data storage

Nothing under the Drive `dutyshift` folder is in git. Everything is resolved **by name** through
the Drive API, so it works identically from any machine with access. There is no local mirror.

```
dutyshift/                         or config.local.json's root_folder
├── config/
│   ├── member                 Google Sheet: member_<yyyymm> tabs + weekly tab
│   ├── rules.json             the standard rules (none: the built-in default)
│   ├── rules_history/         rules_<yyyymmdd>_<hhmmss>.json: every version saved
│   ├── config.json            id_template_form, id_calendar, l_email_extra_fixed,
│   │                          url_replace_form (optional), url_webapp, url_page,
│   │                          id_ect_leader (the leaders' sheet)
│   ├── webform_index.json     web app: {members: [{id_member, token}], months: [{ym, title,
│   │                          deadline, members, closed_at?, swap?}] (newest first)}
│   ├── webform_pin.json       web app: salted hashes of the PINs (written by the script)
│   └── solver_presets.json    named 割当 presets
├── template/
│   └── announce.json, reminder.json, dropin.json, fixed.json
│                              {subject, body, button_label, ...}; str.format() templates
└── result/
    ├── replacement/replacement   the standing swap-request Google Form
    └── <yyyy>/<mm>/              one month (e.g. result/2027/01/)
        ├── rules.json            the rules the month goes by, {…, month_only, saved_at}
        ├── webform.json          web app: days, duties, sections, each doctor's starting answer
        ├── webform_response/     web app: <id_member>.json (latest) + history/
        ├── swap.json             web app: seats, holders, who can take over (after the roster is out)
        ├── swap_request/         web app: <id_member>.json (latest) + history/
        ├── swap_consent.json     web app: who was asked to take over what, and their answers (written by the script)
        ├── webform_links.csv     web app: every doctor's URL (operator-side)
        ├── form_<yyyymm>         Google Form (form mode only)
        ├── deadline.json         {str_deadline}
        ├── progress.json         {events: {assigned, replaced, sheet, dropin, calendar, fixed: UTC time}}
        ├── solver_params.json    the 割当 settings of the last successful run, and what the rules said then (base)
        ├── candidates.json       the rosters to choose from, if the last run made several
        ├── assignment_<yyyymm>   Google Sheet: ver.<yyyymmdd> roster tabs + score tab
        ├── *.csv                 the pipeline's live data (below)
        └── <prefix>_<timestamp>/ snapshot of one run: form_, clct_, asgn_, rplc_
```

Rules for this layout:
- `config.json` and the templates are read fresh on every call (`load_drive_config`,
  `load_email_template`). A missing file is an error, not a silent default; 設定 → 準備・接続先 creates
  starting ones. Templates may use `{deadline}`, `{year}`, `{month}`, `{button}`, in
  the personal survey emails `{name}`, and in the roster emails `{button_replace}`, which becomes plain
  text saying where to request swaps.
- `script/drive_io.py::month_folder_path(year, month)` is the single source of truth for the
  month-folder path, and `prep_drive_paths` resolves or creates it. Don't hand-build paths.
  `list_month_folders` walks the year/month hierarchy (skipping `replacement`) for cumulative
  scoring and month-boundary continuity.
- The timestamped snapshot folders are the system's only audit trail. Those of 割当 and 交代 hold a whole roster and a
  `note.json` saying what made it; 変更履歴 in the 割当 tab lists them.

**Local per-machine config**: `config.local.json` (gitignored; template
`config.local.example.json`) holds `credentials_path`/`token_path`, and optionally `root_folder`, for
somebody who makes several departments' rosters with one Google account. `AppState()` loads it
once (`drive_io.load_config()`), and every pipeline entry point takes it as its first argument,
`config`. Don't confuse it with Drive's `config/config.json`.

### Per-month CSVs

Every stage hands data to the next only through these files, so their schema is the real
interface between stages.

| Written by | Files |
|---|---|
| 調査 | `calendar.csv` (days), `date_duty.csv` (slots), `assign_manual.csv` (blank), `duty.csv` (what the survey asks), `form.csv` (the same per title, for people), `webform_links.csv` |
| 回答状況 (collect) | `availability.csv`, `availability_ratio.csv`, `availability_duty.csv`, `availability_member.csv`, `info.csv`, `member.csv` |
| 割当 | `assign_manual.csv` (pins), `member.csv`, `lim_hard.csv`/`lim_soft.csv` (limits and own targets), `lim_exact.csv` (stage 1's targets), `grp_score.csv`, `score_past.csv`, `score_current_plan.csv`/`score_total_plan.csv`, `closeduty.csv` |
| 割当 / 交代 (`save_results`) | `assign_date_duty.csv`, `assign.csv`, `assign_member.csv`, `assign_print.csv`, `score_current.csv`/`score_total.csv`, `score_print.csv`, `deviation.csv`/`deviation_summary.csv` |

Where `id_member` and `date_duty` live:
- **`date_duty` × member matrices** (`availability.csv`, `assign.csv`): the row index is
  the slot, and the columns are member IDs. CSV headers come back as strings, so always read
  these through `drive_io.read_member_matrix_csv`, which restores `int` labels. A `str` column
  would make `.loc[dd, id] = …` silently add a column.
- **Long tables** (`assign_manual.csv`, `assign_date_duty.csv`, `closeduty.csv`): `id_member` is a
  nullable column. `assign_date_duty.csv` has one row per seat, with `status` `assigned`, `skipped`
  (still to be found) or `unnecessary`, and is the source the other assignment views derive from.
  `assign_manual.csv` has one row per pinned doctor, so a slot can appear twice.
- **Member-per-row tables** (`lim_*`, `grp_score`, `score_*`, `assign_member`, `deviation*`,
  `availability_member`): `id_member` is always an explicit column on disk, never the index. Limit
  cells are written as `[1, 3]`.
- **Presentation files** (`assign_print.csv`, `score_print.csv`, `availability_duty.csv`,
  `availability_member.csv`): Japanese columns and names as text.
- `member.csv` is the roster snapshot later stages use, including 交代. Collecting writes it, and each
  optimizer run again, which reads the roster afresh.
- Rows and columns go by the rules the month had when the file was written. Readers go by the rules it
  has now, so they must cope with a class or an axis the file doesn't have.

## Operational cadence

Once a month, for next month:
1. In the 名簿 tab, prepare the roster. Update the `weekly` tab first if anyone's regular
   schedule changed.
2. In the 調査 tab, publish the survey and send the drafted emails from Gmail.
3. While answers come in, watch the 回答状況 tab and send reminders.
4. After the deadline, use 締め切って取り込む in the 回答状況 tab.
5. In the 割当 tab, pin slots, tune and run the optimizer until the roster is right.
6. In the 通知・公開 tab: update the sheet, send the provisional-roster email (this also opens swap
   requests on the doctors' pages), publish to the calendar, send the final email.
7. Until the end of that month, apply swaps in the 交代 tab. It checks this month and next month
   together.

A normal month needs no code change and no commit, and neither does a change of the department's
rules. Irregular periods (New Year, Golden Week, summer/winter vacation weeks) used to have their own
notebooks; those live in `arch/`. Now: yearly days off in the rules, pins, and rules for one month
only.

## Known issues / improvement ideas

These are observations from reading the code, offered as a starting point for discussion.

- **The rules are new.** In January 2027 everything that was fixed in code moved into the rules, and
  the optimizer, calendar and swap checks were rewritten to go by them. All of it has been run
  against stand-ins for Google, compared with the old code for the default department, and tried with
  the other templates and random rules. It has not been through a real month yet. Watch the first
  real run of each step, above all the first calendar publish and the first optimization.
- **The features of 2027-01-02 are newer still**: pairs, mix, hours, weekends off, several rosters, partial
  re-runs, versions, △, PIN, consent, exchanges, 集計, 印刷・共有. They were tried against stand-ins for Google and, for the page, in
  Chrome with `Code.gs` itself behind it, old and new versions mixed. The deployed script has none of them until the new
  `Code.gs` is pasted in.
- **The limit on hours, if only "if possible"**, adds up everybody's hours beyond it: it doesn't care
  whether one doctor has 20 too many or two have 10.
- **Never run on Windows.** Nothing known stands in the way (dates, fonts and paths are taken care
  of), but nobody has tried. The app launcher is Mac-only.
- **Google Form mode is the lesser one.** Its doctors have no personal page, so no swap requests, and
  it asks by title: no starting answers from the weekly schedule, no duties that take a qualification.
- **Manual Apps Script deployment.** `gas/` and the deployed script can drift: nothing checks
  that the deployed version matches the repo. `web/index.html` must likewise be rebuilt and
  merged after HTML changes. Clasp plus a version check (e.g. a version string in the payload,
  compared by the page) would catch drift. Order matters too: publishing a month before deploying
  a `Code.gs` that knows a new `webform.json` field goes unnoticed. With a duty that takes a
  qualification, the slots would not show and every candidate would count as 不可.
- **The leaders' sheet is free text.** Others keep it by hand, so a new way of writing a change
  can be misread or not read. A day that can't be read is only a warning in the 割当 log; check the
  listed leaders there. A new `FY<year>` tab is needed every April.
- **Assignment sheet tabs accumulate.** Every optimizer run and every swap application refreshes
  the sheet, and each refresh adds a `ver.<yyyymmdd>` tab. A busy month can collect many tabs.
  Consider updating the day's tab in place unless it was hand-edited, or pruning old ones.
- **Fragile Google-Form parsing (form mode and swap form).** `_parse_form_responses` and
  `script/replace.py::_read_form_requests` match exact Japanese question text. A wording change breaks
  parsing, with little structured error handling. The web app avoids this for both: it
  uses keyed JSON.
- **The old swap form is still live.** Calendar events published before swaps moved to the page (up
  to January 2027's) link to it, so it is read alongside the page. Once those months are over, delete
  `url_replace_form` from `config.json` and close the form.
- **Months before `progress.json`.** Steps with no file of their own show as 記録なし for months
  processed before the record existed. The re-optimize guard treats such months as "provisional
  roster already sent" to be safe.
- **No automated test suite.** There's no pytest or CI. The optimizer has no automated coverage.
  For the survey page, `gas/preview.py` and `build_page.py --api <mock>` allow manual checks. A
  stand-in for the Google clients in the repo would let the whole month be run as a test.
- **Three days off in a row** aren't treated specially: evening out who gets them is an old wish.
- **Duplicated logic in archived seasonal notebooks.** The per-season notebooks in `arch/`
  reimplement their own PuLP model and output handling.

Resolved earlier and kept here only as history (details are in git):
- hardcoded machine paths, replaced by Drive by name and `config.local.json`;
- monthly parameters edited in code, replaced by GUI inputs;
- ad hoc solver presets, replaced by presets, a per-month record and auto-defaults;
- a stale duplicate optimizer function, deleted;
- incomplete swap logic, replaced by the designation-pairing check (now on-call warnings in
  `script/swap.py`);
- swap requests by Google Form, replaced by 変更申請 on the personal page;
- calendar 代理候補 that always left out the roster's first doctor, fixed by sharing
  `swap_candidates`;
- no lockfile, replaced by `requirements.txt`;
- the Google-Form-only survey, replaced by the web app as default;
- the multi-account `/u/1/` failure, fixed by the static page;
- ECT当番 wishes taken from the 午前日直 answer, replaced by ECT slots of their own;
- the overlap rule lifted for everybody by pins of two different doctors, fixed;
- swaps applied with no check for overlapping duties, now warned about;
- duties, titles, scores and the rest of one department fixed in `script/parameter.py`, replaced by
  the rules;
- the start of the yearly scores moved by hand every April, now `general.score_start`;
- the calendar's events of the next month's first morning taken for this month's (publishing could
  delete them), fixed;
- answers written into the trash for up to 6 hours after a month's folder was deleted and made anew,
  fixed in `gas/Code.gs`.
