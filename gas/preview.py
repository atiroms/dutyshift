"""Render the web app's page locally, with sample data and no Google account involved -- for
working on its design without redeploying, or seeing what a department's rules make of it. Writes
gas/preview.html (gitignored); open it in a browser. The page shows two months: --ym (open for
answers) and the month before it (closed, with a sample answer, and with swap requests open: a
made-up roster in which the sample doctor holds a few slots). The sample doctor's registered
weekly schedule rules out Tuesday's first column, Thursday's second (in odd weeks) and Friday's
last, so those cells start at ×. Server calls are stubbed: "提出する" just logs the answer to the
browser console, and the month switcher swaps between the two sample months.

    python gas/preview.py                     # next month, the third section: 助教（指導医）
    python gas/preview.py --ym 202701 --section 5 --previous
    python gas/preview.py --rules two_doctors --section 0       # a template of script/rules_template/
    python gas/preview.py --rules ~/dutyshift_rules.json        # the 設定 tab's ファイルに書き出す
    python gas/preview.py --all                                 # with everything of 設定 → 先生のページ on

The page data is built by the same code "Ask" uses (script/webform.py::build_webform_spec);
the one-doctor slice mirrors gas/Code.gs::buildPayload_.
"""
import argparse, datetime, json, os, sys

DIR_GAS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(DIR_GAS))

import jpholiday
import pandas as pd

from script.form import duty_table
from script.rules import TEMPLATE_DEFAULT, Rules, list_templates, split_date_duty, template
from script.swap import build_swap_spec
from script.webform import build_webform_spec, norm_id_member
from build_page import assemble  # gas/ is on sys.path: this file's own folder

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
    submitSwap: function (ym, token, request) {
      console.log('submitSwap', ym, token, request);
      var swap = window.PREVIEW_PAYLOADS[ym].swap;
      swap.slots.forEach(function (slot) {
        if (slot.slot !== request.slot) return;
        var name = function (options, id) {
          var o = (options || []).filter(function (x) { return x.id === id; })[0];
          return o ? o.name : null;
        };
        slot.request = Object.assign({}, request, {
          to_name: name(slot.options, request.to) || '担当なし', oc_to_name: name(slot.oc_options, request.oc_to),
          back_label: ((swap.exchange || {})[request.to] || []).filter(function (x) { return x.slot === request.back; })
            .map(function (x) { return x.label; })[0] || null
        });
        if (swap.consent) slot.consent = { to: request.to ? 'waiting' : null, oc_to: request.oc_to ? 'waiting' : null };
      });
      setTimeout(function () { ok(JSON.parse(JSON.stringify(swap))); }, 600);
    },
    cancelSwap: function (ym, token, key) {
      var swap = window.PREVIEW_PAYLOADS[ym].swap;
      swap.slots.forEach(function (slot) { if (slot.slot === key) slot.request = null; });
      setTimeout(function () { ok(JSON.parse(JSON.stringify(swap))); }, 600);
    },
    replySwap: function (ym, token, key, reply) {
      var swap = window.PREVIEW_PAYLOADS[ym].swap;
      swap.asks.forEach(function (ask) { if (ask.key === key) ask.reply = reply; });
      setTimeout(function () { ok(JSON.parse(JSON.stringify(swap))); }, 600);
    },
    setPin: function (ym, token, pin) {
      console.log('setPin', pin);
      setTimeout(function () { ok({ has_pin: pin !== '' }); }, 600);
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
        'title': spec['title'], 'survey_name': spec['survey_name'], 'deadline': spec['deadline'],
        'name': member['name'],
        'duties': member['duties'],
        'duty_labels': {d: spec['duty_labels'][d] for d in member['duties']},
        'duty_short': {d: spec['duty_short'][d] for d in member['duties']},
        'initial_unavailable': member['unavailable'],
        'questions': section['questions'],
        'days': [dict(day, duties=[d for d in day['duties'] if d in member['duties']]) for day in spec['days']],
        'previous': previous,
        'swap': None,
        'features': {**spec['options'], 'has_pin': False},
    }


