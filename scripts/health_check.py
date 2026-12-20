#!/usr/bin/env python3
"""Check that the map data is fresh and that every outside service still answers.

Run by the weekly workflow after the data refresh. Writes a Markdown report and
exits non-zero when something needs attention, so the workflow can open an issue.

    python scripts/health_check.py --report health.md --max-age-days 8
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # for `common`, even under python -I
from common import ROOT, city_ids, load_city  # noqa: E402

USER_AGENT = 'jetlag-aalborg-health-check (+https://github.com/Negi132/jetlag-aalborg)'
FEED_MIN_DAYS_LEFT = 14

# One slow answer from a third-party endpoint is not news. Before these retries
# existed a single timeout failed the whole weekly run: run #27 (2026-12-20) was
# red solely because KortInfo's WFS timed out here, minutes after the very same
# service had answered the zone-snapshot step perfectly.
ATTEMPTS = 3
RETRY_DELAY = 5
TRANSIENT_ERRORS = (socket.timeout, TimeoutError, ConnectionError, http.client.HTTPException)

# Seconds of retrying shared by every probe in one run. Retrying is for one
# flaky service; when many are failing the budget runs out and the checks stop
# retrying, which keeps a total outage from running past the job timeout —
# seventeen probes retrying a 45s timeout three times each would take 40
# minutes. Widespread failure is real news anyway, not flakiness.
RETRY_BUDGET = 240.0
_retry_budget_left = RETRY_BUDGET

# Services the weekly refresh downloads from (checked with HEAD; they are large).
DATA_SOURCES = {
    'Rejseplanen GTFS feed': 'https://www.rejseplanen.info/labs/GTFS.zip',
    'Geofabrik Denmark OpenStreetMap extract': 'https://download.geofabrik.de/europe/denmark-latest.osm.pbf',
}


def live_services():
    """Services the browser calls while playing, as (name, url, soft) triples.

    soft marks one the game can lose without breaking. A city's zone WFS is the
    middle of three layers — the browser prefers the committed zone snapshot and
    falls back to its own built-in outline — so an unreachable WFS belongs in the
    table as a warning, not as a reason to fail the refresh. The relay is not
    soft: if it is down, sharing a map between phones genuinely stops working.
    """
    services = [('ntfy.sh relay (shared maps)', 'https://ntfy.sh/v1/health', False)]
    for city_id in city_ids():
        city = load_city(city_id)
        zones = city.config['zones']
        url = zones['serviceUrl']
        sep = '&' if '?' in url else '?'
        services.append((
            f'{zones["service"]} zone WFS for {city.name} (live zone fallback)',
            f'{url}{sep}service=WFS&request=GetCapabilities',
            True,
        ))
    return services


def fetch(url: str, method: str = 'GET', timeout: int = 45, attempts: int = ATTEMPTS):
    """Fetch a URL, retrying transient failures.

    Timeouts, dropped connections and 5xx are retried while RETRY_BUDGET lasts;
    a 4xx is a real answer that will not change, so it is raised at once.
    """
    global _retry_budget_left
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        try:
            req = urllib.request.Request(url, method=method, headers={'User-Agent': USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as res:
                body = res.read() if method == 'GET' else b''
                return res.status, res.headers.get('Content-Type', ''), body
        except urllib.error.HTTPError as exc:
            failure, transient = exc, exc.code >= 500
        except (urllib.error.URLError, *TRANSIENT_ERRORS) as exc:
            # URLError wraps the socket error, including the plain timeout that
            # made run #27 red; it is also the parent of HTTPError, caught above.
            failure, transient = exc, True
        _retry_budget_left -= time.monotonic() - started
        if not transient or attempt == attempts or _retry_budget_left <= 0:
            raise failure
        time.sleep(RETRY_DELAY * attempt)


def bundle(path: Path, global_name: str):
    text = Path(path).read_text(encoding='utf-8')
    start = text.index('window.' + global_name)
    return json.loads(text[text.index('{', start):text.rstrip().rstrip(';').rindex('}') + 1])


def tile_xy(lat: float, lng: float, z: int):
    n = 2 ** z
    x = int((lng + 180) / 360 * n)
    lat_r = math.radians(lat)
    y = int((1 - math.log(math.tan(lat_r) + 1 / math.cos(lat_r)) / math.pi) / 2 * n)
    return x, y


class Report:
    """Rows of (area, ok, detail, soft).

    A failed row that is soft is a warning: it still shows in the table, so a
    service that stays unreachable is visible, but it does not fail the run.
    """

    def __init__(self):
        self.rows = []

    def add(self, area: str, ok: bool, detail: str, soft: bool = False):
        self.rows.append((area, ok, detail, soft))
        print(f"{'ok  ' if ok else ('warn' if soft else 'FAIL')}  {area}: {detail}")

    def attempt(self, area: str, fn, soft: bool = False):
        try:
            ok, detail = fn()
        except Exception as exc:   # a crash in one check must not hide the others
            ok, detail = False, f'{type(exc).__name__}: {exc}'[:300]
        self.add(area, ok, detail, soft)

    @property
    def problems(self):
        """Failures that need attention — these fail the run."""
        return [r for r in self.rows if not r[1] and not r[3]]

    @property
    def warnings(self):
        """Failures of services the game does not depend on."""
        return [r for r in self.rows if not r[1] and r[3]]

    def markdown(self) -> str:
        lines = ['| Check | Status | Detail |', '|---|---|---|']
        for area, ok, detail, soft in self.rows:
            mark = '✅' if ok else ('⚠️' if soft else '❌')
            lines.append(f"| {area} | {mark} | {detail.replace('|', '/')} |")
        return '\n'.join(lines) + '\n'


def bundle_age(data: dict, now: datetime):
    """(days since the weekly job last rebuilt and validated a bundle, detail text).

    checkedAt moves on every successful rebuild. generatedAt only moves when the
    data changed, so data that is simply stable (the same parks for months) is
    not stale. Bundles from before checkedAt existed fall back to generatedAt.
    """
    parse = lambda v: datetime.fromisoformat(str(v).replace('Z', '+00:00'))
    checked = parse(data.get('checkedAt') or data['generatedAt'])
    changed = parse(data['generatedAt'])
    age = (now - checked).total_seconds() / 86400
    detail = f'checked {checked:%Y-%m-%d} ({age:.1f} days ago)'
    if changed.date() != checked.date():
        detail += f', data unchanged since {changed:%Y-%m-%d}'
    return age, detail


def check_freshness(report: Report, max_age_days: int):
    """Every city's bundles were rebuilt recently, and its timetable is not about to expire."""
    now = datetime.now(timezone.utc)
    for city_id in city_ids():
        city = load_city(city_id)
        for file, global_name in (
            ('transit-data.js', 'HS_GTFS_TRANSIT'),
            ('poi-data.js', 'HS_POI_DATA'),
            ('hydro-data.js', 'HS_HYDRO_DATA'),
            ('zone-data.js', 'HS_ZONE_DATA'),
        ):
            def one(path=city.path(file), global_name=global_name):
                data = bundle(path, global_name)
                if not data.get('ready'):
                    return False, 'bundle is not marked ready'
                age, detail = bundle_age(data, now)
                return age <= max_age_days, f'{detail}, limit {max_age_days}'
            report.attempt(f'Fresh data: {city_id}/{file}', one)

        def feeds(city=city):
            today = date.today()
            bus_end = date.fromisoformat(bundle(city.path('bus-routes.js'), 'HS_GTFS_BUS_ROUTES')['metadata']['feed_end'])
            transit_end = date.fromisoformat(bundle(city.path('transit-data.js'), 'HS_GTFS_TRANSIT')['feedEnd'])
            left = min((bus_end - today).days, (transit_end - today).days)
            return left >= FEED_MIN_DAYS_LEFT, f'timetable valid until {min(bus_end, transit_end)} ({left} days left)'
        report.attempt(f'GTFS timetable still valid: {city_id}', feeds)


