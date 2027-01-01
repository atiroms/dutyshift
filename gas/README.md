# Availability survey web app (Google Apps Script)

The web-app alternative to the Google Form that the GUI's "Ask" tab can build (Survey: **Web app**).
Each doctor gets one personal URL and keeps using it every month. They pick a month at the top
of the page and see that month's calendar already filled in from their weekly schedule (the
`weekly` tab of `dutyshift/config/member`, kept by the admin; doctors never see it): slots it
rules out start as 不可 (×), the rest as 可 (○). They correct it for that month's one-off plans,
mark the days they'd like as 希望 (◎), and submit. Only the newest published month takes answers,
and only until the 回答状況 tab closes it. Earlier months stay viewable, read-only.
Once a month's roster is out, the same page also takes swap requests (変更申請) for it.

Which duties the page asks about, its yes/no questions, its name and its wording for
qualifications all come from the department's rules (`script/rules.py`, the GUI's 設定 tab) by way of
`webform.json` and `swap.json`, so nothing here has to be edited for another department. Each
department deploys a script of its own; the same steps in Japanese, for somebody setting one up, are
in [docs/SETUP_GUIDE_JA.md](../docs/SETUP_GUIDE_JA.md).

No server: Google hosts the script, and it talks to the Python side only through Drive files
(see the header of `Code.gs`, `script/webform.py` and `script/swap.py`). Doctors open a static copy of the page
hosted on GitHub Pages (`web/index.html`, built by `build_page.py`). It fetches its data from
the script, which works as a JSON API (`doPost`). The script can also serve the page itself
(`doGet`, `<url_webapp>?t=<token>`), but a doctor signed in to several Google accounts can't open
that: Google rewrites the address to `.../macros/u/1/s/...` and shows "現在、ファイルを開くことが
できません". The static page calls the script without cookies, so it isn't affected.

| File | Role |
|---|---|
| `Code.gs` | `doPost` (JSON API for the static page: `payload` / `submit` / `swap` / `swap_cancel` / `swap_reply` / `pin`), `doGet` (serves the page itself, for links sent before the static page), `getPayload` (one doctor's month), `submitResponse` (validates and saves an answer), `submitSwap` / `cancelSwap` (swap requests), `replySwap` (a colleague's 承諾 or 辞退), `setPin` (the page's PIN). |
| `index.html` / `style.html` / `app.html` | The page: markup, CSS, and client JS. |
| `art.html` | The header's twelve monthly pictures (inline SVG, one `<symbol>` per month). |
| `appsscript.json` | Manifest: runs as the deploying user, accessible to anyone with the link. |
| `build_page.py` | Builds the static page, `web/index.html`, pointed at `url_webapp` and named after the rules' 調査の名前 (`python gas/build_page.py`; `--api`/`--name` give both by hand, without reading Drive). |
| `preview.py` | Renders the page locally with sample data, for design work: `python gas/preview.py`, or for other rules `--rules simple` (a template's name, or a JSON file exported from the 設定 tab), with `--all` every feature the rules can add. |

## One-time setup

Do this with the same Google account that owns the `dutyshift` Drive folder.

1. Open <https://script.google.com>, **New project**, and name it (e.g. `dutyshift-webform`).
2. **Project Settings** → enable *Show "appsscript.json" manifest file in editor*.
3. Recreate the files in the editor with the contents from this folder: `Code.gs` (replace the
   default `コード.gs`/`Code.gs`), the HTML files `index`, `style`, `art` and `app` (**+** → HTML; the
   editor adds `.html` itself), and `appsscript.json`.
4. **Deploy** → **New deployment** → type **Web app**:
   - Execute as: **Me**
   - Who has access: **Anyone**

   Then approve the Drive permission prompt. If you see "Google hasn't verified this app",
   click **Advanced** → **Go to ... (unsafe)**. This is your own script.
5. Copy the deployment's **Web app URL** (ends in `/exec`) into the GUI's 設定 tab → 準備・接続先 →
   調査ページの Web アプリ (`"url_webapp"` in `dutyshift/config/config.json` on Drive). Use the address
   exactly as the deployment dialog shows it, with no `/u/<n>/` in it.
6. Build the static page with `python gas/build_page.py`. It reads `url_webapp` and the survey's name
   from Drive and writes `web/index.html`. Don't publish the copy that comes with the repository: it
   calls the script of the department it was built for.
7. Publish it on GitHub Pages: in the repository's **Settings** → **Pages**, set *Source* to
   **GitHub Actions**. Then merge `web/index.html` into `main`, and the workflow
   `.github/workflows/pages.yml` deploys it. It also runs from the Actions tab
   (*Publish survey page* → *Run workflow*). The page is at `https://<user>.github.io/<repo>/`.
   It holds no data and no token, only the `/exec` URL it calls.
8. Put that page's address into 設定 → 準備・接続先 → 調査ページの公開先 (`"url_page"` in `config.json`,
   e.g. `"https://atiroms.github.io/dutyshift/"`). From then on, every link Ask and the reminder put
   in an email is `<url_page>?t=<token>`. Without `url_page`, links fall back to
   `<url_webapp>?t=<token>`. A token works with either address, so links already sent keep working.

If the app's folder is not a top-level one in My Drive called `dutyshift` (somebody making the
rosters of several departments gives each its own `root_folder` in `config.local.json`), set the
Script Property `DUTYSHIFT_FOLDER_ID` (Project Settings → Script Properties) to its folder id.

## Updating the code

