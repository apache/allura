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

"""Fill ``domains_encrypted`` on existing email_address docs (SF-11256).

Docs written before EmailAddress kept this field have no domains. The script
decrypts each address and writes its encrypted domain suffixes with raw pymongo.
It only touches docs whose domains are missing or empty, so it is safe to run
again. It logs counts and _ids only, never an address or a domain.
"""

import argparse
import logging
from collections import Counter

from pymongo import UpdateOne

from allura import model as M
from allura.lib import search_tokens
from allura.scripts import ScriptTask


log = logging.getLogger(__name__)


class BackfillEmailDomains(ScriptTask):

    @classmethod
    def execute(cls, options):
        coll = M.main_doc_session.db.email_address
        stats = Counter()
        last_id = None
        while True:
            batch_size = options.batch_size
            if options.limit:
                batch_size = min(batch_size, options.limit - stats['scanned'])
                if batch_size <= 0:
                    break
            query = {'email_encrypted': {'$ne': None}}
            if last_id is not None:
                query['_id'] = {'$gt': last_id}
            docs = list(coll.find(query, {'email_encrypted': 1, 'domains_encrypted': 1})
                        .sort('_id', 1).limit(batch_size))
            if not docs:
                break
            ops = []
            for doc in docs:
                stats['scanned'] += 1
                if doc.get('domains_encrypted'):
                    stats['already_set'] += 1
                    continue
                try:
                    suffixes = search_tokens.email_domain_suffixes(M.EmailAddress.decr(doc['email_encrypted']))
                except Exception:
                    log.exception('Could not decrypt email_address %s', doc['_id'])
                    stats['errors'] += 1
                    continue
                if not suffixes:
                    stats['no_domain'] += 1  # no @ in the address, so there is nothing to store
                    continue
                stats['updated'] += 1
                ops.append(UpdateOne({'_id': doc['_id']}, {'$set': {
                    'domains_encrypted': [M.EmailAddress.encr(s) for s in suffixes]}}))
            if ops and not options.dry_run:
                coll.bulk_write(ops, ordered=False)
            last_id = docs[-1]['_id']
        verb = 'would be updated' if options.dry_run else 'updated'
        summary = 'scanned %s, %s %s, already set %s, no domain (no @) %s, errors %s' % (
            stats['scanned'], stats['updated'], verb, stats['already_set'], stats['no_domain'], stats['errors'])
        log.info(summary)
        print(summary)  # allurapaste doesn't show INFO logs, so print the counts too

    @classmethod
    def parser(cls):
        parser = argparse.ArgumentParser(description='Fill domains_encrypted on email_address docs')
        parser.add_argument('--dry-run', action='store_true', dest='dry_run', default=False,
                            help='Count what would be updated, but write nothing.')
        parser.add_argument('--limit', type=int, default=0,
                            help='Stop after scanning this many docs (0 = no limit).')
        parser.add_argument('--batch-size', type=int, dest='batch_size', default=1000,
                            help='Docs read and written per batch (default 1000).')
        return parser


def get_parser():
    return BackfillEmailDomains.parser()


if __name__ == '__main__':
    BackfillEmailDomains.main()
