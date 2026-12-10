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
from __future__ import annotations

import json
import logging
from itertools import zip_longest
from collections.abc import Iterable

from tg import config
from webob.exc import HTTPRequestEntityTooLarge
from paste.deploy.converters import asbool
import pysolr
from pysolr import SolrError

from allura.lib.helpers import shlex_split

log = logging.getLogger(__name__)


escape_rules = {'+': r'\+',
                '-': r'\-',
                '&': r'\&',
                '|': r'\|',
                '!': r'\!',
                '(': r'\(',
                ')': r'\)',
                '{': r'\{',
                '}': r'\}',
                '[': r'\[',
                ']': r'\]',
                '^': r'\^',
                '~': r'\~',
                '*': r'\*',
                '?': r'\?',
                ':': r'\:',
                '"': r'\"',
                ';': r'\;'}


def escape_solr_arg(term):
    """ Apply escaping to the passed in query terms
        escaping special characters like : , etc"""
    term = term.replace('\\', r'\\')   # escape \ first
    for char, escaped_char in escape_rules.items():
        term = term.replace(char, escaped_char)

    return term


def quote_solr_arg(term: str) -> str:
    """ Wrap a term in quotes, so the whole thing (spaces and symbols too) is one exact value """
    return '"' + term.replace('\\', r'\\').replace('"', r'\"') + '"'


def make_solr_from_config(push_servers: Iterable[str], query_server: str | None = None,
                          push_servers_auths: Iterable[tuple[str, str] | None] = (),
                          query_server_auth: tuple[str, str] | None = None,
                          **kwargs):
    """
    Make a :class:`Solr <Solr>` instance from config defaults.  Use
    `**kwargs` to override any value
    """
    solr_kwargs = dict(
        commit=asbool(config.get('solr.commit', True)),
        commitWithin=config.get('solr.commitWithin'),
        timeout=int(config.get('solr.long_timeout', 60)),
    )
    solr_kwargs.update(kwargs)
    return Solr(push_servers, query_server, push_servers_auths, query_server_auth, **solr_kwargs)


class Solr:

    """Solr interface that pushes updates to multiple solr instances.

    `push_servers`: list of servers to push to.
    `query_server`: server to read from. Uses `push_servers[0]` if not specified.

    Also, accepts default values for `commit` and `commitWithin`
    and passes those values through to each `add` and `delete` call,
    unless explicitly overridden.
    """

    def __init__(self, push_servers: Iterable[str], query_server: str | None = None,
                 push_servers_auths: Iterable[tuple[str, str] | None] = (),
                 query_server_auth: tuple[str, str] | None = None,
                 commit=True, commitWithin=None, **kw):
        self.push_pool = [pysolr.Solr(s, auth=auth, **kw)
                          for s, auth in zip_longest(push_servers, push_servers_auths)]
        if query_server:
            self.query_server = pysolr.Solr(query_server, auth=query_server_auth, **kw)
        else:
            self.query_server = self.push_pool[0]
            if query_server_auth:
                self.query_server.auth = query_server_auth
        self._commit = commit
        self.commitWithin = commitWithin

    def add(self, *args, **kw):
        if 'commit' not in kw:
            kw['commit'] = self._commit
        if self.commitWithin and 'commitWithin' not in kw:
            kw['commitWithin'] = self.commitWithin
        responses = []
        for solr in self.push_pool:
            try:
                responses.append(solr.add(*args, **kw))
            except SolrError as e:
                if '(HTTP 413)' in str(e):
                    raise HTTPRequestEntityTooLarge() from e
                else:
                    raise
        return responses

    def delete(self, *args, **kw):
        if 'commit' not in kw:
            kw['commit'] = self._commit
        responses = []
        for solr in self.push_pool:
            responses.append(solr.delete(*args, **kw))
        return responses

    def commit(self, *args, **kw):
        responses = []
        for solr in self.push_pool:
            responses.append(solr.commit(*args, **kw))
        return responses

    def search(self, *args, **kw):
        return self.query_server.search(*args, **kw)


class MockSOLR:

    class MockHits(list):

        @property
        def hits(self):
            return len(self)

        @property
        def docs(self):
            return self

        @property
        def facets(self):
            return {'facet_fields': {}}

    def __init__(self):
        self.db = {}

    def add(self, objects):
        for o in objects:
            o['text'] = ''.join(o['text'])
            json.dumps(o)  # ensure no errors (since pysolr 3.9+ uses json API to solr)
            for k in o.keys():
                if k.endswith(('_i', '_s', '_l', '_t', '_b', '_f', '_d', '_dt', '_ws')):
                    continue
                elif k in ('id', 'text', 'title'):
                    continue
                else:
                    raise ValueError(f'Unexpected solr field {k!r}, probably not in schema.xml')
            self.db[o['id']] = o

    def commit(self):
        pass

    def search(self, q, fq=None, **kw):
        for k, v in kw.items():
            if v is None:
                raise ValueError(f'{k}={v} passed to solr search')
        if q is None:
            q = ''  # shlex will hang on None
        def parse(part: str) -> tuple[str, str]:
            if ':' in part:
                field, value = part.split(':', 1)
                if value.startswith('(') and value.endswith(')'):
                    value = value[1:-1]
                return field, value
            return 'text', part

        def matches(obj, field: str, value: str) -> bool:
            neg = field[0] in ('!', '-')
            if neg:
                field = field[1:]
            if value == '[* TO *]':
                return (obj.get(field) is not None) ^ neg
            if field == 'text' or field.endswith('_t'):
                return (value in str(obj.get(field, ''))) ^ neg
            elif field.endswith('_b'):
                return (asbool(value) == obj.get(field, False)) ^ neg
            else:
                return (value == str(obj.get(field, ''))) ^ neg

        # Parse query.  AND binds tighter than OR, so "a b OR c" is (a AND b) OR c
        q_groups = [[]]
        for part in shlex_split(q):
            if part in ('&&', 'AND'):
                continue
            if part in ('||', 'OR'):
                q_groups.append([])
                continue
            q_groups[-1].append(parse(part))
        q_groups = [group for group in q_groups if group] or [[]]
        preds = []
        # an fq like "a:1 OR b:2" must match one of its parts
        or_groups = []
        # an fq like "-(a:1 AND b:2)" excludes docs that match all its parts
        not_groups = []
        for f in fq or []:
            if f.startswith('-(') and f.endswith(')') and ' AND ' in f:
                not_groups.append([parse(part) for part in f[2:-1].split(' AND ')])
            elif ' OR ' in f:
                or_groups.append([parse(shlex_split(alt)[0]) for alt in f.split(' OR ')])
            else:
                preds.append(parse(f))
        result = self.MockHits()
        for obj in self.db.values():
            if (any(all(matches(obj, field, value) for field, value in group) for group in q_groups) and
                    all(matches(obj, field, value) for field, value in preds) and
                    all(any(matches(obj, field, value) for field, value in group) for group in or_groups) and
                    not any(all(matches(obj, field, value) for field, value in group) for group in not_groups)):
                result.append(obj)

        if asbool(kw.get('hl')):
            result.highlighting = {}
        return result

    def delete(self, *args, **kwargs):
        if kwargs.get('q', None) == '*:*':
            self.db = {}
        elif kwargs.get('id', None):
            del self.db[kwargs['id']]
        elif kwargs.get('q', None):
            for doc in self.search(kwargs['q']):
                self.delete(id=doc['id'])
