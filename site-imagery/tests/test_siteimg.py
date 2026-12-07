"""Offline tests for site-imagery. No network: the fixture's fake client answers every call.

Run from site-imagery/: python -m unittest discover -s tests -v
"""
import json
import os
import shutil
import tempfile
import unittest

import numpy as np

from siteimg import fixture, geo, manifest, pipeline, s1, s2, stac, topn, wayback

HERE = os.path.dirname(os.path.abspath(__file__))
PILOT = os.path.join(HERE, '..', 'sites.pilot.json')


class Box(unittest.TestCase):
    def test_extent_rule_keeps_both_points_inside(self):
        site = {'id': 'x', 'anchors': [{'easting': 491554.0, 'northing': 409765.0}, {'easting': 494154.0, 'northing': 409765.0}]}
        b = geo.site_box(site)
        self.assertEqual((b['centre_e'], b['centre_n']), (492850.0, 409760.0))
        self.assertTrue(all(a['inside_box'] for a in b['anchors']))
        self.assertIn('extent', b['centre_rule'])
        self.assertEqual(b['bounds_bng'][2] - b['bounds_bng'][0], 5000)

    def test_wide_development_falls_back_to_primary_point_and_says_so(self):
        site = {'id': 'x', 'anchors': [{'easting': 500000.0, 'northing': 200000.0}, {'easting': 506000.0, 'northing': 200000.0}]}
        b = geo.site_box(site)
        self.assertEqual(b['centre_e'], 500000.0)
        self.assertIn('outside', b['centre_rule'])
        self.assertFalse(b['anchors'][1]['inside_box'])

    def test_pilot_boxes_hold_every_anchor(self):
        sites = json.load(open(PILOT))['sites']
        self.assertEqual([s['id'] for s in sites], ['repd-6557', 'repd-6502'])
        for s in sites:
            b = geo.site_box(s)
            self.assertTrue(all(a['inside_box'] for a in b['anchors']), s['id'])
            lon, lat = b['centre_lon'], b['centre_lat']
            self.assertTrue(-6.5 < lon < 2 and 49.8 < lat < 61, s['id'])

    def test_tile_arithmetic(self):
        x, y = geo.lonlat_to_tile(-0.6, 53.58, 14)
        b = geo.tile_bounds_3857(x, y, 14)
        self.assertAlmostEqual(b[2] - b[0], b[3] - b[1], places=6)
        self.assertGreater(len(geo.tiles_for_bounds([-0.65, 53.55, -0.57, 53.60], 14)), 4)


