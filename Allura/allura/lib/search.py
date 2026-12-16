#       Licensed to the Apache Software Foundation (ASF) under one
#       or more contributor license agreements.  See the NOTICE file
#       distributed with this work for additional information
#       regarding copyright ownership.  The ASF licenses this file
#       to you under the Apache License, Version 2.0 (the
#       "License"); you may not use this file except in compliance
#       with the License.  You may obtain a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#       Unless required by applicable law or agreed to in writing,
#       software distributed under the License is distributed on an
#       "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
#       KIND, either express or implied.  See the License for the
#       specific language governing permissions and limitations
#       under the License.


import ast
import re
import sys
from logging import getLogger


import bson
import markdown
import markupsafe
from paste.deploy.converters import asbool
from tg import redirect, url, config
from tg import tmpl_context as c, app_globals as g
from tg import request
from pysolr import SolrError

from allura.lib import helpers as h
from allura.lib.solr import escape_solr_arg
from allura.lib.utils import urlencode

log = getLogger(__name__)

# \w so that custom field names keep working; they're slugified with \W, which leaves non-ascii letters in
FILTER_FIELD_RE = re.compile(r'[^\W\d]\w*\Z')

# "field", "field asc", or a comma-separated list of those.  Excluding parens
# keeps out function queries, which solr evaluates per matching document.
SORT_SPEC_RE = re.compile(r'[^\W\d]\w*( (asc|desc))?'
                          r'(\s*,\s*[^\W\d]\w*( (asc|desc))?)*\Z')


class SearchIndexable:

    """
    Base class for anything you want to search on.
    """

    @classmethod
    def search_tokenizers(cls):
        """Encrypted search fields for admin search: ``{field: tokenizer(model, q)}``.
        See ``User.search_tokenizers``.
        """
        return {}

    def index_id(self):
        """
        Should return a globally unique object identifier.

        Used for SOLR ID, shortlinks, and possibly elsewhere.
        """
        id = '{}.{}#{}'.format(
            self.__class__.__module__,
            self.__class__.__name__,
            self._id)
        return id.replace('.', '/')

    def index(self):
        """
        Return a :class:`dict` representation of this object suitable for
        search indexing.

        Subclasses should implement this, providing a dictionary of solr_field => value.
        These fields & values will be stored by Solr.  Subclasses should call the
        super().index() and then extend it with more fields.

        You probably want to override at least title and text to have
        meaningful search results and email senders.

        You can take advantage of Solr's dynamic field typing by adding a type
        suffix to your field names, e.g.:

            _s (string) (not analyzed)
            _t (text) (analyzed)
            _b (bool)
            _i (int)
            _f (float)
            _dt (datetime)

        """
        raise NotImplementedError

    def should_update_index(self, old_doc, new_doc):
        """Determines if solr index should be updated.

        Values passed as old_doc and new_doc are original and modified
        versions of same object, represented as dictionaries.
        """
        return old_doc != new_doc

    def solarize(self):
        doc = self.index()
        if doc is None:
            return None
        # if index() returned doc without text, assume empty text
        text = doc.get('text')
        if text is None:
            text = doc['text'] = ''

        # Convert text to plain text (It usually contains markdown markup).
        # To do so, we convert markdown into html, and then strip all html tags.
        from allura.model import User
        with h.push_config(c, user=User.anonymous()):  # the index is read by everyone
            text = g.markdown.convert(text)
        doc['text'] = markupsafe.Markup.escape(text).striptags()

        # convert some date/time field types to str
        # from https://github.com/django-haystack/pysolr/blob/1a8887cb2ce1c30ef9d6570704254b4520f8a959/pysolr.py#L692
        for k, value in list(doc.items()):
            if hasattr(value, "strftime"):
                if hasattr(value, "hour"):
                    offset = value.utcoffset()
                    if offset:
                        value = value - offset
                    value = value.replace(tzinfo=None).isoformat() + "Z"
                else:
                    value = "%sT00:00:00Z" % value.isoformat()
                doc[k] = value

        return doc

    @classmethod
    def translate_query(cls, q, fields):
        """Return a translated Solr query (``q``), where generic field
        identifiers are replaced by the 'strongly typed' versions defined in
        ``fields``.

        """
        # Replace longest fields first to avoid problems when field names have
        # the same suffixes, but different field types. E.g.:
        # query 'shortname:test' with fields.keys() == ['name_t', 'shortname_s']
        # will be translated to 'shortname_t:test', which makes no sense
        fields = sorted(list(fields.keys()), key=len, reverse=True)
        for f in fields:
            if '_' in f:
                base, typ = f.rsplit('_', 1)
                q = q.replace(base + ':', f + ':')
        return q


