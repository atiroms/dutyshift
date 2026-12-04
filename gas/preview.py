"""Render the web app's page locally, with sample data and no Google account involved -- for
working on its design without redeploying. Writes gas/preview.html (gitignored); open it in a
browser. The page shows two months: --ym (open for answers) and the month before it (closed,
with a sample answer). The sample doctor's registered weekly schedule rules out 火AM, 木PM on
odd weeks, and 金当直, so those cells start at ×. Server calls are stubbed: "提出する" just logs the answer to the browser
console, and the month switcher swaps between the two sample months.

    python gas/preview.py                     # next month, 助教（指導医）'s section
    python gas/preview.py --ym 202701 --section 5 --previous

The page data is built by the same code "Ask" uses (script/webform.py::build_webform_spec);
the one-doctor slice mirrors gas/Code.gs::buildPayload_.
"""
import argparse, datetime, json, os, re, sys, types

DIR_GAS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(DIR_GAS))

import jpholiday
import pandas as pd

from script.helper import prep_calendar
from script.parameter import (
    dict_score_duty, dict_class_duty, l_day_ect, day_em, l_week_em, l_form_section,
)
from script.webform import build_webform_spec, norm_id_member

# A made-up registered weekly schedule, in read_weekly_schedule's shape: (wday, slot) -> 'all' or
# the weeks of the month (1-5) it applies to.
SAMPLE_WEEKLY = {(1, 'AM'): 'all', (3, 'PM'): frozenset({1, 3, 5}), (4, '当直'): 'all'}

MOCK_RUN = """<script>
window.google = { script: { run: (function () {
  var ok = null, ng = null;
  var runner = {
    withSuccessHandler: function (f) { ok = f; return runner; },
    withFailureHandler: function (f) { ng = f; return runner; },
    submitResponse: function (ym, token, answer) {
      console.log('submitResponse', ym, token, answer);
      setTimeout(function () { ok({ submitted_at: new Date().toISOString() }); }, 600);
    },
    getPayload: function (token, ym) {
      setTimeout(function () { ok(JSON.parse(JSON.stringify(window.PREVIEW_PAYLOADS[ym]))); }, 400);
    }
  };
  return runner;
})() } };
window.PREVIEW_PAYLOADS = %s;
</script>
"""


def build_payload(spec, idx_section, previous, editable, months):
    section = spec['sections'][idx_section]
    member = next(m for m in spec['members'] if m['section'] == idx_section)
    return {
        'ym': f"{spec['year']}{spec['month']:02d}",
        'token': 'preview-token-0000000',
        'editable': editable,
        'months': months,
        'year': spec['year'], 'month': spec['month'],
        'title': spec['title'], 'description': spec['description'], 'deadline': spec['deadline'],
        'name': member['name'],
        'duties': section['duties'],
        'duty_labels': {d: spec['duty_labels'][d] for d in section['duties']},
        'duty_short': {d: spec['duty_short'][d] for d in section['duties']},
        'initial_unavailable': member['unavailable'],
        'ask_designation': section['ask_designation'],
        'ask_assign_twice': section['ask_assign_twice'],
        'days': [dict(day, duties=[d for d in day['duties'] if d in section['duties']]) for day in spec['days']],
        'previous': previous,
    }


def sample_previous(payload):
    """A plausible earlier submission: the starting values, plus ◎ every 9th day and × on the 2nd."""
    unavailable = set(payload['initial_unavailable'])
    availability, overridden = {}, []
    for day in payload['days']:
        for duty in day['duties']:
            key = f"{day['date']}_{duty}"
            v0 = 0 if key in unavailable else 1
            v = 2 if day['date'] % 9 == 0 else 0 if day['date'] == 2 else v0
            if v != v0:
                overridden.append(key)
            availability[key] = v
    return {'submitted_at': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%S.000Z'),
            'availability': availability, 'overridden': overridden,
            'designation': True if payload['ask_designation'] else None,
            'assign_twice': False if payload['ask_assign_twice'] else None,
            'request': '第2週は学会のため不在です。'}