class Sentinel2(unittest.TestCase):
    def test_box_cloud_counts_only_the_box(self):
        scl = np.full((10, 10), 4, dtype='uint8')
        scl[:3] = 9
        scl[9, :] = 0
        cloud, nod = s2.box_cloud(scl, np.ones((10, 10), bool))
        self.assertAlmostEqual(cloud, 30 / 90)
        self.assertAlmostEqual(nod, 0.1)

    def test_select_skips_cloudy_box_even_when_scene_cloud_is_low(self):
        items = [{'id': 'a', 'properties': {'datetime': '2026-12-01', 'eo:cloud_cover': 5}},
                 {'id': 'b', 'properties': {'datetime': '2026-11-20', 'eo:cloud_cover': 60}}]
        got, checks = s2.select(items, lambda it: (0.9, 0.0) if it['id'] == 'a' else (0.0, 0.0))
        self.assertEqual(got['id'], 'b')
        self.assertEqual([c['clear'] for c in checks], [False, True])

    def test_select_records_an_unreadable_scene_and_goes_on(self):
        items = [{'id': 'a', 'properties': {'datetime': '2026-12-01'}}, {'id': 'b', 'properties': {'datetime': '2026-11-01'}}]

        def m(it):
            if it['id'] == 'a':
                raise IOError('range request refused')
            return 0.0, 0.0
        got, checks = s2.select(items, m)
        self.assertEqual(got['id'], 'b')
        self.assertIn('error', checks[0])

    def test_true_colour_scaling_and_no_data_alpha(self):
        r = np.array([[0.25, 0.0], [np.nan, 0.1]], dtype='float32')
        rgba = s2.true_colour(r, r, r, np.array([[True, True], [True, False]]))
        self.assertEqual(rgba[0, 0, 0], 255)
        self.assertEqual(rgba[0, 0, 1], 0)
        self.assertEqual(list(rgba[3].ravel()), [255, 255, 0, 0])

    def test_change_marks_loss_and_hides_cloud(self):
        new = np.array([[0.1, 0.7], [0.7, 0.7]])
        old = np.full((2, 2), 0.7)
        clear = np.array([[True, True], [True, False]])
        rgba, st = s2.change(new, old, clear)
        self.assertGreater(rgba[3, 0, 0], 0)
        self.assertEqual(rgba[3, 1, 1], 0)
        self.assertEqual(st['valid_cells'], 3)
        self.assertAlmostEqual(st['share_fell_strongly'], 1 / 3, places=4)

    def test_reflectance_scale_prefers_asset_metadata(self):
        it = {'assets': {'red': {'href': 'x', 'raster:bands': [{'scale': 0.0001, 'offset': -0.1}]}}, 'properties': {}}
        self.assertEqual(stac.reflectance_scale(it, 'red'), (0.0001, -0.1))
        it2 = {'assets': {'B04': {'href': 'x'}}, 'properties': {'s2:processing_baseline': '05.11'}}
        self.assertEqual(stac.reflectance_scale(it2, 'red'), (1e-4, -0.1))
        it3 = {'assets': {'B04': {'href': 'x'}}, 'properties': {'s2:processing_baseline': '03.01'}}
        self.assertEqual(stac.reflectance_scale(it3, 'red'), (1e-4, 0.0))

    def test_dedupe_prefers_earth_search_collection_1(self):
        a = {'id': 'S2B_1', 'collection': 'sentinel-2-l2a', '_endpoint': stac.EARTH_SEARCH, 'properties': {'datetime': '2026-11-20T11:10:00Z', 's2:mgrs_tile': '30UXE'}}
        b = dict(a, id='S2B_c1', collection='sentinel-2-c1-l2a')
        c = dict(a, id='S2B_pc', collection='sentinel-2-l2a', _endpoint=stac.PLANETARY)
        self.assertEqual([x['id'] for x in stac.dedupe([a, c, b])], ['S2B_c1'])


class Radar(unittest.TestCase):
    def test_water_is_an_estimate_from_dark_backscatter(self):
        db = s1.to_db(np.array([[0.05, 0.004], [np.nan, 0.05]]))
        rgba, st = s1.water_rgba(db, np.ones((2, 2), bool))
        self.assertEqual(rgba[3, 0, 1], 170)
        self.assertEqual(rgba[3, 0, 0], 0)
        self.assertAlmostEqual(st['share_radar_dark'], 1 / 3, places=4)
        self.assertIn('estimate', st['rule'])


class Wayback(unittest.TestCase):
    def test_walk_costs_one_request_per_distinct_picture(self):
        asked = []

        def tm(r, z, x, y):
            asked.append(r)
            return {30: {'data': [1], 'select': [20]}, 20: {'data': [1]}, 15: {'data': [1], 'select': [10]}, 10: {'data': [1]}}.get(r, {'data': [0]})
        # 30 shows 20's picture; the next ask is 15, which shows 10's; then 5, which has no tile
        self.assertEqual(wayback.walk(tm, [30, 25, 20, 15, 10, 5], 16, 1, 1), [20, 10])
        self.assertEqual(asked, [30, 15, 5])

    def test_one_view_per_distinct_capture(self):
        rows = [{'release': 30, 'publish_date': '2026-11-18', 'capture_dates': ['2025-06-13'], 'provider': 'Vantor'},
                {'release': 29, 'publish_date': '2025-03-26', 'capture_dates': ['2025-06-13'], 'provider': 'Maxar'},
                {'release': 20, 'publish_date': '2025-07-31', 'capture_dates': ['2021-05-13', '2025-06-13'], 'provider': 'Maxar'},
                {'release': 15, 'publish_date': '2024-05-09', 'capture_dates': [], 'provider': None},
                {'release': 12, 'publish_date': '2023-01-01', 'capture_dates': [], 'provider': None}]
        d = wayback.distinct_captures(rows)
        self.assertEqual([x['release'] for x in d], [30, 20, 15, 12])      # a provider rename is the same picture
        self.assertEqual(d[0]['same_capture_releases'], [{'release': 29, 'publish_date': '2025-03-26', 'provider': 'Maxar'}])
        self.assertEqual(wayback.capture_phrase(['2021-05-13', '2025-06-13']), 'captured 13 May 2021 to 13 Jun 2025 (a mosaic)')
        self.assertEqual(wayback.capture_phrase(['2025-06-13']), 'captured 13 Jun 2025')
        self.assertEqual(wayback.capture_phrase([]), 'capture date not stated')

    def test_publish_and_capture_dates_parse_separately(self):
        rel = wayback.releases({'7': {'itemTitle': 'World Imagery (Wayback 2025-06-12)', 'itemURL': 'u/{level}/{row}/{col}', 'metadataLayerUrl': 'm'}})
        self.assertEqual(rel[0]['publish_date'], '2025-06-12')
        self.assertEqual(rel[0]['tile_url'], 'u/{z}/{y}/{x}')
        self.assertEqual(wayback.parse_date(1743638400000), '2025-04-03')
        self.assertEqual(wayback.parse_date('20250403'), '2025-04-03')
        self.assertEqual(wayback.parse_date(20250403), '2025-04-03')
        self.assertIsNone(wayback.parse_date(''))
        self.assertIsNone(wayback.parse_date('not a date'))