class SearchError(SolrError):
    pass


def inject_user(q, user=None):
    '''Replace $USER with current user's name.'''
    if user is None:
        user = c.user
    return q.replace('$USER', '"%s"' % user.username) if q else q


_LOCAL_PARAMS_RE = re.compile(r'\{![^}]*\}')


def strip_local_params(q):
    '''Neutralize Solr local-params

    Solr 7.2+ mitigates https://solr.apache.org/guide/solr/latest/upgrade-notes/major-changes-in-solr-8.html#solr-7-2
    But clean them all out just in case

    Loops until idempotent: a single regex pass can leave a *new* `{!...}` in
    the residue when the original had nested braces, e.g.
    `{{!lucene}!type=dismax v='*:*'}` strips to `{!type=dismax v='*:*'}`
    '''
    if not q:
        return q
    orig = q
    total = 0
    while True:
        q, n = _LOCAL_PARAMS_RE.subn('', q)
        if not n:
            break
        total += n
    if total:
        log.warning(f'Stripped Solr local-params block(s) from query: {orig[:200]!r}')
    return q


def search(q, short_timeout=False, ignore_errors=True, search_fn=None, **kw):
    q = inject_user(q)
    q = strip_local_params(q)
    if not search_fn:
        if short_timeout:
            search_fn = g.solr_short_timeout.search
        else:
            search_fn = g.solr.search

    # don't pass through sort=None etc
    kw = {k: v for k, v in kw.items() if v is not None}

    sort = kw.get('sort')
    if sort is not None and not (isinstance(sort, str) and SORT_SPEC_RE.match(sort)):
        if asbool(config['debug']) or 'pytest' in sys.modules:
            raise ValueError(f'Invalid sort spec: {sort!r}')
        else:
            log.warning('Ignoring unusable sort: %r', sort)
            del kw['sort']

    try:
        # try once with opportunity to retry
        try:
            return search_fn(q, **kw)
        except SolrError:
            escaped_q = escape_solr_arg(q)
            if q != escaped_q:
                # retry if escaping could make a difference
                return search_fn(escaped_q, **kw)
            else:
                raise
    except (SolrError, OSError):
        # fatal error
        log.exception(f'Error in solr search: {q=} {kw=}')
        if not ignore_errors:
            raise SearchError('Error running search')


def search_artifact(atype, q, history=False, rows=10, short_timeout=False, filter=None,
                    sort: str | None = None, start: int | None = None, fl: str | None = None,
                    **kw):
    """Performs SOLR search.

    Raises SearchError if SOLR returns an error.

    :param kwargs: `fq` or various `facet.*` params can be passed through
    """

    for k in kw:
        if k not in ['fq', 'facet', 'facet.field', 'facet.limit', 'facet.sort', 'facet.mincount']:
            raise ValueError(f'Unexpected kwarg {k} passed to search_artifact')

    # first, grab an artifact and get the fields that it indexes
    a = atype.query.find().first()
    if a is None:
        return  # if there are no instance of atype, we won't find anything
    fields = a.index()
    fq = ['type_s:%s' % fields['type_s']]
    # Now, we'll translate all the fld:
    if c.app is not None:
        q = atype.translate_query(q, fields)
        fq.append('mount_point_s:%s' % c.app.config.options.mount_point)
    else:
        q = SearchIndexable.translate_query(q, fields)

    if c.project is not None:
        fq.append('project_id_s:%s' % c.project._id)

    fq += kw.pop('fq', [])
    if isinstance(filter, str):  # may be stringified after a ticket filter, then bulk edit
        filter = ast.literal_eval(filter)
    if isinstance(filter, dict):
        for name, values in (filter or {}).items():
            # concatenated into an fq clause, so it must be a plain identifier
            if not FILTER_FIELD_RE.match(name or ''):
                if asbool(config['debug']) or 'pytest' in sys.modules:
                    raise ValueError(f'Unexpected filter {name!r}: {values!r}')
                else:
                    log.warning('Ignoring search filter with unusable field name: %r', name)
                    continue
            field_name = name + '_s'
            parts = []
            for v in values:
                # Specific solr syntax for empty fields
                if v == '' or v is None:
                    part = f'(-{field_name}:[* TO *] AND *:*)'
                else:
                    part = f'{field_name}:{escape_solr_arg(str(v))}'
                parts.append(part)
            if parts:
                fq.append(' OR '.join(parts))
    if not history:
        fq.append('is_history_b:False')
    return search(q, fq=fq, rows=rows, short_timeout=short_timeout, ignore_errors=False, sort=sort, start=start,
                  fl=fl, **kw)


