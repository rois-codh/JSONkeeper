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
        from tests.db import reset_db
        reset_db(os.environ.get('JK_TEST_DB_URI'))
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
        from tests.db import dispose
        dispose(self.app)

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


class PortabilityTest(IiifTestBase):

    def test_long_access_token(self):
        # access_token is String(255); PostgreSQL rejects longer values
        api = '/{}'.format(self.app.cfg.api_path())
        token = 't' * 600
        resp = self.tc.post(api, headers={'Accept': 'application/json',
                                          'Content-Type': 'application/json',
                                          'X-Access-Token': token},
                            data='{"a": 1}')
        self.assertEqual(resp.status_code, 201)
        docs = self.tc.get(api + '/userdocs',
                           headers={'X-Access-Token': token}
                           ).get_json(force=True)
        self.assertEqual(len(docs), 1)

    def test_status_timestamps_parse(self):
        import datetime
        api = '/{}'.format(self.app.cfg.api_path())
        hdr = {'Accept': 'application/json',
               'Content-Type': 'application/json',
               'X-Access-Token': 'x'}
        loc = self.tc.post(api, headers=hdr, data='{"a": 1}'
                           ).headers['Location']
        path = loc.split('localhost:5000', 1)[-1] + '/status'
        meta = self.tc.get(path, headers={'Accept': 'application/json',
                                          'X-Access-Token': 'x'}
                           ).get_json(force=True)
        datetime.datetime.fromisoformat(meta['created_at'])
        self.tc.put(loc.split('localhost:5000', 1)[-1], headers=hdr,
                    data='{"a": 2}')
        meta = self.tc.get(path, headers={'Accept': 'application/json',
                                          'X-Access-Token': 'x'}
                           ).get_json(force=True)
        self.assertIsNotNone(meta['updated_at'])

    def test_delete_garbage_on_this_db(self):
        # timezone-aware now() on PostgreSQL vs naive text on SQLite
        from jsonkeeper.subroutines import delete_garbage
        api = '/{}'.format(self.app.cfg.api_path())
        self.tc.post(api, headers={'Accept': 'application/json',
                                   'Content-Type': 'application/json'},
                     data='{"a": 1}')
        self.assertEqual(delete_garbage(3600), 0)
        self.assertEqual(delete_garbage(-1), 1)


class TableNameTest(IiifTestBase):

    def test_table_name_matches_legacy_deployments(self):
        # Legacy deployments (Flask-SQLAlchemy 2.x) created the table as
        # "JSON_document"; PostgreSQL treats the quoted mixed-case name as
        # distinct from json_document, so the name must stay identical.
        from jsonkeeper.models import JSON_document
        self.assertEqual(JSON_document.__tablename__, 'JSON_document')
        from sqlalchemy import inspect
        from jsonkeeper.models import db
        self.assertIn('JSON_document', inspect(db.engine).get_table_names())


class FirebaseLogTest(IiifTestBase):

    def test_verify_id_token_failure_is_logged(self):
        # Firebase initialisation itself needs real credentials, which we
        # don't have offline, so we only patch cfg.use_frbs() (the one
        # condition get_access_token checks) and the verify_id_token call
        # it makes, rather than enabling Firebase for the whole test app.
        from unittest.mock import patch
        from flask import request
        from jsonkeeper.subroutines import get_access_token, firebase_auth

        self.app.cfg.cfg['use_firebase'] = True
        log_path = self.app.cfg.log_file()

        with patch.object(firebase_auth, 'verify_id_token',
                          side_effect=ValueError('bad')):
            with self.app.test_request_context(
                    headers={'X-Firebase-ID-Token': 'sometoken'}):
                self.assertFalse(get_access_token(request))

        with open(log_path) as f:
            self.assertIn('Firebase verify_id_token failed: ValueError: bad',
                          f.read())


