"""Build the static answer page, web/index.html, for hosting on GitHub Pages.

It's the same page the web app serves (index/style/art/app.html, inlined), minus the embedded
payload: on load it reads the doctor's token from its own URL (?t=<token>[&ym=<yyyymm>]) and asks
the web app for the data, through gas/Code.gs::doPost. Those calls go out with no cookies, so a
doctor signed in to several Google accounts doesn't hit the .../macros/u/1/s/... error that
opening the /exec URL directly in a browser gives. The page holds no data and no token itself,
only the /exec URL it calls.

    python gas/build_page.py                  # /exec URL from Drive's config.json url_webapp
    python gas/build_page.py --api https://script.google.com/macros/s/.../exec

Re-run it after changing gas/index.html, style.html, art.html or app.html, then publish web/ (see
gas/README.md). Doctors' links point here once config.json has "url_page" set to the page's
address (script/webform.py::survey_base_url).
"""
import argparse, json, os, re, sys

DIR_GAS = os.path.dirname(os.path.abspath(__file__))
DIR_REPO = os.path.dirname(DIR_GAS)

# google.script.run, as far as app.html uses it, over fetch to the web app's doPost. Every read
# of google.script.run returns a fresh runner, like the real one does.
SHIM = """<script>
(function () {
  var API = %s;
  var NETWORK_ERROR = '通信に失敗しました。通信環境をご確認のうえ、再度お試しください。';
  function runner() {
    var ok = function () {}, ng = function () {};
    function call(body) {
      fetch(API, {
        method: 'POST',
        credentials: 'omit',      // no Google cookies: the /u/N/ multi-account rewrite never happens
        redirect: 'follow',
        headers: { 'Content-Type': 'text/plain;charset=utf-8' },  // a simple request: no CORS preflight
        body: JSON.stringify(body)
      }).then(function (res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      }).then(function (res) {
        if (res && res.ok) ok(res.result);
        else ng(new Error((res && res.error) || NETWORK_ERROR));
      }, function () {
        ng(new Error(NETWORK_ERROR));
      });
    }
    var r = {
      withSuccessHandler: function (f) { ok = f; return r; },
      withFailureHandler: function (f) { ng = f; return r; },
      getPayload: function (token, ym) { call({ action: 'payload', t: token, ym: ym }); },
      submitResponse: function (ym, token, answer) { call({ action: 'submit', ym: ym, t: token, answer: answer }); },
      submitSwap: function (ym, token, request) { call({ action: 'swap', ym: ym, t: token, request: request }); },
      cancelSwap: function (ym, token, slot) { call({ action: 'swap_cancel', ym: ym, t: token, slot: slot }); }
    };
    return r;
  }
  window.google = { script: {} };
  Object.defineProperty(window.google.script, 'run', { get: runner });
})();
</script>
"""

# The icons are web/*.png, drawn by tools/app_icon.py. No web manifest on purpose: its start_url
# would replace the doctor's own ?t=<token> link when the page is added to a home screen.
HEAD_EXTRA = """<meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="referrer" content="no-referrer">
  <meta name="robots" content="noindex, nofollow">
  <meta name="theme-color" content="#2a72ba">
  <link rel="icon" type="image/png" sizes="32x32" href="favicon-32.png">
  <link rel="icon" type="image/png" sizes="192x192" href="icon-192.png">
  <link rel="apple-touch-icon" href="apple-touch-icon.png">
  <title>当直希望調査</title>"""


def assemble(payload_json='', before_payload='', head_extra=''):
    """index.html with the include_() calls inlined and the payload placeholder filled -- what
    Apps Script's HtmlService would serve, rendered outside it. Also used by gas/preview.py."""
    def read(name):
        with open(os.path.join(DIR_GAS, name + '.html'), encoding='utf-8') as f:
            return f.read()

    html = read('index')
    html = re.sub(r"<\?!= include_\('(\w+)'\); \?>", lambda m: read(m.group(1)), html)
    html = html.replace('<?!= payloadJson ?>', payload_json)
    if before_payload:
        html = html.replace('<script type="application/json" id="payload">',
                            before_payload + '<script type="application/json" id="payload">', 1)
    if head_extra:
        html = html.replace('<meta charset="utf-8">', '<meta charset="utf-8">\n  ' + head_extra, 1)
    if '<?' in html:
        raise ValueError('Unrendered Apps Script template tag left in the page: ' + html[html.index('<?'):][:60])
    return html


def api_url_from_drive():
    sys.path.insert(0, DIR_REPO)
    from script.drive_io import load_config, get_services, check_gdrive_path, SCOPE_ALL
    from script.helper import load_drive_config
    services = get_services(load_config(), SCOPE_ALL)
    result = check_gdrive_path(services.drive, 'dutyshift/config', quiet=True)
    if not result['exist']:
        raise FileNotFoundError('dutyshift/config not found on Drive.')
    url = load_drive_config(services.drive, result['l_id_folder'][-1]).get('url_webapp')
    if not url:
        raise KeyError("dutyshift/config/config.json has no 'url_webapp'.")
    return url


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--api', help="the web app's /exec URL (default: config.json's url_webapp on Drive)")
    parser.add_argument('--out', default=os.path.join(DIR_REPO, 'web', 'index.html'))
    args = parser.parse_args()

    api = args.api or api_url_from_drive()
    if not re.match(r'^https://script\.google\.com/macros/s/[\w-]+/exec$', api) and not args.api:
        raise ValueError('url_webapp does not look like a web app /exec URL: ' + api)
    if '/macros/u/' in api:
        raise ValueError('Use the /exec URL without /u/<n>/ in it: ' + api)

    html = assemble(before_payload=SHIM % json.dumps(api), head_extra=HEAD_EXTRA)
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, 'w', encoding='utf-8') as f:
        f.write(html)
    print('Wrote', args.out, '(API: ' + api + ')')


if __name__ == '__main__':
    main()
