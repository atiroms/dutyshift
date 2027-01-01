
###############################################################################
# Google Drive-backed data I/O layer
#
# Replaces local-filesystem data storage (previously a Dropbox-synced folder resolved via a
# hardcoded, machine-specific `lp_root` path list) with direct Google Drive API access. No
# local file mirror is used for shared/production data: a Drive folder named "dutyshift" (or
# config.local.json's "root_folder") is resolved by name from My Drive, which is identical from
# every machine/account with access -- there is nothing machine-specific left to configure beyond
# where local OAuth credential files live (see load_config()/config.local.json).
#
# Layout. Paths handed to the functions here are relative to the first folder:
#   dutyshift/                    the app's folder
#     config/                     member (doctor roster, native Google Sheet -- one tab per
#                                  month, see script/helper.py::member_sheet_name), config.json,
#                                  rules.json (script/rules.py), ...
#     template/                   wording of the notification emails
#     result/<year>/<month>/      live per-month data (CSVs, JSONs, the survey)
#       result/<prefix>_<timestamp>/   timestamped snapshot of each pipeline run
#
# Every function here is pure I/O plumbing -- no pipeline/scheduling logic lives in this
# module.
###############################################################################

import os, io, json, datetime
from pathlib import Path
from dataclasses import dataclass

import pandas as pd
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload


###############################################################################
# OAuth scopes
###############################################################################
# The two identical scope lists previously duplicated in script/helper.py and script/form.py
# are centralized here. script/notify.py's Calendar scope is legitimately different and stays
# separate.
SCOPE_DRIVE_FORMS = ['https://www.googleapis.com/auth/drive', 'https://www.googleapis.com/auth/forms.body']
SCOPE_DRIVE_CALENDAR = ['https://www.googleapis.com/auth/drive', 'https://www.googleapis.com/auth/calendar']
# Used only by script/form.py::prepare_form, which is the only stage that drafts a notification
# email -- principle of least privilege, no other stage needs Gmail access. gmail.compose is the
# minimal Gmail scope that permits creating a draft; Gmail's scope model has no narrower
# "draft-only, can never send" option, so the "never auto-send" guarantee is enforced entirely
# at the code level (nothing in this codebase ever calls a send/drafts.send endpoint).
SCOPE_DRIVE_FORMS_GMAIL = SCOPE_DRIVE_FORMS + ['https://www.googleapis.com/auth/gmail.compose']
# Used by script/notify.py's draft-notification actions (draft_dropin_notification/
# draft_fixed_notification), which need Drive (assignment sheet link, config/member,
# config/config.json, template/*.json) and Gmail (drafting) but neither Forms nor Calendar.
SCOPE_DRIVE_GMAIL = ['https://www.googleapis.com/auth/drive', 'https://www.googleapis.com/auth/gmail.compose']

# Union of every scope above, deduplicated, order preserved. Individual call sites still pass
# their own least-privilege scope list above (SCOPE_DRIVE_FORMS, etc.) -- that's what's checked
# against a cached token's recorded scopes and what a service client is nominally built for --
# but get_credentials always requests this full union whenever it actually has to run the
# interactive consent flow, regardless of which narrower scope triggered it. Otherwise, since a
# freshly-granted token's scope entirely replaces whatever was cached before, switching between
# e.g. a Calendar-needing stage and a Forms/Gmail-needing stage would perpetually re-trigger the
# browser flow, each grant narrowing the token back down and invalidating the other -- one scope
# never staying granted long enough to skip login on the next stage. Requesting the union instead
# means one consent (the GUI triggers it once, at startup -- see script/gui.py) ever needs a
# browser; every stage after that finds its own narrower scope already covered by the cached
# token and never prompts again.
SCOPE_ALL = list(dict.fromkeys(SCOPE_DRIVE_FORMS + SCOPE_DRIVE_CALENDAR + SCOPE_DRIVE_FORMS_GMAIL + SCOPE_DRIVE_GMAIL))


###############################################################################
# Transient-failure retry
###############################################################################
# Passed as num_retries to every Drive/Sheets API call in this module: googleapiclient's own
# randomized-exponential-backoff retry, which already treats 429/5xx (and 403 rateLimitExceeded/
# userRateLimitExceeded) as retriable. Google's frontend returns an occasional 502 "Bad Gateway"
# under load that has nothing to do with the request itself -- without this, one such blip on a
# single upload aborts the whole pipeline stage that was running. Mirrors what script/notify.py
# already does for Calendar (see script/parameter.py::n_retry_calendar).
#
# Note this retries creates as well as reads/overwrites. A retry only ever fires after an errored
# response, and Sheets rejects a duplicate tab title outright, so the realistic worst case is a
# same-named duplicate file/folder rather than corrupted data -- a better trade than aborting a
# stage mid-run.
n_retry_api = 5