class DeleteAndStatusTest(IiifTestBase):

    def _post(self, data, content_type, token='t'):
        headers = {'Accept': 'application/json', 'Content-Type': content_type}
        if token:
            headers['X-Access-Token'] = token
        return self.tc.post('/{}'.format(self.app.cfg.api_path()),
                            headers=headers, data=data)

    def _id_from_location(self, resp):
        return resp.headers['Location'].rsplit('/', 1)[-1]

    def _delete(self, json_id, token='t'):
        headers = {'Accept': 'application/json'}
        if token:
            headers['X-Access-Token'] = token
        return self.tc.delete('/{}/{}'.format(self.app.cfg.api_path(),
                                              json_id),
                              headers=headers)

    def _patch_unlisted(self, json_id, value, token='t'):
        headers = {'Accept': 'application/json',
                   'Content-Type': 'application/json',
                   'X-Access-Token': token}
        path = '/{}/{}/status'.format(self.app.cfg.api_path(), json_id)
        return self.tc.patch(path, headers=headers,
                             data=json.dumps({'unlisted': value}))

    def test_delete_p3_manifest_returns_200_no_delete_activity(self):
        # A P3 Manifest is stored as JSON-LD but keeps its own `id` (not
        # rewritten to a local `@id`), so it's never AS-eligible.
        resp = self._post(json.dumps(load('iiif/manifest_p3.json')),
                          'application/ld+json')
        self.assertEqual(resp.status_code, 201)
        json_id = self._id_from_location(resp)

        del_resp = self._delete(json_id)
        self.assertEqual(del_resp.status_code, 200)

        if self.as_serve:
            # nothing ever went into the AS in this test, so it may not even
            # exist yet -- either way there must be no Delete Activity
            coll_resp = self.tc.get('/{}'.format(self.app.cfg.as_coll_url()),
                                    headers={'Accept': 'application/json'})
            if coll_resp.status_code == 200:
                items = self.as_items()
                self.assertEqual(
                    [a for a in items if a['type'] == 'Delete'], [])

    def test_delete_plain_json_doc_returns_200(self):
        resp = self._post('{"a": 1}', 'application/json')
        self.assertEqual(resp.status_code, 201)
        json_id = self._id_from_location(resp)

        del_resp = self._delete(json_id)
        self.assertEqual(del_resp.status_code, 200)

    def test_delete_curation_in_as_removes_it_with_one_delete_activity(self):
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        status, body = self.post_ld(load('curations/cur_p2.json'),
                                    token='foo')
        self.assertEqual(status, 201)
        json_id = body['@id'].rsplit('/', 1)[-1]

        del_resp = self._delete(json_id, token='foo')
        self.assertEqual(del_resp.status_code, 200)

        items = self.as_items()
        deletes = [a for a in items if a['type'] == 'Delete']
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0]['object']['@id'], body['@id'])

    def test_delete_non_as_doc_with_other_docs_in_as_no_spurious_delete(self):
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        # a Curation goes into the AS
        status, _ = self.post_ld(load('curations/cur_p2.json'), token='foo')
        self.assertEqual(status, 201)

        # a P3 Manifest is not AS-eligible; deleting it must not touch the AS
        resp = self._post(json.dumps(load('iiif/manifest_p3.json')),
                          'application/ld+json')
        self.assertEqual(resp.status_code, 201)
        json_id = self._id_from_location(resp)

        del_resp = self._delete(json_id)
        self.assertEqual(del_resp.status_code, 200)

        items = self.as_items()
        self.assertEqual([a for a in items if a['type'] == 'Delete'], [])

    def test_patch_unlisted_on_p3_manifest_returns_200(self):
        resp = self._post(json.dumps(load('iiif/manifest_p3.json')),
                          'application/ld+json')
        self.assertEqual(resp.status_code, 201)
        json_id = self._id_from_location(resp)

        patch_resp = self._patch_unlisted(json_id, True)
        self.assertEqual(patch_resp.status_code, 200)
        meta = patch_resp.get_json(force=True)
        self.assertEqual(meta['unlisted'], True)

        patch_resp = self._patch_unlisted(json_id, False)
        self.assertEqual(patch_resp.status_code, 200)
        meta = patch_resp.get_json(force=True)
        self.assertEqual(meta['unlisted'], False)

        if self.as_serve:
            # a P3 Manifest is never AS-eligible; none of the above may have
            # touched the AS (it may not even exist yet)
            coll_resp = self.tc.get('/{}'.format(self.app.cfg.as_coll_url()),
                                    headers={'Accept': 'application/json'})
            if coll_resp.status_code == 200:
                self.assertEqual(self.as_items(), [])


