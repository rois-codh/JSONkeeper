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


class SchemeToleranceTest(IiifTestBase):
    """ The public site's scheme (http/https) can change over its lifetime
        (server_url in config.ini) while a document's host, path and
        json_id stay the same. Legacy documents written before such a move
        may still carry their old-scheme @id forever (until next edited),
        and Activities already published about them keep using whatever
        scheme was current when they were published.
        doc_is_as_eligible/doc_is_in_as/is_in_actstr/find_as_ref_ids must
        tolerate an http<->https scheme mismatch for a document's OWN url,
        and nothing else (see jsonkeeper/subroutines.py
        canonical_doc_url_variants) -- in particular the spoofed-Delete
        protection (a copy of another document's body/@id) must still
        hold, and a same-json_id @id on a different host or path must
        still be rejected.

        These tests simulate "the site used to be http, and has since
        moved to https" by pointing cfg.serv_url() at https (so
        canonical_doc_url_variants(json_id)'s primary form is https, and
        the http form is the tolerated legacy variant), then seed legacy
        documents/Activities carrying the old http @id directly via the
        model, since the live API always writes the CURRENT scheme and so
        can't produce them.
    """

    def setUp(self):
        super().setUp()
        # simulate: the site used to be http, and has since moved to https
        self.app.cfg.cfg['server_url'] = 'https://localhost:5000'

    def _api(self):
        return '/{}'.format(self.app.cfg.api_path())

    def _seed_doc(self, json_id, body, unlisted=False, token='t'):
        from jsonkeeper.models import db, JSON_document
        access_token = 'free:{}'.format(token) if token else ''
        doc = JSON_document(id=json_id, access_token=access_token,
                            unlisted=unlisted, is_json_ld=True,
                            json_string=json.dumps(body))
        db.session.add(doc)
        db.session.commit()
        return doc

    def _seed_activity(self, builder_name, obj):
        from jsonkeeper.subroutines import (get_as_ordered_collection,
                                            get_new_as_ordered_collection_page)
        from jsonkeeper.models import db
        from util.activity_stream import ActivityBuilder
        with self.app.test_request_context():
            col = get_as_ordered_collection()
            page = get_new_as_ordered_collection_page()
            builder = getattr(ActivityBuilder, builder_name)
            page.add(builder(obj))
            col.add(page)
            db.session.commit()

    def _seed_create_activity(self, obj):
        self._seed_activity('build_create', obj)

    def _seed_update_activity(self, obj):
        self._seed_activity('build_update', obj)

    def _canonical_https_id(self, json_id):
        from jsonkeeper.subroutines import canonical_doc_url
        with self.app.test_request_context():
            return canonical_doc_url(json_id)

    def _curation_with_id(self, doc_id):
        src = load('curations/cur_p2.json')
        src['@id'] = doc_id
        for idx, ran in enumerate(src['selections']):
            ran['@id'] = '{}/range{}'.format(doc_id, idx + 1)
        return src

    def _legacy_curation(self, json_id):
        https_id = self._canonical_https_id(json_id)
        http_id = https_id.replace('https://', 'http://', 1)
        return self._curation_with_id(http_id), http_id

    def _delete(self, json_id, token='t'):
        headers = {'Accept': 'application/json'}
        if token:
            headers['X-Access-Token'] = token
        return self.tc.delete('{}/{}'.format(self._api(), json_id),
                              headers=headers)

    def _patch_unlisted(self, json_id, value, token='t'):
        headers = {'Accept': 'application/json',
                   'Content-Type': 'application/json',
                   'X-Access-Token': token}
        path = '{}/{}/status'.format(self._api(), json_id)
        return self.tc.patch(path, headers=headers,
                             data=json.dumps({'unlisted': value}))

    def test_legacy_http_curation_with_http_create_gets_matching_delete(self):
        # (a) a JSON-LD curation stored with the http:// form of its
        # canonical @id, with a Create in the AS using that same http @id
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        import uuid
        json_id = str(uuid.uuid4())
        cur, http_id = self._legacy_curation(json_id)
        self._seed_doc(json_id, cur)
        self._seed_create_activity({'@type': 'cr:Curation', '@id': http_id})

        del_resp = self._delete(json_id)
        self.assertEqual(del_resp.status_code, 200)

        deletes = [a for a in self.as_items() if a['type'] == 'Delete']
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0]['object']['@id'], http_id)

    def test_legacy_http_curation_unlisted_to_listed_emits_create(self):
        # (b) the same kind of doc, going from unlisted to listed, emits a
        # Create (using its stored, http, @id)
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        import uuid
        json_id = str(uuid.uuid4())
        cur, http_id = self._legacy_curation(json_id)
        self._seed_doc(json_id, cur, unlisted=True)

        patch_resp = self._patch_unlisted(json_id, False)
        self.assertEqual(patch_resp.status_code, 200)
        self.assertEqual(patch_resp.get_json(force=True)['unlisted'], False)

        creates = [a for a in self.as_items()
                   if a['type'] == 'Create' and
                   a['object'].get('@id') == http_id]
        self.assertEqual(len(creates), 1)

    def test_spoofed_copy_with_victim_http_or_https_id_emits_nothing(self):
        # (c) copying a victim's body under a different id/token, whether
        # the victim's @id is given in http or https form, must still not
        # produce any Delete Activity for the victim
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        status, victim = self.post_ld(load('curations/cur_p2.json'),
                                      token='foo')
        self.assertEqual(status, 201)
        victim_https_id = victim['@id']
        victim_http_id = victim_https_id.replace('https://', 'http://', 1)

        for n, victim_id in enumerate([victim_https_id, victim_http_id]):
            copy_doc = {'@context': victim['@context'], '@id': victim_id,
                        '@type': 'sc:Manifest', 'label': 'copy {}'.format(n)}
            r = self.tc.post(self._api(),
                             headers={'Accept': 'application/json',
                                      'Content-Type': 'application/ld+json',
                                      'X-Access-Token': 'evil{}'.format(n)},
                             data=json.dumps(copy_doc))
            self.assertEqual(r.status_code, 201)
            copy_id = r.headers['Location'].rsplit('/', 1)[-1]

            del_resp = self._delete(copy_id, token='evil{}'.format(n))
            self.assertEqual(del_resp.status_code, 200)

        deletes = [a for a in self.as_items() if a['type'] == 'Delete']
        self.assertEqual(deletes, [])

    def test_same_json_id_different_host_or_path_not_eligible(self):
        # (d) an @id with a different host or path but the same json_id
        # must not be treated as the document's own -- even if the AS
        # happens to carry a matching (wrong-host/path) Create
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        import uuid
        api = self.app.cfg.api_path()
        for wrong_host, wrong_path in [('evil.example.com', api),
                                       ('localhost:5000', 'other-path')]:
            json_id = str(uuid.uuid4())
            wrong_id = 'https://{}/{}/{}'.format(wrong_host, wrong_path,
                                                 json_id)
            cur, _ = self._legacy_curation(json_id)
            cur['@id'] = wrong_id
            for idx, ran in enumerate(cur['selections']):
                ran['@id'] = '{}/range{}'.format(wrong_id, idx + 1)
            self._seed_doc(json_id, cur)
            self._seed_create_activity({'@type': 'cr:Curation',
                                        '@id': wrong_id})

            del_resp = self._delete(json_id)
            self.assertEqual(del_resp.status_code, 200)

        deletes = [a for a in self.as_items() if a['type'] == 'Delete']
        self.assertEqual(deletes, [])

    def test_delete_emits_a_delete_for_every_as_form_of_the_id(self):
        # (e) the AS is append-only: an old http Create can be followed by
        # a newer https Update for the same document (e.g. it was PUT after
        # the site moved to https, which rewrites the *stored* @id to
        # https, while the earlier Create still says http). DELETE must
        # emit one Delete per distinct form the AS actually used -- not
        # just the one matching the current stored @id -- since crawlers
        # key rows by the exact @id they fetched and match Deletes exactly.
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        import uuid
        json_id = str(uuid.uuid4())
        https_id = self._canonical_https_id(json_id)
        http_id = https_id.replace('https://', 'http://', 1)

        # stored @id is the CURRENT (https) form, as if re-PUT after the
        # site moved
        self._seed_doc(json_id, self._curation_with_id(https_id))
        # the AS still has the old http Create plus a newer https Update
        self._seed_create_activity({'@type': 'cr:Curation', '@id': http_id})
        self._seed_update_activity({'@type': 'cr:Curation',
                                    '@id': https_id})

        del_resp = self._delete(json_id)
        self.assertEqual(del_resp.status_code, 200)

        deletes = [a for a in self.as_items() if a['type'] == 'Delete']
        delete_ids = [d['object']['@id'] for d in deletes]
        self.assertEqual(sorted(delete_ids), sorted([http_id, https_id]))
        # exactly one Delete per form, no duplicates
        self.assertEqual(len(delete_ids), len(set(delete_ids)))

    def test_patch_unlisted_emits_a_delete_for_every_as_form_of_the_id(self):
        # (f) same as (e), but via PATCH .../status {"unlisted": true}
        # instead of DELETE
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        import uuid
        json_id = str(uuid.uuid4())
        https_id = self._canonical_https_id(json_id)
        http_id = https_id.replace('https://', 'http://', 1)

        self._seed_doc(json_id, self._curation_with_id(https_id))
        self._seed_create_activity({'@type': 'cr:Curation', '@id': http_id})
        self._seed_update_activity({'@type': 'cr:Curation',
                                    '@id': https_id})

        patch_resp = self._patch_unlisted(json_id, True)
        self.assertEqual(patch_resp.status_code, 200)
        self.assertEqual(patch_resp.get_json(force=True)['unlisted'], True)

        deletes = [a for a in self.as_items() if a['type'] == 'Delete']
        delete_ids = [d['object']['@id'] for d in deletes]
        self.assertEqual(sorted(delete_ids), sorted([http_id, https_id]))
        self.assertEqual(len(delete_ids), len(set(delete_ids)))


if __name__ == '__main__':
    unittest.main()
