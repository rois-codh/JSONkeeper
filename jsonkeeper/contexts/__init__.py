""" JSON-LD contexts.

    The usual (versioned, immutable) contexts are bundled, so storing a
    document neither depends on nor waits for the sites hosting them. Others
    are retrieved. As anyone can post a document naming any URL as its
    context, that is limited to publicly routable addresses, a few seconds
    and a few megabytes.
"""

import ipaddress
import json
import pathlib
import time
import requests
from pyld.documentloader.requests import RequestsDocumentLoader
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

TIMEOUT = 7             # seconds to connect / between received bytes
MAX_SECONDS = 20        # for a whole response body
MAX_BYTES = 5 * 1024 * 1024

DIR = pathlib.Path(__file__).resolve().parent
BUNDLED = {
    'iiif.io/api/presentation/2/context.json': 'presentation2.json',
    'iiif.io/api/presentation/3/context.json': 'presentation3.json',
    'codh.rois.ac.jp/iiif/curation/1/context.json': 'curation1.json',
    'www.w3.org/ns/activitystreams': 'activitystreams.json',
    # The P3 context declares scoped @context values (AnnotationCollection,
    # ImageService3, AuthCookieService1, search services, ...) that PyLD
    # resolves while processing the P3 context itself, even for terms unused
    # by a given document.
    'iiif.io/api/image/1/context.json': 'image1.json',
    'iiif.io/api/image/2/context.json': 'image2.json',
    'iiif.io/api/image/3/context.json': 'image3.json',
    'iiif.io/api/search/1/context.json': 'search1.json',
    'iiif.io/api/auth/1/context.json': 'auth1.json',
    'iiif.io/api/registry/selectors/context.json': 'selectors.json',
    'www.w3.org/ns/anno.jsonld': 'anno.json',
}


class BlockedAddress(Exception):
    """ The host is not publicly routable. """


def _check_peer(sock):
    # Checked on the connected socket, before anything is sent, so neither
    # redirects nor DNS answers that change between lookups get around it.
    addr = ipaddress.ip_address(sock.getpeername()[0].split('%')[0])
    addr = getattr(addr, 'ipv4_mapped', None) or addr
    if not addr.is_global or addr.is_multicast:
        sock.close()
        raise BlockedAddress(
            'refusing to connect to non-public address {}'.format(addr))
    return sock


class _PublicHTTPConnection(HTTPConnection):
    def _new_conn(self):
        return _check_peer(super()._new_conn())


class _PublicHTTPSConnection(HTTPSConnection):
    def _new_conn(self):
        return _check_peer(super()._new_conn())


class _PublicHTTPPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class PublicOnlyAdapter(HTTPAdapter):
    """ Does not apply to requests sent through a configured HTTP proxy. """

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            'http': _PublicHTTPPool, 'https': _PublicHTTPSPool}


class LimitedSession(requests.Session):

    def __init__(self, public_only=True):
        super().__init__()
        self.max_redirects = 5
        if public_only:
            self.mount('http://', PublicOnlyAdapter())
            self.mount('https://', PublicOnlyAdapter())

    def get(self, url, **kwargs):
        deadline = time.monotonic() + MAX_SECONDS
        with super().get(url, stream=True, timeout=TIMEOUT, **kwargs) as resp:
            resp.raise_for_status()
            body = bytearray()
            for chunk in resp.iter_content(65536):
                body += chunk
                if len(body) > MAX_BYTES or time.monotonic() > deadline:
                    raise ValueError('context too large or too slow')
            resp._content = bytes(body)
        return resp


def document_loader(public_only=True):
    """ Return a document loader for pyld. """

    remote = RequestsDocumentLoader(session=LimitedSession(public_only))

    def load(url, options=None):
        name = BUNDLED.get(url.split('://', 1)[-1])
        if name is None:
            return remote(url, options)
        return {'contentType': 'application/ld+json', 'contextUrl': None,
                'documentUrl': url,
                'document': json.loads((DIR / name).read_text('utf-8'))}

    return load
