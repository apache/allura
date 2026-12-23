# Licensed to the Apache Software Foundation (ASF) under one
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

import calendar
from base64 import b32encode, b64encode
from datetime import datetime, time, timedelta
from time import time as time_time
import json

from urllib.parse import urlparse, parse_qs
from urllib.parse import urlencode

from bson import ObjectId
import re

from ming.odm.odmsession import ThreadLocalODMSession, session
from tg import config, expose
from mock import patch, Mock
import mock
import pytest
import urllib3
import webtest
from oauthlib.oauth2.rfc6749.errors import InvalidRedirectURIError
from tg import tmpl_context as c, app_globals as g

from allura.controllers import rest as rest_controller
from allura.controllers.auth import OAuth2AuthorizationController
from allura.tests import TestController
from allura.tests import decorators as td
from allura.tests.decorators import audits, out_audits
from alluratest.controller import setup_trove_categories, TestRestApiBase, oauth1_webtest
from allura import model as M
from allura.model.oauth import dummy_oauths
from allura.lib import plugin
from allura.lib import helpers as h
from allura.lib import oauth2_clients
from allura.lib.multifactor import TotpService, RecoveryCodeService, EmailCodeAuthenticationService


def unentity(s):
    # flash messages are html-escaped, then json-encoded (which escapes the & too)
    return s.replace('\\u0026', '&').replace('&quot;', '"').replace('&#34;', '"')


def login(app, username='test-user', pwd='foo', query_string=''):
    extra = {'username': '*anonymous', 'REMOTE_ADDR': '127.0.0.1'}
    r = app.get('/auth/' + query_string, extra_environ=extra)
    f = r.forms[0]
    encoded = app.antispam_field_names(f)
    f[encoded['username']] = username
    f[encoded['password']] = pwd
    return f.submit(extra_environ={'username': '*anonymous'})


def logout(app, extra_environ=None, return_to=None, status=302):
    if '_csrf_token' not in app.cookies:
        app.get('/', extra_environ=extra_environ or {}).maybe_follow()
    params = {'_csrf_token': app.cookies['_csrf_token']}
    if return_to is not None:
        params['return_to'] = return_to
    return app.post('/auth/logout', params=params, extra_environ=extra_environ, status=status)