###############################################################################
# Local per-machine config (config.local.json)
###############################################################################
# The Drive folder everything lives in. config.local.json's "root_folder" can name another one, for
# somebody who makes the rosters of several departments with one Google account.
ROOT_FOLDER = 'dutyshift'


def load_config():
    """Read config.local.json from the repo root. This is the only remaining
    machine-specific configuration -- where this machine's local OAuth credential/token files
    live (and, optionally, root_folder). Everything else (the shared Drive data) is resolved by
    name, not by path, and is therefore identical across machines."""
    global ROOT_FOLDER
    p_repo_root = Path(__file__).resolve().parents[1]
    p_config = p_repo_root / 'config.local.json'
    if not p_config.exists():
        raise FileNotFoundError(
            str(p_config) + ' がありません。config.local.example.json を config.local.json という名前でコピーし、'
            'credentials_path と token_path を書いてください。')
    with open(p_config, 'r', encoding='utf-8') as f:
        config = json.load(f)
    for key in ['credentials_path', 'token_path']:
        if key not in config:
            raise KeyError('config.local.json に ' + key + ' がありません。')
    ROOT_FOLDER = config.get('root_folder') or ROOT_FOLDER
    return config


###############################################################################
# Credentials and service construction
###############################################################################
def get_credentials(p_cred, p_token, l_scope):
    """Load and reuse an existing token, refreshing it if expired; only fall back to the
    interactive browser consent flow if no valid/refreshable token exists, OR the cached token
    was granted for a narrower scope than l_scope now needs. Unlike the old prep_api_creds
    (which unconditionally re-ran the full InstalledAppFlow every call), this means a normal run
    doesn't need a browser at all once token.json exists.

    When the interactive flow does run, it requests SCOPE_ALL (the union of every scope this app
    ever uses) rather than the l_scope that happened to trigger it -- see SCOPE_ALL's comment for
    why: granting only the narrower l_scope would overwrite whatever broader grant an earlier
    stage already had, so switching between stages that need different scopes would otherwise
    re-trigger the browser flow forever, each grant undoing the last. Requesting the union means
    one consent (normally triggered once, at GUI startup -- see script/gui.py) covers every
    stage for good, and only that first-ever grant on a machine needs a browser at all; every
    later call, from any stage, is satisfied by the same cached token.json refreshed locally.

    The narrower-scope check matters because Credentials.from_authorized_user_file(path, scopes)
    ADOPTS whatever `scopes` you pass in as the returned object's own .scopes -- it does not
    validate that against what's actually recorded in the file (google-auth only falls back to
    the file's own 'scopes' field when the scopes argument is None, which we never pass). A
    token cached before some new scope was added to l_scope would otherwise be silently reused
    or refreshed, producing credentials that report .scopes as the newly-requested (broader) set
    while the underlying refresh token is still only actually authorized, server-side, for the
    old (narrower) one -- Google's refresh endpoint can't expand a refresh token's scope after
    the fact. That surfaces later as a confusing insufficient-scope error from whichever API
    needed the new scope, not as an obvious auth failure here -- so check the file's own
    recorded scopes directly before trusting it."""
    creds = None
    if os.path.exists(p_token):
        try:
            with open(p_token, 'r') as f:
                dict_token_cached = json.load(f)
            l_scope_cached = dict_token_cached.get('scopes') or []
            if set(l_scope) <= set(l_scope_cached):
                # Load with the file's own full recorded scopes, not the narrower l_scope: the
                # token is written back below via creds.to_json(), which records creds.scopes --
                # loading with l_scope would narrow token.json down to this one stage's scope,
                # so the next stage needing a different scope (e.g. Calendar after a Gmail-only
                # draft) would find it "not covered" and re-trigger the browser login.
                creds = Credentials.from_authorized_user_file(p_token, l_scope_cached)
            # else: cached token doesn't cover everything l_scope now needs -- leave creds=None
            # so the interactive flow below runs and grants the full scope fresh.
        except (ValueError, OSError, json.JSONDecodeError):
            creds = None

    if creds and not creds.valid and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception:
            creds = None

    if not creds or not creds.valid:
        l_scope_grant = list(dict.fromkeys(list(l_scope) + SCOPE_ALL))
        flow = InstalledAppFlow.from_client_secrets_file(p_cred, l_scope_grant)
        creds = flow.run_local_server(port=0)

    with open(p_token, 'w') as token:
        token.write(creds.to_json())

    return creds