def site_admin_search(model, q, field, **kw):
    """Performs SOLR search for a given model.

    Raises SearchError if SOLR returns an error, and SearchInputError if ``q``
    can't be searched exactly in an encrypted field.
    """
    tokenizers = model.search_tokenizers()
    if field in tokenizers:
        # encrypted field: exact match on tokens, ANDed. Tokens are base64, so they're quoted.
        tokens = tokenizers[field](model, q)
        clause = ' AND '.join(f'"{t}"' for t in tokens)
        fq = ['type_s:%s' % model.type_s]
        return search(f'{field}_ss:({clause})', fq=fq, ignore_errors=False, **kw)

    # first, grab an object and get the fields that it indexes
    obj = model.query.find().first()
    if obj is None:
        return  # if there are no objects, we won't find anything
    fields = obj.index()

    if field == '__custom__':
        # custom query -> query as is
        q = obj.translate_query(q, fields)
    else:
        # construct query for a specific selected field
        # use parens to group all the parts of the query with the field
        # escaping spaces with '\ ' isn't sufficient for display_name_t since its stored as text_general (why??)
        # and wouldn't handle foo@bar.com split on @ either
        q = q.replace(':', r'\:')  # Must escape the colon for IPv6 addresses
        q = obj.translate_query(f'{field}:({q})', fields)
        kw['q.op'] = 'AND'  # so that all terms within the () are required
    fq = ['type_s:%s' % model.type_s]
    return search(q, fq=fq, ignore_errors=False, **kw)


