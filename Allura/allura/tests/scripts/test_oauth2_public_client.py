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
from ming.odm import ThreadLocalODMSession
from tg import config

from alluratest.controller import setup_basic_test
from allura import model as M
from allura.scripts.oauth2_public_client import OAuth2PublicClient


def run(*args):
    return OAuth2PublicClient.execute(OAuth2PublicClient.parser().parse_args(list(args)))


class TestOAuth2PublicClient:

    def setup_method(self):
        setup_basic_test()

    @pytest.fixture(autouse=True)
    def oauth2_config(self):
        with mock.patch.dict(config, {'auth.oauth2.scopes_private': 'dash other'}):
            yield

    def test_create_then_update(self):
        client = run('--client-id', 'dash1', '--name', 'Dash', '--redirect-uri', 'https://a.example/d',
                     '--scope', 'dash')
        assert (client.public, client.registration, client.user_id, client.scopes) == (True, None, None, ['dash'])
        assert client.is_public
        secret = client.client_secret

        run('--client-id', 'dash1', '--name', 'Dash 2', '--redirect-uri', 'https://b.example/d',
            '--redirect-uri', 'https://c.example/d', '--scope', 'dash', '--scope', 'other')
        ThreadLocalODMSession.close_all()
        client = M.OAuth2ClientApp.query.get(client_id='dash1')
        assert client.name == 'Dash 2'
        assert client.redirect_uris == ['https://b.example/d', 'https://c.example/d']
        assert client.scopes == ['dash', 'other']
        assert client.client_secret == secret
        assert M.OAuth2ClientApp.query.find(dict(client_id='dash1')).count() == 1

    @pytest.mark.parametrize('args', [
        ['--client-id', 'dash1', '--redirect-uri', 'http://a.example/d', '--scope', 'dash'],
        ['--client-id', 'dash1', '--redirect-uri', 'https://a.example/d', '--scope', 'read'],
        ['--client-id', 'https://a.example/client.json', '--redirect-uri', 'https://a.example/d', '--scope', 'dash'],
    ])
    def test_refused(self, args):
        with pytest.raises(ValueError):
            run('--name', 'Dash', *args)
        assert M.OAuth2ClientApp.query.find().count() == 0

    @pytest.mark.parametrize('registration', ['dcr', None])
    def test_will_not_take_over_another_client(self, registration):
        M.OAuth2ClientApp(client_id='dash1', name='theirs', user_id=None, registration=registration)
        M.OAuth2ClientApp.query.session.flush()
        with pytest.raises(ValueError):
            run('--client-id', 'dash1', '--name', 'Dash', '--redirect-uri', 'https://a.example/d', '--scope', 'dash')
        assert M.OAuth2ClientApp.query.get(client_id='dash1').name == 'theirs'