class Labels(unittest.TestCase):
    def test_newer_than_the_basemap_only_when_both_dates_are_known(self):
        self.assertIsNone(manifest.newer_than('2026-11-20', None))
        self.assertIsNone(manifest.newer_than(None, '2025-04-03'))
        self.assertTrue(manifest.newer_than('2026-11-20', '2025-04-03'))
        self.assertFalse(manifest.newer_than('2025-04-03', '2025-04-03'))

    def test_copernicus_line(self):
        self.assertEqual(manifest.copernicus_credit('2026-11-20'), 'Contains modified Copernicus Sentinel data 2026')
        self.assertEqual(manifest.copernicus_credit('2025-11-18', '2026-11-20'), 'Contains modified Copernicus Sentinel data 2025-2026')
        self.assertIsNone(manifest.copernicus_credit(None))

    def test_deep_link_uses_pipeline_news_order(self):
        site = json.load(open(PILOT))['sites'][0]
        link = pipeline.deep_link(site)
        self.assertTrue(link.startswith('https://gridatlas.globalgrid2050.com/atlas/?repd_ref=6557&project='))
        keys = [kv.split('=')[0] for kv in link.split('?')[1].split('&')]
        self.assertEqual(keys, ['repd_ref', 'project', 'technology', 'capacity_mw', 'latitude', 'longitude', 'zoom'])


