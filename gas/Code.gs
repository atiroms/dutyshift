/**
 * dutyshift 当直希望調査 Web アプリ (Google Apps Script)
 *
 * Deployed once, by hand, as a web app ("Execute as: Me", "Who has access: Anyone") -- see
 * gas/README.md. It never talks to the Python side directly; the two only share Drive files
 * under dutyshift/:
 *
 *   config/webform_index.json     written by Python ("Ask", script/webform.py): every doctor's
 *                                 permanent token, and every published month with the doctors
 *                                 it covers. The newest month is open until "Collect" closes it
 *                                 (closed_at); earlier ones are read-only.
 *   result/<yyyy>/<mm>/webform.json
 *                                 written by Python from the department's rules
 *                                 (script/rules.py): that month's dates/duties, the sections with
 *                                 their duties and yes/no questions, and each doctor's starting
 *                                 answer (the slots their weekly schedule rules out start as 不可,
 *                                 the rest as 可).
 *   result/<yyyy>/<mm>/webform_response/<id_member>.json
 *                                 written here on every submission (latest answer only), plus
 *                                 one timestamped copy per submission in .../history/.
 *   result/<yyyy>/<mm>/swap.json  written by Python (script/swap.py) once the month's roster is
 *                                 out ("swap": true on its index entry): every slot, who holds
 *                                 it and who could take it over.
 *   result/<yyyy>/<mm>/swap_request/<id_member>.json
 *                                 written here: that doctor's swap requests (変更申請), one per
 *                                 slot, plus one timestamped copy per change in .../history/.
 *   result/<yyyy>/<mm>/swap_consent.json
 *                                 written here, if the rules want it (swap_consent): what the doctors
 *                                 asked to take over a slot say to it.
 *   config/webform_pin.json       written here: salted hashes of the PINs doctors locked their page
 *                                 with (allow_pin). Python only ever deletes one somebody forgot.
 *
 * Two ways in, the same data behind both:
 *   - doPost: a JSON API ({action: 'payload'|'submit'|'swap'|'swap_cancel'|'swap_reply'|'pin', ...}) for the
 *     static answer page
 *     (gas/build_page.py, hosted on GitHub Pages). That page calls it with fetch and no cookies,
 *     so it works for a doctor signed in to several Google accounts -- opening /exec directly in
 *     a browser then gets rewritten to .../macros/u/1/s/... and fails ("ファイルを開くことが
 *     できません").
 *   - doGet: serves the page itself (index/style/art/app.html), for links sent as
 *     <this web app's /exec URL>?t=<token> before the static page existed.
 * Either way a doctor's URL is <page>?t=<token>, the same every month; &ym=<yyyymm> picks a month
 * (default: the newest one they are part of). The token is the only credential:
 * it selects the doctor (with a PIN set, sent as "<token>~<PIN>"), and this script only ever sends a
 * doctor their own data -- never other doctors' tokens, answers or duties. The one exception is what a
 * swap needs, the same the shared calendar already shows: for the doctor's own slots, colleagues' names
 * and which of them are 交代候補; where the department's rules allow exchanges (swap_exchange), the
 * slots colleagues have; and where they ask for consent (swap_consent), the slot a colleague wants this
 * doctor to take.
 *
 * What the department's rules switch on reaches the page as `features` and as fields of `swap`. A page
 * talking to an older deployment of this script finds none of them and offers none of it.
 */

const PAGE_NAME = '当直希望調査';  // on error pages; a doctor's page takes its name from the month's data
const ROOT_FOLDER_NAME = 'dutyshift';
const SPEC_FILENAME = 'webform.json';
const INDEX_FILENAME = 'webform_index.json';
const RESPONSE_FOLDER_NAME = 'webform_response';
const HISTORY_FOLDER_NAME = 'history';
const SWAP_FILENAME = 'swap.json';
const SWAP_REQUEST_FOLDER_NAME = 'swap_request';
const CONSENT_FILENAME = 'swap_consent.json';
const PIN_FILENAME = 'webform_pin.json';
const PIN_TRIES = 5;             // wrong PINs in a row before a page is locked ...
const PIN_LOCK_SECONDS = 900;    // ... for this long
const MAX_COMMENT_LENGTH = 500;
const MAX_REQUEST_LENGTH = 2000;
// Optional Script Property: the data folder's Drive id, if it isn't a top-level "dutyshift"
// folder in My Drive (config.local.json's "root_folder" on the Python side).
const PROP_ROOT_FOLDER_ID = 'DUTYSHIFT_FOLDER_ID';


/* ---------------------------------------------------------------- entry points */

function doGet(e) {
  const params = (e && e.parameter) || {};
  try {
    const payload = getPayload(params.t, params.ym);
    const tmpl = HtmlService.createTemplateFromFile('index');
    tmpl.payloadJson = toScriptJson_(payload);
    return tmpl.evaluate()
      .setTitle(payload.title || PAGE_NAME)
      .addMetaTag('viewport', 'width=device-width, initial-scale=1');
  } catch (err) {
    return errorPage_(err);   // getPayload only throws messages meant for the doctor
  }
}

