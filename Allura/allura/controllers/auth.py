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

import hmac
import logging
import json
import os
from base64 import b32encode
from datetime import datetime
import re
import ipaddress
from urllib.parse import urlparse, urlunparse

import bson
import formencode as fe
import tg
from tg import expose, flash, redirect, validate, config, session, override_template
from tg.decorators import with_trailing_slash, without_trailing_slash
from tg import tmpl_context as c, app_globals as g
from tg import request, response
from webob import exc as wexc
from paste.deploy.converters import asbool, aslist
from cryptography.hazmat.primitives.twofactor import InvalidToken
from beaker.session import _session_id

import allura.tasks.repo_tasks
from allura import model as M
from allura.lib.security import require_authenticated, has_access, is_site_admin
from allura.lib import helpers as h
from allura.lib import plugin
from allura.lib import validators as V
from allura.lib.decorators import require_post, reconfirm_auth
from allura.lib.exceptions import InvalidRecoveryCode, MultifactorRateLimitError, InvalidEmailAuthCode
from allura.lib.repository import RepositoryApp
from allura.lib.security import HIBPClient, HIBPCompromisedCredentials, HIBPClientError
from allura.lib.widgets import (
    SubscriptionForm,
    OAuthApplicationForm,
    OAuth2ApplicationForm,
    OAuthRevocationForm,
    LoginForm,
    ForgottenPasswordForm,
    DisableAccountForm)
from allura.lib.widgets import forms, form_fields as ffw
from allura.lib.widgets.oauth_widgets import REDIRECT_URL_FIELDS
from allura.lib import mail_util
from allura.lib.multifactor import TotpService, RecoveryCodeService, EmailCodeAuthenticationService
from allura.lib import oauth2_clients, utils
from allura.controllers import BaseController
from allura.tasks.mail_tasks import send_system_mail_to_user
import six
import oauthlib.oauth2
from oauthlib.oauth2.rfc6749.errors import AccessDeniedError, FatalClientError, InvalidRedirectURIError, OAuth2Error


log = logging.getLogger(__name__)


def oauth2_json_params(raw: str, allow_none: bool = False) -> dict:
    params = json.loads(raw)
    allowed = (str, type(None)) if allow_none else str
    if not isinstance(params, dict) or not all(isinstance(v, allowed) for v in params.values()):
        raise wexc.HTTPBadRequest('JSON must be an object with string values')
    return params


def oauth2_scopes_supported() -> list[str]:
    return aslist(config.get('auth.oauth2.scopes_supported', ''))


def oauth2_default_scopes() -> list[str]:
    """For a DCR or CIMD client that asks for none: `auth.oauth2.default_scopes`, else every supported one"""
    supported = oauth2_scopes_supported()
    configured = aslist(config.get('auth.oauth2.default_scopes', ''))
    return [s for s in configured if s in supported] if configured else supported


def oauth2_valid_scopes() -> list[str]:
    """The supported scopes plus `auth.oauth2.scopes_private`, which are never advertised.  DCR and CIMD only store
    supported scopes on a client, so a private one has to be put there by allura.scripts.oauth2_public_client"""
    return oauth2_scopes_supported() + aslist(config.get('auth.oauth2.scopes_private', ''))


def oauth2_grantable_scopes(client: M.OAuth2ClientApp | None) -> list[str]:
    valid = oauth2_valid_scopes()
    return [s for s in (client.scopes or []) if s in valid] if client else []


class F:
    login_form = LoginForm()
    password_change_form = forms.PasswordChangeForm(action='/auth/preferences/change_password')
    upload_key_form = forms.UploadKeyForm(action='/auth/preferences/upload_sshkey')
    recover_password_change_form = forms.PasswordChangeBase()
    forgotten_password_form = ForgottenPasswordForm()
    subscription_form = SubscriptionForm()
    registration_form = forms.RegistrationForm(action='/auth/save_new')
    oauth_application_form = OAuthApplicationForm(action='register')
    oauth2_application_form = OAuth2ApplicationForm(action='register2')
    oauth_application_edit_form = OAuthApplicationForm(action='/auth/oauth/update', submit_text='Save')
    oauth2_application_edit_form = OAuth2ApplicationForm(action='/auth/oauth/update2', submit_text='Save')
    oauth_revocation_form = OAuthRevocationForm(
        action='/auth/preferences/revoke_oauth')
    change_personal_data_form = forms.PersonalDataForm()
    add_socialnetwork_form = forms.AddSocialNetworkForm()
    remove_socialnetwork_form = forms.RemoveSocialNetworkForm()
    add_telnumber_form = forms.AddTelNumberForm()
    add_website_form = forms.AddWebsiteForm()
    remove_textvalue_form = forms.RemoveTextValueForm()
    add_timeslot_form = forms.AddTimeSlotForm()
    remove_timeslot_form = forms.RemoveTimeSlotForm()
    add_inactive_period_form = forms.AddInactivePeriodForm()
    remove_inactive_period_form = forms.RemoveInactivePeriodForm()
    save_skill_form = forms.AddUserSkillForm()
    remove_skill_form = forms.RemoveSkillForm()
    disable_account_form = DisableAccountForm()


def enforce_hibp_password_check(provider, password, failure_redirect_url):
    if provider.hibp_password_check_enabled():
        try:
            HIBPClient.check_breached_password(password)

        except HIBPClientError as ex:
            log.error("Error invoking HIBP API", exc_info=ex)

        except HIBPCompromisedCredentials:
            flash('Unsafe Password - Please use a strong, unique password', 'error')
            redirect(failure_redirect_url)


