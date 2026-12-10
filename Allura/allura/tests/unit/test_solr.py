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


import bson
import mock
from markupsafe import Markup
from pysolr import SolrError
import pytest
from tg import tmpl_context as c
from webob.exc import HTTPRequestEntityTooLarge

import allura.model as M
from allura.lib import helpers as h
from allura.tests import decorators as td
from alluratest.controller import setup_basic_test
from allura.lib.solr import MockSOLR, Solr, escape_solr_arg, quote_solr_arg
from allura.lib.search import search, search_app, SearchIndexable, strip_local_params


class TestSolr:

    def setup_method(self, method):
        # need to create the "test" project so @td.with_wiki works
        setup_basic_test()

    @mock.patch('allura.lib.solr.pysolr')
    def test_init(self, pysolr):
        servers = ['server1', 'server2']
        auths = [('u', 'pwd'),]
        solr = Solr(servers, push_servers_auths=auths, commit=False, commitWithin='10000')
        calls = [mock.call('server1', auth=('u', 'pwd')), mock.call('server2', auth=None)]
        pysolr.Solr.assert_has_calls(calls)
        assert len(solr.push_pool) == 2

        pysolr.reset_mock()
        solr = Solr(servers, 'server3', commit=False, commitWithin='10000')
        calls = [mock.call('server1', auth=None),
                 mock.call('server2', auth=None),
                 mock.call('server3', auth=None),
                 ]
        pysolr.Solr.assert_has_calls(calls)
        assert len(solr.push_pool) == 2

    @mock.patch('allura.lib.solr.pysolr')
    def test_add(self, pysolr):
        servers = ['server1', 'server2']
        solr = Solr(servers, commit=False, commitWithin='10000')
        solr.add('foo', commit=True, commitWithin=None)
        calls = [mock.call('foo', commit=True, commitWithin=None)] * 2
        pysolr.Solr().add.assert_has_calls(calls)
        pysolr.reset_mock()
        solr.add('bar', somekw='value')
        calls = [mock.call('bar', commit=False,
                           commitWithin='10000', somekw='value')] * 2
        pysolr.Solr().add.assert_has_calls(calls)

    @mock.patch('allura.lib.solr.pysolr')
    def test_add_too_big(self, pysolr):
        pysolr.Solr.return_value.add.side_effect = \
            SolrError("Solr responded with an error (HTTP 413): [Reason: None]")
        servers = ['server1', 'server2']
        solr = Solr(servers, commit=False, commitWithin='10000')
        with pytest.raises(HTTPRequestEntityTooLarge):
            solr.add('foo', commit=True, commitWithin=None)

    @mock.patch('allura.lib.solr.pysolr')
    def test_delete(self, pysolr):
        servers = ['server1', 'server2']
        solr = Solr(servers, commit=False, commitWithin='10000')
        solr.delete('foo', commit=True)
        calls = [mock.call('foo', commit=True)] * 2
        pysolr.Solr().delete.assert_has_calls(calls)
        pysolr.reset_mock()
        solr.delete('bar', somekw='value')
        calls = [mock.call('bar', commit=False, somekw='value')] * 2
        pysolr.Solr().delete.assert_has_calls(calls)

    @mock.patch('allura.lib.solr.pysolr')
    def test_commit(self, pysolr):
        servers = ['server1', 'server2']
        solr = Solr(servers, commit=False, commitWithin='10000')
        solr.commit('arg')
        pysolr.Solr().commit.assert_has_calls([mock.call('arg')] * 2)
        pysolr.reset_mock()
        solr.commit('arg', kw='kw')
        calls = [mock.call('arg', kw='kw')] * 2
        pysolr.Solr().commit.assert_has_calls(calls)

    @mock.patch('allura.lib.solr.pysolr')
    def test_search(self, pysolr):
        servers = ['server1', 'server2']
        solr = Solr(servers, commit=False, commitWithin='10000')
        solr.search('foo')
        solr.query_server.search.assert_called_once_with('foo')
        pysolr.reset_mock()
        solr.search('bar', kw='kw')
        solr.query_server.search.assert_called_once_with('bar', kw='kw')

    @mock.patch('allura.lib.search.search')
    def test_site_admin_search(self, search):
        from allura.lib.search import site_admin_search
        from allura.model import Project, User
        fq = ['type_s:Project']
        site_admin_search(Project, 'test', 'shortname', rows=25)
        search.assert_called_once_with(
            'shortname_s:(test)', fq=fq, ignore_errors=False, rows=25, **{'q.op': 'AND'})

        search.reset_mock()
        site_admin_search(Project, 'shortname:test || shortname:test2', '__custom__')
        search.assert_called_once_with(
            'shortname_s:test || shortname_s:test2', fq=fq, ignore_errors=False)

        fq = ['type_s:User']
        search.reset_mock()
        site_admin_search(User, 'test-user', 'username', rows=25)
        search.assert_called_once_with(
            'username_s:(test-user)', fq=fq, ignore_errors=False, rows=25, **{'q.op': 'AND'})

        search.reset_mock()
        site_admin_search(User, 'username:admin1 || username:root', '__custom__')
        search.assert_called_once_with(
            'username_s:admin1 || username_s:root', fq=fq, ignore_errors=False)

        search.reset_mock()
        site_admin_search(User, '2601:404:c300:a560:598f:9336:d2bb:9e32', 'registration_ip')
        search.assert_called_once_with(
            r'registration_ip:(2601\:404\:c300\:a560\:598f\:9336\:d2bb\:9e32)', fq=fq, ignore_errors=False, **{'q.op': 'AND'})