/** The static page's API (gas/build_page.py). Body: a JSON string, sent as text/plain so the
 * browser makes no CORS preflight -- {action: 'payload', t, ym?}, {action: 'submit', t, ym,
 * answer}, {action: 'swap', t, ym, request}, {action: 'swap_cancel', t, ym, slot},
 * {action: 'swap_reply', t, ym, key, reply} or {action: 'pin', t, ym, pin}. Always answers 200 with
 * {ok: true, result} or {ok: false, error: <message to show>}. */
function doPost(e) {
  let body;
  try {
    body = JSON.parse((e && e.postData && e.postData.contents) || '');
  } catch (err) {
    body = null;
  }
  if (!body || typeof body !== 'object') return json_({ ok: false, error: '不正なリクエストです。' });
  try {
    if (body.action === 'payload') {
      return json_({ ok: true, result: getPayload(body.t, body.ym) });
    }
    if (body.action === 'submit') {
      return json_({ ok: true, result: submitResponse(String(body.ym || ''), body.t, body.answer) });
    }
    if (body.action === 'swap') {
      return json_({ ok: true, result: submitSwap(String(body.ym || ''), body.t, body.request) });
    }
    if (body.action === 'swap_cancel') {
      return json_({ ok: true, result: cancelSwap(String(body.ym || ''), body.t, String(body.slot || '')) });
    }
    if (body.action === 'swap_reply') {
      return json_({ ok: true, result: replySwap(String(body.ym || ''), body.t, String(body.key || ''), body.reply) });
    }
    if (body.action === 'pin') {
      return json_({ ok: true, result: setPin(String(body.ym || ''), body.t, body.pin) });
    }
    return json_({ ok: false, error: '不正なリクエストです。' });
  } catch (err) {
    // These functions only ever throw a message meant for the doctor.
    return json_({ ok: false, error: (err && err.message) || 'エラーが発生しました。' });
  }
}

function json_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

/** Called from the page via google.script.run (or doPost). Returns {submitted_at}. */
function submitResponse(ym, token, answer) {
  const lock = LockService.getScriptLock();
  try {
    lock.waitLock(20000);
    const ctx = loadContext_(token, ym, true);
    if (ctx.ym !== ym || !ctx.editable) throw userError_('この月の受付は終了しています。');
    const clean = validateAnswer_(ctx, answer);
    const now = new Date();
    const record = Object.assign({
      version: 1,
      id_member: ctx.member.id_member,
      name: ctx.member.name,
      submitted_at: now.toISOString(),
    }, clean);
    const json = JSON.stringify(record, null, 2);

    const folder = getOrCreateFolder_(ctx.monthFolder, RESPONSE_FOLDER_NAME);
    writeFile_(folder, String(ctx.member.id_member) + '.json', json);
    const stamp = Utilities.formatDate(now, 'Asia/Tokyo', 'yyyyMMdd_HHmmss');
    getOrCreateFolder_(folder, HISTORY_FOLDER_NAME)
      .createFile(String(ctx.member.id_member) + '_' + stamp + '.json', json, MimeType.PLAIN_TEXT);
    return { submitted_at: record.submitted_at };
  } catch (err) {
    if (err && err.isUser) throw new Error(err.message);
    console.error(err && err.stack || err);
    throw new Error('保存中にエラーが発生しました。時間をおいて再度お試しください。');
  } finally {
    lock.releaseLock();
  }
}

/** Called from the page: ask for another doctor to take over one of this doctor's own slots.
 * request: {slot: '<date>_<duty>', to: id_member | null (leave an on-call slot empty),
 * oc_to: id_member | null (who takes the on-call slot the swap makes necessary), back: a slot of the
 * other doctor's to take in exchange | null, comment}.
 * Replaces an earlier request for the same slot. Returns the new swap section (buildSwap_). */
function submitSwap(ym, token, request) {
  return changeSwap_(ym, token, function (ctx, spec, requests, now, consents) {
    const clean = validateSwap_(ctx, spec, request);
    const record = clean.record;
    record.requested_at = now.toISOString();
    requests[clean.slot] = record;
    // Whoever is to take something over is asked on their own page; never the requesting doctor
    dropConsents_(consents, clean.slot);
    const ask = function (key, to, label, backLabel) {
      if (to === null || String(to) === String(ctx.member.id_member)) return;
      consents[key] = {
        from: ctx.member.id_member, from_name: ctx.member.name, to: to, label: label, back_label: backLabel,
        comment: record.comment, requested_at: record.requested_at, reply: null, replied_at: null,
      };
    };
    ask(clean.slot, record.to, record.label, record.back_label);
    ask(clean.slot + OC_SUFFIX, record.oc_to, record.label.split(' ')[0] + ' ' + spec.slots[clean.slot].oc_label, null);
  });
}

