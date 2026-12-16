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

"""Encrypted search tokens for user documents in Solr (SF-11256).

A token is standard base64 of ``Model.encr(value)``. Encryption is deterministic,
so equal values give equal tokens and Solr can do exact matches on them without
holding the plaintext. Each ``*_enc_ss`` field is a ``strings`` field, so
queries use exact, case-sensitive matches on the tokens.

The ``*_words``/``*_value``/``*_suffixes`` helpers are pure and return plaintext.
``solr_tokens`` does the encryption. The ``*_query_tokens`` functions turn an
admin's search input into tokens, and raise ``SearchInputError`` when the input
can't be searched exactly.
"""

import base64
import ipaddress
import re
import unicodedata

from bson import Binary

# BSON subtype of encrypted values; pymongo's decrypt checks for it
_ENCRYPTED_SUBTYPE = 6

_WORD_RE = re.compile(r'\w+')


# sfpy mirrors display_name_words() exactly, and uses the same test table
# (DISPLAY_NAME_WORD_CASES in allura/tests/unit/test_search_tokens.py).
def display_name_words(name: str | None) -> list[str]:
    if not name:
        return []
    words = _WORD_RE.findall(unicodedata.normalize('NFKC', name).casefold())
    return list(dict.fromkeys(words))  # dedupe, keep order


class SearchInputError(ValueError):
    """The admin's search input can't be searched exactly. The message is shown to them."""


_EXACT_ONLY = 'Matches are exact: do not use * or ?.'
_EMAIL_HINT = f'Type a full email address, for example name@example.com. {_EXACT_ONLY}'
_DOMAIN_HINT = f'Type a domain, for example example.com. {_EXACT_ONLY}'
_IP_HINT = f'Type a complete IP address, for example 203.0.113.5 or 2001:db8::1. {_EXACT_ONLY}'
_NAME_HINT = f'Type the words of a display name, for example Jane Doe. {_EXACT_ONLY}'
_USERNAME_HINT = f'Type a whole username, for example jdoe. {_EXACT_ONLY}'
_LOCAL_PART_HINT = f'Type the part of an address before the @, for example jane.doe. {_EXACT_ONLY}'
_LOCAL_PART_AT_HINT = 'Type only the part before the @. To search a whole address, choose "email (exact)".'
BAD_LINK_MESSAGE = 'This search link is not valid. Enter the search again.'


def email_search_value(addr: str | None) -> str | None:
    """Canonical lowercase form of an address, or None if it isn't an address."""
    from allura.model.auth import EmailAddress  # lazy: auth imports this module

    if not addr:
        return None
    value = EmailAddress.canonical(addr)
    if not value:
        return None
    value = value.lower()
    return value or None


def domain_suffixes(domain: str | None) -> list[str]:
    """All suffixes of a domain, longest first: mail.foo.tw -> mail.foo.tw, foo.tw, tw."""
    if not domain:
        return []
    d = domain.strip().lower()
    d = d.lstrip('@.').rstrip('.')
    try:
        d = d.encode('idna').decode('ascii')
    except UnicodeError:
        pass  # keep the lowercased form
    labels = [label for label in d.split('.') if label]
    return ['.'.join(labels[i:]) for i in range(len(labels))]


def email_domain_suffixes(addr: str | None) -> list[str]:
    value = email_search_value(addr)
    if not value:
        return []
    return domain_suffixes(value.rsplit('@', 1)[1])


def username_search_value(name: str | None) -> str | None:
    """Stripped, lowercased username, or None if empty. Usernames are stored lowercase."""
    value = (name or '').strip().lower()
    return value or None


def email_local_part(addr: str | None) -> str | None:
    """The part of an address before the last @, canonicalized. None if there's no @."""
    value = email_search_value(addr)
    if not value:
        return None
    return value.rsplit('@', 1)[0] or None


def ip_search_value(ip: str | None, strict: bool = False) -> str | None:
    """Compressed form of an IP. IPv4-mapped IPv6 becomes IPv4.

    With ``strict=False`` (indexing), an unparseable value falls back to the
    stripped, lowercased string, so indexing never fails. With ``strict=True``
    (search input), it raises SearchInputError.
    """
    text = (ip or '').strip()
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        if strict:
            raise SearchInputError(_IP_HINT)
        return text.lower() or None
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return str(addr)


def solr_tokens(model, values) -> list[str]:
    """Standard base64 of ``model.encr(v)`` for each truthy value, deduplicated, order kept."""
    tokens = {}
    for v in values:
        if v:
            tokens[base64.b64encode(model.encr(v)).decode('ascii')] = None
    return list(tokens)


# --- search input -> tokens -------------------------------------------------

def _reject_wildcards(q: str, hint: str) -> None:
    if '*' in q or '?' in q:
        raise SearchInputError(hint)


def domain_query_tokens(model, q: str) -> list[str]:
    """Token for the domain the admin typed. Matches any doc that has it as a suffix."""
    _reject_wildcards(q, _DOMAIN_HINT)
    suffixes = domain_suffixes(q)
    if not suffixes or '@' in suffixes[0] or re.search(r'\s', suffixes[0]):
        raise SearchInputError(_DOMAIN_HINT)
    return solr_tokens(model, suffixes[:1])


def email_query_tokens(model, q: str) -> list[str]:
    _reject_wildcards(q, _EMAIL_HINT)
    value = email_search_value(q)
    if not value:
        raise SearchInputError(_EMAIL_HINT)
    return solr_tokens(model, [value])


def ip_query_tokens(model, q: str) -> list[str]:
    _reject_wildcards(q, _IP_HINT)
    return solr_tokens(model, [ip_search_value(q, strict=True)])


def username_query_tokens(model, q: str) -> list[str]:
    _reject_wildcards(q, _USERNAME_HINT)
    value = username_search_value(q)
    if not value:
        raise SearchInputError(_USERNAME_HINT)
    return solr_tokens(model, [value])


def email_local_part_query_tokens(model, q: str) -> list[str]:
    """Token for the part of an address before the @. The full address has its own field."""
    _reject_wildcards(q, _LOCAL_PART_HINT)
    if '@' in q:
        raise SearchInputError(_LOCAL_PART_AT_HINT)
    value = (q or '').strip().lower()  # same normalization as email_local_part at index time
    if not value:
        raise SearchInputError(_LOCAL_PART_HINT)
    return solr_tokens(model, [value])


def display_name_query_tokens(model, q: str) -> list[str]:
    _reject_wildcards(q, _NAME_HINT)
    words = display_name_words(q)
    if not words:
        raise SearchInputError(_NAME_HINT)
    return solr_tokens(model, words)


# --- search link tokens (qe) --------------------------------------------------

def encode_query(model, q: str) -> str:
    """URL-safe token that carries the admin's query, so the search value stays out of URLs."""
    return base64.urlsafe_b64encode(model.encr(q)).decode('ascii')


def decode_query(model, qe: str) -> str:
    try:
        q = model.decr(Binary(base64.urlsafe_b64decode(qe.encode('ascii')), _ENCRYPTED_SUBTYPE))
    except Exception as e:  # bad base64, or bytes that don't decrypt: any of them means a bad link
        raise SearchInputError(BAD_LINK_MESSAGE) from e
    if not q:
        raise SearchInputError(BAD_LINK_MESSAGE)
    return q