@dataclass
class DriveServices:
    drive: object
    forms: object
    calendar: object
    gmail: object
    sheets: object


_dict_service_cache = {}

def get_services(config, l_scope):
    """Build {drive, forms, calendar, gmail, sheets} service objects from one set of
    credentials, memoized per (scope-set, credentials path) so a pipeline stage authenticates
    once regardless of how many I/O calls it makes. Building a client here doesn't require its
    scope to have been granted -- only actually calling one of its methods does -- so all five
    are built unconditionally regardless of which scopes l_scope actually requested, same as
    before gmail was added. sheets needs no scope of its own: Google accepts the broad 'drive'
    scope (already in both SCOPE_DRIVE_FORMS and SCOPE_DRIVE_CALENDAR) for Sheets API calls
    too."""
    key = (tuple(sorted(l_scope)), config['credentials_path'])
    if key not in _dict_service_cache:
        creds = get_credentials(config['credentials_path'], config['token_path'], l_scope)
        _dict_service_cache[key] = DriveServices(
            drive=build('drive', 'v3', credentials=creds),
            # static_discovery=False: the Forms discovery document bundled with the pinned
            # google-api-python-client predates forms.setPublishSettings (used by
            # script/form.py::prepare_form), so fetch the live one instead.
            forms=build('forms', 'v1', credentials=creds, static_discovery=False),
            calendar=build('calendar', 'v3', credentials=creds),
            gmail=build('gmail', 'v1', credentials=creds),
            sheets=build('sheets', 'v4', credentials=creds),
        )
    return _dict_service_cache[key]


###############################################################################
# Check, create Google Drive folder/path
#
# Moved unchanged from script/helper.py, which is now imported from here instead of defining
# these itself.
###############################################################################
def check_gdrive_folder(service_drive, id_folder_parent, name_folder_child):
    q = (
        f"'{id_folder_parent}' in parents "
        f"and name = '{name_folder_child}' "
        "and mimeType = 'application/vnd.google-apps.folder' "
        "and trashed = false"
    )
    resp = service_drive.files().list(
        q=q,
        spaces='drive',
        fields='files(id, name)'
    ).execute(num_retries=n_retry_api)
    folder_old = resp.get('files', [])
    if folder_old:
        exist = True
        id_folder_child = folder_old[0]['id']
    else:
        exist = False
        id_folder_child = None

    return {'exist': exist, 'id_folder_child': id_folder_child}


def create_gdrive_folder(service_drive, id_folder_parent, name_folder_child):
    result = check_gdrive_folder(service_drive, id_folder_parent, name_folder_child)
    if result['exist']:
        new = False
        id_folder_child = result['id_folder_child']
    else:
        new = True
        id_folder_child = result['id_folder_child']
        folder_metadata = {
            'name': name_folder_child,                            # The folder name
            'mimeType': 'application/vnd.google-apps.folder',   # This tells Drive to make it a folder
            'parents': [id_folder_parent],
        }
        folder_new = service_drive.files().create(
            body=folder_metadata,
            fields='id,name'
        ).execute(num_retries=n_retry_api)
        id_folder_child = folder_new['id']

    return {'new': new, 'id_folder_child': id_folder_child}


def _folder_names(path):
    """The folders to go through from My Drive's root for a path relative to the app's folder."""
    return [ROOT_FOLDER] + [folder for folder in path.split('/') if folder != '']


def check_gdrive_path(service_drive, path, quiet=False):
    l_folder = _folder_names(path)
    root = service_drive.files().get(
        fileId='root',
        fields='id'
    ).execute(num_retries=n_retry_api)
    id_folder_parent = root.get('id')
    l_id_folder = [id_folder_parent]

    exist = True
    for folder in l_folder:
        result = check_gdrive_folder(service_drive, id_folder_parent, folder)
        if result['exist']:
            id_folder_parent = result['id_folder_child']
            l_id_folder.append(id_folder_parent)
        else:
            if not quiet:
                print('Drive に ' + '/'.join(l_folder) + ' がありません。')
            exist = False
            break

    return {'exist': exist, 'l_id_folder': l_id_folder}


def create_gdrive_path(service_drive, path):
    l_folder = _folder_names(path)
    root = service_drive.files().get(
        fileId='root',
        fields='id'
    ).execute(num_retries=n_retry_api)
    id_folder_parent = root.get('id')
    l_id_folder = [id_folder_parent]

    for folder in l_folder:
        result_folder = create_gdrive_folder(service_drive, id_folder_parent, folder)
        id_folder_parent = result_folder['id_folder_child']
        l_id_folder.append(id_folder_parent)
    return l_id_folder


