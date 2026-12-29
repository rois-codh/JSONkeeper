import datetime
import hashlib
import json
import re
import uuid
from collections import OrderedDict
from flask import abort, current_app, Response, url_for
from firebase_admin import auth as firebase_auth
from util.iiif import Curation
from jsonkeeper.models import db, JSON_document
from pyld import jsonld


def log(msg):
    """ Write a log message to the log file
    """

    timestamp = str(datetime.datetime.now()).split('.')[0]
    fn = current_app.cfg.log_file()
    # make /dev/stdout usable as log file
    # https://www.bugs.python.org/issue27805
    # side note: stat.S_ISCHR(os.stat(fn).st_mode) doesn't seem to work for
    #            an alpine linux docker container running JSONkeeper with
    #            gunicorn although manually executing it on a python shell
    #            in the container works
    if fn == '/dev/stdout':
        mode = 'w'
    else:
        mode = 'a'
    with open(fn, mode) as f:
        f.write('[{}]   {}\n'.format(timestamp, msg))


# ASOrderedCollectionPage uses log function from above, therefore the wierd
# import
from util.activity_stream import (ASOrderedCollection, ASOrderedCollectionPage,
                                  ActivityBuilder)


def acceptable_accept_mime_type(request):
    """ Given a request, assess whether or not a mime type that is accepted by
        the client can be returned.

        For most requests, Werkzeug's request.accept_mimetypes.accept_json is
        sufficient. But in case of POST and PUT requests we also need to allow
        clients that only accept 'application/ld+json' when the request's
        content is 'application/ld+json'.
    """

    if request.method in ['POST', 'PUT'] and \
            request.headers.get('Content-Type') == 'application/ld+json':
        return ('application/ld+json' in request.accept_mimetypes or
                'application/json' in request.accept_mimetypes)
    else:
        return request.accept_mimetypes.accept_json


def acceptable_content_type(request):
    """ Given a request, assess whether or not the content type is acceptable.

        We allow 'application/json' as well as any content type in the form of
        'application/<something>+json'.where <something> is a string of one or
        more characters that can be anything except for the forward slash "/".
    """

    patt = re.compile(r'^application/([^/]+\+)?json$')
    if patt.match(request.headers.get('Content-Type')):
        return True
    return False


def canonical_doc_url(json_id):
    """ Return this JSONkeeper instance's own canonical, server-assigned URL
        for the document identified by json_id.

        This is the only source of truth used to decide Activity Stream
        membership (see is_in_actstr / doc_is_as_eligible / doc_is_in_as).
        It is deliberately never read out of a document's own stored body:
        a client fully controls that body and could set an @id to any
        value, including another document's canonical URL.
    """

    return '{}{}'.format(current_app.cfg.serv_url(),
                         url_for('jk.api_json_id', json_id=json_id))


def canonical_doc_url_variants(json_id):
    """ Return the set of URLs that count as the document identified by
        json_id's OWN canonical URL: canonical_doc_url(json_id), plus the
        same URL with only its scheme swapped between http and https.

        This JSONkeeper instance's public site can move between http and
        https over its lifetime (server_url in config.ini changes) while
        everything else about a document's URL -- host, path, json_id --
        stays the same. A document written before such a move (and any
        Activity already published about it) may still carry the @id it was
        given under the OLD scheme; without this, such a perfectly
        legitimate, never-since-touched document would stop being
        recognised as its own canonical self the moment the site's scheme
        changes.

        Nothing else about the URL is relaxed: only the scheme is swapped,
        never the host, path or json_id, so this can never be used to match
        a *different* document (e.g. one with another json_id, or served
        from another host) -- see doc_is_as_eligible, which is what actually
        enforces "own" here.
    """

    canonical = canonical_doc_url(json_id)
    variants = {canonical}
    if canonical.startswith('http://'):
        variants.add('https://' + canonical[len('http://'):])
    elif canonical.startswith('https://'):
        variants.add('http://' + canonical[len('https://'):])
    return variants


def expand_root_types(json_string):
    """ Expand json_string as JSON-LD and return its root element's @type as
        a list of full IRIs (mirrors the expansion handle_incoming_json_ld
        performs on the way in). Raises if it can't be expanded, e.g. because
        a context can't be retrieved.
    """

    root_elem = json.loads(json_string, object_pairs_hook=OrderedDict)
    expanded = jsonld.expand(root_elem)
    return expanded[0]['@type']


