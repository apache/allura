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

from ming.odm import session

from allura import model as M
from allura.scripts.backfill_email_domains import BackfillEmailDomains
from alluratest.controller import setup_basic_test, setup_global_objects


def run_backfill(*args):
    options = BackfillEmailDomains.parser().parse_args(list(args))
    BackfillEmailDomains.execute(options)


def raw_doc(addr):
    return M.main_doc_session.db.email_address.find_one({'_id': addr._id})


class TestBackfillEmailDomains:

    def setup_method(self):
        setup_basic_test()
        setup_global_objects()
        self.addr = M.EmailAddress.create('bf-one@backfill-test.example')
        self.other = M.EmailAddress.create('bf-two@backfill-test.example')
        self.no_at = M.EmailAddress(email='no-at-sign')
        for addr in (self.addr, self.other, self.no_at):
            session(addr).flush(addr)
            # make the doc look as if it was written before domains_encrypted existed
            M.main_doc_session.db.email_address.update_one({'_id': addr._id}, {'$unset': {'domains_encrypted': ''}})

    def test_dry_run_writes_nothing(self):
        run_backfill('--dry-run')
        assert 'domains_encrypted' not in raw_doc(self.addr)
        assert 'domains_encrypted' not in raw_doc(self.other)

    def test_fills_missing_domains_and_skips_filled_docs(self):
        run_backfill()
        assert [M.EmailAddress.decr(d) for d in raw_doc(self.addr)['domains_encrypted']] == [
            'backfill-test.example', 'example']
        assert not raw_doc(self.no_at).get('domains_encrypted')  # no @, so nothing is written

        # a doc that already has domains is left alone, even if they differ from its address
        M.main_doc_session.db.email_address.update_one(
            {'_id': self.addr._id}, {'$set': {'domains_encrypted': [M.EmailAddress.encr('kept.example')]}})
        run_backfill()
        assert [M.EmailAddress.decr(d) for d in raw_doc(self.addr)['domains_encrypted']] == ['kept.example']
        assert [M.EmailAddress.decr(d) for d in raw_doc(self.other)['domains_encrypted']] == [
            'backfill-test.example', 'example']