// The key of the consent of the doctor named for the on-call slot a swap makes necessary
const OC_SUFFIX = '#oc';

function dropConsents_(consents, slot) {
  delete consents[slot];
  delete consents[slot + OC_SUFFIX];
}

/** Called from the page: withdraw the request for one slot. Returns the new swap section. */
function cancelSwap(ym, token, slot) {
  return changeSwap_(ym, token, function (ctx, spec, requests, now, consents) {
    if (!hasOwn_(requests, slot)) throw userError_('この申請は見つかりません。ページを読み込み直してください。');
    if (!isPending_(ctx, spec, slot, requests[slot])) {
      throw userError_('この申請はすでに処理されているため、取り消せません。');
    }
    delete requests[slot];
    dropConsents_(consents, slot);
  });
}

/** Called from the page: this doctor's answer to a colleague who asked them to take a slot over. key: of
 * buildSwap_'s asks. Returns the new swap section. */
function replySwap(ym, token, key, reply) {
  const lock = LockService.getScriptLock();
  try {
    lock.waitLock(20000);
    const ctx = loadContext_(token, ym, true);
    const spec = ctx.ym === ym && ctx.swapOpen ? readJson_(ctx.monthFolder, SWAP_FILENAME) : null;
    if (!spec) throw userError_('この月の変更申請は受け付けていません。');
    if (typeof reply !== 'boolean') throw userError_('承諾するかどうかを選択してください。');
    const consents = readConsents_(ctx);
    if (!hasOwn_(consents, key) || !isAsk_(ctx, spec, key, consents[key])) {
      throw userError_('この依頼は取り消されたか、すでに反映されています。ページを読み込み直してください。');
    }
    consents[key].reply = reply;
    consents[key].replied_at = new Date().toISOString();
    writeFile_(ctx.monthFolder, CONSENT_FILENAME, JSON.stringify({ version: 1, consents: consents }, null, 2));
    return buildSwap_(ctx, spec, readRequests_(ctx), consents);
  } catch (err) {
    if (err && err.isUser) throw new Error(err.message);
    console.error(err && err.stack || err);
    throw new Error('保存中にエラーが発生しました。時間をおいて再度お試しください。');
  } finally {
    lock.releaseLock();
  }
}

/** Read this doctor's request file, let change(ctx, spec, requests, now, consents) edit it, write it back. */
function changeSwap_(ym, token, change) {
  const lock = LockService.getScriptLock();
  try {
    lock.waitLock(20000);
    const ctx = loadContext_(token, ym, true);
    if (ctx.ym !== ym || !ctx.swapOpen) throw userError_('この月の変更申請は受け付けていません。');
    const spec = readJson_(ctx.monthFolder, SWAP_FILENAME);
    if (!spec) throw userError_('この月の変更申請は受け付けていません。');
    const folder = getOrCreateFolder_(ctx.monthFolder, SWAP_REQUEST_FOLDER_NAME);
    const id = String(ctx.member.id_member);
    const record = readJson_(folder, id + '.json') || { requests: {} };
    const now = new Date();
    const consents = swapOptions_(spec).consent ? readConsents_(ctx) : {};
    change(ctx, spec, record.requests, now, consents);
    const json = JSON.stringify({
      version: 1, id_member: ctx.member.id_member, name: ctx.member.name,
      updated_at: now.toISOString(), requests: record.requests,
    }, null, 2);
    writeFile_(folder, id + '.json', json);
    const stamp = Utilities.formatDate(now, 'Asia/Tokyo', 'yyyyMMdd_HHmmss');
    getOrCreateFolder_(folder, HISTORY_FOLDER_NAME)
      .createFile(id + '_' + stamp + '.json', json, MimeType.PLAIN_TEXT);
    if (swapOptions_(spec).consent) {
      writeFile_(ctx.monthFolder, CONSENT_FILENAME, JSON.stringify({ version: 1, consents: consents }, null, 2));
    }
    return buildSwap_(ctx, spec, record.requests, consents);
  } catch (err) {
    if (err && err.isUser) throw new Error(err.message);
    console.error(err && err.stack || err);
    throw new Error('申請の保存中にエラーが発生しました。時間をおいて再度お試しください。');
  } finally {
    lock.releaseLock();
  }
}

/** Called from the page: lock it with a PIN (4 to 8 digits), or '' to do without one again. */
function setPin(ym, token, pin) {
  const lock = LockService.getScriptLock();
  try {
    lock.waitLock(20000);
    const ctx = loadContext_(token, ym, true);
    const text = String(pin || '');
    const config = first_(getRootFolder_().getFoldersByName('config'));
    const pins = readPins_(config);
    const id = String(ctx.member.id_member);
    if (text === '') {
      delete pins[id];
    } else {
      if (!options_(ctx.spec).pin) throw userError_('暗証番号は使えません。');
      if (!/^[0-9]{4,8}$/.test(text)) throw userError_('暗証番号は、4〜8 桁の数字にしてください。');
      const salt = Utilities.getUuid();
      pins[id] = { salt: salt, hash: pinHash_(salt, text) };
    }
    writeFile_(config, PIN_FILENAME, JSON.stringify({ version: 1, members: pins }, null, 2));
    return { has_pin: text !== '' };
  } catch (err) {
    if (err && err.isUser) throw new Error(err.message);
    console.error(err && err.stack || err);
    throw new Error('保存中にエラーが発生しました。時間をおいて再度お試しください。');
  } finally {
    lock.releaseLock();
  }
}

