#!/usr/bin/env python3
"""Read WYFF's dedicated forecast, cache one bounded MP4, and atomically publish it.

Runs only on the configured Mini. No YouTube downloads, credentials, TV wake,
cloud writes or arbitrary provider URLs. Format changes preserve prior cache;
the TV independently rejects expired manifests.
"""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import tempfile
import subprocess
import time
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener

WEATHER = 'https://www.wyff4.com/weather'
REMOTE = '/sdcard/Android/data/tv.dumbtv.home/files/weather-video'
MAX_HTML = 4 * 1024 * 1024
MAX_VIDEO = 96 * 1024 * 1024
MAX_AGE = 12 * 3600
NAME = re.compile(r'forecast_[0-9a-f]{64}\.mp4\Z')
UTC = dt.timezone.utc


def safe_url(url, media=False):
    p = urlsplit(url)
    host = 'streaming.hearstdigitalstudios.com' if media else 'www.wyff4.com'
    if (p.scheme != 'https' or p.netloc != host or p.username or p.password or p.fragment or p.query
            or (media and not re.fullmatch(r'/[0-9a-f-]{36}/[A-Za-z0-9_.-]+\.mp4', p.path))
            or (not media and p.path != '/weather' and not re.fullmatch(r'/article/[a-z0-9-]+/[0-9]+', p.path))):
        raise ValueError('forecast_source_invalid')
    return url


class Redirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        safe_url(newurl, urlsplit(request.full_url).hostname == 'streaming.hearstdigitalstudios.com')
        return super().redirect_request(request, fp, code, message, headers, newurl)


def response(url, media=False):
    safe_url(url, media)
    return build_opener(Redirects()).open(Request(url, headers={'User-Agent': 'Mozilla/5.0 (TV forecast cache)'}), timeout=25)


def html(url):
    with response(url) as source:
        safe_url(source.url)
        if 'text/html' not in source.headers.get('Content-Type', ''):
            raise ValueError('forecast_page_invalid')
        data = source.read(MAX_HTML+1)
    if len(data) > MAX_HTML:
        raise ValueError('forecast_page_too_large')
    return data.decode('utf-8')


def objects(value, depth=0):
    if depth > 100:
        raise ValueError('forecast_page_invalid')
    if isinstance(value, dict):
        yield value
        for child in value.values(): yield from objects(child, depth+1)
    elif isinstance(value, list):
        for child in value: yield from objects(child, depth+1)


def page_objects(page):
    """Parse public Next flight JSON only; never evaluate provider JavaScript."""
    if len(page.encode()) > MAX_HTML:
        raise ValueError('forecast_page_too_large')
    chunks = [json.loads(m.group(1)) for m in re.finditer(
        r'self\.__next_f\.push\(\[1,("(?:\\.|[^"\\])*")\]\)', page)]
    if not chunks:
        raise ValueError('forecast_page_format_changed')
    # Flight text records use a hexadecimal UTF-8 byte length. They can
    # contain newlines and the next record follows without a separator.
    stream = ''.join(chunks).encode('utf-8')
    cursor = 0
    text_header = re.compile(rb'[0-9a-f]+:T([0-9a-f]{1,8}),')
    while cursor < len(stream):
        header = text_header.match(stream, cursor)
        if header:
            cursor = header.end() + int(header[1], 16)
            if cursor > len(stream):
                raise ValueError('forecast_text_truncated')
            continue
        end = stream.find(b'\n', cursor)
        if end < 0: end = len(stream)
        line = stream[cursor:end]
        cursor = end + 1
        if not re.match(rb'[0-9a-f]+:', line): continue
        data = line.split(b':', 1)[1]
        if data.startswith(b'T'): raise ValueError('forecast_text_invalid')
        if not data.startswith((b'{', b'[')): continue
        try: value = json.loads(data)
        except ValueError: continue
        yield from objects(value)


def mapping(value):
    return value if isinstance(value, dict) else {}


def is_weather(content):
    return (isinstance(content, dict) and mapping(content.get('site')).get('site_prefix') == 'wyff'
            and mapping(content.get('subsection')).get('slug') == 'videocast')