def check_page_assets(report: Report):
    html = (ROOT / 'index.html').read_text(encoding='utf-8')
    for url in sorted(set(re.findall(r'(?:src|href)="(https://[^"]+)"', html))):
        if re.fullmatch(r'https://[^/]+/?', url):   # bare preconnect hint, not a file
            continue
        def one(url=url):
            status, ctype, body = fetch(url)
            return status == 200 and len(body) > 200, f'HTTP {status}, {len(body)} bytes'
        report.attempt(f'Page asset: {url.split("/")[2]} {url.rsplit("/", 1)[-1][:40]}', one)


def check_basemaps(report: Report):
    """Every basemap must serve real, varying tiles.

    A provider that starts requiring a key often keeps answering 200 with the
    same placeholder image for every tile, so two neighbouring tiles must differ.
    """
    app = (ROOT / 'app.js').read_text(encoding='utf-8')
    templates = re.findall(r"L\.tileLayer\('([^']+)'", app)
    x, y = tile_xy(*load_city().config['map']['center'], 14)
    for template in templates:
        def one(template=template):
            hashes = []
            for dx in (0, 1):
                url = (template.replace('{s}', 'a').replace('{z}', '14').replace('{x}', str(x + dx))
                       .replace('{y}', str(y)).replace('{r}', ''))
                status, ctype, body = fetch(url)
                if status != 200 or not ctype.startswith('image/'):
                    return False, f'HTTP {status} {ctype} for {url}'
                hashes.append(hashlib.sha1(body).hexdigest())
            if hashes[0] == hashes[1]:
                return False, 'neighbouring tiles are identical — probably a placeholder/"API key required" image'
            return True, 'serves distinct image tiles'
        report.attempt(f'Basemap: {template.split("/")[2]}', one)


