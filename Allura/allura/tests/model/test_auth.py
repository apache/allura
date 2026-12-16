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

"""
Model tests for auth
"""

import base64
import textwrap
from datetime import datetime, timedelta

import pytest
from bson import Binary, ObjectId
from tg import tmpl_context as c, app_globals as g
from webob import Request
from mock import patch, Mock

from ming.odm.odmsession import ThreadLocalODMSession
from ming.odm import session, state

from allura import model as M
from allura.lib import helpers as h
from allura.lib import plugin
from allura.lib import search_tokens
from allura.tests import decorators as td
from alluratest.controller import setup_basic_test, setup_global_objects, setup_functional_test


class TestAuth:

    def setup_method(self):
        setup_basic_test()
        setup_global_objects()

    def test_email_address(self):
        addr = M.EmailAddress(email='test_admin@domain.net',
                              claimed_by_user_id=c.user._id)
        ThreadLocalODMSession.flush_all()
        assert addr.claimed_by_user() == c.user
        addr2 = M.EmailAddress.create('test@domain.net')
        addr3 = M.EmailAddress.create('test_admin@domain.net')
        ThreadLocalODMSession.flush_all()

        # Duplicate emails are allowed, until the email is confirmed
        assert addr3 is not addr

        assert addr2 is not addr
        assert addr2
        addr4 = M.EmailAddress.create('test@DOMAIN.NET')
        assert addr4 is not addr2

        assert addr is c.user.address_object('test_admin@domain.net')
        c.user.claim_address('test@DOMAIN.NET')
        assert 'test@domain.net' in c.user.email_addresses

    def test_email_address_stores_encrypted_email(self):
        addr = M.EmailAddress.create('test@DOMAIN.NET')
        direct_addr = M.EmailAddress(email='direct@example.net')
        ThreadLocalODMSession.flush_all()

        assert addr.email == 'test@domain.net'
        assert addr.email_encrypted == M.EmailAddress.encr('test@domain.net')
        assert direct_addr.email_encrypted == M.EmailAddress.encr('direct@example.net')
        assert 'email' not in state(addr).document
        assert 'email' not in state(direct_addr).document

    def selftest_email_address_lookup_helpers():
        addr = M.EmailAddress.create('TEST@DOMAIN.NET')
        nobody = M.EmailAddress.create('nobody@example.com')
        ThreadLocalODMSession.flush_all()
        assert addr.email == 'TEST@domain.net'

        assert M.EmailAddress.get(email='TEST@DOMAIN.NET') == addr
        assert M.EmailAddress.get(email='TEST@domain.net') == addr
        assert M.EmailAddress.get(email='test@domain.net') is None
        assert M.EmailAddress.get(email=None) is None
        assert M.EmailAddress.get(email='nobody@example.com') == nobody
        # invalid email returns None, but not nobody@example.com as before
        assert M.EmailAddress.get(email='invalid') is None

        assert M.EmailAddress.find(dict(email='TEST@DOMAIN.NET')).all() == [addr]
        assert M.EmailAddress.find(dict(email='TEST@domain.net')).all() == [addr]
        assert M.EmailAddress.find(dict(email='test@domain.net')).all() == []
        assert M.EmailAddress.find(dict(email=None)).all() == []
        assert M.EmailAddress.find(dict(email='nobody@example.com')).all() == [nobody]
        # invalid email returns empty query, but not nobody@example.com as before
        assert M.EmailAddress.find(dict(email='invalid')).all() == []

    def test_email_address_canonical(self):
        assert M.EmailAddress.canonical('nobody@EXAMPLE.COM') == \
            'nobody@example.com'
        assert M.EmailAddress.canonical('nobody@example.com') == \
            'nobody@example.com'
        assert M.EmailAddress.canonical('I Am Nobody <nobody@example.com>') == \
            'nobody@example.com'
        assert M.EmailAddress.canonical('  nobody@example.com\t') == \
            'nobody@example.com'
        assert M.EmailAddress.canonical('I Am@Nobody <nobody@example.com> ') == \
            'nobody@example.com'
        assert M.EmailAddress.canonical(' No@body <no@body@example.com> ') == \
            'no@body@example.com'
        assert M.EmailAddress.canonical('no@body@example.com') == \
            'no@body@example.com'
        assert M.EmailAddress.canonical('invalid') is None

    def test_email_address_send_verification_link(self):
        addr = M.EmailAddress(email='test_admin@domain.net',
                              claimed_by_user_id=c.user._id)

        addr.send_verification_link()

        with patch('allura.tasks.mail_tasks.smtp_client._client') as _client:
            M.MonQTask.run_ready()
        return_path, rcpts, body = _client.sendmail.call_args[0]
        assert rcpts == ['test_admin@domain.net']

    def test_email_address_confirmed_date_with_fallback(self):
        assert M.EmailAddress().confirmed_date_with_fallback is None

        test_date = datetime(2025, 1, 1)

        assert M.EmailAddress(confirmed_date=test_date).confirmed_date_with_fallback == test_date

        assert M.EmailAddress(
            _id=ObjectId.from_datetime(test_date),
            confirmed=False,
        ).confirmed_date_with_fallback is None

        assert M.EmailAddress(
            _id=ObjectId.from_datetime(test_date),
            confirmed=True,
        ).confirmed_date_with_fallback == test_date

    @td.with_user_project('test-admin')
    def test_user(self):
        assert c.user.url() .endswith('/u/test-admin/')
        assert c.user.script_name .endswith('/u/test-admin/')
        assert ({p.shortname for p in c.user.my_projects()} ==
                {'test', 'test2', 'u/test-admin', 'adobe-1', '--init--'})
        # delete one of the projects and make sure it won't appear in my_projects()
        p = M.Project.query.get(shortname='test2')
        p.deleted = True
        ThreadLocalODMSession.flush_all()
        assert ({p.shortname for p in c.user.my_projects()} ==
                {'test', 'u/test-admin', 'adobe-1', '--init--'})
        u = M.User.register(dict(
            username='nosetest-user'))
        ThreadLocalODMSession.flush_all()
        assert u.reg_date
        assert u.private_project().shortname == 'u/nosetest-user'
        roles = g.credentials.user_roles(
            u._id, project_id=u.private_project().root_project._id)
        assert len(roles) == 3, roles
        u.set_password('foo')
        provider = plugin.LocalAuthenticationProvider(Request.blank('/'))
        assert provider.validate_password(u, 'foo')
        assert not provider.validate_password(u, 'foobar')
        u.set_password('foobar')
        assert provider.validate_password(u, 'foobar')
        assert not provider.validate_password(u, 'foo')

    def test_user_project_creates_on_demand(self):
        u = M.User.register(dict(username='foobar123'), make_project=False)
        ThreadLocalODMSession.flush_all()
        assert not M.Project.query.get(shortname='u/foobar123')
        assert u.private_project()
        assert M.Project.query.get(shortname='u/foobar123')

    def test_user_project_already_deleted_creates_on_demand(self):
        u = M.User.register(dict(username='foobar123'), make_project=True)
        p = M.Project.query.get(shortname='u/foobar123')
        p.deleted = True
        ThreadLocalODMSession.flush_all()
        assert not M.Project.query.get(shortname='u/foobar123', deleted=False)
        assert u.private_project()
        ThreadLocalODMSession.flush_all()
        assert M.Project.query.get(shortname='u/foobar123', deleted=False)

    def test_user_project_does_not_create_on_demand_for_disabled_user(self):
        u = M.User.register(
            dict(username='foobar123', disabled=True), make_project=False)
        ThreadLocalODMSession.flush_all()
        assert not u.private_project()
        assert not M.Project.query.get(shortname='u/foobar123')

    def test_user_project_does_not_create_on_demand_for_anonymous_user(self):
        u = M.User.anonymous()
        ThreadLocalODMSession.flush_all()
        assert not u.private_project()
        assert not M.Project.query.get(shortname='u/anonymous')
        assert not M.Project.query.get(shortname='u/*anonymous')

    @patch('allura.model.auth.log')
    def test_user_by_email_address(self, log):
        u1 = M.User.register(dict(username='abc1'), make_project=False)
        u2 = M.User.register(dict(username='abc2'), make_project=False)
        addr1 = M.EmailAddress(email='abc123@abc.me', confirmed=True,
                               claimed_by_user_id=u1._id)
        addr2 = M.EmailAddress(email='abc123@abc.me', confirmed=True,
                               claimed_by_user_id=u2._id)
        # both users are disabled
        u1.disabled, u2.disabled = True, True
        ThreadLocalODMSession.flush_all()
        assert M.User.by_email_address('abc123@abc.me') is None
        assert log.warning.call_count == 0

        # only u2 is active
        u1.disabled, u2.disabled = True, False
        ThreadLocalODMSession.flush_all()
        assert M.User.by_email_address('abc123@abc.me') == u2
        assert log.warning.call_count == 0

        # both are active
        u1.disabled, u2.disabled = False, False
        ThreadLocalODMSession.flush_all()
        assert M.User.by_email_address('abc123@abc.me') in [u1, u2]
        assert log.warning.call_count == 1

        # invalid email returns None, but not user which claimed
        # nobody@example.com as before
        nobody = M.EmailAddress(email='nobody@example.com', confirmed=True,
                                claimed_by_user_id=u1._id)
        ThreadLocalODMSession.flush_all()
        assert M.User.by_email_address('nobody@example.com') == u1
        assert M.User.by_email_address('invalid') is None

    def test_user_equality(self):
        assert M.User.by_username('test-user') == M.User.by_username('test-user')
        assert M.User.anonymous() == M.User.anonymous()
        assert M.User.by_username('*anonymous') == M.User.anonymous()

        assert M.User.by_username('test-user') != M.User.by_username('test-admin')
        assert M.User.by_username('test-user') != M.User.anonymous()
        assert M.User.anonymous() is not None
        assert M.User.anonymous() != 12345
        assert M.User.anonymous() != M.User()

    def test_user_hash(self):
        assert M.User.by_username('test-user') in {M.User.by_username('test-user')}
        assert M.User.anonymous() in {M.User.anonymous()}
        assert M.User.by_username('*anonymous') in {M.User.anonymous()}

        assert M.User.by_username('test-user') not in {M.User.by_username('test-admin')}
        assert M.User.anonymous() not in {M.User.by_username('test-admin')}
        assert M.User.anonymous() not in {0, None}

    def test_project_role(self):
        role = M.ProjectRole(project_id=c.project._id, name='test_role')
        M.ProjectRole.by_user(c.user, upsert=True).roles.append(role._id)
        ThreadLocalODMSession.flush_all()
        roles = g.credentials.user_roles(
            c.user._id, project_id=c.project.root_project._id)
        roles_ids = [r['_id'] for r in roles]
        roles = M.ProjectRole.query.find({'_id': {'$in': roles_ids}})
        for pr in roles:
            assert pr.display()
            assert pr.special
            assert pr.user in (c.user, None, M.User.anonymous())

    def test_default_project_roles(self):
        roles = {
            pr.name: pr
            for pr in M.ProjectRole.query.find(dict(
                project_id=c.project._id)).all()
            if pr.name}
        assert 'Admin' in list(roles.keys()), list(roles.keys())
        assert 'Developer' in list(roles.keys()), list(roles.keys())
        assert 'Member' in list(roles.keys()), list(roles.keys())
        assert roles['Developer']._id in roles['Admin'].roles
        assert roles['Member']._id in roles['Developer'].roles

        # There're 1 user assigned to project, represented by
        # relational (vs named) ProjectRole's
        assert len(roles) == M.ProjectRole.query.find(dict(
            project_id=c.project._id)).count() - 1

    def test_email_address_claimed_by_user(self):
        addr = M.EmailAddress(email='test_admin@domain.net',
                              claimed_by_user_id=c.user._id)
        c.user.disabled = True
        ThreadLocalODMSession.flush_all()
        assert addr.claimed_by_user() is None

    @td.with_user_project('test-admin')
    def test_user_projects_by_role(self):
        assert ({p.shortname for p in c.user.my_projects()} ==
                {'test', 'test2', 'u/test-admin', 'adobe-1', '--init--'})
        assert ({p.shortname for p in c.user.my_projects_by_role_name('Admin')} ==
                {'test', 'test2', 'u/test-admin', 'adobe-1', '--init--'})
        # Remove admin access from c.user to test2 project
        project = M.Project.query.get(shortname='test2')
        admin_role = M.ProjectRole.by_name('Admin', project)
        developer_role = M.ProjectRole.by_name('Developer', project)
        user_role = M.ProjectRole.by_user(c.user, project=project, upsert=True)
        user_role.roles.remove(admin_role._id)
        user_role.roles.append(developer_role._id)
        ThreadLocalODMSession.flush_all()
        g.credentials.clear()
        assert ({p.shortname for p in c.user.my_projects()} ==
                {'test', 'test2', 'u/test-admin', 'adobe-1', '--init--'})
        assert ({p.shortname for p in c.user.my_projects_by_role_name('Admin')} ==
                {'test', 'u/test-admin', 'adobe-1', '--init--'})

    @td.with_user_project('test-admin')
    def test_user_projects_unnamed(self):
        """
        Confirm that spurious ProjectRoles associating a user with
        a project to which they do not belong to any named group
        don't cause the user to count as a member of the project.
        """
        sub1 = M.Project.query.get(shortname='test/sub1')
        M.ProjectRole(
            user_id=c.user._id,
            project_id=sub1._id)
        ThreadLocalODMSession.flush_all()
        project_names = [p.shortname for p in c.user.my_projects()]
        assert 'test/sub1' not in project_names
        assert 'test' in project_names

    @patch.object(g, 'user_message_max_messages', 3)
    def test_check_sent_user_message_times(self):
        user1 = M.User.register(dict(username='test-user'), make_project=False)
        time1 = datetime.utcnow() - timedelta(minutes=30)
        time2 = datetime.utcnow() - timedelta(minutes=45)
        time3 = datetime.utcnow() - timedelta(minutes=70)
        user1.sent_user_message_times = [time1, time2, time3]
        assert user1.can_send_user_message()
        assert len(user1.sent_user_message_times) == 2
        user1.sent_user_message_times.append(
            datetime.utcnow() - timedelta(minutes=15))
        assert not user1.can_send_user_message()

    @td.with_user_project('test-admin')
    def test_user_track_active(self):
        # without this session flushing inside track_active raises Exception
        setup_functional_test()
        c.user = M.User.by_username('test-admin')

        assert c.user.last_access['session_date'] is None
        assert c.user.last_access['session_ip'] is None
        assert c.user.last_access['session_ua'] is None

        req = Mock(headers={'User-Agent': 'Mozilla/browser'}, remote_addr='addr')
        c.user.track_active(req)
        c.user = M.User.by_username(c.user.username)
        assert c.user.last_access['session_date'] is not None
        assert c.user.last_access['session_ip'] == 'addr'
        assert c.user.last_access['session_ua'] == 'Mozilla/browser'

        # ensure that session activity tracked with a whole-day granularity
        prev_date = c.user.last_access['session_date']
        c.user.track_active(req)
        c.user = M.User.by_username(c.user.username)
        assert c.user.last_access['session_date'] == prev_date
        yesterday = datetime.utcnow() - timedelta(1)
        c.user.last_access['session_date'] = yesterday
        session(c.user).flush(c.user)
        c.user.track_active(req)
        c.user = M.User.by_username(c.user.username)
        assert c.user.last_access['session_date'] > yesterday

        # ...or if IP or User Agent has changed
        req.remote_addr = 'new addr'
        c.user.track_active(req)
        c.user = M.User.by_username(c.user.username)
        assert c.user.last_access['session_ip'] == 'new addr'
        assert c.user.last_access['session_ua'] == 'Mozilla/browser'
        req.headers['User-Agent'] = 'Mozilla/new browser'
        c.user.track_active(req)
        c.user = M.User.by_username(c.user.username)
        assert c.user.last_access['session_ip'] == 'new addr'
        assert c.user.last_access['session_ua'] == 'Mozilla/new browser'

    def test_user_index(self):
        c.user.email_addresses = ['email1', 'email2']
        c.user.set_pref('email_address', 'email2')
        idx = c.user.index()
        assert idx['id'] == c.user.index_id()
        assert idx['title'] == 'User'
        assert idx['type_s'] == 'User'
        assert 'email_address_s' not in idx
        # plaintext copies are gone (SF-11256 part 2)
        for key in ('username_s', 'url_s', 'email_addresses_t', 'display_name_t',
                    'last_access_login_ip_s', 'last_access_session_ip_s'):
            assert key not in idx
        assert 'last_password_updated_dt' in idx
        assert idx['disabled_b'] is False
        assert 'results_per_page_i' in idx
        assert 'email_format_s' in idx
        assert 'disable_user_messages_b' in idx
        assert 'skills_t' in idx
        assert 'last_access_login_date_dt' in idx
        assert 'last_access_session_date_dt' in idx
        # unsearched PII is no longer indexed
        for key in ('sex_s', 'birthdate_dt', 'localization_s', 'timezone_s', 'socialnetworks_t',
                    'telnumbers_t', 'webpages_t', 'last_access_login_ua_t', 'last_access_session_ua_t'):
            assert key not in idx
        # provided bby auth provider
        assert 'user_registration_date_dt' in idx
        assert idx['title'] == 'User'

    def test_display_name_is_stored_encrypted(self):
        user = M.User(username='encrypted-display-name-test',
                      display_name='Encrypted Display Name')
        ThreadLocalODMSession.flush_all()

        assert user.display_name == 'Encrypted Display Name'
        assert user.get_pref('display_name') == 'Encrypted Display Name'
        assert user.display_name_encrypted
        assert user.display_name_encrypted == M.User.encr('Encrypted Display Name')
        assert M.User.decr(user.display_name_encrypted) == 'Encrypted Display Name'
        assert user.display_name_encrypted != 'Encrypted Display Name'
        assert 'display_name' not in user.__dict__['__ming__'].state.document

        user = M.User.query.get(
            display_name_encrypted=M.User.encr('Encrypted Display Name'))
        assert user.username == 'encrypted-display-name-test'

    def test_email_addresses_encrypted_is_populated_on_creation(self):
        user = M.User(
            username='email-addresses-encrypted-create-test',
            email_addresses=['primary@example.com', None, 'secondary@example.com'])
        ThreadLocalODMSession.flush_all()

        expected_encrypted = [
            M.User.encr('primary@example.com'),
            None,
            M.User.encr('secondary@example.com'),
        ]
        assert user.email_addresses == ['primary@example.com', None, 'secondary@example.com']
        assert user.email_addresses_encrypted == expected_encrypted
        assert 'email_addresses' not in state(user).document
        assert state(user).document['email_addresses_encrypted'] == expected_encrypted

    def test_email_addresses_encrypted_is_synced_on_update(self):
        user = M.User(
            username='email-addresses-encrypted-update-test',
            email_addresses=['keep@example.com', 'remove@example.com'])
        ThreadLocalODMSession.flush_all()

        user.email_addresses.append('add@example.com')
        user.email_addresses.remove('remove@example.com')
        ThreadLocalODMSession.flush_all()

        expected_encrypted = [
            M.User.encr('keep@example.com'),
            M.User.encr('add@example.com'),
        ]
        assert user.email_addresses == ['keep@example.com', 'add@example.com']
        assert user.email_addresses_encrypted == expected_encrypted
        assert 'email_addresses' not in state(user).document
        assert state(user).document['email_addresses_encrypted'] == expected_encrypted

    def test_preference_email_address_is_stored_encrypted_on_creation(self):
        user = M.User(
            username='preference-email-address-encrypted-create-test',
            preferences={'email_address': 'primary@example.com'})
        ThreadLocalODMSession.flush_all()

        raw_preferences = state(user).document['preferences']
        assert user.get_pref('email_address') == 'primary@example.com'
        assert 'email_address' not in raw_preferences
        assert raw_preferences['email_address_encrypted'] == M.User.encr('primary@example.com')
        assert M.User.decr(raw_preferences['email_address_encrypted']) == 'primary@example.com'

    def test_preference_email_address_updates_encrypted_field(self):
        user = M.User(
            username='preference-email-address-encrypted-update-test',
            preferences={'email_address': 'old@example.com'})
        ThreadLocalODMSession.flush_all()

        user.set_pref('email_address', 'new@example.com')
        ThreadLocalODMSession.flush_all()

        raw_preferences = state(user).document['preferences']
        assert user.get_pref('email_address') == 'new@example.com'
        assert 'email_address' not in raw_preferences
        assert raw_preferences['email_address_encrypted'] == M.User.encr('new@example.com')
        assert M.User.decr(raw_preferences['email_address_encrypted']) == 'new@example.com'

    def test_set_tool_data_can_dual_write_encrypted_values(self):
        user = M.User(
            username='tool-data-encrypted-setter-test',
            tool_data={'test_tool': {'unrelated': 'keep'}},
        )
        user.set_tool_data(
            'test_tool',
            encrypt=True,
            store_plaintext=True,
            field='field value',
            optional_field=None,
            empty_field='',
        )
        user.set_tool_data(
            'other_tool', encrypt=True, store_plaintext=True, field='another field value')
        user.set_tool_data('test_tool', public_value='public value')
        ThreadLocalODMSession.flush_all()

        tool_data = state(user).document['tool_data']
        assert tool_data['test_tool']['field'] == 'field value'
        assert tool_data['test_tool']['field_encrypted'] == M.User.encr('field value')
        assert tool_data['test_tool']['optional_field'] is None
        assert tool_data['test_tool']['optional_field_encrypted'] is None
        assert tool_data['test_tool']['empty_field'] == ''
        assert tool_data['test_tool']['empty_field_encrypted'] == M.User.encr('')
        assert tool_data['other_tool']['field'] == 'another field value'
        assert tool_data['other_tool']['field_encrypted'] == M.User.encr('another field value')
        assert tool_data['test_tool']['public_value'] == 'public value'
        assert 'public_value_encrypted' not in tool_data['test_tool']
        assert tool_data['test_tool']['unrelated'] == 'keep'

    def test_set_tool_data_stores_only_encrypted_values_by_default(self):
        user = M.User(
            username='tool-data-encrypted-only-setter-test',
            tool_data={'test_tool': {'field': 'old field'}},
        )

        user.set_tool_data(
            'test_tool',
            encrypt=True,
            field='new field',
        )
        ThreadLocalODMSession.flush_all()

        tool_data = state(user).document['tool_data']['test_tool']
        assert 'field' not in tool_data
        assert tool_data['field_encrypted'] == M.User.encr('new field')
        assert user.get_tool_data('test_tool', 'field') == 'new field'

    def test_get_tool_data_automatically_decrypts_encrypted_values(self):
        user = M.User(
            username='tool-data-encrypted-getter-test',
            tool_data={'test_tool': {
                'field': 'old field',
                'field_encrypted': M.User.encr('new field'),
                'encrypted_only_encrypted': M.User.encr('encrypted-only value'),
                'optional_field': 'old optional value',
                'optional_field_encrypted': None,
                'empty_field': 'old nonempty value',
                'empty_field_encrypted': M.User.encr(''),
            }},
        )

        assert user.get_tool_data('test_tool', 'field') == 'new field'
        assert user.get_tool_data('test_tool', 'encrypted_only') == 'encrypted-only value'
        assert user.get_tool_data('test_tool', 'optional_field', 'default') is None
        assert user.get_tool_data('test_tool', 'empty_field') == ''

    def test_get_tool_data_falls_back_to_plaintext(self):
        user = M.User(
            username='tool-data-plaintext-getter-test',
            tool_data={'test_tool': {'field': 'field value'}},
        )

        assert user.get_tool_data('test_tool', 'field') == 'field value'
        assert user.get_tool_data('test_tool', 'missing', 'default') == 'default'

    def test_personal_data_fields_are_stored_encrypted_on_creation(self):
        user = M.User(
            username='personal-data-encrypted-create-test',
            last_access={
                'login_ip': '192.0.2.1',
                'session_ip': '198.51.100.1',
            },
            socialnetworks=[
                {'socialnetwork': 'Mastodon', 'accounturl': 'https://example.com/@user'},
                {'socialnetwork': 'Other', 'accounturl': None},
            ],
            telnumbers=['+1-555-0100', None],
        )
        ThreadLocalODMSession.flush_all()

        assert user.last_access['login_ip'] == '192.0.2.1'
        assert user.last_access['session_ip'] == '198.51.100.1'
        assert user.socialnetworks[0]['accounturl'] == 'https://example.com/@user'
        assert user.socialnetworks[1]['accounturl'] is None
        assert user.telnumbers == ['+1-555-0100', None]

        document = state(user).document
        assert 'login_ip' not in document['last_access']
        assert document['last_access']['login_ip_encrypted'] == M.User.encr('192.0.2.1')
        assert 'session_ip' not in document['last_access']
        assert document['last_access']['session_ip_encrypted'] == M.User.encr('198.51.100.1')
        assert 'accounturl' not in document['socialnetworks'][0]
        assert document['socialnetworks'][0]['accounturl_encrypted'] == M.User.encr(
            'https://example.com/@user')
        assert 'accounturl' not in document['socialnetworks'][1]
        assert document['socialnetworks'][1]['accounturl_encrypted'] is None
        assert 'telnumbers' not in document
        assert document['telnumbers_encrypted'] == [M.User.encr('+1-555-0100'), None]

    def test_personal_data_fields_stay_encrypted_on_update(self):
        user = M.User(
            username='personal-data-encrypted-update-test',
            last_access={
                'login_ip': '192.0.2.2',
                'session_ip': '198.51.100.2',
            },
            socialnetworks=[
                {'socialnetwork': 'Mastodon', 'accounturl': 'https://old.example/@user'},
                {'socialnetwork': 'Other', 'accounturl': 'https://remove.example/user'},
            ],
            telnumbers=['+1-555-0101', '+1-555-0102'],
        )
        ThreadLocalODMSession.flush_all()

        assert user.telnumbers_encrypted == [
            M.User.encr('+1-555-0101'),
            M.User.encr('+1-555-0102'),
        ]
        user.last_access['login_ip'] = '203.0.113.2'
        user.last_access['session_ip'] = None
        user.socialnetworks[0]['accounturl'] = 'https://new.example/@user'
        user.socialnetworks.pop()
        user.telnumbers.remove('+1-555-0101')
        user.telnumbers.append('+1-555-0103')
        ThreadLocalODMSession.flush_all()

        assert user.last_access['login_ip'] == '203.0.113.2'
        assert user.last_access['session_ip'] is None
        assert user.socialnetworks[0]['accounturl'] == 'https://new.example/@user'
        assert user.telnumbers == ['+1-555-0102', '+1-555-0103']

        document = state(user).document
        assert 'login_ip' not in document['last_access']
        assert document['last_access']['login_ip_encrypted'] == M.User.encr('203.0.113.2')
        assert 'session_ip' not in document['last_access']
        assert document['last_access']['session_ip_encrypted'] is None
        assert len(document['socialnetworks']) == 1
        assert 'accounturl' not in document['socialnetworks'][0]
        assert document['socialnetworks'][0]['accounturl_encrypted'] == M.User.encr(
            'https://new.example/@user')
        assert 'telnumbers' not in document
        assert document['telnumbers_encrypted'] == [
            M.User.encr('+1-555-0102'),
            M.User.encr('+1-555-0103'),
        ]

    def test_user_login_details_ip_is_stored_encrypted(self):
        detail = M.UserLoginDetails(
            user_id=c.user._id,
            ip='192.0.2.3',
            ua='PersonalDataEncryptionTest/1.0',
        )
        session(detail).flush(detail)

        assert detail.ip == '192.0.2.3'
        assert detail.ip_encrypted == M.UserLoginDetails.encr('192.0.2.3')
        assert 'ip' not in state(detail).document

        detail.ip = '203.0.113.3'
        session(detail).flush(detail)

        assert detail.ip == '203.0.113.3'
        assert detail.ip_encrypted == M.UserLoginDetails.encr('203.0.113.3')
        assert 'ip' not in state(detail).document

    def test_user_login_details_unique_index_uses_encrypted_ip(self):
        assert M.UserLoginDetails.__mongometa__.unique_indexes == [
            ('user_id', 'ip_encrypted', 'ua'),
        ]

    def test_set_display_name_pref_updates_encrypted_field_and_cache(self):
        user = M.User(username='display-name-cache-test',
                      display_name='Original Display Name')
        ThreadLocalODMSession.flush_all()
        original_encrypted_display_name = user.display_name_encrypted

        assert user.display_name == 'Original Display Name'
        assert user._cache_display_name == 'Original Display Name'

        user.set_pref('display_name', 'Updated Display Name')

        assert not hasattr(user, '_cache_display_name')
        assert user.display_name_encrypted != original_encrypted_display_name
        assert user.display_name_encrypted == M.User.encr('Updated Display Name')
        assert user.display_name == 'Updated Display Name'
        assert user.get_pref('display_name') == 'Updated Display Name'

    def test_user_index_none_values(self):
        c.user.email_addresses = [None]
        c.user.set_pref('telnumbers', [None])
        c.user.set_pref('webpages', [None])
        idx = c.user.index()
        assert idx['email_addresses_enc_ss'] == []
        assert idx['email_domains_enc_ss'] == []


