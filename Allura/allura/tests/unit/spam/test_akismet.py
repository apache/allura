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


import mock
import pytest
import six.moves.urllib.request
import six.moves.urllib.parse
import six.moves.urllib.error
from datetime import datetime

from bson import ObjectId

from allura.lib.spam.akismetfilter import AKISMET_AVAILABLE, AkismetSpamFilter

try:
    from akismet import AkismetError, RequestError
except ImportError:
    pass


@pytest.mark.skipif(not AKISMET_AVAILABLE, reason="Akismet not available")
class TestAkismet:

    @mock.patch('allura.lib.spam.akismetfilter.akismet')
    def setup_method(self, method, akismet_lib):
        from akismet import CheckResponse

        self.akismet = AkismetSpamFilter({'spam.key': 'example', 'base_url': 'http://localhost/'})

        def side_effect(*args, **kw):
            # side effect to test that data being sent to
            # akismet can be successfully urlencoded
            six.moves.urllib.parse.urlencode(kw.get('data', {}))
            return CheckResponse.HAM  # relevant to comment_check()

        self.akismet.service.comment_check = mock.Mock(side_effect=side_effect)
        self.akismet.service.submit_spam = mock.Mock(side_effect=side_effect)
        self.akismet.service.submit_ham = mock.Mock(side_effect=side_effect)
        self.fake_artifact = mock.Mock(**{
            'main_url.return_value': '/artifact-url',
            'project_id': ObjectId(),
            'ref': None,
            'timestamp': datetime(2019, 5, 17),
            'primary.return_value': mock.Mock(
                mod_date=datetime(2019, 5, 17, 0, 5, 1)
            ),
            'get_version.return_value': mock.Mock(
                author=mock.Mock(
                    logged_ip='33.4.5.66',
                )
            ),
        })
        self.fake_user = mock.Mock(display_name='Søme User',
                                   email_addresses=['user@domain'],
                                   _id=ObjectId())
        self.fake_headers = dict(
            USER_AGENT='some browser',
            REFERER='some url')
        self.content = 'spåm text'
        self.expected_data = dict(
            comment_content=self.content,
            comment_type='comment',
            user_ip='some ip',
            user_agent='some browser',
            referrer='some url')

    @mock.patch('allura.lib.spam.akismetfilter.log')
    @mock.patch('allura.lib.spam.akismetfilter.akismet')
    def test_invalid_key(self, akismet_lib, log):
        akismet_lib.SyncClient.return_value.verify_key.return_value = False
        AkismetSpamFilter({'spam.key': 'bad', 'base_url': 'http://localhost/'})
        assert log.error.called

    @mock.patch('allura.lib.spam.akismetfilter.log')
    @mock.patch('allura.lib.spam.akismetfilter.akismet')
    def test_verify_key_timeout(self, akismet_lib, log):
        akismet_lib.AkismetError = AkismetError
        akismet_lib.SyncClient.return_value.verify_key.side_effect = RequestError('Akismet timed out.')
        AkismetSpamFilter({'spam.key': 'example', 'base_url': 'http://localhost/'})
        assert log.exception.called

    @mock.patch('allura.lib.spam.akismetfilter.c')
    @mock.patch('allura.lib.spam.akismetfilter.request')
    def test_check(self, request, c):
        request.headers = self.fake_headers
        request.remote_addr = 'some ip'
        c.user = None
        self.akismet.service.comment_check.side_effect({'side_effect': ''})
        self.akismet.check(self.content)
        self.akismet.service.comment_check.assert_called_once_with(**self.expected_data)

    @mock.patch('allura.lib.spam.akismetfilter.c')
    @mock.patch('allura.lib.spam.akismetfilter.request')
    def test_check_with_explicit_content_type(self, request, c):
        request.headers = self.fake_headers
        request.remote_addr = 'some ip'
        c.user = None
        self.akismet.check(self.content, content_type='some content type')
        self.expected_data['comment_type'] = 'some content type'
        self.akismet.service.comment_check.assert_called_once_with(**self.expected_data)

    @mock.patch('allura.lib.spam.akismetfilter.c')
    @mock.patch('allura.lib.spam.akismetfilter.request')
    def test_check_with_artifact(self, request, c):
        request.headers = self.fake_headers
        request.remote_addr = 'some ip'
        c.user = None
        self.akismet.check(self.content, artifact=self.fake_artifact)
        expected_data = self.expected_data
        expected_data['permalink'] = 'http://localhost/artifact-url'
        expected_data['comment_date_gmt'] = '2019-05-17T00:00:00'
        expected_data['comment_post_modified_gmt'] = '2019-05-17T00:05:01'
        self.akismet.service.comment_check.assert_called_once_with(**expected_data)

    @mock.patch('allura.lib.spam.akismetfilter.c')
    @mock.patch('allura.lib.spam.akismetfilter.request')
    def test_check_with_user(self, request, c):
        request.headers = self.fake_headers
        request.remote_addr = 'some ip'
        c.user = None
        self.akismet.check(self.content, user=self.fake_user)
        expected_data = self.expected_data
        expected_data.update(comment_author='Søme User',
                             comment_author_email='user@domain')
        self.akismet.service.comment_check.assert_called_once_with(**expected_data)

    @mock.patch('allura.lib.spam.akismetfilter.c')
    @mock.patch('allura.lib.spam.akismetfilter.request')
    def test_check_with_implicit_user(self, request, c):
        request.headers = self.fake_headers
        request.remote_addr = 'some ip'
        c.user = self.fake_user
        self.akismet.check(self.content)
        expected_data = self.expected_data
        expected_data.update(comment_author='Søme User',
                             comment_author_email='user@domain')
        self.akismet.service.comment_check.assert_called_once_with(**expected_data)

    @mock.patch('allura.lib.spam.akismetfilter.c')
    def test_submit_spam(self, c):
        c.user = None

        self.akismet.submit_spam(self.content)

        # no IP addr, UA, etc, since this isn't the original request
        expected_data = dict(comment_content='spåm text',
                             comment_type='comment',
                             user_ip=None,
                             user_agent=None,
                             )
        self.akismet.service.submit_spam.assert_called_once_with(**expected_data)

    @mock.patch('allura.lib.spam.akismetfilter.c')
    def test_submit_ham(self, c):
        c.user = None

        self.akismet.submit_ham(self.content)

        # no IP addr, UA, etc, since this isn't the original request
        expected_data = dict(comment_content='spåm text',
                             comment_type='comment',
                             user_ip=None,
                             user_agent=None,
                             )
        self.akismet.service.submit_ham.assert_called_once_with(**expected_data)

    @pytest.mark.parametrize('debug', ['true', 'false'])
    @mock.patch('allura.lib.spam.akismetfilter.request', mock.Mock(headers={}, remote_addr='some ip'))
    @mock.patch('allura.lib.spam.akismetfilter.c', mock.Mock(user=None))
    @mock.patch('allura.lib.spam.akismetfilter.AkismetWithoutStartupVerify')
    def test_debug_sends_is_test(self, service_cls, debug):
        akismet = AkismetSpamFilter({'spam.key': 'example', 'base_url': 'http://localhost/', 'debug': debug})
        akismet.check(self.content)
        akismet.submit_spam(self.content)
        akismet.submit_ham(self.content)
        service = service_cls.return_value
        for method in (service.comment_check, service.submit_spam, service.submit_ham):
            assert method.call_args.kwargs.get('is_test') == (1 if debug == 'true' else None)

    @mock.patch('allura.lib.spam.akismetfilter.c')
    def test_submit_ham_with_artifact(self, c):
        c.user = None

        self.akismet.submit_ham(self.content, artifact=self.fake_artifact)

        expected_data = dict(comment_content='spåm text',
                             comment_type='comment',
                             user_ip='33.4.5.66',
                             user_agent=None,
                             permalink='http://localhost/artifact-url',
                             comment_date_gmt='2019-05-17T00:00:00',
                             comment_post_modified_gmt='2019-05-17T00:05:01',
                             )
        self.akismet.service.submit_ham.assert_called_once_with(**expected_data)
