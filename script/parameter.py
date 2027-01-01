"""Constants that are the same for every department. Duties, qualifications, counts, scores and the
like are not here: they are a department's rules (script/rules.py), edited in the GUI's 設定 tab.
Google resource IDs and the notification emails' wording live on Drive (script/helper.py::
load_drive_config / load_email_template)."""

dict_jpnday = {0: '月', 1: '火', 2: '水', 3: '木', 4: '金', 5: '土', 6: '日'}

# HTML button embedded in every notification email drafted by script/form.py, script/collect.py
# and script/notify.py, in place of a bare URL. {url} and {label} are filled in per email --
# {label} comes from that email's Drive template (dutyshift/template/<name>.json's
# 'button_label'), {url} from whatever the email is linking to (the survey page or the Google
# Form, or the assignment Google Sheet's URL). Stays a fixed, hand-edited style constant rather than
# moving to Drive with the email wording -- it's visual styling, not "email text".
str_email_button_html = ('<a href="{url}" style="display:inline-block;padding:10px 24px;'
                         'background-color:#1a73e8;color:#ffffff;text-decoration:none;'
                         'border-radius:4px;font-weight:bold;">{label}</a>')

# Passed as num_retries to each Calendar API .execute() call: googleapiclient's built-in
# randomized-exponential-backoff retry, which already treats 403 rateLimitExceeded/
# userRateLimitExceeded (and 429/5xx) as retriable. Calendar API's real quota (600
# requests/minute/user) is far above a typical month's duty count, so no additional pacing
# between calls is needed.
n_retry_calendar = 5
