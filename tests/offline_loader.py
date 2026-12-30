""" Tests must not touch the network: serve bundled JSON-LD contexts only.

    JSONkeeper installs a loader that can retrieve others in ``create_app``;
    call :func:`install` *after* it.
"""

from pyld import jsonld
from jsonkeeper.contexts import BUNDLED, document_loader


def _loader(url, options=None):
    if url.split('://', 1)[-1] not in BUNDLED:
        raise Exception('context not available offline: {}'.format(url))
    return document_loader()(url, options)


def install():
    jsonld.set_document_loader(_loader)