class TestUserSearchTokens:

    def setup_method(self):
        setup_basic_test()
        setup_global_objects()

    @staticmethod
    def decrypt_tokens(tokens):
        return [M.User.decr(Binary(base64.b64decode(t), 6)) for t in tokens]

    def test_index_has_encrypted_search_fields(self):
        c.user.email_addresses = ['Jane.Doe@Mail.Foo.tw', 'Name <jane@example.com>', 'not-an-address']
        c.user.set_pref('display_name', "Jane O'Doe")
        c.user.last_access['login_ip'] = '::ffff:192.0.2.1'
        c.user.last_access['session_ip'] = None
        idx = c.user.index()
        assert self.decrypt_tokens(idx['email_addresses_enc_ss']) == ['jane.doe@mail.foo.tw', 'jane@example.com']
        assert self.decrypt_tokens(idx['email_domains_enc_ss']) == [
            'mail.foo.tw', 'foo.tw', 'tw', 'example.com', 'com']
        assert self.decrypt_tokens(idx['display_name_enc_ss']) == ['jane', 'o', 'doe']
        assert self.decrypt_tokens(idx['last_access_login_ip_enc_ss']) == ['192.0.2.1']
        assert idx['last_access_session_ip_enc_ss'] == []
        assert self.decrypt_tokens(idx['username_enc_ss']) == [c.user.username]
        assert self.decrypt_tokens(idx['email_local_parts_enc_ss']) == ['jane.doe', 'jane']

    def test_tokens_match_exact_query(self):
        tokenizers = M.User.search_tokenizers()
        assert self.decrypt_tokens(tokenizers['email_addresses_enc'](M.User, 'JANE@example.com')) == [
            'jane@example.com']
        assert self.decrypt_tokens(tokenizers['email_domains_enc'](M.User, '@Mail.Foo.tw')) == ['mail.foo.tw']
        assert self.decrypt_tokens(tokenizers['display_name_enc'](M.User, 'Jane Doe')) == ['jane', 'doe']
        assert self.decrypt_tokens(tokenizers['username_enc'](M.User, ' Test-Admin ')) == ['test-admin']
        assert self.decrypt_tokens(tokenizers['email_local_parts_enc'](M.User, 'Jane.Doe')) == ['jane.doe']
        assert self.decrypt_tokens(tokenizers['last_access_session_ip_enc'](M.User, '192.0.2.1')) == [
            '192.0.2.1']

    def test_encode_query_round_trip(self):
        qe = search_tokens.encode_query(M.User, 'jane@example.com')
        assert '/' not in qe and '+' not in qe and '@' not in qe
        assert search_tokens.decode_query(M.User, qe) == 'jane@example.com'

    @pytest.mark.parametrize('qe', [
        'not a token!!',
        base64.urlsafe_b64encode(b'not encrypted').decode('ascii'),
        '',
    ])
    def test_decode_query_rejects_bad_token(self, qe):
        with pytest.raises(search_tokens.SearchInputError):
            search_tokens.decode_query(M.User, qe)


