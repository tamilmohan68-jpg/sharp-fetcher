# Sharp / Vazhi fetcher: runs on GitHub every 30 minutes.
# Collects the newspapers and sends them to the app (Sharp or Vazhi, set by SHARP_URL).
# Order for each paper: its own feed -> Google News -> headlines read from its home page.
# Logs only show counts and paper names, never what anyone follows.
import calendar, concurrent.futures as cf, html, json, os, re, ssl, time, urllib.error, urllib.parse, urllib.request
from email.utils import formatdate, parsedate_to_datetime

APP = os.environ['SHARP_URL'].rstrip('/')
KEY = os.environ['SHARP_KEY']
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36'

def http(url, body=None, timeout=25, limit=4_000_000):
    h = {'user-agent': UA, 'accept': 'application/rss+xml, application/atom+xml, application/xml, text/xml, */*', 'accept-language': 'en-US,en;q=0.8'}
    if body is not None:
        h = {'x-key': KEY, 'content-type': 'application/json', 'user-agent': 'sharp-fetcher'}
    req = urllib.request.Request(url, data=body, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(limit).decode('utf-8', 'replace')
    except urllib.error.URLError as e:
        # Many small news sites forget part of their security certificate. Browsers cope; Python refuses.
        # For reading a public newspaper page (nothing is sent) we accept it, but never when sending to the app.
        if body is None and isinstance(getattr(e, 'reason', None), ssl.SSLCertVerificationError):
            with urllib.request.urlopen(req, timeout=timeout, context=ssl._create_unverified_context()) as r:
                return r.read(limit).decode('utf-8', 'replace')
        raise

def why(e):
    """Short reason for the log: an HTTP code, or what went wrong with the connection."""
    if getattr(e, 'code', ''):
        return str(e.code)
    r = getattr(e, 'reason', None)
    if r is not None:
        n = type(r).__name__
        return {'gaierror': 'site address not found', 'TimeoutError': 'timed out', 'timeout': 'timed out',
                'ConnectionRefusedError': 'connection refused', 'ConnectionResetError': 'connection cut by site'}.get(n, n + ' ' + str(r)[:60])
    return type(e).__name__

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

def with_history(url, first, days):
    """For papers kept for months (May 17): walk the WordPress feed pages (?paged=2, 3, ...) back `days` days."""
    items = re.findall(r'<item[\s>][\s\S]*?</item>', first)
    if not items:
        return None
    head = first[:first.find(items[0])]
    tail = first[first.rfind(items[-1]) + len(items[-1]):]
    cutoff = time.time() - days * 86400
    def when(it):
        d = re.search(r'<pubDate>([^<]+)</pubDate>', it)
        try:
            return parsedate_to_datetime(d.group(1)).timestamp() if d else 0
        except Exception:
            return 0
    for page in range(2, 40):
        if not items or when(items[-1]) < cutoff:
            break
        try:
            more = re.findall(r'<item[\s>][\s\S]*?</item>', http(url + ('&' if '?' in url else '?') + 'paged=%d' % page))
        except Exception:
            break
        if not more:
            break
        items += more
        time.sleep(0.5)
    seen, keep = set(), []
    for it in items:
        link = re.search(r'<link>([^<]+)</link>', it)
        k = link.group(1) if link else it[:200]
        if k in seen or when(it) < cutoff:
            continue
        seen.add(k)
        keep.append(re.sub(r'<content:encoded>[\s\S]*?</content:encoded>', '', it))
    return head + ''.join(keep[:600]) + tail if keep else None

def try_direct(src):
    """Phase 1 (in parallel): the paper's own feed addresses."""
    last = 'no feed address'
    for url in src['cands']:
        if 'news.google.com' in url:
            continue
        try:
            if src.get('history'):
                x = with_history(url, http(url), src['history'])
                if x:
                    return src['id'], {'x': x, 'gn': False}, 'ok (%d articles)' % x.count('<item')
            x = slim(http(url))
            if x:
                return src['id'], {'x': x, 'gn': False}, 'ok'
            last = 'empty feed'
        except Exception as e:
            last = why(e)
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
                last = 'Google News ' + why(e)
                if getattr(e, 'code', '') == 429:
                    time.sleep(8 * (tries + 1))
                    continue
                break
        time.sleep(2)
    return None, 'failed: ' + last

SKIP_PATH = re.compile(r'/(category|categories|tag|tags|author|page|section|topic|topics|search|login|subscribe|epaper|e-paper|about|contact|privacy|terms|videos?|photos?|gallery|live-tv|web-stories)(/|$)', re.I)

def _root(host):
    p = (host or '').lower().split('.')
    return '.'.join(p[-3:] if re.search(r'\.(co|com|org|net|gov|ac)\.[a-z]{2}$', host or '') else p[-2:])

def scrape_home(src, prev):
    """Phase 3: read headlines straight from the paper's home page (for sites with no feed and nothing on Google News).
    A headline keeps the time it was first seen, taken from the copy the app already has."""
    last = 'no home page'
    for home in src.get('homes') or []:
        # first the usual feed addresses a site may have without advertising them
        for path in ('feed/', 'rss/', 'rss.xml', 'feed.xml', 'index.xml'):
            try:
                x = slim(http(urllib.parse.urljoin(home, path)))
                if x:
                    return {'x': x, 'gn': False}, 'ok via ' + path
            except Exception:
                pass
        try:
            page = http(home, timeout=45)  # some home pages are slow
        except Exception as e:
            last = 'home page ' + why(e)
            # also try the address with/without www
            u = urllib.parse.urlparse(home)
            alt = u._replace(netloc=u.netloc[4:] if u.netloc.startswith('www.') else 'www.' + u.netloc).geturl()
            try:
                page = http(alt)
                home = alt
            except Exception:
                continue
        base = urllib.parse.urlparse(home)
        seen, items = set(), []
        for href, inner in re.findall(r'<a\b[^>]*?href=["\']([^"\'#]+)["\'][^>]*>([\s\S]*?)</a>', page, re.I):
            text = html.unescape(re.sub(r'<[^>]+>', ' ', inner))
            text = re.sub(r'\s+', ' ', text).strip()
            if len(text) < 20 or len(re.findall(r'[\u0B80-\u0BFF]', text)) < 10:
                continue
            url = urllib.parse.urljoin(home, html.unescape(href))
            u = urllib.parse.urlparse(url)
            if u.scheme not in ('http', 'https') or _root(u.hostname) != _root(base.hostname):
                continue
            if len(u.path.strip('/')) < 12 or SKIP_PATH.search(u.path) or url in seen:
                continue
            seen.add(url)
            items.append((text[:220], url))
            if len(items) >= 30:
                break
        if len(items) < 3:
            last = 'home page had no headlines'
            continue
        now = time.time()
        out = ['<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>%s</title>' % html.escape(src['id'])]
        for n, (t, url) in enumerate(items):
            ts = prev.get(url) or (now - n * 60)  # new headlines: newest-first order of the page
            out.append('<item><title>%s</title><link>%s</link><pubDate>%s</pubDate></item>' % (html.escape(t), html.escape(url), formatdate(ts)))
        out.append('</channel></rss>')
        return {'x': ''.join(out), 'gn': False, 'home': True}, 'ok via home page'
    return None, 'failed: ' + last

def from_youtube(src):
    """For TV channels whose website shows no headlines: the channel's own YouTube video list (a public feed)."""
    handle = src.get('yt')
    if not handle:
        return None, ''
    try:
        page = http('https://www.youtube.com/' + handle + '/videos', timeout=30)
        m = re.search(r'"(?:channelId|externalId)":"(UC[\w-]{22})"', page) or re.search(r'channel/(UC[\w-]{22})', page)
        if not m:
            return None, 'YouTube channel not found'
        x = http('https://www.youtube.com/feeds/videos.xml?channel_id=' + m.group(1))
        x = re.sub(r'<media:group>[\s\S]*?</media:group>', '', x)  # drop video descriptions
        if '<entry' in x:
            return {'x': x, 'gn': False}, 'ok via YouTube'
        return None, 'YouTube had nothing'
    except Exception as e:
        return None, 'YouTube ' + why(e)

def update_archive(src):
    """Every article a paper has ever published (May 17 Kural), from its WordPress API: titles, links, dates only.
    The first run collects everything since the start; later runs only add new articles."""
    api = src['archive']
    try:
        req = urllib.request.Request(APP + '/api/archive?id=' + src['id'], headers={'user-agent': 'sharp-fetcher'})
        with urllib.request.urlopen(req, timeout=60) as r:
            old = json.loads(r.read().decode('utf-8', 'replace'))
    except Exception:
        old = {}
    base = old.get('base') or re.sub(r'wp-json/.*$', '', api)
    items = {it[0]: it for it in old.get('items') or []}
    full = not items
    added = 0
    for page in range(1, 400 if full else 6):
        url = api + ('&' if '?' in api else '?') + 'per_page=100&page=%d&orderby=date&order=desc&_fields=link,title,date_gmt' % page
        try:
            posts = json.loads(http(url, timeout=60, limit=40_000_000))
        except Exception as e:
            if page == 1:
                return 'archive: ' + why(e)
            break  # past the last page
        if not isinstance(posts, list) or not posts:
            break
        new_here = 0
        for p in posts:
            link = p.get('link') or ''
            if not link.startswith(base):
                continue
            slug = link[len(base):]
            title = html.unescape(re.sub(r'<[^>]+>', '', (p.get('title') or {}).get('rendered', ''))).strip()
            try:
                ts = calendar.timegm(time.strptime(p.get('date_gmt', '')[:19], '%Y-%m-%dT%H:%M:%S'))
            except Exception:
                continue
            if title and slug not in items:
                items[slug] = [slug, title[:300], ts]
                new_here += 1
        added += new_here
        if not full and new_here == 0:
            break  # reached articles we already have
        time.sleep(0.5)
    if added:
        blob = json.dumps({'t': int(time.time() * 1000), 'base': base,
                           'items': sorted(items.values(), key=lambda x: -x[2])}, ensure_ascii=False, separators=(',', ':')).encode()
        http(APP + '/api/ingest-archive?id=' + src['id'], body=blob, timeout=120)
    return 'archive: %d articles (%d new)' % (len(items), added)

def previous_times():
    """Times of headlines read from home pages on earlier runs, so they don't look new every 30 minutes."""
    try:
        req = urllib.request.Request(APP + '/api/relay-all', headers={'user-agent': 'sharp-fetcher'})
        with urllib.request.urlopen(req, timeout=30) as r:
            old = json.loads(r.read().decode('utf-8', 'replace'))
    except Exception:
        return {}
    times = {}
    for f in (old.get('feeds') or {}).values():
        if not f.get('home'):
            continue
        for link, date in re.findall(r'<link>([^<]+)</link><pubDate>([^<]+)</pubDate>', f.get('x', '')):
            try:
                times[html.unescape(link)] = parsedate_to_datetime(date).timestamp()
            except Exception:
                pass
    return times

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
    prev = previous_times() if any(x.get('homes') for x in job['sources']) else {}
    with cf.ThreadPoolExecutor(8) as pool:
        res = list(pool.map(try_direct, job['sources']))
    by_id = {x['id']: x for x in job['sources']}
    for n, (i, f, r) in enumerate(res):
        if f is None:
            f2, r2 = try_google(by_id[i])
            if f2 is None and by_id[i].get('yt'):
                fy, ry = from_youtube(by_id[i])
                f2, r2 = (fy, ry) if fy else (None, r2 + '; ' + ry)
            if f2 is None and by_id[i].get('homes'):
                f3, r3 = scrape_home(by_id[i], prev)
                f2, r2 = (f3, r3) if f3 else (None, r2 + '; ' + r3)
            res[n] = (i, f2, r2 if f2 else r + '; ' + r2)
            time.sleep(1.5)
    qres = []
    for q in job['queries']:
        qres.append(fetch_query(q))
        time.sleep(1.5)
    for src in job['sources']:
        if src.get('archive'):
            print(src['id'], update_archive(src))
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