def check_form_exists(service_drive, path_form):
    path_folder = '/'.join(path_form.split('/')[:-1])
    name_form = path_form.split('/')[-1]
    result_folder = check_gdrive_path(service_drive, path_folder)
    if result_folder['exist']:
        id_folder = result_folder['l_id_folder'][-1]
        resp = service_drive.files().list(
            q=(
                f"'{id_folder}' in parents "
                f"and name = '{name_form}' "
                "and mimeType = 'application/vnd.google-apps.form' "
                "and trashed = false"
            ),
            fields='files(id, name)',
            pageSize=1
        ).execute(num_retries=n_retry_api)
        if len(resp.get('files', [])) > 0:
            return resp.get('files', [])[0]['id']
        else:
            print('Drive に ' + name_form + '（Google Form）がありません。')
            return False
    else:
        return False


###############################################################################
# Per-call folder-ID cache and path resolution
#
# Deliberately per-call, not global/module-level: folder structure is created lazily during a
# run (create_gdrive_path), so a stale global cache could serve an id from before this run's
# own folder creation, or miss folders another process created concurrently. A cache created at
# the top of one pipeline-stage call and reused for that call's ~10-20 I/O sites turns what
# would be that many redundant files().list round trips into a small handful.
###############################################################################
class DriveFolderCache:
    def __init__(self):
        self._dict_id = {}

    def get_or_create(self, service_drive, path):
        if path not in self._dict_id:
            l_id_folder = create_gdrive_path(service_drive, path)
            self._dict_id[path] = l_id_folder[-1]
        return self._dict_id[path]

    def get_or_raise(self, service_drive, path):
        if path not in self._dict_id:
            result = check_gdrive_path(service_drive, path)
            if not result['exist']:
                raise FileNotFoundError('Drive に ' + '/'.join(_folder_names(path)) + ' がありません。')
            self._dict_id[path] = result['l_id_folder'][-1]
        return self._dict_id[path]


def resolve_folder_id(service_drive, path, create=False, cache=None):
    if cache is None:
        cache = DriveFolderCache()
    if create:
        return cache.get_or_create(service_drive, path)
    else:
        return cache.get_or_raise(service_drive, path)


###############################################################################
# CSV / Excel read-write against Google Drive
#
# Everything stays in memory (io.BytesIO/io.StringIO) -- no local temp files are used, so this
# introduces no new machine-specific coupling.
###############################################################################
def _find_file_id(service_drive, id_folder, filename):
    resp = service_drive.files().list(
        q=(
            f"'{id_folder}' in parents "
            f"and name = '{filename}' "
            "and trashed = false"
        ),
        fields='files(id, name)',
        pageSize=1
    ).execute(num_retries=n_retry_api)
    l_file = resp.get('files', [])
    return l_file[0]['id'] if l_file else None


def find_file_id(service_drive, id_folder, filename):
    """Id of the file named `filename` directly inside id_folder, or None -- silent, unlike
    check_form_exists, for callers that only need to know whether something is there."""
    return _find_file_id(service_drive, id_folder, filename)


def _download_bytes(service_drive, id_file):
    request = service_drive.files().get_media(fileId=id_file)
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk(num_retries=n_retry_api)
    buf.seek(0)
    return buf


def _upload_bytes(service_drive, id_folder, filename, buf, mimetype):
    media = MediaIoBaseUpload(buf, mimetype=mimetype, resumable=False)
    id_file = _find_file_id(service_drive, id_folder, filename)
    if id_file is None:
        body = {'name': filename, 'parents': [id_folder]}
        result = service_drive.files().create(body=body, media_body=media, fields='id').execute(num_retries=n_retry_api)
    else:
        # Upsert-by-name: overwrite the existing file's content, matching the old local
        # behavior where re-running a stage overwrote the CSVs already in p_month.
        result = service_drive.files().update(fileId=id_file, media_body=media, fields='id').execute(num_retries=n_retry_api)
    return result['id']


def get_file_web_link(service_drive, id_folder, filename):
    """Return the Drive webViewLink URL for `filename` in `id_folder`, or None if no such file
    exists yet. Used by script/notify.py's draft-notification actions to link to the
    'assignment_<yyyymm>' Google Sheet script/notify.py::create_assignment_sheet already
    created."""
    id_file = _find_file_id(service_drive, id_folder, filename)
    if id_file is None:
        return None
    return service_drive.files().get(fileId=id_file, fields='webViewLink').execute(num_retries=n_retry_api).get('webViewLink')