def test_mock_solr_boolean_queries():
    solr = MockSOLR()
    solr.add([
        {'id': 1, 'text': '', 'status_s': 'open', 'kind_s': 'a'},
        {'id': 2, 'text': '', 'status_s': 'closed', 'kind_s': 'b'},
        {'id': 3, 'text': '', 'status_s': 'pending', 'kind_s': 'a', 'num_i': 3},
    ])

    def ids(q, fq=None):
        return sorted(doc['id'] for doc in solr.search(q, fq=fq))

    assert ids('status_s:open OR status_s:closed') == [1, 2]
    assert ids('kind_s:a status_s:pending OR status_s:closed') == [2, 3]
    assert ids('kind_s:a && status_s:open || status_s:closed') == [1, 2]
    assert ids('', fq=['status_s:open OR kind_s:b']) == [1, 2]
    assert ids('kind_s:a OR status_s:closed', fq=['status_s:open OR status_s:pending']) == [1, 3]
    assert ids('', fq=['-(kind_s:a AND num_i:[* TO *])']) == [1, 2]


class TestSearchIndexable:

    def setup_method(self, method):
        self.obj = SearchIndexable()

    def test_solarize_empty_index(self):
        self.obj.index = lambda: None
        assert self.obj.solarize() is None

    def test_solarize_doc_without_text(self):
        self.obj.index = lambda: dict()
        assert self.obj.solarize() == dict(text='')

    def test_solarize_strips_markdown(self):
        self.obj.index = lambda: dict(text='# Header')
        assert self.obj.solarize() == dict(text='Header')

    def test_solarize_renders_as_anonymous(self):
        setup_basic_test()
        self.obj.index = lambda: dict(text='some text')
        users = []
        with h.push_config(c, user=M.User.by_username('test-admin')), \
                mock.patch('allura.lib.app_globals.ForgeMarkdown.convert',
                           side_effect=lambda t: users.append(c.user) or t):
            self.obj.solarize()
            assert c.user.username == 'test-admin'
        assert users == [M.User.anonymous()]

    def test_solarize_html_in_text(self):
        self.obj.index = lambda: dict(text='<script>a(1)</script>')
        assert self.obj.solarize() == dict(text='<script>a(1)</script>')
        self.obj.index = lambda: dict(text='&lt;script&gt;a(1)&lt;/script&gt;')
        assert self.obj.solarize() == dict(text='<script>a(1)</script>')