def search_app(q='', fq=None, app: bool = True, history: bool = False, project: bool = False,
               search_comments: bool = False, limit=None, page=0, default=25,
               allowed_types: list | None = None, parser=None, sort='score desc'):
    """Helper for app/project search.

    Uses dismax query parser. Matches on `title` and `text`. Handles paging, sorting, etc
    """
    from allura.model import ArtifactReference, Post, Project, Snapshot
    from allura.lib.security import has_access

    if app and project:
        # Used from app's search controller. If `project` is True, redirect to
        # 'entire project search' page
        redirect(c.project.url() + 'search/?' +
                 urlencode(dict(q=q, history=history)))
    if allowed_types is None:
        allowed_types = []
    if app and not allowed_types:
        raise ValueError('app search requires allowed_types')
    fq = fq if fq else []
    search_error = None
    results = []
    count = 0
    matches = {}
    limit, page, start = g.handle_paging(limit, page, default=default)
    if not q:
        q = ''
    else:
        # Match on both `title` and `text` by default, using 'dismax' parser.
        # Score on `title` matches is boosted, so title match is better than body match.
        # It's 'fuzzier' than standard parser, which matches only on `text`.
        if search_comments:
            allowed_types += ['Post']
        if app:
            fq = [
                'project_id_s:%s' % c.project._id,
                'mount_point_s:%s' % c.app.config.options.mount_point,
                'type_s:(%s)' % ' OR '.join(
                    ['"%s"' % t for t in allowed_types])
            ] + fq
        # applies regardless of app/global search, so the global controller (app=False) can't
        # skip it.  Only a cheap pre-filter -- filter_unauthorized below is authoritative,
        # since this field goes stale on snapshot docs.
        fq.append('-deleted_b:true')
        search_params = {
            'qt': 'dismax',
            'qf': 'title^2 text',
            'pf': 'title^2 text',
            'fq': fq,
            'hl': 'true',
            'hl.simple.pre': '#ALLURA-HIGHLIGHT-START#',
            'hl.simple.post': '#ALLURA-HIGHLIGHT-END#',
            'sort': sort,
        }
        if not history:
            search_params['fq'].append('is_history_b:False')
        if parser == 'standard':
            search_params.pop('qt', None)
            search_params.pop('qf', None)
            search_params.pop('pf', None)
        try:
            results = search(
                q, short_timeout=True, ignore_errors=False,
                rows=limit, start=start, **search_params)
        except SearchError as e:
            search_error = e
        if results:
            count = results.hits
            matches = results.highlighting

            def historize_urls(doc):
                if doc.get('type_s', '').endswith(' Snapshot'):
                    if doc.get('url_s'):
                        doc['url_s'] = doc['url_s'] + \
                            '?version=%s' % doc.get('version_i')
                return doc

            def add_matches(doc):
                m = matches.get(doc['id'], {})
                title = h.get_first(m, 'title')
                text = h.get_first(m, 'text')
                if title:
                    title = (markupsafe.escape(title)
                             .replace('#ALLURA-HIGHLIGHT-START#', markupsafe.Markup('<strong>'))
                             .replace('#ALLURA-HIGHLIGHT-END#', markupsafe.Markup('</strong>')))
                if text:
                    text = (markupsafe.escape(text)
                            .replace('#ALLURA-HIGHLIGHT-START#', markupsafe.Markup('<strong>'))
                            .replace('#ALLURA-HIGHLIGHT-END#', markupsafe.Markup('</strong>')))
                doc['title_match'] = title
                doc['text_match'] = text or h.get_first(doc, 'text')
                return doc

            def paginate_comment_urls(doc):
                if doc.get('type_s', '') == 'Post':
                    artifact = doc['_artifact']
                    if artifact:
                        doc['url_paginated'] = artifact.url_paginated()
                return doc

            def filter_unauthorized(doc):
                """Drop search hits the current user shouldn't be shown.

                Decides everything from the live artifact, never from the doc's indexed fields:
                a Snapshot holds a point-in-time copy of its original, and soft-deleting or
                moderating an artifact re-indexes only the artifact itself, not its snapshots,
                so deleted_b/status on a snapshot doc go stale.
                """
                aref = ArtifactReference.query.get(_id=doc.get('id'))
                # cache for paginate_comment_urls to re-use
                doc['_artifact'] = aref and aref.artifact
                if doc['_artifact']:
                    live = doc['_artifact']
                    if isinstance(live, Snapshot):
                        live = live.original()
                    if live is None:
                        return None
                    # .primary() necessary so that a ticket's comment for example is checked with the ticket's perms
                    primary = live.primary()
                    if not has_access(primary, 'read', c.user):
                        return None
                    # a post's own ACL check skips its thread (and so its forum)
                    if isinstance(live, Post) and live.thread and not has_access(live.thread, 'read', c.user):
                        return None
                    # hide soft-deleted content, including anything hanging off a soft-deleted
                    # parent (e.g. a deleted ticket's comments)
                    if getattr(live, 'deleted', False) or getattr(primary, 'deleted', False):
                        return None
                    # a soft-deleted project's artifacts stay indexed but shouldn't surface
                    if getattr(getattr(primary, 'project', None), 'deleted', False):
                        return None
                    if getattr(primary, 'state', None) == 'draft' and not has_access(primary, 'write', c.user):
                        return None
                    # tools with their own 'view_private' permission, e.g. ForgeShortUrl
                    if getattr(primary, 'private', False) is True and 'view_private' in primary.app.permissions \
                            and not has_access(primary.app_config, 'view_private', c.user):
                        return None
                    # unmoderated (pending/spam) comment; hide until approved.  isinstance, not a
                    # `status` attribute check -- Ticket.status is open/closed and would wrongly
                    # hide most tickets.
                    if isinstance(live, Post) and live.status != 'ok':
                        return None
                    return doc
                # Project docs have no ArtifactReference, so resolve the real Project and check
                # its ACL rather than returning the doc unchecked.
                if doc.get('type_s') == 'Project' and doc.get('shortname_s') and doc.get('neighborhood_id_s'):
                    # shortname is only unique per-neighborhood, so both fields are needed to
                    # resolve the correct project rather than a same-named one elsewhere
                    try:
                        nbhd_id = bson.ObjectId(doc['neighborhood_id_s'])
                    except bson.errors.InvalidId:
                        # malformed/stale index data; fail closed rather than 500 the search
                        log.warning('Project doc %s has unparseable neighborhood_id_s %r',
                                    doc.get('id'), doc['neighborhood_id_s'])
                        return None
                    project = Project.query.get(shortname=doc['shortname_s'], neighborhood_id=nbhd_id)
                    if project is None or project.deleted or not has_access(project, 'read', c.user):
                        return None
                    return doc
                # any other doc type (e.g. User) we don't explicitly know how to check:
                # fail closed rather than returning it unchecked
                return None

            filtered_results = [_f for _f in map(filter_unauthorized, results) if _f]
            count -= len(results) - len(filtered_results)
            results = filtered_results
            results = map(historize_urls, results)
            results = map(add_matches, results)
            results = map(paginate_comment_urls, results)

    # Provide sort urls to the view
    score_url = 'score desc'
    date_url = 'mod_date_dt desc'
    try:
        field, order = sort.split(' ')
    except ValueError:
        field, order = 'score', 'desc'
    sort = ' '.join([field, 'asc' if order == 'desc' else 'desc'])
    if field == 'score':
        score_url = sort
    elif field == 'mod_date_dt':
        date_url = sort
    params = request.GET.copy()
    params.update({'sort': score_url})
    score_url = url(request.path, params=params)
    params.update({'sort': date_url})
    date_url = url(request.path, params=params)
    return dict(q=q, history=history, results=list(results) or [],
                count=count, limit=limit, page=page, search_error=search_error,
                sort_score_url=score_url, sort_date_url=date_url,
                sort_field=field)