def read_csv(service_drive, id_folder, filename, **kwargs):
    id_file = _find_file_id(service_drive, id_folder, filename)
    if id_file is None:
        raise FileNotFoundError('Drive に ' + filename + ' がありません。')
    buf = _download_bytes(service_drive, id_file)
    return pd.read_csv(buf, **kwargs)


def write_csv(service_drive, id_folder, filename, df, **kwargs):
    sio = io.StringIO()
    df.to_csv(sio, **kwargs)
    buf = io.BytesIO(sio.getvalue().encode('utf-8'))
    return _upload_bytes(service_drive, id_folder, filename, buf, mimetype='text/csv')


def read_member_matrix_csv(service_drive, id_folder, filename):
    """Read a date_duty x member_id wide matrix (availability.csv, assign.csv): rows indexed by
    date_duty, one column per member ID. Member ID column headers always round-trip through CSV
    as strings; this restores them to int so callers never need to re-cast them by hand (a cast
    that was previously done ad hoc at some call sites and missing at others)."""
    df = read_csv(service_drive, id_folder, filename, index_col=0)
    df.columns = [int(col) for col in df.columns]
    return df


def read_member_keyed_csv(service_drive, id_folder, filename):
    """Read a per-member table (lim_exact.csv, lim_hard.csv, ...) indexed by id_member. Current
    writers keep id_member as an explicit column (rename_axis('id_member').reset_index()), but
    month folders written before that change stored it as the CSV's unnamed row index -- accept
    both so older months stay readable without rewriting their files."""
    df = read_csv(service_drive, id_folder, filename)
    if 'id_member' in df.columns:
        df = df.set_index('id_member')
    else:
        df = df.set_index(df.columns[0])
    df.index.name = 'id_member'
    return df


def read_gsheet(service_sheets, service_drive, id_folder, filename, sheet_name, header=0):
    """Read one tab of a native Google Sheet (e.g. config/member) into a DataFrame, mirroring
    pandas.read_excel's header=0 default: the tab's `header`-th row becomes the DataFrame's
    column labels and rows above it are discarded (pass header=None for a raw grid with no
    column-label row consumed). Google Sheets' values.get trims trailing blank cells -- rows can
    come back shorter than the widest row, or missing trailing blank rows/columns entirely -- so
    rows are padded to a common width first."""
    id_file = _find_file_id(service_drive, id_folder, filename)
    if id_file is None:
        raise FileNotFoundError('Drive に ' + filename + ' がありません。')
    resp = service_sheets.spreadsheets().values().get(
        spreadsheetId=id_file, range=sheet_name, valueRenderOption='UNFORMATTED_VALUE'
    ).execute(num_retries=n_retry_api)
    l_row = resp.get('values', [])
    if not l_row:
        return pd.DataFrame()
    n_col = max(len(row) for row in l_row)
    l_row = [row + [None] * (n_col - len(row)) for row in l_row]
    if header is None:
        return pd.DataFrame(l_row)
    return pd.DataFrame(l_row[header + 1:], columns=l_row[header]).reset_index(drop=True)


def list_gsheet_tabs(service_sheets, service_drive, id_folder, filename):
    id_file = _find_file_id(service_drive, id_folder, filename)
    if id_file is None:
        raise FileNotFoundError('Drive に ' + filename + ' がありません。')
    resp = service_sheets.spreadsheets().get(
        spreadsheetId=id_file, fields='sheets.properties(title)'
    ).execute(num_retries=n_retry_api)
    return [sheet['properties']['title'] for sheet in resp.get('sheets', [])]


def _sheet_title_to_id(service_sheets, id_file):
    """{tab title: sheetId} for every tab of the native Google Sheet `id_file` -- shared by
    copy_gsheet_tab and ensure_gsheet_tab, both of which need to look up a tab's real sheetId by
    its title before they can act on it."""
    resp = service_sheets.spreadsheets().get(
        spreadsheetId=id_file, fields='sheets.properties(sheetId,title)'
    ).execute(num_retries=n_retry_api)
    return {sheet['properties']['title']: sheet['properties']['sheetId']
            for sheet in resp.get('sheets', [])}


def next_gsheet_tab_name(service_sheets, service_drive, id_folder, filename, base):
    """First tab name not yet used in native Google Sheet `filename`: `base` itself, else
    `base_2`, `base_3`, ... Returns `base` if the spreadsheet doesn't exist yet."""
    id_file = _find_file_id(service_drive, id_folder, filename)
    if id_file is None:
        return base
    set_title = set(_sheet_title_to_id(service_sheets, id_file))
    name, n = base, 1
    while name in set_title:
        n += 1
        name = base + '_' + str(n)
    return name


