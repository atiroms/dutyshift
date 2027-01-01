"""Building blocks shared by the pipeline's steps: the solver, the month's roster of doctors and
its limits, the month's calendar and slots, earlier months, and writing / showing the results.
What a department's duties and rules are comes from script/rules.py's Rules, passed in as `rules`.
"""
import calendar, os, re, shutil, unicodedata
import numpy as np, pandas as pd
from pulp import LpSolutionIntegerFeasible, PULP_CBC_CMD, COIN_CMD
from script.drive_io import (
    read_csv, write_csv, read_gsheet, read_json, check_form_exists, list_gsheet_tabs,
    copy_gsheet_tab, list_month_folders, month_folder_path, get_services, prep_drive_paths,
    list_folder_files, find_file_id, read_member_matrix_csv, resolve_folder_id, SCOPE_DRIVE_FORMS, n_retry_api,
)
from script.rules import month_rules, parse_range, as_flag, split_date_duty, slot_of


###############################################################################
# Solver
###############################################################################
# Search-time budget per solve, in seconds, handed to CBC as `sec`. Both MILPs here normally
# finish in well under a minute; the budget exists so that a pathological instance degrades into
# "returns the best solution it has" instead of pinning the GUI's background worker thread
# indefinitely with no way to cancel it.
#
# It bounds CBC's branch-and-bound search, NOT wall-clock: CBC only checks it between nodes, and
# a measured run against a 600s budget took 1087s. Treat it as "stop looking soon", not as a
# guaranteed timeout.
SOLVER_TIME_LIMIT = 600

# Where to look for a natively built `cbc` before falling back to the one bundled with PuLP.
# PuLP 2.6.0's bundled macOS binary is x86_64-only, so on Apple Silicon it needs Rosetta -- without
# it every solve fails with "OSError: [Errno 86] Bad CPU type in executable". `brew install cbc`
# provides a native one; Homebrew's bin dirs are listed explicitly since a GUI launched outside a
# login shell may not have them on PATH.
CBC_SEARCH_PATH = os.pathsep.join([os.environ.get('PATH', ''), '/opt/homebrew/bin', '/usr/local/bin'])


def make_solver(time_limit=SOLVER_TIME_LIMIT, msg=False, gap=None, warm_start=False):
    """CBC, configured explicitly instead of relying on LpProblem.solve()'s bare default.

    Three reasons not to take the default: its log goes straight to stdout and floods the GUI's
    output pane; it has no search-time budget (see SOLVER_TIME_LIMIT); and it does not pin CBC's
    random seeds. That last one is not only about reproducibility -- both models here are heavily
    degenerate (large numbers of rosters are exactly equally good), so an unpinned CBC returns a
    different roster on every run, and on the count model it was also measurably slower and less
    reliable: n_member=50 solved to 132.975 in 41s with the seeds pinned, and to 132.982 (worse,
    and not proven optimal) in 1087s without.

    gap: stop at a solution known to be this close to the best. warm_start: begin with the values the
    variables have."""
    dict_option = dict(msg=msg, timeLimit=time_limit, gapAbs=gap, warmStart=warm_start, options=['randomSeed 1', 'randomCbcSeed 1'])
    path_cbc = shutil.which('cbc', path=CBC_SEARCH_PATH)
    return PULP_CBC_CMD(**dict_option) if path_cbc is None else COIN_CMD(path=path_cbc, **dict_option)


def warn_if_not_proven_optimal(prob, label):
    """Print a warning when a solve returned a feasible solution without proving it optimal.

    A CBC run stopped by SOLVER_TIME_LIMIT still reports LpStatus 'Optimal' -- PuLP only records
    the difference in `sol_status` -- so a `LpStatus[prob.status] == 'Optimal'` check alone cannot
    tell "this is the best roster" from "this is the best roster found before the clock ran out".
    Observed in practice: the same instance solved to 132.975 within the limit and to 132.982
    when the search was cut short, with no visible difference in status."""
    if prob.sol_status == LpSolutionIntegerFeasible:
        print('  [注意] ' + label + ': 計算時間の上限に達したため、最善とは確認できていない結果です。')
        return False
    return True