class AuthController(BaseController):

    def __init__(self):
        self.preferences = PreferencesController()
        self.user_info = UserInfoController()
        self.subscriptions = SubscriptionsController()
        self.oauth = OAuthController()

        if asbool(config.get('auth.oauth2.enabled', False)):
            self.oauth2 = OAuth2AuthorizationController()

        if asbool(config.get('auth.allow_user_to_disable_account', False)):
            self.disable = DisableAccountController()

    def __getattr__(self, name):
        if name == 'decoration':
            raise AttributeError("TG decoratedcontroller calls this during import time, can't do anything complex")
        urls = plugin.UserPreferencesProvider.get().additional_urls()
        if name not in urls:
            raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")
        return urls[name]

    @expose()
    def prefs(self, *args, **kwargs):
        '''
        Redirect old /auth/prefs URL to /auth/subscriptions
        (to handle old email links, etc).
        '''
        redirect('/auth/subscriptions/')

    @expose('jinja:allura:templates/login.html')
    @with_trailing_slash
    def index(self, *args, **kwargs):
        orig_request = request.environ.get('tg.original_request', None)
        if 'return_to' in kwargs:
            return_to = kwargs.pop('return_to')
        elif orig_request:
            # path_qs, not url: a TLS-terminating proxy leaves wsgi.url_scheme as http, so orig_request.url
            # would be http:// even on an https site and _verify_return_to would reject the scheme mismatch
            return_to = orig_request.path_qs
        else:
            if request.referer is not None and six.ensure_text(request.referer).split('/')[-1] == 'neighborhood':
                return_to = '/'
            elif request.referer:
                parsed_referer = urlparse(request.referer)
                # Fix return_to url path upon clicking Cancel in multifactor authentication
                if parsed_referer.path in plugin.AuthenticationProvider.multifactor_allowed_urls:
                    new_url = parsed_referer._replace(path='/')
                    return_to = six.ensure_text(urlunparse(new_url))
                else:
                    return_to = six.ensure_text(request.referer)
            else:
                return_to = None

        if return_to and return_to.endswith('/auth/'):
            return_to = None

        if not c.user.is_anonymous():  # already logged in
            redirect(self._verify_return_to(return_to))

        c.form = F.login_form
        return dict(return_to=return_to)

    @expose('jinja:allura:templates/login_fragment.html')
    def login_fragment(self, *args, **kwargs):
        return self.index(*args, **kwargs)

    @expose('jinja:allura:templates/create_account.html')
    def create_account(self, **kw):
        if not asbool(config.get('auth.allow_user_registration', True)):
            raise wexc.HTTPNotFound()
        c.form = F.registration_form
        return dict()

    def _validate_hash(self, hash) -> M.User:
        login_url = config.get('auth.login_url', '/auth/')
        if not hash:
            redirect(login_url)
        user_record = M.User.query.find(
            {'tool_data.AuthPasswordReset.hash': hash}).first()
        if not user_record:
            log.info(f'Reset hash not found: {hash}')
            flash('Unable to process password reset', 'error', sticky=True)
            redirect('/')
        hash_expiry = user_record.get_tool_data(
            'AuthPasswordReset', 'hash_expiry')
        if not hash_expiry or hash_expiry < datetime.utcnow():
            log.info(f'Reset hash expired: {hash} {hash_expiry}')
            flash('Password reset link is invalid or expired', 'error', sticky=True)
            redirect('/')
        return user_record

    @expose('jinja:allura:templates/forgotten_password.html')
    def forgotten_password(self, hash=None, **kw):
        provider = plugin.AuthenticationProvider.get(request)
        if not provider.forgotten_password_process:
            raise wexc.HTTPNotFound()
        user_record = None
        if not hash:
            c.forgotten_password_form = F.forgotten_password_form
        else:
            user_record = self._validate_hash(hash)
            c.recover_password_change_form = F.recover_password_change_form
        return dict(hash=hash, user_record=user_record)

    @expose()
    @require_post()
    @validate(F.recover_password_change_form, error_handler=forgotten_password)
    def set_new_password(self, hash=None, pw=None, pw2=None):
        provider = plugin.AuthenticationProvider.get(request)
        if not provider.forgotten_password_process:
            raise wexc.HTTPNotFound()
        user = self._validate_hash(hash)
        restart_url = f'/auth/forgotten_password/{hash}'
        enforce_hibp_password_check(provider, pw, restart_url)

        if provider._validate_password(user, pw):
            flash('Your old and new password should not be the same', 'error')
            redirect(restart_url)

        user.set_password(pw)
        user.set_tool_data('AuthPasswordReset', hash='', hash_expiry='')  # Clear password reset token
        user.set_tool_data('allura', pwd_reset_preserve_session=session.id)
        h.auditlog_user('Password changed (through recovery process)', user=user, event_type='account.password.changed')
        email_body = g.jinja2_env.get_template('allura:templates/mail/password_changed.md.jinja2').render(dict(
            user=user,
            config=config
        ))
        send_system_mail_to_user(user, 'Password Changed', email_body)
        user.add_login_detail(provider.get_login_detail(request, user))  # not a login per-se, but good to record this so they can log in from same location without a pin verification
        flash('Password changed')
        redirect('/auth/?return_to=/')  # otherwise the default return_to would be the forgotten_password referrer page

    @expose()
    @require_post()
    def password_recovery_hash(self, email=None, **kw):
        provider = plugin.AuthenticationProvider.get(request)
        if not provider.forgotten_password_process:
            raise wexc.HTTPNotFound()
        if not email:
            redirect('/')

        def find_user(addr):
            # a confirmed owner wins over others' unconfirmed claims; unconfirmed still finds pending users
            return M.User.by_email_address(addr) or M.User.by_email_address(addr, only_confirmed=False)

        user_record = find_user(email)
        if not user_record and email != email.lower():
            # try again lowercase
            email = email.lower()
            user_record = find_user(email)
        user_id = user_record._id if user_record else None

        allow_non_primary_email_reset = asbool(config.get('auth.allow_non_primary_email_password_reset', True))

        if not re.match(r"[^@]+@[^@]+\.[^@]+", email):
            flash('Enter email in correct format!', 'error')
            redirect('/auth/forgotten_password')

        if user_record and user_record.pending:
            message = 'If the given email address is on record, '\
                      'an email has been sent to the account\'s primary email address.'
            email_record = M.EmailAddress.get(email=provider.get_primary_email_address(user_record=user_record),
                                              confirmed=False, claimed_by_user_id=user_id)
            provider.resend_verification_link(user_record, email_record)

        elif not allow_non_primary_email_reset:
            message = 'If the given email address is on record, '\
                      'a password reset email has been sent to the account\'s primary email address.'
            email_record = M.EmailAddress.get(email=provider.get_primary_email_address(user_record=user_record),
                                              confirmed=True, claimed_by_user_id=user_id)
        else:
            message = 'A password reset email has been sent, if the given email address is on record in our system.'
            email_record = M.EmailAddress.get(email=email, confirmed=True, claimed_by_user_id=user_id)

        if user_record and email_record:
            if email_record.confirmed:
                user_record.send_password_reset_email(email_record.email)
                h.auditlog_user('Password recovery link sent to: %s', email_record.email, user=user_record)
            else:
                h.auditlog_user('Password recovery link NOT sent to: %s because its unconfirmed', email_record.email, user=user_record)

        elif is_site_admin(c.user):
            # this can be accessed via a site admin page, and sometimes email records are inconsistent
            # only site admins may be told if accounts exist or not
            message = 'Could NOT find email address for user'
        flash(message)
        redirect('/')

    @expose()
    @require_post()
    @validate(F.registration_form, error_handler=create_account)
    def save_new(self, display_name=None, username=None, pw=None, email=None, **kw):
        if not asbool(config.get('auth.allow_user_registration', True)):
            raise wexc.HTTPNotFound()
        require_email = asbool(config.get('auth.require_email_addr', False))
        make_project = not require_email
        user = M.User.register(
            dict(username=username,
                 display_name=display_name,
                 password=pw,
                 pending=require_email), make_project)
        user.set_tool_data('allura', pwd_reset_preserve_session=session.id)
        # else the first password set causes this session to be invalidated
        if require_email:
            em = user.claim_address(email)
            if em:
                em.send_verification_link()
            flash('User "%s" registered. Verification link was sent to your email.' % username)
        else:
            plugin.AuthenticationProvider.get(request).login(user)
            flash('User "%s" registered' % username)
        redirect('/')

    @expose()
    def send_verification_link(self, a):
        addr = M.EmailAddress.get(email=a, claimed_by_user_id=c.user._id)
        confirmed_emails = M.EmailAddress.find(dict(email=a, confirmed=True)).all()
        confirmed_emails = [item for item in confirmed_emails if item != addr]

        if addr:
            if any(email.confirmed for email in confirmed_emails):
                addr.send_claim_attempt()
            else:
                addr.send_verification_link()
            flash('Verification link sent')
        else:
            flash('No such address', 'error')
        redirect(six.ensure_text(request.referer or '/'))

    def _verify_addr(self, addr, do_auth_check=True):
        confirmed_by_other = M.EmailAddress.find(dict(email=addr.email, confirmed=True)).all() if addr else []
        confirmed_by_other = [item for item in confirmed_by_other if item != addr]

        if addr and not confirmed_by_other:
            user = addr.claimed_by_user(include_pending=True)
            if do_auth_check and not user.pending:
                # pending is ok, since you can't be logged in to your account yet :)
                require_authenticated()
                if c.user != user:
                    flash('You must be logged in to the correct account', 'warning')
                    # raising HTTPUnauthorized does this same logic, but doesn't preserve the flash() message
                    # so we have to do similar logic as LoginRedirectMiddleware right here
                    login_url = tg.config.get('auth.login_url', '/auth/')
                    return_to = request.environ['PATH_INFO']
                    if request.environ.get('QUERY_STRING'):
                        return_to += '?' + request.environ['QUERY_STRING']
                    redirect(login_url, {'return_to': return_to})

            if do_auth_check:
                # don't send email when do_auth_check=False (e.g. admin panel move)
                email_body = g.jinja2_env.get_template('allura:templates/mail/email_added.md.jinja2').render(dict(
                    user=user,
                    config=config,
                    addr=addr.email
                ))
                send_system_mail_to_user(user, 'New Email Address Added', email_body)

            addr.confirmed = True
            addr.confirmed_date = datetime.utcnow()
            flash('Email address confirmed')
            h.auditlog_user('Email address verified: %s', addr.email, user=user, event_type='account.email.verified')
            if user.get_pref('email_address') is None:
                user.set_pref('email_address', addr.email)
            if user.pending:
                plugin.AuthenticationProvider.get(request).activate_user(user)
                projectname = plugin.AuthenticationProvider.get(request).user_project_shortname(user)
                n = M.Neighborhood.query.get(name='Users')
                n.register_project(projectname, user=user, user_project=True)

        else:
            flash('Unknown verification link', 'error')

    @expose()
    def verify_addr(self, a):
        addr = M.EmailAddress.get(nonce=a)
        self._verify_addr(addr)
        redirect('/auth/preferences/')

    @expose('jinja:allura:templates/logout.html')
    def logout(self, return_to=None):
        if request.method == 'POST':
            plugin.AuthenticationProvider.get(request).logout()
            if return_to:
                redirect(self._verify_return_to(return_to))
            redirect(config.get('auth.post_logout_url', '/'))
        if request.method == 'GET':
            if c.user.is_anonymous():
                redirect(config.get('auth.post_logout_url', '/'))
            return {
                'return_to': self._verify_return_to(return_to) if return_to else None,
            }
        raise wexc.HTTPMethodNotAllowed(headers={'Allow': 'GET, POST'})

    @staticmethod
    def _verify_return_to(return_to: str | None) -> str:
        # Protect against "open redirect" attacks.  Validate the raw string rather than parse it since
        # stdlib urlparse/urljoin don't follow RFCs and neither do browsers (they use the WHATWG URL spec)
        if not return_to:
            return '/'
        if re.search(r'[\x00-\x20\x7f\\]', return_to):  # control chars, whitespace, backslash rejected
            return '/'

        # strip the site's url, if its there
        base_url = config['base_url'].rstrip('/')
        if return_to.startswith(f'{base_url}/'):
            path = return_to[len(base_url):]
        else:
            path = return_to

        # must start with / but not //
        if path.startswith('/') and not path.startswith('//'):
            return return_to
        else:
            return '/'

    @expose()
    @require_post()
    @validate(F.login_form, error_handler=index)
    @utils.AntiSpam.validate('Spambot protection engaged')
    def do_login(self, return_to=None, **kw):
        location = '/'
        if session.get('mode') == 'email_code':
            location = tg.url('/auth/login_email_sent', dict(return_to=return_to) if return_to else {})
        elif session.get('multifactor-username'):
            location = tg.url('/auth/multifactor', dict(return_to=return_to) if return_to else {})
        elif session.get('expired-username'):
            if return_to and return_to not in plugin.AuthenticationProvider.pwd_expired_allowed_urls:
                location = tg.url(plugin.AuthenticationProvider.pwd_expired_allowed_urls[0], dict(return_to=return_to))
            else:
                location = tg.url(plugin.AuthenticationProvider.pwd_expired_allowed_urls[0])
        elif return_to and return_to != request.url:
            location = self._verify_return_to(return_to)

        redirect(location)

    @expose('jinja:allura:templates/login_multifactor.html')
    def multifactor(self, return_to='', mode='totp', **kwargs):
        if not c.user.is_anonymous():
            # already logged in, no need to do this form
            redirect(self._verify_return_to(return_to))

        # this URL is also used for email code verification, but there's a different template to use
        if session.get('mode') == 'email_code' and asbool(config.get('auth.email_auth_code.enabled', False)):
            override_template(self.multifactor, 'jinja:allura:templates/login_email_sent.html')
            return dict()

        if not asbool(config.get('auth.multifactor.totp', False)):
            raise wexc.HTTPNotFound

        return dict(
            return_to=return_to,
            mode=mode,
        )

    @expose('jinja:allura:templates/login_multifactor.html')
    @require_post()
    def do_multifactor(self, code, mode, **kwargs):
        if not asbool(config.get('auth.multifactor.totp', False)):
            raise wexc.HTTPNotFound

        if not c.user.is_anonymous():
            # already logged in, no need to do this form (it would say it was "disrupted")
            redirect(self._verify_return_to(kwargs.get('return_to')))

        if 'multifactor-username' not in session:
            tg.flash('Your multifactor login was disrupted, please start over.', 'error')
            plugin.AuthenticationProvider.get(request).logout()  # clears all cookies that might be interfering - also the flash message cookie :(
            redirect('/auth/', {'return_to': kwargs.get('return_to', '')})

        user = M.User.by_username(session['multifactor-username'])
        try:
            if mode == 'totp':
                totp_service = TotpService.get()
                totp = totp_service.get_totp(user)
                totp_service.verify(totp, code, user)
            elif mode == 'recovery':
                recovery = RecoveryCodeService.get()
                recovery.verify_and_remove_code(user, code)
                h.auditlog_user('Logged in using a multifactor recovery code', user=user)
            else:
                raise InvalidToken('Invalid multifactor mode')
        except (InvalidToken, InvalidRecoveryCode):
            request.validation.errors['code'] = 'Invalid code, please try again.'
            h.auditlog_user('Multifactor login - invalid code', user=user)
            return self.multifactor(mode=mode, **kwargs)
        except MultifactorRateLimitError:
            request.validation.errors['code'] = 'Multifactor rate limit exceeded, slow down and try again later.'
            h.auditlog_user('Multifactor login - rate limit', user=user)
            return self.multifactor(mode=mode, **kwargs)
        else:
            plugin.AuthenticationProvider.get(request).login(user=user, multifactor_success=True)
            if session.get('mode') == 'email_code':
                redirect(tg.url('/auth/login_email_sent', dict(return_to=kwargs.get('return_to', '/'))))
            return_to = self._verify_return_to(kwargs.get('return_to'))
            redirect(return_to)

    @expose('jinja:allura:templates/login_email_sent.html')
    def login_email_sent(self, return_to='/', **kwargs):
        if not asbool(config.get('auth.email_auth_code.enabled', False)):
            raise wexc.HTTPNotFound
        if not c.user.is_anonymous():
            redirect(self._verify_return_to(return_to))
        if 'multifactor-username' not in session:
            redirect('/auth/')
        return dict()

    @expose('jinja:allura:templates/login_email_verify_error.html')
    def login_email_verify(self, token, return_to='/', **kwargs):
        if not asbool(config.get('auth.email_auth_code.enabled', False)):
            raise wexc.HTTPNotFound
        if not c.user.is_anonymous():
            redirect(self._verify_return_to(return_to))

        if not session.get('multifactor-username') or session.get('mode') != 'email_code':
            session.pop('multifactor-username', None)
            session.pop('mode', None)
            session.save()
            return dict(error='Your login session was disrupted.<br>Be sure to use the same browser when logging in and opening the email verification link.')

        user = M.User.by_username(session['multifactor-username'])
        if not user:
            redirect('/auth/')

        try:
            EmailCodeAuthenticationService().validate_token(user, token)
        except InvalidEmailAuthCode:
            session.pop('multifactor-username', None)
            session.pop('mode', None)
            session.save()
            return dict(error='Invalid or expired login link.')

        plugin.AuthenticationProvider.get(request).login(user=user, multifactor_success=True, email_verified=True)
        redirect(self._verify_return_to(return_to))

    @expose(content_type='text/plain')
    def refresh_repo(self, *repo_path):
        # post-commit hooks use this
        if not repo_path:
            return 'No repo specified'
        repo_path = '/' + '/'.join(repo_path)
        project, rest = h.find_project(repo_path)
        if project is None:
            return 'No project at %s' % repo_path
        if not rest:
            return '%s does not include a repo mount point' % repo_path
        h.set_context(project.shortname,
                      rest[0], neighborhood=project.neighborhood)
        if c.app is None or not getattr(c.app, 'repo', None):
            return 'Cannot find repo at %s' % repo_path
        allura.tasks.repo_tasks.refresh.post()
        return '%r refresh queued.\n' % c.app.repo

    def _auth_repos(self, user):
        def _unix_group_name(neighborhood, shortname):
            path = neighborhood.url_prefix + \
                shortname[len(neighborhood.shortname_prefix):]
            parts = [p for p in path.split('/') if p]
            if len(parts) == 2 and parts[0] == 'p':
                parts = parts[1:]
            return '.'.join(reversed(parts))

        repos = []
        for up in user.my_projects():
            for p in [up] + up.direct_subprojects:
                for app in p.app_configs:
                    if not issubclass(g.entry_points["tool"][app.tool_name], RepositoryApp):
                        continue
                    if not has_access(app, 'write', user, p):
                        continue
                    repos.append('/{}/{}/{}'.format(
                        app.tool_name.lower(),
                        _unix_group_name(p.neighborhood, p.shortname),
                        app.options['mount_point']))
        repos.sort()
        return repos

    @expose('json:')
    def repo_permissions(self, repo_path=None, username=None, **kw):
        """Expects repo_path to be a filesystem path like
            <tool>/<project>.<neighborhood>/reponame[.git]
        unless the <neighborhood> is 'p', in which case it is
            <tool>/<project>/reponame[.git]

        Returns JSON describing this user's permissions on that repo.
        """
        # behind a proxy every request looks internal, unless the proxy's client IP header is used
        if not config.get('ip_address_header'):
            raise wexc.HTTPForbidden("Repo permissions requires the ip_address_header config setting")
        try:
            ip = ipaddress.ip_address(utils.ip_address(request))
        except ValueError:  # e.g. a spoofed & appended "10.0.0.1, 1.2.3.4" header
            ip = None
        if not ip or not ip.is_private:
            raise wexc.HTTPForbidden("Access to repo permissions is restricted to internal network connections")

        disallow = dict(allow_read=False, allow_write=False,
                        allow_create=False)
        # Find the user
        user = M.User.by_username(username)
        if not user or user.disabled or user.pending:
            response.status = 404
            return dict(disallow, error='unknown user')
        if not repo_path:
            return dict(allow_write=self._auth_repos(user))

        parts = [p for p in repo_path.split(os.path.sep) if p]
        # strip the tool name
        parts = parts[1:]
        if '.' in parts[0]:
            project, neighborhood = parts[0].split('.')
        else:
            project, neighborhood = parts[0], 'p'
        parts = [neighborhood, project] + parts[1:]
        project_path = '/' + '/'.join(parts)
        project, rest = h.find_project(project_path)
        if project is None:
            log.info("Can't find project at %s from repo_path %s",
                     project_path, repo_path)
            response.status = 404
            return dict(disallow, error='unknown project')
        c.project = project
        c.app = project.app_instance(rest[0])
        if not c.app:
            c.app = project.app_instance(os.path.splitext(rest[0])[0])
        if c.app is None:
            log.info("Can't find repo at %s on repo_path %s",
                     rest[0], repo_path)
            return disallow
        return dict(allow_read=has_access(c.app, 'read', user),
                    allow_write=has_access(c.app, 'write', user),
                    allow_create=has_access(c.app, 'create', user))

    @expose('jinja:allura:templates/pwd_expired.html')
    @without_trailing_slash
    def pwd_expired(self, **kw):
        require_authenticated()
        c.form = F.password_change_form
        return {'return_to': kw.get('return_to')}

    @expose()
    @require_post()
    @without_trailing_slash
    @validate(F.password_change_form, error_handler=pwd_expired)
    def pwd_expired_change(self, **kw):
        require_authenticated()
        return_to = self._verify_return_to(kw.get('return_to'))
        ap = plugin.AuthenticationProvider.get(request)
        failure_redirect_url = tg.url('/auth/pwd_expired', dict(return_to=return_to))

        enforce_hibp_password_check(ap, kw['pw'], failure_redirect_url)

        try:
            expired_username = session.get('expired-username')
            expired_user = M.User.query.get(username=expired_username) if expired_username else None
            ap.set_password(expired_user or c.user, kw['oldpw'], kw['pw'])
            expired_user.set_tool_data('allura', pwd_reset_preserve_session=session.id)
            expired_user.set_tool_data('AuthPasswordReset', hash='', hash_expiry='')  # Clear password reset token

        except wexc.HTTPUnauthorized:
            flash('Incorrect password', 'error')
            redirect(failure_redirect_url)

        flash('Password changed')
        session.pop('pwd-expired', None)
        session['username'] = session.get('expired-username')
        session.pop('expired-username', None)
        expired_reason = session.pop('expired-reason', None)

        session.save()
        h.auditlog_user(f'Password reset ({expired_reason})')
        if return_to and return_to != request.url:
            redirect(return_to)
        else:
            redirect('/')