def sample_swap(rules, d_cal, id_member, year, month):
    """The 変更申請 section for a made-up roster: eight doctors taking turns, every other one with all
    qualifications, a back-up duty where the day's doctors lack its one. Mirrors
    gas/Code.gs::buildSwap_."""
    l_id = list(range(id_member, id_member + 8))
    d_member = pd.DataFrame({'id_member': l_id, 'active': True, 'title_short': list(rules.title)[0],
                             'name_jpn_full': ['見本 ' + c for c in '太郎 花子 一郎 二郎 三郎 四郎 五郎 六郎'.split()],
                             **{q: [i % 2 == 0 for i in range(8)] for q in rules.qualification}})
    dict_seat, turn = {}, 0
    d_slot = rules.slot_table(d_cal)
    for date_duty, n in zip(d_slot['date_duty'], d_slot['cnt_max']):
        if split_date_duty(date_duty)[1] in rules.backups:
            continue
        for i in range(n):
            dict_seat[date_duty + (f'_{i + 1}' if i else '')] = l_id[turn % 8]
            turn += 1
    for date_duty in d_slot['date_duty']:
        date, duty = split_date_duty(date_duty)
        if duty in rules.backups:
            l_main = [i for seat, i in dict_seat.items() if split_date_duty(seat)[0] == date and split_date_duty(seat)[1] in rules.duty[duty]['backup_for']]
            dict_seat[date_duty] = None if any((i - id_member) % 2 == 0 for i in l_main) else l_id[date % 4 * 2]
    d_availability = pd.DataFrame([[(i + split_date_duty(dd)[0]) % 3 for i in l_id] for dd in d_slot['date_duty']],
                                  index=d_slot['date_duty'], columns=l_id)
    swap = build_swap_spec(rules, year, month, pd.DataFrame(list(dict_seat.items()), columns=['date_duty', 'id_member']),
                           d_member, d_availability, d_cal)
    names, options = {m['id_member']: m['name'] for m in swap['members']}, swap['options']
    times, exchange, l_other = swap['duty_times'], {}, []
    for key, slot in swap['slots'].items():
        if slot['id_member'] not in (None, id_member) and slot['label']:
            exchange.setdefault(slot['id_member'], []).append({'slot': key, 'label': slot['label']})
            l_other.append(slot)
    slots = []
    for key, slot in swap['slots'].items():
        if slot['id_member'] != id_member:
            continue

        def text(i):
            return None if i is None else slot['warn_text'][i]
        named = lambda l_option: None if l_option is None else [
            {**o, 'name': names[o['id']], 'warn': o.get('warn'), 'text': text(o.get('text'))} for o in l_option]
        slots.append({'slot': key, 'label': slot['label'], 'duty': split_date_duty(key)[1], **{k: slot.get(k) for k in ('main_label', 'oc_label', 'qual_label', 'sub_label')},
                      'options': named(slot['options']),
                      'can_clear': slot.get('can_clear', False), 'warn_clear': slot.get('warn_clear'), 'text_clear': text(slot.get('text_clear')),
                      'oc_options': named(slot.get('oc_options')), 'request': None,
                      'consent': {'to': None, 'oc_to': None} if options['consent'] else None,
                      'closed': False, 'time': times.get(split_date_duty(key)[1])})
    asks = [{'key': 'ask', 'label': l_other[0]['label'], 'from_name': names[l_other[0]['id_member']], 'back_label': None, 'comment': '学会のため', 'reply': None}]
    return {'slots': slots, 'applied': [], 'asks': asks if options['consent'] else [], 'consent': options['consent'],
            'exchange': exchange if options['exchange'] else None, 'days_before': options['days_before'], 'ics': options['ics'],
            'location': swap['location']}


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
            'answers': {q['key']: i % 2 == 0 for i, q in enumerate(payload['questions'])},
            'request': '第2週は学会のため不在です。'}