def copy_gsheet_tab(service_sheets, service_drive, id_folder, filename, sheet_src, sheet_dst):
    """Duplicate an existing tab within a native Google Sheet and rename the copy, preserving
    every other tab (Sheets API DuplicateSheetRequest carries over cell values/styles/merges/
    formatting, same as the old openpyxl-based copy this replaces).

    Returns 'copied', 'exists' (sheet_dst already present -- left untouched, never overwritten,
    since clobbering an admin's already-edited per-doctor parameters would be destructive), or
    'missing_source' (sheet_src not found)."""
    id_file = _find_file_id(service_drive, id_folder, filename)
    if id_file is None:
        raise FileNotFoundError('Drive に ' + filename + ' がありません。')
    dict_title_to_id = _sheet_title_to_id(service_sheets, id_file)
    if sheet_dst in dict_title_to_id:
        return 'exists'
    if sheet_src not in dict_title_to_id:
        return 'missing_source'
    body = {'requests': [{'duplicateSheet': {
        'sourceSheetId': dict_title_to_id[sheet_src],
        'newSheetName': sheet_dst,
    }}]}
    service_sheets.spreadsheets().batchUpdate(spreadsheetId=id_file, body=body).execute(num_retries=n_retry_api)
    return 'copied'


def column_letter(n):
    """A column's letters in A1 notation: 0 -> 'A', 26 -> 'AA'."""
    text = ''
    while n >= 0:
        text, n = chr(ord('A') + n % 26) + text, n // 26 - 1
    return text


N_COLUMN_NEW_TAB = 26   # a new tab's columns; the Sheets API refuses to write beyond a tab's last one


def _ensure_gsheet_width(service_sheets, id_file, sheet_name, n_column):
    """Add blank columns to a tab that has fewer than n_column."""
    resp = service_sheets.spreadsheets().get(
        spreadsheetId=id_file, fields='sheets.properties(sheetId,title,gridProperties)').execute(num_retries=n_retry_api)
    prop = next(s['properties'] for s in resp['sheets'] if s['properties']['title'] == sheet_name)
    n_short = n_column - prop['gridProperties']['columnCount']
    if n_short > 0:
        service_sheets.spreadsheets().batchUpdate(spreadsheetId=id_file, body={'requests': [{'appendDimension': {
            'sheetId': prop['sheetId'], 'dimension': 'COLUMNS', 'length': n_short}}]}).execute(num_retries=n_retry_api)


def append_gsheet_columns(service_sheets, service_drive, id_folder, filename, sheet_name, l_column):
    """Write l_column (each a list of cell values from the top) right of a tab's last column in use.
    Nothing already there is touched."""
    id_file = _find_file_id(service_drive, id_folder, filename)
    n_used = read_gsheet(service_sheets, service_drive, id_folder, filename, sheet_name, header=None).shape[1]
    _ensure_gsheet_width(service_sheets, id_file, sheet_name, n_used + len(l_column))
    values = [[column[i] if i < len(column) else '' for column in l_column] for i in range(max(len(c) for c in l_column))]
    service_sheets.spreadsheets().values().update(
        spreadsheetId=id_file, range="'{}'!{}1".format(sheet_name, column_letter(n_used)), valueInputOption='RAW',
        body={'values': values}).execute(num_retries=n_retry_api)