class TestStripLocalParams:

    @pytest.mark.parametrize('q,expected', [
        ('foo bar', 'foo bar'),
        ('', ''),
        (None, None),
        ('{!type=lucene}foo', 'foo'),
        ('{!type=lucene q.op=OR}*:*', '*:*'),
        ('  {!type=lucene}foo', '  foo'),
        ('{!}rest', 'rest'),
        ('text:{!type=lucene}foo', 'text:foo'),  # later in query
        ('{!a}foo{!b}bar', 'foobar'),  # multiple
        ("{{!lucene}!type=dismax v='*:*'}", ''),  # nested
        ('{{{!a}!b}!c}rest', 'rest'),  # really nested
    ])
    def test_strip(self, q, expected):
        assert strip_local_params(q) == expected

    @mock.patch('allura.lib.search.g')
    @mock.patch('allura.lib.search.c')
    def test_search_strips_local_params_before_pysolr(self, c, g):
        c.user.username = 'tester'
        search('{!type=lucene q.op=OR}*:*')
        # pysolr.search must receive the query without the local-params prefix
        g.solr.search.assert_called_once_with('*:*')

    @mock.patch('allura.lib.search.g')
    @mock.patch('allura.lib.search.c')
    def test_search_retries_with_escaped_query_on_solr_error(self, c, g):
        # a query like 'git --log' is invalid Solr syntax; on the first
        # SolrError, search() should retry with the escaped form
        c.user.username = 'tester'
        g.solr.search.side_effect = [SolrError('bad syntax'), 'ok result']

        result = search('git --log')

        assert result == 'ok result'
        assert g.solr.search.call_count == 2
        assert g.solr.search.call_args_list[0] == mock.call('git --log')
        assert g.solr.search.call_args_list[1] == mock.call(r'git \-\-log')