class AuthRestController:

    @expose('json:')
    def tools(self, tool_type: str):
        apps = []
        for p in c.user.my_projects():
            for ac in p.app_configs:
                if ac.tool_name == tool_type and h.has_access(ac, 'read'):
                    apps.append(p.app_instance(ac))

        return {
            'tools': [
                dict(app.__json__(),
                     project_name=app.project.name,
                     )
                for app in apps]
        }


def select_new_primary_addr(user, ignore_emails=[]):
    for obj_e in user.email_addresses:
        obj = user.address_object(obj_e)
        if obj and obj.confirmed and obj_e not in ignore_emails:
            return obj_e


class PreferencesController(BaseController):

    def _check_security(self):
        require_authenticated()

    @with_trailing_slash
    @expose('jinja:allura:templates/user_prefs.html')
    def index(self, **kw):
        c.enter_password = ffw.Lightbox(name='enter_password')
        c.password_change_form = F.password_change_form
        c.upload_key_form = F.upload_key_form
        provider = plugin.AuthenticationProvider.get(request)
        menu = provider.account_navigation()
        return dict(menu=menu, user=c.user)

    def _update_emails(self, user, admin=False, form_params={}):
        # not using **kw in method signature, to ensure 'admin' can't be passed in via a form submit
        kw = form_params
        addr = kw.pop('addr', None)
        new_addr = kw.pop('new_addr', None)
        primary_addr = kw.pop('primary_addr', None)
        old_primary_addr = user.preferences.email_address
        provider = plugin.AuthenticationProvider.get(request)
        for i, (old_a, data) in enumerate(zip(user.email_addresses, addr or [])):
            obj = user.address_object(old_a)
            if data.get('delete') or not obj:
                if not admin and (not kw.get('password') or not provider.validate_password(user, kw.get('password'))):
                    flash('You must provide your current password to delete an email', 'error')
                    return
                if primary_addr == user.email_addresses[i]:
                    if select_new_primary_addr(user, ignore_emails=[primary_addr]) is None \
                            and asbool(config.get('auth.require_email_addr', False)):
                        flash('You must have at least one verified email address.', 'error')
                        return
                    else:
                        # clear it now, a new one will get set below
                        user.set_pref('email_address', None)
                        primary_addr = None
                        user.set_tool_data('AuthPasswordReset', hash='', hash_expiry='')
                h.auditlog_user('Email address deleted: %s', user.email_addresses[i], user=user,
                                event_type='account.email.removed')
                if not admin:
                    email_body = g.jinja2_env.get_template('allura:templates/mail/email_removed.md.jinja2').render(dict(
                        user=user,
                        config=config,
                        addr=user.email_addresses[i]
                    ))
                    send_system_mail_to_user(user, 'Email Address Removed', email_body)
                del user.email_addresses[i]
                if obj:
                    obj.delete()
        if new_addr.get('claim') or new_addr.get('addr'):
            user.set_tool_data('AuthPasswordReset', hash='', hash_expiry='')  # Clear password reset token
            claimed_emails_limit = config.get('user_prefs.maximum_claimed_emails', None)
            if claimed_emails_limit and len(user.email_addresses) >= int(claimed_emails_limit):
                flash('You cannot claim more than %s email addresses.' % claimed_emails_limit, 'error')
                return
            if not admin and (not kw.get('password') or not provider.validate_password(user, kw.get('password'))):
                flash('You must provide your current password to claim new email', 'error')
                return

            claimed_emails = M.EmailAddress.find({'email': new_addr['addr']}).all()

            if any(email.claimed_by_user_id == user._id for email in claimed_emails):
                flash('Email address already claimed', 'error')

            elif mail_util.isvalid(new_addr['addr']):
                em = M.EmailAddress.create(new_addr['addr'])
                if em:
                    user.email_addresses.append(em.email)
                    em.claimed_by_user_id = user._id

                    confirmed_emails = [email for email in claimed_emails if email.confirmed]
                    if not confirmed_emails:
                        if not admin:
                            em.send_verification_link()
                        else:
                            AuthController()._verify_addr(em, do_auth_check=False)
                    else:
                        em.send_claim_attempt()

                    if not admin:
                        user.set_tool_data('AuthPasswordReset', hash='', hash_expiry='')
                        flash('A verification email has been sent.  Please check your email and click to confirm.')

                    h.auditlog_user('New email address: %s', new_addr['addr'], user=user,
                                    event_type='account.email.added')
                else:
                    flash('Email address %s is invalid' % new_addr['addr'], 'error')
            else:
                flash('Email address %s is invalid' % new_addr['addr'], 'error')
        if not primary_addr and not user.get_pref('email_address') and user.email_addresses:
            primary_addr = select_new_primary_addr(user)
        if primary_addr:
            if old_primary_addr != primary_addr:
                if not admin and (not kw.get('password') or not provider.validate_password(user, kw.get('password'))):
                    flash('You must provide your current password to change primary address', 'error')
                    return
                addr_obj = user.address_object(primary_addr)
                if not admin and (not addr_obj or not addr_obj.confirmed):
                    flash('Primary address must be one of your confirmed email addresses', 'error')
                    return
                h.auditlog_user(
                    'Primary email changed: %s => %s',
                    user.get_pref('email_address'),
                    primary_addr,
                    user=user, event_type='account.email.primary_changed')
                if not admin:
                    email_body = g.jinja2_env.get_template('allura:templates/mail/primary_email_changed.md.jinja2').render(
                        dict(user=user, config=config, addr=primary_addr))
                    # send to previous primary addr
                    send_system_mail_to_user(old_primary_addr, 'Primary Email Address Changed', email_body)
            user.set_pref('email_address', primary_addr)
            user.set_tool_data('AuthPasswordReset', hash='', hash_expiry='')

    @h.vardec
    @expose()
    @require_post()
    def update_emails(self, **kw):
        if asbool(config.get('auth.allow_edit_prefs', True)):
            self._update_emails(c.user, form_params=kw)
        redirect('.')

    @h.vardec
    @expose()
    @require_post()
    def update(self, preferences=None, **kw):
        if asbool(config.get('auth.allow_edit_prefs', True)):
            if not preferences.get('display_name'):
                flash("Display Name cannot be empty.", 'error')
                redirect('.')
            try:
                preferences['display_name'] = V.DisplayName(not_empty=True).to_python(preferences['display_name'])
            except fe.Invalid as e:
                flash(str(e), 'error')
                redirect('.')
            old = c.user.get_pref('display_name')
            c.user.set_pref('display_name', preferences['display_name'])
            if old != preferences['display_name']:
                h.auditlog_user('Display Name changed %s => %s', old, preferences['display_name'],
                                event_type='account.display_name.changed')

            for k, v in preferences.items():
                if k == 'results_per_page':
                    v = int(v)
                    c.user.set_pref(k, v)
        redirect('.')

    @expose()
    @require_post()
    @validate(F.password_change_form, error_handler=index)
    def change_password(self, **kw):
        ap = plugin.AuthenticationProvider.get(request)
        try:
            enforce_hibp_password_check(ap, kw['pw'], '.')

            ap.set_password(c.user, kw['oldpw'], kw['pw'])
            session['_id'] = _session_id()  # new one so even if this session had been intercepted somehow, its invalid
            session.save()
            c.user.track_session(session.id)
            c.user.set_tool_data('allura', pwd_reset_preserve_session=session.id)
            c.user.set_tool_data('AuthPasswordReset', hash='', hash_expiry='')

        except wexc.HTTPUnauthorized:
            flash('Incorrect password', 'error')
            redirect('.')
        flash('Password changed')
        h.auditlog_user('Password changed', event_type='account.password.changed')
        email_body = g.jinja2_env.get_template('allura:templates/mail/password_changed.md.jinja2').render(dict(
            user=c.user,
            config=config,
        ))
        send_system_mail_to_user(c.user, 'Password Changed', email_body)
        redirect('.')

    @expose()
    @require_post()
    def upload_sshkey(self, key=None):
        ap = plugin.AuthenticationProvider.get(request)
        try:
            ap.upload_sshkey(c.user.username, key)
        except AssertionError as ae:
            flash('Error uploading key: %s' % ae, 'error')
        flash('Key uploaded')
        redirect('.')

    @expose()
    @require_post()
    def user_message(self, allow_user_messages=False):
        c.user.set_pref('disable_user_messages', not allow_user_messages)
        redirect(six.ensure_text(request.referer or '/'))

    @expose('jinja:allura:templates/user_totp.html')
    @without_trailing_slash
    @reconfirm_auth
    def totp_new(self, **kw):
        if not asbool(config.get('auth.multifactor.totp', False)):
            raise wexc.HTTPNotFound

        totp_service = TotpService.get()
        if 'totp_new_key' not in session:
            # never been here yet
            # get a new key
            totp = totp_service.Totp(key=None)
            # don't save to database until confirmed, just session for now
            session['totp_new_key'] = totp.key
            session.save()
        else:
            # use key from session, so we don't regenerate new keys on each page load
            key = session['totp_new_key']
            totp = totp_service.Totp(key)

        qr = totp_service.get_qr_code(totp, c.user)
        key_b32 = b32encode(totp.key).decode('ascii')
        h.auditlog_user('Visited multifactor new TOTP page', event_type='account.mfa.setup_viewed')
        provider = plugin.AuthenticationProvider.get(request)

        return dict(
            menu=provider.account_navigation(),
            qr=qr,
            key_b32=key_b32,
            setup=True,
        )

    @expose('jinja:allura:templates/user_totp.html')
    @without_trailing_slash
    @reconfirm_auth
    def totp_view(self, **kw):
        if not asbool(config.get('auth.multifactor.totp', False)):
            raise wexc.HTTPNotFound

        totp_service = TotpService.get()
        totp = totp_service.get_totp(c.user)
        qr = totp_service.get_qr_code(totp, c.user)
        key_b32 = b32encode(totp.key).decode('ascii')
        h.auditlog_user('Viewed multifactor TOTP config page', event_type='account.mfa.config_viewed')
        provider = plugin.AuthenticationProvider.get(request)

        return dict(
            qr=qr,
            key_b32=key_b32,
            setup=False,
            menu=provider.account_navigation(),
        )

    @expose('jinja:allura:templates/user_totp.html')
    @reconfirm_auth
    @require_post()
    @without_trailing_slash
    def totp_set(self, code, **kw):
        if not asbool(config.get('auth.multifactor.totp', False)):
            raise wexc.HTTPNotFound

        key = session['totp_new_key']
        totp_service = TotpService.get()
        totp = totp_service.Totp(key)
        try:
            totp_service.verify(totp, code, c.user)
        except InvalidToken:
            h.auditlog_user('Failed to set up multifactor TOTP (wrong code)')
            request.validation.errors['code'] = 'Invalid code, please try again.'
            return self.totp_new(**kw)
        else:
            h.auditlog_user('Set up multifactor TOTP', event_type='account.mfa.enabled')
            totp_service.set_secret_key(c.user, key)
            c.user.set_pref('multifactor', True)
            c.user.set_tool_data('allura', multifactor_date=datetime.utcnow())
            c.user.set_tool_data('allura', pwd_reset_preserve_session=session.id)  # other sessions will have to re-auth; preserve this one
            del session['totp_new_key']
            session.save()
            tg.flash('Two factor authentication has now been set up.')
            email_body = g.jinja2_env.get_template('allura:templates/mail/twofactor_enabled.md.jinja2').render(
                dict(user=c.user, config=config, ))
            send_system_mail_to_user(c.user, 'Two-Factor Authentication Enabled', email_body)
            redirect('/auth/preferences/multifactor_recovery')

    @expose()
    @require_post()
    @reconfirm_auth
    def multifactor_disable(self, **kw):
        if not asbool(config.get('auth.multifactor.totp', False)):
            raise wexc.HTTPNotFound

        h.auditlog_user('Disabled multifactor TOTP')
        totp_service = TotpService.get()
        totp_service.set_secret_key(c.user, None)
        recovery = RecoveryCodeService.get()
        recovery.delete_all(c.user)
        c.user.set_pref('multifactor', False)
        c.user.set_tool_data('allura', multifactor_date=None)
        tg.flash('Multifactor authentication has now been disabled.')
        email_body = g.jinja2_env.get_template('allura:templates/mail/twofactor_disabled.md.jinja2').render(dict(
            user=c.user,
            config=config,
        ))
        send_system_mail_to_user(c.user, 'Two-Factor Authentication Disabled', email_body)
        redirect('.')

    @expose()
    @require_post()
    def totp_send_link(self, **kw):
        if not asbool(config.get('auth.multifactor.totp', False)):
            raise wexc.HTTPNotFound

        email_body = g.jinja2_env.get_template('allura:templates/mail/twofactor_apps.md.jinja2').render(dict(
            user=c.user,
            config=config,
        ))
        send_system_mail_to_user(c.user, 'Two-Factor Authentication Apps', email_body)

    @expose('jinja:allura:templates/user_recovery_codes.html')
    @reconfirm_auth
    @without_trailing_slash
    def multifactor_recovery(self, **kw):
        if not asbool(config.get('auth.multifactor.totp', False)):
            raise wexc.HTTPNotFound

        if not c.user.get_pref('multifactor'):
            redirect('.')
        recovery = RecoveryCodeService.get()
        codes = recovery.get_codes(c.user)
        if not codes:
            codes = recovery.regenerate_codes(c.user)
        h.auditlog_user('Viewed multifactor recovery codes', event_type='account.mfa.recovery_codes_viewed')
        provider = plugin.AuthenticationProvider.get(request)

        windows_line_endings = "WINDOWS" in request.headers.get('USER_AGENT', '').upper()

        return dict(
            codes=codes,
            menu=provider.account_navigation(),
            windows_line_endings=windows_line_endings
        )

    @expose()
    @require_post()
    @reconfirm_auth
    def multifactor_recovery_regen(self, **kw):
        if not asbool(config.get('auth.multifactor.totp', False)):
            raise wexc.HTTPNotFound

        recovery = RecoveryCodeService.get()
        recovery.regenerate_codes(c.user)
        email_body = g.jinja2_env.get_template('allura:templates/mail/twofactor_recovery_regen.md.jinja2').render(dict(
            user=c.user,
            config=config,
        ))
        h.auditlog_user('Regenerated multifactor recovery codes', event_type='account.mfa.recovery_codes_regenerated')
        send_system_mail_to_user(c.user, 'Two-Factor Recovery Codes Regenerated', email_body)
        tg.flash('Your recovery codes have been regenerated.  Save the new codes!')
        redirect('/auth/preferences/multifactor_recovery')