class TestEmailAddressDomains:

    def setup_method(self):
        setup_basic_test()
        setup_global_objects()

    @staticmethod
    def raw_domains(addr):
        raw = M.main_doc_session.db.email_address.find_one({'_id': addr._id})
        return [M.EmailAddress.decr(d) for d in raw['domains_encrypted']]

    def test_create_sets_domains_and_change_updates_them(self):
        addr = M.EmailAddress.create('Jane@Mail.Foo.tw')
        session(addr).flush(addr)
        assert self.raw_domains(addr) == ['mail.foo.tw', 'foo.tw', 'tw']

        addr.email = 'jane@other.example.org'
        session(addr).flush(addr)
        assert self.raw_domains(addr) == ['other.example.org', 'example.org', 'org']

    def test_find_by_domain_matches_full_and_parent_domains(self):
        addr = M.EmailAddress.create('jane@mail.lookup-test.tw')
        session(addr).flush(addr)

        def found(domain):
            return [a._id for a in M.EmailAddress.find_by_domain(domain).all()]

        assert found('mail.lookup-test.tw') == [addr._id]
        assert found('@Lookup-Test.TW.') == [addr._id]  # a parent domain, normalized like the index
        assert found('other-lookup-test.tw') == []
        assert found('jane@mail.lookup-test.tw') == []  # a domain only, not an address


