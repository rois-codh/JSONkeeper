""" An offline PyLD document loader serving the JSON-LD context files
    committed under ``tests/contexts/``.

    Tests must not touch the network (see global-constraints.md). JSONkeeper
    itself installs a networked ``jsonld.requests_document_loader`` in
    ``create_app`` (jsonkeeper/__init__.py); call :func:`install` *after*
    ``create_app`` in test setup to replace it with this offline loader.

    Compatible with both PyLD 1.x, which calls the loader as ``loader(url)``,
    and PyLD 2.x, which calls it as ``loader(url, options)``.
"""

import json
import pathlib

from pyld import jsonld

CTX = pathlib.Path(__file__).resolve().parent / 'contexts'
URL_MAP = {
    'iiif.io/api/presentation/2/context.json': 'presentation2.json',
    'iiif.io/api/presentation/3/context.json': 'presentation3.json',
    'codh.rois.ac.jp/iiif/curation/1/context.json': 'curation1.json',
    'www.w3.org/ns/activitystreams': 'activitystreams.json',
    # The P3 context (presentation3.json) declares scoped @context values
    # (e.g. for AnnotationCollection, ImageService3, AuthCookieService1,
    # search services, ...) that PyLD resolves while processing the P3
    # context itself, even for terms unused by a given document. These are
    # only exercised when a P3-context document (e.g. manifest_p3.json) is
    # expanded -- not by the P2 curation tests in this file -- but are
    # included so the loader supports full offline P3 expansion too.
    'iiif.io/api/image/1/context.json': 'image1.json',
    'iiif.io/api/image/2/context.json': 'image2.json',
    'iiif.io/api/image/3/context.json': 'image3.json',
    'iiif.io/api/search/1/context.json': 'search1.json',
    'iiif.io/api/auth/1/context.json': 'auth1.json',
    'iiif.io/api/registry/selectors/context.json': 'selectors.json',
    'www.w3.org/ns/anno.jsonld': 'anno.json',
}


def _loader(url, options=None):
    key = url.split('://', 1)[-1]
    if key not in URL_MAP:
        raise Exception('context not available offline: {}'.format(url))
    doc = json.loads((CTX / URL_MAP[key]).read_text())
    return {'contextUrl': None, 'documentUrl': url, 'document': doc}


def install():
    jsonld.set_document_loader(_loader)