class UserInfoController(BaseController):

    def __init__(self, *args, **kwargs):
        self.skills = UserSkillsController()
        self.contacts = UserContactsController()
        self.availability = UserAvailabilityController()

    def _check_security(self):
        require_authenticated()

    @with_trailing_slash
    @expose('jinja:allura:templates/user_info.html')
    def index(self, **kw):
        provider = plugin.AuthenticationProvider.get(request)
        menu = provider.account_navigation()
        return dict(menu=menu)

    @expose()
    @require_post()
    @validate(F.change_personal_data_form, error_handler=index)
    def change_personal_data(self, **kw):
        require_authenticated()
        c.user.set_pref('sex', kw['sex'])
        c.user.set_pref('birthdate', kw.get('birthdate'))
        localization = {'country': kw.get('country'), 'city': kw.get('city')}
        c.user.set_pref('localization', localization)
        c.user.set_pref('timezone', kw['timezone'])

        flash('Your personal data was successfully updated!')
        redirect('.')


class UserSkillsController(BaseController):

    def __init__(self, category=None):
        self.category = category
        super().__init__()

    def _check_security(self):
        require_authenticated()

    @expose()
    def _lookup(self, trove_cat_id, *remainder):
        cat = M.TroveCategory.query.get(trove_cat_id=int(trove_cat_id))
        if not cat:
            raise wexc.HTTPNotFound
        return UserSkillsController(category=cat), remainder

    @with_trailing_slash
    @expose('jinja:allura:templates/user_skills.html')
    def index(self, **kw):
        lst = []
        parents = []
        if kw.get('selected_category') is not None:
            selected_skill = M.TroveCategory.query.get(
                trove_cat_id=int(kw.get('selected_category')))
        elif self.category:
            selected_skill = self.category
        else:
            lst = M.TroveCategory.query.find(
                dict(trove_parent_id=0, show_as_skill=True)).all()
            selected_skill = None
        if selected_skill:
            lst = [scat for scat in selected_skill.subcategories
                   if scat.show_as_skill]
            temp_cat = selected_skill.parent_category
            while temp_cat:
                parents = [temp_cat] + parents
                temp_cat = temp_cat.parent_category
        provider = plugin.AuthenticationProvider.get(request)
        menu = provider.account_navigation()
        return dict(
            skills_list=lst,
            selected_skill=selected_skill,
            parents=parents,
            menu=menu,
            add_details_fields=(len(lst) == 0))

    @expose()
    @require_post()
    @validate(F.save_skill_form, error_handler=index)
    def save_skill(self, **kw):
        trove_id = int(kw.get('selected_skill'))
        category = M.TroveCategory.query.get(trove_cat_id=trove_id)

        new_skill = dict(
            category_id=category._id,
            level=kw.get('level'),
            comment=kw.get('comment'))

        s = [skill for skill in c.user.skills
             if str(skill.category_id) != str(new_skill['category_id'])]
        s.append(new_skill)
        c.user.set_pref('skills', s)
        flash('Your skills list was successfully updated!')
        redirect('.')

    @expose()
    @require_post()
    @validate(F.remove_skill_form, error_handler=index)
    def remove_skill(self, **kw):
        trove_id = int(kw.get('categoryid'))
        category = M.TroveCategory.query.get(trove_cat_id=trove_id)

        s = [skill for skill in c.user.skills
             if str(skill.category_id) != str(category._id)]
        c.user.set_pref('skills', s)
        flash('Your skills list was successfully updated!')
        redirect('.')


