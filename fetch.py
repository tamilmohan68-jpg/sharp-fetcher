# Sharp fetcher: runs on GitHub every 30 minutes.
# Collects the newspapers that block Cloudflare and sends them to the Sharp app.
# Logs only show counts and paper names, never what anyone follows.
import concurrent.futures as cf, html, json, os, re, time, urllib.parse, urllib.request

APP = os.environ['SHARP_URL'].rstrip('/')
KEY = os.environ['SHARP_KEY']
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36'

def http(url, body=None, timeout=25):
    h = {'user-agent': UA, 'accept': 'application/rss+xml, application/atom+xml, application/xml, text/xml, */*', 'accept-language': 'en-US,en;q=0.8'}
    if body is not None:
        h = {'x-key': KEY, 'content-type': 'application/json', 'user-agent': 'sharp-fetcher'}
    req = urllib.request.Request(url, data=body, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(4_000_000).decode('utf-8', 'replace')

def slim(xml, max_items=30, max_bytes=150_000):
    """Keep the feed's own structure but drop full article bodies and extra items."""
    xml = re.sub(r'<content:encoded>[\s\S]*?</content:encoded>', '', xml)
    items = re.findall(r'<item[\s>][\s\S]*?</item>', xml) or re.findall(r'<entry[\s>][\s\S]*?</entry>', xml)
    if not items:
        return None
    head = xml[:xml.find(items[0])]
    tail = xml[xml.rfind(items[-1]) + len(items[-1]):]
    n = min(max_items, len(items))
    while n > 5 and len(head) + sum(map(len, items[:n])) + len(tail) > max_bytes:
        n -= 5
    return head + ''.join(items[:n]) + tail

def gn_fallback(src):
    """Google News backup for a paper: the one listed by Sharp, or one built from the feed's own website."""
    for u in src['cands']:
        if 'news.google.com' in u:
            return u
    host = urllib.parse.urlparse(src['cands'][0]).hostname or ''
    host = re.sub(r'^(www|feeds|rss|api)\.', '', host)
    q = urllib.parse.quote(f'site:{host} when:2d')
    return f'https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en'

def try_direct(src):
    """Phase 1 (in parallel): the paper's own feed addresses."""
    last = 'no feed address'
    for url in src['cands']:
        if 'news.google.com' in url:
            continue
        try:
            x = slim(http(url))
            if x:
                return src['id'], {'x': x, 'gn': False}, 'ok'
            last = 'empty feed'
        except Exception as e:
            last = str(getattr(e, 'code', '') or type(e).__name__)
    return src['id'], None, 'failed: ' + last

def try_google(src):
    """Phase 2 (one at a time, so Google News doesn't rate-limit us). Widens to 7 days if 2 days is empty."""
    url = gn_fallback(src)
    last = 'Google News had nothing'
    for label, u in (('', url), (' (last 7 days)', url.replace('when%3A2d', 'when%3A7d'))):
        for tries in range(3):
            try:
                x = slim(http(u))
                if x:
                    return {'x': x, 'gn': True}, 'ok via Google News' + label
                break  # empty: try the wider window
            except Exception as e:
                last = 'Google News ' + str(getattr(e, 'code', '') or type(e).__name__)
                if getattr(e, 'code', '') == 429:
                    time.sleep(8 * (tries + 1))
                    continue
                break
        time.sleep(2)
    return None, 'failed: ' + last

def fetch_query(q):
    try:
        xml = http(q['url'])
    except Exception:
        return q['q'], None
    out = []
    for m in re.findall(r'<item>([\s\S]*?)</item>', xml)[:30]:
        t = re.search(r'<title>([\s\S]*?)</title>', m)
        g = re.search(r'<guid[^>]*>([\s\S]*?)</guid>', m) or re.search(r'<link>([\s\S]*?)</link>', m)
        title = html.unescape(re.sub(r'<!\[CDATA\[|\]\]>', '', t.group(1) if t else '')).strip()
        title = re.sub(r'\s+-\s+[^-]{2,60}$', '', title)
        out.append({'title': title, 'guid': (g.group(1) if g else title)[-40:]})
    return q['q'], out

def main():
    job = json.loads(_get_list())
    t0 = time.time()
    with cf.ThreadPoolExecutor(8) as pool:
        res = list(pool.map(try_direct, job['sources']))
    by_id = {x['id']: x for x in job['sources']}
    for n, (i, f, r) in enumerate(res):
        if f is None:
            f2, r2 = try_google(by_id[i])
            res[n] = (i, f2, r2 if f2 else r + '; ' + r2)
            time.sleep(1.5)
    qres = []
    for q in job['queries']:
        qres.append(fetch_query(q))
        time.sleep(1.5)
    feeds = {i: f for i, f, _ in res if f}
    report = {i: r for i, _, r in res}
    news = {q: items for q, items in qres if items is not None}
    blob = json.dumps({'t': int(time.time() * 1000), 'feeds': feeds}, separators=(',', ':')).encode()
    print(http(APP + '/api/ingest', body=blob, timeout=60))
    print(http(APP + '/api/ingest-news', body=json.dumps({'report': report, 'news': news}).encode(), timeout=60))
    print(f'{len(feeds)}/{len(res)} papers fetched in {time.time() - t0:.0f}s; {len(news)}/{len(qres)} follow checks done')
    for i, r in sorted(report.items()):
        if not r.startswith('ok'):
            print('  not available:', i, '-', r)

def _get_list():
    req = urllib.request.Request(APP + '/api/relay-list', headers={'x-key': KEY, 'user-agent': 'sharp-fetcher'})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode()

if __name__ == '__main__':
    main()