class TestUserIndexHasNoPlaintextPII:
    """Made-up values for every PII field. None of them may reach the Solr doc, as a key or inside a value."""

    REMOVED_KEYS = (
        'username_s', 'url_s', 'email_addresses_t', 'email_address_s', 'display_name_t',
        'last_access_login_ip_s', 'last_access_session_ip_s', 'last_access_login_ua_t',
        'last_access_session_ua_t', 'telnumbers_t', 'socialnetworks_t', 'webpages_t',
        'birthdate_dt', 'sex_s', 'localization_s', 'timezone_s',
    )
    # lowercased, so they match in any case. Each is long or random enough not to occur by chance.
    NEEDLES = (
        'zq7xv2mkwp',  # username
        'ylvo', 'brqnte',  # display name words
        'ka9mw3-ttt', 'mbox-zz.example.org',  # first address: local part, domain
        'lp4zv8', 'dd-qq.example.net',  # primary address: local part, domain
        'lp4zv8@dd-qq.example.net',
        '198.51.100.23', '198.51.100.24',
        'zzua/9.4 qqtest',
        '555-0142-7731',
        'vx3q-site.example.com',
        'ww7qz',
        'qzlcity', 'qzlcountry',
        'etc/qzlxn',
        '1984-03-07',
    )

    def setup_method(self, method):
        setup_basic_test()
        setup_global_objects()

    def make_user(self):
        user = M.User(username='zq7xv2mkwp')
        session(user).flush(user)
        user.email_addresses = ['ka9mw3-ttt@mbox-zz.example.org', 'lp4zv8@dd-qq.example.net']
        user.set_pref('email_address', 'lp4zv8@dd-qq.example.net')
        user.set_pref('display_name', 'Ylvo Brqnte')
        user.set_pref('telnumbers', ['+1-555-0142-7731'])
        user.set_pref('webpages', ['https://vx3q-site.example.com/pq'])
        user.set_pref('socialnetworks', [{'socialnetwork': 'Other', 'accounturl': 'https://ww7qz.example/x'}])
        user.set_pref('birthdate', datetime(1984, 3, 7))
        user.set_pref('sex', 'Other')
        user.set_pref('localization', {'city': 'Qzlcity', 'country': 'Qzlcountry'})
        user.set_pref('timezone', 'Etc/Qzlxn')
        user.last_access['login_ip'] = '198.51.100.23'
        user.last_access['session_ip'] = '198.51.100.24'
        user.last_access['login_ua'] = 'ZzUa/9.4 Qqtest'
        user.last_access['session_ua'] = 'ZzUa/9.4 Qqtest'
        session(user).flush(user)
        return user

    @staticmethod
    def flatten(idx):
        values = []
        for value in idx.values():
            for item in (value if isinstance(value, list) else [value]):
                values.append(str(item).lower())
        return values

    def test_removed_keys_are_not_indexed(self):
        idx = self.make_user().index()
        for key in self.REMOVED_KEYS:
            assert key not in idx

    def test_no_plaintext_value_is_indexed(self):
        values = self.flatten(self.make_user().index())
        for needle in self.NEEDLES:
            assert not any(needle in value for value in values)