################################################################################
# Read response from Google forms
################################################################################
def read_form_response(services, path_form):
    service_drive = services.drive
    service_forms = services.forms

    # Check if form exists
    id_form = check_form_exists(service_drive, path_form)

    # Fetch the form metadata (to map questionId → question title)
    form = service_forms.forms().get(formId=id_form).execute(num_retries=n_retry_api)
    # Build a mapping of questionId → title
    qid2title = {}
    for item in form.get('items', []):
        if 'questionItem' in item:
            q = item['questionItem']['question']
            qid = q.get('questionId')
            title = item.get('title','')
            if qid:
                qid2title[qid] = title
        elif 'questionGroupItem' in item:
            questions = item['questionGroupItem']['questions']
            title = item.get('title','')
            for q in questions:
                qid = q.get('questionId')
                title_2 = q['rowQuestion'].get('title', '')
                if qid:
                    qid2title[qid] = title + '[' + title_2 + ']'

    # Pull all responses
    l_response = []
    l_timestamp = []
    page_token = None
    while True:
        resp = service_forms.forms().responses().list(
            formId=id_form,
            pageToken=page_token,
            pageSize=100  # up to 5000 max
        ).execute(num_retries=n_retry_api)
        for r in resp.get('responses', []):
            timestamp = r['lastSubmittedTime']
            # each answer is keyed by questionId
            ans = {}
            for qid, answer in r['answers'].items():
                # textAnswers vs choiceAnswers:
                if 'textAnswers' in answer:
                    # concatenate multiple text answers if any
                    vals = [t['value'] for t in answer['textAnswers']['answers']]
                    ans[qid] = ' | '.join(vals)
                elif 'choiceAnswers' in answer:
                    ans[qid] = answer['choiceAnswers']
                else:
                    # other types (e.g. fileUpload), fallback to raw
                    ans[qid] = str(answer)
            l_response.append(ans)
            l_timestamp.append(timestamp)
        page_token = resp.get('nextPageToken')
        if not page_token:
            break

    # Build DataFrame
    d_response = pd.concat([pd.DataFrame(columns=qid2title.keys()), pd.DataFrame.from_records(l_response)], axis=0)
    d_response.columns = qid2title.values()
    d_response = pd.concat([pd.DataFrame({'Timestamp': l_timestamp}), d_response], axis=1)

    return d_response


################################################################################
# Wire up Google Form navigation (goToSectionId) after the items it targets exist.
#
# The Forms API never lets a caller choose a new item's itemId (it's always server-generated,
# returned only in the createItem reply), and per-section "after this page" navigation can only
# be attached to a choice question's option -- there's no unconditional per-section default
# (PageBreakItem itself has no navigation field). So script/form.py::prepare_form builds a form
# in two passes: first create every item (name dropdown, per-section grids/questions, the
# section-end "next" question), then -- once every item's real itemId is known -- come back with
# the two functions below to fill in the goToSectionId values that couldn't be set at creation.
################################################################################

def generate_request_update_name_choices(id_form, service, d_member, dict_sectionid_title, id_item_name):
    """Build the single request that replaces the name dropdown's options with this month's
    active doctors, each option's goToSectionId routing to the Google Form section matching
    that doctor's title_short (dict_sectionid_title: title_short -> that section's pageBreakItem
    itemId, built from the rules' sections + the itemIds returned by the create pass -- see
    script/form.py::prepare_form; titles sharing a section map to the same id). Without this, a
    doctor who joined/left/changed title would need the form hand-edited.

    Returns (request, l_title_unmapped): l_title_unmapped lists the title_short value(s) of any
    active doctor not covered by dict_sectionid_title (a typo, or a title the rules don't have) --
    those doctors are silently excluded from the option list, so the caller should warn about them
    rather than let them quietly vanish from the form."""
    form = service.forms().get(formId=id_form).execute(num_retries=n_retry_api)
    position_item = next(i for i, itm in enumerate(form['items']) if itm['itemId'] == id_item_name)

    d_member_active = d_member.loc[d_member['active'] == True, :]
    l_title_unmapped = sorted(set(
        d_member_active.loc[~d_member_active['title_short'].isin(dict_sectionid_title.keys()), 'title_short'].tolist()
    ))
    d_member_mapped = d_member_active.loc[d_member_active['title_short'].isin(dict_sectionid_title.keys()), :]

    new_options = [
        {"value": row['name_jpn_full'], "goToSectionId": dict_sectionid_title[row['title_short']]}
        for _, row in d_member_mapped.iterrows()
    ]

    request = {
        "updateItem": {
            "location": {"index": position_item},
            "item": {
                "itemId": id_item_name,
                "questionItem": {"question": {"choiceQuestion": {"options": new_options}}}
            },
            "updateMask": "questionItem.question.choiceQuestion.options"
        }
    }
    return request, l_title_unmapped


def generate_request_update_section_nav(id_form, service, id_item_confirm, id_section_target):
    """Build the single request that points a section-end '次へ' confirmation question's one
    option at id_section_target (the closing survey section's itemId) -- see
    script/form.py::prepare_form. Mirrors generate_request_update_name_choices's shape."""
    form = service.forms().get(formId=id_form).execute(num_retries=n_retry_api)
    position_item = next(i for i, itm in enumerate(form['items']) if itm['itemId'] == id_item_confirm)

    request = {
        "updateItem": {
            "location": {"index": position_item},
            "item": {
                "itemId": id_item_confirm,
                "questionItem": {"question": {"choiceQuestion": {
                    "options": [{"value": "次へ", "goToSectionId": id_section_target}]
                }}}
            },
            "updateMask": "questionItem.question.choiceQuestion.options"
        }
    }
    return request


################################################################################
# The month's roster of doctors: config/member, a native Google Sheet with one tab per month
################################################################################
ROW_MEMBER_KEY = 3   # the tab's row (from 0) holding the column keys; the rows above are headings for people


def member_sheet_name(year, month):
    """Single source of truth for config/member's per-month tab naming convention (mirrors
    drive_io.py::month_folder_path's role for the Drive folder layout)."""
    return 'member_' + str(year).zfill(4) + str(month).zfill(2)


