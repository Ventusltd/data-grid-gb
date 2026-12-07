"""Build one site: the box, then each view in turn. One view's failure is recorded as its state, never hidden and
never drawn as an empty picture."""
import datetime as dt
import json
import os
import urllib.parse

import numpy as np
from rasterio.enums import Resampling

from . import LABEL, SCHEMA, VERSION, flood, geo, manifest, raster, s1, s2, stac, wayback

GRIDATLAS = 'https://gridatlas.globalgrid2050.com/atlas/'
HOPELESS_SCENE_CLOUD = 85      # scene cloud % at or above which a scene is not read at all


class Options:
    def __init__(self, size_m=5000, lookback_days=120, max_box_cloud=0.10, max_box_nodata=0.02, max_checks=20,
                 baseline_days=365, extra_scenes=2, s1_days=30, flood_km=5, zooms=(11, 12, 13, 14)):
        self.size_m, self.lookback_days, self.max_box_cloud = size_m, lookback_days, max_box_cloud
        self.max_box_nodata, self.max_checks, self.baseline_days = max_box_nodata, max_checks, baseline_days
        self.extra_scenes, self.s1_days, self.flood_km, self.zooms = extra_scenes, s1_days, flood_km, tuple(zooms)


def deep_link(site, zoom=13):
    """GridAtlas deep link in Pipeline News' parameter order (ventus-grid-engine docs/deeplink-contract.md)."""
    p = site['anchors'][0]
    lon, lat = p.get('lon'), p.get('lat')
    if lon is None or lat is None:
        lon, lat = geo.to_wgs84(p['easting'], p['northing'])
    q = [('repd_ref', site['repd_ref']), ('project', site.get('name') or ''), ('technology', site.get('technology') or ''),
         ('capacity_mw', site.get('capacity_mw') if site.get('capacity_mw') is not None else ''),
         ('latitude', '%.6f' % lat), ('longitude', '%.6f' % lon), ('zoom', zoom)]
    return GRIDATLAS + '?' + urllib.parse.urlencode([(k, v) for k, v in q if v != ''])


def _iso(d):
    return d.strftime('%Y-%m-%dT%H:%M:%SZ')


def _day(s):
    return dt.date.fromisoformat(s[:10])