/** Called from the page on load (static page) and by its month switcher. Returns the same
 * payload doGet embeds. */
function getPayload(token, ym) {
  try {
    return buildPayload_(loadContext_(token, ym));
  } catch (err) {
    // The page then asks for the PIN and calls again
    if (err && err.isPin) return { pin_required: true, token: String(token).split('~')[0], message: err.message };
    if (err && err.isUser) throw new Error(err.message);
    console.error(err && err.stack || err);
    throw new Error('読み込み中にエラーが発生しました。時間をおいて再度お試しください。');
  }
}

/** For <?!= include_('...') ?> in index.html. */
function include_(name) {
  return HtmlService.createHtmlOutputFromFile(name).getContent();
}


/* ---------------------------------------------------------------- context */

function userError_(message) {
  const err = new Error(message);
  err.isUser = true;
  return err;
}

function pinError_(message) {
  const err = userError_(message);
  err.isPin = true;
  return err;
}

function readPins_(config) {
  return ((config && readJson_(config, PIN_FILENAME)) || {}).members || {};
}

function pinHash_(salt, pin) {
  return Utilities.base64Encode(Utilities.computeHmacSha256Signature(pin, salt));
}

/** Throws unless the PIN is right. Counts the wrong ones, under the script lock so that none slips by:
 * locked says whether the caller holds it already. */
function checkPin_(id, record, pin, locked) {
  if (pin === null) throw pinError_('暗証番号を入力してください。');
  const lock = LockService.getScriptLock();
  if (!locked) lock.waitLock(20000);
  try {
    const cache = CacheService.getScriptCache();
    const key = 'pin_fail_' + id;
    const fails = Number(cache.get(key) || 0);
    if (fails >= PIN_TRIES) throw pinError_('暗証番号の誤りが続いたため、15 分ほど開けません。時間をおいて再度お試しください。');
    if (pinHash_(record.salt, pin) !== record.hash) {
      cache.put(key, String(fails + 1), PIN_LOCK_SECONDS);
      throw pinError_('暗証番号が違います。お忘れの場合は、係の先生に消してもらってください。');
    }
    if (fails) cache.remove(key);
  } finally {
    if (!locked) lock.releaseLock();
  }
}

/** Only the newest published month takes answers, whoever's asking -- and only until "Collect"
 * closes it (script/webform.py::set_webform_closed). */
function isOpen_(month, allMonths) {
  return month.ym === allMonths[0].ym && !month.closed_at;
}

/** Swaps can be requested once Python has opened them for the month (script/swap.py::
 * publish_swap, when the provisional roster goes out), until the end of that month. */
function isSwapOpen_(month) {
  return !!month.swap && month.ym >= Utilities.formatDate(new Date(), 'Asia/Tokyo', 'yyyyMM');
}

/** credential: the token, or "<token>~<PIN>". locked: whether the caller holds the script lock. */
function loadContext_(credential, ym, locked) {
  const part = String(credential || '').split('~');
  const token = part[0];
  if (!/^[A-Za-z0-9_-]{16,64}$/.test(token)) {
    throw userError_('URL が正しくありません。お送りしたメールのリンクから開いてください。');
  }
  const root = getRootFolder_();
  const config = first_(root.getFoldersByName('config'));
  const index = config && readJson_(config, INDEX_FILENAME);
  const member = index && (index.members || []).filter(function (m) { return m.token === token; })[0];
  if (!member) {
    throw userError_('URL が正しくないか、無効になっています。お送りしたメールのリンクから開いてください。');
  }
  const id = String(member.id_member);
  const pin = readPins_(config)[id] || null;
  if (pin) checkPin_(id, pin, part.length > 1 ? part[1] : null, !!locked);
  const allMonths = index.months || [];  // newest first
  const months = allMonths.filter(function (m) {
    return (m.members || []).map(String).indexOf(id) >= 0;
  });
  if (months.length === 0) throw userError_('現在ご回答いただける調査はありません。');

  const current = months.filter(function (m) { return m.ym === String(ym || ''); })[0] || months[0];
  const monthFolder = getMonthFolder_(current.ym);
  const spec = monthFolder && readJson_(monthFolder, SPEC_FILENAME);
  const specMember = spec && (spec.members || []).filter(function (m) { return String(m.id_member) === id; })[0];
  if (!specMember) throw userError_('この月の調査が見つかりません。');

  return {
    ym: current.ym,
    editable: isOpen_(current, allMonths),
    swapOpen: isSwapOpen_(current),
    months: months.map(function (m) {
      return { ym: m.ym, editable: isOpen_(m, allMonths), swap: isSwapOpen_(m), consent: !!m.consent };
    }),
    hasPin: !!pin,
    monthFolder: monthFolder,
    spec: spec,
    member: {
      id_member: specMember.id_member, name: specMember.name, token: token,
      unavailable: specMember.unavailable || [],
    },
    section: spec.sections[specMember.section],
    // The doctor's own duties: also those their qualifications let them take (ECT当番). Months
    // published before the survey asked about these list none on the member.
    duties: specMember.duties || spec.sections[specMember.section].duties,
  };
}