def check_services(report: Report):
    for name, url in DATA_SOURCES.items():
        def head(url=url):
            status, ctype, _ = fetch(url, method='HEAD')
            return status == 200, f'HTTP {status}'
        # Build-time sources only: the browser never calls these, and when one
        # will not answer the refresh keeps the last committed bundles and the
        # site stays up, so tonight's outage is not worth failing over. Real
        # staleness is caught by the freshness checks instead, whose checkedAt
        # moves only on a successful rebuild: one missed Sunday is inside the
        # 8-day limit, two in a row are not, and that is the signal worth an
        # issue. Without this a dark hour at Geofabrik failed the whole run
        # (#29) even though the deploy had already succeeded.
        report.attempt(f'Data source: {name}', head, soft=True)
    for name, url, soft in live_services():
        def get(url=url):
            status, ctype, body = fetch(url)
            return live_service_ok(status, body)
        report.attempt(f'Live service: {name}', get, soft=soft)


def live_service_ok(status: int, body: bytes):
    """(ok, detail) for a live service's reply.

    A health endpoint (ntfy.sh's /v1/health) answers with a tiny JSON
    {"healthy": true}, so judge it by that; anything else must send real content.
    """
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if isinstance(data, dict) and 'healthy' in data:
        return status == 200 and data['healthy'] is True, f'HTTP {status}, healthy={data["healthy"]}'
    return status == 200 and len(body) > 100, f'HTTP {status}, {len(body)} bytes'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--report', type=Path, required=True)
    ap.add_argument('--max-age-days', type=int, default=8,
                    help='how old a generated bundle may be (0 skips the freshness check)')
    args = ap.parse_args()

    global _retry_budget_left
    _retry_budget_left = RETRY_BUDGET

    report = Report()
    if args.max_age_days:
        check_freshness(report, args.max_age_days)
    check_page_assets(report)
    check_basemaps(report)
    check_services(report)

    warned = f' {len(report.warnings)} warning(s), listed below, do not affect play.' if report.warnings else ''
    if report.problems:
        summary = f'**{len(report.problems)} problem(s)** found.{warned}\n\n'
    elif report.warnings:
        summary = f'**All checks the game depends on passed.**{warned}\n\n'
    else:
        summary = '**All checks passed.**\n\n'
    args.report.write_text(summary + report.markdown(), encoding='utf-8')
    sys.exit(1 if report.problems else 0)


if __name__ == '__main__':
    main()