def find_shortlinks(text):
    from .markdown_extensions import ForgeExtension
    from .app_globals import ForgeMarkdown

    if len(text) > ForgeMarkdown.base_render_limit():
        log.info('Text is too big. Skipping shortlink search')
        return []
    md = markdown.Markdown(
        extensions=['markdown.extensions.codehilite', ForgeExtension(), 'markdown.extensions.tables'],
        output_format='html')
    md.convert(text)
    link_index = md.treeprocessors['links'].alinks
    return [link for link in link_index if link is not None]


def artifacts_from_index_ids(index_ids, model, objectid_id=True):
    '''
    :param list[str] index_ids: a list of search/subscription/artifact-reference index_id values
    :param type model: the Artifact class
    :param bool objectid_id: whether the _id values are ObjectIds
    :return: instances of the model, for each id given
    :rtype: list
    '''
    # this could be made more flexible to not require the model passed in
    ids = [index_id.split('#')[1] for index_id in index_ids]
    if objectid_id:
        ids = [bson.ObjectId(_id) for _id in ids if _id != 'None']
    return model.query.find({'_id': {'$in': ids}}).all()


def mapped_artifacts_from_index_ids(index_ids, model, objectid_id=True):
    '''
    :param list[str] index_ids: a list of search/subscription/artifact-reference index_id values
    :param type model: the Artifact class
    :param bool objectid_id: whether the _id values are ObjectIds
    :return: instances of the model, keyed by str(_id)
    :rtype: dict
    '''
    models = artifacts_from_index_ids(index_ids, model, objectid_id=objectid_id)
    map = {}
    for m in models:
        map[str(m._id)] = m
    return map