/** The yes/no questions of a section: [{key, label, yes, no}]. Months published before the
 * questions were part of the department's rules only say which of these two they ask. */
function questions_(section) {
  return section.questions || [
    { key: 'designation', label: '指定医の有無', yes: '指定医', no: '非指定医' },
    { key: 'assign_twice', label: '月2回のご担当', yes: '可', no: '不可' },
  ].filter(function (q) { return section['ask_' + q.key]; });
}

/** What the department's rules switch on for the survey (script/webform.py::build_webform_spec). */
function options_(spec) {
  return spec.options || {};
}

/** ... and for swaps (script/swap.py::build_swap_spec). */
function swapOptions_(spec) {
  return spec.options || {};
}

/** Everything one doctor's page needs, and nothing about anyone else beyond what a swap of their
 * own slots needs (buildSwap_). The page may be older than this script (a copy still open, or not
 * rebuilt yet); such a one goes by ask_designation and ask_assign_twice. */
function buildPayload_(ctx) {
  const spec = ctx.spec;
  const section = ctx.section;
  const options = options_(spec);
  const asked = {};
  ctx.duties.forEach(function (d) { asked[d] = true; });

  const dutyLabels = {};
  const dutyShort = {};
  ctx.duties.forEach(function (d) {
    dutyLabels[d] = spec.duty_labels[d];
    dutyShort[d] = spec.duty_short[d];
  });

  return {
    ym: ctx.ym,
    token: ctx.member.token,
    editable: ctx.editable,
    months: ctx.months.map(function (m) {
      return { ym: m.ym, editable: m.editable, swap: m.swap, asks: m.ym === ctx.ym ? 0 : countAsks_(ctx, m) };
    }),
    features: {
      reluctant: !!options.reluctant,
      max_ng_days: typeof options.max_ng_days === 'number' ? options.max_ng_days : null,
      ng_reason: !!options.ng_reason,
      pin: !!options.pin,
      has_pin: ctx.hasPin,
    },
    year: spec.year,
    month: spec.month,
    title: spec.title,
    survey_name: spec.survey_name || null,
    deadline: spec.deadline,
    name: ctx.member.name,
    duties: ctx.duties,
    duty_labels: dutyLabels,
    duty_short: dutyShort,
    initial_unavailable: ctx.member.unavailable,
    questions: questions_(section),
    ask_designation: !!section.ask_designation,
    ask_assign_twice: !!section.ask_assign_twice,
    days: spec.days.map(function (day) {
      return {
        date: day.date,
        wday: day.wday,
        holiday: day.holiday,
        holiday_wday: day.holiday_wday,
        label: day.label,
        duties: day.duties.filter(function (d) { return asked[d]; }),
      };
    }),
    previous: readPrevious_(ctx),
    swap: readSwap_(ctx),
  };
}

/** The page's 変更申請 section, or null while swaps aren't open for this month. */
function readSwap_(ctx) {
  if (!ctx.swapOpen) return null;
  const spec = readJson_(ctx.monthFolder, SWAP_FILENAME);
  if (!spec) return null;
  return buildSwap_(ctx, spec, readRequests_(ctx), swapOptions_(spec).consent ? readConsents_(ctx) : {});
}

/** This doctor's swap requests: {slot: request}. */
function readRequests_(ctx) {
  const folder = first_(ctx.monthFolder.getFoldersByName(SWAP_REQUEST_FOLDER_NAME));
  const record = folder && readJson_(folder, String(ctx.member.id_member) + '.json');
  return (record && record.requests) || {};
}

/** Everybody's consents: {key: {from, from_name, to, label, back_label, comment, requested_at, reply, replied_at}}. */
function readConsents_(ctx) {
  return (readJson_(ctx.monthFolder, CONSENT_FILENAME) || {}).consents || {};
}

/** Whether this doctor is being asked, and the request still waits for the operator. */
function isAsk_(ctx, spec, key, consent) {
  const slotKey = key.split('#')[0];
  const slot = hasOwn_(spec.slots, slotKey) ? spec.slots[slotKey] : null;
  return String(consent.to) === String(ctx.member.id_member) && !!slot && slot.id_member !== null
    && String(slot.id_member) === String(consent.from)
    && !(slot.since && new Date(consent.requested_at) < new Date(slot.since));
}