class UserContactsController(BaseController):

    def _check_security(self):
        require_authenticated()

    @with_trailing_slash
    @expose('jinja:allura:templates/user_contacts.html')
    def index(self, **kw):
        provider = plugin.AuthenticationProvider.get(request)
        menu = provider.account_navigation()
        return dict(menu=menu)

    @expose()
    @require_post()
    @validate(F.add_socialnetwork_form, error_handler=index)
    def add_social_network(self, **kw):
        require_authenticated()

        validator_map = {
            'X': V.XValidator(),
            'Instagram': V.InstagramValidator(),
            'Facebook': V.FacebookValidator(),
            'Mastodon': V.FediverseValidator(),
            'Linkedin': V.LinkedinValidator(),
        }
        try:
            Validator = validator_map.get(kw['socialnetwork'])
            kw['accounturl'] = Validator().to_python(kw['accounturl'])
        except fe.Invalid as e:
            flash(e.msg, 'error')
            redirect('.')

        c.user.add_multivalue_pref('socialnetworks',
                                   {'socialnetwork': kw['socialnetwork'], 'accounturl': kw['accounturl']})
        flash('Your personal contacts were successfully updated!')
        redirect('.')

    @expose()
    @require_post()
    @validate(F.remove_socialnetwork_form, error_handler=index)
    def remove_social_network(self, **kw):
        require_authenticated()
        target = {'socialnetwork': kw['socialnetwork'], 'accounturl': kw['account']}
        stored = next(
            (account for account in c.user.get_pref('socialnetworks')
             if account.socialnetwork == kw['socialnetwork']
             and account.accounturl == kw['account']),
            target,
        )
        c.user.remove_multivalue_pref('socialnetworks', stored)
        flash('Your personal contacts were successfully updated!')
        redirect('.')

    @expose()
    @require_post()
    @validate(F.add_telnumber_form, error_handler=index)
    def add_telnumber(self, **kw):
        require_authenticated()
        c.user.add_multivalue_pref('telnumbers', kw['newnumber'])
        flash('Your personal contacts were successfully updated!')
        redirect('.')

    @expose()
    @require_post()
    @validate(F.remove_textvalue_form, error_handler=index)
    def remove_telnumber(self, **kw):
        require_authenticated()
        c.user.remove_multivalue_pref('telnumbers', kw['oldvalue'])
        flash('Your personal contacts were successfully updated!')
        redirect('.')

    @expose()
    @require_post()
    @validate(F.add_website_form, error_handler=index)
    def add_webpage(self, **kw):
        require_authenticated()
        c.user.add_multivalue_pref('webpages', kw['newwebsite'])
        flash('Your personal contacts were successfully updated!')
        redirect('.')

    @expose()
    @require_post()
    @validate(F.remove_textvalue_form, error_handler=index)
    def remove_webpage(self, **kw):
        require_authenticated()
        c.user.remove_multivalue_pref('webpages', kw['oldvalue'])
        flash('Your personal contacts were successfully updated!')
        redirect('.')


