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

"""Create or update a public OAuth2 client: an app that can't keep a secret, like one that runs in the browser, so it
signs users in with the authorization code flow and PKCE.  It has no owner, and may be granted scopes from
`auth.oauth2.scopes_private`.  Running it again with new values replaces the client's redirect URIs and scopes.

    paster script production.ini ../Allura/allura/scripts/oauth2_public_client.py -- \\
        --client-id my-dashboard --name 'My Dashboard' \\
        --redirect-uri https://example.com/dashboard --scope dashboard:read
"""

import argparse
import logging

from ming.odm import ThreadLocalODMSession

from allura import model as M
from allura.controllers.auth import oauth2_valid_scopes
from allura.lib import helpers as h
from allura.lib.oauth2_clients import https_or_loopback, is_cimd_client_id
from allura.scripts import ScriptTask

log = logging.getLogger(__name__)


class OAuth2PublicClient(ScriptTask):

    @classmethod
    def parser(cls):
        parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
        parser.add_argument('--client-id', required=True)
        parser.add_argument('--name', required=True, help='shown on the consent page')
        parser.add_argument('--redirect-uri', dest='redirect_uris', action='append', required=True,
                            help='exact https URL; repeat for each')
        parser.add_argument('--scope', dest='scopes', action='append', required=True,
                            help='from auth.oauth2.scopes_private or scopes_supported; repeat for each')
        return parser

    @classmethod
    def execute(cls, options):
        if is_cimd_client_id(options.client_id):
            raise ValueError('a client_id that is an https URL is taken for a Client ID Metadata Document')
        for uri in options.redirect_uris:
            if not https_or_loopback(uri):
                raise ValueError(f'{uri} must be https, or http on a loopback address')
        valid = oauth2_valid_scopes()
        unknown = [s for s in options.scopes if s not in valid]
        if unknown:
            raise ValueError(f'{unknown} not in auth.oauth2.scopes_private or scopes_supported ({valid})')

        client = M.OAuth2ClientApp.query.get(client_id=options.client_id)
        if client and not client.public:
            raise ValueError(f'{client} exists and was not created by this script')
        if not client:
            client = M.OAuth2ClientApp(client_id=options.client_id, client_secret=h.cryptographic_nonce(),
                                       user_id=None, public=True)
        client.name = options.name
        client.redirect_uris = options.redirect_uris
        client.scopes = options.scopes
        ThreadLocalODMSession.flush_all()
        log.info('public oauth2 client %s: redirect_uris=%s scopes=%s', client.client_id,
                 list(client.redirect_uris), list(client.scopes))
        return client


def get_parser():
    return OAuth2PublicClient.parser()


if __name__ == '__main__':
    OAuth2PublicClient.main()