def root_type(json_dict):
    """ Type of a JSON-LD root element. (Contexts, like the one of IIIF
        Presentation 3, can alias @type as type.)
    """

    return json_dict.get('@type') or json_dict.get('type')


def describe_access_token(access_token):
    """ Return a description of an access token that is fit for log files: it
        shows which entries belong to the same token, but not the token.
    """

    if not access_token:
        return 'none'
    return '{}:sha256-{}'.format(
        access_token.split(':', 1)[0],
        hashlib.sha256(access_token.encode('utf-8')).hexdigest()[:12])


def get_new_as_ordered_collection_page():
    """ Return a Activity Stream OrderedCollectionPage.
    """

    page_store_id = '{}{}'.format(current_app.cfg.as_pg_store_pref(),
                                  uuid.uuid4())
    page_ld_id = '{}{}'.format(current_app.cfg.serv_url(),
                               url_for('jk.api_json_id',
                                       json_id=page_store_id))
    page = ASOrderedCollectionPage(page_ld_id, page_store_id)
    return page


def get_as_ordered_collection():
    """ Return the Activity Stream OrderedCollection. If it doesn't exist yet,
        create it.
    """

    coll_json = get_actstr_collection()
    col_ld_id = '{}{}'.format(current_app.cfg.serv_url(),
                              url_for('jk.activity_stream_collection'))
    if coll_json:
        page_docs = get_actstr_collection_pages()

        col = ASOrderedCollection(None, current_app.cfg.as_coll_store_id())
        col.restore_from_json(coll_json, page_docs)
    else:
        col = ASOrderedCollection(col_ld_id,
                                  current_app.cfg.as_coll_store_id())
    return col


def update_activity_stream_create(json_string, json_id, root_elem_types):
    """ If configured, generate Activities for the creation of the given
        JSON-LD document.
    """

    if not current_app.cfg.serve_as() or \
       len(set(root_elem_types).intersection(set(current_app.cfg.as_types())
                                             )) == 0:
        return

    col = get_as_ordered_collection()
    page = get_new_as_ordered_collection_page()

    cur_type = 'http://codh.rois.ac.jp/iiif/curation/1#Curation'
    if cur_type not in root_elem_types:
        # Create
        json_dict = json.loads(json_string)
        create = ActivityBuilder.build_create({'@id': json_dict['@id'],
                                               '@type': root_type(json_dict)})
        page.add(create)
    else:
        # Special hardcoded custom behaviour for Curations here :F
        # ↓ FIXME: @context assumptions (prefixes)
        cur = Curation(None)
        cur.from_json(json_string)
        typed_cur = {'@type': 'cr:Curation', '@id': cur.get_id()}
        # Create
        create = ActivityBuilder.build_create(typed_cur)
        page.add(create)
        # Reference
        ran_lst, ran_dic = cur.get_range_summary()
        for mid, cid in cur.get_all_canvases(ran_dic):
            typed_canvas = {'@type': 'sc:Canvas',
                            '@id': cid,
                            'within': {'@type': 'sc:Manifest',
                                       '@id': mid
                                      }
                           }
            ref = ActivityBuilder.build_reference(typed_cur, typed_canvas)
            page.add(ref)
        # Offerings
        for dic in ran_lst:
            ran_id = dic.get('ran')
            man_id = dic.get('man')
            typed_ran = {'@type': 'sc:Range', '@id': ran_id}
            typed_man = {'@type': 'sc:Manifest', '@id': man_id}
            off = ActivityBuilder.build_offer(typed_cur, typed_ran, typed_man)
            page.add(off)

    col.add(page)
    db.session.commit()


def update_activity_stream_update(json_string, json_id, root_elem_types):
    """ If configured, generate Activities for the update of the given JSON-LD
        document.
    """

    if not current_app.cfg.serve_as() or \
       len(set(root_elem_types).intersection(set(current_app.cfg.as_types())
                                             )) == 0:
        return

    col = get_as_ordered_collection()
    page = get_new_as_ordered_collection_page()

    # Update
    json_dict = json.loads(json_string)
    update = ActivityBuilder.build_update({'@id': json_dict['@id'],
                                           '@type': root_type(json_dict)})
    page.add(update)

    col.add(page)
    db.session.commit()