class Site:
    def __init__(self, site, out_root, client, opts, now=None):
        self.site, self.client, self.o = site, client, opts
        self.now = now or dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        self.dir = os.path.join(out_root, site['id'])
        os.makedirs(self.dir, exist_ok=True)
        self.box = geo.site_box(site, opts.size_m)
        self.views, self.errors, self.pc_tokens = [], [], {}
        self.man = {
            'schema': SCHEMA, 'version': VERSION, 'generated_utc': _iso(self.now), 'not_live': True, 'label': LABEL,
            'site': {k: site.get(k) for k in ('id', 'repd_ref', 'related_repd_refs', 'name', 'technology', 'capacity_mw',
                                              'status', 'planning_ref', 'source')},
            'gridatlas_deep_link': deep_link(site), 'box': self.box, 'basemap': {}, 'wayback': {}, 'sentinel2': {},
            'sentinel1': {}, 'flood': {}, 'views': self.views, 'errors': self.errors,
            'honesty': [
                'Free and frequent: Copernicus Sentinel-2, 10 m pixels, a pass about every 5 days when cloud allows; rows, compounds and tracks show as patterns, not panels.',
                'Esri Wayback release dates are publish dates; capture dates come from each release\'s metadata.',
                'Radar sees through cloud; dark radar can be water, smooth surfaces or shadow, so the water layer is an estimate.',
                'Flood zones are planning context, not an event. Warnings and levels here are a snapshot with its time, not live.',
                'A fresh very-high-resolution scan (tasking Maxar, Planet or Airbus) is paid and needs the owner\'s own account; nothing here was bought or tasked.',
            ],
        }

    # -- helpers -----------------------------------------------------------------------------------------------
    def _err(self, step, e):
        self.errors.append({'step': step, 'error': ('%s: %s' % (type(e).__name__, e))[:300]})

    def href(self, item, kind):
        h = stac.asset_href(item, kind)
        if not h:
            raise KeyError('item %s has no %s asset' % (item['id'], kind))
        if item.get('_endpoint') == stac.PLANETARY:
            h = stac.pc_signed(self.client, h, item.get('collection'), self.pc_tokens)
        return h

    def rel(self, *parts):
        return '/'.join(parts)

    # -- the basemap Drone View draws today, and its Wayback history --------------------------------------------
    def basemap(self):
        pts = geo.sample_points(self.box)
        recs = []
        try:
            for lon, lat in pts:
                for r in wayback.identify_current(self.client, lon, lat, self.box['bounds_wgs84']):
                    r['point'] = [round(lon, 6), round(lat, 6)]
                    recs.append(r)
        except Exception as e:
            self._err('basemap identify', e)
        dates = sorted({r['capture_date'] for r in recs if r.get('capture_date')})
        self.man['basemap'] = {'name': 'Esri World Imagery (Drone View\'s satellite ground)', 'records': recs,
                               'capture_dates': dates, 'newest_capture': dates[-1] if dates else None,
                               'oldest_capture': dates[0] if dates else None,
                               'rule': 'newer than the basemap = a capture date later than the newest Esri capture found at five points in the box'}
        self.views.append(manifest.view(
            'site:%s:basemap' % self.site['id'], 'basemap',
            'Esri World Imagery basemap, captured %s' % (' to '.join(manifest.human_date(d) for d in (dates[0], dates[-1])) if len(dates) > 1 else manifest.human_date(dates[0]) if dates else 'on a date not stated'),
            state='available' if dates else 'not found', how='Drone View\'s existing satellite ground (pilot.js World_Imagery tiles)',
            date=dates[-1] if dates else None, date_kind='capture (newest in box)', source=wayback.WORLD_IMAGERY,
            licence='Esri terms of use', credit='Esri, Maxar, Earthstar Geographics, and the GIS User Community'))

    def wayback_versions(self):
        try:
            rels = wayback.releases(self.client.get_json(wayback.CONFIG_URL))
        except Exception as e:
            self._err('wayback config', e)
            self.man['wayback'] = {'state': 'failed'}
            return
        nums = [r['release'] for r in rels]
        by = {r['release']: r for r in rels}

        def tm(r, z, x, y):
            try:
                return self.client.get_json(wayback.TILEMAP.format(r=r, z=z, x=x, y=y))
            except Exception:
                return None
        hits = {}
        for lon, lat in geo.sample_points(self.box):
            x, y = geo.lonlat_to_tile(lon, lat, wayback.WALK_ZOOM)
            for r in wayback.walk(tm, nums, wayback.WALK_ZOOM, x, y):
                hits.setdefault(r, []).append((lon, lat))
        layers_cache, out = {}, []
        pts = geo.sample_points(self.box)
        for r in sorted(hits, key=lambda k: (by[k]['publish_date'] or '', k), reverse=True):
            mds = []
            for lon, lat in pts:          # a release is a mosaic: read its capture records at all five points
                try:
                    mds.append(wayback.metadata(self.client, by[r]['metadata_url'], lon, lat, layers_cache=layers_cache) if by[r]['metadata_url'] else {})
                except Exception as e:
                    self._err('wayback metadata %d' % r, e)
            dates = sorted({m['capture_date'] for m in mds if m.get('capture_date')})
            first = next((m for m in mds if m.get('capture_date')), mds[0] if mds else {})
            out.append(dict(by[r], points_with_this_version=len(hits[r]), capture_date=dates[-1] if dates else None,
                            capture_dates=dates, points_with_metadata=sum(1 for m in mds if m.get('capture_date')),
                            providers=sorted({m['provider'] for m in mds if m.get('provider')}),
                            **{k: first.get(k) for k in ('provider', 'resolution_m', 'accuracy_m', 'layer')}))
        for row in wayback.distinct_captures(out):
            r, cap = row['release'], row.get('capture_date')
            same = row['same_capture_releases']
            self.views.append(manifest.view(
                'site:%s:wayback:%d' % (self.site['id'], r), 'wayback',
                'Esri Wayback picture %s%s, published %s' % (
                    wayback.capture_phrase(row.get('capture_dates')),
                    (' (%s%s)' % (row['provider'], ', %.1f m' % row['resolution_m'] if row.get('resolution_m') else '')) if row.get('provider') else '',
                    manifest.human_date(row['publish_date'])),
                how=row['tile_url'], date=cap, date_kind='capture (newest of %d in the box); publish %s' % (len(row.get('capture_dates') or []), row['publish_date']),
                source=wayback.CONFIG_URL, licence='Esri terms of use (displayed from Esri, never copied)',
                credit=wayback.ATTRIBUTION,
                notes=['tiles are shown from Esri at view time; none are stored here'] +
                      (['the same capture is in %d older releases (Esri re-rendered it): %s' % (len(same), ', '.join(str(x['release']) for x in same))] if same else []),
                extra={'release': r, 'publish_date': row['publish_date'], 'same_capture_releases': same}))
        self.man['wayback'] = {'releases_in_config': len(rels), 'walk_zoom': wayback.WALK_ZOOM, 'versions_with_local_changes': out,
                               'distinct_captures': len(wayback.distinct_captures(out)),
                               'rule': 'tilemap local changes at five points, newest release first; capture dates read at all five points; one view per distinct set of capture dates'}
        bm = self.man['basemap']
        caps = sorted(r['capture_date'] for r in out if r.get('capture_date'))
        if not bm.get('newest_capture') and caps:
            # identify gave nothing: the newest capture among the Wayback versions stands in. It is the latest date
            # found, so it can only make "newer than the basemap" harder to claim, never easier.
            bm.update({'newest_capture': caps[-1], 'oldest_capture': caps[0], 'capture_dates': caps,
                       'fallback': 'World Imagery identify gave no dates; the newest Wayback capture in the box is used'})
            for v in self.views:
                if v['kind'] == 'basemap':
                    v.update({'state': 'available', 'date': caps[-1], 'date_kind': 'capture (newest Wayback version in box; identify gave none)',
                              'title': 'Esri World Imagery basemap, newest capture in the box %s (from Wayback)' % manifest.human_date(caps[-1])})

    # -- Sentinel-2 ---------------------------------------------------------------------------------------------
    def s2_candidates(self, start, end):
        items = []
        poly = {'type': 'Polygon', 'coordinates': [self.box['polygon_wgs84']]}
        for endpoint, coll in stac.S2_SOURCES:
            if endpoint == stac.PLANETARY and items:
                break               # Planetary Computer is the fallback only
            try:
                items += stac.search(self.client, endpoint, coll, poly, start, end, query={'eo:cloud_cover': {'lt': 95}})
                self.s2_reached = True
            except Exception as e:
                self._err('s2 search %s %s' % (endpoint.split('/')[2], coll), e)
        items = [it for it in stac.dedupe(items) if stac.footprint_cover(it, self.box['polygon_wgs84']) >= 0.98]
        # Scenes almost wholly cloud cannot have a clear 5 km box, so they are not worth a read. This only skips the
        # hopeless; the choice itself is still made by cloud inside the box.
        return [it for it in items if (it['properties'].get('eo:cloud_cover') if it['properties'].get('eo:cloud_cover') is not None else 0) < HOPELESS_SCENE_CLOUD]

    def measure(self, item):
        scl, valid = s2.scl_on_grid(item, self.box, self.href)
        return s2.box_cloud(scl, valid)

    def s2_views(self):
        o, now = self.o, self.now
        end = _iso(now)
        cands = self.s2_candidates(_iso(now - dt.timedelta(days=o.lookback_days)), end)
        newest, checks = s2.select(cands, self.measure, o.max_box_cloud, o.max_box_nodata, o.max_checks)
        if newest is None:
            more = [c for c in self.s2_candidates(_iso(now - dt.timedelta(days=365)), end) if c['id'] not in {x['id'] for x in cands[:o.max_checks]}]
            newest, checks2 = s2.select(more, self.measure, o.max_box_cloud, o.max_box_nodata, o.max_checks)
            checks += checks2
        info = {'rule': 'newest scene whose box (not scene) cloud is at most %.0f %% and no data at most %.0f %% (SCL classes %s cloud, %s no data); scenes at %d %% scene cloud or more are not read'
                        % (o.max_box_cloud * 100, o.max_box_nodata * 100, list(s2.SCL_CLOUD), list(s2.SCL_NODATA), HOPELESS_SCENE_CLOUD),
                'checked_newest': checks}
        self.man['sentinel2'] = info
        if newest is None:
            reached = getattr(self, 's2_reached', False)
            self.views.append(manifest.view('site:%s:s2:newest' % self.site['id'], 'optical',
                                            'Sentinel-2: no clear picture of the box in the last year' if reached else 'Sentinel-2: catalogue not reached',
                                            state='not found' if reached else 'failed',
                                            date=None, source=stac.EARTH_SEARCH, licence='Copernicus Sentinel data terms',
                                            credit=None))
            return
        nd = newest['properties']['datetime']
        # an earlier clear scene, about baseline_days before, for the change picture
        target = _day(nd) - dt.timedelta(days=o.baseline_days)
        win = self.s2_candidates(_iso(dt.datetime.combine(target - dt.timedelta(days=75), dt.time(), dt.timezone.utc)),
                                 _iso(dt.datetime.combine(target + dt.timedelta(days=75), dt.time(23, 59, 59), dt.timezone.utc)))
        win.sort(key=lambda it: abs((_day(it['properties']['datetime']) - target).days))
        base, bchecks = s2.select(win, self.measure, o.max_box_cloud, o.max_box_nodata, o.max_checks)
        info['checked_baseline'] = bchecks
        info['baseline_rule'] = 'clear scene closest to %d days before the newest (window +/- 75 days)' % o.baseline_days
        scenes = [('newest', newest)] + ([('earlier', base)] if base else [])
        # extra dated scenes to flick through (additive views), spaced at least 45 days apart
        if o.extra_scenes:
            taken = [_day(nd)] + ([_day(base['properties']['datetime'])] if base else [])
            pool = [c for c in self.s2_candidates(_iso(now - dt.timedelta(days=365)), end)
                    if (c['properties'].get('eo:cloud_cover') or 100) < 40]
            extra_checks, n_extra = [], 0
            for c in pool:
                if n_extra >= o.extra_scenes or len(extra_checks) >= o.max_checks:
                    break
                d = _day(c['properties']['datetime'])
                if any(abs((d - t).days) < 45 for t in taken):
                    continue
                ch, rows = s2.select([c], self.measure, o.max_box_cloud, o.max_box_nodata, 1)
                extra_checks += rows
                if ch:
                    scenes.append(('extra', ch))
                    taken.append(d)
                    n_extra += 1
            info['checked_extra'] = extra_checks
        nb = self.man['basemap'].get('newest_capture')
        refl = {}
        for role, it in scenes:
            d = it['properties']['datetime'][:10]
            tag = d.replace('-', '')
            try:
                r, vr = s2.reflectance(it, 'red', self.box, self.href)
                g, vg = s2.reflectance(it, 'green', self.box, self.href)
                b, vb = s2.reflectance(it, 'blue', self.box, self.href)
                n, vn = s2.reflectance(it, 'nir', self.box, self.href)
                scl, vs = s2.scl_on_grid(it, self.box, self.href)
                rgba = s2.true_colour(r, g, b, vr & vg & vb)
                png = self.rel('s2', 's2-%s.png' % tag)
                raster.save_rgba(os.path.join(self.dir, png), rgba)
                files = [png]
                if role != 'extra' and o.zooms:
                    tdir = self.rel('tiles', 's2-%s' % tag)
                    for t in raster.make_tiles(rgba, self.box, s2.RES_M, os.path.join(self.dir, tdir), o.zooms):
                        files.append(os.path.relpath(t, self.dir).replace(os.sep, '/'))
                refl[role] = (it, r, n, s2.clear_mask(scl, vs, r.shape) & vr & vn)
                newer = manifest.newer_than(d, nb)
                rel_word = ' newer than the basemap' if newer is True else ' older than the basemap' if newer is False else ''
                self.views.append(manifest.view(
                    'site:%s:s2:%s' % (self.site['id'], d), 'optical',
                    'Sentinel-2 true colour, captured %s (10 m)%s' % (manifest.human_date(d), (',' + rel_word) if rel_word else ''),
                    how=('tiles/s2-%s/{z}/{x}/{y}.png (z%d-%d); ' % (tag, o.zooms[0], o.zooms[-1]) if role != 'extra' and o.zooms else '') + png + ' on the box grid',
                    date=d, date_kind='capture', source={'catalogue': it.get('_endpoint'), 'collection': it.get('collection'), 'item': it['id']},
                    licence='Copernicus Sentinel data terms (free, full and open)', credit=manifest.copernicus_credit(d),
                    files=files, newer_than_basemap=newer,
                    notes=['scene cloud %s %%, box cloud %s %%' % (it['properties'].get('eo:cloud_cover'),
                                                                   next((round(c['box_cloud'] * 100, 1) for c in checks + info.get('checked_baseline', []) + info.get('checked_extra', []) if c.get('id') == it['id'] and 'box_cloud' in c), None)),
                           'role: %s' % role],
                    extra={'bounds_bng': self.box['bounds_bng'], 'bounds_wgs84': self.box['bounds_wgs84']}))
            except Exception as e:
                self._err('s2 %s %s' % (role, it['id']), e)
                self.views.append(manifest.view('site:%s:s2:%s' % (self.site['id'], d), 'optical',
                                                'Sentinel-2 %s: could not be read' % manifest.human_date(d), state='failed',
                                                date=d, source={'item': it['id']}, licence='Copernicus Sentinel data terms',
                                                credit=manifest.copernicus_credit(d)))
        if 'newest' in refl and 'earlier' in refl:
            (itn, rn, nn, cn), (ito, ro, no_, co) = refl['newest'], refl['earlier']
            dn, do = itn['properties']['datetime'][:10], ito['properties']['datetime'][:10]
            rgba, stats = s2.change(s2.ndvi(rn, nn), s2.ndvi(ro, no_), cn & co)
            png = self.rel('s2', 'change-%s-%s.png' % (do.replace('-', ''), dn.replace('-', '')))
            raster.save_rgba(os.path.join(self.dir, png), rgba)
            info['change'] = stats
            self.views.append(manifest.view(
                'site:%s:change:%s:%s' % (self.site['id'], do, dn), 'change',
                'Change in vegetation index, %s to %s (simple NDVI difference, not a classification)' % (manifest.human_date(do), manifest.human_date(dn)),
                how=png + ' on the box grid; orange = index fell, green = index rose', date=dn, date_kind='capture pair; earlier %s' % do,
                source={'newer': itn['id'], 'earlier': ito['id']}, licence='Copernicus Sentinel data terms (free, full and open)',
                credit=manifest.copernicus_credit(do, dn), files=[png], newer_than_basemap=manifest.newer_than(dn, nb),
                notes=['seasons, harvests, tides (in coastal boxes), cloud edges and thin haze the scene classification misses also change the index; a fall is not proof of construction'],
                extra={'bounds_bng': self.box['bounds_bng'], 'stats': stats}))
        elif 'newest' in refl:
            self.views.append(manifest.view('site:%s:change' % self.site['id'], 'change',
                                            'Change picture: no clear earlier scene about a year before', state='not found',
                                            date=None, source=stac.EARTH_SEARCH, licence='Copernicus Sentinel data terms', credit=None))

    # -- Sentinel-1 radar ---------------------------------------------------------------------------------------
    def s1_view(self):
        now = self.now
        poly = {'type': 'Polygon', 'coordinates': [self.box['polygon_wgs84']]}
        try:
            items = stac.search(self.client, stac.PLANETARY, 'sentinel-1-rtc', poly,
                                _iso(now - dt.timedelta(days=self.o.s1_days)), _iso(now), limit=50, max_items=50)
            items = [it for it in items if stac.footprint_cover(it, self.box['polygon_wgs84']) >= 0.98]
        except Exception as e:
            self._err('s1 search', e)
            items = None
        if not items:
            self.views.append(manifest.view('site:%s:s1:newest' % self.site['id'], 'radar',
                                            'Sentinel-1 radar: no scene found' if items == [] else 'Sentinel-1 radar: catalogue not reached',
                                            state='not found' if items == [] else 'failed', date=None,
                                            source=stac.PLANETARY, licence=None, credit=None))
            return
        it = items[0]
        d = it['properties']['datetime'][:10]
        try:
            col = self.client.get_json(stac.PLANETARY + '/collections/sentinel-1-rtc')
            lic = col.get('license') or next((l.get('href') for l in col.get('links', []) if l.get('rel') == 'license'), None)
        except Exception as e:
            self._err('s1 collection licence', e)
            lic = None
        try:
            vv, valid = raster.read_to_grid(self.href(it, 'vv'), self.box, s2.RES_M, Resampling.bilinear, bands=[1])
            db = s1.to_db(vv[0])
            tag = d.replace('-', '')
            p1, p2 = self.rel('s1', 'radar-%s.png' % tag), self.rel('s1', 'water-estimate-%s.png' % tag)
            raster.save_rgba(os.path.join(self.dir, p1), s1.radar_rgba(db, valid))
            wrgba, wstats = s1.water_rgba(db, valid)
            raster.save_rgba(os.path.join(self.dir, p2), wrgba)
            p = it['properties']
            src = {'catalogue': stac.PLANETARY, 'collection': 'sentinel-1-rtc', 'item': it['id'], 'orbit_state': p.get('sat:orbit_state'),
                   'relative_orbit': p.get('sat:relative_orbit'), 'platform': p.get('platform')}
            credit = manifest.copernicus_credit(d)
            self.man['sentinel1'] = {'item': src, 'licence_from_catalogue': lic, 'water': wstats}
            common = dict(date=d, date_kind='capture', source=src, licence=lic or 'as stated by the catalogue: not read',
                          credit=credit, extra={'bounds_bng': self.box['bounds_bng'], 'bounds_wgs84': self.box['bounds_wgs84']})
            self.views.append(manifest.view('site:%s:s1:%s' % (self.site['id'], d), 'radar',
                                            'Sentinel-1 radar (VV), captured %s; sees through cloud' % manifest.human_date(d),
                                            how=p1 + ' on the box grid; grey = -25 to 0 dB', files=[p1],
                                            notes=['radiometrically terrain-corrected backscatter (Planetary Computer sentinel-1-rtc)'], **common))
            self.views.append(manifest.view('site:%s:s1water:%s' % (self.site['id'], d), 'radar-water',
                                            'Possible standing water from radar, %s (an estimate)' % manifest.human_date(d),
                                            how=p2 + ' on the box grid', files=[p2], notes=[wstats['rule']], **common))
        except Exception as e:
            self._err('s1 read %s' % it['id'], e)
            self.views.append(manifest.view('site:%s:s1:%s' % (self.site['id'], d), 'radar', 'Sentinel-1 radar %s: could not be read' % d,
                                            state='failed', date=d, source={'item': it['id']}, licence=lic, credit=manifest.copernicus_credit(d)))

    # -- Environment Agency flood context -----------------------------------------------------------------------
    def flood_views(self):
        sid = self.site['id']
        try:
            fc, meta = flood.zones(self.client, self.box['bounds_wgs84'], self.box['polygon_wgs84'])
            p = self.rel('flood', 'flood-zones.geojson')
            os.makedirs(os.path.join(self.dir, 'flood'), exist_ok=True)
            with open(os.path.join(self.dir, p), 'w', encoding='utf-8') as f:
                json.dump(fc, f, separators=(',', ':'), sort_keys=True)
            self.man['flood']['zones'] = dict(meta, features=len(fc['features']), retrieved_utc=_iso(self.now))
            self.views.append(manifest.view(
                'site:%s:floodzones' % sid, 'flood-zones',
                'Environment Agency flood zones (planning context, not an event): %s in the box' % _n(len(fc['features']), 'area'),
                how=p, date=_iso(self.now)[:10], date_kind='retrieved (the dataset\'s own date is as the EA states)',
                source=flood.ZONES, licence=meta.get('licence') or 'not stated by the service',
                credit='Environment Agency, Flood Map for Planning - Flood Zones', files=[p],
                notes=['England only'] + (['truncated at %d pages' % flood.MAX_PAGES] if meta.get('truncated') else [])))
        except Exception as e:
            self._err('flood zones', e)
            self.views.append(manifest.view('site:%s:floodzones' % sid, 'flood-zones', 'Environment Agency flood zones: service not reached',
                                            state='failed', date=None, source=flood.ZONES, licence=None, credit=None))
        try:
            snap = flood.snapshot(self.client, self.box['centre_lat'], self.box['centre_lon'], self.o.flood_km, _iso(self.now))
            p = self.rel('flood', 'flood-snapshot.json')
            os.makedirs(os.path.join(self.dir, 'flood'), exist_ok=True)
            with open(os.path.join(self.dir, p), 'w', encoding='utf-8') as f:
                json.dump(snap, f, indent=1, sort_keys=True)
            self.man['flood']['snapshot'] = {k: snap[k] for k in ('retrieved_utc', 'label', 'live_sources')}
            self.views.append(manifest.view(
                'site:%s:floodnow' % sid, 'flood-snapshot',
                'Flood warnings and river levels as of %s UTC (not live): %s in force, %s within %d km' % (
                    _iso(self.now)[:16].replace('T', ' '), _n(len(snap['warnings_in_force']), 'warning'), _n(len(snap['stations']), 'station'), self.o.flood_km),
                how=p + '; live in the browser from live_sources, each value with its own time', date=_iso(self.now),
                date_kind='retrieved', source=flood.MONITOR, licence=snap['licence'], credit=snap['credit'], files=[p]))
        except Exception as e:
            self._err('flood snapshot', e)
            self.views.append(manifest.view('site:%s:floodnow' % sid, 'flood-snapshot', 'Flood warnings and levels: service not reached',
                                            state='failed', date=None, source=flood.MONITOR, licence=None, credit=None))

    def build(self):
        for step in (self.basemap, self.wayback_versions, self.s2_views, self.s1_view, self.flood_views):
            try:
                step()
            except Exception as e:      # a step that breaks is recorded; the others still run
                self._err(step.__name__, e)
        self.man['requests'] = {'count': len(getattr(self.client, 'requests', [])),
                                'by_host': _count_hosts(getattr(self.client, 'requests', []))}
        manifest.write(self.dir, self.man)
        return self.man