def lead(page):
    leads = {}
    for row in page_objects(page):
        if row.get('type') == 'weather_lead':
            content = mapping(row.get('data')).get('content')
            if is_weather(content) and isinstance(content.get('id'), str): leads[content['id']] = content
    if len(leads) != 1:
        raise ValueError('forecast_lead_ambiguous')
    item = next(iter(leads.values()))
    path = mapping(item.get('metadata')).get('social_share_url', '')
    url = safe_url(urljoin(WEATHER, path))
    if not urlsplit(url).path.startswith('/article/'):
        raise ValueError('forecast_article_invalid')
    return item['id'], url


def timestamp(value):
    if not isinstance(value, str): raise ValueError('forecast_date_invalid')
    date = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if date.tzinfo is None: raise ValueError('forecast_date_invalid')
    return int(date.timestamp())


def select_video(page, identifier, article_url, now):
    contents = {row['id']: row for row in page_objects(page)
                if row.get('id') == identifier and is_weather(row) and isinstance(row.get('media'), list)}
    if len(contents) != 1: raise ValueError('forecast_article_mismatch')
    article = contents[identifier]
    candidates = [v for v in article['media'] if v.get('media_type') == 'video' and v.get('role') == 3
                  and str(mapping(v.get('source')).get('title', '')).startswith('WYFF')]
    if len(candidates) != 1: raise ValueError('forecast_video_ambiguous')
    video = candidates[0]
    published = timestamp(video.get('created_at'))
    if published > now+300: raise ValueError('forecast_future')
    if now-published >= MAX_AGE: raise ValueError('forecast_stale')
    duration = video.get('duration')
    if not isinstance(duration, (int, float)) or not 10 <= duration <= 600: raise ValueError('forecast_duration_invalid')
    renditions = [v for v in video.get('transcodings', [])
                  if v.get('codec') == 'H_264' and v.get('status') == 'Complete'
                  and isinstance(v.get('height'), int) and 270 <= v['height'] <= 720
                  and isinstance(v.get('width'), int) and 1 <= v['width'] <= 1280]
    if not renditions: raise ValueError('forecast_format_unavailable')
    media = max(renditions, key=lambda v:v['height'])
    url = safe_url(media.get('full_url', ''), True)
    identifier = video.get('videoId')
    if not isinstance(identifier, str) or not re.fullmatch('[0-9a-f-]{36}', identifier): raise ValueError('forecast_video_invalid')
    title = ' '.join(str(video.get('title', '')).split())[:200]
    if not title or any(ord(c)<32 for c in title): raise ValueError('forecast_title_invalid')
    return dict(videoId=identifier, mediaURL=url, sourceURL=article_url, title=title,
                publishedAt=published*1000, expiresAt=(published+MAX_AGE)*1000, durationSeconds=int(duration))


def atomic_json(path, data):
    temp = path.with_name(path.name+'.next')
    temp.write_text(json.dumps(data, ensure_ascii=False)); temp.chmod(0o600); temp.replace(path)


def download(url, folder):
    temp = folder/'download.part'; deadline = time.monotonic()+180
    try:
        digest = hashlib.sha256(); size = 0; prefix = b''
        with response(url, True) as source, temp.open('wb') as target:
            safe_url(source.url, True)
            if source.headers.get('Content-Type', '').split(';')[0] != 'video/mp4': raise ValueError('forecast_media_invalid')
            expected = int(source.headers.get('Content-Length', '0'))
            if expected <= 0 or expected > MAX_VIDEO: raise ValueError('forecast_media_too_large')
            while True:
                if time.monotonic() > deadline: raise ValueError('forecast_download_timeout')
                chunk = source.read(1048576)
                if not chunk: break
                if not prefix: prefix = chunk[:32]
                size += len(chunk)
                if size > min(expected, MAX_VIDEO): raise ValueError('forecast_media_too_large')
                digest.update(chunk); target.write(chunk)
            if size != expected or prefix[4:8] != b'ftyp': raise ValueError('forecast_media_incomplete')
            target.flush(); os.fsync(target.fileno())
        name = 'forecast_'+digest.hexdigest()+'.mp4'; temp.replace(folder/name)
        return name, size
    finally: temp.unlink(missing_ok=True)


def valid_cache(target, name):
    if not 0 < target.stat().st_size <= MAX_VIDEO:
        return False
    digest = hashlib.sha256()
    with target.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return name == 'forecast_' + digest.hexdigest() + '.mp4'