def update_activity_stream_delete(json_string, json_id, object_ids=None):
    """ If configured, generate Activities for the update of the given JSON-LD
        document.

        object_ids, if given, is a list of @id strings to each build a
        separate Delete Activity for, instead of a single one taken from
        json_string's own body (see find_as_ref_ids). The Activity Stream is
        append-only -- Activities already published about a document are
        never rewritten -- so crawlers may already know this document under
        more than one @id that no longer matches what's currently stored
        for it (e.g. an old Create published before a site's URL scheme
        changed, see canonical_doc_url_variants, followed by a newer Update
        published after). Crawlers key their rows by the fetched document's
        own @id and match a Delete's object.@id *exactly*, so emitting one
        Delete per distinct form the AS actually used -- built the same way
        (@id/@type) as any other Delete, so crawlers' own de-duplication
        against previously seen Activities still applies per form -- lets
        them drop every row for this document, not just the newest form's.
    """

    if not current_app.cfg.serve_as():
        return

    col = get_as_ordered_collection()
    page = get_new_as_ordered_collection_page()

    # Delete
    json_dict = json.loads(json_string)
    doc_ids = object_ids if object_ids else [json_dict['@id']]
    for doc_id in doc_ids:
        update = ActivityBuilder.build_delete({'@id': doc_id,
                                               '@type': root_type(json_dict)})
        page.add(update)

    col.add(page)
    db.session.commit()


def handle_incoming_json_ld(json_string, json_id):
    """ If configured, rewrite root level JSON-LD @ids.

        (Special treatment for sc:Range atm -- generalize later if possible.)
    """

    # check JSON-LD validity
    try:
        root_elem = json.loads(json_string, object_pairs_hook=OrderedDict)
        # https://json-ld.org/spec/latest/json-ld-api/#expansion-algorithms
        expanded = jsonld.expand(root_elem)
    except:
        return abort(400, 'No valid JSON-LD provided (this can be due to a con'
                          'text that can not be resolved).')

    # rewrite @ids
    root_elem_types = []
    id_change = False
    if current_app.cfg.id_rewr():
        root_elem_types = expanded[0]['@type']
        if len(set(root_elem_types
                   ).intersection(set(current_app.cfg.id_types()))) > 0:
            root_elem['@id'] = canonical_doc_url(json_id)

            # Special hardcoded custom behaviour for Curations here :F
            new_ranges = []
            if 'http://codh.rois.ac.jp/iiif/curation/1#Curation' in \
               root_elem_types:
                for idx, ran in enumerate(root_elem['selections']):
                    ran['@id'] = '{}/range{}'.format(root_elem['@id'], idx+1)
                    new_ranges.append(ran)
                root_elem['selections'] = new_ranges

            json_string = json.dumps(root_elem)
            id_change = True

    return json_string, id_change, root_elem_types


def _write_json__request_wrapper(request, given_id, access_token, unlisted):
    """ 1. do request specific things
        2. call _write_json__request_independent
        3. do response specific things
    """

    # 1. do request specific things
    json_bytes = request.data
    try:
        json_string = json_bytes.decode('utf-8')
        json.loads(json_string)
    except:
        return abort(400, 'No valid JSON provided.')

    if given_id is None:
        json_id = str(uuid.uuid4())
    else:
        json_id = given_id

    is_new_document = not bool(given_id)

    if is_new_document:
        # in case of a new docuemnt we listen to the user concerning the
        # content type
        is_json_ld = False
        if request.headers.get('Content-Type') == 'application/ld+json':
            is_json_ld = True
    else:
        # is case of a stored document we ignore the user and go with what they
        # told us when they posted it (no baksies when it comes to plain JSON
        # or JSON-LD)
        json_doc = get_JSON_doc_by_ID(json_id)
        is_json_ld = json_doc.is_json_ld

    # 2. call _write_json__request_independent
    json_string = _write_json__request_independent(json_string, json_id,
                                                   access_token, unlisted,
                                                   is_new_document, is_json_ld)

    # 3. do response specific things
    resp = Response(json_string)
    if given_id is None:
        resp.headers['Location'] = canonical_doc_url(json_id)
    resp.headers['Content-Type'] = request.headers.get('Content-Type')

    return resp