class UserAvailabilityController(BaseController):

    def _check_security(self):
        require_authenticated()

    @with_trailing_slash
    @expose('jinja:allura:templates/user_availability.html')
    def index(self, **kw):
        provider = plugin.AuthenticationProvider.get(request)
        menu = provider.account_navigation()
        return dict(menu=menu)

    @expose()
    @require_post()
    @validate(F.add_timeslot_form, error_handler=index)
    def add_timeslot(self, **kw):
        require_authenticated()
        c.user.add_multivalue_pref('availability',
                                   {'week_day': kw['weekday'], 'start_time': kw['starttime'],
                                    'end_time':  kw['endtime']})
        flash('Your availability timeslots were successfully updated!')
        redirect('.')

    @expose()
    @require_post()
    @validate(F.remove_timeslot_form, error_handler=index)
    def remove_timeslot(self, **kw):
        require_authenticated()
        c.user.remove_multivalue_pref('availability',
                                      {'week_day': kw['weekday'], 'start_time': kw['starttime'],
                                       'end_time':  kw['endtime']})
        flash('Your availability timeslots were successfully updated!')
        redirect('.')

    @expose()
    @require_post()
    @validate(F.add_inactive_period_form, error_handler=index)
    def add_inactive_period(self, **kw):
        require_authenticated()
        c.user.add_multivalue_pref('inactiveperiod',
                                   {'start_date': kw['startdate'], 'end_date': kw['enddate']})
        flash('Your inactivity periods were successfully updated!')
        redirect('.')

    @expose()
    @require_post()
    @validate(F.remove_inactive_period_form, error_handler=index)
    def remove_inactive_period(self, **kw):
        require_authenticated()
        c.user.remove_multivalue_pref('inactiveperiod',
                                      {'start_date': kw['startdate'], 'end_date': kw['enddate']})
        flash('Your availability timeslots were successfully updated!')
        redirect('.')