def ensure_gsheet_tab(service_sheets, service_drive, id_folder, filename, sheet_name, values,
                      build_requests=None, overwrite=False):
    """Ensure a native Google Sheet named `filename` exists in Drive folder `id_folder` and has a
    tab `sheet_name` populated with `values` (list of rows, each a list of cell values -- row 0
    is typically the header). Creates the spreadsheet (moving it into id_folder) if it doesn't
    exist yet; adds the tab within it if the spreadsheet already exists but the tab doesn't.

    If the tab already exists: left untouched (returns 'tab_exists') unless overwrite=True, in
    which case its content and formatting are replaced in place. Pass overwrite=True only for
    tabs with no hand-editable content (e.g. a purely computed score table) -- never for a tab a
    human might have since hand-edited, same non-destructive convention as copy_gsheet_tab.

    `build_requests(id_sheet)`, given the tab's real sheetId once it exists, may optionally
    return a list of further Sheets API batchUpdate request dicts (repeatCell for
    colors/fonts/borders, mergeCells, updateDimensionProperties for column widths, ...), applied
    right after the values are written.

    Returns ('file_and_tab_created' | 'tab_created' | 'tab_overwritten' | 'tab_exists', id_file).
    """
    id_file = _find_file_id(service_drive, id_folder, filename)
    file_created = False
    if id_file is None:
        body_create = {'properties': {'title': filename},
                       'sheets': [{'properties': {'title': sheet_name}}]}
        result = service_sheets.spreadsheets().create(
            body=body_create, fields='spreadsheetId,sheets.properties.sheetId'
        ).execute(num_retries=n_retry_api)
        id_file = result['spreadsheetId']
        id_sheet = result['sheets'][0]['properties']['sheetId']

        # spreadsheets().create() always creates the file in the caller's My Drive root -- move
        # it into id_folder to match every other Drive-backed file this codebase writes.
        file_meta = service_drive.files().get(fileId=id_file, fields='parents').execute(num_retries=n_retry_api)
        str_parent_prev = ','.join(file_meta.get('parents', []))
        service_drive.files().update(fileId=id_file, addParents=id_folder,
                                     removeParents=str_parent_prev, fields='id').execute(num_retries=n_retry_api)
        file_created = True
    else:
        dict_title_to_id = _sheet_title_to_id(service_sheets, id_file)
        if sheet_name in dict_title_to_id:
            if not overwrite:
                return 'tab_exists', id_file
            id_sheet = dict_title_to_id[sheet_name]
            service_sheets.spreadsheets().values().clear(
                spreadsheetId=id_file, range=sheet_name, body={}
            ).execute(num_retries=n_retry_api)
        else:
            body_add = {'requests': [{'addSheet': {'properties': {'title': sheet_name}}}]}
            resp_add = service_sheets.spreadsheets().batchUpdate(spreadsheetId=id_file, body=body_add).execute(num_retries=n_retry_api)
            id_sheet = resp_add['replies'][0]['addSheet']['properties']['sheetId']

    n_column = max((len(row) for row in values), default=0)
    if n_column > N_COLUMN_NEW_TAB:
        _ensure_gsheet_width(service_sheets, id_file, sheet_name, n_column)
    service_sheets.spreadsheets().values().update(
        spreadsheetId=id_file, range=sheet_name, valueInputOption='RAW', body={'values': values}
    ).execute(num_retries=n_retry_api)

    if build_requests:
        requests = build_requests(id_sheet)
        if requests:
            service_sheets.spreadsheets().batchUpdate(spreadsheetId=id_file, body={'requests': requests}).execute(num_retries=n_retry_api)

    if file_created:
        return 'file_and_tab_created', id_file
    return ('tab_overwritten' if overwrite else 'tab_created'), id_file


def read_json(service_drive, id_folder, filename, default=None):
    """Unlike read_csv/read_gsheet, returns `default` instead of raising when the file doesn't
    exist -- callers (solver-preset/audit-record lookups) treat 'nothing recorded yet' as an
    expected, common state, not an error."""
    id_file = _find_file_id(service_drive, id_folder, filename)
    if id_file is None:
        return default
    buf = _download_bytes(service_drive, id_file)
    return json.loads(buf.read().decode('utf-8'))


def write_json(service_drive, id_folder, filename, obj):
    buf = io.BytesIO(json.dumps(obj, indent=2, ensure_ascii=False).encode('utf-8'))
    return _upload_bytes(service_drive, id_folder, filename, buf, mimetype='application/json')


def list_folder_files(service_drive, id_folder):
    """Every non-folder, non-trashed file directly inside id_folder, as [{'id', 'name',
    'modifiedTime'}, ...] (all pages). Used by script/webform.py to enumerate the per-doctor
    response files the web app writes."""
    l_file = []
    page_token = None
    while True:
        resp = service_drive.files().list(
            q=(
                f"'{id_folder}' in parents "
                "and mimeType != 'application/vnd.google-apps.folder' "
                "and trashed = false"
            ),
            fields='nextPageToken, files(id, name, modifiedTime)',
            pageSize=1000,
            pageToken=page_token,
        ).execute(num_retries=n_retry_api)
        l_file.extend(resp.get('files', []))
        page_token = resp.get('nextPageToken')
        if not page_token:
            return l_file


def list_child_folders(service_drive, id_folder):
    """Every non-trashed folder directly inside id_folder, as [{'id', 'name'}, ...] (all pages)."""
    l_folder, page_token = [], None
    while True:
        resp = service_drive.files().list(
            q=f"'{id_folder}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
            fields='nextPageToken, files(id, name)', pageSize=1000, pageToken=page_token).execute(num_retries=n_retry_api)
        l_folder.extend(resp.get('files', []))
        page_token = resp.get('nextPageToken')
        if not page_token:
            return l_folder