def _write_json__request_independent(json_string, json_id, access_token,
                                     unlisted, is_new_document, is_json_ld):
    """ Get JSON or JSON-LD and save it to DB.`
    """

    id_change = False
    # If we get JSON-LD, examine it and remember if any documents with
    # resolvable @id (for which we might want to generate new Activities in our
    # Activity Stream) will be saved. After saving, update the AS.
    if is_json_ld:
        json_string, id_change, root_elem_types = \
                                  handle_incoming_json_ld(json_string, json_id)

    if is_new_document:
        # If this is a new JSON document we need to create a database record
        json_doc = JSON_document(id=json_id,
                                 access_token=access_token,
                                 unlisted=unlisted,
                                 is_json_ld=is_json_ld,
                                 json_string=json_string)
        db.session.add(json_doc)
        db.session.commit()
    else:
        # For existing documents we need to update the database record
        json_doc = get_JSON_doc_by_ID(json_id)
        json_doc.json_string = json_string
        db.session.commit()

    log('posted/put document:')
    log('    is JSON-LD: {}'.format(is_json_ld))
    log('    received/has a dereferencable @id: {}'.format(id_change))
    log('    is unlisted: {}'.format(unlisted))
    log('    access token: {}'.format(describe_access_token(access_token)))
    if is_json_ld and \
            is_new_document and \
            id_change and \
            not unlisted and \
            access_token != '':
        # We got JSON-LD and gave it a resolvable id. Furthermore it's neither
        # unlisted nor posted without access restriction. Depending on the
        # config we might want to add some Activities to our AS.
        update_activity_stream_create(json_string, json_id, root_elem_types)
    elif is_json_ld and \
            not is_new_document and \
            not unlisted and \
            access_token != '':
        # We got JSON-LD with a PUT request (not a new document), so we might
        # want to add an Update activity to our AS.
        update_activity_stream_update(json_string, json_id, root_elem_types)

    return json_string


def write_json(request, given_id, access_token, unlisted):
    """ Write JSON contents from request to DB. Used for POST requests (new
        document) and PUT requests (update document). Dealing with access
        tokens (given or not in case of POST, correct or not in case of PUT)
        should happen *before* this method is called.

        If the parameter `given_id` is set the corresponding JSON document is
        expected to already exist.

        This function calls _write_json__request_wrapper which in turn calls
        _write_json__request_independent.
    """

    return _write_json__request_wrapper(request, given_id, access_token,
                                        unlisted)


def patch_metadata(request, json_id):
    """ Partially update the metadata associated with a JSON document.
    """

    json_bytes = request.data
    try:
        json_string = json_bytes.decode('utf-8')
        json_dict = json.loads(json_string)
    except:
        return abort(400, 'No valid JSON provided.')

    if 'unlisted' in json_dict and json_dict['unlisted'] in [True, False]:
        json_doc = get_JSON_doc_by_ID(json_id)
        if json_dict['unlisted'] == False:
            if json_doc.unlisted == True and \
                    current_app.cfg.serve_as() and \
                    doc_is_as_eligible(json_id, json_doc):
                # retrospectively set to public, need to create a Create
                # Activity to make the document visible to crawlers.
                # Only attempted for documents that are actually AS-eligible
                # (JSON-LD, with a canonical @id -- see doc_is_as_eligible);
                # update_activity_stream_create itself still decides, from
                # this document's *real* expanded types, whether its type is
                # one that generates Activities at all (e.g. a Curation) --
                # we don't fake that with the configured AS types like
                # before, since that forced every eligible document through
                # the Curation code path regardless of its actual type.
                try:
                    real_types = expand_root_types(json_doc.json_string)
                except Exception as e:
                    log('could not expand {}: {}: {}'.format(
                        json_id, type(e).__name__, e))
                    return abort(503, ('The document\'s JSON-LD context can cu'
                                       'rrently not be resolved. The document '
                                       'is still unlisted.'))
                update_activity_stream_create(json_doc.json_string,
                                              json_doc.id, real_types)
            json_doc.unlisted = False
        elif json_dict['unlisted'] == True:
            if json_doc.unlisted == False and \
                    current_app.cfg.serve_as() and \
                    doc_is_as_eligible(json_id, json_doc):
                # retrospectively set to unlisted, need to create Delete
                # Activities and hope that crawlers believe us. Only
                # attempted when the document is genuinely referenced in
                # the AS (see find_as_ref_ids) -- not merely AS-eligible --
                # so we never build a Delete for a document that was never
                # Created (or Updated) in the first place; and, since more
                # than one distinct @id form may be referenced (e.g. an old
                # Create plus a newer Update straddling a site URL scheme
                # change -- see canonical_doc_url_variants), we emit one
                # Delete per form the AS actually used, not just one.
                as_ref_ids = find_as_ref_ids(json_id)
                if as_ref_ids:
                    update_activity_stream_delete(json_doc.json_string,
                                                  json_doc.id, as_ref_ids)
            json_doc.unlisted = True
        db.session.commit()
        return Response(json.dumps(get_JSON_metadata_by_ID(json_id)))
    else:
        return abort(400, 'No appropriate update values provided.')