def sample_spec(year, month, today):
    l_holiday = [d.day for d, _ in jpholiday.month_holidays(year, month)]
    dp = types.SimpleNamespace(l_id_write=[], service_drive=None)  # prep_calendar writes nowhere
    d_cal, _, _, _ = prep_calendar(dp, l_holiday, l_day_ect, [], day_em, l_week_em,
                                   year, month, dict_score_duty, dict_class_duty)
    d_cal_duty = pd.concat([
        pd.DataFrame({'date': d_cal.loc[d_cal[duty] == True, 'date'], 'duty': duty})
        for duty in ['am', 'pm', 'day', 'ocday', 'night', 'emnight', 'ocnight']])

    titles = [titles[0] for _, titles in l_form_section]
    d_member = pd.DataFrame({
        'id_member': range(1, len(titles) + 1),
        'name_jpn_full': ['見本 太郎'] * len(titles),
        'title_short': titles,
        'active': True,
        'email': None,
    })
    deadline = today + datetime.timedelta(days=7)
    str_deadline = f"{deadline.month}/{deadline.day}({'月火水木金土日'[deadline.weekday()]})"
    dict_weekly = {norm_id_member(i): SAMPLE_WEEKLY for i in d_member['id_member']}
    spec, _, _ = build_webform_spec(year, month, d_cal, d_cal_duty, d_member, str_deadline, dict_weekly)
    return spec


def main():
    today = datetime.date.today()
    next_month = (today.replace(day=1) + datetime.timedelta(days=32)).replace(day=1)
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--ym', default=next_month.strftime('%Y%m'), help='yyyymm (default: next month)')
    parser.add_argument('--section', type=int, default=2,
                        help='index into l_form_section: ' + ', '.join(f'{i}={s}' for i, (s, _) in enumerate(l_form_section)))
    parser.add_argument('--previous', action='store_true', help='show as if already submitted once')
    parser.add_argument('--out', default=os.path.join(DIR_GAS, 'preview.html'))
    args = parser.parse_args()

    year, month = int(args.ym[:4]), int(args.ym[4:])
    year_prev, month_prev = (year, month - 1) if month > 1 else (year - 1, 12)
    ym, ym_prev = f'{year}{month:02d}', f'{year_prev}{month_prev:02d}'
    months = [{'ym': ym, 'editable': True}, {'ym': ym_prev, 'editable': False}]

    spec = sample_spec(year, month, today)
    payload = build_payload(spec, args.section, None, True, months)
    if args.previous:
        payload['previous'] = sample_previous(payload)
    payload_prev = build_payload(sample_spec(year_prev, month_prev, today), args.section, None, False, months)
    payload_prev['previous'] = sample_previous(payload_prev)
    payloads = {ym: payload, ym_prev: payload_prev}

    def read(name):
        with open(os.path.join(DIR_GAS, name + '.html'), encoding='utf-8') as f:
            return f.read()

    html = read('index')
    html = re.sub(r"<\?!= include_\('(\w+)'\); \?>", lambda m: read(m.group(1)), html)
    html = html.replace('<?!= payloadJson ?>', json.dumps(payload, ensure_ascii=False).replace('<', '\\u003c'))
    mock = MOCK_RUN % json.dumps(payloads, ensure_ascii=False).replace('<', '\\u003c')
    html = html.replace('<script type="application/json" id="payload">', mock + '<script type="application/json" id="payload">', 1)
    html = html.replace('<meta charset="utf-8">', '<meta charset="utf-8">\n  <meta name="viewport" content="width=device-width, initial-scale=1">', 1)
    with open(args.out, 'w', encoding='utf-8') as f:
        f.write(html)
    print('Wrote', args.out)


if __name__ == '__main__':
    main()