def cell_text(value):
    """A roster cell as text: '' for a blank one, '3' for 3 and 3.0."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return unicodedata.normalize('NFKC', str(value)).strip()


def read_member_tab(service_drive, service_sheets, id_config, year_plan, month_plan):
    """The month's roster tab as written: columns without a key and rows without an id_member are
    left out."""
    name_sheet = member_sheet_name(year_plan, month_plan)
    d_src = read_gsheet(service_sheets, service_drive, id_config, 'member', name_sheet, header=None)
    if len(d_src) <= ROW_MEMBER_KEY:
        raise ValueError('名簿の ' + name_sheet + ' タブの {} 行目に、列の記号（id_member など）がありません。'.format(ROW_MEMBER_KEY + 1))
    l_key = [cell_text(key) for key in d_src.iloc[ROW_MEMBER_KEY]]
    l_col = [i for i, key in enumerate(l_key) if key and key not in l_key[:i]]
    d_member = d_src.iloc[ROW_MEMBER_KEY + 1:, l_col].copy()
    d_member.columns = [l_key[i] for i in l_col]
    if 'id_member' not in d_member.columns or 'title_short' not in d_member.columns:
        raise ValueError('名簿の ' + name_sheet + ' タブの {} 行目に、id_member と title_short の列が必要です。'.format(ROW_MEMBER_KEY + 1))
    return d_member.loc[[cell_text(i) != '' for i in d_member['id_member']]].reset_index(drop=True)


def complete_member(d_member, rules):
    """A roster tab (read_member_tab) with every column the rules use, in one format: names, title
    and limits as text, qualifications and `active` as True/False. Returns (d_member, the keys of
    the columns the tab doesn't have). Those default to: active, no qualification, no limit,
    compared with everybody."""
    d = d_member.copy()
    l_missing = [key for key, _, _ in rules.member_columns() if key not in d.columns]

    def number(value):
        try:
            return int(float(cell_text(value)))
        except ValueError:
            raise ValueError('名簿の id_member「{}」が数字ではありません。'.format(value)) from None
    d['id_member'] = [number(i) for i in d['id_member']]
    d['active'] = [as_flag(v) for v in d['active']] if 'active' in d.columns else True
    set_active = set(d.loc[d['active'], 'id_member'])   # the same number on an old, inactive row is left out
    d = d.loc[d['active'] | ~(d['id_member'].isin(set_active) | d['id_member'].duplicated())].reset_index(drop=True)
    l_twice = d.loc[d['id_member'].duplicated(), 'id_member'].tolist()
    if l_twice:
        raise ValueError('名簿に同じ id_member の先生がいます: ' + '、'.join(str(i) for i in l_twice))

    def text(key, default):
        return [cell_text(v) or default for v in d[key]] if key in d.columns else default
    for key in ('name_jpn', 'name_jpn_full', 'email', 'title_short'):
        d[key] = text(key, '')
    d['name_jpn_full'] = [full.replace('　', ' ') or name for full, name in zip(d['name_jpn_full'], d['name_jpn'])]
    d['name_jpn'] = [name or full.split(' ')[0] for full, name in zip(d['name_jpn_full'], d['name_jpn'])]
    for key, _, kind in rules.member_columns():
        if kind == 'flag':
            d[key] = [as_flag(v) for v in d[key]] if key in d.columns else False
        elif kind in ('limit', 'leader', 'team'):
            d[key] = text(key, '-')
        elif kind == 'group':
            # An entirely blank column says no more than a missing one
            d[key] = text(key, '-') if key in d.columns and any(cell_text(v) for v in d[key]) else '1'
    return d, l_missing


def read_member(service_drive, service_sheets, id_config, year_plan, month_plan, rules):
    """The month's roster, one row per doctor (also those not active): see complete_member."""
    return complete_member(read_member_tab(service_drive, service_sheets, id_config, year_plan, month_plan), rules)[0]


def active_members(d_member):
    return d_member.loc[[as_flag(v) for v in d_member['active']]].reset_index(drop=True)


def ensure_member_sheet(service_drive, service_sheets, id_config, year_plan, month_plan):
    """Best-effort: if config/member doesn't yet have a tab for year_plan/month_plan, copy the
    nearest prior member_<yyyymm> tab (skipping gaps) as a starting point for that month's
    per-doctor edits. Never overwrites an existing tab, never raises -- this is a convenience, not
    a required step. Prints a one-line status regardless of outcome."""
    name_dst = member_sheet_name(year_plan, month_plan)
    try:
        l_sheet = list_gsheet_tabs(service_sheets, service_drive, id_config, 'member')
    except Exception:
        print('[注意] 名簿シート（config/member）を読めないため、この月のタブを確認できませんでした。')
        return

    if name_dst in l_sheet:
        print('名簿に、この月のタブ（' + name_dst + '）がすでにあります。')
        return

    l_ym_before = sorted(name[7:] for name in l_sheet if re.fullmatch(r'member_\d{6}', name) and name < name_dst)
    if not l_ym_before:
        print('[注意] ' + name_dst + ' のもとにする、前の月のタブがありません。')
        return

    name_src = 'member_' + l_ym_before[-1]
    result = copy_gsheet_tab(service_sheets, service_drive, id_config, 'member', name_src, name_dst)
    if result == 'copied':
        print('名簿の ' + name_src + ' タブを、' + name_dst + ' にコピーしました。')
    else:
        print('[注意] 名簿の ' + name_src + ' タブを、' + name_dst + ' にコピーできませんでした（' + result + '）。')


def parse_limit(value):
    """A limit cell of the roster -> (the doctor's own target, limit), each (min, max) or None:
    '3' exactly 3; '1-3' between 1 and 3; '2(1-3)' the same, aiming at 2; '-' or blank no limit.
    '--' and '〜' also work as the range sign: Google Sheets turns a typed 1-3 into a date."""
    text = cell_text(value)
    if text in ('', '-'):
        return None, None
    match = re.fullmatch(r'([^()]*)\(([^()]*)\)', text)
    l_part = [None if part.strip() in ('', '-') else parse_range(part) for part in (match.groups() if match else ('', text))]
    if any(part and part[1] > 1000 for part in l_part):
        raise ValueError('「{}」は日付に変換された値のようです。「1〜3」のように「〜」で書いてください'.format(text))
    return tuple(l_part)


def split_lim(d_member, rules):
    """The roster's limits: (d_lim_hard, d_lim_soft), one row per id_member, one column per class of
    duties, each cell [min, max] ([NaN, NaN]: none); soft is the doctor's own target. ValueError
    naming the cell if one can't be read."""
    dict_hard, dict_soft = {}, {}
    for key, c in rules.classes.items():
        l_cell = []
        for name, value in zip(d_member['name_jpn_full'], d_member[key]):
            try:
                l_cell.append(parse_limit(value))
            except ValueError as err:
                raise ValueError('名簿の {} の「{}」（{} 列）: {}'.format(name, c['name'], key, err)) from None
        dict_hard[key] = [list(hard or (np.nan, np.nan)) for _, hard in l_cell]
        dict_soft[key] = [list(soft or (np.nan, np.nan)) for soft, _ in l_cell]
    l_id = d_member['id_member'].tolist()
    return tuple(pd.DataFrame(d, index=l_id, columns=list(rules.classes)) for d in (dict_hard, dict_soft))


def score_groups(d_member, rules):
    """Who is compared with whom on each axis: {axis: {group: [id_member, ...]}} from the roster's
    grp_<axis> columns; '-' or blank: with nobody."""
    return {axis: {group: d['id_member'].tolist() for group, d in d_member.groupby('grp_' + axis) if group not in ('', '-')}
            for axis in rules.axes}


################################################################################
# Drive-backed app config (dutyshift/config/config.json) and email templates
# (dutyshift/template/<name>.json)
#
# Google resource IDs and every notification email's wording live on Drive so an admin can edit
# them without a code change, and every pipeline call reads them fresh -- nothing is cached
# across calls. Neither loader has a code-side default: config.json and each template file must
# exist on Drive, and a missing one is an error, not a silently-created fallback. (A new
# department gets starting ones from the GUI's 設定 tab, script/first_setup.py.)
################################################################################
def load_drive_config(service_drive, id_config):
    """Read dutyshift/config/config.json: id_calendar (the Google Calendar the roster is published
    to), l_email_extra_fixed (extra Bcc recipients of the final-roster email), url_webapp and
    url_page (the survey web app, see script/webform.py::survey_base_url), id_ect_leader (the
    sheet script/ect_leader.py reads), id_template_form (the empty settings-only Google Form each
    month's form is copied from, see script/form.py) and url_replace_form (the old standing
    swap-request Google Form: read by the 交代 tab as long as it is set, linked from nowhere any
    more). Raises FileNotFoundError if config.json doesn't exist on Drive -- any Drive access
    error (auth, network) propagates as-is from read_json."""
    dict_config = read_json(service_drive, id_config, 'config.json', default=None)
    if dict_config is None:
        raise FileNotFoundError('Drive に config/config.json がありません（「設定」タブの「準備・接続先」で作成できます）。')
    return dict_config


# Each dutyshift/template/<name>.json entry is {'subject', 'body', 'button_label', ...}:
# 'subject' and 'body' are str.format() templates. 'button_label' is the visible text of the
# HTML button script/parameter.py::str_email_button_html renders in place of {button} (linking to
# the survey page or form, or to the assignment Google Sheet). Each caller passes its fields
# whether or not the subject/body uses them, so an admin can add/remove any of those on Drive
# without a code change.
def load_email_template(service_drive, id_template, name):
    """Read one email template (subject/body/button_label) from dutyshift/template/<name>.json.
    Called fresh on every button click, so an admin's edit on Drive takes effect on the very next
    click. Raises FileNotFoundError if the file doesn't exist on Drive -- any Drive access error
    (auth, network) propagates as-is from read_json."""
    dict_template = read_json(service_drive, id_template, name + '.json', default=None)
    if dict_template is None:
        raise FileNotFoundError('Drive に、メールの文面 template/' + name + '.json がありません（「設定」タブの「準備・接続先」で作成できます）。')
    return dict_template


################################################################################
# The month's calendar and slots (a slot: one duty on one day, '<date>_<duty>')
################################################################################
def prep_calendar(dp, rules, l_holiday, dict_date, year_plan, month_plan):
    """Work out which duties the month has and start its files: calendar.csv, date_duty.csv (one
    row per slot) and a blank assign_manual.csv. dict_date: {duty: days picked by hand}. Returns
    (d_cal, d_slot)."""
    d_cal = rules.calendar_table(year_plan, month_plan, l_holiday, dict_date)
    d_slot = rules.slot_table(d_cal)
    d_assign_manual = pd.DataFrame({'date_duty': d_slot['date_duty'], 'id_member': None})
    for id_folder in dp.l_id_write:
        write_csv(dp.service_drive, id_folder, 'calendar.csv', d_cal, index=False)
        write_csv(dp.service_drive, id_folder, 'date_duty.csv', d_slot, index=False)
        write_csv(dp.service_drive, id_folder, 'assign_manual.csv', d_assign_manual, index=False)
    return d_cal, d_slot


def read_slots(dp, rules):
    """(d_cal, d_slot) of a month whose survey is out. Raises FileNotFoundError before that."""
    d_slot = read_csv(dp.service_drive, dp.id_month, 'date_duty.csv')
    d_cal = read_csv(dp.service_drive, dp.id_month, 'calendar.csv')
    return d_cal, rules.annotate(d_slot, d_cal)


def parse_slots(l_text, rules, l_date_duty):
    """Slots typed by hand -> (their keys, the texts naming none): '23日午前日直', '23_午前日直' or '23_am'
    one slot, '23日' or '23' every slot of the 23rd."""
    dict_name = {cell_text(name): duty for duty in rules.l_duty for name in (duty, rules.short[duty], rules.label[duty])}
    l_found, l_unknown = [], []
    for text in l_text:
        match = re.fullmatch(r'(\d+)\s*(.*)', cell_text(text))
        name = re.sub(r'^[日_]\s*', '', match.group(2)) if match else ''
        duty = dict_name.get(name) or (dict_name.get(match.group(2)) if match else None)   # '8日直': 日 is the name's own
        l_key = [dd for dd in l_date_duty if match and split_date_duty(dd)[0] == int(match.group(1))
                 and (not name or split_date_duty(dd)[1] == duty)]
        l_found += [dd for dd in l_key if dd not in l_found]
        if not l_key:
            l_unknown.append(str(text))
    return l_found, l_unknown


################################################################################
# Doctors fixed to slots by hand (assign_manual.csv), on the 割当 tab
################################################################################
def read_manual_assign(service_drive, id_month):
    """{date_duty: [id_member, ...]}."""
    d_manual = read_csv(service_drive, id_month, 'assign_manual.csv')
    dict_pin = {}
    for date_duty, id_member in zip(d_manual['date_duty'], d_manual['id_member']):
        if not pd.isna(id_member) and int(id_member) not in dict_pin.setdefault(slot_of(date_duty), []):
            dict_pin[slot_of(date_duty)].append(int(id_member))
    return {date_duty: l_id for date_duty, l_id in dict_pin.items() if l_id}


def write_manual_assign(config, year_plan, month_plan, dict_pin):
    """Replace the month's assign_manual.csv by dict_pin ({date_duty: [id_member, ...]}): one row
    per doctor, and a blank one for every other slot."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='asgn', make_data_dir=False)
    l_date_duty = read_csv(services.drive, dp.id_month, 'date_duty.csv')['date_duty'].tolist()
    l_row = [(date_duty, id_member) for date_duty in l_date_duty for id_member in dict_pin.get(date_duty) or [None]]
    write_csv(services.drive, dp.id_month, 'assign_manual.csv', pd.DataFrame(l_row, columns=['date_duty', 'id_member']), index=False)


################################################################################
# Earlier months
################################################################################
def previous_month(year, month):
    return (year, month - 1) if month > 1 else (year - 1, 12)


def read_roster(service_drive, id_month):
    """A month's assign_date_duty.csv: one row per doctor of each slot (the second one's date_duty
    is '<slot>_2'), and one for a slot nobody has. status: 'assigned', 'skipped' (nobody found yet)
    or 'unnecessary'."""
    d_roster = read_csv(service_drive, id_month, 'assign_date_duty.csv')
    if 'status' not in d_roster.columns:    # an older format
        d_roster['status'] = ['assigned' if cnt == 1 else 'unnecessary' for cnt in d_roster['cnt']]
    return d_roster


def roster_by_slot(d_roster):
    """{slot: [id_member, ...]} of every slot, [] where nobody is assigned."""
    dict_slot = {}
    for date_duty, id_member in zip(d_roster['date_duty'], d_roster['id_member']):
        l_id = dict_slot.setdefault(slot_of(date_duty), [])
        if not pd.isna(id_member):
            l_id.append(int(id_member))
    return dict_slot


def prep_assign_previous(dp, year_plan, month_plan):
    """Who had which duties at the end of the month before: {(day, duty): {id_member, ...}}, days
    counted back from this month's 1st (0: the last day of the month before). Empty without a
    roster for that month."""
    year, month = previous_month(year_plan, month_plan)
    if '{}{:02d}'.format(year, month) not in list_month_folders(dp.service_drive, dp.id_root):
        return {}
    id_month = resolve_folder_id(dp.service_drive, month_folder_path(year, month), cache=dp.cache)
    if find_file_id(dp.service_drive, id_month, 'assign_date_duty.csv') is None:
        print('  前の月（{}年{}月）の割当がないため、月をまたぐ間隔は考慮しません。'.format(year, month))
        return {}
    n_day, dict_previous = calendar.monthrange(year, month)[1], {}
    for date_duty, l_id in roster_by_slot(read_roster(dp.service_drive, id_month)).items():
        date, duty = split_date_duty(date_duty)
        if l_id:
            dict_previous[(date - n_day, duty)] = set(l_id)
    return dict_previous


def past_score(dp, l_member, rules, year_plan, month_plan):
    """Each doctor's scores added up from rules.score_start to the month before: id_member and one
    column per axis."""
    ym_start = '{}{:02d}'.format(*rules.score_start(year_plan, month_plan))
    ym_plan = '{}{:02d}'.format(year_plan, month_plan)
    dict_score = {id_member: dict.fromkeys(rules.axes, 0.0) for id_member in l_member}
    for ym in list_month_folders(dp.service_drive, dp.id_root):
        if not ym_start <= ym < ym_plan:
            continue
        id_month = resolve_folder_id(dp.service_drive, month_folder_path(int(ym[:4]), int(ym[4:])), cache=dp.cache)
        if find_file_id(dp.service_drive, id_month, 'assign_date_duty.csv') is None:
            print('  {}年{}月の割当がないため、点数の累計に含めません。'.format(int(ym[:4]), int(ym[4:])))
            continue
        set_holiday = set()
        if rules.scores_by_holiday:
            d_cal = read_csv(dp.service_drive, id_month, 'calendar.csv')
            set_holiday = set(d_cal.loc[d_cal['holiday'] == True, 'date'])
        for date_duty, l_id in roster_by_slot(read_roster(dp.service_drive, id_month)).items():
            date, duty = split_date_duty(date_duty)
            for id_member in l_id:
                for axis in (rules.axes if id_member in dict_score else ()):
                    dict_score[id_member][axis] += rules.score(axis, duty, date in set_holiday)
    return pd.DataFrame([{'id_member': i, **dict_score[i]} for i in l_member], columns=['id_member'] + list(rules.axes))


################################################################################
# Results
################################################################################
def assignment_table(rules, d_cal, d_roster, dict_name):
    """The roster as people read it (the 調整結果 sheet, assign_print.csv): (header, rows, merges).
    One row per day, one column per rules.sheet entry after the date. merges: for each row, the
    (first, last) columns that show the very same duty and read better as one cell."""
    dict_cell = {}   # (date, duty) -> [name, ...]
    for date, duty, id_member, status in zip(d_roster['date'], d_roster['duty'], d_roster['id_member'], d_roster['status']):
        if status != 'unnecessary':
            name = '(未定)' if pd.isna(id_member) else dict_name.get(int(id_member), str(int(id_member)))
            dict_cell.setdefault((int(date), duty), []).append(name)
    header, rows, merges = ['日付'] + [column['name'] for column in rules.sheet], [], []
    for _, day in d_cal.iterrows():
        l_held = [[duty for duty in column['duties'] if (int(day['date']), duty) in dict_cell] for column in rules.sheet]
        rows.append([day['title_date']] + [
            '、'.join('、'.join(dict_cell[int(day['date']), duty]) + rules.duty[duty]['mark'] for duty in l_duty) for l_duty in l_held])
        l_merge = []
        for i in range(1, len(l_held)):
            if l_held[i] and l_held[i] == l_held[i - 1]:
                if l_merge and l_merge[-1][1] == i:
                    l_merge[-1] = (l_merge[-1][0], i + 1)
                else:
                    l_merge.append((i, i + 1))
        merges.append(l_merge)
    return header, rows, merges


def save_results(dp, rules, d_roster, d_slot, d_cal, d_member, d_availability, d_target, d_lim_hard, d_score_past):
    """Write a roster (assign_date_duty.csv) and everything worked out from it: who has what, how
    that compares with the targets and limits, and the scores. Used for a new roster and after
    swaps. Returns the deviations: id_member, name_jpn, class_duty, deviation_exact (from the
    target), deviation_hard (beyond the limit)."""
    dict_assign = {key: l_id for key, l_id in roster_by_slot(d_roster).items()}
    set_assigned = {i for l_id in dict_assign.values() for i in l_id}
    d_member = d_member.loc[[as_flag(a) or i in set_assigned for i, a in zip(d_member['id_member'], d_member['active'])]]
    l_id, l_class, l_axis = [int(i) for i in d_member['id_member']], list(rules.classes), list(rules.axes)
    dict_name = dict(zip(l_id, d_member['name_jpn']))
    d_slot = d_slot.sort_values('date', kind='stable')
    dict_slot = {i: d_slot.loc[[i in dict_assign.get(key, ()) for key in d_slot['date_duty']]] for i in l_id}

    d_assign = pd.DataFrame({i: d_slot['date_duty'].isin(dict_slot[i]['date_duty']).tolist() for i in l_id}, index=d_slot['date_duty'].tolist())
    header, rows, _ = assignment_table(rules, d_cal, d_roster, dict_name)
    d_answer = d_availability.reindex(columns=l_id)

    def n_answer(i, answer):
        return sum(d_answer.at[key, i] == answer for key in dict_slot[i]['date_duty'] if key in d_answer.index)
    d_assign_member = pd.DataFrame([{'id_member': i, 'name_jpn': dict_name[i], 'duty_all': ', '.join(dict_slot[i]['date_duty']),
                                     'cnt_all': len(dict_slot[i]), 'cnt_opt': n_answer(i, 2), 'cnt_sub': n_answer(i, 1)} for i in l_id])

    l_deviation = []
    for i in l_id:
        for key in l_class:
            cnt = int(dict_slot[i]['class_' + key].sum())
            target = d_target.loc[i, key] if i in d_target.index and key in d_target.columns else np.nan
            low, high = d_lim_hard.loc[i, key] if i in d_lim_hard.index and key in d_lim_hard.columns else (np.nan, np.nan)
            l_deviation.append([i, dict_name[i], key, 0 if np.isnan(target) else int(cnt - target),
                                0 if np.isnan(low) else int(max(0, cnt - high) - max(0, low - cnt))])
    d_deviation = pd.DataFrame(l_deviation, columns=['id_member', 'name_jpn', 'class_duty', 'deviation_exact', 'deviation_hard'])
    d_summary = d_deviation.loc[(d_deviation['deviation_exact'] != 0) | (d_deviation['deviation_hard'] != 0)].reset_index(drop=True)
    d_wide = d_member[['id_member', 'name_jpn']].reset_index(drop=True)
    for suffix in ('exact', 'hard'):
        for key in l_class:
            d_wide[key + '_' + suffix] = d_deviation.loc[d_deviation['class_duty'] == key, 'deviation_' + suffix].tolist()

    d_score = pd.DataFrame([[i] + [dict_slot[i]['score_' + axis].sum() for axis in l_axis] for i in l_id], columns=['id_member'] + l_axis)
    d_past = d_score_past.set_index('id_member').reindex(index=l_id, columns=l_axis).fillna(0).reset_index(drop=True)
    d_total = pd.concat([d_score['id_member'], d_score[l_axis] + d_past], axis=1)
    d_score_print = pd.concat([d_score['id_member'], pd.Series(d_member['name_jpn_full'].tolist(), name='name_jpn'),
                               d_score[l_axis].add_prefix('score_'), d_total[l_axis].add_prefix('score_sigma_')], axis=1)

    for id_folder in dp.l_id_write:
        write_csv(dp.service_drive, id_folder, 'assign_date_duty.csv', d_roster, index=False)
        write_csv(dp.service_drive, id_folder, 'assign.csv', d_assign, index=True)
        for name, d in [('assign_print', pd.DataFrame(rows, columns=header)), ('assign_member', d_assign_member), ('deviation', d_wide),
                        ('deviation_summary', d_summary), ('score_current', d_score), ('score_total', d_total), ('score_print', d_score_print)]:
            write_csv(dp.service_drive, id_folder, name + '.csv', d, index=False)
    return d_summary


def print_candidates(rules, d_roster, d_slot, d_member, d_availability, d_deviation, d_closeduty, month):
    """Say where the roster misses a target or puts duties close together, and who could take over."""
    dict_assign = roster_by_slot(d_roster)
    dict_name = dict(zip(d_member['id_member'], d_member['name_jpn']))
    dict_duty = {m['id_member']: set(rules.member_duties(m)) for _, m in d_member.iterrows()}

    def free(key):
        """Who answered 可/希望 for a slot, may take it, and doesn't have it."""
        return [i for i in dict_name if d_availability.at[key, i] > 0 and split_date_duty(key)[1] in dict_duty[i]
                and i not in dict_assign.get(key, ())]

    def say(l_key):
        for key in l_key:
            print('    {} → {}'.format(rules.slot_label(month, key), '、'.join(dict_name[i] for i in free(key)) or '（候補なし）'))

    print('\n目標回数とのずれ:' + ('' if len(d_deviation) else ' なし'))
    for _, row in d_deviation.iterrows():
        n, over, l_key = row['deviation_exact'] or row['deviation_hard'], row['deviation_hard'], \
            d_slot.loc[d_slot['class_' + row['class_duty']], 'date_duty']
        print('  {}「{}」{:+d} 回{}。{}'.format(
            row['name_jpn'], rules.classes[row['class_duty']]['name'], n, '（上限を {} 回超過）'.format(over) if over > 0 else
            '（下限に {} 回不足）'.format(-over) if over < 0 else '', '代われる先生:' if n > 0 else '入れる枠:'))
        if n > 0:
            say(key for key in l_key if row['id_member'] in dict_assign.get(key, ()))
        else:
            print('    ' + ('、'.join(rules.slot_label(month, key) for key in l_key if row['id_member'] in free(key)) or '（なし）'))
    print('\n間隔の近い担当:' + ('' if len(d_closeduty) else ' なし'))
    for name, d in d_closeduty.groupby('name_jpn', sort=False):
        print('  {}。代われる先生:'.format(name))
        say(slot_of(key) for key in d['date_duty'])
    print()