class ActivityStreamMembershipTest(IiifTestBase):
    """ Activity Stream membership must be decided by one consistent rule
        (see doc_is_as_eligible / doc_is_in_as in jsonkeeper/subroutines.py):
        a document is only ever "in" the AS if it is JSON-LD, its *stored*
        @id equals its own canonical, server-assigned URL, and the AS
        actually references that canonical URL. In particular this must
        never be decided by trusting an @id found inside a document's body,
        since a client fully controls that body.
    """

    def _post(self, data, content_type, token='t'):
        headers = {'Accept': 'application/json', 'Content-Type': content_type}
        if token:
            headers['X-Access-Token'] = token
        return self.tc.post('/{}'.format(self.app.cfg.api_path()),
                            headers=headers, data=data)

    def _id_from_location(self, resp):
        return resp.headers['Location'].rsplit('/', 1)[-1]

    def _delete(self, json_id, token='t'):
        headers = {'Accept': 'application/json'}
        if token:
            headers['X-Access-Token'] = token
        return self.tc.delete('/{}/{}'.format(self.app.cfg.api_path(),
                                              json_id),
                              headers=headers)

    def _patch_unlisted(self, json_id, value, token='t'):
        headers = {'Accept': 'application/json',
                   'Content-Type': 'application/json',
                   'X-Access-Token': token}
        path = '/{}/{}/status'.format(self.app.cfg.api_path(), json_id)
        return self.tc.patch(path, headers=headers,
                             data=json.dumps({'unlisted': value}))

    def test_update_only_curation_still_gets_a_delete(self):
        # Critical 1: a curation that entered the AS only via an Update
        # (never a Create, because it was originally posted without an
        # access token) must still produce a Delete Activity when deleted.
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        api = '/{}'.format(self.app.cfg.api_path())
        # POST without a token: listed, but no Create (access_token == '')
        r = self.tc.post(api, headers={'Accept': 'application/json',
                                       'Content-Type': 'application/ld+json'},
                         data=json.dumps(load('curations/cur_p2.json')))
        self.assertEqual(r.status_code, 201)
        json_id = self._id_from_location(r)
        canonical_id = r.get_json(force=True)['@id']

        # some other curation, just so AS pages already exist
        self.post_ld(load('curations/cur_p2.json'), token='other')

        # PUT with a token is allowed (stored token is ''); this is an
        # Update, not a Create
        r = self.tc.put('{}/{}'.format(api, json_id),
                        headers={'Accept': 'application/json',
                                 'Content-Type': 'application/ld+json',
                                 'X-Access-Token': 'x'},
                        data=r.data)
        self.assertEqual(r.status_code, 200)
        updates = [a for a in self.as_items()
                   if a['type'] == 'Update' and
                   a['object'].get('@id') == canonical_id]
        self.assertEqual(len(updates), 1)

        del_resp = self._delete(json_id, token='x')
        self.assertEqual(del_resp.status_code, 200)
        deletes = [a for a in self.as_items()
                   if a['type'] == 'Delete' and
                   a['object'].get('@id') == canonical_id]
        self.assertEqual(len(deletes), 1)

    def test_spoofed_copy_of_victim_id_deletes_without_touching_victim(self):
        # Critical 2: posting a copy of a public curation's body under a
        # different id/token, then deleting that copy, must not produce a
        # Delete Activity for the *victim*'s @id.
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        status, victim = self.post_ld(load('curations/cur_p2.json'),
                                      token='foo')
        self.assertEqual(status, 201)

        copy_doc = {'@context': victim['@context'], '@id': victim['@id'],
                    '@type': 'sc:Manifest', 'label': 'copy'}
        r = self._post(json.dumps(copy_doc), 'application/ld+json',
                       token='evil')
        self.assertEqual(r.status_code, 201)
        copy_id = self._id_from_location(r)

        del_resp = self._delete(copy_id, token='evil')
        self.assertEqual(del_resp.status_code, 200)

        deletes = [a for a in self.as_items() if a['type'] == 'Delete']
        self.assertEqual(deletes, [])
        # the victim curation is still there and still undeleted
        get_resp = self.tc.get(
            '/{}/{}'.format(self.app.cfg.api_path(),
                            victim['@id'].rsplit('/', 1)[-1]),
            headers={'Accept': 'application/json'})
        self.assertEqual(get_resp.status_code, 200)

    def test_plain_json_copy_of_curation_body_deletes_without_delete_activity(
            self):
        # a plain-JSON (not ld+json) copy of a curation's body, carrying the
        # same @id, must not be treated as AS-eligible at all
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        status, victim = self.post_ld(load('curations/cur_p2.json'),
                                      token='foo')
        self.assertEqual(status, 201)

        r = self._post(json.dumps(victim), 'application/json', token='evil')
        self.assertEqual(r.status_code, 201)
        copy_id = self._id_from_location(r)

        del_resp = self._delete(copy_id, token='evil')
        self.assertEqual(del_resp.status_code, 200)
        self.assertEqual(
            [a for a in self.as_items() if a['type'] == 'Delete'], [])

    def test_patch_listed_on_external_id_p2_manifest_returns_200_no_as_change(
            self):
        # Important 3 (listed direction): a P2 sc:Manifest posted as
        # ld+json with its own external @id (not @id-rewritten, since only
        # Curations are in this deployment's id_rewrite_types) must not be
        # forced through the Curation code path when listed.
        api = '/{}'.format(self.app.cfg.api_path())
        man = {'@context': 'http://iiif.io/api/presentation/2/context.json',
               '@id': 'https://example.org/iiif/p2/manifest.json',
               '@type': 'sc:Manifest', 'label': 'm', 'sequences': []}
        r = self.tc.post(api, headers={'Accept': 'application/json',
                                       'Content-Type': 'application/ld+json',
                                       'X-Access-Token': 't',
                                       'X-Unlisted': 'true'},
                         data=json.dumps(man))
        self.assertEqual(r.status_code, 201)
        json_id = self._id_from_location(r)

        patch_resp = self._patch_unlisted(json_id, False)
        self.assertEqual(patch_resp.status_code, 200)
        self.assertEqual(patch_resp.get_json(force=True)['unlisted'], False)

        if self.as_serve:
            coll_resp = self.tc.get('/{}'.format(self.app.cfg.as_coll_url()),
                                    headers={'Accept': 'application/json'})
            if coll_resp.status_code == 200:
                self.assertEqual(self.as_items(), [])

    def test_patch_unlisted_on_external_id_p2_manifest_no_delete(self):
        # Important 3 (unlisted direction): the same document, patched to
        # unlisted, must not emit a Delete for its external @id.
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        api = '/{}'.format(self.app.cfg.api_path())
        man = {'@context': 'http://iiif.io/api/presentation/2/context.json',
               '@id': 'https://example.org/iiif/p2/manifest.json',
               '@type': 'sc:Manifest', 'label': 'm', 'sequences': []}
        r = self.tc.post(api, headers={'Accept': 'application/json',
                                       'Content-Type': 'application/ld+json',
                                       'X-Access-Token': 't'},
                         data=json.dumps(man))
        self.assertEqual(r.status_code, 201)
        json_id = self._id_from_location(r)

        # a curation goes into the AS so it's not trivially empty
        self.post_ld(load('curations/cur_p2.json'), token='other')

        patch_resp = self._patch_unlisted(json_id, True)
        self.assertEqual(patch_resp.status_code, 200)
        self.assertEqual(patch_resp.get_json(force=True)['unlisted'], True)

        deletes = [a for a in self.as_items() if a['type'] == 'Delete']
        self.assertEqual(deletes, [])