class TestSearch_app:

    def setup_method(self, method):
        # need to create the "test" project so @td.with_wiki works
        setup_basic_test()

    @td.with_wiki
    @mock.patch('allura.lib.search.url')
    @mock.patch('allura.lib.search.request')
    def test_basic(self, req, url_fn):
        req.GET = dict()
        req.path = '/test/search'
        url_fn.side_effect = ['the-score-url', 'the-date-url']
        with h.push_context('test', 'wiki', neighborhood='Projects'):
            resp = search_app(q='foo bar', allowed_types=['WikiPage', 'WikiPage Snapshot'])
        assert resp == dict(
            q='foo bar',
            history=False,
            results=[],
            count=0,
            limit=25,
            page=0,
            search_error=None,
            sort_score_url='the-score-url',
            sort_date_url='the-date-url',
            sort_field='score',
        )

    @td.with_wiki
    @mock.patch('allura.lib.search.g.solr.search')
    @mock.patch('allura.lib.search.url')
    @mock.patch('allura.lib.search.request')
    @mock.patch('allura.lib.security.has_access', return_value=True)
    @mock.patch('allura.model.ArtifactReference.query.get')
    def test_escape_solr_text(self, aref_get, has_access, req, url_fn, solr_search):
        req.GET = dict()
        req.path = '/test/wiki/search'
        url_fn.side_effect = ['the-score-url', 'the-date-url']
        # these docs don't correspond to real artifacts, so give filter_unauthorized
        # something resolvable to check (real ArtifactReference lookups would return None
        # and, since neither doc is a Project/User, now correctly fail closed).
        # deleted=False is required -- a bare Mock attribute is truthy and would be filtered.
        fake_artifact = mock.Mock(deleted=False, project=mock.Mock(deleted=False))
        fake_artifact.primary.return_value = fake_artifact
        aref_get.return_value = mock.Mock(artifact=fake_artifact)
        results = mock.Mock(hits=2, docs=[
            {'id': 123, 'type_s': 'WikiPage Snapshot',
             'url_s': '/test/wiki/Foo', 'version_i': 2},
            {'id': 321, 'type_s': 'Post'},
        ], highlighting={
            123: dict(
                title='some #ALLURA-HIGHLIGHT-START#Foo#ALLURA-HIGHLIGHT-END# stuff',
                text='scary <script>alert(1)</script> bar'),
            321: dict(title='blah blah',
                      text='less scary but still dangerous &lt;script&gt;alert(1)&lt;/script&gt; '
                      'blah #ALLURA-HIGHLIGHT-START#bar#ALLURA-HIGHLIGHT-END# foo foo'),
        },
        )
        results.__iter__ = lambda self: iter(results.docs)
        results.__len__ = lambda self: len(results.docs)
        solr_search.return_value = results
        with h.push_context('test', 'wiki', neighborhood='Projects'):
            resp = search_app(q='foo bar', allowed_types=['WikiPage', 'WikiPage Snapshot'])

        assert resp == dict(
            q='foo bar',
            history=False,
            count=2,
            limit=25,
            page=0,
            search_error=None,
            sort_score_url='the-score-url',
            sort_date_url='the-date-url',
            sort_field='score',
            results=[{
                'id': 123,
                'type_s': 'WikiPage Snapshot',
                'version_i': 2,
                'url_s': '/test/wiki/Foo?version=2',
                # highlighting works
                'title_match': Markup('some <strong>Foo</strong> stuff'),
                # HTML in the solr plaintext results get escaped
                'text_match': Markup('scary &lt;script&gt;alert(1)&lt;/script&gt; bar'),
                '_artifact': fake_artifact,
            }, {
                'id': 321,
                'type_s': 'Post',
                'title_match': Markup('blah blah'),
                # highlighting in text
                'text_match': Markup('less scary but still dangerous &amp;lt;script&amp;gt;alert(1)&amp;lt;/script&amp;gt; blah <strong>bar</strong> foo foo'),
                '_artifact': fake_artifact,
                'url_paginated': fake_artifact.url_paginated.return_value,
            }]
        )

    @mock.patch('allura.lib.search.g.solr.search')
    @mock.patch('allura.lib.search.url')
    @mock.patch('allura.lib.search.request')
    def test_excludes_private_tickets(self, req, url_fn, solr_search):
        req.GET = dict()
        req.path = '/search'
        url_fn.side_effect = ['s', 'd']
        solr_search.return_value = []
        with h.push_config(c, user=M.User.query.get(username='test-admin')):
            search_app(q='test', app=False)
        assert '-(private_b:true AND ticket_num_i:[* TO *])' in solr_search.call_args.kwargs['fq']

    # NB: moderation-status and soft-delete filtering are covered with *real* model objects in
    # allura/tests/functional/test_search.py -- filter_unauthorized decides those from the live
    # artifact (isinstance(live, Post) etc), which mock.Mock stand-ins can't exercise.

    @mock.patch('allura.lib.search.g.solr.search')
    @mock.patch('allura.lib.search.url')
    @mock.patch('allura.lib.search.request')
    def test_hides_private_projects_from_non_members(self, req, url_fn, solr_search):
        req.GET = dict()
        req.path = '/search'
        url_fn.side_effect = ['s', 'd'] * 3
        p = M.Project.query.get(shortname='test')
        p.private = True
        doc = {
            'id': p.index_id(),
            'type_s': 'Project',
            'shortname_s': p.shortname,
            'neighborhood_id_s': str(p.neighborhood_id),
        }
        results = mock.Mock(hits=1, docs=[doc], highlighting={})
        results.__iter__ = lambda self: iter(results.docs)
        results.__len__ = lambda self: len(results.docs)
        solr_search.return_value = results

        with h.push_config(c, user=M.User.anonymous()):
            resp = search_app(q='test', app=False)
        assert resp['results'] == []
        assert resp['count'] == 0

        with h.push_config(c, user=M.User.query.get(username='test-admin')):
            resp = search_app(q='test', app=False)
        assert [d['id'] for d in resp['results']] == [doc['id']]
        assert resp['count'] == 1

    @mock.patch('allura.lib.search.g.solr.search')
    @mock.patch('allura.lib.search.url')
    @mock.patch('allura.lib.search.request')
    def test_hides_deleted_project_even_from_admin(self, req, url_fn, solr_search):
        req.GET = dict()
        req.path = '/search'
        url_fn.side_effect = ['s', 'd']
        p = M.Project.query.get(shortname='test')
        p.deleted = True
        doc = {
            'id': p.index_id(),
            'type_s': 'Project',
            'shortname_s': p.shortname,
            'neighborhood_id_s': str(p.neighborhood_id),
        }
        results = mock.Mock(hits=1, docs=[doc], highlighting={})
        results.__iter__ = lambda self: iter(results.docs)
        results.__len__ = lambda self: len(results.docs)
        solr_search.return_value = results

        with h.push_config(c, user=M.User.query.get(username='test-admin')):
            resp = search_app(q='test', app=False)
        assert resp['results'] == []
        assert resp['count'] == 0

    @mock.patch('allura.lib.search.g.solr.search')
    @mock.patch('allura.lib.search.url')
    @mock.patch('allura.lib.search.request')
    def test_public_project_shown_to_anon(self, req, url_fn, solr_search):
        req.GET = dict()
        req.path = '/search'
        url_fn.side_effect = ['s', 'd']
        p = M.Project.query.get(shortname='test')
        assert not p.private
        doc = {
            'id': p.index_id(),
            'type_s': 'Project',
            'shortname_s': p.shortname,
            'neighborhood_id_s': str(p.neighborhood_id),
        }
        results = mock.Mock(hits=1, docs=[doc], highlighting={})
        results.__iter__ = lambda self: iter(results.docs)
        results.__len__ = lambda self: len(results.docs)
        solr_search.return_value = results

        with h.push_config(c, user=M.User.anonymous()):
            resp = search_app(q='test', app=False)
        assert [d['id'] for d in resp['results']] == [doc['id']]

    @mock.patch('allura.lib.search.g.solr.search')
    @mock.patch('allura.lib.search.url')
    @mock.patch('allura.lib.search.request')
    def test_project_lookup_scoped_by_neighborhood(self, req, url_fn, solr_search):
        # a Solr doc's shortname_s alone isn't a safe lookup key: shortname is only unique
        # per-neighborhood, so a same-named project in a different neighborhood must not be
        # mistaken for the (private) one actually indexed
        req.GET = dict()
        req.path = '/search'
        url_fn.side_effect = ['s', 'd']
        p = M.Project.query.get(shortname='test')
        p.private = True
        doc = {
            'id': p.index_id(),
            'type_s': 'Project',
            'shortname_s': p.shortname,
            'neighborhood_id_s': str(bson.ObjectId()),  # doesn't match any real project
        }
        results = mock.Mock(hits=1, docs=[doc], highlighting={})
        results.__iter__ = lambda self: iter(results.docs)
        results.__len__ = lambda self: len(results.docs)
        solr_search.return_value = results

        with h.push_config(c, user=M.User.query.get(username='test-admin')):
            resp = search_app(q='test', app=False)
        # can't resolve a project matching both fields -> fails closed, doesn't fall back
        # to a shortname-only match against the real (different-neighborhood) private project
        assert resp['results'] == []

    def test_escape_solr_arg(self):
        text = 'some: weird "text" with symbols'
        escaped_text = escape_solr_arg(text)
        assert escaped_text == r'some\: weird \"text\" with symbols'

    def test_quote_solr_arg(self):
        assert quote_solr_arg('a/b#x) || *:* || (y') == '"a/b#x) || *:* || (y"'
        assert quote_solr_arg('some "text" with \\ backslash') == r'"some \"text\" with \\ backslash"'

    def test_escape_solr_arg_with_backslash(self):
        text = 'some: weird "text" with \\ backslash'
        escaped_text = escape_solr_arg(text)
        assert escaped_text == r'some\: weird \"text\" with \\ backslash'