class SubscriptionsController(BaseController):
    """ Gives users the ability to manage subscriptions to tools. """

    def _check_security(self):
        require_authenticated()

    @with_trailing_slash
    @expose('jinja:allura:templates/user_subs.html')
    def index(self, **kw):
        """ The subscription selection page in user preferences.

        Builds up a list of dictionaries, each containing subscription
        information about a tool.
        """
        c.form = F.subscription_form
        c.revoke_access = F.oauth_revocation_form

        subscriptions = []
        mailboxes = list(M.Mailbox.query.find(
            dict(user_id=c.user._id, is_flash=False)))
        projects = {
            p._id: p for p in M.Project.query.find(dict(
                _id={'$in': [mb.project_id for mb in mailboxes]}))}
        app_index = {
            ac._id: ac for ac in M.AppConfig.query.find(dict(
                _id={'$in': [mb.app_config_id for mb in mailboxes]}))}

        # Add the tools that are already subscribed to by the user.
        for mb in mailboxes:
            project = projects.get(mb.project_id, None)
            app_config = app_index.get(mb.app_config_id, None)
            if project is None:
                mb.query.delete()
                continue
            if app_config is None:
                continue
            app = app_config.load()
            if not app.has_notifications:
                continue

            subscriptions.append(dict(
                subscription_id=mb._id,
                project_id=project._id,
                app_config_id=mb.app_config_id,
                project_name=project.name,
                tool=app_config.options['mount_label'],
                artifact_title=dict(
                    text='Everything' if mb.artifact_title == 'All artifacts' else mb.artifact_title,
                    href=mb.artifact_url),
                topic=mb.topic,
                type=mb.type,
                frequency=mb.frequency.unit,
                artifact=mb.artifact_index_id,
                subscribed=True))

        # Dictionary of all projects projects accessible based on a users credentials (user_roles).
        my_projects = {p._id: p for p in c.user.my_projects()}

        # Dictionary containing all tools (subscribed and un-subscribed).
        my_tools = M.AppConfig.query.find(dict(
            project_id={'$in': list(my_projects.keys())}))

        # Dictionary containing all the currently subscribed tools for a given user.
        my_tools_subscriptions = {
            mb.app_config_id: mb for mb in M.Mailbox.query.find(dict(
                user_id=c.user._id,
                project_id={'$in': list(projects.keys())},
                app_config_id={'$in': list(app_index.keys())},
                artifact_index_id=None))}

        # Add the remaining tools that are eligible for subscription.
        for tool in my_tools:
            if tool['_id'] in my_tools_subscriptions:
                continue  # We have already subscribed to this tool.
            app = tool.load()
            if not app.has_notifications:
                continue

            subscriptions.append(
                dict(tool_id=tool._id,
                     user_id=c.user._id,
                     project_id=tool.project_id,
                     project_name=my_projects[tool.project_id].name,
                     tool=tool.options['mount_label'],
                     artifact_title='Everything',
                     topic=None,
                     type=None,
                     frequency=None,
                     artifact=None))

        subscriptions.sort(key=lambda d: (d['project_name'], d['tool']))
        provider = plugin.AuthenticationProvider.get(request)
        menu = provider.account_navigation()
        return dict(
            subscriptions=subscriptions,
            menu=menu)

    @h.vardec
    @expose()
    @require_post()
    @validate(F.subscription_form, error_handler=index)
    def update_subscriptions(self, subscriptions=None, email_format=None, **kw):
        for s in subscriptions:
            if s['subscribed']:
                if s['tool_id']:
                    app_config = M.AppConfig.query.get(_id=bson.ObjectId(s['tool_id']))
                    if app_config and has_access(app_config, 'read'):
                        M.Mailbox.subscribe(
                            project_id=app_config.project_id,
                            app_config_id=app_config._id)
            else:
                mbox = s['subscription_id']
                if mbox is not None and mbox.user_id == c.user._id:
                    mbox.delete()
        if email_format:
            c.user.set_pref('email_format', email_format)

        redirect(six.ensure_text(request.referer or '/'))

    @expose()
    @require_post()
    def update_user_notifications(self, allow_umnotif=False):
        allow_notif = bool(allow_umnotif)
        c.user.set_pref('mention_notifications', allow_notif)
        if allow_notif:
            h.auditlog_user('User mention notifications are enabled')
        else:
            h.auditlog_user('User mention notifications are disabled')
        redirect(six.ensure_text(request.referer or '/'))


def _redirect_urls(kw: dict) -> list[str]:
    """The form marks these required, but a hand-crafted POST can omit the fields entirely,
    and an app with no redirect URLs isn't subject to callback validation.  So require one here too.
    """
    urls = [url for url in (kw.get(name) for name in REDIRECT_URL_FIELDS) if url]
    if not urls:
        flash('At least one Redirect URL is required', 'error')
        redirect('.')
    return urls


class OAuthController(BaseController):

    def _check_security(self):
        require_authenticated()

    @with_trailing_slash
    @expose('jinja:allura:templates/oauth_applications.html')
    def index(self, **kw):
        c.form = F.oauth_application_form
        c.form2 = F.oauth2_application_form

        consumer_tokens = M.OAuthConsumerToken.for_user(c.user)
        access_tokens: list[dict] = []  # simple dict format to work for both OAuth1 and OAuth2 tokens
        for oauth1_tok in M.OAuthAccessToken.for_user(c.user):
            access_tokens.append({
                'type': 1,
                'app': oauth1_tok.consumer_token,
                'is_bearer': oauth1_tok.is_bearer,
                'api_key': oauth1_tok.api_key,
                'last_access': oauth1_tok.last_access,
                '_id': oauth1_tok._id,
            })
        if asbool(config.get('auth.oauth2.enabled', False)):
            oauth2_client_apps = M.OAuth2ClientApp.for_user(c.user)
            for oauth2_tok in M.OAuth2AccessToken.query.find({'user_id': c.user._id}):
                access_tokens.append({
                    'type': 2,
                    'app': M.OAuth2ClientApp.query.get(client_id=oauth2_tok.client_id),
                    'is_bearer': oauth2_tok.is_bearer,
                    'api_key': oauth2_tok.access_token if oauth2_tok.is_bearer else None,
                    'last_access': oauth2_tok.last_access,
                    '_id': oauth2_tok._id,
                })

            # include auth codes too, but only if they're not already listed via an access/refresh token
            for oauth2_auth in M.OAuth2AuthorizationCode.query.find({'user_id': c.user._id}):
                client_app = M.OAuth2ClientApp.query.get(client_id=oauth2_auth.client_id)
                if client_app not in (app['app'] for app in access_tokens):
                    access_tokens.append({
                        'type': '2authcode',
                        'app': client_app,
                        'is_bearer': False,
                        'api_key': None,
                        'last_access': None,
                        '_id': oauth2_auth._id,
                    })
        else:
            oauth2_client_apps = []

        provider = plugin.AuthenticationProvider.get(request)
        return dict(
            menu=provider.account_navigation(),
            consumer_tokens=consumer_tokens,
            access_tokens=access_tokens,
            oauth2_client_apps=oauth2_client_apps,
        )

    @expose()
    @require_post()
    @validate(F.oauth_application_form, error_handler=index)
    def register(self, application_name=None, application_description=None, **kw):
        # the name validator skips this check when editing, so a crafted _id must not reach the unique index
        if M.OAuthConsumerToken.query.get(name=application_name, user_id=c.user._id):
            flash('That name is already taken, please choose another', 'error')
            redirect('.')
        M.OAuthConsumerToken(name=application_name,
                             description=application_description,
                             redirect_uris=_redirect_urls(kw))
        flash('OAuth Application registered')
        redirect('.')

    @expose()
    @require_post()
    @validate(F.oauth2_application_form, error_handler=index)
    def register2(self, application_name=None, application_description=None, **kw):
        if not asbool(config.get('auth.oauth2.enabled', False)):
            raise wexc.HTTPNotFound

        M.OAuth2ClientApp(name=application_name,
                          description=application_description,
                          redirect_uris=_redirect_urls(kw),
                          user_id=c.user._id)
        flash('OAuth2 Client registered')
        redirect('.')

    def _my_consumer_token(self, _id):
        try:
            app = M.OAuthConsumerToken.query.get(_id=bson.ObjectId(_id))
        except bson.errors.InvalidId:
            app = None
        if app is None or app.user_id != c.user._id:
            flash('Invalid app ID', 'error')
            redirect('.')
        return app

    def _my_client_app(self, client_id):
        client = M.OAuth2ClientApp.query.get(client_id=client_id)
        if client is None or client.user_id != c.user._id:
            flash('Invalid client ID', 'error')
            redirect('.')
        return client

    @expose('jinja:allura:templates/oauth_app_edit.html')
    def edit(self, _id=None):
        app = self._my_consumer_token(_id)
        return dict(form=F.oauth_application_edit_form, app_name=app.name, value=dict(
            _id=str(app._id),
            application_name=app.name,
            application_description=app.description,
            **dict(zip(REDIRECT_URL_FIELDS, app.redirect_uris)),
        ))

    @expose()
    @require_post()
    @validate(F.oauth_application_edit_form, error_handler=index)
    def update(self, _id=None, application_name=None, application_description=None, **kw):
        app = self._my_consumer_token(_id)
        app.name = application_name
        app.description = application_description
        app.redirect_uris = _redirect_urls(kw)
        flash('OAuth Application updated')
        redirect('.')

    @expose('jinja:allura:templates/oauth_app_edit.html')
    def edit2(self, client_id=None):
        if not asbool(config.get('auth.oauth2.enabled', False)):
            raise wexc.HTTPNotFound
        client = self._my_client_app(client_id)
        return dict(form=F.oauth2_application_edit_form, app_name=client.name, value=dict(
            client_id=client.client_id,
            application_name=client.name,
            application_description=client.description,
            **dict(zip(REDIRECT_URL_FIELDS, client.redirect_uris)),
        ))

    @expose()
    @require_post()
    @validate(F.oauth2_application_edit_form, error_handler=index)
    def update2(self, client_id=None, application_name=None, application_description=None, **kw):
        if not asbool(config.get('auth.oauth2.enabled', False)):
            raise wexc.HTTPNotFound
        client = self._my_client_app(client_id)
        client.name = application_name
        client.description = application_description
        client.redirect_uris = _redirect_urls(kw)
        flash('OAuth2 Client updated')
        redirect('.')

    @expose()
    @require_post()
    def deregister(self, _id=None):
        app = self._my_consumer_token(_id)
        M.OAuthRequestToken.query.remove({'consumer_token_id': app._id})
        M.OAuthAccessToken.query.remove({'consumer_token_id': app._id})
        app.delete()
        flash('Application deleted')
        redirect('.')

    def _check_perm_and_revoke_all2(self, client_id: str):
        """
        Revokes the authorization code and access tokens for a given client for all its users
        """
        if not asbool(config.get('auth.oauth2.enabled', False)):
            raise wexc.HTTPNotFound

        client = self._my_client_app(client_id)

        M.OAuth2AuthorizationCode.query.remove({'client_id': client_id})
        M.OAuth2AccessToken.query.remove({'client_id': client_id})
        return client

    @expose()
    @require_post()
    def deregister2(self, client_id):
        client = self._check_perm_and_revoke_all2(client_id)
        client.delete()
        flash('Client deleted and all access tokens revoked.')
        redirect('.')

    @expose()
    @require_post()
    def revoke_all_access_tokens2(self, client_id):
        self._check_perm_and_revoke_all2(client_id)
        flash('Access tokens revoked.')
        redirect('.')

    @expose()
    @require_post()
    def generate_access_token(self, _id):
        """
        Manually generate an OAuth access token for the given consumer.

        NB: Manually generated access tokens are bearer tokens, which are
        less secure (since they rely only on the token, which is transmitted
        with each request, unlike the access token secret).
        """
        consumer_token = self._my_consumer_token(_id)
        request_token = M.OAuthRequestToken(
            consumer_token_id=consumer_token._id,
            user_id=c.user._id,
            callback='manual',
            validation_pin=h.cryptographic_nonce(15),
            is_bearer=True,
        )
        M.OAuthAccessToken(
            consumer_token_id=consumer_token._id,
            request_token_id=c.user._id,
            user_id=request_token.user_id,
            is_bearer=True,
        )
        redirect('.')

    def _check_revoke_perm(self, access_token):
        if access_token is None:
            flash('Invalid token ID', 'error')
            redirect('.')
        if access_token.user_id != c.user._id:
            flash('Invalid token ID', 'error')
            redirect('.')

    @expose()
    @require_post()
    def generate_bearer_token(self, client_id):
        """
        Manually generates an OAuth2 access token without needing to go through the OAuth2 flow.
        """
        self._my_client_app(client_id)

        M.OAuth2AccessToken(
            client_id=client_id,
            user_id=c.user._id,
            access_token=h.cryptographic_nonce(20),
            is_bearer=True,
            expires_at=datetime.max
        )

        redirect('.')

    @expose()
    @require_post()
    def revoke_access_token(self, _id):
        access_token = M.OAuthAccessToken.query.get(_id=bson.ObjectId(_id))
        self._check_revoke_perm(access_token)
        access_token.delete()
        flash('Authorization revoked')
        redirect('.')

    @expose()
    @require_post()
    def revoke_access_token2(self, _id):
        if not asbool(config.get('auth.oauth2.enabled', False)):
            raise wexc.HTTPNotFound

        tok = M.OAuth2AccessToken.query.get(_id=bson.ObjectId(_id))
        self._check_revoke_perm(tok)
        # also any auth codes associated
        M.OAuth2AuthorizationCode.query.remove({'client_id': tok.client_id, 'user_id': c.user._id})
        tok.delete()
        flash('Authorization revoked')
        redirect('.')

    @expose()
    @require_post()
    def revoke_access_token2authcode(self, _id):
        if not asbool(config.get('auth.oauth2.enabled', False)):
            raise wexc.HTTPNotFound

        auth = M.OAuth2AuthorizationCode.query.get(_id=bson.ObjectId(_id))
        self._check_revoke_perm(auth)
        # also any access tokens associated
        M.OAuth2AccessToken.query.remove({'client_id': auth.client_id, 'user_id': c.user._id})
        auth.delete()
        flash('Authorization revoked')
        redirect('.')


