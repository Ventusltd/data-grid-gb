"""A polite HTTP client: allow-listed hosts, a minimum interval per host, bounded retries, and a request record.

Patterns follow Ventusltd/lightning collect.py (exponential back-off with jitter capped at 30 s, honour Retry-After on
429 up to 60 s, an explicit timeout on every call). Query strings are never written to the record: Planetary Computer
signatures live there.
"""
import random
import time
import urllib.parse

import requests

ALLOWED_HOSTS = (
    'earth-search.aws.element84.com',
    'sentinel-cogs.s3.us-west-2.amazonaws.com',
    'planetarycomputer.microsoft.com',
    's3-us-west-2.amazonaws.com',
    'wayback.maptiles.arcgis.com',
    'metadata.maptiles.arcgis.com',
    'services.arcgisonline.com',
    'environment.data.gov.uk',
)
USER_AGENT = 'data-grid-gb site-imagery/0.1 (+https://github.com/Ventusltd/data-grid-gb)'
TIMEOUT_S = 30
BACKOFF_S = (2, 4, 8, 16)
MAX_BACKOFF_S = 30
MAX_RETRY_AFTER_S = 60


class HttpError(RuntimeError):
    pass


class Client:
    def __init__(self, interval_s=0.5, retries=3, sleep=time.sleep, session=None, allowed=ALLOWED_HOSTS):
        self.interval_s = float(interval_s)
        self.retries = int(retries)
        self.sleep = sleep
        self.s = session or requests.Session()
        self.s.headers['User-Agent'] = USER_AGENT
        self.allowed = tuple(allowed)
        self.last = {}
        self.requests = []

    def _check(self, url):
        host = urllib.parse.urlsplit(url).hostname or ''
        if host not in self.allowed:
            raise HttpError('host not allow-listed: %s' % host)
        return host

    def _pace(self, host):
        wait = self.last.get(host, 0) + self.interval_s - time.monotonic()
        if wait > 0:
            self.sleep(wait)
        self.last[host] = time.monotonic()

    def request(self, method, url, params=None, json_body=None):
        host = self._check(url)
        path = urllib.parse.urlsplit(url).path
        attempt = 0
        while True:
            attempt += 1
            self._pace(host)
            t0 = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            try:
                r = self.s.request(method, url, params=params, json=json_body, timeout=TIMEOUT_S)
                status, size = r.status_code, len(r.content or b'')
            except requests.RequestException as e:
                r, status, size = None, 'error: %s' % type(e).__name__, 0
            self.requests.append({'t': t0, 'method': method, 'host': host, 'path': path[:200], 'status': status,
                                  'bytes': size, 'attempt': attempt})
            if r is not None and r.status_code < 400:
                return r
            retryable = r is None or r.status_code == 429 or r.status_code >= 500
            if not retryable or attempt > self.retries:
                raise HttpError('%s %s%s -> %s' % (method, host, path[:120], status))
            ra = None
            if r is not None and r.status_code == 429:
                try:
                    ra = min(float(r.headers.get('Retry-After', '')), MAX_RETRY_AFTER_S)
                except ValueError:
                    ra = None
            base = BACKOFF_S[min(attempt, len(BACKOFF_S)) - 1]
            self.sleep(ra if ra is not None else min(MAX_BACKOFF_S, base * (1 + 0.5 * random.random())))

    def get_json(self, url, params=None):
        return self.request('GET', url, params=params).json()

    def post_json(self, url, body):
        return self.request('POST', url, json_body=body).json()