class P3Test(IiifTestBase):

    def test_post_p3_manifest_as_jsonld(self):
        status, body = self.post_ld(load('iiif/manifest_p3.json'))
        self.assertEqual(status, 201)
        self.assertEqual(body['type'], 'Manifest')
        self.assertEqual(body['id'],
                         'https://example.org/iiif/p3/manifest.json')

    def test_curation_referencing_p3_manifest(self):
        status, body = self.post_ld(load('curations/cur_p3.json'))
        self.assertEqual(status, 201)
        if not self.as_serve:
            return
        items = self.as_items()
        refs = [a for a in items if a['type'] == 'Reference']
        self.assertEqual(len(refs), 3)
        self.assertEqual({r['object']['within']['@id'] for r in refs},
                         {'https://example.org/iiif/p3/manifest.json'})

    def test_within_p3_style_object(self):
        status, body = self.post_ld(load('curations/cur_p3_within_id.json'))
        self.assertEqual(status, 201)
        if not self.as_serve:
            return
        offer = [a for a in self.as_items() if a['type'] == 'Offer'][0]
        self.assertEqual(offer['target']['@id'],
                         'https://example.org/iiif/p3/manifest.json')


class CurationIdlessMemberTest(IiifTestBase):

    def test_idless_member_yields_no_null_reference(self):
        status, _ = self.post_ld(load('curations/cur_p2_idless_member.json'))
        self.assertEqual(status, 201)
        if not self.as_serve:
            return
        items = self.as_items()
        refs = [a for a in items if a['type'] == 'Reference']
        # only the one member that has an @id produces a Reference
        self.assertEqual(len(refs), 1)
        for ref in refs:
            self.assertIsNotNone(ref['object'].get('@id'))


if __name__ == '__main__':
    unittest.main()