def CORS_preflight_response(request):
    """ Create a response for CORS preflight requests.
    """

    resp = Response('')
    resp.headers['Access-Control-Allow-Origin'] = '*'
    resp.headers['Access-Control-Allow-Methods'] = ('GET,POST,DELETE,OPTIONS,'
                                                    'PUT,PATCH')
    # ↓ what will actually be available via Access-Control-Expose-Headers
    allowed_headers = 'Content-Type,Access-Control-Allow-Origin,Location'
    # ↓ if they ask for something specific we just "comply" to make CORS work
    if 'Access-Control-Request-Headers' in request.headers:
        allowed_headers = request.headers.get('Access-Control-Request-Headers')
    resp.headers['Access-Control-Allow-Headers'] = allowed_headers

    return resp, 200


def add_CORS_headers(resp):
    """ Add CORS headers to a response. This is done even for non CORS requests
        to keep the code simple and because it doesn't hurt non CORS requests).
        This method should, however, not be called for CORS preflight requests
        because they need special treatment.
    """

    if type(resp) is str:
        resp = Response(resp)
    resp.headers['Access-Control-Allow-Origin'] = '*'
    resp.headers['Access-Control-Max-Age'] = '600'
    resp.headers['Access-Control-Expose-Headers'] = ('Content-Type,Access-Cont'
                                                     'rol-Allow-Origin,Locatio'
                                                     'n')

    return resp


def get_unlisted_setting(request):
    """ Given a request object, return the resulting `unlisted` setting.
        - True if set to "true"
        - False if set to false nor not set at all
    """

    if 'X-Unlisted' in request.headers and \
            request.headers.get('X-Unlisted') == 'true':
        return True
    return False


def get_access_token(request):
    """ Given a request object, return the resulting access token. This can be:
        - a Firebase uid
        - a freely chosen access token (managed by the client)
        - '' (empty string) in case no access token is provided
        - False in case a Firebase ID token could not be verified
    """

    frbs_prefix = current_app.cfg.access_token_frbs_prefix()
    free_prefix = current_app.cfg.access_token_free_prefix()

    if current_app.cfg.use_frbs() and 'X-Firebase-ID-Token' in request.headers:
        id_token = request.headers.get('X-Firebase-ID-Token')
        try:
            decoded_token = firebase_auth.verify_id_token(id_token)
            uid = decoded_token['uid']
            access_token = '{}{}'.format(frbs_prefix, uid)
        except Exception as e:
            log('Firebase verify_id_token failed: {}: {}'.format(
                type(e).__name__, e))
            access_token = False
    elif 'X-Access-Token' in request.headers:
        access_token = '{}{}'.format(free_prefix,
                                     request.headers.get('X-Access-Token'))
    else:
        access_token = ''
    return access_token


def get_JSON_doc_by_ID(json_id):
    return JSON_document.query.filter_by(id=json_id).first()


def get_JSON_string_by_ID(json_id):
    json_string = None

    json_doc = get_JSON_doc_by_ID(json_id)
    if json_doc:
        json_string = json_doc.json_string

    return json_string


def get_JSON_metadata_by_ID(json_id):
    """ Return a digest of the JSON documents metadata or None if the document
        does not exist.

        NOTE: this function returns the "outside" representation of an access
              token (i.e. without the cfg.access_token_frXX_prefix() used for
              DB storage) and therefore CAN NOT be used to check against the
              return value of get_access_token(request).
    """

    metadata = None
    json_doc = get_JSON_doc_by_ID(json_id)
    if json_doc:
        metadata = _get_JSON_metadata_from_doc(json_doc)
    return metadata


def _get_JSON_metadata_from_doc(json_doc):
    """ Internal method that is used for status requests and the userdocs
        endpoint. Returns a digest of the JSON documents metadata.
    """

    frbs_prefix = current_app.cfg.access_token_frbs_prefix()
    free_prefix = current_app.cfg.access_token_free_prefix()
    metadata = OrderedDict()
    metadata['id'] = json_doc.id
    if frbs_prefix in json_doc.access_token and \
            json_doc.access_token.index(frbs_prefix) == 0:
        cut = len(frbs_prefix)
        metadata['access_token'] = json_doc.access_token[cut:]
    elif free_prefix in json_doc.access_token and \
            json_doc.access_token.index(free_prefix) == 0:
        cut = len(free_prefix)
        metadata['access_token'] = json_doc.access_token[cut:]
    else:
        metadata['access_token'] = json_doc.access_token
    metadata['unlisted'] = bool(json_doc.unlisted)
    metadata['created_at'] = json_doc.created_at.isoformat()
    if json_doc.updated_at:
        metadata['updated_at'] = json_doc.updated_at.isoformat()
    else:
        metadata['updated_at'] = json_doc.updated_at

    return metadata


