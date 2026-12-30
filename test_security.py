""" Untrusted contexts, tokens and request sizes. """

import json
import socket
import threading
from unittest import mock

from pyld import jsonld

from jsonkeeper import contexts
from test_iiif import IiifTestBase as _Base
from test_iiif import load


class SecurityTest(_Base):

    def hdr(self, **extra):
        return dict({'Accept': 'application/json',
                     'Content-Type': 'application/ld+json',
                     'X-Access-Token': 'foo'}, **extra)

    def activity_types(self):
        return [a['type'] for a in self.as_items()
                if a['type'] in ('Create', 'Update', 'Delete')]

    def path(self, body):
        return body['@id'].split('localhost:5000', 1)[-1]

    def test_context_on_non_public_address_is_refused(self):
        srv = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(srv.close)
        received = []

        def run():
            try:
                conn, _ = srv.accept()
                conn.settimeout(2)
                received.append(conn.recv(100))
            except OSError:
                pass
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        jsonld.set_document_loader(contexts.document_loader())
        resp = self.tc.post('/api', headers=self.hdr(), data=json.dumps({
            '@context': 'http://127.0.0.1:{}/x'.format(srv.getsockname()[1]),
            '@id': 'http://example.org/', '@type': 'http://example.org/T'}))
        self.assertEqual(resp.status_code, 400)
        thread.join(5)
        self.assertEqual(received, [b''])

    def test_usual_contexts_need_no_network(self):
        jsonld.set_document_loader(contexts.document_loader())
        with mock.patch('requests.Session.send',
                        side_effect=AssertionError('network used')):
            for name in ('curations/cur_p2.json', 'iiif/manifest_p3.json'):
                self.assertEqual(self.post_ld(load(name))[0], 201)

    def test_access_tokens_are_not_logged(self):
        with mock.patch('jsonkeeper.subroutines.log') as log:
            self.post_ld(load('curations/cur_p2.json'), token='s3cr3t')
        text = ' '.join(str(c.args[0]) for c in log.call_args_list)
        self.assertIn('access token: free:sha256-', text)
        self.assertNotIn('s3cr3t', text)

    def test_free_token_can_not_pose_as_firebase_user(self):
        from jsonkeeper.models import JSON_document, db
        doc_id = '11111111-1111-4111-8111-111111111111'
        db.session.add(JSON_document(id=doc_id, access_token='frbs:uid',
                                     json_string='{}'))
        db.session.commit()
        resp = self.tc.delete('/api/' + doc_id, headers=self.hdr(
            **{'X-Access-Token': 'frbs:uid'}))
        self.assertEqual(resp.status_code, 403)

    def test_userdocs_with_invalid_firebase_token(self):
        self.app.cfg.cfg['use_firebase'] = True
        resp = self.tc.get('/api/userdocs',
                           headers={'X-Firebase-ID-Token': 'expired'})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.headers['Access-Control-Allow-Origin'], '*')

    def test_request_size_limit(self):
        self.app.config['MAX_CONTENT_LENGTH'] = 100
        resp = self.tc.post('/api', headers=self.hdr(),
                            data=json.dumps({'a': 'x' * 200}))
        self.assertEqual(resp.status_code, 413)

    def test_publishing_fails_visibly_if_context_unavailable(self):
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        resp = self.tc.post('/api', headers=self.hdr(**{'X-Unlisted': 'true'}),
                            data=json.dumps(load('curations/cur_p2.json')))
        status = self.path(resp.get_json(force=True)) + '/status'

        def publish():
            return self.tc.patch(status, headers=self.hdr(),
                                 data=json.dumps({'unlisted': False}))
        with mock.patch('jsonkeeper.subroutines.jsonld.expand',
                        side_effect=RuntimeError('down')):
            self.assertEqual(publish().status_code, 503)
        self.assertTrue(self.tc.get(status, headers=self.hdr()).get_json(
            force=True)['unlisted'])
        self.assertEqual(publish().status_code, 200)
        self.assertEqual(self.activity_types(), ['Create'])

    def test_curation_with_aliased_type(self):
        if not self.as_serve:
            self.skipTest('Activity Stream not served in this config')
        doc = load('curations/cur_p2.json')
        doc['@context'] = [
            'http://iiif.io/api/presentation/3/context.json',
            'http://codh.rois.ac.jp/iiif/curation/1/context.json']
        doc['type'] = doc.pop('@type')
        status, body = self.post_ld(doc)
        self.assertEqual(status, 201)
        path = self.path(body)
        self.assertEqual(self.tc.put(path, headers=self.hdr(), data=json.dumps(
            doc)).status_code, 200)
        self.assertEqual(self.tc.delete(
            path, headers=self.hdr()).status_code, 200)
        self.assertEqual(sorted(self.activity_types()),
                         ['Create', 'Delete', 'Update'])


del _Base