/** How many colleagues wait for this doctor's answer in another month than the one shown. */
function countAsks_(ctx, month) {
  if (!month.swap || !month.consent) return 0;
  const folder = getMonthFolder_(month.ym);
  const spec = folder && readJson_(folder, SWAP_FILENAME);
  if (!spec) return 0;
  const consents = readConsents_({ monthFolder: folder });
  return Object.keys(consents).filter(function (key) {
    return consents[key].reply === null && isAsk_(ctx, spec, key, consents[key]);
  }).length;
}

/** Whether swaps of a slot are still taken: the rules may close them so many days before it. */
function isTooLate_(spec, key) {
  const days = swapOptions_(spec).days_before;
  if (typeof days !== 'number') return false;
  const today = Utilities.formatDate(new Date(), 'Asia/Tokyo', 'yyyy-MM-dd').split('-').map(Number);
  const left = (Date.UTC(spec.year, spec.month - 1, Number(key.split('_')[0])) - Date.UTC(today[0], today[1] - 1, today[2])) / 86400000;
  return left < days;
}

/** {slots: this doctor's own slots with the doctors who could take each, what giving it to them
 * would bring about (warn: its kind, text: in words) and their pending request if any, applied:
 * their requests the roster already reflects, asks: the requests of colleagues this doctor is to
 * consent to, exchange: {id_member: [{slot, label}]}, what each colleague could give in exchange}. */
function buildSwap_(ctx, spec, requests, consents) {
  const names = memberNames_(spec);
  const options = swapOptions_(spec);
  const times = spec.duty_times || {};
  const slots = [];
  Object.keys(spec.slots).forEach(function (key) {
    const slot = spec.slots[key];
    if (!isOwn_(ctx, slot)) return;
    const texts = slot.warn_text || [];
    const named = function (o) {
      return { id: o.id, name: names[o.id], group: o.group, warn: o.warn || null, text: texts[o.text] || null };
    };
    slots.push({
      slot: key,
      label: slot.label,
      duty: key.split('_')[1],
      main_label: slot.main_label || null,
      oc_label: slot.oc_label || null,
      qual_label: slot.qual_label || null,
      sub_label: slot.sub_label || null,
      options: slot.options.map(named),
      can_clear: !!slot.can_clear,
      warn_clear: slot.warn_clear || null,
      text_clear: texts[slot.text_clear] || null,
      oc_options: slot.oc_options ? slot.oc_options.map(named) : null,
      request: hasOwn_(requests, key) && isPending_(ctx, spec, key, requests[key]) ? requests[key] : null,
      consent: options.consent ? { to: consentOf_(consents, key), oc_to: consentOf_(consents, key + OC_SUFFIX) } : null,
      closed: isTooLate_(spec, key),
      time: times[key.split('_')[1]] || null,
    });
  });
  const applied = Object.keys(requests).filter(function (key) {
    const slot = hasOwn_(spec.slots, key) ? spec.slots[key] : null;
    return slot && !isOwn_(ctx, slot) && slot.id_member === requests[key].to;
  }).map(function (key) {
    return { label: requests[key].label, to_name: requests[key].to_name };
  });
  const asks = !options.consent ? [] : Object.keys(consents).filter(function (key) {
    return isAsk_(ctx, spec, key, consents[key]);
  }).map(function (key) {
    const c = consents[key];
    return { key: key, label: c.label, from_name: c.from_name, back_label: c.back_label || null, comment: c.comment, reply: c.reply };
  });
  return {
    slots: slots,
    applied: applied,
    asks: asks,
    consent: !!options.consent,
    exchange: options.exchange ? exchangeSlots_(ctx, spec) : null,
    days_before: typeof options.days_before === 'number' ? options.days_before : null,
    ics: !!options.ics,
    location: spec.location || '',
  };
}

/** 'yes', 'no', 'waiting', or null where nobody is asked. */
function consentOf_(consents, key) {
  if (!hasOwn_(consents, key)) return null;
  return consents[key].reply === null ? 'waiting' : consents[key].reply ? 'yes' : 'no';
}

/** {id_member: [{slot, label}]}: the slots each colleague could give this doctor in exchange, those of
 * duties this doctor takes. */
function exchangeSlots_(ctx, spec) {
  const result = {};
  Object.keys(spec.slots).forEach(function (key) {
    const slot = spec.slots[key];
    if (slot.id_member === null || isOwn_(ctx, slot) || !slot.label) return;
    if (ctx.duties.indexOf(key.split('_')[1]) < 0 || isTooLate_(spec, key)) return;
    (result[slot.id_member] = result[slot.id_member] || []).push({ slot: key, label: slot.label });
  });
  return result;
}

function memberNames_(spec) {
  const names = {};
  spec.members.forEach(function (m) { names[m.id_member] = m.name; });
  return names;
}

function isOwn_(ctx, slot) {
  return slot.id_member !== null && String(slot.id_member) === String(ctx.member.id_member);
}