def get_actstr_collection_pages():
    query_patt = '{}%'.format(current_app.cfg.as_pg_store_pref())
    return JSON_document.query.filter(JSON_document.id.like(query_patt)).all()


def get_actstr_collection():
    return get_JSON_string_by_ID(current_app.cfg.as_coll_store_id())


def handle_post_request(request):
    """ Handle request with the purpose of storing a new JSON document.
    """

    access_token = get_access_token(request)
    unlisted = get_unlisted_setting(request)
    if access_token is False:
        return abort(403, 'Firebase ID token could not be verified.')

    resp = write_json(request, None, access_token, unlisted)

    return add_CORS_headers(resp), 201


def handle_get_request(request, json_id):
    """ Handle request with the purpose of retrieving a JSON document.
    """

    json_string = get_JSON_string_by_ID(json_id)

    if json_string:
        resp = Response(json_string)
        resp.headers['Content-Type'] = 'application/json'
        return add_CORS_headers(resp), 200
    else:
        return abort(404, 'JSON document with ID {} not found'.format(json_id))


def handle_put_request(request, json_id):
    """ Handle request with the purpose of updating a JSON document.
    """

    json_string = get_JSON_string_by_ID(json_id)

    if json_string:
        access_token = get_access_token(request)
        if access_token is False:
            return abort(403, 'Firebase ID token could not be verified.')
        json_doc = get_JSON_doc_by_ID(json_id)
        unlisted = json_doc.unlisted
        if json_doc.access_token == access_token or \
                json_doc.access_token == '':
            resp = write_json(request, json_id, access_token, unlisted)
            return add_CORS_headers(resp), 200
        else:
            return abort(403, 'X-Access-Token header value not correct.')
    else:
        return abort(404, 'JSON document with ID {} not found'.format(json_id))


def handle_delete_request(request, json_id):
    """ Handle request with the purpose of deleting a JSON document.
    """

    json_string = get_JSON_string_by_ID(json_id)

    if json_string:
        access_token = get_access_token(request)
        if access_token is False:
            return abort(403, 'Firebase ID token could not be verified.')
        json_doc = get_JSON_doc_by_ID(json_id)
        if json_doc.access_token == access_token or \
                json_doc.access_token == '':
            # Decide Activity Stream membership *before* deleting, and by
            # this document's own canonical id only (never by an @id read
            # out of its body -- see doc_is_as_eligible). If it's genuinely
            # referenced, remember every distinct @id form the AS already
            # used for it (see find_as_ref_ids) so each Delete matches what
            # crawlers actually indexed.
            as_ref_ids = []
            if current_app.cfg.serve_as() and \
                    doc_is_as_eligible(json_id, json_doc):
                as_ref_ids = find_as_ref_ids(json_id)
            # DB
            db.session.delete(json_doc)
            db.session.commit()
            # Activity Stream
            if as_ref_ids:
                update_activity_stream_delete(json_string, json_id,
                                              as_ref_ids)
            # Response
            resp = Response('')
            return add_CORS_headers(resp), 200
        else:
            return abort(403, ('X-Access-Token header value not correct or acc'
                               'ess token header not present at all.'))
    else:
        return abort(404, 'JSON document with ID {} not found'.format(json_id))


def handle_doc_status_request(request, json_id):
    """ Handle requests with the purpose of retrieving or partually updating
        metadata about a JSON document.
    """

    json_doc = get_JSON_doc_by_ID(json_id)
    if json_doc:
        access_token = get_access_token(request)
        if access_token is False:
            return abort(403, 'Firebase ID token could not be verified.')
        if json_doc.access_token == access_token or \
                json_doc.access_token == '':
            if request.method == 'GET':
                resp = Response(json.dumps(get_JSON_metadata_by_ID(json_id)))
                resp.headers['Content-Type'] = 'application/json'
                return add_CORS_headers(resp), 200
            if request.method == 'PATCH':
                resp = patch_metadata(request, json_id)
                return add_CORS_headers(resp), 200
        else:
            return abort(403, 'X-Access-Token header value not correct.')
    else:
        return abort(404, 'JSON document with ID {} not found'.format(json_id))