class TopFromPipelineNews(unittest.TestCase):
    def test_union_one_box_per_development_and_honest_gaps(self):
        d = tempfile.mkdtemp(prefix='siteimg-pn-')
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, 'priority.csv'), 'w') as f:
            f.write('rank,project_id,record_type\n1,REPD-10,renewable_project\n2,REPD-11,renewable_project\n3,REPD-12,renewable_project\n4,REPD-13,renewable_project\n')
        json.dump({'ids': ['11', '14']}, open(os.path.join(d, 'solar.json'), 'w'))
        os.makedirs(os.path.join(d, 'parts'))
        P = lambda r, dev, e, n, tech='solar', geom='valid', refs=(): {'repd_ref': r, 'gg_development_id': dev, 'easting': e, 'northing': n,
            'geometry_status': geom, 'technology': tech, 'development_repd_refs': list(refs), 'name': 'P' + r, 'capacity_known': True,
            'capacity_mw': 10.0, 'status': 'Awaiting Construction', 'lifecycle': 'LIVE_PRE_CONSTRUCTION', 'country': 'England'}
        json.dump({'projects': [P('10', 'D1', 491554, 409765, refs=('10', '11')), P('11', 'D1', 493116, 412070, 'bess', refs=('11', '10')),
                                P('12', 'D2', None, None, geom='missing'), P('13', 'D3', 400000, 500000, 'wind_offshore'),
                                P('14', 'D4', 603057, 163995)]}, open(os.path.join(d, 'parts', 'part-001.json'), 'w'))
        doc = topn.build(os.path.join(d, 'priority.csv'), os.path.join(d, 'solar.json'), os.path.join(d, 'parts'), 'test')
        self.assertEqual(doc['counts'], {'ids': 5, 'sites': 2, 'unplaced': 1, 'skipped': 1, 'merged_into_a_development_box': 1})
        self.assertEqual([s['id'] for s in doc['sites']], ['repd-10', 'repd-14'])
        self.assertEqual(len(doc['sites'][0]['anchors']), 2)
        self.assertIn('solar-1000', doc['sites'][1]['why_listed'])
        self.assertIn('no valid REPD point', doc['unplaced'][0]['reason'])


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='siteimg-')
        cls.out = os.path.join(cls.tmp, 'out')
        cls.man = fixture.build(cls.out, data_dir=os.path.join(cls.tmp, 'data'))
        cls.site = os.path.join(cls.out, 'fixture-site')

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def copy(self):
        d = tempfile.mkdtemp(prefix='siteimg-copy-')
        dst = os.path.join(d, 'fixture-site')
        shutil.copytree(self.site, dst)
        self.addCleanup(shutil.rmtree, d, True)
        return dst

    def test_build_verifies_clean(self):
        self.assertEqual(manifest.verify(self.site), [])
        self.assertEqual(self.man['errors'], [])

    def test_every_view_is_dated_sourced_additive_and_not_live(self):
        kinds = [v['kind'] for v in self.man['views']]
        for k in ('basemap', 'wayback', 'optical', 'change', 'radar', 'radar-water', 'flood-zones', 'flood-snapshot'):
            self.assertIn(k, kinds)
        for v in self.man['views']:
            self.assertFalse(v['live'])
            self.assertEqual(v['state'], 'available', v['id'])
            self.assertTrue(v['date'], v['id'])
            for k in ('id', 'title', 'state', 'how'):
                self.assertIn(k, v)       # ENGINE-1 catalogue() fields
        self.assertTrue(self.man['not_live'])
        self.assertIn('not live', self.man['label'])

    def test_newest_scene_chosen_by_box_cloud(self):
        chk = self.man['sentinel2']['checked_newest']
        self.assertEqual([c['id'] for c in chk], ['S2X_FIXTURE_20261201', 'S2X_FIXTURE_20261120'])
        self.assertFalse(chk[0]['clear'])
        self.assertTrue(chk[1]['clear'])
        opt = [v for v in self.man['views'] if v['kind'] == 'optical']
        self.assertEqual(opt[0]['date'], '2026-11-20')
        self.assertTrue(opt[0]['newer_than_basemap'])
        self.assertIn('newer than the basemap', opt[0]['title'])

    def test_change_picture_finds_the_cleared_rectangle(self):
        st = self.man['sentinel2']['change']
        self.assertGreater(st['share_fell_strongly'], 0.02)
        self.assertEqual(st['share_rose_strongly'], 0.0)

    def test_wayback_lists_versions_with_capture_and_publish_dates_and_stores_no_tiles(self):
        wb = [v for v in self.man['views'] if v['kind'] == 'wayback']
        self.assertEqual([v['release'] for v in wb], [20, 10])
        self.assertEqual(wb[0]['date'], '2025-04-03')
        self.assertEqual(wb[0]['publish_date'], '2025-06-12')
        self.assertFalse(any(f.startswith('wayback/') for f in self.man['files']))
        self.assertIsNone(wb[0]['newer_than_basemap'])

    def test_tiles_exist_for_the_two_main_scenes(self):
        tiles = [f for f in self.man['files'] if f.startswith('tiles/')]
        self.assertTrue(any(f.startswith('tiles/s2-20261120/14/') for f in tiles))
        self.assertTrue(any(f.startswith('tiles/s2-20251118/12/') for f in tiles))

    def test_flood_snapshot_is_dated_and_not_live(self):
        snap = json.load(open(os.path.join(self.site, 'flood', 'flood-snapshot.json')))
        self.assertFalse(snap['live'])
        self.assertEqual(snap['retrieved_utc'], '2026-12-07T01:00:00Z')
        self.assertIn('not live', snap['label'])

    def test_verify_fails_on_a_flipped_byte(self):
        d = self.copy()
        p = os.path.join(d, 's2', 's2-20261120.png')
        b = bytearray(open(p, 'rb').read())
        b[-20] ^= 0xFF
        open(p, 'wb').write(bytes(b))
        self.assertTrue(any('mismatch' in x for x in manifest.verify(d)))

    def test_verify_fails_on_a_false_newer_claim_and_a_missing_licence_line(self):
        d = self.copy()
        mp = os.path.join(d, 'manifest.json')
        m = json.load(open(mp))
        for v in m['views']:
            if v['kind'] == 'radar':
                v['newer_than_basemap'] = True
                v['date'] = '2020-01-01'
            if v['kind'] == 'change':
                v['credit'] = 'Sentinel'
        json.dump(m, open(mp, 'w'))
        probs = manifest.verify(d)
        self.assertTrue(any('claims newer' in x for x in probs))
        self.assertTrue(any('Copernicus' in x for x in probs))

    def test_verify_fails_closed_without_a_manifest_or_on_an_unlisted_file(self):
        d = self.copy()
        open(os.path.join(d, 'extra.txt'), 'w').write('x')
        self.assertTrue(any('not in the manifest' in x for x in manifest.verify(d)))
        os.remove(os.path.join(d, 'manifest.json'))
        self.assertEqual(manifest.verify(d), ['no manifest.json'])

    def test_index_lists_the_site_with_its_deep_link(self):
        idx = pipeline.build_index(self.out, now='2026-12-07T01:00:00Z')
        self.assertEqual(idx['sites'][0]['id'], 'fixture-site')
        self.assertIn('repd_ref=999999', idx['sites'][0]['gridatlas_deep_link'])