def _n(k, word):
    return '%d %s%s' % (k, word, '' if k == 1 else 's')


def _count_hosts(reqs):
    out = {}
    for r in reqs:
        h = out.setdefault(r['host'], {'requests': 0, 'failed': 0})
        h['requests'] += 1
        if not (isinstance(r['status'], int) and r['status'] < 400):
            h['failed'] += 1
    return out


def build_index(out_root, now=None):
    from . import INDEX_SCHEMA
    sites = []
    for sid in sorted(os.listdir(out_root)):
        mp = os.path.join(out_root, sid, 'manifest.json')
        if not os.path.exists(mp):
            continue
        m = json.load(open(mp, encoding='utf-8'))
        sites.append({'id': sid, 'repd_ref': m['site'].get('repd_ref'), 'manifest': sid + '/manifest.json',
                      'manifest_sha256': manifest.sha256_file(mp), 'generated_utc': m.get('generated_utc'),
                      'gridatlas_deep_link': m.get('gridatlas_deep_link'), 'box_bounds_wgs84': m['box']['bounds_wgs84'],
                      'views': [{k: v.get(k) for k in ('id', 'kind', 'title', 'state', 'date', 'newer_than_basemap')} for v in m['views']]})
    idx = {'schema': INDEX_SCHEMA, 'generated_utc': now or _iso(dt.datetime.now(dt.timezone.utc)), 'not_live': True,
           'sites': sites}
    with open(os.path.join(out_root, 'index.json'), 'w', encoding='utf-8') as f:
        json.dump(idx, f, indent=1, sort_keys=True)
    return idx


def finite_or_none(x):
    return None if x is None or not np.isfinite(x) else x