/** Still waiting for the operator: the doctor still holds the slot, and no swap of it has been
 * applied since ("since" is the time of the last one). */
function isPending_(ctx, spec, key, request) {
  const slot = hasOwn_(spec.slots, key) ? spec.slots[key] : null;
  return !!slot && isOwn_(ctx, slot)
    && !(slot.since && new Date(request.requested_at) < new Date(slot.since));
}

function hasOwn_(obj, key) {
  return Object.prototype.hasOwnProperty.call(obj, key);
}

function readPrevious_(ctx) {
  const folder = first_(ctx.monthFolder.getFoldersByName(RESPONSE_FOLDER_NAME));
  const prev = folder && readJson_(folder, String(ctx.member.id_member) + '.json');
  if (!prev) return null;
  return {
    submitted_at: prev.submitted_at,
    availability: prev.availability || {},
    overridden: prev.overridden || [],
    answers: prev.answers || { designation: prev.designation, assign_twice: prev.assign_twice },
    designation: prev.designation,
    assign_twice: prev.assign_twice,
    request: prev.request || '',
    ng_reason: prev.ng_reason || '',
  };
}


/* ---------------------------------------------------------------- validation */

/** 0 不可, 1 可, 2 希望; 3 できれば避けたい, where the rules have it. */
function isCode_(v, options) {
  return v === 0 || v === 1 || v === 2 || (v === 3 && !!options.reluctant);
}

/** Re-checks everything the page already checks: the page is not trusted. */
function validateAnswer_(ctx, answer) {
  if (!answer || typeof answer !== 'object') throw userError_('回答の形式が正しくありません。');
  const options = options_(ctx.spec);
  const asked = {};
  ctx.duties.forEach(function (d) { asked[d] = true; });

  const availIn = answer.availability || {};
  const availability = {};
  const missing = [];
  ctx.spec.days.forEach(function (day) {
    day.duties.forEach(function (duty) {
      if (!asked[duty]) return;
      const key = day.date + '_' + duty;
      if (isCode_(availIn[key], options)) availability[key] = availIn[key];
      else missing.push(day.label + ' ' + ctx.spec.duty_labels[duty]);
    });
  });
  if (missing.length > 0) {
    throw userError_('未入力の枠があります: ' + missing.slice(0, 5).join('、') + (missing.length > 5 ? ' ほか' : ''));
  }

  // Days ruled out beyond those the weekly schedule rules out from the start
  const ngDays = {};
  Object.keys(availability).forEach(function (key) {
    if (availability[key] === 0 && ctx.member.unavailable.indexOf(key) < 0) ngDays[key.split('_')[0]] = true;
  });
  if (typeof options.max_ng_days === 'number' && Object.keys(ngDays).length > options.max_ng_days) {
    throw userError_('「不可」にできるのは ' + options.max_ng_days + ' 日までです（いま ' + Object.keys(ngDays).length + ' 日）。');
  }

  const overridden = (Array.isArray(answer.overridden) ? answer.overridden : [])
    .filter(function (key) { return Object.prototype.hasOwnProperty.call(availability, key); });

  const answers = {};
  questions_(ctx.section).forEach(function (q) {
    // A page older than "answers" sends the two questions it knows by themselves.
    const value = answer.answers ? answer.answers[q.key] : answer[q.key];
    if (typeof value !== 'boolean') throw userError_('「' + q.label + '」を選択してください。');
    answers[q.key] = value;
  });

  return {
    availability: availability,
    overridden: overridden,
    answers: answers,
    designation: hasOwn_(answers, 'designation') ? answers.designation : null,
    assign_twice: hasOwn_(answers, 'assign_twice') ? answers.assign_twice : null,
    request: String(answer.request || '').trim().slice(0, MAX_REQUEST_LENGTH),
    ng_reason: options.ng_reason ? String(answer.ng_reason || '').trim().slice(0, MAX_REQUEST_LENGTH) : '',
  };
}


/** Only the doctor's own slots, only doctors on the roster. Who can take a slot is not limited to
 * the 交代候補: doctors may have agreed on it between themselves. */