def read_json_by_id(service_drive, id_file):
    return json.loads(_download_bytes(service_drive, id_file).read().decode('utf-8'))


def month_folder_path(year, month):
    """Canonical path (relative to the app's folder) of a month's live data folder:
    result/<year>/<month, zero-padded>/ -- this matches where script/form.py has
    always created that month's Google Form, and is the layout data gets manually placed in on
    Drive, so every other function resolves month folders through this one place rather than
    hand-building the path."""
    if isinstance(month, str):
        month_str = month
    else:
        month_str = str(month).zfill(2)
    return 'result/' + str(year) + '/' + month_str


def list_month_folders(service_drive, id_root):
    """Enumerate existing past-month data folders under dutyshift/result/<year>/<month>/,
    returning them as sorted yyyymm strings (e.g. '202608') -- the same shape
    prep_assign_previous/past_score expect, previously produced by filtering
    os.listdir(Dropbox root) for startswith('20')/len==6 names."""
    result_result = check_gdrive_folder(service_drive, id_root, 'result')
    if not result_result['exist']:
        return []
    id_result = result_result['id_folder_child']

    def _list_child_folders(id_parent):
        resp = service_drive.files().list(
            q=(
                f"'{id_parent}' in parents "
                "and mimeType = 'application/vnd.google-apps.folder' "
                "and trashed = false"
            ),
            fields='files(id, name)',
            pageSize=1000
        ).execute(num_retries=n_retry_api)
        return resp.get('files', [])

    l_dir = []
    for year_folder in _list_child_folders(id_result):
        year_name = year_folder['name']
        if not (year_name.startswith('20') and len(year_name) == 4 and year_name.isdigit()):
            continue  # skips non-year siblings under dutyshift/result/, e.g. 'replacement'
        for month_folder in _list_child_folders(year_folder['id']):
            month_name = month_folder['name']
            if len(month_name) == 2 and month_name.isdigit():
                l_dir.append(year_name + month_name)
    return sorted(l_dir)


###############################################################################
# Prepare Drive paths for one pipeline-stage call
#
# Direct replacement for script/helper.py::prep_dirs's (p_root, p_month, p_data) tuple. Unlike
# prep_dirs, this does not chdir the process or assume a 'GitHub/dutyshift' checkout location
# -- there is no local-path assumption left to make.
###############################################################################
@dataclass
class DrivePaths:
    service_drive: object
    id_root: str
    id_month: str
    id_data: object   # str, or None if make_data_dir=False
    cache: DriveFolderCache
    service_sheets: object = None

    @property
    def id_config(self):
        """Drive folder id for dutyshift/config (config/member, config/config.json, rules.json),
        resolved (and cached, via self.cache) on first access."""
        return self.cache.get_or_create(self.service_drive, 'config')

    @property
    def id_template(self):
        """Likewise dutyshift/template, the notification emails' wording."""
        return self.cache.get_or_create(self.service_drive, 'template')

    @property
    def l_id_write(self):
        """Folder ids a pipeline-stage write should land in: the live month folder plus, when
        make_data_dir=True, this run's timestamped snapshot folder -- skips id_data when it's
        None. Replaces the
        `[id for id in [dp.id_month, dp.id_data] if id is not None]` one-liner every write loop
        across script/form.py, script/collect.py, script/assign.py, script/replace.py and
        script/helper.py used to repeat verbatim."""
        return [id_folder for id_folder in [self.id_month, self.id_data] if id_folder is not None]


def prep_drive_paths(config, services, year_plan, month_plan, prefix_dir, make_data_dir=True):
    """`services` is a DriveServices (see get_services) -- takes the whole bundle, not just
    .drive, so DrivePaths can also carry .sheets through for callers that end up needing
    read_gsheet (e.g. script/helper.py::read_member) without every caller having to thread it
    separately."""
    service_drive = services.drive
    cache = DriveFolderCache()
    id_root = cache.get_or_create(service_drive, '')

    path_month = month_folder_path(year_plan, month_plan)
    id_month = cache.get_or_create(service_drive, path_month)

    if make_data_dir:
        d_data = prefix_dir + '_' + datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        id_data = cache.get_or_create(service_drive, path_month + '/result/' + d_data)
    else:
        id_data = None

    return DrivePaths(service_drive, id_root, id_month, id_data, cache, services.sheets)