class OAuth2AuthorizationController(BaseController):
    def _check_security(self):
        require_authenticated()

    @property
    def server(self):
        from allura.controllers.rest import oauth2_validator
        return oauthlib.oauth2.WebApplicationServer(oauth2_validator())

    @expose('jinja:allura:templates/oauth2_authorize.html')
    @without_trailing_slash
    def authorize(self, **kwargs):
        json_body = None
        if request.body:
            # We need to decode the request body and convert it to a dict because Turbogears creates it as bytes
            # and oauthlib will treat it as x-www-form-urlencoded format.
            decoded_body = str(request.body, 'utf-8')
            json_body = oauth2_json_params(decoded_body)

        server = self.server
        try:
            scopes, credentials = server.validate_authorization_request(
                uri=request.url, http_method=request.method, headers=request.headers, body=json_body)
        except FatalClientError as e:
            _bad_authorization_request(e)
        except OAuth2Error as e:
            # the client and redirect URI are valid by now, so the error goes back to the client (RFC 6749 4.1.2.1)
            if not e.redirect_uri:
                _bad_authorization_request(e)
            redirect(e.in_uri(e.redirect_uri))

        client_id = request.params.get('client_id')
        client = M.OAuth2ClientApp.query.get(client_id=client_id)

        # The credentials object has a request object that it's too big to be serialized,
        # so we remove it because we don't need it for the rest of the authorization workflow
        del credentials['request']

        # only what do_authorize will actually grant
        scopes = [s for s in scopes or [] if s in oauth2_grantable_scopes(client)]
        validator = server.auth_grant.request_validator
        redirect_uri = credentials['redirect_uri']
        return dict(client=client, credentials=json.dumps(credentials), scopes=scopes,
                    scope_labels={s: validator.scope_label(s) for s in scopes},
                    redirect_host=utils.display_host(redirect_uri),
                    # a metadata document's host is verified, unlike the name a client gives itself
                    client_host=utils.display_host(client.client_id) if client.registration == 'cimd' else None,
                    loopback_only=oauth2_clients.is_loopback(redirect_uri))

    @expose()
    @require_post()
    def do_authorize(self, yes=None, no=None):
        client_id = request.params['client_id']
        client = M.OAuth2ClientApp.query.get(client_id=client_id)
        # values like state may be null
        credentials = oauth2_json_params(request.params['credentials'], allow_none=True)

        if no:
            # tell the client (RFC 6749 4.1.2.1), but only at one of its own URIs: this was posted back from the form
            redirect_uri = credentials.get('redirect_uri') or ''
            if not self.server.auth_grant.request_validator.validate_redirect_uri(client_id, redirect_uri, request):
                _bad_authorization_request(InvalidRedirectURIError())
            redirect(AccessDeniedError(state=credentials.get('state')).in_uri(redirect_uri))

        # posted back from the consent form, so only what the client may have.  A scoped token is confined to
        # the protected resources, so a client without scopes must never end up with one
        allowed = oauth2_grantable_scopes(client)
        scopes = [s for s in (request.params.get('scopes') or '').split() if s in allowed]
        if client.public and not scopes:
            # an unscoped token works across the whole API, too much for an app that keeps it in a browser
            request.environ['tg.status_code_redirect'] = True
            raise wexc.HTTPBadRequest(f'{client.name} has no scope to grant.')

        try:
            headers, body, status = self.server.create_authorization_response(
                uri=request.url, http_method=request.method, body=request.body, headers=request.headers,
                scopes=scopes, credentials=credentials)
        except FatalClientError as e:
            _bad_authorization_request(e)

        response.status_int = status
        response.headers.update(headers)
        return body


def _bad_authorization_request(error: OAuth2Error):
    # never redirect: the client or its redirect URI is what failed validation
    request.environ['tg.status_code_redirect'] = True
    raise wexc.HTTPBadRequest(error.description or error.error)


class DisableAccountController(BaseController):

    def _check_security(self):
        require_authenticated()

    @with_trailing_slash
    @expose('jinja:allura:templates/user_disable_account.html')
    def index(self, **kw):
        provider = plugin.AuthenticationProvider.get(request)
        menu = provider.account_navigation()
        own_user_project = c.user.private_project()
        my_projects = [
            p for p in c.user.my_projects_by_role_name('Admin')
            if p != own_user_project
        ]
        return {
            'menu': menu,
            'my_projects': my_projects,
            'form': F.disable_account_form,
        }

    @expose()
    @require_post()
    @validate(F.disable_account_form, error_handler=index)
    def do_disable(self, password):
        provider = plugin.AuthenticationProvider.get(request)
        provider.disable_user(c.user)
        flash('Your account was successfully disabled!')
        redirect('/')