function validateSwap_(ctx, spec, request) {
  if (!request || typeof request !== 'object') throw userError_('申請の形式が正しくありません。');
  const key = String(request.slot || '');
  const slot = hasOwn_(spec.slots, key) ? spec.slots[key] : null;
  if (!slot || !isOwn_(ctx, slot)) {
    throw userError_('この枠の担当者が変わっています。ページを読み込み直してください。');
  }
  if (isTooLate_(spec, key)) {
    throw userError_('この枠の申請は締め切られました（担当日の ' + swapOptions_(spec).days_before + ' 日前まで）。係の先生にご相談ください。');
  }
  const names = memberNames_(spec);
  let toName = '担当なし';
  let option = null;
  if (request.to === null) {
    if (!slot.can_clear) throw userError_('交代後の担当者を選択してください。');
  } else {
    option = slot.options.filter(function (o) { return o.id === request.to; })[0];
    if (!option) throw userError_('交代後の担当者を選択してください。');
    toName = names[option.id];
  }
  let ocTo = null;
  if (request.oc_to !== null && request.oc_to !== undefined && option && option.warn === 'oc_needed') {
    if (!(slot.oc_options || []).some(function (o) { return o.id === request.oc_to; })) {
      throw userError_(slot.oc_label + 'の担当者を選択し直してください。');
    }
    ocTo = request.oc_to;
  }
  let back = null;
  if (request.back !== null && request.back !== undefined && request.back !== '') {
    back = option && swapOptions_(spec).exchange
      ? (exchangeSlots_(ctx, spec)[option.id] || []).filter(function (x) { return x.slot === request.back; })[0] : null;
    if (!back || slotPart_(back.slot) === slotPart_(key)) throw userError_('交換する枠を選択し直してください。');
  }
  return {
    slot: key,
    record: {
      label: slot.label,
      to: request.to,
      to_name: toName,
      oc_to: ocTo,
      oc_to_name: ocTo === null ? null : names[ocTo],
      back: back && back.slot,
      back_label: back && back.label,
      comment: String(request.comment || '').trim().slice(0, MAX_COMMENT_LENGTH),
    },
  };
}


/** '14_night_2', the second doctor of a slot -> '14_night'. */
function slotPart_(key) {
  return key.split('_').slice(0, 2).join('_');
}


/* ---------------------------------------------------------------- Drive */

/** The first of DriveApp's results that isn't in the trash, or null. Google doesn't say whether it
 * lists those too; if it does, a file deleted by hand, or a month deleted and made anew (e.g.
 * after a trial run), would be read from and written to there. */
function first_(it) {
  while (it.hasNext()) {
    const item = it.next();
    if (!item.isTrashed()) return item;
  }
  return null;
}

function getRootFolder_() {
  const id = PropertiesService.getScriptProperties().getProperty(PROP_ROOT_FOLDER_ID);
  if (id) return DriveApp.getFolderById(id);
  const folder = first_(DriveApp.getRootFolder().getFoldersByName(ROOT_FOLDER_NAME));
  if (!folder) throw new Error('Folder "' + ROOT_FOLDER_NAME + '" not found in My Drive');
  return folder;
}

/** dutyshift/result/<yyyy>/<mm>, or null. The folder id is cached for 6 hours. */
function getMonthFolder_(ym) {
  const cache = CacheService.getScriptCache();
  const key = 'month_folder_' + ym;
  const cached = cache.get(key);
  if (cached) {
    try {
      const known = DriveApp.getFolderById(cached);
      if (!known.isTrashed()) return known;
    } catch (err) {
      // no longer there at all
    }
    cache.remove(key);
  }
  let folder = getRootFolder_();
  const path = ['result', ym.slice(0, 4), ym.slice(4, 6)];
  for (let i = 0; i < path.length; i++) {
    folder = first_(folder.getFoldersByName(path[i]));
    if (!folder) return null;
  }
  cache.put(key, folder.getId(), 21600);
  return folder;
}

function getOrCreateFolder_(parent, name) {
  return first_(parent.getFoldersByName(name)) || parent.createFolder(name);
}

function readJson_(folder, name) {
  const file = first_(folder.getFilesByName(name));
  return file && JSON.parse(file.getBlob().getDataAsString('UTF-8'));
}

function writeFile_(folder, name, content) {
  const file = first_(folder.getFilesByName(name));
  if (file) file.setContent(content);
  else folder.createFile(name, content, MimeType.PLAIN_TEXT);
}


/* ---------------------------------------------------------------- HTML helpers */

/** JSON safe to inline inside a <script> element. */
function toScriptJson_(obj) {
  return JSON.stringify(obj)
    .replace(/</g, '\\u003c')
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029');
}

function escapeHtml_(s) {
  return String(s).replace(/[&<>"']/g, function (c) {
    return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
  });
}

function errorPage_(err) {
  const message = (err && err.message) || 'エラーが発生しました。時間をおいて再度お試しください。';
  const html = '<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">'
    + '<style>body{font-family:-apple-system,BlinkMacSystemFont,"Hiragino Sans","Noto Sans JP",sans-serif;'
    + 'color:#1f2937;background:#f5f6f8;margin:0;padding:48px 20px;}'
    + '.box{max-width:480px;margin:0 auto;background:#fff;border-radius:12px;padding:28px;'
    + 'box-shadow:0 1px 3px rgba(0,0,0,.08);line-height:1.7;}</style></head><body>'
    + '<div class="box"><h1 style="font-size:18px;margin:0 0 12px;">' + escapeHtml_(PAGE_NAME) + '</h1><p>'
    + escapeHtml_(message) + '</p></div></body></html>';
  return HtmlService.createHtmlOutput(html)
    .setTitle(PAGE_NAME)
    .addMetaTag('viewport', 'width=device-width, initial-scale=1');
}