class TestAuditLog:

    @classmethod
    def setup_class(cls):
        setup_basic_test()
        setup_global_objects()

    def test_message_encrypted_storage(self):
        entry = M.AuditLog(message='Account disabled', event_type='account.disabled')
        for message in ['Account disabled', 'Account disabled by admin']:
            entry.message = message
            session(entry).flush(entry)
            raw = M.main_doc_session.db.audit_log.find_one({'_id': entry._id})
            assert 'message' not in raw
            assert entry.message == message
            assert isinstance(raw['message_encrypted'], Binary)
            assert M.AuditLog.decr(raw['message_encrypted']) == message
            assert raw['event_type'] == 'account.disabled'

    @pytest.mark.parametrize('message, arg, project_scoped, event_type, expected', [
        ('About user %s here', 'alice', True, None, 'project.user_mention.unclassified'),
        ('Comment: %s', 'Account disabled', False, None, None),
        ('Updated %s', 'description', True, None, None),
        ('Successful login %s', 'via password', False, 'auth.login.succeeded', 'auth.login.succeeded'),
    ])
    def test_log_event_type(self, message, arg, project_scoped, event_type, expected):
        entry = M.AuditLog.log(message, arg, user=c.user,
                               project=c.project if project_scoped else None,
                               event_type=event_type, url='/test')
        session(entry).flush(entry)
        assert M.main_doc_session.db.audit_log.find_one({'_id': entry._id})['event_type'] == expected

    def test_encrypted_message_read_and_update(self):
        entry_id = ObjectId()
        M.main_doc_session.db.audit_log.insert_one({'_id': entry_id, 'project_id': ObjectId(),
                                                    'message_encrypted': M.AuditLog.encr('add user alice to Developer')})
        entry = M.AuditLog.query.get(_id=entry_id)
        assert entry.message == 'add user alice to Developer'
        entry.url = '/updated'
        session(entry).flush(entry)
        raw = M.main_doc_session.db.audit_log.find_one({'_id': entry_id})
        assert M.AuditLog.decr(raw['message_encrypted']) == 'add user alice to Developer'
        assert raw['event_type'] == 'project.user_mention.unclassified'

    def test_message_html(self):
        al = h.auditlog_user('our message <script>alert(1)</script>')
        assert al.message == textwrap.dedent('''\
            IP Address: 127.0.0.1
            User-Agent: None
            our message <script>alert(1)</script>''')
        assert al.message_html == textwrap.dedent('''\
            IP Address: 127.0.0.1<br>
            User-Agent: None<br>
            <strong>our message &lt;script&gt;alert(1)&lt;/script&gt;</strong>''')