################################################################################
# What the 割当 tab shows
################################################################################
def load_assign_view(config, year_plan, month_plan):
    """Read-only: everything the 割当 tab's roster grid shows, in one call. Returns
    {'rules': the month's Rules,
     'slots': [{'date_duty', 'date', 'duty', 'holiday', 'cnt_min', 'cnt_max'}],
     'members': {id_member: {'name': short, 'full': full name}} (active doctors),
     'manual': {date_duty: [id_member, ...]} (assign_manual.csv),
     'availability': {date_duty: {id_member: 0/1/2}} or {} before "Collect",
     'assign': {date_duty: [(id_member or None, status), ...]} or {} before "Assign",
     'counts': [{'id_member', 'name', 'cnt', 'duties'}] or [],
     'warnings': [str] (target deviations, close duties, unfilled slots)}.
    Raises if date_duty.csv is missing (the survey for this month hasn't been made yet)."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='asgn', make_data_dir=False)
    rules = month_rules(dp)
    l_name = {f['name'] for f in list_folder_files(services.drive, dp.id_month)}

    _, d_slot = read_slots(dp, rules)
    slots = [{'date_duty': r['date_duty'], 'date': int(r['date']), 'duty': r['duty'], 'holiday': bool(r['holiday']),
              'cnt_min': int(r['cnt_min']), 'cnt_max': int(r['cnt_max'])} for _, r in d_slot.iterrows()]
    d_member = active_members(read_member(dp.service_drive, dp.service_sheets, dp.id_config, year_plan, month_plan, rules))
    members = {int(r['id_member']): {'name': r['name_jpn'], 'full': r['name_jpn_full']} for _, r in d_member.iterrows()}
    manual = read_manual_assign(services.drive, dp.id_month) if 'assign_manual.csv' in l_name else {}

    availability = {}
    if 'availability.csv' in l_name:
        d_av = read_member_matrix_csv(services.drive, dp.id_month, 'availability.csv')
        availability = {dd: {int(i): int(v) for i, v in row.items() if not pd.isna(v)} for dd, row in d_av.iterrows()}

    def label(date_duty):
        return rules.slot_label(month_plan, date_duty)
    assign, counts, warnings = {}, [], []
    if 'assign_date_duty.csv' in l_name:
        d_roster = read_roster(services.drive, dp.id_month)
        for _, r in d_roster.iterrows():
            assign.setdefault(slot_of(r['date_duty']), []).append((None if pd.isna(r['id_member']) else int(r['id_member']), r['status']))
        l_skipped = [dd for dd, l in assign.items() if any(status == 'skipped' for _, status in l)]
        if l_skipped:
            warnings.append('担当者を決められなかった枠: ' + '、'.join(label(dd) for dd in l_skipped))
        if 'assign_member.csv' in l_name:
            d_cnt = read_csv(services.drive, dp.id_month, 'assign_member.csv')
            for _, r in d_cnt.iterrows():
                if int(r['id_member']) in members:
                    l_duty = [] if pd.isna(r['duty_all']) else str(r['duty_all']).split(', ')
                    counts.append({'id_member': int(r['id_member']), 'name': r['name_jpn'],
                                   'cnt': 0 if pd.isna(r['cnt_all']) else int(r['cnt_all']),
                                   'duties': '、'.join(label(dd) for dd in sorted(l_duty, key=split_date_duty))})
        if 'deviation_summary.csv' in l_name:
            d_dev = read_csv(services.drive, dp.id_month, 'deviation_summary.csv')
            for _, r in d_dev.iterrows():
                name = '{} {}'.format(r['name_jpn'], rules.classes.get(r['class_duty'], {}).get('name') or r['class_duty'])
                hard, exact = int(r['deviation_hard']), int(r['deviation_exact'])
                if hard > 0:
                    warnings.append('{}: 上限を {} 回超えています'.format(name, hard))
                elif hard < 0:
                    warnings.append('{}: 下限に {} 回足りません'.format(name, -hard))
                elif exact:
                    warnings.append('{}: 目標回数より {} 回{}'.format(name, abs(exact), '多い' if exact > 0 else '少ない'))
        if 'closeduty.csv' in l_name:
            d_close = read_csv(services.drive, dp.id_month, 'closeduty.csv')
            for name, d in d_close.groupby('name_jpn', sort=False):
                warnings.append('{}: 間隔の近い担当 {}'.format(name, '、'.join(label(dd) for dd in d['date_duty'])))
    return {'rules': rules, 'slots': slots, 'members': members, 'manual': manual, 'availability': availability,
            'assign': assign, 'counts': counts, 'warnings': warnings}
