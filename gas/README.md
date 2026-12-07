# Availability survey web app (Google Apps Script)

The web-app alternative to the Google Form that the GUI's "Ask" tab can build (Survey: **Web app**).
Each doctor gets one personal URL and keeps using it every month. They pick a month at the top
of the page and see that month's calendar already filled in from their weekly schedule (the
`weekly` tab of `dutyshift/config/member`, kept by the admin; doctors never see it): slots it
rules out start as 不可 (×), the rest as 可 (○). They correct it for that month's one-off plans,
mark the days they'd like as 希望 (◎), and submit. Only the newest published month takes answers,
and only until **Collect** closes it. Earlier months stay viewable, read-only.

No server: Google hosts the script, and it talks to the Python side only through Drive files
(see the header of `Code.gs` and `script/webform.py`).

| File | Role |
|---|---|
| `Code.gs` | `doGet` (serves one doctor's page), `getPayload` (month switcher), `submitResponse` (validates and saves an answer). |
| `index.html` / `style.html` / `app.html` | The page: markup, CSS, and client JS. |
| `appsscript.json` | Manifest: runs as the deploying user, accessible to anyone with the link. |
| `preview.py` | Renders the page locally with sample data, for design work (`python gas/preview.py`). |

## One-time setup

Do this with the same Google account that owns the `dutyshift` Drive folder.

1. Open <https://script.google.com>, **New project**, and name it (e.g. `dutyshift-webform`).
2. **Project Settings** → enable *Show "appsscript.json" manifest file in editor*.
3. Recreate the files in the editor with the contents from this folder: `Code.gs` (replace the
   default `コード.gs`/`Code.gs`), the HTML files `index`, `style` and `app` (**+** → HTML; the
   editor adds `.html` itself), and `appsscript.json`.
4. **Deploy** → **New deployment** → type **Web app**:
   - Execute as: **Me**
   - Who has access: **Anyone**

   Then approve the Drive permission prompt. If you see "Google hasn't verified this app",
   click **Advanced** → **Go to ... (unsafe)**. This is your own script.
5. Copy the deployment's **Web app URL** (ends in `/exec`) into `dutyshift/config/config.json`
   on Drive as `"url_webapp"`.

If `dutyshift` is not a top-level folder in My Drive, set the Script Property
`DUTYSHIFT_FOLDER_ID` (Project Settings → Script Properties) to its folder id.

## Updating the code

After changing the files here, paste them into the editor again, then go to **Deploy** →
**Manage deployments** → ✏️ → Version: **New version** → **Deploy**. Editing the existing
deployment keeps the same `/exec` URL. A **New deployment** would create a different URL, and
every link already mailed out would break.

With [clasp](https://github.com/google/clasp) (`npm i -g @google/clasp`), you can skip the
copy-and-paste. Run `clasp login` once, then `clasp clone <scriptId> --rootDir gas` and
`clasp push` from the repo root. `.clasp.json` holds your script id and is gitignored. Deploy
from the editor as above.

## Monthly flow

1. **Ask** (Survey: Web app) writes `dutyshift/result/<yyyy>/<mm>/webform.json` and
   `webform_links.csv` (every doctor's URL, for re-sending by hand). It also registers the
   month in `dutyshift/config/webform_index.json`, which makes it the month open for answers
   and closes the earlier ones. Finally it drafts one email per doctor. The `announce` template
   may use `{name}` in addition to `{button}`/`{deadline}`. A doctor's URL (`<url_webapp>?t=<token>`)
   is issued the first time they appear and never changes after that.
   Before running it, update the `weekly` tab if anyone's regular schedule changed. One row per
   doctor: `id_member`, `氏名`, `職名`, then `月AM`, `月PM`, `月当直`, …, `日当直`. A cell is blank
   (available), `×` (unavailable every week), or `×第1,3` (only the 1st and 3rd such weekday of
   the month). Weekday holidays ignore it. Ask warns about doctors with no row (they start
   all-可) and stops on a cell it can't read. A doctor's starting values are fixed when Ask
   runs, so a change made afterwards needs Ask re-run.
2. Doctors answer. Each submission overwrites `webform_response/<id_member>.json`. Every
   version is also kept in `webform_response/history/`. Doctors can reopen their link to
   check or change their answer.
3. **Collect** detects the web-app survey by `webform.json` and reads the responses. With
   *Close the survey* checked (the default), it first closes the month (`closed_at` on its
   entry in `webform_index.json`): the page turns read-only, like an earlier month's, so nobody
   can change an answer after it was collected. No reminder is drafted then. To send a reminder
   before the deadline, uncheck the box: Collect then keeps the month open (reopening it if it
   was closed) and drafts a personal reminder (`reminder` template, `{name}` available) to each
   doctor who hasn't answered. Re-running Ask for the month also reopens it. The Google Form
   mode follows the same checkbox (the form stops or resumes accepting responses).

To revoke a URL (e.g. a link was forwarded by mistake), delete that doctor's entry from
`members` in `webform_index.json`, then re-run Ask. They get a new token, and so a new URL.

A month folder must not hold both `webform.json` and a `form_<yyyymm>` Google Form. Collect
refuses to guess which one to read, so trash the one not in use.