class TestAuth(TestController):
    def test_login(self):
        self.app.get('/auth/preferences/')  # establish _csrf_token cookie
        email = M.User.query.get(username='test-admin').email_addresses[0]
        r = self.app.post('/auth/send_verification_link', params=dict(a=email,
                                                                      _csrf_token=self.app.cookies['_csrf_token']))
        assert json.loads(self.webflash(r))['status'] == 'ok', self.webflash(r)

        ThreadLocalODMSession.flush_all()
        r = self.app.get('/auth/verify_addr', params=dict(a='foo'))
        assert json.loads(self.webflash(r))['status'] == 'error', self.webflash(r)
        ea = M.EmailAddress.find({'email': email}).first()
        with audits('Email address verified:', user=True, event_type='account.email.verified'):
            r = self.app.get('/auth/verify_addr', params=dict(a=ea.nonce))
            assert json.loads(self.webflash(r))['status'] == 'ok', self.webflash(r)

        with audits('Successful login', user=True, event_type='auth.login.succeeded'):
            r = self.app.post('/auth/do_login', params=dict(
                username='test-user', password='foo',
                _csrf_token=self.app.cookies['_csrf_token']),
                antispam=True).follow()
            assert r.headers['Location'] == 'http://localhost/dashboard'

        r = self.app.post('/auth/do_login', antispam=True, params=dict(
            username='test-user', password='foo', honey1='robot',  # bad honeypot value
            _csrf_token=self.app.cookies['_csrf_token']),
            extra_environ={'regular_antispam_err_handling_even_when_tests': 'true'},
            status=302)
        wf = json.loads(self.webflash(r))
        assert wf['status'] == 'error'
        assert wf['message'] == 'Spambot protection engaged'

        with audits('Failed login', user=True):
            r = self.app.post('/auth/do_login', antispam=True, extra_environ=dict(username='*anonymous'), params=dict(
                username='test-user', password='food',
                _csrf_token=self.app.cookies['_csrf_token']))
            assert 'Invalid login' in str(r)

        r = self.app.post('/auth/do_login', antispam=True, extra_environ=dict(username='*anonymous'), params=dict(
            username='test-usera', password='foo',
            _csrf_token=self.app.cookies['_csrf_token']))
        assert 'Invalid login' in str(r)

    def test_login_invalid_username(self):
        extra = {'username': '*anonymous'}
        r = self.app.get('/auth/', extra_environ=extra)
        f = r.forms[0]
        encoded = self.app.antispam_field_names(f)
        f[encoded['username']] = 'test@user.com'
        f[encoded['password']] = 'foo'
        r = f.submit(extra_environ={'username': '*anonymous'})
        r.mustcontain('Usernames only include small letters, ')

    def test_login_diff_ips_ok(self):
        # exercises AntiSpam.validate methods
        extra = {'username': '*anonymous', 'REMOTE_ADDR': '11.22.33.44'}
        r = self.app.get('/auth/', extra_environ=extra)

        f = r.forms[0]
        encoded = self.app.antispam_field_names(f)
        f[encoded['username']] = 'test-user'
        f[encoded['password']] = 'foo'
        with audits('Successful login', user=True):
            r = f.submit(extra_environ={'username': '*anonymous', 'REMOTE_ADDR': '11.22.33.99'})

    def test_login_diff_ips_bad(self):
        # exercises AntiSpam.validate methods
        extra = {'username': '*anonymous', 'REMOTE_ADDR': '24.52.32.123'}
        r = self.app.get('/auth/', extra_environ=extra)

        f = r.forms[0]
        encoded = self.app.antispam_field_names(f)
        f[encoded['username']] = 'test-user'
        f[encoded['password']] = 'foo'
        r = f.submit(extra_environ={'username': '*anonymous', 'REMOTE_ADDR': '11.22.33.99',
                                    'regular_antispam_err_handling_even_when_tests': 'true'},
                     status=302)
        wf = json.loads(self.webflash(r))
        assert wf['status'] == 'error'
        assert wf['message'] == 'Spambot protection engaged'

    @patch('allura.lib.plugin.AuthenticationProvider.hibp_password_check_enabled', Mock(return_value=True))
    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @pytest.mark.network
    def test_login_hibp_compromised_password_untrusted_client(self, sendsimplemail):
        # first & only login by this user, so won't have any trusted previous logins
        self.app.extra_environ = {'disable_auth_magic': 'True'}
        r = self.app.get('/auth/')
        f = r.forms[0]
        encoded = self.app.antispam_field_names(f)
        f[encoded['username']] = 'test-user'
        f[encoded['password']] = 'foo'

        with audits('Attempted login from untrusted location with password in HIBP breach database', user=True):
            r = f.submit(status=200)

        r.mustcontain('reset your password via email.')
        r.mustcontain('reset your password via email.<br>\nPlease check your email')

        args, kwargs = sendsimplemail.post.call_args
        assert sendsimplemail.post.call_count == 1
        assert kwargs['subject'] == 'Update your %s password' % config['site_name']
        assert '/auth/forgotten_password/' in kwargs['text']

        assert [] == M.UserLoginDetails.query.find().all()  # no records created

    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @pytest.mark.network
    def test_login_hibp_compromised_password_trusted_client(self, sendsimplemail):
        self.app.extra_environ = {'disable_auth_magic': 'True'}

        # regular login first, so IP address will be recorded and then trusted
        r = self.app.get('/auth/')
        f = r.forms[0]
        encoded = self.app.antispam_field_names(f)
        f[encoded['username']] = 'test-user'
        f[encoded['password']] = 'foo'
        with audits('Successful login', user=True):
            f.submit(status=302)
        logout(self.app)

        # this login will get caught by HIBP check, but trusted due to IP address being same
        with patch('allura.lib.plugin.AuthenticationProvider.hibp_password_check_enabled', Mock(return_value=True)):
            r = self.app.get('/auth/')
            f = r.forms[0]
            encoded = self.app.antispam_field_names(f)
            f[encoded['username']] = 'test-user'
            f[encoded['password']] = 'foo'

            with audits(r'Successful login but password in HIBP breach database, from trusted source '
                        r'\(reason: exact ip\)', user=True, event_type='auth.login.succeeded'):
                r = f.submit(status=302)

            assert r.session.get('pwd-expired')
            assert r.session.get('expired-reason') == 'hibp'
            assert r.location == 'http://localhost/auth/pwd_expired'

            r = r.follow()
            r.mustcontain('must be updated to be more secure')

            # changing password covered in TestPasswordExpire

    def test_login_disabled(self):
        u = M.User.query.get(username='test-user')
        u.disabled = True
        r = self.app.get('/auth/', extra_environ={'username': '*anonymous'})
        f = r.forms[0]
        encoded = self.app.antispam_field_names(f)
        f[encoded['username']] = 'test-user'
        f[encoded['password']] = 'foo'
        with audits('Failed login', user=True):
            r = f.submit(extra_environ={'username': '*anonymous'})

    def test_login_pending(self):
        u = M.User.query.get(username='test-user')
        u.pending = True
        r = self.app.get('/auth/', extra_environ={'username': '*anonymous'})
        f = r.forms[0]
        encoded = self.app.antispam_field_names(f)
        f[encoded['username']] = 'test-user'
        f[encoded['password']] = 'foo'
        with audits('Failed login', user=True):
            r = f.submit(extra_environ={'username': '*anonymous'})

    @pytest.mark.parametrize('old_algo', ['allura_sha256', 'sha512_crypt'])
    def test_login_old_password_hash(self, old_algo):
        u = M.User.query.get(username='test-user')
        u.password_algorithm = old_algo
        r = self.app.get('/auth/', extra_environ={'username': '*anonymous'})
        f = r.forms[0]
        encoded = self.app.antispam_field_names(f)
        f[encoded['username']] = 'test-user'
        f[encoded['password']] = 'foo'
        with audits('Successful login', 'Rehashed password automatically', user=True):
            r = f.submit(extra_environ={'username': '*anonymous'})

    def test_login_redirect(self):
        # show page
        r = self.app.get('/auth/', extra_environ={'username': '*anonymous'},
                         status=200)

        # already logged in, so redir
        r = self.app.get('/auth/', extra_environ={'username': 'test-admin'},
                         status=302)
        assert r.location == 'http://localhost/'

        # redir to requested location
        r = self.app.get('/auth/', extra_environ={'username': 'test-admin'},
                         params={'return_to': '/p/test/?a=b'},
                         status=302)
        assert r.location == 'http://localhost/p/test/?a=b'

        # no redirect loop on /auth/
        r = self.app.get('/auth/', extra_environ={'username': 'test-admin'},
                         params={'return_to': '/auth/'},
                         status=302)
        assert r.location == 'http://localhost/'

        # no external redirect
        r = self.app.get('/auth/', extra_environ={'username': 'test-admin'},
                         params={'return_to': 'http://example.com/x'},
                         status=302)
        assert r.location == 'http://localhost/'

    def test_auth_redirect_attack(self):
        payloads = [
            "https://evil.com", "http://evil.com",  # standard bad
            "//evil.com", "///evil.com", "////evil.com",  # no protocol
            "http:evil.com", "http:///evil.com", "http:////evil.com",  # http non-standard # of slashes
            "https:evil.com", "https:///evil.com", "https:////evil.com",  # https non-standard # of slashes
            # browsers treat "\\" as "/" and strip tab/CR/LF before parsing, so these reach evil.com too
            "/\\evil.com", "\\\\evil.com", "http:/\\evil.com",
            "/\t/evil.com", "http:/\t/evil.com", " //evil.com",
            # look like our own host, but aren't
            "http://localhost@evil.com/", "http://localhost.evil.com/",
            "https://localhost/p/test/",  # wrong protocol even rejected
        ]
        for p in payloads:
            r = self.app.get("/auth/", extra_environ={"username": "test-admin"}, params={"return_to": p}, status=302)
            loc = r.headers["Location"]
            assert loc == 'http://localhost/', f"payload={p!r} Location={loc!r}"

    def test_auth_redirect_ok(self):
        payloads = [
            "/p/test/",
            "http://localhost/p/test/",
        ]
        for p in payloads:
            r = self.app.get("/auth/", extra_environ={"username": "test-admin"}, params={"return_to": p}, status=302)
            loc = r.headers["Location"]
            assert loc == 'http://localhost/p/test/', f"payload={p!r} Location={loc!r}"

    def test_login_overlay(self):
        r = self.app.get('/auth/login_fragment/', extra_environ={'username': '*anonymous'})
        f = r.forms[0]
        encoded = self.app.antispam_field_names(f)
        f[encoded['username']] = 'test-user'
        f[encoded['password']] = 'foo'
        with audits('Successful login', user=True):
            r = f.submit(extra_environ={'username': '*anonymous'})

    def test_logout(self):
        self.app.extra_environ = {'disable_auth_magic': 'True'}
        nav_pattern = ('nav', {'class': 'nav-main'})
        r = self.app.get('/auth/')

        r = self.app.get('/auth/logout', status=302)
        assert r.location == 'http://localhost/'

        r = self.app.post('/auth/do_login', params=dict(
            username='test-user', password='foo',
            _csrf_token=self.app.cookies['_csrf_token']),
            extra_environ={'REMOTE_ADDR': '127.0.0.1'},
            antispam=True).follow().follow()

        logged_in_session = r.session['_id']
        links = r.html.find(*nav_pattern).find_all('a')
        assert links[-1].string == "Log Out"

        r = self.app.get('/auth/logout')
        assert 'Clear-Site-Data' not in r.headers
        assert r.session['_id'] == logged_in_session
        assert 'Are you sure you want to sign out?' in r
        assert 'Signed in as' in r
        assert 'test-user' in r
        assert r.forms[0].action.endswith('/auth/logout')
        assert r.forms[0].method.upper() == 'POST'
        assert r.forms[0]['_csrf_token'].value

        r = self.app.get('/auth/logout', params={'return_to': '/foo'})
        assert r.forms[0]['return_to'].value == '/foo'
        r = self.app.get('/auth/logout', params={'return_to': 'http://example.com/foo'})
        assert r.forms[0]['return_to'].value == '/'

        self.app.put('/auth/logout', status=405)
        self.app.post('/auth/logout', params={}, status=403)
        self.app.post('/auth/logout', params={'_csrf_token': 'bogus'}, status=403)

        r = logout(self.app, return_to='/foo')
        assert r.location == 'http://localhost/foo'

        r = login(self.app).follow().follow()
        logged_in_session = r.session['_id']

        r = logout(self.app)
        assert 'Clear-Site-Data' in r.headers

        r = r.follow().follow()
        logged_out_session = r.session['_id']
        assert logged_in_session is not logged_out_session
        links = r.html.find(*nav_pattern).find_all('a')
        assert links[-1].string == 'Log In'

    def test_track_login(self):
        user = M.User.by_username('test-user')
        assert user.last_access['login_date'] is None
        assert user.last_access['login_ip'] is None
        assert user.last_access['login_ua'] is None

        self.app.get('/').follow()  # establish session
        self.app.post('/auth/do_login',
                      headers={'User-Agent': 'browser'},
                      extra_environ={'REMOTE_ADDR': '127.0.0.1'},
                      params=dict(
                          username='test-user',
                          password='foo',
                          _csrf_token=self.app.cookies['_csrf_token'],
                      ),
                      antispam=True,
                      )
        user = M.User.by_username('test-user')
        assert user.last_access['login_date'] is not None
        assert user.last_access['login_ip'] == '127.0.0.1'
        assert user.last_access['login_ua'] == 'browser'

    def test_rememberme(self):
        username = M.User.query.get(username='test-user').username

        r = self.app.get('/').follow()  # establish session

        # Login as test-user with remember me checkbox off
        r = self.app.post('/auth/do_login', params=dict(
            username='test-user', password='foo',
            _csrf_token=self.app.cookies['_csrf_token'],
        ), antispam=True)
        assert r.session['username'] == username
        assert r.session['login_expires'] is True

        for header, contents in r.headerlist:
            if header == 'Set-cookie':
                assert 'expires' not in contents

        # Login as test-user with remember me checkbox on
        r = self.app.post('/auth/do_login', params=dict(
            username='test-user', password='foo', rememberme='on',
            _csrf_token=self.app.cookies['_csrf_token'],
        ), antispam=True)
        assert r.session['username'] == username
        assert r.session['login_expires'] is not True

        for header, contents in r.headerlist:
            if header == 'Set-cookie':
                assert 'expires' in contents

    @td.with_user_project('test-admin')
    def test_user_can_not_claim_duplicate_emails(self):
        email_address = 'test_abcd_123@domain.net'
        user = M.User.query.get(username='test-admin')
        addresses_number = len(user.email_addresses)
        self.app.get('/').follow()  # establish session
        self.app.post('/auth/preferences/update_emails',
                      params={
                          'new_addr.addr': email_address,
                          'new_addr.claim': 'Claim Address',
                          'primary_addr': 'test-admin@users.localhost',
                          'preferences.email_format': 'plain',
                          'password': 'foo',
                          '_csrf_token': self.app.cookies['_csrf_token'],
                      },
                      extra_environ=dict(username='test-admin'))

        assert M.EmailAddress.find(dict(email=email_address, claimed_by_user_id=user._id)).count() == 1
        r = self.app.post('/auth/preferences/update_emails',
                          params={
                              'new_addr.addr': email_address,
                              'new_addr.claim': 'Claim Address',
                              'primary_addr': 'test-admin@users.localhost',
                              'preferences.email_format': 'plain',
                              'password': 'foo',
                              '_csrf_token': self.app.cookies['_csrf_token'],
                          },
                          extra_environ=dict(username='test-admin'))

        assert json.loads(self.webflash(r))['status'] == 'error', self.webflash(r)
        assert M.EmailAddress.find(dict(email=email_address, claimed_by_user_id=user._id)).count() == 1
        assert len(M.User.query.get(username='test-admin').email_addresses) == addresses_number + 1

    @td.with_user_project('test-admin')
    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_user_added_claimed_address_by_other_user_confirmed(self, gen_message_id, sendsimplemail):
        self.app.get('/').follow()  # establish session
        email_address = 'test_abcd_123@domain.net'

        # test-user claimed & confirmed email address
        user = M.User.query.get(username='test-user')
        user.claim_address(email_address)
        email = M.EmailAddress.find(dict(email=email_address)).first()
        email.confirmed = True
        ThreadLocalODMSession.flush_all()

        # Claiming the same email address by test-admin
        # the email should be added to the email_addresses list but notifications should not be sent

        admin = M.User.query.get(username='test-admin')
        addresses_number = len(admin.email_addresses)
        r = self.app.post('/auth/preferences/update_emails',
                          params={
                              'new_addr.addr': email_address,
                              'new_addr.claim': 'Claim Address',
                              'primary_addr': 'test-admin@users.localhost',
                              'preferences.email_format': 'plain',
                              'password': 'foo',
                              '_csrf_token': self.app.cookies['_csrf_token'],
                          },
                          extra_environ=dict(username='test-admin'))

        assert json.loads(self.webflash(r))['status'] == 'ok'
        assert json.loads(self.webflash(r))['message'] == 'A verification email has been sent.  ' \
                                                          'Please check your email and click to confirm.'

        args, kwargs = sendsimplemail.post.call_args
        assert sendsimplemail.post.call_count == 1
        assert kwargs['toaddr'] == email_address
        assert kwargs['subject'] == '%s - Email address claim attempt' % config['site_name']
        assert "You tried to add %s to your Allura account, " \
               "but it is already claimed by your %s account." % (email_address, user.username) in kwargs['text']

        assert len(M.User.query.get(username='test-admin').email_addresses) == addresses_number + 1
        assert len(M.EmailAddress.find(dict(email=email_address)).all()) == 2

    @td.with_user_project('test-admin')
    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_user_added_claimed_address_by_other_user_not_confirmed(self, gen_message_id, sendsimplemail):
        email_address = 'test_abcd_1235@domain.net'

        # test-user claimed email address
        user = M.User.query.get(username='test-user')
        user.claim_address(email_address)
        email = M.EmailAddress.find(dict(email=email_address)).first()
        email.confirmed = False
        ThreadLocalODMSession.flush_all()
        # Claiming the same email address by test-admin
        # the email should be added to the email_addresses list but notifications should not be sent

        user1 = M.User.query.get(username='test-user-1')
        addresses_number = len(user1.email_addresses)
        self.app.get('/').follow()  # establish session
        r = self.app.post('/auth/preferences/update_emails',
                          params={
                              'new_addr.addr': email_address,
                              'new_addr.claim': 'Claim Address',
                              'primary_addr': 'test-user-1@allura.local',
                              'preferences.email_format': 'plain',
                              'password': 'foo',
                              '_csrf_token': self.app.cookies['_csrf_token'],
                          },
                          extra_environ=dict(username='test-user-1'))

        assert json.loads(self.webflash(r))['status'] == 'ok'
        assert json.loads(self.webflash(r))['message'] == 'A verification email has been sent.  ' \
                                                          'Please check your email and click to confirm.'
        assert sendsimplemail.post.called
        assert len(M.User.query.get(username='test-user-1').email_addresses) == addresses_number + 1
        assert len(M.EmailAddress.find(dict(email=email_address)).all()) == 2

    @td.with_user_project('test-admin')
    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_user_cannot_claim_more_than_max_limit(self, gen_message_id, sendsimplemail):
        with h.push_config(config, **{'user_prefs.maximum_claimed_emails': '2'}):
            self.app.get('/').follow()  # establish session
            r = self.app.post('/auth/preferences/update_emails',
                              params={
                                  'new_addr.addr': 'test_abcd_1@domain.net',
                                  'new_addr.claim': 'Claim Address',
                                  'primary_addr': 'test-user-1@allura.local',
                                  'preferences.email_format': 'plain',
                                  'password': 'foo',
                                  '_csrf_token': self.app.cookies['_csrf_token'],
                              },
                              extra_environ=dict(username='test-user-1'))
            assert json.loads(self.webflash(r))['status'] == 'ok'

            r = self.app.post('/auth/preferences/update_emails',
                              params={
                                  'new_addr.addr': 'test_abcd_2@domain.net',
                                  'new_addr.claim': 'Claim Address',
                                  'primary_addr': 'test-user-1@allura.local',
                                  'preferences.email_format': 'plain',
                                  'password': 'foo',
                                  '_csrf_token': self.app.cookies['_csrf_token'],
                              },
                              extra_environ=dict(username='test-user-1'))

            assert json.loads(self.webflash(r))['status'] == 'error'
            assert json.loads(self.webflash(r))['message'] == 'You cannot claim more than 2 email addresses.'

    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_verification_link_for_confirmed_email(self, gen_message_id, sendsimplemail):
        self.app.get('/').follow()  # establish session
        email_address = 'test_abcd@domain.net'

        # test-user claimed email address
        user = M.User.query.get(username='test-user')
        user.claim_address(email_address)
        email = M.EmailAddress.find(dict(email=email_address, claimed_by_user_id=user._id)).first()
        email.confirmed = True

        user1 = M.User.query.get(username='test-user-1')
        user1.claim_address(email_address)
        email = M.EmailAddress.find(dict(email=email_address, claimed_by_user_id=user1._id)).first()
        email.confirmed = False

        ThreadLocalODMSession.flush_all()

        r = self.app.post('/auth/send_verification_link',
                          params=dict(a=email_address, _csrf_token=self.app.cookies['_csrf_token']),
                          extra_environ=dict(username='test-user-1', _csrf_token=self.app.cookies['_csrf_token']))

        assert json.loads(self.webflash(r))['status'] == 'ok'
        assert json.loads(self.webflash(r))['message'] == 'Verification link sent'

        args, kwargs = sendsimplemail.post.call_args
        assert sendsimplemail.post.call_count == 1
        assert kwargs['toaddr'] == email_address
        assert kwargs['subject'] == '%s - Email address claim attempt' % config['site_name']
        assert "You tried to add %s to your Allura account, " \
               "but it is already claimed by your %s account." % (email_address, user.username) in kwargs['text']

    def test_invalidate_verification_link_if_email_was_confirmed(self):
        self.app.get('/').follow()  # establish session
        email_address = 'test_abcd@domain.net'

        # test-user claimed email address
        user = M.User.query.get(username='test-user')
        user.claim_address(email_address)
        email = M.EmailAddress.find(dict(email=email_address, claimed_by_user_id=user._id)).first()
        email.confirmed = False
        ThreadLocalODMSession.flush_all()

        self.app.post('/auth/send_verification_link',
                      params=dict(a=email_address,
                                  _csrf_token=self.app.cookies['_csrf_token']),
                      extra_environ=dict(username='test-user'))

        user1 = M.User.query.get(username='test-user-1')
        user1.claim_address(email_address)
        email1 = M.EmailAddress.find(dict(email=email_address, claimed_by_user_id=user1._id)).first()
        email1.confirmed = True
        ThreadLocalODMSession.flush_all()
        # Verify first email with the verification link
        r = self.app.get('/auth/verify_addr', params=dict(a=email.nonce),
                         extra_environ=dict(username='test-user'))

        assert json.loads(self.webflash(r))['status'] == 'error'
        email = M.EmailAddress.find(dict(email=email_address, claimed_by_user_id=user._id)).first()
        assert not email.confirmed

    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_verify_addr_correct_session(self, gen_message_id, sendsimplemail):
        self.app.get('/').follow()  # establish session
        email_address = 'test_abcd@domain.net'

        # test-user claimed email address
        user = M.User.query.get(username='test-user')
        user.claim_address(email_address)
        email = M.EmailAddress.find(dict(email=email_address, claimed_by_user_id=user._id)).first()
        email.confirmed = False
        ThreadLocalODMSession.flush_all()

        self.app.post('/auth/send_verification_link',
                      params=dict(a=email_address,
                                  _csrf_token=self.app.cookies['_csrf_token']),
                      extra_environ=dict(username='test-user'))

        # logged out, gets redirected to login page
        r = self.app.get('/auth/verify_addr', params=dict(a=email.nonce),
                         extra_environ=dict(username='*anonymous'))
        assert '/auth/?return_to=%2Fauth%2Fverify_addr' in r.location

        # logged in as someone else
        r = self.app.get('/auth/verify_addr', params=dict(a=email.nonce),
                         extra_environ=dict(username='test-admin'))
        assert '/auth/?return_to=%2Fauth%2Fverify_addr' in r.location
        assert 'You must be logged in to the correct account' == json.loads(self.webflash(r))['message']
        assert 'warning' == json.loads(self.webflash(r))['status']

        # logged in as correct user
        r = self.app.get('/auth/verify_addr', params=dict(a=email.nonce),
                         extra_environ=dict(username='test-user'))
        assert 'confirmed' in json.loads(self.webflash(r))['message']
        assert 'ok' == json.loads(self.webflash(r))['status']

        # assert 'email added' notification email sent
        args, kwargs = sendsimplemail.post.call_args
        assert kwargs['toaddr'] == user._id
        assert kwargs['subject'] == 'New Email Address Added'

    @staticmethod
    def _create_password_reset_hash():
        """ Generates a password reset token for a given user.

        :return: User object
        :rtype: User
        """
        # test-user claimed email address
        user = M.User.by_username('test-admin')
        user.set_tool_data('AuthPasswordReset',
                           hash="generated_hash_value",
                           hash_expiry="04-08-2020")
        hash = user.get_tool_data('AuthPasswordReset', 'hash')
        session(user).flush(user)

        hash_expiry = user.get_tool_data('AuthPasswordReset', 'hash_expiry')
        assert hash == 'generated_hash_value'
        assert hash_expiry == '04-08-2020'
        return user

    @pytest.mark.parametrize(['change_params'], [
        pytest.param({'new_addr.addr': 'test_abcd@domain.net',  # Change primary address
                      'primary_addr': 'test@example.com'},
                     id='change_primary'),
        pytest.param({'new_addr.addr': 'test@example.com',  # Claim new address
                      'new_addr.claim': 'Claim Address',
                      'primary_addr': 'test-admin@users.localhost',
                      'password': 'foo',
                      'preferences.email_format': 'plain'},
                     id='claim_new'),
        pytest.param({'addr-1.ord': '1',  # remove test-admin@users.localhost
                      'addr-1.delete': 'on',
                      'addr-2.ord': '2',
                      'new_addr.addr': '',
                      'primary_addr': 'test-admin@users.localhost',
                      'password': 'foo',
                      'preferences.email_format': 'plain'},
                     id='remove_one'),
        pytest.param({'addr-1.ord': '1',  # Remove email
                      'addr-2.ord': '2',
                      'addr-2.delete': 'on',
                      'new_addr.addr': '',
                      'primary_addr': 'test-admin@users.localhost'},
                     id='remove_all'),
    ])
    def test_email_change_invalidates_token(self, change_params):
        """ Generates new token invalidation tests.

        The tests cover: changing, claiming, updating, removing email addresses.
        :returns: email_change_invalidates_token
        """
        user = self._create_password_reset_hash()
        session(user).flush(user)

        self.app.get('/').follow()  # establish session
        change_params['_csrf_token'] = self.app.cookies['_csrf_token']
        self.app.post('/auth/preferences/update_emails',
                      extra_environ=dict(username='test-admin'),
                      params=change_params)

        u = M.User.by_username('test-admin')
        print(u.get_tool_data('AuthPasswordReset', 'hash'))
        assert u.get_tool_data('AuthPasswordReset', 'hash') == ''
        assert u.get_tool_data('AuthPasswordReset', 'hash_expiry') == ''

    @td.with_user_project('test-admin')
    def test_change_password(self):
        self.app.get('/').follow()  # establish session
        # Get and assert user with password reset token.
        user = self._create_password_reset_hash()
        old_pass = user.get_pref('password')

        # Change password
        with audits('Password changed', user=True, event_type='account.password.changed'):
            self.app.post('/auth/preferences/change_password',
                          extra_environ=dict(username='test-admin'),
                          params={
                              'oldpw': 'foo',
                              'pw': 'asdfasdf',
                              'pw2': 'asdfasdf',
                              '_csrf_token': self.app.cookies['_csrf_token'],
                          })

        # Confirm password was changed.
        assert old_pass != user.get_pref('password')

        # Confirm any existing tokens were reset.
        assert user.get_tool_data('AuthPasswordReset', 'hash') == ''
        assert user.get_tool_data('AuthPasswordReset', 'hash_expiry') == ''

        # Confirm an email was sent
        tasks = M.MonQTask.query.find(dict(task_name='allura.tasks.mail_tasks.sendsimplemail')).all()
        assert len(tasks) == 1
        assert tasks[0].kwargs['subject'] == 'Password Changed'
        assert 'The password for your' in tasks[0].kwargs['text']

    def test_change_password_keeps_tracked_session(self):
        no_magic = {'disable_auth_magic': 'True'}
        with h.push_config(config, **{'auth.reject_untracked_sessions': True}):
            login(self.app)
            self.app.get('/auth/preferences/', extra_environ=no_magic, status=200)
            self.app.post('/auth/preferences/change_password', extra_environ=no_magic, params={
                'oldpw': 'foo', 'pw': 'asdfasdf1234', 'pw2': 'asdfasdf1234',
                '_csrf_token': self.app.cookies['_csrf_token']})
            self.app.get('/auth/preferences/', extra_environ=no_magic, status=200)

    @patch('allura.lib.plugin.AuthenticationProvider.hibp_password_check_enabled', Mock(return_value=True))
    @td.with_user_project('test-admin')
    @pytest.mark.network
    def test_change_password_hibp(self):
        self.app.get('/').follow()  # establish session
        # Get and assert user with password reset token.
        user = self._create_password_reset_hash()
        old_pass = user.get_pref('password')

        # Attempt change password with weak pwd
        r = self.app.post('/auth/preferences/change_password',
                          extra_environ=dict(username='test-admin'),
                          params={
                              'oldpw': 'foo',
                              'pw': 'password',
                              'pw2': 'password',
                              '_csrf_token': self.app.cookies['_csrf_token'],
                          })

        assert 'Unsafe' in str(r.headers)

        r = self.app.post('/auth/preferences/change_password',
                          extra_environ=dict(username='test-admin'),
                          params={
                              'oldpw': 'foo',
                              'pw': '3j84rhoirwnoiwrnoiw',
                              'pw2': '3j84rhoirwnoiwrnoiw',
                              '_csrf_token': self.app.cookies['_csrf_token'],
                          })
        assert 'Unsafe' not in str(r.headers)

        # Confirm password was changed.
        user = M.User.by_username('test-admin')
        assert old_pass != user.get_pref('password')

    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    @td.with_user_project('test-admin')
    def test_prefs(self, gen_message_id, sendsimplemail):
        r = self.app.get('/auth/preferences/',
                         extra_environ=dict(username='test-admin'))
        # check preconditions of test data
        assert 'test@example.com' not in r
        assert 'test-admin@users.localhost' in r
        assert (M.User.query.get(username='test-admin').get_pref('email_address') ==
                'test-admin@users.localhost')

        # add test@example
        with td.audits('New email address: test@example.com', user=True, event_type='account.email.added'):
            r = self.app.post('/auth/preferences/update_emails',
                              extra_environ=dict(username='test-admin'),
                              params={
                                  'new_addr.addr': 'test@example.com',
                                  'new_addr.claim': 'Claim Address',
                                  'primary_addr': 'test-admin@users.localhost',
                                  'password': 'foo',
                                  'preferences.email_format': 'plain',
                                  '_csrf_token': self.app.cookies['_csrf_token'],
                              })
        r = self.app.get('/auth/preferences/')
        assert 'test@example.com' in r
        user = M.User.query.get(username='test-admin')
        assert user.get_pref('email_address') == 'test-admin@users.localhost'

        # remove test-admin@users.localhost
        with td.audits('Email address deleted: test-admin@users.localhost', user=True,
                       event_type='account.email.removed'):
            r = self.app.post('/auth/preferences/update_emails',
                              extra_environ=dict(username='test-admin'),
                              params={
                                  'addr-1.ord': '1',
                                  'addr-1.delete': 'on',
                                  'addr-2.ord': '2',
                                  'new_addr.addr': '',
                                  'primary_addr': 'test-admin@users.localhost',
                                  'password': 'foo',
                                  'preferences.email_format': 'plain',
                                  '_csrf_token': self.app.cookies['_csrf_token'],
                              })

        # assert 'email_removed' notification email sent
        args, kwargs = sendsimplemail.post.call_args
        assert kwargs['toaddr'] == user._id
        assert kwargs['subject'] == 'Email Address Removed'

        r = self.app.get('/auth/preferences/')
        assert 'test-admin@users.localhost' not in r
        # preferred address has not changed if email is not verified
        user = M.User.query.get(username='test-admin')
        assert user.get_pref('email_address') is None

        with td.audits('Display Name changed Test Admin => Admin', user=True, event_type='account.display_name.changed'):
            r = self.app.post('/auth/preferences/update',
                              params={'preferences.display_name': 'Admin',
                                      '_csrf_token': self.app.cookies['_csrf_token'],
                                      },
                              extra_environ=dict(username='test-admin'))

    @td.with_user_project('test-admin')
    def test_prefs_display_name_rejects_unsafe_chars(self):
        self.app.get('/').follow()
        for bad in ['Admin <script>', 'Admin\nBcc: evil@x.com', 'Admin\r\nfoo']:
            r = self.app.post('/auth/preferences/update',
                              params={'preferences.display_name': bad,
                                      '_csrf_token': self.app.cookies['_csrf_token'],
                                      },
                              extra_environ=dict(username='test-admin'))
            assert 'cannot contain' in self.webflash(r)
        user = M.User.query.get(username='test-admin')
        assert user.get_pref('display_name') == 'Test Admin'

    @td.with_user_project('test-admin')
    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_email_prefs_change_requires_password(self, gen_message_id, sendsimplemail):
        self.app.get('/').follow()  # establish session
        # Claim new email
        new_email_params = {
            'new_addr.addr': 'test@example.com',
            'new_addr.claim': 'Claim Address',
            'primary_addr': 'test-admin@users.localhost',
            '_csrf_token': self.app.cookies['_csrf_token'],
        }
        r = self.app.post('/auth/preferences/update_emails',
                          params=new_email_params,
                          extra_environ=dict(username='test-admin'))
        assert 'You must provide your current password to claim new email' in self.webflash(r)
        assert 'test@example.com' not in r.follow()
        new_email_params['password'] = 'bad pass'

        r = self.app.post('/auth/preferences/update_emails',
                          params=new_email_params,
                          extra_environ=dict(username='test-admin'))
        assert 'You must provide your current password to claim new email' in self.webflash(r)
        assert 'test@example.com' not in r.follow()
        new_email_params['password'] = 'foo'  # valid password

        r = self.app.post('/auth/preferences/update_emails',
                          params=new_email_params,
                          extra_environ=dict(username='test-admin'))
        assert 'You must provide your current password to claim new email' not in self.webflash(r)
        assert 'test@example.com' in r.follow()

        # Change primary address
        change_primary_params = {
            'new_addr.addr': '',
            'primary_addr': 'test@example.com',
            '_csrf_token': self.app.cookies['_csrf_token'],
        }
        r = self.app.post('/auth/preferences/update_emails',
                          params=change_primary_params,
                          extra_environ=dict(username='test-admin'))
        assert 'You must provide your current password to change primary address' in self.webflash(r)
        assert M.User.by_username('test-admin').get_pref('email_address') == 'test-admin@users.localhost'
        change_primary_params['password'] = 'bad pass'

        r = self.app.post('/auth/preferences/update_emails',
                          params=change_primary_params,
                          extra_environ=dict(username='test-admin'))
        assert 'You must provide your current password to change primary address' in self.webflash(r)
        assert M.User.by_username('test-admin').get_pref('email_address') == 'test-admin@users.localhost'
        change_primary_params['password'] = 'foo'  # valid password

        # must be a confirmed address of this user
        for addr in ['someone-else@example.com', 'test@example.com']:
            self.app.get('/auth/preferences/')  # let previous 'flash' message cookie get used up
            r = self.app.post('/auth/preferences/update_emails',
                              params=dict(change_primary_params, primary_addr=addr),
                              extra_environ=dict(username='test-admin'))
            assert 'Primary address must be one of your confirmed email addresses' in self.webflash(r)
            assert M.User.by_username('test-admin').get_pref('email_address') == 'test-admin@users.localhost'
        M.User.by_username('test-admin').address_object('test@example.com').confirmed = True
        ThreadLocalODMSession.flush_all()

        self.app.get('/auth/preferences/')  # let previous 'flash' message cookie get used up
        r = self.app.post('/auth/preferences/update_emails',
                          params=change_primary_params,
                          extra_environ=dict(username='test-admin'))
        assert 'You must provide your current password to change primary address' not in self.webflash(r)
        assert M.User.by_username('test-admin').get_pref('email_address') == 'test@example.com'

        # assert 'email added' notification email sent using original primary addr
        args, kwargs = sendsimplemail.post.call_args
        assert kwargs['toaddr'] == 'test-admin@users.localhost'
        assert kwargs['subject'] == 'Primary Email Address Changed'

        # Remove email
        remove_email_params = {
            'addr-1.ord': '1',
            'addr-2.ord': '2',
            'addr-2.delete': 'on',
            'new_addr.addr': '',
            'primary_addr': 'test-admin@users.localhost',
            '_csrf_token': self.app.cookies['_csrf_token'],
        }
        r = self.app.post('/auth/preferences/update_emails',
                          params=remove_email_params,
                          extra_environ=dict(username='test-admin'))
        assert 'You must provide your current password to delete an email' in self.webflash(r)
        assert 'test@example.com' in r.follow()
        remove_email_params['password'] = 'bad pass'
        r = self.app.post('/auth/preferences/update_emails',
                          params=remove_email_params,
                          extra_environ=dict(username='test-admin'))
        assert 'You must provide your current password to delete an email' in self.webflash(r)
        assert 'test@example.com' in r.follow()
        remove_email_params['password'] = 'foo'  # vallid password
        r = self.app.post('/auth/preferences/update_emails',
                          params=remove_email_params,
                          extra_environ=dict(username='test-admin'))
        assert 'You must provide your current password to delete an email' not in self.webflash(r)
        assert 'test@example.com' not in r.follow()

    @td.with_user_project('test-admin')
    def test_prefs_subscriptions(self):
        r = self.app.get('/auth/subscriptions/',
                         extra_environ=dict(username='test-admin'))
        subscriptions = M.Mailbox.query.find(dict(
            user_id=c.user._id, is_flash=False)).all()
        # make sure page actually lists all the user's subscriptions
        assert len(subscriptions) > 0, 'Test user has no subscriptions, cannot verify that they are shown'
        for m in subscriptions:
            assert str(m._id) in r, "Page doesn't list subscription for Mailbox._id = %s" % m._id

        # make sure page lists all tools which user can subscribe
        user = M.User.query.get(username='test-admin')
        for p in user.my_projects():
            for ac in p.app_configs:
                if not M.Mailbox.subscribed(project_id=p._id, app_config_id=ac._id):
                    if ac.tool_name in ('activity', 'admin', 'search', 'userstats', 'profile'):
                        # these have has_notifications=False
                        assert str(ac._id) not in r, "Page lists tool %s but it should not" % ac.tool_name
                    else:
                        assert str(ac._id) in r, "Page doesn't list tool %s" % ac.tool_name

    @td.with_user_project('test-admin')
    def test_update_user_notifications(self):
        self.app.get('/').follow()  # establish session
        assert not M.User.query.get(username='test-admin').get_pref('mention_notifications')
        self.app.post('/auth/subscriptions/update_user_notifications',
                      params={'_csrf_token': self.app.cookies['_csrf_token'],
                              })
        assert not M.User.query.get(username='test-admin').get_pref('mention_notifications')
        self.app.post('/auth/subscriptions/update_user_notifications',
                      params={'allow_umnotif': 'on',
                              '_csrf_token': self.app.cookies['_csrf_token'],
                              })
        assert M.User.query.get(username='test-admin').get_pref('mention_notifications')

    def _find_subscriptions_form(self, r):
        form = None
        for f in r.forms.values():
            if f.action == 'update_subscriptions':
                form = f
                break
        assert form is not None, "Can't find subscriptions form"
        return form

    def _find_subscriptions_field(self, form, subscribed=False):
        field_name = None
        for k, v in form.fields.items():
            if subscribed:
                check = v and v[0].value == 'on'
            else:
                check = v and v[0].value != 'on'
            if k and k.endswith('.subscribed') and check:
                field_name = k.replace('.subscribed', '')
        assert field_name, "Can't find unsubscribed tool for user"
        return field_name

    @td.with_user_project('test-admin')
    def test_prefs_subscriptions_subscribe(self):
        resp = self.app.get('/auth/subscriptions/',
                            extra_environ=dict(username='test-admin'))
        form = self._find_subscriptions_form(resp)
        # find not subscribed tool, subscribe and verify
        field_name = self._find_subscriptions_field(form, subscribed=False)
        t_id = ObjectId(form.fields[field_name + '.tool_id'][0].value)
        p_id = ObjectId(form.fields[field_name + '.project_id'][0].value)
        subscribed = M.Mailbox.subscribed(project_id=p_id, app_config_id=t_id)
        assert not subscribed, "User already subscribed for tool %s" % t_id
        form.fields[field_name + '.subscribed'][0].value = 'on'
        form.submit()
        subscribed = M.Mailbox.subscribed(project_id=p_id, app_config_id=t_id)
        assert subscribed, "User is not subscribed for tool %s" % t_id

    @td.with_user_project('test-admin')
    def test_prefs_subscriptions_unsubscribe(self):
        resp = self.app.get('/auth/subscriptions/',
                            extra_environ=dict(username='test-admin'))
        form = self._find_subscriptions_form(resp)
        field_name = self._find_subscriptions_field(form, subscribed=True)
        s_id = ObjectId(form.fields[field_name + '.subscription_id'][0].value)
        s = M.Mailbox.query.get(_id=s_id)
        assert s, "User has not subscription with Mailbox._id = %s" % s_id
        form.fields[field_name + '.subscribed'][0].value = None
        form.submit()
        s = M.Mailbox.query.get(_id=s_id)
        assert not s, "User still has subscription with Mailbox._id %s" % s_id

    @td.with_user_project('test-admin')
    @patch('allura.controllers.auth.has_access')
    def test_update_subscriptions_subscribe_requires_read_access(self, has_access_mock):
        # Subscribe must be rejected when the user lacks read access to the tool.
        has_access_mock.side_effect = lambda obj, *a, **kw: not isinstance(obj, M.AppConfig)
        project = M.Project.query.get(shortname='test')
        app_config = project.app_configs[0]
        attacker = M.User.by_username('test-admin')
        M.Mailbox.query.remove(dict(
            user_id=attacker._id,
            app_config_id=app_config._id,
            artifact_index_id=None))
        ThreadLocalODMSession.flush_all()

        self.app.get('/').follow()
        self.app.post('/auth/subscriptions/update_subscriptions',
                      params={
                          'subscriptions-0.subscribed': 'on',
                          'subscriptions-0.tool_id': str(app_config._id),
                          'subscriptions-0.project_id': str(project._id),
                          'subscriptions-0.subscription_id': '',
                          'subscriptions-0.topic': '',
                          'subscriptions-0.artifact_index_id': '',
                          '_csrf_token': self.app.cookies['_csrf_token'],
                      })

        mbox = M.Mailbox.query.get(
            user_id=attacker._id,
            app_config_id=app_config._id,
            artifact_index_id=None)
        assert mbox is None

    @td.with_user_project('test-admin')
    def test_update_subscriptions_rejects_foreign_mailbox(self):
        # Create a Mailbox owned by test-user-1 (the victim).
        victim = M.User.by_username('test-user-1')
        project = M.Project.query.get(shortname='test')
        app_config = project.app_configs[0]
        victim_mailbox = M.Mailbox(
            user_id=victim._id,
            project_id=project._id,
            app_config_id=app_config._id)
        ThreadLocalODMSession.flush_all()
        victim_mailbox_id = victim_mailbox._id

        # Attacker (test-admin) loads their own subscriptions form, then swaps in
        # the victim's Mailbox _id and submits with subscribed unchecked.
        resp = self.app.get('/auth/subscriptions/',
                            extra_environ=dict(username='test-admin'))
        form = self._find_subscriptions_form(resp)
        field_name = self._find_subscriptions_field(form, subscribed=True)
        form.fields[field_name + '.subscription_id'][0].value = str(victim_mailbox_id)
        form.fields[field_name + '.subscribed'][0].value = None
        form.submit(extra_environ=dict(username='test-admin'))

        # Victim's mailbox must still exist.
        still_there = M.Mailbox.query.get(_id=victim_mailbox_id)
        assert still_there is not None, \
            "victim's Mailbox was deleted via cross-user update_subscriptions"
        assert still_there.user_id == victim._id

    def test_format_email(self):
        self.app.get('/').follow()  # establish session
        self.app.post('/auth/subscriptions/update_subscriptions',
                      params={'email_format': 'plain', 'subscriptions': '',
                              '_csrf_token': self.app.cookies['_csrf_token']})
        r = self.app.get('/auth/subscriptions/')
        assert '<option selected value="plain">Plain Text</option>' in r
        self.app.post('/auth/subscriptions/update_subscriptions',
                      params={'email_format': 'both', 'subscriptions': '',
                              '_csrf_token': self.app.cookies['_csrf_token']})
        r = self.app.get('/auth/subscriptions/')
        assert '<option selected value="both">HTML</option>' in r

    def test_create_account(self):
        r = self.app.get('/auth/create_account')
        assert 'Create an Account' in r
        r = self.app.post('/auth/save_new',
                          params=dict(username='AAA', pw='123',
                                      _csrf_token=self.app.cookies['_csrf_token']))
        assert 'Enter a value 6 characters long or more' in r
        assert ('Usernames must include only small letters, numbers, '
                'and dashes. They must also start with a letter and be '
                'at least 3 characters long.' in r)
        r = self.app.post(
            '/auth/save_new',
            params=dict(
                username='aaa',
                pw='12345678',
                pw2='12345678',
                display_name='Test Me',
                _csrf_token=self.app.cookies['_csrf_token'],
            ))
        r = r.follow().follow()
        assert 'User "aaa" registered' in unentity(r.text)
        r = self.app.post(
            '/auth/save_new',
            params=dict(
                username='aaa',
                pw='12345678',
                pw2='12345678',
                display_name='Test Me',
                _csrf_token=self.app.cookies['_csrf_token'],
            ))
        assert 'That username is already taken. Please choose another.' in r
        r = logout(self.app)
        r = self.app.post(
            '/auth/do_login',
            params=dict(username='aaa', password='12345678',
                        _csrf_token=self.app.cookies['_csrf_token']), antispam=True,
            status=302)

    def test_create_account_display_name_rejects_unsafe_chars(self):
        self.app.get('/').follow()
        r = self.app.post('/auth/save_new',
                          params=dict(username='aaa', pw='12345678', pw2='12345678',
                                      display_name='Bob <evil@x.com>',
                                      _csrf_token=self.app.cookies['_csrf_token']))
        assert 'cannot contain' in r
        assert M.User.query.get(username='aaa') is None

    def test_create_account_require_email(self):
        self.app.get('/').follow()  # establish session
        with h.push_config(config, **{'auth.require_email_addr': 'false'}):
            self.app.post(
                '/auth/save_new',
                params=dict(
                    username='aaa',
                    pw='12345678',
                    pw2='12345678',
                    display_name='Test Me',
                    email='test@example.com',
                    _csrf_token=self.app.cookies['_csrf_token'],
                ))
            user = M.User.query.get(username='aaa')
            assert not user.pending
            assert M.Project.query.find({'name': 'u/aaa'}).count() == 1
        with h.push_config(config, **{'auth.require_email_addr': 'true'}):
            self.app.post(
                '/auth/save_new',
                params=dict(
                    username='bbb',
                    pw='12345678',
                    pw2='12345678',
                    display_name='Test Me',
                    email='test@example.com',
                    _csrf_token=self.app.cookies['_csrf_token']
                ))
            user = M.User.query.get(username='bbb')
            assert user.pending
            assert M.Project.query.find({'name': 'u/bbb'}).count() == 0

    def test_verify_email(self):
        with h.push_config(config, **{'auth.require_email_addr': 'true'}):
            self.app.get('/').follow()  # establish session
            r = self.app.post(
                '/auth/save_new',
                params=dict(
                    username='aaa',
                    pw='12345678',
                    pw2='12345678',
                    display_name='Test Me',
                    email='test@example.com',
                    _csrf_token=self.app.cookies['_csrf_token']
                ))
            r = r.follow()
            user = M.User.query.get(username='aaa')
            em = M.EmailAddress.get(email='test@example.com')
            assert user._id == em.claimed_by_user_id
            r = self.app.get('/auth/verify_addr', params=dict(a=em.nonce))
            user = M.User.query.get(username='aaa')
            em = M.EmailAddress.get(email='test@example.com')
            assert not user.pending
            assert em.confirmed
            assert user.get_pref('email_address')
            assert M.Project.query.find({'name': 'u/aaa'}).count() == 1

    def test_create_account_disabled_header_link(self):
        with h.push_config(config, **{'auth.allow_user_registration': 'false'}):
            r = self.app.get('/')
            assert 'Register' not in r

    def test_create_account_disabled_form_gone(self):
        with h.push_config(config, **{'auth.allow_user_registration': 'false'}):
            r = self.app.get('/auth/create_account', status=404)
            assert 'Create an Account' not in r

    def test_create_account_disabled_submit_fails(self):
        with h.push_config(config, **{'auth.allow_user_registration': 'false'}):
            self.app.get('/').follow()  # establish session
            self.app.post('/auth/save_new',
                          params=dict(
                              username='aaa',
                              pw='12345678',
                              pw2='12345678',
                              display_name='Test Me',
                              _csrf_token=self.app.cookies['_csrf_token']
                          ),
                          status=404)

    def test_one_project_role(self):
        """Make sure when a user goes to a new project only one project role is created.
           There was an issue with extra project roles getting created if a user went directly to
           an admin page."""
        p_nbhd = M.Neighborhood.query.get(name='Projects')
        p = M.Project.query.get(shortname='test', neighborhood_id=p_nbhd._id)
        self.app.get('/').follow()  # establish session
        self.app.post('/auth/save_new', params=dict(
            username='aaa',
            pw='12345678',
            pw2='12345678',
            display_name='Test Me',
            email='test@example.com',
            _csrf_token=self.app.cookies['_csrf_token'],
        )).follow()
        user = M.User.query.get(username='aaa')
        user.pending = False
        session(user).flush(user)
        assert M.ProjectRole.query.find(
            dict(user_id=user._id, project_id=p._id)).count() == 0

        self.app.get('/p/test/admin/permissions',
                     extra_environ=dict(username='aaa'), status=403)
        assert M.ProjectRole.query.find(
            dict(user_id=user._id, project_id=p._id)).count() <= 1

    def test_default_lookup(self):
        # Make sure that default _lookup() throws 404
        self.app.get('/auth/foobar', status=404)

    def test_disabled_user(self):
        user = M.User.query.get(username='test-admin')
        sess = session(user)
        assert not user.disabled
        r = self.app.get('/p/test/admin/',
                         extra_environ={'username': 'test-admin'})
        assert r.status_int == 200, 'Redirect to %s' % r.location
        user.disabled = True
        sess.save(user)
        sess.flush()
        user = M.User.query.get(username='test-admin')
        assert user.disabled
        r = self.app.get('/p/test/admin/',
                         extra_environ={'username': 'test-admin'})
        assert r.status_int == 302
        assert r.location == 'http://localhost/auth/?return_to=%2Fp%2Ftest%2Fadmin%2F'

    def test_no_open_return_to(self):
        r = logout(self.app).follow().follow()
        r = self.app.post('/auth/do_login', params=dict(
            username='test-user', password='foo',
            return_to='/foo',
            _csrf_token=self.app.cookies['_csrf_token']),
            antispam=True
        )
        assert r.location == 'http://localhost/foo'

        r = logout(self.app)
        r = self.app.post('/auth/do_login', antispam=True, params=dict(
            username='test-user', password='foo',
            return_to='http://localhost/foo',
            _csrf_token=self.app.cookies['_csrf_token']))
        assert r.location == 'http://localhost/foo'

        r = logout(self.app)
        r = self.app.post('/auth/do_login', antispam=True, params=dict(
            username='test-user', password='foo',
            return_to='http://example.com/foo',
            _csrf_token=self.app.cookies['_csrf_token'])).follow()
        assert r.location == 'http://localhost/dashboard'

        r = logout(self.app)
        r = self.app.post('/auth/do_login', antispam=True, params=dict(
            username='test-user', password='foo',
            return_to='//example.com/foo',
            _csrf_token=self.app.cookies['_csrf_token'])).follow()
        assert r.location == 'http://localhost/dashboard'

    def test_no_injected_headers_in_return_to(self):
        r = logout(self.app).follow().follow()
        r = self.app.post('/auth/do_login', params=dict(
            username='test-user', password='foo',
            return_to='/foo\nContent-Length: 777',
            # WebTest actually will raise an error if there's an invalid header (webob itself does not)
            _csrf_token=self.app.cookies['_csrf_token']),
            antispam=True
        )
        assert r.location == 'http://localhost/'
        assert r.content_length != 777