def handle_userdocs_request(request):
    """ Return a list of descriptions of all documents stored with the same
        access token as the one given with this request.
    """

    ret = []
    token = get_access_token(request)
    if token is False:
        return abort(403, 'Firebase ID token could not be verified.')
    if token != '':
        docs = JSON_document.query.filter_by(access_token=token).all()

        # get docs
        for doc in docs:
            metadata = _get_JSON_metadata_from_doc(doc)
            if len(current_app.cfg.userdocs_extra()) > 0:
                json_doc = json.loads(doc.json_string)
                for extra in current_app.cfg.userdocs_extra():
                    if type(json_doc) == dict and extra in json_doc:
                        metadata[extra] = json_doc[extra]
                    else:
                        metadata[extra] = None
            ret.append(metadata)

        # # parse extra parameters if present
        # start = int(request.args.get('start', 0))
        # limit = int(request.args.get('limit', -1))
        # ret = ret[start:]
        # if limit >= 0 and len(ret) > limit:
        #      ret = ret[0:limit]

    resp = Response(json.dumps(ret))
    resp.headers['Content-Type'] = 'application/json'
    return add_CORS_headers(resp), 200


def find_as_ref_ids(json_id):
    """ Return every distinct @id string that some Create or Update
        Activity's `object.@id`, or some Reference or Offer Activity's
        `origin.@id`, uses in the Activity Stream to refer to the document
        identified by json_id. Returns [] if no such Activity exists.

        Matched against canonical_doc_url_variants(json_id) -- this
        document's own canonical URL, allowing only for an http/https
        scheme swap -- never against a value read out of a document's
        stored body. The `origin` of a Reference/Offer Activity is always
        the Curation that owns the referenced Range/Canvas, never the Range
        or Canvas itself, so this only ever matches a Curation, which is
        the only kind of document that currently produces Reference/Offer
        Activities.

        The Activity Stream is append-only, and get_actstr_collection_pages()
        has no defined order (page storage ids are random uuid4s), so more
        than one distinct form can legitimately exist for the same document
        -- e.g. an old http Create published before a site scheme change,
        followed by a newer https Update published after one, or after the
        document was otherwise re-PUT. Crawlers key their own rows by the
        fetched document's @id and match a Delete's object.@id *exactly*
        (some also de-duplicate whole Activity objects they've already
        seen), so a caller building a new Delete for this document should
        emit one for *every* string this function returns (see
        update_activity_stream_delete's object_ids), or a form that stopped
        being used would linger as an orphan -- or, worse, stay searchable
        after the document is actually gone.

        Ids are returned exactly as found in the Activity Stream (no
        normalisation), in the order first encountered while scanning
        pages, deduplicated.

        This function only implements the "which forms are actually
        referenced" check; see doc_is_as_eligible / doc_is_in_as for the
        full Activity Stream membership rule, which also requires the
        document to be JSON-LD with a canonical (not externally supplied)
        @id.
    """

    targets = {v.rstrip('/') for v in canonical_doc_url_variants(json_id)}
    found = []
    seen = set()

    coll_json = get_actstr_collection()
    if coll_json:
        page_docs = get_actstr_collection_pages()

        col = ASOrderedCollection(None, current_app.cfg.as_coll_store_id())
        col.restore_from_json(coll_json, page_docs)

        for page in page_docs:
            json_obj = json.loads(page.json_string)
            for activity in json_obj.get('orderedItems', []):
                ref_id = None
                if activity.get('type') in ['Create', 'Update']:
                    ref_id = (activity.get('object') or {}).get('@id')
                elif activity.get('type') in ['Reference', 'Offer']:
                    ref_id = (activity.get('origin') or {}).get('@id')
                if ref_id and ref_id.rstrip('/') in targets and \
                        ref_id not in seen:
                    seen.add(ref_id)
                    found.append(ref_id)
    return found


def is_in_actstr(json_id):
    """ Return True if the document identified by json_id is referenced by
        some Activity in the Activity Stream. See find_as_ref_ids for the
        matching rule.
    """

    return bool(find_as_ref_ids(json_id))


