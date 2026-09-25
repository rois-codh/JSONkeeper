""" P2 characterization tests for JSONkeeper's Curation handling, backed by
    offline JSON-LD contexts (see tests/offline_loader.py). These pin today's
    (pre-migration) behaviour; see task-2.1-report.md for any deviations.
"""

import json
import os
import pathlib
import unittest

from jsonkeeper import create_app

FIX = pathlib.Path(__file__).resolve().parent / 'tests' / 'fixtures'


def load(rel):
    return json.loads((FIX / rel).read_text())


class IiifTestBase(unittest.TestCase):

    def setUp(self):
        self.id_rewrite = bool(int(os.environ.get('JK_ID_REWRITE', '1')))
        self.as_serve = bool(int(os.environ.get('JK_AS_SERVE', '1')))
        self.app = create_app(id_rewrite=self.id_rewrite,
                              as_serve=self.as_serve)
        from tests.offline_loader import install
        install()
        self.tc = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()

    def tearDown(self):
        self.ctx.pop()

    def post_ld(self, doc, token='foo'):
        headers = {'Accept': 'application/json',
                   'Content-Type': 'application/ld+json'}
        if token:
            headers['X-Access-Token'] = token
        resp = self.tc.post('/{}'.format(self.app.cfg.api_path()),
                            headers=headers, data=json.dumps(doc))
        body = resp.get_json(force=True, silent=True)
        return resp.status_code, body

    def as_items(self):
        # NB: the AS collection and page endpoints (jk.api_json_id) require
        # an explicit Accept header that accepts JSON -- without it
        # acceptable_accept_mime_type() is False and the view 302-redirects
        # to the info page instead of returning JSON.
        accept = {'Accept': 'application/json'}
        coll = self.tc.get('/{}'.format(self.app.cfg.as_coll_url()),
                           headers=accept).get_json(force=True)
        items = []
        page_url = coll['first']['id']
        while page_url:
            path = page_url.split('localhost:5000', 1)[-1]
            page = self.tc.get(path, headers=accept).get_json(force=True)
            items.extend(page['orderedItems'])
            page_url = page.get('next', {}).get('id')
        return items


class P2CurationTest(IiifTestBase):

    def test_post_p2_curation(self):
        status, body = self.post_ld(load('curations/cur_p2.json'))
        self.assertEqual(status, 201)
        self.assertEqual(body['@type'], 'cr:Curation')
        if self.id_rewrite:
            self.assertTrue(body['@id'].startswith('http://localhost:5000/'))
            self.assertEqual(body['selections'][0]['@id'],
                             body['@id'] + '/range1')

    def test_p2_curation_activities(self):
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        status, body = self.post_ld(load('curations/cur_p2.json'))
        self.assertEqual(status, 201)
        items = self.as_items()
        types = [a['type'] for a in items]
        self.assertEqual(types.count('Create'), 1)
        self.assertEqual(types.count('Reference'), 2)
        self.assertEqual(types.count('Offer'), 1)
        refs = [a for a in items if a['type'] == 'Reference']
        self.assertEqual({r['object']['within']['@id'] for r in refs},
                         {'https://example.org/iiif/p2/manifest.json'})
        offer = [a for a in items if a['type'] == 'Offer'][0]
        self.assertEqual(offer['target']['@id'],
                         'https://example.org/iiif/p2/manifest.json')

    def test_unprotected_p2_curation_has_no_activities(self):
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        status, _ = self.post_ld(load('curations/cur_p2.json'), token=None)
        self.assertEqual(status, 201)
        resp = self.tc.get('/{}'.format(self.app.cfg.as_coll_url()))
        self.assertEqual(resp.status_code, 404)


class GarbageTest(IiifTestBase):

    def test_delete_garbage_removes_only_unprotected(self):
        from jsonkeeper.subroutines import delete_garbage
        api = '/{}'.format(self.app.cfg.api_path())
        hdr = {'Accept': 'application/json',
               'Content-Type': 'application/json'}
        self.tc.post(api, headers=hdr, data='{"a": 1}')
        self.tc.post(api, headers={**hdr, 'X-Access-Token': 't'},
                     data='{"b": 2}')
        self.assertEqual(delete_garbage(-1), 1)
        docs = self.tc.get(api + '/userdocs', headers={'X-Access-Token': 't'}
                           ).get_json(force=True)
        self.assertEqual(len(docs), 1)


if __name__ == '__main__':
    unittest.main()