def prepare(folder, now, health=None):
    if health is None:
        health = {}
    health.update(stage='discovery')
    identifier, article = lead(html(WEATHER))
    health.update(stage='selection')
    value = select_video(html(article), identifier, article, now)
    health.update(stage='cache', publishedAt=value['publishedAt'], expiresAt=value['expiresAt'])
    previous = json.loads((folder/'source.json').read_text()) if (folder/'source.json').exists() else {}
    name = previous.get('file', '')
    if (previous.get('videoId'), previous.get('mediaURL')) == (value['videoId'], value['mediaURL']) and NAME.fullmatch(name):
        target = folder/name
        if (target.is_file() and not target.is_symlink() and target.stat().st_size == previous.get('bytes')
                and valid_cache(target, name)):
            size = target.stat().st_size
            health.update(acquisition='reused')
        else:
            health.update(stage='download', acquisition='replace_invalid')
            name, size = download(value['mediaURL'], folder)
    else:
        health.update(stage='download', acquisition='new')
        name, size = download(value['mediaURL'], folder)
    health.update(stage='commit')
    manifest = dict(version=1, source='WYFF', file=name, bytes=size, title=value['title'],
                    publishedAt=value['publishedAt'], expiresAt=value['expiresAt'],
                    durationSeconds=value['durationSeconds'], fetchedAt=now*1000)
    atomic_json(folder/'source.json', dict(value, file=name, bytes=size))
    atomic_json(folder/'forecast.json', manifest)
    return manifest


def publish(adb, folder, value):
    name = value['file']
    if not NAME.fullmatch(name): raise ValueError('forecast_filename_invalid')
    adb.call('shell', 'mkdir -p '+REMOTE)
    # A previous interrupted transfer must not accumulate orphaned large partials.
    for partial in adb.call('shell', 'ls '+REMOTE).splitlines():
        if partial.endswith('.next') and NAME.fullmatch(partial[:-5]):
            adb.call('shell', 'rm -f '+REMOTE+'/'+partial)
    old = adb.call('shell', 'cat '+REMOTE+'/forecast.json 2>/dev/null || true')
    try: prior = json.loads(old).get('file', '')
    except ValueError: prior = ''
    digest = name[len('forecast_'):-4]
    existing = adb.call('shell', 'sha256sum '+REMOTE+'/'+name+' 2>/dev/null || true').split()
    if not existing or existing[0] != digest:
        adb.call('push', str(folder/name), REMOTE+'/'+name+'.next', timeout=90)
        actual = adb.call('shell', 'sha256sum '+REMOTE+'/'+name+'.next').split()
        if not actual or actual[0] != digest: raise RuntimeError('forecast_transfer_incomplete')
        adb.call('shell', 'mv '+REMOTE+'/'+name+'.next '+REMOTE+'/'+name)
    adb.call('push', str(folder/'forecast.json'), REMOTE+'/forecast.json.next')
    adb.call('shell', 'mv '+REMOTE+'/forecast.json.next '+REMOTE+'/forecast.json')
    committed = adb.call('shell', 'sha256sum '+REMOTE+'/forecast.json').split()
    if not committed or committed[0] != hashlib.sha256((folder/'forecast.json').read_bytes()).hexdigest():
        raise RuntimeError('forecast_manifest_mismatch')
    listing = adb.call('shell', 'ls '+REMOTE).splitlines()
    for obsolete in listing:
        if NAME.fullmatch(obsolete) and obsolete not in (name, prior): adb.call('shell', 'rm -f '+REMOTE+'/'+obsolete)


def private_receipt(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 4096):
            raise ValueError('forecast_receipt_invalid')
        raw = stream.read(4097)
        if len(raw) > 4096:
            raise ValueError('forecast_receipt_invalid')
        row = json.loads(raw)
        if not isinstance(row, dict):
            raise ValueError('forecast_receipt_invalid')
        return row


def retry_diagnosis(row):
    # Re-read the station after a failed selection. Never choose an ambiguous clip.
    return {
        ('selection', 'forecast_stale'): 'selected_source_expired',
        ('selection', 'forecast_video_ambiguous'): 'video_selection_ambiguous',
        ('discovery', 'timeout'): 'discovery_failed',
        ('download', 'timeout'): 'download_failed',
        ('download', 'forecast_download_timeout'): 'download_failed',
    }.get((str(row.get('stage')), str(row.get('reason'))))


