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

import pytest

from allura.lib import search_tokens as st
from allura.lib.search_tokens import SearchInputError


# Shared with sfpy: sfpy's display_name_words test uses this same table.
DISPLAY_NAME_WORD_CASES = [
    (None, []),
    ('', []),
    ('Jane Doe', ['jane', 'doe']),
    ("Jane O'Doe-Smith", ['jane', 'o', 'doe', 'smith']),
    ('José Núñez', ['josé', 'núñez']),
    ('Ｊａｎｅ', ['jane']),
    ('Straße', ['strasse']),
    ('山田 太郎', ['山田', '太郎']),
    ('Иван Петров', ['иван', 'петров']),
    ('Jane jane JANE', ['jane']),
]


@pytest.mark.parametrize('name, expected', DISPLAY_NAME_WORD_CASES)
def test_display_name_words(name, expected):
    assert st.display_name_words(name) == expected


@pytest.mark.parametrize('domain, expected', [
    (None, []),
    ('', []),
    ('mail.foo.tw', ['mail.foo.tw', 'foo.tw', 'tw']),
    ('  @Foo.TW. ', ['foo.tw', 'tw']),
    ('.Example.com', ['example.com', 'com']),
    ('bücher.de', ['xn--bcher-kva.de', 'de']),  # IDN is ASCII (punycode) after encoding
    ('a..b', ['a.b', 'b']),  # empty labels are skipped
])
def test_domain_suffixes(domain, expected):
    assert st.domain_suffixes(domain) == expected


@pytest.mark.parametrize('addr, expected', [
    (None, None),
    ('', None),
    ('no-at-sign', None),
    ('Jane.Doe@Example.COM', 'jane.doe@example.com'),
    ('Name <Jane@Example.com>', 'jane@example.com'),
])
def test_email_search_value(addr, expected):
    assert st.email_search_value(addr) == expected


@pytest.mark.parametrize('name, expected', [
    (None, None),
    ('', None),
    ('   ', None),
    ('JDoe', 'jdoe'),
    ('  jane.doe+work ', 'jane.doe+work'),
])
def test_username_search_value(name, expected):
    assert st.username_search_value(name) == expected


@pytest.mark.parametrize('addr, expected', [
    (None, None),
    ('', None),
    ('no-at-sign', None),
    ('@example.com', None),  # no local part
    ('Jane.Doe@Example.COM', 'jane.doe'),
    ('Name <Jane@Example.com>', 'jane'),
    ('jane.doe+work@example.com', 'jane.doe+work'),
])
def test_email_local_part(addr, expected):
    assert st.email_local_part(addr) == expected


def test_email_domain_suffixes():
    assert st.email_domain_suffixes('Jane@Mail.Foo.tw') == ['mail.foo.tw', 'foo.tw', 'tw']
    assert st.email_domain_suffixes('no-at-sign') == []


@pytest.mark.parametrize('ip, expected', [
    ('203.0.113.5', '203.0.113.5'),
    (' 2001:DB8::1 ', '2001:db8::1'),
    ('::ffff:192.0.2.1', '192.0.2.1'),  # IPv4-mapped IPv6 becomes IPv4
    ('not-an-ip', 'not-an-ip'),  # index time falls back, so indexing never fails
    ('', None),
    (None, None),
])
def test_ip_search_value_index(ip, expected):
    assert st.ip_search_value(ip) == expected


@pytest.mark.parametrize('ip', ['not-an-ip', '203.0.113.*', '', None])
def test_ip_search_value_strict_rejects_bad_input(ip):
    with pytest.raises(SearchInputError):
        st.ip_search_value(ip, strict=True)


@pytest.mark.parametrize('q, tokenizer', [
    ('jane*', st.display_name_query_tokens),
    ('jane?', st.display_name_query_tokens),
    ('   ', st.display_name_query_tokens),
    ('no-at-sign', st.email_query_tokens),
    ('user*@example.com', st.email_query_tokens),
    ('@', st.domain_query_tokens),
    ('exa*mple.com', st.domain_query_tokens),
    ('user@example.com', st.domain_query_tokens),  # a domain only, not an address
    ('203.0.113.*', st.ip_query_tokens),
    ('jdo*', st.username_query_tokens),
    ('   ', st.username_query_tokens),
    ('jane.doe@example.com', st.email_local_part_query_tokens),  # a local part only
    ('jane?', st.email_local_part_query_tokens),
    ('  ', st.email_local_part_query_tokens),
])
def test_query_tokens_reject_input_that_is_not_exact(q, tokenizer):
    # model is not used before the input is rejected, so None is fine here
    with pytest.raises(SearchInputError):
        tokenizer(None, q)