def sample_spec(rules, year, month, today):
    """(webform.json for one doctor per section, all of them with every qualification but those of
    whole sections; calendar)"""
    d_cal = rules.calendar_table(year, month, [d.day for d, _ in jpholiday.month_holidays(year, month)])
    d_cal_duty = duty_table(rules, d_cal, rules.slot_table(d_cal), 'webapp')
    titles = [l_title[0] for _, l_title in rules.sections]
    d_member = pd.DataFrame({
        'id_member': range(1, len(titles) + 1),
        'name_jpn_full': ['見本 太郎'] * len(titles),
        'title_short': titles,
        'active': True,
        **{q: True for q in rules.qualification},
    })
    deadline = today + datetime.timedelta(days=7)
    str_deadline = f"{deadline.month}/{deadline.day}({'月火水木金土日'[deadline.weekday()]})"
    # A made-up registered weekly schedule, in read_weekly_schedule's shape: (wday, slot) -> 'all' or
    # the weeks of the month (1-5) it applies to
    l_slot = rules.weekly_slots
    weekly = {(1, l_slot[0]): 'all', (3, l_slot[min(1, len(l_slot) - 1)]): frozenset({1, 3, 5}), (4, l_slot[-1]): 'all'}
    dict_weekly = {norm_id_member(i): weekly for i in d_member['id_member']}
    spec, _, _, _ = build_webform_spec(rules, year, month, d_cal, d_cal_duty, d_member, str_deadline, dict_weekly)
    return spec, d_cal


def main():
    today = datetime.date.today()
    next_month = (today.replace(day=1) + datetime.timedelta(days=32)).replace(day=1)
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--ym', default=next_month.strftime('%Y%m'), help='yyyymm (default: next month)')
    parser.add_argument('--rules', default=TEMPLATE_DEFAULT, help='a JSON file of rules, or one of the templates: '
                        + ', '.join(name for name, _, _ in list_templates()))
    parser.add_argument('--section', type=int, help="which of the survey's sections, counted from 0")
    parser.add_argument('--all', action='store_true', help='with everything switched on that the rules can add to the page')
    parser.add_argument('--previous', action='store_true', help='show as if already submitted once')
    parser.add_argument('--out', default=os.path.join(DIR_GAS, 'preview.html'))
    args = parser.parse_args()

    if args.rules.endswith('.json'):
        with open(os.path.expanduser(args.rules), encoding='utf-8') as f:
            rules = Rules(json.load(f))
    else:
        rules = Rules(template(args.rules))
    if args.all:
        rules = Rules({**rules.data, 'general': {**rules.data['general'], 'ask_reluctant': True, 'max_ng_days': 5, 'ask_ng_reason': True, 'allow_pin': True,
                                                 'swap_consent': True, 'swap_exchange': True, 'page_ics': True}})
    year, month = int(args.ym[:4]), int(args.ym[4:])
    year_prev, month_prev = (year, month - 1) if month > 1 else (year - 1, 12)
    ym, ym_prev = f'{year}{month:02d}', f'{year_prev}{month_prev:02d}'
    months = [{'ym': ym, 'editable': True, 'asks': 0},
              {'ym': ym_prev, 'editable': False, 'swap': True, 'asks': int(rules.general['swap_consent'])}]

    spec, _ = sample_spec(rules, year, month, today)
    l_section = [m['section'] for m in spec['members']]   # sections nobody is asked anything in have no page
    section = args.section if args.section is not None else l_section[min(2, len(l_section) - 1)]
    print('Sections: ' + ', '.join('{}={}'.format(i, spec['sections'][i]['name']) + (' *' if i == section else '') for i in l_section))
    payload = build_payload(spec, section, None, True, months)
    if args.previous:
        payload['previous'] = sample_previous(payload)
    spec_prev, d_cal_prev = sample_spec(rules, year_prev, month_prev, today)
    payload_prev = build_payload(spec_prev, section, None, False, months)
    payload_prev['previous'] = sample_previous(payload_prev)
    payload_prev['swap'] = sample_swap(rules, d_cal_prev, 1, year_prev, month_prev)
    payloads = {ym: payload, ym_prev: payload_prev}

    html = assemble(
        payload_json=json.dumps(payload, ensure_ascii=False).replace('<', '\\u003c'),
        before_payload=MOCK_RUN % json.dumps(payloads, ensure_ascii=False).replace('<', '\\u003c'),
        head_extra='<meta name="viewport" content="width=device-width, initial-scale=1">')
    with open(args.out, 'w', encoding='utf-8') as f:
        f.write(html)
    print('Wrote', args.out)


if __name__ == '__main__':
    main()