def freshness_candidate(row):
    # Local ceiling only. SRE decides the lead time and whether to recommend.
    a, published, expiry = (row.get(k) for k in ('attemptedAt', 'publishedAt', 'expiresAt'))
    return ((row.get('status'), row.get('stage')) in
            (('tv_offline', 'connection'), ('published', 'delivery'))
            and 'retryOf' not in row and all(type(x) is int and x > 0 for x in (a, published, expiry))
            and expiry == published + MAX_AGE * 1000 and a < expiry <= a + 2 * 3600000
            and bool(re.fullmatch('[0-9a-f]{64}', str(row.get('digest', '')))))


def claim_retry(folder, attempt, now, freshness=None):
    # Called under refresh.lock. Persist the high-water mark BEFORE acquisition.
    # A crash or a missing completion receipt never permits replay.
    prior = private_receipt(folder/'health.json')
    finished = prior.get('finishedAt')
    if freshness is None:
        eligible = prior.get('status') == 'failed' and retry_diagnosis(prior)
    else:
        expected, deadline = freshness
        eligible = now < deadline and prior == expected and freshness_candidate(prior)
    if (prior.get('contract') != 'forecast.health/v1' or not eligible
            or prior.get('retryOf') is not None or type(attempt) is not int or attempt <= 0
            or type(prior.get('attemptedAt')) is not int or prior['attemptedAt'] != attempt
            or type(finished) is not int or finished < attempt or now - finished < 600_000
            or now - attempt >= 3_600_000):
        return False
    return persist_claim(folder, attempt, now)