After changing the HTML files, re-run `python gas/build_page.py` and publish `web/` again (step 7
above). After changing any file, paste it into the editor again, then go to **Deploy** →
**Manage deployments** → ✏️ → Version: **New version** → **Deploy**. Editing the existing
deployment keeps the same `/exec` URL. Deploy before publishing the next month with Ask: an older
`Code.gs` ignores what it doesn't know in `webform.json`, without any error. A **New deployment**
would create a different URL, and every link already mailed out would break.

The page and the script work in any combination of old and new, so they needn't be updated at the
same moment. What an old `Code.gs` (up to 2026) lacks: it only knows the two questions 指定医 and
月2回 (any other is neither shown nor saved), and the swap warnings are always worded for 指定医. It
also goes on using a month's old folder for up to 6 hours after that was deleted and made anew.
`webform.json` and the saved answers keep the old fields (`ask_designation`, `designation`, …) next to
the new ones (`questions`, `answers`) for that reason.

The features of 設定 → 先生のページ (△, the cap on 不可 and its reason, the PIN, consent, exchanges, the
deadline for requests, the calendar file) need a `Code.gs` from 2027-01-02 or later. The page offers one
only if the script says it knows it (`features` in the payload, and the fields of `swap`), so with an
older script they just don't appear. In the other direction, a page still open from before gets a
message it can show when the script turns something down. So: deploy `Code.gs`, publish the page, then
switch them on in the rules.

To check that the deployed `Code.gs` knows an action, POST it with a made-up token: a known action
answers "URL が正しくないか、…", an unknown one "不正なリクエストです。". Nothing is written.

    curl -sL -H 'Content-Type: text/plain' --data '{"action":"swap","t":"invalid-token-00000000"}' <url_webapp>

With [clasp](https://github.com/google/clasp) (`npm i -g @google/clasp`), you can skip the
copy-and-paste. Run `clasp login` once, then `clasp clone <scriptId> --rootDir gas` and
`clasp push` from the repo root. `.clasp.json` holds your script id and is gitignored. Deploy
from the editor as above.

## Monthly flow

1. **Ask** (Survey: Web app) writes `dutyshift/result/<yyyy>/<mm>/webform.json` and
   `webform_links.csv` (every doctor's URL, for re-sending by hand). It also registers the
   month in `dutyshift/config/webform_index.json`, which makes it the month open for answers
   and closes the earlier ones. Finally it drafts one email per doctor. The `announce` template
   may use `{name}` in addition to `{button}`/`{deadline}`/`{year}`/`{month}`. A doctor's URL (`<url_page>?t=<token>`)
   is issued the first time they appear and never changes after that.
   Before running it, update the `weekly` tab if anyone's regular schedule changed. One row per
   doctor: `id_member`, `氏名`, `職名`, then one column per weekday and slot of the day, as the rules
   have them (by default `月AM`, `月PM`, `月当直`, …, `日当直`). A cell is blank
   (available), `×` (unavailable every week), or `×第1,3` (only the 1st and 3rd such weekday of
   the month). Weekday holidays ignore it. Ask warns about doctors with no row (they start
   all-可) and stops on a cell it can't read. A doctor's starting values are fixed when Ask
   runs, so a change made afterwards needs Ask re-run.
   A duty that takes a qualification (by default ECT当番, for the doctors marked `ect_subleader` in the
   roster) is only asked of doctors who have it. Someone given the qualification after Ask has no
   such slots until Ask is re-run, and Collect counts them as 不可 for that duty.
2. Doctors answer. Each submission overwrites `webform_response/<id_member>.json`. Every
   version is also kept in `webform_response/history/`. Doctors can reopen their link to
   check or change their answer.
3. The **回答状況** (Collect) tab shows who has answered, without changing anything. *リマインダーを下書き*
   drafts a personal reminder (`reminder` template, `{name}` available) to each doctor who hasn't
   answered. *締め切って取り込む* first closes the month (`closed_at` on its entry in
   `webform_index.json`), then reads the responses. Once closed, the page turns read-only, like an
   earlier month's, so nobody can change an answer after it was collected. *受付を再開* reopens it
   (e.g. for a late answer; collect again afterwards). Re-running Ask for the month also reopens
   it. The Google Form mode works the same way (the form stops or resumes accepting responses).

4. Once the provisional roster goes out (通知・公開 tab), the month's page also shows **変更申請**: the
   doctor's own slots, each with a choice of who takes over and a warning when a qualification the
   slot needs would be missing, or an on-call doctor becomes necessary or unnecessary. Requests
   land in `swap_request/<id_member>.json`; the 交代 tab lists them and applies the ones you tick.
   The old swap Google Form is still read for as long as `config.json` has `url_replace_form`.
   Nothing links to the form any more except calendar events up to January 2027; remove that key
   once those are over.
   With 相手の承諾 on (設定 → 先生のページ), the doctor asked to take over sees the request on their own page,
   marked 承諾の依頼 in the month switcher, and answers 承諾 or 辞退 (`swap_consent.json`). The 交代 tab
   shows it and leaves requests without consent unticked; the operator still decides. Nobody is notified,
   so the requesting doctor should tell them. With 枠の交換 on, one request trades two slots.

A doctor who forgot their PIN asks the roster maker, who takes it off in the 回答状況 tab (click the doctor's
row). `config/webform_pin.json` holds only salted hashes. Five wrong tries lock the page for 15 minutes.

To revoke a URL (e.g. a link was forwarded by mistake), delete that doctor's entry from
`members` in `webform_index.json`, then re-run Ask. They get a new token, and so a new URL.

A month folder must not hold both `webform.json` and a `form_<yyyymm>` Google Form. Collect
refuses to guess which one to read, so trash the one not in use.