if __name__ == '__main__':
    unittest.main()


class Fallbacks(unittest.TestCase):
    def test_search_retries_once_without_extensions_on_a_400(self):
        calls = []

        class C:
            def post_json(self, url, body):
                calls.append(dict(body))
                if 'sortby' in body:
                    raise RuntimeError('POST earth-search.aws.element84.com/v1/search -> 400')
                return {'features': [{'id': 'a', 'properties': {'datetime': '2026-11-01'}}], 'links': []}
        items = stac.search(C(), stac.EARTH_SEARCH, 'sentinel-2-l2a', {'type': 'Point', 'coordinates': [0, 51]}, 'a', 'b',
                            query={'eo:cloud_cover': {'lt': 95}})
        self.assertEqual([i['id'] for i in items], ['a'])
        self.assertEqual(len(calls), 2)
        self.assertNotIn('sortby', calls[1])

    def test_search_does_not_retry_a_server_error(self):
        class C:
            def post_json(self, url, body):
                raise RuntimeError('POST x/search -> 503')
        with self.assertRaises(RuntimeError):
            stac.search(C(), stac.EARTH_SEARCH, 'c', {}, 'a', 'b')

    def test_basemap_falls_back_to_the_newest_wayback_capture(self):
        tmp = tempfile.mkdtemp(prefix='siteimg-fb-')
        self.addCleanup(shutil.rmtree, tmp, True)
        box = geo.site_box(fixture.SITE)
        items, s1item = fixture.make_scenes(os.path.join(tmp, 'data'), box)
        for it in items:
            it['_endpoint'] = stac.EARTH_SEARCH

        class NoIdentify(fixture.FakeClient):
            def get_json(self, url, params=None):
                if url.startswith(wayback.WORLD_IMAGERY):
                    raise RuntimeError('identify refused')
                return super().get_json(url, params)
        site = pipeline.Site(fixture.SITE, os.path.join(tmp, 'out'), NoIdentify(items, s1item, box), pipeline.Options(zooms=()), now=fixture.NOW)
        man = site.build()
        self.assertEqual(man['basemap']['newest_capture'], '2025-04-03')
        self.assertIn('fallback', man['basemap'])
        self.assertEqual(manifest.verify(site.dir), [])


class Honesty(unittest.TestCase):
    def test_unreachable_catalogue_is_failed_not_not_found(self):
        tmp = tempfile.mkdtemp(prefix='siteimg-down-')
        self.addCleanup(shutil.rmtree, tmp, True)
        box = geo.site_box(fixture.SITE)

        class Down(fixture.FakeClient):
            def post_json(self, url, body):
                raise RuntimeError('POST %s -> error: ConnectionError' % url)
        site = pipeline.Site(fixture.SITE, os.path.join(tmp, 'out'), Down([], {'properties': {'datetime': ''}}, box), pipeline.Options(zooms=()), now=fixture.NOW)
        man = site.build()
        s2v = [v for v in man['views'] if v['kind'] == 'optical']
        self.assertEqual([(v['state'], v['title']) for v in s2v], [('failed', 'Sentinel-2: catalogue not reached')])
        r = [v for v in man['views'] if v['kind'] == 'radar']
        self.assertEqual(r[0]['state'], 'failed')
        self.assertEqual(manifest.verify(site.dir), [])