def persist_claim(folder, attempt, now):
    path = folder/'retry.json'
    try:
        previous = private_receipt(path)
    except FileNotFoundError:
        previous = None
    if previous is not None:
        if (previous.get('contract') != 'forecast.retry/v1'
                or type(previous.get('attempt')) is not int or previous['attempt'] <= 0
                or previous['attempt'] >= attempt or type(previous.get('claimedAt')) is not int
                or previous['claimedAt'] < previous['attempt'] or attempt <= previous['claimedAt']):
            return False
    with tempfile.NamedTemporaryFile(dir=folder, mode='w', delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(dict(contract='forecast.retry/v1', attempt=attempt, claimedAt=now), stream)
            stream.flush()
            os.fsync(stream.fileno())
            temp.replace(path)
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temp.unlink(missing_ok=True)
    return True


def device_candidate(config, prior):
    policy = config['weather_video']
    return (policy.get('enabled') is True and policy.get('allow_device_recheck') is True
            and bool(config.get('device_service')) and prior.get('status') == 'tv_offline'
            and prior.get('stage') == 'connection' and 'retryOf' not in prior)


def watch_time(text):
    # Go RFC3339Nano drops trailing zeros. System Python 3.9 accepts only
    # three or six fractional digits. Keep the timezone and truncate below us.
    match = re.fullmatch(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)', text)
    if not match:
        raise ValueError('invalid_watch_time')
    base, digits, zone = match.groups()
    return dt.datetime.fromisoformat(base+'.'+(digits or '').ljust(6, '0')[:6]+zone.replace('Z', '+00:00'))


def device_check(config_path, config, folder, prior, output, trace):
    # Never turn a recommendation into a new download, wake or retry chain.
    declined = dict(status='retry_declined')
    if output.get('errors'):
        return declined
    rows = output['data']['sreData']['watch']['records']
    if len(rows) != 1 or rows[0]['revision'] <= 0:
        return declined
    watch = json.loads(rows[0]['data']['recordJSON'])
    trace['stage'] = 'watch_time'
    checked = watch_time(watch['checked'])
    if checked.tzinfo is None:
        return declined
    stamp = int(checked.timestamp()*1000)
    trace['stage'] = 'recommendation'
    b = watch['broadcast']
    r = b['recovery']
    d = r['device']
    a = prior['attemptedAt']
    if not (watch['contract'] == 'sre.observer-watch/v1' and watch['status'] == 'fresh'
            and watch['gaps'] == 0 and b['status'] == 'tv_offline'
            and r['next'] == 'reconcile_device' and d['id'] == 'wyff-device-'+str(a)
            and prior['contract'] == 'forecast.health/v1' and type(a) is int and a > 0
            and r['lastAttempt'] == d['attempt'] == a and d['revision'] == b['revision'] > 0
            and a <= prior['finishedAt'] < b['checkedAt'] == d['checkedAt'] <= stamp
            and a < d['recommendedAt'] <= stamp and d['until'] == r['validUntil']
            and d['digest'] == prior['digest'] and d['publishedAt'] == b['publishedAt'] == prior['publishedAt']
            and b['expiresAt'] == prior['expiresAt'] == prior['publishedAt'] + 43200000):
        return declined
    trace['stage'] = 'lock'
    with (folder/'refresh.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        trace['stage'] = 'cache'
        value = private_receipt(folder/'forecast.json')
        name = value['file']
        if (not NAME.fullmatch(name) or name[9:-4] != prior['digest']
                or value['source'] != 'WYFF' or value['version'] != 1
                or value['publishedAt'] != prior['publishedAt'] or value['expiresAt'] != prior['expiresAt']
                or (folder/name).is_symlink() or value['bytes'] != (folder/name).stat().st_size
                or not valid_cache(folder/name, name)):
            return declined
        now = int(time.time()*1000)
        trace["stage"] = "freshness"
        deadline = min(stamp+180000, d['until'], a+3600000, value['expiresAt'])
        if (not stamp <= now < deadline or now-prior['finishedAt'] < 600000
                or json.loads(config_path.read_text()) != config
                or private_receipt(folder/'health.json') != prior):
            return declined
        trace['stage'] = 'claim'
        if not persist_claim(folder, a, now):
            return declined
        trace['stage'] = 'device'
        health = dict(prior, attemptedAt=now, retryOf=a, status='running')
        del health['finishedAt']
        record_health(folder, health)
        try:
            from sync import ADB
            adb = ADB(config['adb'], config.get('device', ''), config.get('adb_port', 5038), config['device_service'])
            result = reconcile_cache(adb, folder, value, health, deadline)
            health.update(status=result['status'])
            return result
        except Exception as error:
            health.update(status='failed', reason=failure_code(error))
            raise
        finally:
            record_health(folder, dict(health, finishedAt=int(time.time()*1000)))


def reconcile_cache(adb, folder, value, health, deadline):
    health['status'] = 'tv_offline'
    if not adb.connect():
        return dict(status='tv_offline')
    states = re.findall(r'(?m)^\s*mWakefulness=(\w+)\s*$', adb.call('shell', 'dumpsys power'))
    if states != ['Awake']:
        health['deviceState'] = 'standby' if states in (['Asleep'], ['Dozing'], ['Dreaming']) else 'unknown'
        return dict(status='tv_offline')
    health.update(stage='delivery')
    path = REMOTE+'/forecast.json'
    old = adb.call('shell', 'if [ -f '+path+' ]; then cat '+path+'; else echo missing; fi')
    if old != 'missing':
        remote = json.loads(old)
        if (type(remote['publishedAt']) is not int or remote['publishedAt'] > value['publishedAt']
                or (remote['publishedAt'] == value['publishedAt'] and remote['file'] != value['file'])):
            raise RuntimeError('forecast_manifest_mismatch')
    def matches():
        manifest = adb.call('shell', 'sha256sum '+path+' 2>/dev/null || true').split()
        media = adb.call('shell', 'sha256sum '+REMOTE+'/'+value['file']+' 2>/dev/null || true').split()
        return (manifest and manifest[0] == hashlib.sha256((folder/'forecast.json').read_bytes()).hexdigest()
                and media and media[0] == health['digest'])
    if old != 'missing' and matches():
        return dict(status='published')
    if int(time.time()*1000) >= deadline:
        raise TimeoutError()
    publish(adb, folder, value)
    if not matches():
        raise RuntimeError('forecast_transfer_incomplete')
    return dict(status='published')


def start_followup(config, config_path, health):
    policy = config['weather_video']
    delay = policy.get('sre_followup_seconds')
    source = policy.get('allow_source_retry') is True and (retry_diagnosis(health) or freshness_candidate(health))
    if (type(delay) is not int or not 600 <= delay <= 3300
            or not (source or device_candidate(config, health))):
        return
    # One failure-bound continuation. Never block the photo sync or retry a retry.
    subprocess.Popen(['/usr/bin/python3', '-B', str(Path(__file__).resolve()),
                      '--config', str(Path(config_path).resolve()),
                      '--follow-attempt-ms', str(health['attemptedAt'])],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def recommended(result, attempt, now, diagnosis):
    if result.get('errors'):
        return False
    rows = result['data']['sreData']['watch']['records']
    if len(rows) != 1 or rows[0]['revision'] <= 0:
        return False
    watch = json.loads(rows[0]['data']['recordJSON'])
    checked = watch_time(watch['checked'])
    if checked.tzinfo is None:
        return False
    checked_ms = int(checked.timestamp()*1000)
    evidence = watch['broadcast']
    decision = evidence['recovery']
    return (watch['contract'] == 'sre.observer-watch/v1'
            and watch['status'] == 'fresh' and 0 <= now-checked_ms <= 180_000
            and evidence['revision'] > 0 and attempt < evidence['checkedAt'] <= checked_ms
            and diagnosis is not None and evidence['status'] == diagnosis
            and decision['next'] == 'suggest_source_refresh'
            and decision['recommendationID'] == 'wyff-refresh-'+str(attempt)
            and decision['recommendedAttempt'] == decision['lastAttempt'] == attempt
            and type(decision['validUntil']) is int and now < decision['validUntil'])


def follow_attempt(config_path, attempt):
    trace = dict(contract='forecast.followup/v1', attempt=attempt, stage='query')
    try:
        return evaluate_followup(config_path, attempt, trace)
    finally:
        folder = trace.pop('folder', None)
        if folder is not None:
            # Diagnostics only. Never authorization or proof of a successful action.
            temp = None
            try:
                trace['checkedAt'] = int(time.time()*1000)
                with tempfile.NamedTemporaryFile(dir=folder, mode='w', delete=False) as stream:
                    temp = Path(stream.name)
                    json.dump(trace, stream)
                temp.replace(folder/'followup.json')
            except OSError:
                if temp is not None:
                    try:
                        temp.unlink(missing_ok=True)
                    except OSError:
                        pass


def evaluate_followup(config_path, attempt, trace):
    declined = dict(status='retry_declined')
    try:
        config = json.loads(config_path.read_text())
        policy = config['weather_video']
        delay = policy.get('sre_followup_seconds')
        if (type(delay) is not int
                or not 600 <= delay <= 3300 or config['owner_host'] != socket.gethostname()):
            return declined
        folder = Path(config['state_dir']).expanduser()/'weather-video'
        prior = private_receipt(folder/'health.json')
        device = device_candidate(config, prior)
        source = (policy.get('allow_source_retry') is True and prior.get('status') == 'failed'
                  and retry_diagnosis(prior))
        fresh = (policy.get('enabled') is True and policy.get('allow_source_retry') is True
                 and freshness_candidate(prior))
        if prior.get('attemptedAt') != attempt or 'retryOf' in prior or not (device or source or fresh):
            return declined
        remaining = prior['finishedAt']/1000 + delay - time.time()
        if remaining > delay or remaining < -180:
            return declined
        time.sleep(max(0, remaining))
        trace['folder'] = folder
        # Only a fixed read. No commands, paths or arguments from watch data.
        query = '{sreData{watch(first:2){records{revision data{recordJSON}}}}}'
        output = subprocess.run([str(Path.home()/'.local/bin/axon'), 'data', 'query',
                                 '--home', str(Path.home()/'.axon/resources'), '--query', query],
                                capture_output=True, check=True, timeout=30)
        trace['stage'] = 'config'
        if json.loads(config_path.read_text()) != config:
            return declined
        trace['stage'] = 'watch'
        if fresh:
            result = json.loads(output.stdout)
            watch = json.loads(result['data']['sreData']['watch']['records'][0]['data']['recordJSON'])
            b = watch['broadcast']
            d = b.get('recovery') or {}
            now = int(time.time()*1000)
            if b['status'] in ('expiry_risk', 'edition_expired'):
                if (watch.get('gaps') != 0 or b['publishedAt'] != prior['publishedAt']
                        or b['expiresAt'] != prior['expiresAt'] or d.get('recommendedFor') != b['status']
                        or not recommended(result, attempt, now, b['status'])):
                    return declined
                stamp = int(watch_time(watch['checked']).timestamp()*1000)
                freshness = (prior, min(stamp+180000, d['validUntil']))
                trace['stage'] = 'freshness'
            elif not device:
                return declined
            else:
                fresh = False
        if device and not fresh:
            return device_check(config_path, config, folder, prior, json.loads(output.stdout), trace)
        if not fresh and not recommended(json.loads(output.stdout), attempt, int(time.time()*1000), retry_diagnosis(prior)):
            return declined
    except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError,
            OverflowError, subprocess.SubprocessError):
        return declined
    if fresh:
        return refresh(config, retry_attempt=attempt, freshness=freshness)
    trace['stage'] = 'source'
    return refresh(config, retry_attempt=attempt)


def refresh(config, prepare_only=False, retry_attempt=None, follow_config=None, freshness=None):
    if not config.get('weather_video', {}).get('enabled'): return dict(status='disabled')
    if socket.gethostname() != config['owner_host']: raise RuntimeError('forecast_wrong_host')
    folder = Path(config['state_dir']).expanduser()/'weather-video'; folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder/'refresh.lock').open('a') as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: return dict(status='already_running')
        health = dict(contract='forecast.health/v1', attemptedAt=int(time.time()*1000),
                      stage='acquisition', status='running')
        if retry_attempt is not None:
            if (prepare_only or config['weather_video'].get('allow_source_retry') is not True
                    or not claim_retry(folder, retry_attempt, health['attemptedAt'], freshness)):
                return dict(status='retry_declined')
            health['retryOf'] = retry_attempt
        record_health(folder, health)
        try:
            result = refresh_locked(config, prepare_only, folder, health)
        except Exception as error:
            health.update(status='failed', reason=failure_code(error))
            raise
        else:
            health.update(status=result['status'])
            return result
        finally:
            record_health(folder, dict(health, finishedAt=int(time.time()*1000)))
            if (follow_config and not prepare_only and retry_attempt is None
                    and health['status'] in ('failed', 'tv_offline', 'published')):
                try:
                    start_followup(config, follow_config, health)
                except (OSError, ValueError, RuntimeError):
                    pass


def record_health(folder, health):
    # Monitoring failures cannot block a valid acquisition or mask its exception.
    try:
        atomic_json(folder/'health.json', health)
    except OSError:
        pass


def failure_code(error):
    # External errors may carry URLs, device identifiers or private paths.
    if isinstance(error, ValueError) and str(error) in {'forecast_text_truncated', 'forecast_text_invalid'}:
        return 'forecast_page_format_changed'
    if isinstance(error, (ValueError, RuntimeError)) and str(error) in {
        'forecast_stale', 'forecast_future', 'forecast_page_format_changed',
        'forecast_lead_ambiguous', 'forecast_article_mismatch', 'forecast_video_ambiguous',
        'forecast_format_unavailable', 'forecast_media_incomplete', 'forecast_media_invalid',
        'forecast_download_timeout', 'forecast_transfer_incomplete', 'forecast_manifest_mismatch',
        'forecast_source_invalid', 'forecast_media_too_large', 'forecast_date_invalid'
    }:
        return str(error)
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        return 'timeout'
    if isinstance(error, OSError):
        return 'io_error'
    return 'unknown'


def refresh_locked(config, prepare_only, folder, health):
    value = prepare(folder, int(time.time()), health)
    result = dict(status='prepared', publishedAt=value['publishedAt'], expiresAt=value['expiresAt'], bytes=value['bytes'])
    health.update(stage='cache', publishedAt=value['publishedAt'], expiresAt=value['expiresAt'],
                  digest=value['file'][9:-4])
    if not prepare_only:
        health.update(stage='connection')
        from sync import ADB
        adb = ADB(config['adb'], config.get('device', ''), config.get('adb_port', 5038), config.get('device_service'))
        if adb.connect():
            health.update(stage='delivery')
            publish(adb, folder, value)
            result['status'] = 'published'
        else: result['status'] = 'tv_offline'
    # Keep current and one predecessor locally; the native player pins its open file.
    previous = json.loads((folder/'status.json').read_text()) if (folder/'status.json').exists() else {}
    for p in folder.iterdir():
        if NAME.fullmatch(p.name) and p.name not in (value['file'], previous.get('file')): p.unlink()
    result['file'] = value['file']; atomic_json(folder/'status.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__); parser.add_argument('--config', required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--follow-attempt-ms', type=int)
    mode.add_argument('--retry-attempt-ms', type=int, help='Retry only this exact failed source attempt when enabled')
    mode.add_argument('--prepare-only', action='store_true'); args = parser.parse_args(); os.umask(0o077)
    try:
        if args.follow_attempt_ms is not None:
            print(json.dumps(follow_attempt(Path(args.config), args.follow_attempt_ms)))
            return 0
        print(json.dumps(refresh(json.loads(Path(args.config).read_text()), args.prepare_only, args.retry_attempt_ms)))
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        print(json.dumps(dict(status='failed_previous_cache_retained', reason=type(error).__name__)))
        return 1
    return 0


if __name__ == '__main__': raise SystemExit(main())