class TestAuthRest(TestRestApiBase):

    def test_tools_list_anon(self):
        resp = self.api_get('/rest/auth/tools/wiki', user='*anonymous')
        assert resp.json == {
            'tools': []
        }

    def test_tools_list_invalid_tool(self):
        resp = self.api_get('/rest/auth/tools/af732q9547235')
        assert resp.json == {
            'tools': []
        }

    @td.with_tool('test', 'Wiki', mount_point='docs', mount_label='Documentation')
    def test_tools_list_wiki(self):
        resp = self.api_get('/rest/auth/tools/wiki')
        assert resp.json == {
            'tools': [
                {
                    'mount_label': 'Wiki',
                    'mount_point': 'wiki',
                    'name': 'wiki',
                    'project_name': 'Home Project for Adobe',
                    'url': 'http://localhost/adobe/wiki/',
                    'api_url': 'http://localhost/rest/adobe/wiki/',
                },
                {
                    'mount_label': 'Documentation',
                    'mount_point': 'docs',
                    'name': 'wiki',
                    'project_name': 'Test Project',
                    'url': 'http://localhost/p/test/docs/',
                    'api_url': 'http://localhost/rest/p/test/docs/',
                },
            ]
        }


class TestPreferences(TestController):

    @td.with_user_project('test-admin')
    def test_personal_data(self):
        from pytz import country_names

        setsex, setbirthdate, setcountry, setcity, settimezone = \
            ('Male', '19/08/1988', 'IT', 'Milan', 'Europe/Rome')
        self.app.get('/auth/user_info/')
        # Check if personal data is properly set
        r = self.app.post('/auth/user_info/change_personal_data',
                          params=dict(
                              sex=setsex,
                              birthdate=setbirthdate,
                              country=setcountry,
                              city=setcity,
                              timezone=settimezone,
                              _csrf_token=self.app.cookies['_csrf_token'],
                          ))
        user = M.User.query.get(username='test-admin')
        sex = user.sex
        assert sex == setsex
        birthdate = user.birthdate.strftime('%d/%m/%Y')
        assert birthdate == setbirthdate
        country = user.localization.country
        assert country_names.get(setcountry) == country
        city = user.localization.city
        assert city == setcity
        timezone = user.timezone
        assert timezone == settimezone

        # Check if setting a wrong date everything works correctly
        r = self.app.post('/auth/user_info/change_personal_data',
                          params=dict(birthdate='30/02/1998', _csrf_token=self.app.cookies['_csrf_token']))
        assert 'Please enter a valid date' in r.text
        user = M.User.query.get(username='test-admin')
        sex = user.sex
        assert sex == setsex
        birthdate = user.birthdate.strftime('%d/%m/%Y')
        assert birthdate == setbirthdate
        country = user.localization.country
        assert country_names.get(setcountry) == country
        city = user.localization.city
        assert city == setcity
        timezone = user.timezone
        assert timezone == settimezone

        # Check deleting birthdate
        r = self.app.post('/auth/user_info/change_personal_data',
                          params=dict(
                              sex=setsex,
                              birthdate='',
                              country=setcountry,
                              city=setcity,
                              timezone=settimezone,
                              _csrf_token=self.app.cookies['_csrf_token'],
                          ))
        user = M.User.query.get(username='test-admin')
        assert user.birthdate is None

    @td.with_user_project('test-admin')
    def test_contacts_not_allowed(self):
        self.app.get('/auth/user_info/')
        socialnetwork = 'Facebook'
        accounturl = 'http://www.faceboookk.com/test'
        self.app.post('/auth/user_info/contacts/add_social_network',
                      params=dict(socialnetwork=socialnetwork,
                                  accounturl=accounturl,
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert len(user.socialnetworks) == 0

        socialnetwork = 'Instagram'
        accounturl = 'http://www.insta.com/test'
        self.app.post('/auth/user_info/contacts/add_social_network',
                      params=dict(socialnetwork=socialnetwork,
                                  accounturl=accounturl,
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert len(user.socialnetworks) == 0

        socialnetwork = 'Mastodon'
        accounturl = '@username@server'
        self.app.post('/auth/user_info/contacts/add_social_network',
                      params=dict(socialnetwork=socialnetwork,
                                  accounturl=accounturl,
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert len(user.socialnetworks) == 0

    @td.with_user_project('test-admin')
    def test_contacts(self):
        def socialnetwork_data(user):
            return [
                {'socialnetwork': social.socialnetwork, 'accounturl': social.accounturl}
                for social in user.socialnetworks
            ]

        # Get page
        self.app.get('/auth/user_info/contacts/')
        # Add social network account
        socialnetwork = 'Facebook'
        accounturl = 'http://www.facebook.com/test'
        self.app.post('/auth/user_info/contacts/add_social_network',
                      params=dict(socialnetwork=socialnetwork,
                                  accounturl=accounturl,
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert len(user.socialnetworks) == 1
        assert user.socialnetworks[0].socialnetwork == socialnetwork
        assert user.socialnetworks[0].accounturl == accounturl

        # Add second social network account
        socialnetwork2 = 'X'
        accounturl2 = 'https://x.com/test'
        self.app.post('/auth/user_info/contacts/add_social_network',
                      params=dict(socialnetwork=socialnetwork2,
                                  accounturl='@test',
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert len(user.socialnetworks) == 2
        expected = [{'socialnetwork': socialnetwork, 'accounturl': accounturl},
                    {'socialnetwork': socialnetwork2, 'accounturl': accounturl2}]
        assert all(social in expected for social in socialnetwork_data(user))

        socialnetwork3 = 'Mastodon'
        accounturl3 = '@username@server.social'
        self.app.post('/auth/user_info/contacts/add_social_network',
                      params=dict(socialnetwork=socialnetwork3,
                                  accounturl=accounturl3,
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert len(user.socialnetworks) == 3

        # Remove first social network account
        self.app.post('/auth/user_info/contacts/remove_social_network',
                      params=dict(socialnetwork=socialnetwork,
                                  account=accounturl,
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert len(user.socialnetworks) == 2
        expected = [{'socialnetwork': socialnetwork2, 'accounturl': accounturl2},
                    {'socialnetwork': socialnetwork3, 'accounturl': accounturl3}]
        assert all(social in expected for social in socialnetwork_data(user))

        # Add empty social network account
        self.app.post('/auth/user_info/contacts/add_social_network',
                      params=dict(accounturl=accounturl, socialnetwork='',
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert len(user.socialnetworks) == 2
        expected = [{'socialnetwork': socialnetwork2, 'accounturl': accounturl2},
                    {'socialnetwork': socialnetwork3, 'accounturl': accounturl3}]
        assert all(social in expected for social in socialnetwork_data(user))

        # Add invalid social network account
        self.app.post('/auth/user_info/contacts/add_social_network',
                      params=dict(accounturl=accounturl, socialnetwork='invalid',
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert len(user.socialnetworks) == 2
        expected = [{'socialnetwork': socialnetwork2, 'accounturl': accounturl2},
                    {'socialnetwork': socialnetwork3, 'accounturl': accounturl3}]
        assert all(social in expected for social in socialnetwork_data(user))

        # Add telephone number
        telnumber = '+3902123456'
        self.app.post('/auth/user_info/contacts/add_telnumber',
                      params=dict(newnumber=telnumber,
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert (len(user.telnumbers) == 1 and (user.telnumbers[0] == telnumber))

        # Add second telephone number
        telnumber2 = '+3902654321'
        self.app.post('/auth/user_info/contacts/add_telnumber',
                      params=dict(newnumber=telnumber2,
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert (len(user.telnumbers) == 2 and telnumber in user.telnumbers and telnumber2 in user.telnumbers)

        # Remove first telephone number
        self.app.post('/auth/user_info/contacts/remove_telnumber',
                      params=dict(oldvalue=telnumber,
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert (len(user.telnumbers) == 1 and telnumber2 in user.telnumbers)

        # Add website
        website = 'http://www.testurl.com'
        self.app.post('/auth/user_info/contacts/add_webpage',
                      params=dict(newwebsite=website,
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert (len(user.webpages) == 1 and (website in user.webpages))

        # Add second website
        website2 = 'http://www.testurl2.com'
        self.app.post('/auth/user_info/contacts/add_webpage',
                      params=dict(newwebsite=website2,
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert (len(user.webpages) == 2 and website in user.webpages and website2 in user.webpages)

        # Remove first website
        self.app.post('/auth/user_info/contacts/remove_webpage',
                      params=dict(oldvalue=website,
                                  _csrf_token=self.app.cookies['_csrf_token'],
                                  ))
        user = M.User.query.get(username='test-admin')
        assert (len(user.webpages) == 1 and website2 in user.webpages)

    @td.with_user_project('test-admin')
    def test_availability(self):
        # Add availability timeslot
        weekday = 'Monday'
        starttime = time(9, 0, 0)
        endtime = time(12, 0, 0)

        self.app.get('/auth/user_info/availability/')
        r = self.app.post('/auth/user_info/availability/add_timeslot',
                          params=dict(
                              weekday=weekday,
                              starttime=starttime.strftime('%H:%M'),
                              endtime=endtime.strftime('%H:%M'),
                              _csrf_token=self.app.cookies['_csrf_token'],
                          ))
        user = M.User.query.get(username='test-admin')
        timeslot1dict = dict(week_day=weekday, start_time=starttime, end_time=endtime)
        assert len(user.availability) == 1 and timeslot1dict in user.get_availability_timeslots()

        weekday2 = 'Tuesday'
        starttime2 = time(14, 0, 0)
        endtime2 = time(16, 0, 0)

        # Add second availability timeslot
        r = self.app.post('/auth/user_info/availability/add_timeslot',
                          params=dict(
                              weekday=weekday2,
                              starttime=starttime2.strftime('%H:%M'),
                              endtime=endtime2.strftime('%H:%M'),
                              _csrf_token=self.app.cookies['_csrf_token'],
                          ))
        user = M.User.query.get(username='test-admin')
        timeslot2dict = dict(week_day=weekday2, start_time=starttime2, end_time=endtime2)
        assert len(user.availability) == 2
        assert timeslot1dict in user.get_availability_timeslots()
        assert timeslot2dict in user.get_availability_timeslots()

        # Remove availability timeslot
        r = self.app.post('/auth/user_info/availability/remove_timeslot',
                          params=dict(
                              weekday=weekday,
                              starttime=starttime.strftime('%H:%M'),
                              endtime=endtime.strftime('%H:%M'),
                              _csrf_token=self.app.cookies['_csrf_token'],
                          ))
        user = M.User.query.get(username='test-admin')
        assert len(user.availability) == 1 and timeslot2dict in user.get_availability_timeslots()

        # Add invalid availability timeslot
        r = self.app.post('/auth/user_info/availability/add_timeslot',
                          params=dict(
                              weekday=weekday2,
                              starttime=endtime2.strftime('%H:%M'),
                              endtime=starttime2.strftime('%H:%M'),
                              _csrf_token=self.app.cookies['_csrf_token'],
                          ))
        assert 'Invalid period:' in str(r)
        user = M.User.query.get(username='test-admin')
        timeslot2dict = dict(week_day=weekday2, start_time=starttime2, end_time=endtime2)
        assert len(user.availability) == 1 and timeslot2dict in user.get_availability_timeslots()

    @td.with_user_project('test-admin')
    def test_inactivity(self):
        # Add inactivity period
        now = datetime.utcnow().date()
        now = datetime(now.year, now.month, now.day)
        startdate = now + timedelta(days=1)
        enddate = now + timedelta(days=7)
        self.app.get('/auth/user_info/availability/')
        r = self.app.post('/auth/user_info/availability/add_inactive_period',
                          params=dict(
                              startdate=startdate.strftime('%d/%m/%Y'),
                              enddate=enddate.strftime('%d/%m/%Y'),
                              _csrf_token=self.app.cookies['_csrf_token'],
                          ))
        user = M.User.query.get(username='test-admin')
        period1dict = dict(start_date=startdate, end_date=enddate)
        assert len(user.inactiveperiod) == 1 and period1dict in user.get_inactive_periods()

        # Add second inactivity period
        startdate2 = now + timedelta(days=24)
        enddate2 = now + timedelta(days=28)
        r = self.app.post('/auth/user_info/availability/add_inactive_period',
                          params=dict(
                              startdate=startdate2.strftime('%d/%m/%Y'),
                              enddate=enddate2.strftime('%d/%m/%Y'),
                              _csrf_token=self.app.cookies['_csrf_token'],
                          ))
        user = M.User.query.get(username='test-admin')
        period2dict = dict(start_date=startdate2, end_date=enddate2)
        assert len(user.inactiveperiod) == 2
        assert period1dict in user.get_inactive_periods()
        assert period2dict in user.get_inactive_periods()

        # Remove first inactivity period
        r = self.app.post(
            '/auth/user_info/availability/remove_inactive_period',
            params=dict(
                startdate=startdate.strftime('%d/%m/%Y'),
                enddate=enddate.strftime('%d/%m/%Y'),
                _csrf_token=self.app.cookies['_csrf_token'],
            ))
        user = M.User.query.get(username='test-admin')
        assert len(user.inactiveperiod) == 1 and period2dict in user.get_inactive_periods()

        # Add invalid inactivity period
        r = self.app.post('/auth/user_info/availability/add_inactive_period',
                          params=dict(
                              startdate='NOT/A/DATE',
                              enddate=enddate2.strftime('%d/%m/%Y'),
                              _csrf_token=self.app.cookies['_csrf_token'],
                          ))
        user = M.User.query.get(username='test-admin')
        assert 'Please enter a valid date' in str(r)
        assert len(user.inactiveperiod) == 1 and period2dict in user.get_inactive_periods()

    @td.with_user_project('test-admin')
    def test_skills(self):
        setup_trove_categories()
        # Add a skill
        skill_cat = M.TroveCategory.query.get(show_as_skill=True)
        level = 'low'
        comment = 'test comment'
        self.app.get('/auth/user_info/skills/')
        self.app.post('/auth/user_info/skills/save_skill',
                      params=dict(
                          level=level,
                          comment=comment,
                          selected_skill=str(skill_cat.trove_cat_id),
                          _csrf_token=self.app.cookies['_csrf_token'],
                      ))
        user = M.User.query.get(username='test-admin')
        skilldict = dict(category_id=skill_cat._id,
                         comment=comment, level=level)
        assert len(user.skills) == 1 and skilldict in user.skills

        # Add again the same skill
        level = 'medium'
        comment = 'test comment 2'
        self.app.get('/auth/user_info/skills/')
        self.app.post('/auth/user_info/skills/save_skill',
                      params=dict(
                          level=level,
                          comment=comment,
                          selected_skill=str(skill_cat.trove_cat_id),
                          _csrf_token=self.app.cookies['_csrf_token'],
                      ))
        user = M.User.query.get(username='test-admin')
        skilldict = dict(category_id=skill_cat._id,
                         comment=comment, level=level)
        assert len(user.skills) == 1 and skilldict in user.skills

        # Add an invalid skill
        level2 = 'not a level'
        comment2 = 'test comment 2'
        self.app.post('/auth/user_info/skills/save_skill',
                      params=dict(
                          level=level2,
                          comment=comment2,
                          selected_skill=str(skill_cat.trove_cat_id),
                          _csrf_token=self.app.cookies['_csrf_token'],
                      ))
        user = M.User.query.get(username='test-admin')
        # Check that everything is as it was before
        assert len(user.skills) == 1 and skilldict in user.skills

        # Remove a skill
        self.app.get('/auth/user_info/skills/')
        self.app.post('/auth/user_info/skills/remove_skill',
                      params=dict(
                          categoryid=str(skill_cat.trove_cat_id),
                          _csrf_token=self.app.cookies['_csrf_token'],
                      ))
        user = M.User.query.get(username='test-admin')
        assert len(user.skills) == 0

    @td.with_user_project('test-admin')
    def test_user_message(self):
        self.app.get('/').follow()  # establish session
        assert not M.User.query.get(username='test-admin').get_pref('disable_user_messages')
        self.app.post('/auth/preferences/user_message',
                      params={'_csrf_token': self.app.cookies['_csrf_token'],
                              })
        assert M.User.query.get(username='test-admin').get_pref('disable_user_messages')
        self.app.post('/auth/preferences/user_message',
                      params={'allow_user_messages': 'on',
                              '_csrf_token': self.app.cookies['_csrf_token'],
                              })
        assert not M.User.query.get(username='test-admin').get_pref('disable_user_messages')

    @td.with_user_project('test-admin')
    def test_additional_page(self):
        class MyPP(plugin.UserPreferencesProvider):
            def not_page(self):
                return 'not page'

            @expose()
            def new_page(self):
                return 'new page'

        with mock.patch.object(plugin.UserPreferencesProvider, 'get') as upp_get:
            upp_get.return_value = MyPP()
            r = self.app.get('/auth/new_page')
            assert r.text == 'new page'
            self.app.get('/auth/not_page', status=404)


class TestPasswordReset(TestController):
    test_primary_email = 'testprimaryaddr@mail.com'

    def setup_method(self, method):
        super().setup_method(method)
        # so test-admin isn't automatically logged in for all requests
        self.app.extra_environ = {'disable_auth_magic': 'True'}

    @patch('allura.model.User.send_password_reset_email')
    @patch('allura.lib.plugin.LocalAuthenticationProvider.resend_verification_link')
    @patch('allura.tasks.mail_tasks.sendmail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_email_unconfirmed(self, gen_message_id, sendmail, p_sendlink, p_sendpwd):
        user = M.User.query.get(username='test-admin')
        user.pending = True
        email = M.EmailAddress.find(
            {'claimed_by_user_id': user._id}).first()
        email.confirmed = False
        ThreadLocalODMSession.flush_all()
        self.app.get('/').follow()  # establish session
        self.app.post('/auth/password_recovery_hash', {'email': email.email,
                                                       '_csrf_token': self.app.cookies['_csrf_token'],
                                                       })
        hash = user.get_tool_data('AuthPasswordReset', 'hash')
        assert hash is None
        p_sendlink.assert_called_once()
        p_sendpwd.assert_not_called()

    @patch('allura.tasks.mail_tasks.sendmail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_user_disabled(self, gen_message_id, sendmail):
        user = M.User.query.get(username='test-admin')
        email = M.EmailAddress.find(
            {'claimed_by_user_id': user._id}).first()
        user.disabled = True
        ThreadLocalODMSession.flush_all()
        self.app.get('/').follow()  # establish session
        self.app.post('/auth/password_recovery_hash', {'email': email.email,
                                                       '_csrf_token': self.app.cookies['_csrf_token'],
                                                       })
        hash = user.get_tool_data('AuthPasswordReset', 'hash')
        assert hash is None

    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_only_primary_email_reset_allowed(self, gen_message_id, sendmail):
        self.app.get('/').follow()  # establish session
        user = M.User.query.get(username='test-admin')
        user.claim_address(self.test_primary_email)
        user.set_pref('email_address', self.test_primary_email)

        email = M.EmailAddress.find({'email': self.test_primary_email}).first()
        email.confirmed = True
        ThreadLocalODMSession.flush_all()

        with h.push_config(config, **{'auth.allow_non_primary_email_password_reset': 'false'}):
            self.app.post('/auth/password_recovery_hash', {'email': self.test_primary_email,
                                                           '_csrf_token': self.app.cookies['_csrf_token'],
                                                           })
            hash = user.get_tool_data('AuthPasswordReset', 'hash')
            assert hash is not None
            args, kwargs = sendmail.post.call_args
            assert kwargs['toaddr'] == self.test_primary_email

    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_non_primary_email_reset_allowed(self, gen_message_id, sendmail):
        self.app.get('/').follow()  # establish session
        user = M.User.query.get(username='test-admin')
        email1 = M.EmailAddress.find({'claimed_by_user_id': user._id}).first()
        user.claim_address(self.test_primary_email)
        user.set_pref('email_address', self.test_primary_email)
        email = M.EmailAddress.find({'email': self.test_primary_email}).first()
        email.confirmed = True
        ThreadLocalODMSession.flush_all()
        with h.push_config(config, **{'auth.allow_non_primary_email_password_reset': 'true'}):
            self.app.post('/auth/password_recovery_hash', {'email': email1.email,
                                                           '_csrf_token': self.app.cookies['_csrf_token'],
                                                           })
            hash = user.get_tool_data('AuthPasswordReset', 'hash')
            assert hash is not None
            args, kwargs = sendmail.post.call_args
            assert kwargs['toaddr'] == email1.email

    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_reset_for_confirmed_owner_not_earlier_unconfirmed_claim(self, gen_message_id, sendmail):
        self.app.get('/').follow()  # establish session
        other = M.User.query.get(username='test-user')
        user = M.User.query.get(username='test-admin')
        M.EmailAddress(email=self.test_primary_email, claimed_by_user_id=other._id, confirmed=False)
        ThreadLocalODMSession.flush_all()
        M.EmailAddress(email=self.test_primary_email, claimed_by_user_id=user._id, confirmed=True)
        ThreadLocalODMSession.flush_all()

        self.app.post('/auth/password_recovery_hash', {'email': self.test_primary_email,
                                                       '_csrf_token': self.app.cookies['_csrf_token'],
                                                       })
        assert user.get_tool_data('AuthPasswordReset', 'hash')
        assert not other.get_tool_data('AuthPasswordReset', 'hash')
        args, kwargs = sendmail.post.call_args
        assert kwargs['toaddr'] == self.test_primary_email

    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_password_reset(self, gen_message_id, sendsimplemail):
        self.app.get('/').follow()  # establish session
        user = M.User.query.get(username='test-admin')
        email = M.EmailAddress.find({'claimed_by_user_id': user._id}).first()
        email.confirmed = True
        ThreadLocalODMSession.flush_all()
        old_pw_hash = user.password

        # request a reset
        with td.audits('Password recovery link sent to: ' + email.email, user=True):
            r = self.app.post('/auth/password_recovery_hash', {'email': email.email,
                                                               '_csrf_token': self.app.cookies['_csrf_token'],
                                                               })
        # confirm some fields
        hash = user.get_tool_data('AuthPasswordReset', 'hash')
        hash_expiry = user.get_tool_data('AuthPasswordReset', 'hash_expiry')
        assert hash is not None
        assert hash_expiry is not None

        # confirm email sent
        text = '''Your username is test-admin

To update your password on {}, please visit the following URL:

{}/auth/forgotten_password/{}'''.format(config['site_name'], config['base_url'], hash)
        sendsimplemail.post.assert_called_once_with(
            sender='noreply@localhost',
            toaddr=email.email,
            fromaddr='"{}" <{}>'.format(config['site_name'], config['forgemail.return_path']),
            reply_to=config['forgemail.return_path'],
            subject='Allura Password recovery',
            message_id=gen_message_id(),
            text=text)

        # load reset form and fill it out
        r = self.app.get('/auth/forgotten_password/%s' % hash)
        assert 'Enter a new password for: test-admin' in r
        assert 'New Password:' in r
        assert 'New Password (again):' in r
        form = r.forms[0]
        form['pw'] = form['pw2'] = 'foo'  # old password
        with h.push_config(config, **{'auth.min_password_len': 3}):
            r = form.submit()
        print(r)
        if r.status == 200:
            assert [] == r.html.find_all(attrs={'class': 'fielderror'})
        assert 'Your old and new password should not be the same' in self.webflash(r)
        r = r.follow()

        # fill it out correctly
        form = r.forms[0]
        form['pw'] = form['pw2'] = new_password = '154321'
        with td.audits(r'Password changed \(through recovery process\)', user=True, event_type='account.password.changed'):
            # escape parentheses, so they would not be treated as regex group
            r = form.submit()

        # verify 'Password Changed' email sent
        args, kwargs = sendsimplemail.post.call_args
        assert kwargs['toaddr'] == user._id
        assert kwargs['subject'] == 'Password Changed'

        # confirm password changed and works
        user = M.User.query.get(username='test-admin')
        assert old_pw_hash != user.password
        provider = plugin.LocalAuthenticationProvider(None)
        assert provider.validate_password(user, new_password)

        # confirm reset fields cleared
        user = M.User.query.get(username='test-admin')
        hash = user.get_tool_data('AuthPasswordReset', 'hash')
        hash_expiry = user.get_tool_data('AuthPasswordReset', 'hash_expiry')
        assert hash == ''
        assert hash_expiry == ''

        # confirm can log in now in same session
        r = r.follow()
        assert 'Log Out' not in r, r
        form = r.forms[0]
        encoded = self.app.antispam_field_names(r.form)
        form[encoded['username']] = 'test-admin'
        form[encoded['password']] = new_password
        r = form.submit(status=302)
        r = r.follow().follow()
        assert 'Log Out' in r, r

    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_capitalized_email_entered(self, gen_message_id, sendmail):
        self.app.get('/').follow()  # establish session
        user = M.User.query.get(username='test-admin')
        email = M.EmailAddress.find({'claimed_by_user_id': user._id}).first()
        email.confirmed = True
        ThreadLocalODMSession.flush_all()

        # request a reset
        with td.audits('Password recovery link sent to: ' + email.email, user=True):
            r = self.app.post('/auth/password_recovery_hash', {'email': email.email.capitalize(),  # NOTE THIS
                                                               '_csrf_token': self.app.cookies['_csrf_token'],
                                                               })
        # confirm it worked
        hash = user.get_tool_data('AuthPasswordReset', 'hash')
        assert hash is not None

    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    def test_hash_expired(self, gen_message_id, sendmail):
        user = M.User.query.get(username='test-admin')
        email = M.EmailAddress.find(
            {'claimed_by_user_id': user._id}).first()
        email.confirmed = True
        ThreadLocalODMSession.flush_all()
        self.app.get('/').follow()  # establish session
        r = self.app.post('/auth/password_recovery_hash', {'email': email.email,
                                                           '_csrf_token': self.app.cookies['_csrf_token'],
                                                           })
        user = M.User.by_username('test-admin')
        hash = user.get_tool_data('AuthPasswordReset', 'hash')
        user.set_tool_data('AuthPasswordReset',
                           hash_expiry=datetime(2000, 10, 10))
        r = self.app.get('/auth/forgotten_password/%s' % hash)
        assert 'Password reset link is invalid or expired' in r.follow().follow().text
        r = self.app.post('/auth/set_new_password/%s' %
                          hash.encode('utf-8'), {'pw': '154321', 'pw2': '154321',
                                                 '_csrf_token': self.app.cookies['_csrf_token'],
                                                 })
        assert 'Unable to process password reset' in r.follow().follow().text

    def test_hash_invalid(self):
        r = self.app.get('/auth/forgotten_password/123412341234', status=302)
        assert 'Unable to process password reset' in r.follow().follow().text

    @patch('allura.lib.plugin.AuthenticationProvider')
    def test_provider_disabled(self, AP):
        user = M.User.query.get(username='test-admin')
        ap = AP.get()
        ap.forgotten_password_process = False
        ap.authenticate_request()._id = user._id
        ap.by_username().username = user.username
        self.app.get('/auth/forgotten_password', status=404)
        self.app.get('/').follow()  # establish session
        self.app.post('/auth/set_new_password',
                      {'pw': 'foo', 'pw2': 'foo', '_csrf_token': self.app.cookies['_csrf_token']},
                      status=404)
        self.app.post('/auth/password_recovery_hash',
                      {'email': 'foo', '_csrf_token': self.app.cookies['_csrf_token']},
                      status=404)

    @patch('allura.lib.plugin.AuthenticationProvider.hibp_password_check_enabled', Mock(return_value=True))
    @patch('allura.tasks.mail_tasks.sendsimplemail')
    @patch('allura.lib.helpers.gen_message_id')
    @pytest.mark.network
    def test_pwd_reset_hibp_check(self, gen_message_id, sendmail):
        self.app.get('/').follow()  # establish session
        user = M.User.query.get(username='test-admin')
        email = M.EmailAddress.find({'claimed_by_user_id': user._id}).first()
        email.confirmed = True
        ThreadLocalODMSession.flush_all()

        # request a reset
        r = self.app.post('/auth/password_recovery_hash', {'email': email.email,
                                                           '_csrf_token': self.app.cookies['_csrf_token'],
                                                           })
        hash = user.get_tool_data('AuthPasswordReset', 'hash')

        # load reset form and fill it out with weak password
        r = self.app.get('/auth/forgotten_password/%s' % hash)
        form = r.forms[0]
        form['pw'] = form['pw2'] = new_password = 'password'
        r = form.submit()
        assert 'Unsafe' in str(r.headers)

        # fill it out again, with a stronger password
        r = r.follow()
        form = r.forms[0]
        form['pw'] = form['pw2'] = new_password = 'oj35h9u34280j924hnuiw'  # something unlikely to trip at hibp
        r = form.submit()
        assert 'Unsafe' not in str(r.headers)

        # confirm password changed and works
        user = M.User.query.get(username='test-admin')
        provider = plugin.LocalAuthenticationProvider(None)
        assert provider.validate_password(user, new_password)

        # confirm can log in now in same session
        r = r.follow()
        assert 'Log Out' not in r, r
        form = r.forms[0]
        encoded = self.app.antispam_field_names(r.form)
        form[encoded['username']] = 'test-admin'
        form[encoded['password']] = new_password
        r = form.submit(status=302)
        r = r.follow().follow()
        assert 'Log Out' in r, r


class TestOAuth(TestController):
    def test_register_deregister_app(self):
        # register
        r = self.app.get('/auth/oauth/')
        r = self.app.post('/auth/oauth/register',
                          params={'application_name': 'oautstapp', 'application_description': 'Oauth rulez',
                                  'redirect_url_1': 'https://example.com/cb',
                                  '_csrf_token': self.app.cookies['_csrf_token'],
                                  }).follow()
        assert 'oautstapp' in r
        assert M.OAuthConsumerToken.query.get(name='oautstapp').redirect_uris == ['https://example.com/cb']
        # deregister
        assert r.forms[0].action == 'deregister'
        r.forms[0].submit()
        r = self.app.get('/auth/oauth/')
        assert 'oautstapp' not in r

    def test_register_app_requires_redirect_url(self):
        # the form marks it required, but a hand-crafted POST could omit the field entirely
        self.app.get('/auth/oauth/')
        r = self.app.post('/auth/oauth/register',
                          params={'application_name': 'noredirect', 'application_description': 'x',
                                  '_csrf_token': self.app.cookies['_csrf_token'],
                                  })
        assert 'At least one Redirect URL is required' in self.webflash(r)
        assert M.OAuthConsumerToken.query.get(name='noredirect') is None

    def test_redirect_url_fields_unlabeled(self):
        # only the first gets a label; the others line up under it via margin-left, not a grid label column
        r = self.app.get('/auth/oauth/')
        assert 'Redirect URL(s):' in r
        assert 'Redirect_url_2' not in r
        assert 'Redirect_url_3' not in r

    def test_register_duplicate_name(self):
        self.app.get('/auth/oauth/')  # establish session
        params = {'application_name': 'dupapp', 'application_description': 'x',
                  'redirect_url_1': 'https://example.com/cb',
                  '_csrf_token': self.app.cookies['_csrf_token']}
        self.app.post('/auth/oauth/register', params=params, status=302)
        app = M.OAuthConsumerToken.query.get(name='dupapp')
        # an _id of your own app must not let the name validator wave a duplicate through to the unique index
        r = self.app.post('/auth/oauth/register', params=dict(params, _id=str(app._id)), status=302)
        assert 'That name is already taken' in self.webflash(r)
        assert M.OAuthConsumerToken.query.find({'name': 'dupapp'}).count() == 1

    def test_edit_app(self):
        self.app.get('/auth/oauth/')  # establish session
        self.app.post('/auth/oauth/register',
                      params={'application_name': 'oautstapp', 'application_description': 'Oauth rulez',
                              'redirect_url_1': 'https://example.com/cb',
                              '_csrf_token': self.app.cookies['_csrf_token'],
                              }, status=302)
        app = M.OAuthConsumerToken.query.get(name='oautstapp')

        r = self.app.get(f'/auth/oauth/edit/{app._id}')
        form = [f for f in r.forms.values() if f.action == '/auth/oauth/update'][0]
        assert form['application_name'].value == 'oautstapp'
        assert form['redirect_url_1'].value == 'https://example.com/cb'
        # keeping the same name must not trip the uniqueness validator
        form['application_description'] = 'now with feeling'
        form['redirect_url_1'] = 'https://example.com/newcb'
        form['redirect_url_2'] = 'https://example.com/other'
        r = form.submit().follow()

        app = M.OAuthConsumerToken.query.get(name='oautstapp')
        assert app.description == 'now with feeling'
        assert app.redirect_uris == ['https://example.com/newcb', 'https://example.com/other']

    def test_edit_app_legacy_can_add_redirect_url(self):
        # app registered before redirect URLs existed; owner can add one to opt into callback validation
        app = M.OAuthConsumerToken(name='legacyapp', user_id=M.User.by_username('test-admin')._id)
        ThreadLocalODMSession.flush_all()
        assert app.redirect_uris == []

        self.app.get('/auth/oauth/')
        r = self.app.post('/auth/oauth/update',
                          params={'_id': str(app._id), 'application_name': 'legacyapp',
                                  'application_description': '', 'redirect_url_1': 'https://example.com/cb',
                                  '_csrf_token': self.app.cookies['_csrf_token'],
                                  }, status=302)
        assert 'OAuth Application updated' in self.webflash(r)
        assert M.OAuthConsumerToken.query.get(name='legacyapp').redirect_uris == ['https://example.com/cb']

    def test_edit_app_not_owner(self):
        app = M.OAuthConsumerToken(name='someoneelses', user_id=M.User.by_username('test-admin')._id,
                                   redirect_uris=['https://example.com/cb'])
        ThreadLocalODMSession.flush_all()
        self.app.get('/auth/oauth/')
        env = {'username': 'test-user'}
        r = self.app.get(f'/auth/oauth/edit/{app._id}', extra_environ=env)
        assert 'Invalid app ID' in self.webflash(r)
        r = self.app.post('/auth/oauth/update',
                          params={'_id': str(app._id), 'application_name': 'hijacked',
                                  'redirect_url_1': 'https://evil.com/cb',
                                  '_csrf_token': self.app.cookies['_csrf_token'],
                                  }, extra_environ=env)
        assert 'Invalid app ID' in self.webflash(r)
        assert M.OAuthConsumerToken.query.get(name='someoneelses').redirect_uris == ['https://example.com/cb']

    def test_edit_app_bad_id(self):
        self.app.get('/auth/oauth/')
        r = self.app.get('/auth/oauth/edit/not-an-objectid')
        assert 'Invalid app ID' in self.webflash(r)

    def test_edit_app_requires_redirect_url(self):
        app = M.OAuthConsumerToken(name='needsurl', user_id=M.User.by_username('test-admin')._id,
                                   redirect_uris=['https://example.com/cb'])
        ThreadLocalODMSession.flush_all()
        self.app.get('/auth/oauth/')
        r = self.app.post('/auth/oauth/update',
                          params={'_id': str(app._id), 'application_name': 'needsurl',
                                  'application_description': '',
                                  '_csrf_token': self.app.cookies['_csrf_token'],
                                  })
        assert 'At least one Redirect URL is required' in self.webflash(r)
        assert M.OAuthConsumerToken.query.get(name='needsurl').redirect_uris == ['https://example.com/cb']

    def test_generate_revoke_access_token(self):
        # generate
        self.app.get('/').follow()  # establish session
        r = self.app.post('/auth/oauth/register',
                          params={'application_name': 'oautstapp', 'application_description': 'Oauth rulez',
                                  'redirect_url_1': 'https://example.com/cb',
                                  '_csrf_token': self.app.cookies['_csrf_token'],
                                  }, status=302)
        r = self.app.get('/auth/oauth/')
        assert r.forms[1].action == 'generate_access_token'
        r = r.forms[1].submit(extra_environ={'username': 'test-user'})  # not the right user
        assert "Invalid app ID" in self.webflash(r)                   # gets an error
        r = self.app.get('/auth/oauth/')                                # do it again
        r = r.forms[1].submit()                                         # as correct user
        assert '' == self.webflash(r)

        r = self.app.get('/auth/oauth/')
        assert 'Bearer Token:' in r
        assert (
            M.OAuthAccessToken.for_user(M.User.by_username('test-admin')) != [])
        # revoke
        assert r.forms[0].action == 'revoke_access_token'
        r.forms[0].submit()
        r = self.app.get('/auth/oauth/')
        assert r.forms[0].action != 'revoke_access_token'
        assert (
            M.OAuthAccessToken.for_user(M.User.by_username('test-admin')) == [])

    def _oauth1_authorize(self):
        user = M.User.by_username('test-admin')
        M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            secret_key='test-client-secret',
            user_id=user._id,
            description='ctok_desc',
            redirect_uris=['https://my.domain.com/callback'],
        )
        ThreadLocalODMSession.flush_all()
        oauth_params = dict(
            client_key='api_key_api_key_12345',
            client_secret='test-client-secret',
            callback_uri='https://my.domain.com/callback',
        )
        r = self.app.post(*oauth1_webtest('/rest/oauth/request_token', oauth_params, method='POST'))
        rtok = parse_qs(r.text)['oauth_token'][0]
        rsecr = parse_qs(r.text)['oauth_token_secret'][0]
        assert rtok
        assert rsecr
        r = self.app.get('/rest/oauth/authorize',
                         params={'oauth_token': rtok})
        r = r.forms[0].submit('yes')
        assert r.location.startswith('https://my.domain.com/callback')
        pin = parse_qs(urlparse(r.location).query)['oauth_verifier'][0]
        assert pin
        return dict(
            client_key='api_key_api_key_12345',
            client_secret='test-client-secret',
            resource_owner_key=rtok,
            resource_owner_secret=rsecr,
            verifier=pin,
        )

    def test_access_token_of_disabled_user(self):
        oauth_params = self._oauth1_authorize()
        M.User.by_username('test-admin').disabled = True
        ThreadLocalODMSession.flush_all()
        num_tokens = M.OAuthAccessToken.query.find().count()
        self.app.post(*oauth1_webtest('/rest/oauth/access_token', oauth_params, method='POST'), status=401)
        assert M.OAuthAccessToken.query.find().count() == num_tokens

    def test_interactive(self):
        oauth_params = self._oauth1_authorize()
        r = self.app.post(*oauth1_webtest('/rest/oauth/access_token', oauth_params, method='POST'))
        atok = parse_qs(r.text)
        assert len(atok['oauth_token']) == 1
        assert len(atok['oauth_token_secret']) == 1

        # now use the tokens & secrets to make a full OAuth request:
        oauth_token = atok['oauth_token'][0]
        oauth_secret = atok['oauth_token_secret'][0]
        oaurl, oaparams, oahdrs, oaextraenv = oauth1_webtest('/rest/p/test/', dict(
            client_key='api_key_api_key_12345',
            client_secret='test-client-secret',
            resource_owner_key=oauth_token,
            resource_owner_secret=oauth_secret,
            signature_type='query'
        ))
        resp = self.app.get(oaurl, oaparams, oahdrs, oaextraenv, status=200)
        for tool in resp.json['tools']:
            if tool['name'] == 'admin':
                break  # good, found Admin
        else:
            raise AssertionError(f"No 'admin' tool in response, maybe authorizing as correct user failed. {resp.json}")

        # definitely bad request
        self.app.get(oaurl.replace('oauth_signature=', 'removed='), oaparams, oahdrs, oaextraenv, status=401)

    def test_authorize_ok(self):
        user = M.User.by_username('test-admin')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=user._id,
            description='ctok_desc',
        )
        M.OAuthRequestToken(
            api_key='api_key_reqtok_12345',
            consumer_token_id=ctok._id,
            callback='oob',
            user_id=user._id,
        )
        ThreadLocalODMSession.flush_all()
        r = self.app.get('/rest/oauth/authorize', params={'oauth_token': 'api_key_reqtok_12345'})
        assert 'ctok_desc' in r.text
        assert 'api_key_reqtok_12345' in r.text
        assert 'you will be sent to' not in r.text

    def test_authorize_redirect_host(self):
        user = M.User.by_username('test-admin')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=user._id,
            description='ctok_desc',
        )
        expected = {
            'https://my.domain.com:8443/callback': 'my.domain.com:8443',
            'https://my.domain.com:pass@evil.com/cb': 'evil.com',
            'https://\u0430pple.com/cb': 'xn--pple-43d.com',
        }
        for i, (callback, host) in enumerate(expected.items()):
            M.OAuthRequestToken(
                api_key=f'api_key_reqtok_{i}',
                consumer_token_id=ctok._id,
                callback=callback,
                user_id=user._id,
            )
            ThreadLocalODMSession.flush_all()
            r = self.app.get('/rest/oauth/authorize', params={'oauth_token': f'api_key_reqtok_{i}'})
            assert f'you will be sent to <strong>{host}</strong>' in r.text

    def test_authorize_invalid(self):
        resp = self.app.get('/rest/oauth/authorize', params={'oauth_token': 'api_key_reqtok_12345'}, status=400)
        resp.mustcontain('error=invalid_client')

    def test_authorize_subresource_rejected(self):
        for dest in ('image', 'iframe'):
            self.app.get('/rest/oauth/authorize', params={'oauth_token': 'api_key_reqtok_12345'},
                         headers={'Sec-Fetch-Dest': dest}, status=403)
        self.app.get('/rest/oauth/authorize', params={'oauth_token': 'api_key_reqtok_12345'},
                     headers={'Sec-Fetch-Dest': 'document'}, status=400)

    def test_authorize_expired(self):
        user = M.User.by_username('test-admin')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=user._id,
            description='ctok_desc',
        )
        M.OAuthRequestToken(
            _id=ObjectId.from_datetime(datetime.utcnow() - timedelta(minutes=11)),
            api_key='api_key_reqtok_12345',
            consumer_token_id=ctok._id,
            callback='oob',
            user_id=None,
        )
        ThreadLocalODMSession.flush_all()
        resp = self.app.get('/rest/oauth/authorize', params={'oauth_token': 'api_key_reqtok_12345'}, status=400)
        resp.mustcontain('error=invalid_client')
        self.app.post('/rest/oauth/do_authorize', params={'yes': '1', 'oauth_token': 'api_key_reqtok_12345'},
                      status=400)

    def test_do_authorize_no(self):
        user = M.User.by_username('test-admin')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=user._id,
            description='ctok_desc',
        )
        M.OAuthRequestToken(
            api_key='api_key_reqtok_12345',
            consumer_token_id=ctok._id,
            callback='oob',
            user_id=user._id,
        )
        ThreadLocalODMSession.flush_all()
        self.app.post('/rest/oauth/do_authorize',
                      params={'no': '1', 'oauth_token': 'api_key_reqtok_12345'})
        assert M.OAuthRequestToken.query.get(api_key='api_key_reqtok_12345') is None

    def test_do_authorize_no_other_users_token(self):
        user = M.User.by_username('test-admin')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=user._id,
            description='ctok_desc',
        )
        M.OAuthRequestToken(
            api_key='api_key_reqtok_12345',
            consumer_token_id=ctok._id,
            callback='oob',
            user_id=user._id,
        )
        ThreadLocalODMSession.flush_all()
        self.app.post('/rest/oauth/do_authorize', params={'no': '1', 'oauth_token': 'api_key_reqtok_12345'},
                      extra_environ={'username': 'test-user'})
        assert M.OAuthRequestToken.query.get(api_key='api_key_reqtok_12345') is not None

    def test_do_authorize_oob(self):
        user = M.User.by_username('test-admin')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=user._id,
            description='ctok_desc',
        )
        M.OAuthRequestToken(
            api_key='api_key_reqtok_12345',
            consumer_token_id=ctok._id,
            callback='oob',
            user_id=user._id,
        )
        ThreadLocalODMSession.flush_all()
        r = self.app.post('/rest/oauth/do_authorize', params={'yes': '1', 'oauth_token': 'api_key_reqtok_12345'})
        assert r.html.find(string=re.compile('^PIN: ')) is not None

    def test_do_authorize_cb(self):
        user = M.User.by_username('test-admin')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=user._id,
            description='ctok_desc',
        )
        M.OAuthRequestToken(
            api_key='api_key_reqtok_12345',
            consumer_token_id=ctok._id,
            callback='http://my.domain.com/callback',
            user_id=user._id,
        )
        ThreadLocalODMSession.flush_all()
        r = self.app.post('/rest/oauth/do_authorize', params={'yes': '1', 'oauth_token': 'api_key_reqtok_12345'})
        assert r.location.startswith('http://my.domain.com/callback?oauth_token=api_key_reqtok_12345&oauth_verifier=')

    def test_do_authorize_cb_params(self):
        user = M.User.by_username('test-admin')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=user._id,
            description='ctok_desc',
        )
        M.OAuthRequestToken(
            api_key='api_key_reqtok_12345',
            consumer_token_id=ctok._id,
            callback='http://my.domain.com/callback?myparam=foo',
            user_id=user._id,
        )
        ThreadLocalODMSession.flush_all()
        r = self.app.post('/rest/oauth/do_authorize', params={'yes': '1', 'oauth_token': 'api_key_reqtok_12345'})
        url = 'http://my.domain.com/callback?myparam=foo&oauth_token=api_key_reqtok_12345&oauth_verifier='
        assert r.location.startswith(url)

    def test_authorize_binds_approving_user(self):
        attacker = M.User.by_username('test-user')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=attacker._id,
            description='ctok_desc',
        )
        M.OAuthRequestToken(
            api_key='api_key_reqtok_12345',
            consumer_token_id=ctok._id,
            callback='oob',
            user_id=None,
        )
        ThreadLocalODMSession.flush_all()
        # victim only views the consent page
        self.app.get('/rest/oauth/authorize', params={'oauth_token': 'api_key_reqtok_12345'},
                     extra_environ={'username': 'test-admin'})
        ThreadLocalODMSession.close_all()
        assert M.OAuthRequestToken.query.get(api_key='api_key_reqtok_12345').user_id is None
        # attacker approves from their own session
        r = self.app.post('/rest/oauth/do_authorize', params={'yes': '1', 'oauth_token': 'api_key_reqtok_12345'},
                          extra_environ={'username': 'test-user'})
        assert r.html.find(string=re.compile('^PIN: ')) is not None
        ThreadLocalODMSession.close_all()
        assert M.OAuthRequestToken.query.get(api_key='api_key_reqtok_12345').user_id == attacker._id

    def test_do_authorize_already_approved_by_other_user(self):
        user = M.User.by_username('test-admin')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=user._id,
            description='ctok_desc',
        )
        M.OAuthRequestToken(
            api_key='api_key_reqtok_12345',
            consumer_token_id=ctok._id,
            callback='oob',
            user_id=None,
        )
        ThreadLocalODMSession.flush_all()
        params = {'yes': '1', 'oauth_token': 'api_key_reqtok_12345'}
        self.app.post('/rest/oauth/do_authorize', params=params)
        # same user again (e.g. double-click) is ok
        self.app.post('/rest/oauth/do_authorize', params=params)
        ThreadLocalODMSession.close_all()
        pin = M.OAuthRequestToken.query.get(api_key='api_key_reqtok_12345').validation_pin

        self.app.post('/rest/oauth/do_authorize', params=params, extra_environ={'username': 'test-user'}, status=400)
        ThreadLocalODMSession.close_all()
        rtok = M.OAuthRequestToken.query.get(api_key='api_key_reqtok_12345')
        assert rtok.user_id == user._id
        assert rtok.validation_pin == pin

    def test_do_authorize_invalid_token(self):
        self.app.post('/rest/oauth/do_authorize', params={'no': '1', 'oauth_token': 'nonexistent'}, status=401)


class TestOAuth2(TestController):
    @pytest.fixture
    def mock_client(self):
        user = M.User.by_username('test-admin')
        M.OAuth2ClientApp(
            client_id='client_12345',
            client_secret='98765',
            user_id=user._id,
            name='testoauth2',
            description='test client',
            response_type='code',
            redirect_uris=['https://localhost/']
        )
        ThreadLocalODMSession.flush_all()

    @pytest.fixture
    def mock_credentials(self):
        return dict(client_id='client_12345', redirect_uri='https://localhost/', response_type='code', state=None)

    @pytest.fixture
    def mock_valid_token(self):
        user = M.User.by_username('test-admin')
        M.OAuth2AccessToken(
            client_id='client_12345',
            access_token='ULy1kNFFSCYCscfcoS2oF5Z8i61Mx8',
            refresh_token='QuoBOJ6CWJlrg0CSXMKDyTezQQHPOP',
            scopes=[],
            expires_at=datetime.utcnow() + timedelta(hours=1),
            user_id=user._id
        )
        ThreadLocalODMSession.flush_all()

    @pytest.fixture
    def mock_expired_token(self):
        user = M.User.by_username('test-admin')
        M.OAuth2AccessToken(
            client_id='client_12345',
            access_token='ULy1kNFFSCYCscfcoS2oF5Z8i61Mx8',
            refresh_token='QuoBOJ6CWJlrg0CSXMKDyTezQQHPOP',
            scopes=[],
            expires_at=datetime.utcnow() - timedelta(days=1),
            user_id=user._id
        )
        ThreadLocalODMSession.flush_all()

    @pytest.fixture
    def mock_valid_authorization_code(self):
        user = M.User.by_username('test-admin')
        M.OAuth2AuthorizationCode(
            client_id='client_12345',
            authorization_code='XToC3m9whoA304HMMKOOUF678n6s6r',
            scopes=[],
            redirect_uri='https://localhost/',
            user_id=user._id,
            expires_at=datetime.utcnow() + timedelta(minutes=10)
        )
        ThreadLocalODMSession.flush_all()

    @pytest.fixture
    def mock_expired_authorization_code(self):
        user = M.User.by_username('test-admin')
        M.OAuth2AuthorizationCode(
            client_id='client_12345',
            authorization_code='XToC3m9whoA304HMMKOOUF678n6s6r',
            scopes=[],
            redirect_uri='https://localhost/',
            user_id=user._id,
            expires_at=datetime.utcnow() - timedelta(minutes=10),
            # Code verifier: iX7BOwXKgX2PH1diMIN_RQDiczkFTYAyzc-bhUVC3iCD3P2l_fYQYCORcLKbw2uGjGTX9UUBTAIqcjAdf3QRCQ
            code_challenge='CqIDFfrLC7TTUzeCUdHryYMCUdiXjQsqX6qHgQtsFOQ',
            code_challenge_method='S256'
        )
        ThreadLocalODMSession.flush_all()

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_register_deregister_client(self):
        # register
        r = self.app.get('/auth/oauth/')
        form = [f for f in r.forms.values() if f.action == 'register2'][0]
        form['application_name'] = 'testoauth2'
        form['application_description'] = 'Oauth2 Test'
        form['redirect_url_1'] = 'https://example.com/'
        r = form.submit().follow()

        assert 'testoauth2' in r

        # deregister
        form = [f for f in r.forms.values() if f.action == 'deregister2'][0]
        form.submit()
        r = self.app.get('/auth/oauth/')
        assert 'testoauth2' not in r

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_edit_client(self):
        M.OAuth2ClientApp(
            client_id='client_edit_1', client_secret='98765',
            user_id=M.User.by_username('test-admin')._id,
            name='editme', description='before', redirect_uris=['https://example.com/cb'],
        )
        ThreadLocalODMSession.flush_all()

        r = self.app.get('/auth/oauth/edit2/client_edit_1')
        form = [f for f in r.forms.values() if f.action == '/auth/oauth/update2'][0]
        assert form['application_name'].value == 'editme'
        assert form['redirect_url_1'].value == 'https://example.com/cb'
        form['application_description'] = 'after'
        form['redirect_url_1'] = 'https://example.com/newcb'
        form.submit().follow()

        client = M.OAuth2ClientApp.query.get(client_id='client_edit_1')
        assert client.description == 'after'
        assert client.redirect_uris == ['https://example.com/newcb']

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_edit_client_not_owner(self):
        M.OAuth2ClientApp(
            client_id='client_edit_2', client_secret='98765',
            user_id=M.User.by_username('test-admin')._id,
            name='notyours', redirect_uris=['https://example.com/cb'],
        )
        ThreadLocalODMSession.flush_all()
        self.app.get('/auth/oauth/')
        env = {'username': 'test-user'}
        r = self.app.get('/auth/oauth/edit2/client_edit_2', extra_environ=env)
        assert 'Invalid client ID' in self.webflash(r)
        r = self.app.post('/auth/oauth/update2',
                          params={'client_id': 'client_edit_2', 'application_name': 'hijacked',
                                  'redirect_url_1': 'https://evil.com/cb',
                                  '_csrf_token': self.app.cookies['_csrf_token'],
                                  }, extra_environ=env)
        assert 'Invalid client ID' in self.webflash(r)
        assert M.OAuth2ClientApp.query.get(client_id='client_edit_2').redirect_uris == ['https://example.com/cb']

    @mock.patch.dict(config, {'auth.oauth2.enabled': False})
    def test_edit_client_disabled(self):
        self.app.get('/auth/oauth/edit2/whatever', status=404)

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_authorize(self):
        user = M.User.by_username('test-admin')
        M.OAuth2ClientApp(
            client_id='client_12345',
            client_secret='98765',
            user_id=user._id,
            name='testoauth2',
            description='test client',
            response_type='code',
            redirect_uris=['https://localhost/']
        )
        ThreadLocalODMSession.flush_all()
        r = self.app.get('/auth/oauth2/authorize', params={
            'client_id': 'client_12345',
            'response_type': 'code',
            'redirect_uri': 'https://localhost/',
        })
        assert 'testoauth2' in r.text
        assert 'client_12345' in r.text
        assert 'you will be sent to <strong>localhost</strong>' in r.text

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_authorize_redirect_host_port(self):
        expected = {
            'https://localhost:443/cb': 'localhost:443',
            'https://localhost:8443/cb': 'localhost:8443',
        }
        M.OAuth2ClientApp(
            client_id='client_12345',
            client_secret='98765',
            user_id=M.User.by_username('test-admin')._id,
            name='testoauth2',
            response_type='code',
            redirect_uris=list(expected)
        )
        ThreadLocalODMSession.flush_all()
        for redirect_uri, host in expected.items():
            r = self.app.get('/auth/oauth2/authorize', params={
                'client_id': 'client_12345',
                'response_type': 'code',
                'redirect_uri': redirect_uri,
            })
            assert f'you will be sent to <strong>{host}</strong>' in r.text

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_authorize_rejects_misleading_redirect_uri(self):
        # the consent page shows the redirect uri's netloc as-is, so a lookalike domain must only be possible as
        # punycode, and there can't be a user:pass@ in front of the real host
        redirect_uri = 'https://\u0430pple.com/cb'  # with a Cyrillic а
        M.OAuth2ClientApp(
            client_id='client_12345',
            client_secret='98765',
            user_id=M.User.by_username('test-admin')._id,
            name='testoauth2',
            response_type='code',
            redirect_uris=[redirect_uri]
        )
        ThreadLocalODMSession.flush_all()
        server = OAuth2AuthorizationController().server
        authorize_url = 'https://localhost/auth/oauth2/authorize?client_id=client_12345&response_type=code'
        given = [authorize_url + '&' + urlencode({'redirect_uri': u})
                 for u in [redirect_uri, 'https://apple.com:pass@localhost/cb']]
        for uri in given + [authorize_url]:  # and the registered default
            with pytest.raises(InvalidRedirectURIError):
                server.validate_authorization_request(uri=uri, http_method='GET')

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_do_authorize_no(self):
        user = M.User.by_username('test-admin')
        M.OAuth2ClientApp(
            client_id='client_12345',
            client_secret='98765',
            user_id=user._id,
            name='testoauth2',
            description='test client',
            response_type='code',
            redirect_uris=['https://localhost/']
        )
        ThreadLocalODMSession.flush_all()
        r = self.app.get('/auth/oauth2/authorize', params={
            'client_id': 'client_12345',
            'response_type': 'code',
            'redirect_uri': 'https://localhost/',
            'state': 'xyz',
        })
        r = r.forms[0].submit('no', status=302)
        assert r.location.startswith('https://localhost/?')
        query = parse_qs(urlparse(r.location).query)
        assert query['error'] == ['access_denied']
        assert query['state'] == ['xyz']
        assert M.OAuth2AuthorizationCode.query.get(client_id='client_12345') is None

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_authorize_rejects_operator_injection(self, mock_client):
        self.app.request('/auth/oauth2/authorize?client_id=client_12345&response_type=code',
                         method='GET', body=json.dumps({'client_id': {'$ne': ''}}).encode(),
                         content_type='application/json', status=400)

        r = self.app.get('/auth/oauth2/authorize', params={
            'client_id': 'client_12345',
            'response_type': 'code',
            'redirect_uri': 'https://localhost/',
        })
        form = r.forms[0]
        form['credentials'].force_value(json.dumps({'client_id': {'$ne': ''}, 'redirect_uri': 'https://localhost/',
                                                    'response_type': 'code', 'state': None}))
        form.submit('yes', status=400)
        assert M.OAuth2AuthorizationCode.query.get(client_id='client_12345') is None

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_authorize_and_create_access_token(self):
        # client owned by someone other than the test-admin user that self.app.get/post use
        app_owner = M.User.by_username('test-user')
        M.OAuth2ClientApp(
            client_id='client_12345',
            client_secret='98765',
            user_id=app_owner._id,
            name='testoauth2',
            description='test client',
            response_type='code',
            redirect_uris=['https://localhost/']
        )
        ThreadLocalODMSession.flush_all()

        r = self.app.get('/auth/oauth/')
        r.mustcontain(no='testoauth2')

        # First navigate to the authorization page for the backend to validate the authorization request
        r = self.app.get('/auth/oauth2/authorize', params={
            'client_id': 'client_12345',
            'response_type': 'code',
            'redirect_uri': 'https://localhost/',
        })
        # The submit authorization for the authorization code to be created
        r.forms[0].submit('yes')

        ac = M.OAuth2AuthorizationCode.query.get(client_id='client_12345')
        assert ac is not None

        r = self.app.get('/auth/oauth/')
        r.mustcontain('testoauth2')

        # Create the authorization token
        oauth2_params = dict(
            client_id='client_12345',
            client_secret='98765',
            code=ac.authorization_code,
            grant_type='authorization_code',
            redirect_uri='https://localhost/'
        )
        self.app.post_json('/rest/oauth2/token', oauth2_params, extra_environ={'username': '*anonymous'})
        t = M.OAuth2AccessToken.query.get(client_id='client_12345')
        assert t is not None
        assert t.access_token is not None and t.refresh_token is not None and not t.is_bearer

        r = self.app.get('/auth/oauth/')
        r.mustcontain('testoauth2')

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_revoke_auth_code(self):
        # only the auth code is present, and it gets revoked
        app_owner = M.User.by_username('test-user')
        M.OAuth2ClientApp(
            client_id='client_12345',
            client_secret='98765',
            user_id=app_owner._id,
            name='testoauth2',
            description='test client',
            response_type='code',
            redirect_uris=['https://localhost/']
        )

        user = M.User.by_username('test-admin')
        M.OAuth2AuthorizationCode(
            client_id='client_12345',
            authorization_code='authcode_12345',
            expires_at=datetime.utcnow() + timedelta(minutes=10),
            user_id=user._id,
        )

        ThreadLocalODMSession.flush_all()

        r = self.app.get('/auth/oauth/')
        r.mustcontain('testoauth2')

        form = [f for f in r.forms.values() if f.action == 'revoke_access_token2authcode'][0]
        form.submit()

        assert not M.OAuth2AuthorizationCode.query.get(user_id=user._id)

        r = self.app.get('/auth/oauth/')
        r.mustcontain(no='testoauth2')

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_revoke_access_token(self):
        # both auth code and access token are present, both get revoked
        app_owner = M.User.by_username('test-user')
        M.OAuth2ClientApp(
            client_id='client_12345',
            client_secret='98765',
            user_id=app_owner._id,
            name='testoauth2',
            description='test client',
            response_type='code',
            redirect_uris=['https://localhost/']
        )

        user = M.User.by_username('test-admin')
        M.OAuth2AuthorizationCode(
            client_id='client_12345',
            authorization_code='authcode_12345',
            expires_at=datetime.utcnow() + timedelta(minutes=10),
            user_id=user._id,
        )

        M.OAuth2AccessToken(
            client_id='client_12345',
            access_token='12345',
            refresh_token='54321',
            expires_at=datetime.utcnow() + timedelta(minutes=20),
            user_id=user._id,
        )

        ThreadLocalODMSession.flush_all()

        r = self.app.get('/auth/oauth/')
        r.mustcontain('testoauth2')

        form = [f for f in r.forms.values() if f.action == 'revoke_access_token2'][0]
        form.submit()

        assert not M.OAuth2AuthorizationCode.query.get(user_id=user._id)
        assert not M.OAuth2AccessToken.query.get(user_id=user._id)

        r = self.app.get('/auth/oauth/')
        r.mustcontain(no='testoauth2')

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_pkce(self, mock_client, mock_credentials):
        code_verifier = 'QkatVHgTq_cZj8tTKWPIe78fXpoeszhVq6kLIUxJj8g9tMmfi0XV4dfZHQBXwOiWsLihJotfrOGKR4nZSXA4mA'
        code_challenge = 'BxGpJVKt_l6Srlq3uXPfpxge3TxtxetcWhGXq2958yU'
        code_challenge_method = 'S256'  # Must be uppercase

        # Authorize the app by sending the code challenge and code challenge method as qs param
        params = dict(client_id='client_12345', response_type='code', redirect_uri='https://localhost/',
                      code_challenge=code_challenge,
                      code_challenge_method=code_challenge_method)
        r = self.app.get('/auth/oauth2/authorize', params=params)

        # Authorize app
        r.forms[0].submit('yes')

        # Get the authorization code
        ac = M.OAuth2AuthorizationCode.query.get(client_id='client_12345')
        assert ac is not None

        # Exchange the authorization code for an access token. It should fail if you do not provide the code verifier
        body = dict(client_id='client_12345', client_secret='98765', code=ac.authorization_code,
                    grant_type='authorization_code', redirect_uri='https://localhost/')

        with pytest.raises(webtest.app.AppError) as ex:
            r = self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'})

        assert 'Code verifier required' in str(ex.value)

        # Now provide the code verifier and it should pass
        body.update(code_verifier=code_verifier)
        r = self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'})
        assert r.status_int == 200

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_refresh_token(self, mock_client, mock_valid_token):
        token = M.OAuth2AccessToken.query.get(client_id='client_12345')

        body = dict(client_id='client_12345', client_secret='98765', grant_type='refresh_token',
                    refresh_token=token.refresh_token)
        r = self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'})
        assert r.status_int == 200
        assert r.json['access_token'] != token.access_token
        assert r.json['refresh_token'] != token.refresh_token

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_token_rejects_operator_injection(self, mock_client, mock_valid_token, mock_valid_authorization_code):
        bodies = [
            dict(client_id='client_12345', client_secret={'$ne': ''}, grant_type='refresh_token',
                 refresh_token={'$ne': ''}),
            dict(client_id='client_12345', client_secret={'$ne': ''}, grant_type='authorization_code',
                 code={'$ne': ''}, redirect_uri='https://localhost/'),
            [['client_id', 'client_12345'], ['client_secret', {'$ne': ''}], ['grant_type', 'refresh_token'],
             ['refresh_token', {'$ne': ''}]],
        ]
        for body in bodies:
            self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'}, status=400)
        assert M.OAuth2AccessToken.query.find().count() == 1

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_refresh_token_of_disabled_user(self, mock_client, mock_valid_token):
        token = M.OAuth2AccessToken.query.get(client_id='client_12345')
        M.User.by_username('test-admin').disabled = True
        ThreadLocalODMSession.flush_all()
        body = dict(client_id='client_12345', client_secret='98765', grant_type='refresh_token',
                    refresh_token=token.refresh_token)
        r = self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'}, status=400)
        assert r.json['error'] == 'invalid_grant'

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_access_token_with_code_of_disabled_user(self, mock_client, mock_valid_authorization_code):
        ac = M.OAuth2AuthorizationCode.query.get(client_id='client_12345')
        M.User.by_username('test-admin').pending = True
        ThreadLocalODMSession.flush_all()
        body = dict(client_id='client_12345', client_secret='98765', grant_type='authorization_code',
                    code=ac.authorization_code, redirect_uri='https://localhost/')
        r = self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'}, status=400)
        assert r.json['error'] == 'invalid_grant'

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_invalid_refresh_token(self, mock_client, mock_valid_token):
        body = dict(client_id='client_12345', client_secret='98765', grant_type='refresh_token',
                    refresh_token='invalid_token')
        with pytest.raises(webtest.app.AppError) as ex:
            r = self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'})

        assert 'invalid_grant' in str(ex.value)

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_access_token_with_expired_code(self, mock_client, mock_expired_authorization_code):
        c = M.OAuth2ClientApp.query.get(client_id='client_12345')
        ac = M.OAuth2AuthorizationCode.query.get(client_id='client_12345')

        body = dict(client_id=c.client_id, client_secret=c.client_secret, grant_type='authorization_code',
                    code=ac.authorization_code, redirect_uri=c.redirect_uris[0])
        with pytest.raises(webtest.app.AppError) as ex:
            r = self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'})

        assert 'invalid_grant' in str(ex.value)

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_access_token_with_invalid_redirect_uri(self, mock_client, mock_valid_authorization_code):
        c = M.OAuth2ClientApp.query.get(client_id='client_12345')
        ac = M.OAuth2AuthorizationCode.query.get(client_id='client_12345')

        body = dict(client_id=c.client_id, client_secret=c.client_secret, grant_type='authorization_code',
                    code=ac.authorization_code, redirect_uri='https://invalid.com')
        with pytest.raises(webtest.app.AppError) as ex:
            r = self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'})

        assert 'Mismatching redirect URI' in str(ex.value)

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_access_token_with_invalid_credentials(self, mock_client, mock_valid_authorization_code):
        c = M.OAuth2ClientApp.query.get(client_id='client_12345')
        ac = M.OAuth2AuthorizationCode.query.get(client_id='client_12345')

        # First test passing an invalid client id
        body = dict(client_id='invalid_client_id', client_secret=c.client_secret, grant_type='authorization_code',
                    code=ac.authorization_code, redirect_uri=c.redirect_uris[0])

        with pytest.raises(webtest.app.AppError) as ex:
            r = self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'})

        assert 'invalid_client' in str(ex.value)

        # Now test passing an invalid client secret
        body = dict(client_id=c.client_id, client_secret='invalid_secret', grant_type='authorization_code',
                    code=ac.authorization_code, redirect_uri=c.redirect_uris[0])

        with pytest.raises(webtest.app.AppError) as ex:
            r = self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'})

        assert 'invalid_client' in str(ex.value)

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_authorization_code_no_duplicates(self, mock_client):
        c = M.OAuth2ClientApp.query.get(client_id='client_12345')

        params = dict(client_id=c.client_id, response_type='code', redirect_uri=c.redirect_uris[0])
        r = self.app.get('/auth/oauth2/authorize', params=params)
        r.forms[0].submit('yes')

        # Find all authorization codes and validate there's only one record
        ac = M.OAuth2AuthorizationCode.query.find(dict(client_id=c.client_id)).all()
        assert len(ac) == 1

        # Now try to authorize again and validate there's still only one record
        r = self.app.get('/auth/oauth2/authorize', params=params)
        r.forms[0].submit('yes')

        ac = M.OAuth2AuthorizationCode.query.find(dict(client_id=c.client_id)).all()
        assert len(ac) == 1

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_generate_bearer_token_ownership_check(self):
        user = M.User.by_username('test-admin')
        M.OAuth2ClientApp(
            client_id='client_12345',
            client_secret='98765',
            user_id=user._id,
            name='testoauth2',
            description='test client',
            response_type='code',
            redirect_uris=['https://localhost/']
        )
        ThreadLocalODMSession.flush_all()

        self.app.get('/').follow()

        # As test-user (not the owner), should be rejected
        r = self.app.get('/auth/oauth/')
        form = [f for f in r.forms.values() if f.action == 'generate_bearer_token'][0]
        r = form.submit(extra_environ={'username': 'test-user'})
        assert 'Invalid client ID' in self.webflash(r)
        assert M.OAuth2AccessToken.query.get(client_id='client_12345') is None

        # As test-admin (the owner), should succeed
        r = self.app.get('/auth/oauth/')
        form = [f for f in r.forms.values() if f.action == 'generate_bearer_token'][0]
        r = form.submit()
        assert '' == self.webflash(r)
        token = M.OAuth2AccessToken.query.get(client_id='client_12345')
        assert token is not None
        assert token.is_bearer is True
        assert token.user_id == user._id

    @pytest.fixture
    def scoped_client(self):
        M.OAuth2ClientApp(
            client_id='client_scoped',
            client_secret='98765',
            user_id=M.User.by_username('test-user')._id,
            name='scopedoauth2',
            response_type='code',
            redirect_uris=['https://localhost/'],
            scopes=['read', 'write'],
        )
        ThreadLocalODMSession.flush_all()

    def _authorize(self, client_id, **params):
        return self.app.get('/auth/oauth2/authorize', params=dict(
            client_id=client_id, response_type='code', redirect_uri='https://localhost/', **params))

    def _exchange_code(self, client_id):
        ac = M.OAuth2AuthorizationCode.query.get(client_id=client_id)
        body = dict(client_id=client_id, client_secret='98765', code=ac.authorization_code,
                    grant_type='authorization_code', redirect_uri='https://localhost/')
        return self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'})

    @mock.patch.dict(config, {'auth.oauth2.enabled': True, 'auth.oauth2.scopes_supported': 'read write'})
    def test_scopes_carried_through_code_token_and_refresh(self, scoped_client):
        r = self._authorize('client_scoped', scope='read')
        assert r.forms[0]['scopes'].value == 'read'
        r.forms[0].submit('yes')
        assert M.OAuth2AuthorizationCode.query.get(client_id='client_scoped').scopes == ['read']

        r = self._exchange_code('client_scoped')
        assert r.json['scope'] == 'read'
        token = M.OAuth2AccessToken.query.get(access_token=r.json['access_token'])
        assert token.scopes == ['read']

        body = dict(client_id='client_scoped', client_secret='98765', grant_type='refresh_token',
                    refresh_token=r.json['refresh_token'])
        r = self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'})
        assert r.json['scope'] == 'read'
        assert M.OAuth2AccessToken.query.get(access_token=r.json['access_token']).scopes == ['read']

    @mock.patch.dict(config, {'auth.oauth2.enabled': True, 'auth.oauth2.scopes_supported': 'read write'})
    def test_default_scopes_are_the_clients(self, scoped_client):
        r = self._authorize('client_scoped')
        assert r.forms[0]['scopes'].value == 'read write'
        r.forms[0].submit('yes')
        assert self._exchange_code('client_scoped').json['scope'] == 'read write'

    @mock.patch.dict(config, {'auth.oauth2.enabled': True, 'auth.oauth2.scopes_supported': 'read'})
    def test_grant_is_limited_to_supported_scopes(self, scoped_client):
        r = self._authorize('client_scoped', scope='read write')
        form = r.forms[0]
        assert form['scopes'].value == 'read'
        form['scopes'].force_value('read write')
        form.submit('yes')
        assert M.OAuth2AuthorizationCode.query.get(client_id='client_scoped').scopes == ['read']

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_no_supported_scopes_gives_unscoped_token(self, scoped_client):
        r = self._authorize('client_scoped', scope='read')
        form = r.forms[0]
        assert form['scopes'].value == ''
        form['scopes'].force_value('read')
        form.submit('yes')
        assert M.OAuth2AuthorizationCode.query.get(client_id='client_scoped').scopes == []
        assert self._exchange_code('client_scoped').json.get('scope', '') == ''

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_client_without_scopes_gets_unscoped_token(self, mock_client):
        r = self._authorize('client_12345', scope='admin')
        form = r.forms[0]
        assert form['scopes'].value == ''
        form['scopes'].force_value('admin')
        form.submit('yes')
        assert M.OAuth2AuthorizationCode.query.get(client_id='client_12345').scopes == []

        r = self._exchange_code('client_12345')
        assert r.json.get('scope', '') == ''
        assert M.OAuth2AccessToken.query.get(access_token=r.json['access_token']).scopes == []

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_token_with_basic_client_auth(self, mock_client, mock_valid_authorization_code):
        body = dict(code='XToC3m9whoA304HMMKOOUF678n6s6r', grant_type='authorization_code',
                    redirect_uri='https://localhost/')

        def basic(secret):
            return {'Authorization': 'Basic ' + b64encode(f'client_12345:{secret}'.encode()).decode()}

        r = self.app.post_json('/rest/oauth2/token', body, headers=basic('wrong'),
                               extra_environ={'username': '*anonymous'}, status=401)
        assert r.json['error'] == 'invalid_client'
        r = self.app.post_json('/rest/oauth2/token', body, headers=basic('98765'),
                               extra_environ={'username': '*anonymous'})
        assert M.OAuth2AccessToken.query.get(access_token=r.json['access_token']).client_id == 'client_12345'

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_authorize_errors(self, mock_client):
        self.app.get('/auth/oauth2/authorize', params=dict(
            client_id='nonexistent', response_type='code', redirect_uri='https://localhost/'), status=400)
        self.app.get('/auth/oauth2/authorize', params=dict(
            client_id='client_12345', response_type='code', redirect_uri='https://evil.example/'), status=400)

        # a valid client and redirect URI get the error at their redirect URI
        r = self.app.get('/auth/oauth2/authorize', params=dict(
            client_id='client_12345', response_type='token', redirect_uri='https://localhost/', state='xyz'),
            status=302)
        query = parse_qs(urlparse(r.location).query)
        assert r.location.startswith('https://localhost/?')
        assert query['error'] == ['unsupported_response_type']
        assert query['state'] == ['xyz']

    @mock.patch.dict(config, {'auth.oauth2.enabled': True})
    def test_do_authorize_rejects_tampered_redirect_uri(self, mock_client, mock_credentials):
        form = self._authorize('client_12345').forms[0]
        form['credentials'].force_value(json.dumps(dict(mock_credentials, redirect_uri='https://evil.example/')))
        form.submit('yes', status=400)
        form.submit('no', status=400)
        assert M.OAuth2AuthorizationCode.query.get(client_id='client_12345') is None


class TestOAuth2RedirectUriRules:
    def test_https_or_loopback(self):
        for uri in ['https://a.example/cb', 'http://localhost/cb', 'http://127.0.0.1:8080/cb', 'http://[::1]:1/cb',
                    'http://[::1]/cb']:
            assert oauth2_clients.https_or_loopback(uri), uri
        for uri in ['http://a.example/cb', 'http://evil@localhost/cb', 'myapp://cb', 'ftp://localhost/cb',
                    'http://127.0.0.1.evil.test/cb', 'x', 'http://[::1/cb']:
            assert not oauth2_clients.https_or_loopback(uri), uri

    def test_loopback_matches_any_port_but_is_otherwise_exact(self):
        registered = ['http://localhost/callback', 'http://[::1]/cb', 'https://a.example/cb']
        for uri in ['http://localhost:53682/callback', 'http://localhost/callback', 'http://[::1]:5000/cb']:
            assert oauth2_clients.redirect_uri_matches(uri, registered), uri
        for uri in ['http://127.0.0.1:53682/callback', 'http://localhost:1/other', 'http://localhost:1/callback?x=1',
                    'http://evil@localhost:1/callback', 'https://localhost/callback', 'https://a.example:8443/cb',
                    'http://a.example:3118/cb']:
            assert not oauth2_clients.redirect_uri_matches(uri, registered), uri


class OAuth2MachineClientFlow:
    VERIFIER = 'QkatVHgTq_cZj8tTKWPIe78fXpoeszhVq6kLIUxJj8g9tMmfi0XV4dfZHQBXwOiWsLihJotfrOGKR4nZSXA4mA'
    CHALLENGE = 'BxGpJVKt_l6Srlq3uXPfpxge3TxtxetcWhGXq2958yU'

    @pytest.fixture(autouse=True)
    def oauth2_config(self):
        with mock.patch.dict(config, {'auth.oauth2.enabled': True, 'auth.oauth2.scopes_supported': 'read write'}):
            yield

    def _client(self, client_id='machine1', registration='dcr', redirect_uris=('https://localhost/',), **kw):
        M.OAuth2ClientApp(client_id=client_id, client_secret='98765', name='machine', response_type='code',
                          redirect_uris=list(redirect_uris), registration=registration, **kw)
        ThreadLocalODMSession.flush_all()

    def _authorize(self, client_id='machine1', redirect_uri='https://localhost/', pkce=True, **params):
        if pkce:
            params.update(code_challenge=self.CHALLENGE, code_challenge_method='S256')
        return self.app.get('/auth/oauth2/authorize', params=dict(
            client_id=client_id, response_type='code', redirect_uri=redirect_uri, **params), status='*')

    def _code(self, client_id='machine1', **params) -> str:
        r = self._authorize(client_id, **params)
        form = [f for f in r.forms.values() if f.action == 'do_authorize'][0]
        r = form.submit('yes', status=302)
        return parse_qs(urlparse(r.location).query)['code'][0]

    def _token(self, status=200, **body):
        return self.app.post_json('/rest/oauth2/token', body, extra_environ={'username': '*anonymous'}, status=status)

    def _exchange(self, code, status=200, **body):
        return self._token(status=status, code=code, grant_type='authorization_code',
                           redirect_uri='https://localhost/', **body)


class TestOAuth2MachineRegisteredClients(OAuth2MachineClientFlow, TestController):

    def test_public_client_uses_pkce_instead_of_a_secret(self):
        self._client(user_id=None)
        r = self._exchange(self._code(), client_id='machine1', code_verifier=self.VERIFIER)
        r = self._token(client_id='machine1', grant_type='refresh_token', refresh_token=r.json['refresh_token'])
        assert M.OAuth2AccessToken.query.get(access_token=r.json['access_token'])

    def test_pkce_is_required(self):
        self._client(user_id=None)
        r = self._authorize(pkce=False)
        assert r.status_int == 302
        assert parse_qs(urlparse(r.location).query)['error'] == ['invalid_request']
        code = self._code()
        self._exchange(code, client_id='machine1', status=400)

    def test_a_secret_that_is_sent_is_checked(self):
        self._client(user_id=None)
        self._exchange(self._code(), client_id='machine1', client_secret='wrong', code_verifier=self.VERIFIER,
                       status=401)

    def test_owned_and_unmarked_clients_are_not_public(self):
        # an owner-less client without `registration` (say, created with no one logged in) stays confidential
        self._client('unmarked', registration=None, user_id=None)
        self._client('owned', registration=None, user_id=M.User.by_username('test-user')._id)
        for client_id in ('unmarked', 'owned'):
            r = self._authorize(client_id, pkce=False)
            assert r.status_int == 200
            code = self._code(client_id, pkce=False)
            self._exchange(code, client_id=client_id, status=401)

    def test_scopes_are_limited_to_the_clients_and_the_supported(self):
        self._client(user_id=None, scopes=['read', 'other'])
        for scope in ('write', 'other', 'read write'):
            r = self._authorize(scope=scope)
            assert parse_qs(urlparse(r.location).query)['error'] == ['invalid_scope'], scope
        assert self._authorize(scope='read').status_int == 200

    def test_loopback_redirect_on_any_port(self):
        self._client(user_id=None, redirect_uris=['http://localhost/callback'])
        assert self._authorize(redirect_uri='http://localhost:53682/callback').status_int == 200
        for uri in ['http://localhost:53682/other', 'http://evil@localhost:53682/callback', 'http://a.example/callback']:
            assert self._authorize(redirect_uri=uri).status_int == 400, uri

    def test_owned_client_loopback_is_exact(self):
        self._client('owned', registration=None, user_id=M.User.by_username('test-user')._id,
                     redirect_uris=['http://localhost/cb'])
        assert self._authorize('owned', redirect_uri='http://localhost:5555/cb', pkce=False).status_int == 400

    def test_each_connection_keeps_its_token(self):
        self._client(user_id=None)
        first = self._exchange(self._code(), client_id='machine1', code_verifier=self.VERIFIER).json
        second = self._exchange(self._code(), client_id='machine1', code_verifier=self.VERIFIER).json
        assert M.OAuth2AccessToken.query.get(access_token=first['access_token'])

        refreshed = self._token(client_id='machine1', grant_type='refresh_token', refresh_token=first['refresh_token'])
        assert M.OAuth2AccessToken.query.get(access_token=first['access_token']) is None
        assert M.OAuth2AccessToken.query.get(access_token=second['access_token'])
        assert M.OAuth2AccessToken.query.get(access_token=refreshed.json['access_token'])

    def test_owned_client_grant_replaces_the_users_previous_token(self):
        self._client('owned', registration=None, user_id=M.User.by_username('test-user')._id)
        first = self._exchange(self._code('owned', pkce=False), client_id='owned', client_secret='98765').json
        self._exchange(self._code('owned', pkce=False), client_id='owned', client_secret='98765')
        assert M.OAuth2AccessToken.query.get(access_token=first['access_token']) is None


class TestOAuth2PublicClients(OAuth2MachineClientFlow, TestController):

    @pytest.fixture(autouse=True)
    def oauth2_config(self):
        with mock.patch.dict(config, {'auth.oauth2.enabled': True, 'auth.oauth2.scopes_supported': 'read write',
                                      'auth.oauth2.scopes_private': 'dash'}):
            yield

    def test_public_pkce_client_gets_its_private_scope(self):
        self._client('dash1', registration=None, public=True, user_id=None, scopes=['dash'])
        r = self._authorize('dash1', pkce=False)
        assert parse_qs(urlparse(r.location).query)['error'] == ['invalid_request']
        r = self._exchange(self._code('dash1'), client_id='dash1', code_verifier=self.VERIFIER)
        assert r.json['scope'] == 'dash'
        r = self._token(client_id='dash1', grant_type='refresh_token', refresh_token=r.json['refresh_token'])
        assert M.OAuth2AccessToken.query.get(access_token=r.json['access_token']).scopes == ['dash']

    def test_private_scopes_are_not_for_other_clients(self):
        self._client(user_id=None, scopes=['read'])
        r = self._authorize(scope='dash')
        assert parse_qs(urlparse(r.location).query)['error'] == ['invalid_scope']
        # may ask for anything, but isn't granted it
        self._client('owned', registration=None, user_id=M.User.by_username('test-user')._id)
        self._code('owned', scope='dash')
        assert M.OAuth2AuthorizationCode.query.get(client_id='owned').scopes == []

    @mock.patch.dict(config, {'auth.oauth2.dcr.enabled': True})
    def test_private_scopes_are_not_advertised_or_registrable(self):
        r = self.app.get('/.well-known/oauth-authorization-server')
        assert r.json['scopes_supported'] == ['read', 'write']
        r = self.app.post_json('/rest/oauth2/register', {'redirect_uris': ['https://localhost/'], 'scope': 'dash'},
                               extra_environ={'username': '*anonymous', 'REMOTE_ADDR': '203.0.113.5'}, status=400)
        assert r.json['error'] == 'invalid_scope'

    def test_never_an_unscoped_token(self):
        self._client('dash1', registration=None, public=True, user_id=None, scopes=['dash'])
        with mock.patch.dict(config, {'auth.oauth2.scopes_private': ''}):
            r = self._authorize('dash1')
            form = [f for f in r.forms.values() if f.action == 'do_authorize'][0]
            assert form['scopes'].value == ''
            form.submit('yes', status=400)
        assert M.OAuth2AuthorizationCode.query.get(client_id='dash1') is None


class TestOAuth2DynamicRegistration(OAuth2MachineClientFlow, TestController):
    URL = '/rest/oauth2/register'
    ANON = {'username': '*anonymous', 'REMOTE_ADDR': '203.0.113.5'}

    @pytest.fixture(autouse=True)
    def dcr_config(self, oauth2_config):
        with mock.patch.dict(config, {'auth.oauth2.dcr.enabled': True, 'auth.oauth2.default_scopes': 'read'}):
            yield

    def _register(self, status=201, extra_environ=None, **meta):
        body = dict(dict(client_name='Some Client', redirect_uris=['https://localhost/']), **meta)
        return self.app.post_json(self.URL, body, extra_environ=extra_environ or self.ANON, status=status)

    def test_registers_a_public_client(self):
        r = self._register()
        assert r.json['client_id'] and r.json['client_secret']
        assert r.json['scope'] == 'read'
        assert r.json['client_secret_expires_at'] == 0
        client = M.OAuth2ClientApp.query.get(client_id=r.json['client_id'])
        assert client.user_id is None
        assert client.registration == 'dcr'
        assert client.is_public
        assert client.scopes == ['read']
        assert client.name == 'Some Client'
        assert client.description == ''
        assert client.redirect_uris == ['https://localhost/']

    def test_full_flow_without_a_secret(self):
        client_id = self._register().json['client_id']
        r = self._exchange(self._code(client_id), client_id=client_id, code_verifier=self.VERIFIER)
        assert r.json['scope'] == 'read'

    def test_scopes(self):
        r = self._register(scope='read write')
        assert M.OAuth2ClientApp.query.get(client_id=r.json['client_id']).scopes == ['read', 'write']
        assert self._register(scope='admin', status=400).json['error'] == 'invalid_scope'
        with mock.patch.dict(config, {'auth.oauth2.default_scopes': ''}):
            assert self._register().json['scope'] == 'read write'

    def test_redirect_uris(self):
        assert self._register(redirect_uris=['http://127.0.0.1:8976/callback']).status_int == 201
        for uris in [[], ['http://evil.test/cb'], 'https://localhost/', [42], ['https://localhost/'] * 11]:
            assert self._register(redirect_uris=uris, status=400).json['error'] == 'invalid_redirect_uri', uris

    def test_rejects_bad_metadata(self):
        assert self._register(grant_types=['implicit'], status=400).json['error'] == 'invalid_client_metadata'
        assert self._register(response_types=['token'], status=400).json['error'] == 'invalid_client_metadata'
        r = self.app.post(self.URL, 'nope', content_type='application/json', extra_environ=self.ANON, status=400)
        assert r.json['error'] == 'invalid_client_metadata'
        r = self.app.post_json(self.URL, ['a'], extra_environ=self.ANON, status=400)
        assert r.json['error'] == 'invalid_client_metadata'

    def test_refused_when_disabled(self):
        before = M.OAuth2ClientApp.query.find().count()
        with mock.patch.object(rest_controller.Oauth2Validator, 'dcr_enabled', return_value=False):
            assert self._register(status=403).json['error'] == 'access_denied'
        assert M.OAuth2ClientApp.query.find().count() == before

    def test_post_only(self):
        r = self.app.get(self.URL, extra_environ=self.ANON, status=405)
        assert r.json['error'] == 'invalid_request'
        assert r.headers['Allow'] == 'POST'

    def test_rate_limited_per_ip(self):
        other = dict(self.ANON, REMOTE_ADDR='198.51.100.7')
        with mock.patch.dict(config, {'auth.oauth2.dcr.limit_per_ip': '2'}):
            self._register()
            self._register()
            assert self._register(status=429).json['error'] == 'temporarily_unavailable'
            self._register(extra_environ=other)

    def test_registering_ip_is_not_stored_in_the_clear(self):
        r = self._register()
        marker = M.OAuth2ClientApp.query.get(client_id=r.json['client_id']).registration_ip
        assert marker and '203.0.113.5' not in marker
        assert marker == rest_controller.Oauth2Validator().dcr_ip_marker('203.0.113.5')
        with mock.patch.object(rest_controller.Oauth2Validator, 'dcr_ip_marker', return_value='custom'):
            r = self._register()
        assert M.OAuth2ClientApp.query.get(client_id=r.json['client_id']).registration_ip == 'custom'


CIMD_CODE_ID = 'https://client.example/oauth/code-client.json'
CIMD_CODE_DOC = {
    'client_id': CIMD_CODE_ID, 'client_name': 'Code Client',
    'redirect_uris': ['http://localhost/callback', 'http://127.0.0.1/callback'],
    'grant_types': ['authorization_code', 'refresh_token'], 'response_types': ['code'],
    'token_endpoint_auth_method': 'none',
}
CIMD_CODE_REDIRECT = 'http://localhost:54321/callback'
CIMD_WEB_ID = 'https://client.example/oauth/web-client.json'
CIMD_WEB_REDIRECT = 'https://client.example/callback'
CIMD_WEB_DOC = {
    'client_id': CIMD_WEB_ID, 'client_name': 'Web Client', 'redirect_uris': [CIMD_WEB_REDIRECT],
    'grant_types': ['authorization_code', 'refresh_token', 'urn:ietf:params:oauth:grant-type:jwt-bearer'],
    'response_types': ['code'],
    'token_endpoint_auth_method': 'private_key_jwt', 'token_endpoint_auth_methods_supported': ['none', 'private_key_jwt'],
}


def cimd_served(*docs, headers=None):
    by_url = {d['client_id']: d for d in docs}
    return mock.patch.object(oauth2_clients, 'fetch',
                             side_effect=lambda url: (200, headers or {}, json.dumps(by_url[url]).encode()))


class TestOAuth2ClientIdMetadataDocuments(OAuth2MachineClientFlow, TestController):

    @pytest.fixture(autouse=True)
    def cimd_config(self, oauth2_config):
        with mock.patch.dict(config, {'auth.oauth2.cimd.enabled': True, 'auth.oauth2.default_scopes': 'read'}):
            yield

    def _connect(self, client_id=CIMD_CODE_ID, redirect_uri=CIMD_CODE_REDIRECT, **params):
        code = self._code(client_id, redirect_uri=redirect_uri, **params)
        return self._token(client_id=client_id, code=code, grant_type='authorization_code', redirect_uri=redirect_uri,
                           code_verifier=self.VERIFIER).json

    def test_full_flow_on_any_loopback_port(self):
        with cimd_served(CIMD_CODE_DOC):
            r = self._authorize(CIMD_CODE_ID, redirect_uri=CIMD_CODE_REDIRECT)
            assert r.status_int == 200
            tokens = self._connect()
        assert tokens['scope'] == 'read'
        client = M.OAuth2ClientApp.query.get(client_id=CIMD_CODE_ID)
        assert client.user_id is None
        assert client.registration == 'cimd'
        assert client.name == 'Code Client'
        assert client.scopes == ['read', 'write']
        refreshed = self._token(client_id=CIMD_CODE_ID, grant_type='refresh_token',
                                refresh_token=tokens['refresh_token']).json
        assert refreshed['scope'] == 'read'

    def test_scopes_up_to_the_supported(self):
        with cimd_served(CIMD_CODE_DOC):
            assert self._connect(scope='read write')['scope'] == 'read write'
            r = self._authorize(CIMD_CODE_ID, redirect_uri=CIMD_CODE_REDIRECT, scope='admin')
        assert parse_qs(urlparse(r.location).query)['error'] == ['invalid_scope']

    def test_unsupported_grants_ignored_and_none_among_other_methods(self):
        with cimd_served(CIMD_WEB_DOC):
            assert self._connect(CIMD_WEB_ID, CIMD_WEB_REDIRECT)['scope'] == 'read'

    def test_refused_when_disabled(self):
        with cimd_served(CIMD_CODE_DOC) as fetch, \
                mock.patch.object(rest_controller.Oauth2Validator, 'cimd_enabled', return_value=False):
            assert self._authorize(CIMD_CODE_ID, redirect_uri=CIMD_CODE_REDIRECT).status_int == 400
        assert not fetch.called
        assert M.OAuth2ClientApp.query.get(client_id=CIMD_CODE_ID) is None

    def test_one_client_per_document_and_cached(self):
        with cimd_served(CIMD_CODE_DOC) as fetch:
            first = self._connect()
            second = self._connect()
        assert fetch.call_count == 1
        assert M.OAuth2ClientApp.query.find({'client_id': CIMD_CODE_ID}).count() == 1
        for tokens in (first, second):
            assert M.OAuth2AccessToken.query.get(access_token=tokens['access_token'])

    def test_refetched_after_expiry(self):
        with cimd_served(CIMD_CODE_DOC):
            self._authorize(CIMD_CODE_ID, redirect_uri=CIMD_CODE_REDIRECT)
        M.OAuth2ClientMetadataFetch.query.get(_id=CIMD_CODE_ID).expires = datetime.utcnow() - timedelta(seconds=1)
        ThreadLocalODMSession.flush_all()
        with cimd_served(dict(CIMD_CODE_DOC, client_name='Code Client 2')) as fetch:
            self._authorize(CIMD_CODE_ID, redirect_uri=CIMD_CODE_REDIRECT)
        assert fetch.call_count == 1
        ThreadLocalODMSession.close_all()
        assert M.OAuth2ClientApp.query.get(client_id=CIMD_CODE_ID).name == 'Code Client 2'

    def test_unlisted_redirect_is_refused_without_redirecting(self):
        with cimd_served(CIMD_CODE_DOC):
            assert self._authorize(CIMD_CODE_ID, redirect_uri='https://evil.test/callback').status_int == 400

    @pytest.mark.parametrize('status, body', [
        (200, json.dumps(dict(CIMD_CODE_DOC, client_id='https://client.example/other')).encode()),
        (404, b'not found'),
        (302, b''),
        (200, b'{' + b' ' * oauth2_clients.CIMD_MAX_BYTES + b'}'),
        (200, b'<html>'),
        (200, b'[]'),
        (200, json.dumps({k: v for k, v in CIMD_CODE_DOC.items() if k != 'redirect_uris'}).encode()),
        (200, json.dumps({k: v for k, v in CIMD_CODE_DOC.items() if k != 'client_name'}).encode()),
        (200, json.dumps(dict(CIMD_CODE_DOC, client_secret='s')).encode()),
        (200, json.dumps(dict(CIMD_CODE_DOC, token_endpoint_auth_method='client_secret_basic')).encode()),
        (200, json.dumps({k: v for k, v in CIMD_CODE_DOC.items() if k != 'token_endpoint_auth_method'}).encode()),
        (200, json.dumps(dict(CIMD_CODE_DOC, token_endpoint_auth_method='private_key_jwt',
                              token_endpoint_auth_methods_supported=['private_key_jwt'])).encode()),
        (200, json.dumps(dict(CIMD_CODE_DOC, redirect_uris=['http://evil.test/cb'])).encode()),
        (200, json.dumps(dict(CIMD_CODE_DOC, grant_types=['client_credentials'])).encode()),
        (200, json.dumps(dict(CIMD_CODE_DOC, response_types=['token'])).encode()),
    ])
    def test_rejected_document(self, status, body):
        with mock.patch.object(oauth2_clients, 'fetch', return_value=(status, {}, body)):
            r = self._authorize(CIMD_CODE_ID, redirect_uri=CIMD_CODE_REDIRECT)
        assert r.status_int == 400
        assert 'Client ID Metadata Document rejected' in r.text
        assert M.OAuth2ClientApp.query.get(client_id=CIMD_CODE_ID) is None
        assert M.OAuth2ClientMetadataFetch.query.get(_id=CIMD_CODE_ID) is None


class TestOAuth2ClientIdMetadataDocumentFetch:

    @pytest.mark.parametrize('url', [
        'https://client.example', 'https://client.example/', 'http://client.example/x', 'https://u:p@client.example/x',
        'https://client.example/a/../b', 'https://client.example/./b', 'https://client.example/x#f',
    ])
    def test_bad_client_id_urls(self, url):
        with pytest.raises(oauth2_clients.CIMDError):
            oauth2_clients.check_client_id_url(url)

    def test_good_client_id_url(self):
        oauth2_clients.check_client_id_url(CIMD_CODE_ID)

    @pytest.mark.parametrize('address', ['127.0.0.1', '10.1.2.3', '192.168.0.1', '169.254.169.254',
                                         '100.64.0.1', '::1', 'fd00::1', '0.0.0.0'])
    def test_private_addresses_are_never_fetched(self, address):
        info = [(None, None, None, '', (address, 443))]
        with mock.patch('socket.getaddrinfo', return_value=info), \
                mock.patch('urllib3.HTTPSConnectionPool') as pool, \
                pytest.raises(oauth2_clients.CIMDError):
            oauth2_clients.fetch('https://internal.test/client.json')
        assert not pool.called

    def test_one_private_address_among_public_ones_is_refused(self):
        info = [(None, None, None, '', ('160.79.104.10', 443)), (None, None, None, '', ('10.0.0.1', 443))]
        with mock.patch('socket.getaddrinfo', return_value=info), pytest.raises(oauth2_clients.CIMDError):
            oauth2_clients.resolve_public('rebind.test', 443)

    def test_connects_to_the_checked_address_without_redirects(self):
        info = [(None, None, None, '', ('160.79.104.10', 443))]
        with mock.patch('socket.getaddrinfo', return_value=info), \
                mock.patch('urllib3.HTTPSConnectionPool') as pool, \
                mock.patch.dict(config, {'auth.oauth2.cimd.user_agent': 'Test-OAuth/2.0'}):
            pool.return_value.urlopen.return_value.read.return_value = b'{}'
            pool.return_value.urlopen.return_value.status = 200
            pool.return_value.urlopen.return_value.headers = {}
            oauth2_clients.fetch(CIMD_CODE_ID)
        args, kwargs = pool.call_args
        assert args[0] == '160.79.104.10'
        assert kwargs['server_hostname'] == kwargs['assert_hostname'] == 'client.example'
        urlopen = pool.return_value.urlopen.call_args.kwargs
        assert urlopen['redirect'] is False
        assert urlopen['headers']['User-Agent'] == 'Test-OAuth/2.0'

    @pytest.mark.parametrize('cache_control, expected', [
        ('', oauth2_clients.CIMD_DEFAULT_TTL), ('max-age=10', oauth2_clients.CIMD_MIN_TTL),
        ('public, max-age=7200', 7200), ('max-age=9999999', oauth2_clients.CIMD_MAX_TTL),
        ('no-store', oauth2_clients.CIMD_MIN_TTL),
    ])
    def test_ttl(self, cache_control, expected):
        headers = urllib3.HTTPHeaderDict({'Cache-Control': cache_control} if cache_control else {})
        assert oauth2_clients.ttl(headers) == expected


class TestOAuth2ConsentPage(OAuth2MachineClientFlow, TestController):

    def test_scopes_listed_with_labels(self):
        self._client(user_id=None, scopes=['read', 'write'])
        with mock.patch.object(rest_controller.Oauth2Validator, 'scope_label', lambda self, s: f'Label for {s}'):
            r = self._authorize(scope='read')
        assert r.status_int == 200
        assert f'wants to access your {config["site_name"]} account' in r.text
        assert 'Label for read' in r.text
        assert 'Label for write' not in r.text
        assert 'not be able to do anything else' in r.text
        assert 'perform any actions on' not in r.text
        assert [f for f in r.forms.values() if f.action == 'do_authorize'][0]['scopes'].value == 'read'

    def test_unscoped_client_keeps_the_full_access_warning(self):
        self._client(registration=None, user_id=M.User.by_username('test-admin')._id)
        r = self._authorize()
        assert 'perform any actions on' in r.text
        assert 'anything else' not in r.text

    def test_only_a_metadata_document_client_shows_its_host(self):
        with cimd_served(CIMD_CODE_DOC), mock.patch.dict(config, {'auth.oauth2.cimd.enabled': True}):
            r = self._authorize(CIMD_CODE_ID, redirect_uri=CIMD_CODE_REDIRECT)
        assert 'identified by <strong>client.example</strong>' in r.text
        self._client(user_id=None)
        assert 'identified by' not in self._authorize().text

    def test_loopback_note(self):
        self._client(user_id=None, redirect_uris=['https://localhost/', 'http://127.0.0.1/cb'])
        assert 'a program on your own computer' not in self._authorize().text
        r = self._authorize(redirect_uri='http://127.0.0.1:5555/cb')
        assert 'a program on your own computer' in r.text
        assert 'you will be sent to <strong>127.0.0.1:5555</strong>' in r.text


class CustomOauth2Validator(rest_controller.Oauth2Validator):
    made = 0

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        CustomOauth2Validator.made += 1

    def dcr_enabled(self):
        return True

    def scope_label(self, scope):
        return f'Custom label for {scope}'


class TestOAuth2ValidatorFactory(OAuth2MachineClientFlow, TestController):

    @pytest.fixture
    def custom(self, oauth2_config):
        CustomOauth2Validator.made = 0
        with mock.patch.dict(g.entry_points, {'oauth2_validator': {'custom': CustomOauth2Validator}}), \
                mock.patch.dict(config, {'auth.oauth2.validator': 'custom'}):
            yield

    def test_default(self):
        assert type(rest_controller.oauth2_validator()) is rest_controller.Oauth2Validator

    def test_every_endpoint_uses_the_configured_validator(self, custom):
        def made_by(call):
            before = CustomOauth2Validator.made
            result = call()
            assert CustomOauth2Validator.made > before
            return result

        anon = {'username': '*anonymous'}
        doc = made_by(lambda: self.app.get('/.well-known/oauth-authorization-server', extra_environ=anon).json)
        assert doc['registration_endpoint'].endswith('/rest/oauth2/register')
        client_id = made_by(lambda: self.app.post_json('/rest/oauth2/register', {
            'client_name': 'Custom', 'redirect_uris': ['https://localhost/']}, extra_environ=anon).json)['client_id']
        assert 'Custom label for read' in made_by(lambda: self._authorize(client_id, scope='read')).text
        code = self._code(client_id, scope='read')
        token = made_by(lambda: self._exchange(code, client_id=client_id, code_verifier=self.VERIFIER).json)
        made_by(lambda: self.app.get('/rest/p/test/', headers={'Authorization': f'Bearer {token["access_token"]}'},
                                     extra_environ=anon, status=401))

    def test_unknown_validator_fails_loudly(self):
        with mock.patch.dict(config, {'auth.oauth2.validator': 'nope'}), \
                pytest.raises(RuntimeError, match='auth.oauth2.validator = nope'):
            rest_controller.oauth2_validator()


class TestOAuthRequestToken(TestController):

    oauth_params = dict(
        client_key='api_key_api_key_12345',
        client_secret='test-client-secret',
    )

    def setup_method(self, method):
        super().setup_method(method)
        dummy_oauths()

    def _consumer_token(self, redirect_uris=()):
        consumer_token = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            secret_key='test-client-secret',
            user_id=M.User.by_username('test-user')._id,
            redirect_uris=list(redirect_uris),
        )
        ThreadLocalODMSession.flush_all()
        return consumer_token

    def test_request_token_valid(self):
        consumer_token = self._consumer_token()
        r = self.app.post(*oauth1_webtest('/rest/oauth/request_token', self.oauth_params, method='POST'))
        r.mustcontain('oauth_token=')
        r.mustcontain('oauth_token_secret=')
        request_token = M.OAuthRequestToken.query.get(consumer_token_id=consumer_token._id)
        assert request_token is not None
        assert request_token.callback == 'oob'

    def test_request_token_plaintext_not_allowed(self):
        consumer_token = self._consumer_token()
        oauth_params = dict(self.oauth_params, signature_method='PLAINTEXT', signature_type='query')
        self.app.post(*oauth1_webtest('/rest/oauth/request_token', oauth_params, method='POST'), status=400)
        assert M.OAuthRequestToken.query.get(consumer_token_id=consumer_token._id) is None

    def test_request_token_callback_registered(self):
        consumer_token = self._consumer_token(['https://example.com/cb'])
        oauth_params = dict(self.oauth_params, callback_uri='https://example.com/cb')
        r = self.app.post(*oauth1_webtest('/rest/oauth/request_token', oauth_params, method='POST'))
        r.mustcontain('oauth_token=')
        request_token = M.OAuthRequestToken.query.get(consumer_token_id=consumer_token._id)
        assert request_token.callback == 'https://example.com/cb'

    def test_request_token_callback_not_registered(self):
        self._consumer_token(['https://example.com/cb'])
        oauth_params = dict(self.oauth_params, callback_uri='https://evil.com/cb')
        self.app.post(*oauth1_webtest('/rest/oauth/request_token', oauth_params, method='POST'), status=401)
        assert M.OAuthRequestToken.query.get(callback='https://evil.com/cb') is None

    def test_request_token_callback_none_registered(self):
        # app registered before redirect URLs were required, any callback still allowed
        consumer_token = self._consumer_token()
        oauth_params = dict(self.oauth_params, callback_uri='https://example.com/cb')
        self.app.post(*oauth1_webtest('/rest/oauth/request_token', oauth_params, method='POST'))
        request_token = M.OAuthRequestToken.query.get(consumer_token_id=consumer_token._id)
        assert request_token.callback == 'https://example.com/cb'

    def test_request_token_no_consumer_token_matching(self):
        self.app.post(*oauth1_webtest('/rest/oauth/request_token', self.oauth_params, method='POST'), status=401)

    def test_request_token_no_consumer_token_given(self):
        oauth_params = self.oauth_params.copy()
        oauth_params['signature_type'] = 'query'  # so we can more easily remove a param next
        url, params, hdrs, extraenv = oauth1_webtest('/rest/oauth/request_token', oauth_params, method='POST')
        url = url.replace('oauth_consumer_key', 'gone')
        resp = self.app.post(url, params, hdrs, extraenv, status=400)
        resp.mustcontain('error_description=Missing+mandatory+OAuth+parameters')

    def test_request_token_invalid(self):
        user = M.User.by_username('test-user')
        M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=user._id,
            secret_key='test-client-secret--INVALID',
        )
        ThreadLocalODMSession.flush_all()
        self.app.post(*oauth1_webtest('/rest/oauth/request_token', self.oauth_params, method='POST'),
                      status=401)


class TestOAuthAccessToken(TestController):

    oauth_params = dict(
        client_key='api_key_api_key_12345',
        client_secret='test-client-secret',
        resource_owner_key='api_key_reqtok_12345',
        resource_owner_secret='test-token-secret',
        verifier='good_verifier_123456',
    )

    def setup_method(self, method):
        super().setup_method(method)
        dummy_oauths()

    def test_access_token_no_consumer(self):
        self.app.post(*oauth1_webtest('/rest/oauth/access_token', self.oauth_params, method='POST'), status=401)

    def test_access_token_no_request(self):
        user = M.User.by_username('test-admin')
        M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=user._id,
            description='ctok_desc',
        )
        ThreadLocalODMSession.flush_all()
        self.app.post(*oauth1_webtest('/rest/oauth/access_token', self.oauth_params, method='POST'), status=401)

    def test_access_token_bad_pin(self):
        user = M.User.by_username('test-admin')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=user._id,
            description='ctok_desc',
        )
        M.OAuthRequestToken(
            api_key='api_key_reqtok_12345',
            consumer_token_id=ctok._id,
            callback='http://my.domain.com/callback?myparam=foo',
            user_id=user._id,
            validation_pin='good_verifier_123456',
        )
        ThreadLocalODMSession.flush_all()
        oauth_params = self.oauth_params.copy()
        oauth_params['verifier'] = 'bad_verifier_1234567'
        self.app.post(*oauth1_webtest('/rest/oauth/access_token', oauth_params, method='POST'),
                     status=401)

    def test_access_token_bad_sig(self):
        user = M.User.by_username('test-admin')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            user_id=user._id,
            description='ctok_desc',
            secret_key='test-client-secret',
        )
        M.OAuthRequestToken(
            api_key='api_key_reqtok_12345',
            consumer_token_id=ctok._id,
            callback='http://my.domain.com/callback?myparam=foo',
            user_id=user._id,
            validation_pin='good_verifier_123456',
            secret_key='test-token-secret--INVALID',
        )
        ThreadLocalODMSession.flush_all()
        self.app.post(*oauth1_webtest('/rest/oauth/access_token', self.oauth_params, method='POST'), status=401)

    def test_access_token_ok(self, signature_type='auth_header'):
        user = M.User.by_username('test-admin')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            secret_key='test-client-secret',
            user_id=user._id,
            description='ctok_desc',
        )
        req_tok = M.OAuthRequestToken(
            api_key='api_key_reqtok_12345',
            secret_key='test-token-secret',
            consumer_token_id=ctok._id,
            callback='http://my.domain.com/callback?myparam=foo',
            user_id=user._id,
            validation_pin='good_verifier_123456',
        )
        ThreadLocalODMSession.flush_all()

        oauth_params = dict(self.oauth_params, signature_type=signature_type)
        r = self.app.post(*oauth1_webtest('/rest/oauth/access_token', self.oauth_params, method='POST'))
        atok = parse_qs(r.text)
        assert len(atok['oauth_token']) == 1
        assert len(atok['oauth_token_secret']) == 1

    def test_access_token_ok_by_query(self):
        self.test_access_token_ok(signature_type='query')

    def test_access_token_expired_request_token(self):
        user = M.User.by_username('test-admin')
        ctok = M.OAuthConsumerToken(
            api_key='api_key_api_key_12345',
            secret_key='test-client-secret',
            user_id=user._id,
            description='ctok_desc',
        )
        M.OAuthRequestToken(
            _id=ObjectId.from_datetime(datetime.utcnow() - timedelta(minutes=11)),
            api_key='api_key_reqtok_12345',
            secret_key='test-token-secret',
            consumer_token_id=ctok._id,
            callback='http://my.domain.com/callback?myparam=foo',
            user_id=user._id,
            validation_pin='good_verifier_123456',
        )
        ThreadLocalODMSession.flush_all()
        self.app.post(*oauth1_webtest('/rest/oauth/access_token', self.oauth_params, method='POST'), status=401)


class TestDisableAccount(TestController):
    def test_not_authenticated(self):
        r = self.app.get(
            '/auth/disable/',
            extra_environ={'username': '*anonymous'})
        assert r.status_int == 302
        assert (r.location ==
                'http://localhost/auth/?return_to=%2Fauth%2Fdisable%2F')

    def test_lists_user_projects(self):
        r = self.app.get('/auth/disable/')
        user = M.User.by_username('test-admin')
        for p in user.my_projects_by_role_name('Admin'):
            if p.name == 'u/test-admin':
                continue
            assert p.name in r
            assert p.url() in r

    def test_has_asks_password(self):
        r = self.app.get('/auth/disable/')
        form = r.html.find('form', {'action': 'do_disable'})
        assert form is not None

    def test_bad_password(self):
        self.app.get('/').follow()  # establish session
        r = self.app.post('/auth/disable/do_disable', {'password': 'bad',
                                                       '_csrf_token': self.app.cookies['_csrf_token'], })
        assert 'Invalid password' in r
        user = M.User.by_username('test-admin')
        assert user.disabled is False

    def test_disable(self):
        self.app.get('/').follow()  # establish session
        r = self.app.post('/auth/disable/do_disable', {'password': 'foo',
                                                       '_csrf_token': self.app.cookies['_csrf_token'], })
        assert r.status_int == 302
        assert r.location == 'http://localhost/'
        flash = json.loads(self.webflash(r))
        assert flash['status'] == 'ok'
        assert flash['message'] == 'Your account was successfully disabled!'
        user = M.User.by_username('test-admin')
        assert user.disabled is True


class TestPasswordExpire(TestController):
    def assert_redirects(self, where='/'):
        resp = self.app.get(where, extra_environ={'username': 'test-user'}, status=302)
        assert resp.location == 'http://localhost/auth/pwd_expired?' + urlencode({'return_to': where})

    def assert_not_redirects(self, where='/neighborhood'):
        self.app.get(where, extra_environ={'username': 'test-user'}, status=200)

    def test_disabled(self):
        r = login(self.app)
        assert not r.session.get('pwd-expired')
        self.assert_not_redirects()

    def expired(self, r):
        return r.session.get('pwd-expired')

    def set_expire_for_user(self, username='test-user', days=100):
        user = M.User.by_username(username)
        user.last_password_updated = datetime.utcnow() - timedelta(days=days)
        session(user).flush(user)
        return user

    def test_days(self):
        self.set_expire_for_user()

        with h.push_config(config, **{'auth.pwdexpire.days': 180}):
            r = login(self.app)
            assert not self.expired(r)
            self.assert_not_redirects()

        with h.push_config(config, **{'auth.pwdexpire.days': 90}):
            r = login(self.app)
            assert self.expired(r)
            self.assert_redirects()

    def test_before(self):
        self.set_expire_for_user()

        before = datetime.utcnow() - timedelta(days=180)
        before = calendar.timegm(before.timetuple())
        with h.push_config(config, **{'auth.pwdexpire.before': before}):
            r = login(self.app)
            assert not self.expired(r)
            self.assert_not_redirects()

        before = datetime.utcnow() - timedelta(days=90)
        before = calendar.timegm(before.timetuple())
        with h.push_config(config, **{'auth.pwdexpire.before': before}):
            r = login(self.app)
            assert self.expired(r)
            self.assert_redirects()

    def test_logout(self):
        self.set_expire_for_user()
        with h.push_config(config, **{'auth.pwdexpire.days': 90}):
            r = login(self.app)
            assert self.expired(r)
            self.assert_redirects()
            r = logout(self.app, extra_environ={'username': 'test-user'})
            assert not self.expired(r)
            self.assert_not_redirects()

    def test_change_pwd(self):
        self.set_expire_for_user()
        with h.push_config(config, **{'auth.pwdexpire.days': 90}):
            r = login(self.app)
            assert self.expired(r)
            self.assert_redirects()

            user = M.User.by_username('test-user')
            old_update_time = user.last_password_updated
            old_password = user.password
            r = self.app.get('/auth/pwd_expired', extra_environ={'username': 'test-user'})
            f = r.forms[0]
            f['oldpw'] = 'foo'
            f['pw'] = 'qwerty'
            f['pw2'] = 'qwerty'
            r = f.submit(extra_environ={'username': 'test-user'}, status=302)
            assert r.location == 'http://localhost/'
            assert not self.expired(r)
            user = M.User.by_username('test-user')
            assert user.last_password_updated > old_update_time
            assert user.password != old_password

            # Can log in with new password and change isn't required anymore
            r = login(self.app, pwd='qwerty').follow()
            assert r.location == 'http://localhost/dashboard'
            assert 'Invalid login' not in r
            assert not self.expired(r)
            self.assert_not_redirects()

            # and can't log in with old password
            r = login(self.app, pwd='foo')
            assert 'Invalid login' in r

    def test_expired_pwd_change_invalidates_token(self):
        self.set_expire_for_user()
        with h.push_config(config, **{'auth.pwdexpire.days': 90}):
            r = login(self.app)
            assert self.expired(r)
            self.assert_redirects()
            user = M.User.by_username('test-user')
            user.set_tool_data('AuthPasswordReset',
                               hash="generated_hash_value",
                               hash_expiry="04-08-2020")
            hash = user.get_tool_data('AuthPasswordReset', 'hash')
            hash_expiry = user.get_tool_data('AuthPasswordReset', 'hash_expiry')
            assert hash == 'generated_hash_value'
            assert hash_expiry == '04-08-2020'
            session(user).flush(user)

            # Change expired password
            r = self.app.get('/auth/pwd_expired', extra_environ={'username': 'test-user'})
            f = r.forms[0]
            f['oldpw'] = 'foo'
            f['pw'] = 'qwerty'
            f['pw2'] = 'qwerty'
            r = f.submit(extra_environ={'username': 'test-user'}, status=302)
            assert r.location == 'http://localhost/'

            user = M.User.by_username('test-user')
            hash = user.get_tool_data('AuthPasswordReset', 'hash')
            hash_expiry = user.get_tool_data('AuthPasswordReset', 'hash_expiry')

            assert hash == ''
            assert hash_expiry == ''

    def check_validation(self, oldpw, pw, pw2):
        user = M.User.by_username('test-user')
        old_update_time = user.last_password_updated
        old_password = user.password
        r = self.app.get('/auth/pwd_expired', extra_environ={'username': 'test-user'})
        f = r.forms[0]
        f['oldpw'] = oldpw
        f['pw'] = pw
        f['pw2'] = pw2
        r = f.submit(extra_environ={'username': 'test-user'})
        assert self.expired(r)
        user = M.User.by_username('test-user')
        assert user.last_password_updated == old_update_time
        assert user.password == old_password
        return r

    def test_change_pwd_validation(self):
        self.set_expire_for_user()
        with h.push_config(config, **{'auth.pwdexpire.days': 90}):
            r = login(self.app)
            assert self.expired(r)
            self.assert_redirects()

            r = self.check_validation('', '', '')
            assert 'Please enter a value' in r
            r = self.check_validation('', 'qwe', 'qwerty')
            assert 'Enter a value 6 characters long or more' in r
            r = self.check_validation('bad', 'qwerty1', 'qwerty')
            assert 'Passwords must match' in r
            r = self.check_validation('bad', 'qwerty', 'qwerty')
            assert 'Incorrect password' in self.webflash(r)
            assert r.location == 'http://localhost/auth/pwd_expired?return_to=%2F'

            with h.push_config(config, **{'auth.min_password_len': 3}):
                r = self.check_validation('foo', 'foo', 'foo')
                assert 'Your old and new password should not be the same' in r

    def test_return_to(self):
        return_to = '/p/test/tickets/?milestone=1.0&page=2'
        self.set_expire_for_user()
        with h.push_config(config, **{'auth.pwdexpire.days': 90}):
            r = login(self.app, query_string='?' + urlencode({'return_to': return_to}))
            # don't go to the return_to yet
            assert r.location == 'http://localhost/auth/pwd_expired?' + urlencode({'return_to': return_to})

            # but if user tries to go directly there anyway, intercept and redirect back
            self.assert_redirects(where=return_to)

            r = self.app.get('/auth/pwd_expired', extra_environ={'username': 'test-user'})
            f = r.forms[0]
            f['oldpw'] = 'foo'
            f['pw'] = 'qwerty'
            f['pw2'] = 'qwerty'
            f['return_to'] = return_to
            r = f.submit(extra_environ={'username': 'test-user'}, status=302)
            assert r.location == 'http://localhost/p/test/tickets/?milestone=1.0&page=2'


class TestCSRFProtection(TestController):
    def test_blocks_invalid(self):
        # so test-admin isn't automatically logged in for all requests
        self.app.extra_environ = {'disable_auth_magic': 'True', 'REMOTE_ADDR': '127.0.0.1'}

        # regular login
        r = self.app.get('/auth/')

        r = self.app.post('/auth/do_login', params=dict(
            username='test-admin', password='foo',
            _csrf_token=self.app.cookies['_csrf_token']),
            antispam=True)

        # regular form submit
        r = self.app.get('/admin/overview')
        r = r.form.submit()
        assert r.location == 'http://localhost/admin/overview'

        # invalid form submit
        r = self.app.get('/admin/overview')
        r.form['_csrf_token'] = 'bogus'
        r = r.form.submit()
        assert r.location == 'http://localhost/auth/'

    def test_blocks_invalid_on_login(self):
        r = self.app.get('/auth/', extra_environ=dict(username='*anonymous'))
        r.form['_csrf_token'] = 'bogus'
        r.form.submit(status=403)

    def test_token_present_on_first_request(self):
        r = self.app.get('/auth/', extra_environ=dict(username='*anonymous'))
        assert r.form['_csrf_token'].value


class TestTwoFactor(TestController):

    sample_key = b'\x00K\xda\xbfv\xc2B\xaa\x1a\xbe\xa5\x96b\xb2\xa0Z:\xc9\xcf\x8a'
    sample_b32 = 'ABF5VP3WYJBKUGV6UWLGFMVALI5MTT4K'

    def _init_totp(self, username='test-admin'):
        user = M.User.query.get(username=username)
        totp_srv = TotpService().get()
        totp_srv.set_secret_key(user, self.sample_key)
        user.set_pref('multifactor', True)

    def test_settings_on(self):
        r = self.app.get('/auth/preferences/')
        assert r.html.find(attrs={'class': 'preferences multifactor'})

    def test_settings_off(self):
        with h.push_config(config, **{'auth.multifactor.totp': 'false'}):
            r = self.app.get('/auth/preferences/')
            assert not r.html.find(attrs={'class': 'preferences multifactor'})

            for url in ['/auth/preferences/totp_new',
                        '/auth/preferences/totp_view',
                        '/auth/preferences/totp_set',
                        '/auth/preferences/totp_send_link',
                        '/auth/preferences/multifactor_disable',
                        '/auth/preferences/multifactor_recovery',
                        '/auth/preferences/multifactor_recovery_regen',
                        '/auth/do_multifactor',
                        ]:
                self.app.post(url,
                              {'password': 'foo', '_csrf_token': self.app.cookies['_csrf_token']},
                              status=404)
            self.app.get('/auth/multifactor/', status=404,
                         extra_environ={'username': '*anonymous'},)

    def test_user_disabled(self):
        r = self.app.get('/auth/preferences/')
        info_html = str(r.html.find(attrs={'class': 'preferences multifactor'}))
        assert 'disabled' in info_html

    def test_user_enabled(self):
        self._init_totp()
        r = self.app.get('/auth/preferences/')
        info_html = str(r.html.find(attrs={'class': 'preferences multifactor'}))
        assert 'enabled' in info_html

    def test_reconfirm_auth(self):
        from datetime import datetime as real_datetime
        with patch('allura.lib.decorators.datetime') as datetime:
            datetime.min = real_datetime.min

            # reconfirm required at first
            datetime.utcnow.return_value = real_datetime(2016, 1, 1, 0, 0, 0)
            r = self.app.get('/auth/preferences/totp_new')
            assert 'Password Confirmation' in r

            # submit form, and its not required
            r.form['password'] = 'foo'
            r = r.form.submit()
            assert 'Password Confirmation' not in r

            # still not required
            datetime.utcnow.return_value = real_datetime(2016, 1, 1, 0, 1, 45)
            r = self.app.get('/auth/preferences/totp_new')
            assert 'Password Confirmation' not in r

            # required later
            datetime.utcnow.return_value = real_datetime(2016, 1, 1, 0, 2, 3)
            r = self.app.get('/auth/preferences/totp_new')
            assert 'Password Confirmation' in r

    def test_enable_totp(self):
        # create a separate session, for later use in the test
        other_session = TestController()
        other_session.setup_method(None)
        other_session.app.get('/auth/preferences/')

        with out_audits(user=True):
            r = self.app.get('/auth/preferences/totp_new')
            assert 'Password Confirmation' in r

        with audits('Visited multifactor new TOTP page', user=True, event_type='account.mfa.setup_viewed'):
            r.form['password'] = 'foo'
            r = r.form.submit()
            assert 'Scan this' in r
            assert 'Or enter setup key: ' in r

        first_key_shown = r.session['totp_new_key']

        with audits(r'Failed to set up multifactor TOTP \(wrong code\)', user=True):
            form = r.forms['totp_set']
            form['code'] = ''
            r = form.submit()
            assert 'Invalid' in r
            assert f'Or enter setup key: {b32encode(first_key_shown).decode()}' in r
            assert first_key_shown == r.session['totp_new_key']  # different keys on each pageload would be bad!

        new_totp = TotpService().Totp(r.session['totp_new_key'])
        code = new_totp.generate(time_time())
        form = r.forms['totp_set']
        form['code'] = code
        with audits('Set up multifactor TOTP', user=True, event_type='account.mfa.enabled'):
            r = form.submit()
            msg = 'Two factor authentication has now been set up.'
            assert msg == json.loads(self.webflash(r))['message'], self.webflash(r)

        tasks = M.MonQTask.query.find(dict(task_name='allura.tasks.mail_tasks.sendsimplemail')).all()
        assert len(tasks) == 1
        assert tasks[0].kwargs['subject'] == 'Two-Factor Authentication Enabled'
        assert 'new two-factor authentication' in tasks[0].kwargs['text']

        r = r.follow()
        assert 'Recovery Codes' in r

        # Confirm any pre-existing sessions have to re-authenticate
        r = other_session.app.get('/auth/preferences/')
        assert '/auth/?return_to' in r.headers['Location']
        other_session.teardown_method(None)

    def test_reset_totp(self):
        self._init_totp()

        # access page
        r = self.app.get('/auth/preferences/totp_new')
        assert 'Password Confirmation' in r

        # reconfirm password to get to it
        r.form['password'] = 'foo'
        r = r.form.submit()

        # confirm warning message, and key is not changed yet
        assert 'Scan this' in r
        assert 'Or enter setup key: ' in r
        assert 'this will invalidate your previous' in r
        current_key = TotpService.get().get_secret_key(M.User.query.get(username='test-admin'))
        assert self.sample_key == current_key

        # incorrect submission
        form = r.forms['totp_set']
        form['code'] = ''
        r = form.submit()
        assert 'Invalid' in r

        # still unchanged key
        current_key = TotpService.get().get_secret_key(M.User.query.get(username='test-admin'))
        assert self.sample_key == current_key

        # valid submission
        new_key = r.session['totp_new_key']
        new_totp = TotpService().Totp(new_key)
        code = new_totp.generate(time_time())
        form = r.forms['totp_set']
        form['code'] = code
        r = form.submit()
        msg = 'Two factor authentication has now been set up.'
        assert msg == json.loads(self.webflash(r))['message'], self.webflash(r)

        # new key in place
        current_key = TotpService.get().get_secret_key(M.User.query.get(username='test-admin'))
        assert new_key == current_key
        assert self.sample_key != current_key

    def test_disable(self):
        self._init_totp()

        self.app.get('/auth/preferences/multifactor_disable', status=405)  # GET not allowed

        # get form and submit
        r = self.app.get('/auth/preferences/')
        form = r.forms['multifactor_disable']
        r = form.submit()

        # confirm first, no change
        assert 'Password Confirmation' in r
        user = M.User.query.get(username='test-admin')
        assert user.get_pref('multifactor') is True

        # confirm submit, everything goes off
        r.form['password'] = 'foo'
        with audits('Disabled multifactor TOTP', user=True):
            r = r.form.submit()
            msg = 'Multifactor authentication has now been disabled.'
            assert msg == json.loads(self.webflash(r))['message'], self.webflash(r)
        user = M.User.query.get(username='test-admin')
        assert user.get_pref('multifactor') is False
        assert TotpService().get().get_secret_key(user) is None
        assert RecoveryCodeService().get().get_codes(user) == []

        # email confirmation
        tasks = M.MonQTask.query.find(dict(task_name='allura.tasks.mail_tasks.sendsimplemail')).all()
        assert len(tasks) == 1
        assert tasks[0].kwargs['subject'] == 'Two-Factor Authentication Disabled'
        assert 'disabled two-factor authentication' in tasks[0].kwargs['text']

    @mock.patch.dict(config, {'auth.email_auth_code.enabled': True})
    @patch('allura.tasks.mail_tasks.send_system_mail_to_user')
    @patch('allura.lib.plugin.AuthenticationProvider.trusted_login_source', return_value='exact ip')
    def test_login_totp(self, trusted_login_source, send_system_mail_to_user):
        self._init_totp()

        # so test-admin isn't automatically logged in for all requests
        self.app.extra_environ = {'disable_auth_magic': 'True'}

        # regular login
        r = self.app.get('/auth/?return_to=/p/foo')
        encoded = self.app.antispam_field_names(r.form)
        r.form[encoded['username']] = 'test-admin'
        r.form[encoded['password']] = 'foo'
        with audits('Multifactor login - password ok, code not entered yet', user=True):
            r = r.form.submit()

        # check results
        assert r.location.endswith('/auth/multifactor?return_to=%2Fp%2Ffoo'), r
        r = r.follow()
        assert not r.session.get('username')
        assert r.session.get('multifactor-username') == 'test-admin'
        assert send_system_mail_to_user.call_count == 0

        # try an invalid code
        r.form['code'] = 'invalid-code'
        with audits('Multifactor login - invalid code', user=True):
            r = r.form.submit()
        assert 'Invalid code' in r
        assert not r.session.get('username')

        # use a valid code
        totp = TotpService().Totp(self.sample_key)
        code = totp.generate(time_time())
        r.form['code'] = code
        with audits('Successful login', user=True):
            r = r.form.submit()

        # confirm login and final page — trusted source, so no email link stage
        assert r.session['username'] == 'test-admin'
        assert r.location.endswith('/p/foo'), r
        assert send_system_mail_to_user.call_count == 0

        # if you end up on multifactor page again somehow, redir
        r = self.app.get('/auth/multifactor?return_to=/p/foo', status=302)
        assert r.location == 'http://localhost/p/foo'

    @mock.patch.dict(config, {'auth.email_auth_code.enabled': True})
    @patch('allura.tasks.mail_tasks.send_system_mail_to_user')
    @patch('allura.lib.plugin.AuthenticationProvider.trusted_login_source', return_value=False)
    def test_login_totp_untrusted_source(self, trusted_login_source, send_system_mail_to_user):
        """MFA users from untrusted locations go through a 3-stage flow: password → TOTP → email link."""
        self._init_totp()

        # so test-admin isn't automatically logged in for all requests
        self.app.extra_environ = {'disable_auth_magic': 'True'}

        # regular login
        r = self.app.get('/auth/?return_to=/p/foo')
        f = r.forms[0]
        encoded = self.app.antispam_field_names(f)
        f[encoded['username']] = 'test-admin'
        f[encoded['password']] = 'foo'
        with audits('Multifactor login - password ok, code not entered yet', user=True):
            r = r.form.submit()

        # check results
        assert r.location.endswith('/auth/multifactor?return_to=%2Fp%2Ffoo'), r
        r = r.follow()
        assert not r.session.get('username')
        assert r.session.get('multifactor-username') == 'test-admin'
        assert send_system_mail_to_user.call_count == 0

        # use a valid code
        totp = TotpService().Totp(self.sample_key)
        code = totp.generate(time_time())
        r.form['code'] = code
        with audits('Attempted login from untrusted location, sending email verification link', user=True):
            r = r.form.submit()
        r = r.follow()

        # have to verify by email now
        assert r.request.path == '/auth/login_email_sent', self.webflash(r)
        assert send_system_mail_to_user.call_count == 1
        assert not r.session.get('username')
        email_text = send_system_mail_to_user.call_args[0][2]
        link = [line for line in email_text.splitlines() if '/auth/login_email_verify' in line][0]

        # confirm login and final page
        r = self.app.get(link, status=302)
        assert r.location == 'http://localhost/p/foo'
        assert r.session.get('username') == 'test-admin'

    @mock.patch.dict(config, {'auth.email_auth_code.enabled': True})
    def test_login_email_verify_requires_email_code_stage(self):
        # make sure an email link can't bypass MFA
        # not sure how it could happen to have a valid email link before MFA, but make sure anyway.

        self._init_totp()

        self.app.extra_environ = {'disable_auth_magic': 'True'}
        user = M.User.by_username('test-admin')
        token = EmailCodeAuthenticationService().generate_token(user)

        r = self.app.get('/auth/?return_to=/p/foo')
        f = r.forms[0]
        encoded = self.app.antispam_field_names(f)
        f[encoded['username']] = 'test-admin'
        f[encoded['password']] = 'foo'
        r = f.submit()

        assert r.location.endswith('/auth/multifactor?return_to=%2Fp%2Ffoo'), r
        r = r.follow()
        assert r.session.get('multifactor-username') == 'test-admin'
        assert r.session.get('mode') is None

        r = self.app.get(f'/auth/login_email_verify?token={token}&return_to=/p/foo', status=200)

        assert 'Your login session was disrupted' in r.text
        assert not r.session.get('username')
        assert not r.session.get('multifactor-username')
        assert not r.session.get('mode')

    def test_login_rate_limit(self):
        self._init_totp()

        # so test-admin isn't automatically logged in for all requests
        self.app.extra_environ = {'disable_auth_magic': 'True'}

        # regular login
        r = self.app.get('/auth/?return_to=/p/foo')
        encoded = self.app.antispam_field_names(r.form)

        r.form[encoded['username']] = 'test-admin'
        r.form[encoded['password']] = 'foo'
        r = r.form.submit()
        r = r.follow()

        # try some invalid codes
        for i in range(3):
            r.form['code'] = 'invalid-code'
            r = r.form.submit()
            assert 'Invalid code' in r

        # use a valid code, but it'll hit rate limit
        totp = TotpService().Totp(self.sample_key)
        code = totp.generate(time_time())
        r.form['code'] = code
        with audits('Multifactor login - rate limit', user=True):
            r = r.form.submit()

        assert 'rate limit exceeded' in r
        assert not r.session.get('username')

    def test_login_totp_disrupted(self):
        self._init_totp()

        # so test-admin isn't automatically logged in for all requests
        self.app.extra_environ = {'disable_auth_magic': 'True'}

        # regular login
        r = self.app.get('/auth/')
        encoded = self.app.antispam_field_names(r.form)
        r.form[encoded['username']] = 'test-admin'
        r.form[encoded['password']] = 'foo'
        r = r.form.submit()
        r = r.follow()

        # go to some other page instead of filling out the 2FA code
        r = self.app.get('/')
        assert r.location.endswith('/auth/multifactor?return_to=%2F')

        # then try to complete the 2FA form
        r = r.follow()
        totp = TotpService().Totp(self.sample_key)
        code = totp.generate(time_time())
        r.form['code'] = code
        r = r.form.submit()

        # login worked
        assert r.session['username'] == 'test-admin'

    def test_login_recovery_code(self):
        self._init_totp()

        # so test-admin isn't automatically logged in for all requests
        self.app.extra_environ = {'disable_auth_magic': 'True'}

        # regular login
        r = self.app.get('/auth/?return_to=/p/foo')
        encoded = self.app.antispam_field_names(r.form)
        r.form[encoded['username']] = 'test-admin'
        r.form[encoded['password']] = 'foo'
        r = r.form.submit()

        # check results
        assert r.location.endswith('/auth/multifactor?return_to=%2Fp%2Ffoo'), r
        r = r.follow()
        assert not r.session.get('username')

        # change login mode
        r.form['mode'] = 'recovery'

        # try an invalid code
        r.form['code'] = 'invalid-code'
        r = r.form.submit()
        assert 'Invalid code' in r
        assert not r.session.get('username')

        # use a valid code
        user = M.User.by_username('test-admin')
        recovery = RecoveryCodeService().get()
        recovery.regenerate_codes(user)
        recovery_code = recovery.get_codes(user)[0]
        r.form['code'] = recovery_code
        with audits('Logged in using a multifactor recovery code', user=True):
            r = r.form.submit()

        # confirm login and final page
        assert r.session['username'] == 'test-admin'
        assert r.location.endswith('/p/foo'), r

        # confirm code used up
        assert recovery_code not in RecoveryCodeService().get().get_codes(user)

    def test_login_invalid_mode(self):
        self._init_totp()

        # so test-admin isn't automatically logged in for all requests
        self.app.extra_environ = {'disable_auth_magic': 'True'}

        # regular login
        r = self.app.get('/auth/?return_to=/p/foo')
        encoded = self.app.antispam_field_names(r.form)
        r.form[encoded['username']] = 'test-admin'
        r.form[encoded['password']] = 'foo'
        r = r.form.submit()

        # check results
        assert r.location.endswith('/auth/multifactor?return_to=%2Fp%2Ffoo'), r
        r = r.follow()
        assert not r.session.get('username')

        # change login mode
        r.form['mode'] = 'bogus'
        r.form['code'] = 'invalid-code'
        r = r.form.submit()
        assert not r.session.get('username')

    @patch('allura.lib.plugin.AuthenticationProvider.hibp_password_check_enabled', Mock(return_value=True))
    def test_login_totp_with_hibp(self):
        # this is essentially the same as regular TOTP test, just making sure that HIBP doesn't get in the way
        # or cause any problems.  It shouldn't even run since a password isn't present when the final login happens

        self._init_totp()

        # so test-admin isn't automatically logged in for all requests
        self.app.extra_environ = {'disable_auth_magic': 'True'}

        # regular login
        r = self.app.get('/auth/?return_to=/p/foo')
        encoded = self.app.antispam_field_names(r.form)
        r.form[encoded['username']] = 'test-admin'
        r.form[encoded['password']] = 'foo'
        with audits('Multifactor login - password ok, code not entered yet', user=True):
            r = r.form.submit()

        # check results
        assert r.location.endswith('/auth/multifactor?return_to=%2Fp%2Ffoo'), r
        r = r.follow()
        assert not r.session.get('username')

        # use a valid code
        totp = TotpService().Totp(self.sample_key)
        code = totp.generate(time_time())
        r.form['code'] = code
        with audits('Successful login', user=True):
            r = r.form.submit()

        # confirm login and final page
        assert r.session['username'] == 'test-admin'
        assert r.location.endswith('/p/foo'), r

    def test_view_key(self):
        self._init_totp()

        with out_audits(user=True):
            r = self.app.get('/auth/preferences/totp_view')
            assert 'Password Confirmation' in r

        with audits('Viewed multifactor TOTP config page', user=True, event_type='account.mfa.config_viewed'):
            r.form['password'] = 'foo'
            r = r.form.submit()
            assert 'Scan this' in r
            assert f'Or enter setup key: {self.sample_b32}' in r

    def test_view_recovery_codes_and_regen(self):
        self._init_totp()

        # reconfirm password
        with out_audits(user=True):
            r = self.app.get('/auth/preferences/multifactor_recovery')
            assert 'Password Confirmation' in r

        # actual visit
        with audits('Viewed multifactor recovery codes', user=True, event_type='account.mfa.recovery_codes_viewed'):
            r.form['password'] = 'foo'
            r = r.form.submit()
            assert 'Download' in r
            assert 'Print' in r

        # regenerate codes
        with audits('Regenerated multifactor recovery codes', user=True,
                    event_type='account.mfa.recovery_codes_regenerated'):
            r = r.forms['multifactor_recovery_regen'].submit()

        # email confirmation
        tasks = M.MonQTask.query.find(dict(task_name='allura.tasks.mail_tasks.sendsimplemail')).all()
        assert len(tasks) == 1
        assert tasks[0].kwargs['subject'] == 'Two-Factor Recovery Codes Regenerated'
        assert 'regenerated' in tasks[0].kwargs['text']

    def test_send_links(self):
        r = self.app.get('/auth/preferences/totp_new')
        r.form['password'] = 'foo'
        r = r.form.submit()

        r = r.forms['totp_send_link'].submit()

        tasks = M.MonQTask.query.find(dict(task_name='allura.tasks.mail_tasks.sendsimplemail')).all()
        assert len(tasks) == 1
        assert tasks[0].kwargs['subject'] == 'Two-Factor Authentication Apps'
        assert 'itunes.apple.com' in tasks[0].kwargs['text']
        assert 'play.google.com' in tasks[0].kwargs['text']


class TestEmailAuthCode(TestController):

    @mock.patch.dict(config, {'auth.email_auth_code.enabled': True})
    @patch('allura.tasks.mail_tasks.send_system_mail_to_user')
    def test_email_auth_code(self, send_system_mail_to_user):
        self.app.extra_environ = {'disable_auth_magic': 'True'}
        user = M.User.by_username('test-user')
        user.set_pref('multifactor', False)

        with patch('allura.lib.plugin.AuthenticationProvider.trusted_login_source', return_value=False):
            r = self.app.get('/auth/?return_to=/p/test/')
            f = r.forms[0]
            encoded = self.app.antispam_field_names(f)
            f[encoded['username']] = 'test-user'
            f[encoded['password']] = 'foo'
            r = f.submit(status=302)
            r = r.follow()

            # Validate that the user is directed to the "check your email" page
            assert 'Check Your Email' in r.text
            assert r.request.path == '/auth/login_email_sent'

            user = M.User.by_username('test-user')
            user_token = user.get_tool_data('AuthEmailCode', 'token')
            user_expiry_ts = user.get_tool_data('AuthEmailCode', 'token_expiry')

            # Make sure a token was generated
            assert user_token
            assert len(user_token) > 10

            # Validate the token is still valid
            assert int(time_time()) < int(user_expiry_ts)

            # Validate the email with the verification link was sent
            args, kwargs = send_system_mail_to_user.call_args
            assert r.session.get('mode') == 'email_code'
            assert args[1] == f"{config['site_name']} Authentication Link"
            assert send_system_mail_to_user.call_count == 1
            email_text = send_system_mail_to_user.call_args[0][2]

            link = [line for line in email_text.splitlines() if '/auth/login_email_verify' in line][0]
            assert f'token={user_token}' in link

            # Click the verification link and validate the user is logged in and at final return_to URL
            r = self.app.get(link, status=302)
            assert r.location == 'http://localhost/p/test/'
            assert r.session.get('username') == 'test-user'

    @mock.patch.dict(config, {'auth.email_auth_code.enabled': True})
    def test_input_auth_token_no_session(self):
        self.app.extra_environ = {'disable_auth_magic': 'True'}
        r = self.app.get('/auth/login_email_verify?token=badtoken', status=200)
        assert 'Your login session was disrupted' in r.text
        assert not r.session.get('username')

    @mock.patch.dict(config, {'auth.email_auth_code.enabled': True})
    def test_input_incorrect_auth_token(self):
        self.app.extra_environ = {'disable_auth_magic': 'True'}
        user = M.User.by_username('test-user')
        user.set_pref('multifactor', False)

        with patch('allura.lib.plugin.AuthenticationProvider.trusted_login_source', return_value=False):
            r = self.app.get('/auth/')
            f = r.forms[0]
            encoded = self.app.antispam_field_names(f)
            f[encoded['username']] = 'test-user'
            f[encoded['password']] = 'foo'
            r = f.submit(status=302)
            r = r.follow()
            r.mustcontain('Check Your Email')

            # Use an incorrect token
            r = self.app.get('/auth/login_email_verify?token=badtoken', status=200)
            assert 'Invalid or expired login link' in r.text
            assert not r.session.get('username')

    @mock.patch.dict(config, {'auth.email_auth_code.enabled': True})
    def test_input_expired_auth_token(self):
        self.app.extra_environ = {'disable_auth_magic': 'True'}
        user = M.User.by_username('test-user')
        user.set_pref('multifactor', False)

        with patch('allura.lib.plugin.AuthenticationProvider.trusted_login_source', return_value=False):
            r = self.app.get('/auth/')
            f = r.forms[0]
            encoded = self.app.antispam_field_names(f)
            f[encoded['username']] = 'test-user'
            f[encoded['password']] = 'foo'
            r = f.submit(status=302)
            r = r.follow()
            r.mustcontain('Check Your Email')

            # Set the token expiration to 15 minutes ago
            user = M.User.by_username('test-user')
            user_token = user.get_tool_data('AuthEmailCode', 'token')
            user.set_tool_data('AuthEmailCode', token_expiry=int(time_time()) - 900)

            r = self.app.get(f'/auth/login_email_verify?token={user_token}', status=200)
            assert 'Invalid or expired login link' in r.text
            assert not r.session.get('username')


class TestTrackUserSessions(TestController):
    @mock.patch.dict(config, {'auth.reject_untracked_sessions': True})
    def test_validate_tracked_session(self):
        r = login(self.app)
        session_id = r.session.id
        user = M.User.by_username('test-user')
        session_ids = user.get_tool_data('web_session', 'ids')
        assert session_id in session_ids

    @mock.patch.dict(config, {'auth.reject_untracked_sessions': True})
    def test_untrack_user_session(self):
        r = login(self.app)
        user = M.User.by_username('test-user')
        session_ids = user.get_tool_data('web_session', 'ids')
        assert len(session_ids) == 1

        r = logout(self.app, extra_environ={'username': 'test-user'})
        user = M.User.by_username('test-user')
        session_ids = user.get_tool_data('web_session', 'ids')
        assert len(session_ids) == 0

    @mock.patch.dict(config, {'auth.reject_untracked_sessions': True})
    def test_navigation(self):
        r = login(self.app)
        r = self.app.get('/auth/preferences/', extra_environ={'username': 'test-user'})
        assert 'User Preferences for test-user' in r.text

        # Remove tracked session ids
        user = M.User.by_username('test-user')
        user.set_tool_data('web_session', ids=[])

        # An empty allowlist must revoke an existing session when enforcement is enabled.
        r = self.app.get('/auth/preferences/',
                         extra_environ={'username': 'test-user', 'disable_auth_magic': 'True'},
                         status=302)
        assert '/auth/?return_to=%2Fauth%2Fpreferences%2F' in r.location

        user = M.User.by_username('test-user')
        assert user.get_tool_data('web_session', 'ids') == []

    @mock.patch.dict(config, {'auth.reject_untracked_sessions': True})
    def test_navigation_with_invalid_session(self):
        # Remove tracked session ids
        user = M.User.by_username('test-user')
        user.set_tool_data('web_session', ids=[])

        r = login(self.app)

        # Set a random session id to simulate an invalid session
        self.app.reset()
        self.app.set_cookie('beaker.session.id', 'invalid-session-id')

        # Navigating to a page with an invalid session id should redirect to the login page
        r = self.app.get('/auth/preferences/',
                         extra_environ={'username': 'test-user', 'disable_auth_magic': 'True'},
                         status=302)
        assert '/auth/?return_to=%2Fauth%2Fpreferences%2F' in r.location

    @mock.patch.dict(config, {'auth.reject_untracked_sessions': True})
    def test_sessions_max_limit(self):
        user = M.User.by_username('test-user')
        mock_session_ids = list(range(99, -1, -1))
        user.set_tool_data('web_session', ids=mock_session_ids)

        r = login(self.app)
        session_id = r.session.id
        user = M.User.by_username('test-user')
        session_ids = user.get_tool_data('web_session', 'ids')

        # Validate the session size is not exceeded upon adding a new session after login
        assert len(session_ids) == 100
        assert session_ids[0] == session_id
        assert session_ids[-1] == 1

    @mock.patch.dict(config, {'auth.reject_untracked_sessions': True})
    def test_does_not_track_unlisted_session(self):
        r = login(self.app)
        session_id = r.session.id
        user = M.User.by_username('test-user')
        session_ids = user.get_tool_data('web_session', 'ids')
        assert session_id in session_ids

        # Delete the tracked web session to simulate an already logged-in user at the time enforcement is enabled.
        user.set_tool_data('web_session', ids=[])

        # Navigating must not recreate an allowlist entry for the existing session.
        self.app.get('/auth/preferences/',
                     extra_environ={'username': 'test-user', 'disable_auth_magic': 'True'},
                     status=302)

        user = M.User.by_username('test-user')
        session_ids = user.get_tool_data('web_session', 'ids')
        assert session_ids == []