def doc_is_as_eligible(json_id, json_doc):
    """ Return True if the stored document json_doc (with id json_id) is the
        kind of document that could ever legitimately appear in the
        Activity Stream as itself: JSON-LD, whose stored @id is its own
        canonical, server-assigned URL, allowing only for an http/https
        scheme swap (see canonical_doc_url_variants).

        A stored @id can only equal one of these variants if the document's
        type was @id-rewritten when it was written (handle_incoming_json_ld
        always overwrites @id for such types, so a client can't forge it) --
        and, for the scheme-swapped form specifically, only if it hasn't
        been rewritten again since the site's scheme last changed (a write
        always uses the CURRENT scheme). Plain JSON documents, and JSON-LD
        documents of a type that isn't @id-rewritten (e.g. a P3 Manifest, or
        a P2 Manifest with an external @id JSONkeeper never took ownership
        of), are never eligible -- even if their body happens to carry some
        @id (possibly copied from, or forged to look like, another
        document's, and regardless of scheme).

        This does NOT check whether the document actually has any Activity
        in the stream (see is_in_actstr / doc_is_in_as for that).
    """

    if not json_doc.is_json_ld:
        return False
    try:
        stored_dict = json.loads(json_doc.json_string)
    except (TypeError, ValueError):
        return False
    if not isinstance(stored_dict, dict):
        return False
    stored_id = stored_dict.get('@id')
    if not stored_id:
        return False
    variants = {v.rstrip('/') for v in canonical_doc_url_variants(json_id)}
    return stored_id.rstrip('/') in variants


def doc_is_in_as(json_id, json_doc):
    """ Return True if the stored document json_doc (with id json_id) is
        genuinely present in the Activity Stream: it is AS-eligible (see
        doc_is_as_eligible) AND the Activity Stream actually references it
        (see is_in_actstr).

        This is the single rule used everywhere an Activity Stream
        membership decision is made (DELETE, and PATCH .../status toggling
        `unlisted` in either direction).
    """

    return doc_is_as_eligible(json_id, json_doc) and is_in_actstr(json_id)


def remove_document_from_actstr(to_rem_id):
    """ Given a JSON ID, remove all activities referencing the document with
        that ID from the Activity Stream.

        When this was implemented there was exactly one CollectionPage that
        contains all Activities referencing a given document. As a result
        only the first AS page with a matching activity is deleted.
    """

    return  # currently not used because Delete Activities were introduced

    coll_json = get_actstr_collection()
    if coll_json:
        page_docs = get_actstr_collection_pages()

        col = ASOrderedCollection(None, current_app.cfg.as_coll_store_id())
        col.restore_from_json(coll_json, page_docs)

        found = None
        for page in page_docs:
            json_obj = json.loads(page.json_string)
            for activity in json_obj.get('orderedItems', []):
                if activity.get('type') == 'Create':
                    doc_id = activity.get('object').get('@id').split('/')[-1]
                elif activity.get('type') in ['Reference', 'Offer']:
                    doc_id = activity.get('origin').get('@id').split('/')[-1]
                if doc_id == to_rem_id:
                    found = json_obj['id']
                    break
            if found:
                break
        if found:
            # Note: this assumes that all Activities on one CollectionPage
            #       reference the same JSON-LD document.
            page = col.get_page_by_id(found)
            col.remove(page)
            db.session.commit()
            return True
    return False


def delete_garbage(max_age_seconds):
    """ Delete documents without access restriction that are older than
        max_age_seconds. Must run inside an app context. Returns the number
        of deleted documents.
    """

    from sqlalchemy import select
    from sqlalchemy.sql import func
    current_db_time = db.session.execute(select(func.now())).scalar_one()
    if isinstance(current_db_time, str):  # SQLite returns text
        current_db_time = datetime.datetime.fromisoformat(current_db_time)
    garbage = []
    for doc in JSON_document.query.filter_by(access_token='').all():
        doc_db_time = doc.updated_at or doc.created_at
        age = (current_db_time - doc_db_time).total_seconds()
        if age > max_age_seconds:
            garbage.append(doc)
    for doc in garbage:
        db.session.delete(doc)
    db.session.commit()
    return len(garbage)


def collect_garbage():
    """ Delete old documents without access restriction.

        This function does not run inside the normal JSONkeeper app context
        (because it is not triggered by a web request), so it sets one up.
    """

    from flask import Flask
    from jsonkeeper.config import Cfg
    app = Flask(__name__)
    cfg = Cfg()
    app.config['SQLALCHEMY_DATABASE_URI'] = cfg.db_uri()
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    db.init_app(app)
    with app.app_context():
        delete_garbage(cfg.garbage_collection_age())
