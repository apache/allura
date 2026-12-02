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

import base64
import importlib
import sys
from collections.abc import Iterable, Mapping, MutableMapping
from contextlib import contextmanager
import time
import hashlib
import binascii
import logging.handlers
import os.path
import datetime
import random
import mimetypes
import re
import unicodedata
from pathlib import Path
from typing import TypeVar
import magic
from itertools import groupby
import operator as op
import ming
from urllib.parse import urlparse, quote
import six.moves.urllib.request
import six.moves.urllib.parse
import six.moves.urllib.error
import socket

import tg
import emoji
import json
from collections import OrderedDict

from bs4 import BeautifulSoup
import idna
from tg import redirect, app_globals as g
from tg.decorators import before_validate
from tg.controllers.util import etag_cache
from paste.deploy.converters import asbool, asint, aslist
from markupsafe import Markup
from webob import exc
from pygments.formatters import HtmlFormatter
from setproctitle import getproctitle
import html5lib.filters.sanitizer
from ew import jinja2_ew as ew
from ming.datastore import engine_key
from ming.utils import LazyProperty
from ming.odm.odmsession import ODMCursor
from ming.odm import session
import six


T = TypeVar('T')


MARKDOWN_EXTENSIONS = ['.markdown', '.mdown', '.mkdn', '.mkd', '.md']


def clean_ming_config(config):
    # delete replicaSet=''
    for key in list(config.keys()):
        if '.replicaSet' in key and not config[key]:
            del config[key]
        elif 'mongo_host' in key and 'replicaSet=&' in config[key]:
            config[key] = config[key].replace('replicaSet=&', '')
    return config


def check_ming_config(config: dict):
    if 'pytest' in sys.modules:
        return
    for ming_group in ['main', 'project', 'task']:
        key = config.get(f'ming.{ming_group}.encryption.kms_providers.local.key')
        if not key:
            raise ValueError('MongoDB encryption needs a key.  Set ming.*.encryption.* in your .ini file!')
        if key.startswith('REPLACE/ME'):
            msg = 'insecure default key used for MongoDB encryption.  Update ming.*.key in your .ini file!'
            if asbool(config['debug']):
                log.warning(msg)
            else:
                raise ValueError(msg)


def configure_ming(conf):
    conf = clean_ming_config(conf)
    check_ming_config(conf)
    ming.configure(share_engines=True, **conf)


def share_activitystream_engine():
    """activitystream creates its own Ming engine; reuse ming.main's when both would build the same MongoClient"""
    stream, main = ming.Session._datastores.get('activitystream'), ming.Session._datastores.get('main')
    if stream and main and _engine_identity(stream.bind) == _engine_identity(main.bind):
        # engines connect lazily, so the discarded one never opened a connection
        stream.bind = main.bind


def _engine_identity(engine) -> tuple:
    # Ming's config sets tz_aware explicitly; activitystream leaves it at pymongo's default, False
    kwargs = {'tz_aware': False, **engine._conn_kwargs}
    return engine_key(*(engine._conn_args or [None]), **kwargs), engine._connect_retry, engine._auto_ensure_indexes


def permanent_redirect(url):
    try:
        tg.redirect(url)
    except exc.HTTPFound as err:
        raise exc.HTTPMovedPermanently(location=err.location)


def guess_mime_type(filename):
    '''Guess MIME type based on filename.
    Applies heuristics, tweaks, and defaults in centralized manner.
    '''
    # Consider changing to strict=False
    content_type = mimetypes.guess_type(filename, strict=True)
    if content_type[0]:
        content_type = content_type[0]
    else:
        content_type = 'application/octet-stream'
    return content_type


class ConfigProxy:

    '''Wrapper for loading config values at module-scope so we don't
    have problems when a module is imported before tg.config is initialized
    '''

    def __init__(self, **kw):
        self._kw = kw

    def __getattr__(self, k):
        return self.get(k)

    def get(self, key, default=None):
        return tg.config.get(self._kw.get(key, key), default)

    def get_bool(self, key):
        return asbool(self.get(key))


class lazy_logger:

    '''Lazy instatiation of a logger, to ensure that it does not get
    created before logging is configured (which would make it disabled)'''

    def __init__(self, name):
        self._name = name

    @LazyProperty
    def _logger(self):
        return logging.getLogger(self._name)

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self._logger, name)


log = lazy_logger(__name__)


class CustomWatchedFileHandler(logging.handlers.WatchedFileHandler):

    """Custom log handler for Allura"""

    def format(self, record):
        """Prepends current process name to ``record.name`` if running in the
        context of a taskd process that is currently processing a task.

        """
        try:
            title = getproctitle()
        except SystemError:
            # can happen when logging happens during process shutdown
            pass
        else:
            if title.startswith('taskd:'):
                record.name = f"{title}:{record.name}"
        return super().format(record)


def chunked_find(cls: type[T], query: dict | None = None, pagesize: int = 1024, sort_key: str | None = '_id',
                 sort_dir: int = 1) -> Iterable[Iterable[T]]:
    '''
    Execute a mongo query against the specified class, yield some results at
    a time (avoids mongo cursor timeouts if the total result set is very large).

    Pass an indexed sort_key for efficient queries.  Default _id should work
    in most cases.
    '''
    if query is None:
        query = {}
    page = 0
    max_id = None
    while True:
        if sort_key:
            if max_id:
                if sort_key not in query:
                    query[sort_key] = {}
                query[sort_key]['$gt'] = max_id
            q = cls.query.find(query).limit(pagesize).sort(sort_key, sort_dir)
        else:
            # skipping requires scanning, even for an indexed query
            q = cls.query.find(query).limit(pagesize).skip(pagesize * page)
        results = q.all()
        if not results:
            break
        if sort_key:
            max_id = results[-1][sort_key]
        yield results
        if len(results) < pagesize:
            break
        page += 1


def chunked_list(l, n):
    """ Yield successive n-sized chunks from l.
    """
    for i in range(0, len(l), n):
        yield l[i:i + n]


def chunked_iter(iterable, max_size):
    """return iterable 'chunks' from the iterable of max size max_size"""
    eiter = enumerate(iterable)
    def keyfunc(i_x): return i_x[0] // max_size
    for _, chunk in groupby(eiter, keyfunc):
        yield (x for i, x in chunk)


class AntiSpam:

    '''Helper class for bot-protecting forms'''
    honey_field_template = '''<p class="{honey_class}">
    <label for="{fld_id}">You seem to have CSS turned off.
        Please don't fill out this field.</label><br>
    <input id="{fld_id}" name="{fld_name}" type="text"><br></p>'''

    def __init__(self, request=None, num_honey=2, timestamp=None, spinner=None):
        self.num_honey = num_honey
        if request is None or request.method == 'GET':
            self.request = tg.request
            self.timestamp = timestamp if timestamp else int(time.time())
            self.spinner = spinner if spinner else self.make_spinner()
            self.timestamp_text = str(self.timestamp)
            self.spinner_text = six.ensure_text(self._wrap(self.spinner))
        else:
            self.request = request
            self.timestamp_text = request.params['timestamp']
            self.spinner_text = request.params['spinner']
            self.timestamp = int(self.timestamp_text)
            self.spinner = self._unwrap(self.spinner_text)
        trans_fn = int
        self.spinner_ord = list(map(trans_fn, self.spinner))
        self.random_padding = [random.randint(0, 255) for x in self.spinner]
        self.honey_class = self.enc(self.spinner_text, css_safe=True)

        # The counter is to ensure that multiple forms in the same page
        # don't end up with the same id.  Instead of doing:
        #
        # honey0, honey1
        # which just relies on 0..num_honey we include a counter
        # which is incremented every time extra_fields is called:
        #
        # honey00, honey 01, honey10, honey11
        self.counter = 0

    @staticmethod
    def _wrap(s):
        """Encode bytes to make it HTML id-safe (starts with alpha, includes
        only digits, hyphens, underscores, colons, and periods).  Luckily, base64
        encoding doesn't use hyphens, underscores, colons, nor periods, so we'll
        use these characters to replace its plus, slash, equals, and newline.
        """
        s = base64.b64encode(six.ensure_binary(s))
        s = s.rstrip(b'=\n')
        s = s.replace(b'+', b'-').replace(b'/', b'_')
        s = b'X' + s
        return s

    @staticmethod
    def _unwrap(s):
        s = s[1:]
        s = six.ensure_binary(s)
        s = s.replace(b'-', b'+').replace(b'_', b'/')
        i = len(s) % 4
        if i > 0:
            s += b'=' * (4 - i)
        s = base64.b64decode(s + b'\n')
        return s

    def enc(self, plain, css_safe=False):
        '''Stupid fieldname encryption.  Not production-grade, but
        hopefully "good enough" to stop spammers.  Basically just an
        XOR of the spinner with the unobfuscated field name
        '''
        # Plain starts with its length, includes the ordinals for its
        #   characters, and is padded with random data

        # limit to plain ascii, which should be sufficient for field names
        # I don't think the logic below would work with non-ascii multi-byte text anyway
        plain.encode('ascii')

        plain = ([len(plain)]
                 + list(map(ord, plain))
                 + self.random_padding[:len(self.spinner_ord) - len(plain) - 1])
        enc = ''.join(chr(p ^ s) for p, s in zip(plain, self.spinner_ord))
        enc = six.ensure_binary(enc)
        enc = self._wrap(enc)
        enc = six.ensure_text(enc)
        if css_safe:
            enc = ''.join(ch for ch in enc if ch.isalpha())
        return enc

    def dec(self, enc):
        enc = self._unwrap(enc)
        enc = six.ensure_text(enc)
        enc = list(map(ord, enc))
        plain = [e ^ s for e, s in zip(enc, self.spinner_ord)]
        plain = plain[1:1 + plain[0]]
        plain = ''.join(map(chr, plain))
        return plain

    def extra_fields(self):
        yield ew.HiddenField(name='timestamp', value=self.timestamp_text).display()
        yield ew.HiddenField(name='spinner', value=self.spinner_text).display()
        for fldno in range(self.num_honey):
            fld_name = self.enc('honey%d' % (fldno))
            fld_id = self.enc('honey%d%d' % (self.counter, fldno))
            yield Markup(self.honey_field_template).format(  # noqa: S704
                honey_class=self.honey_class,
                fld_id=fld_id,
                fld_name=fld_name)
        self.counter += 1

    def make_spinner(self, timestamp=None):
        if timestamp is None:
            timestamp = self.timestamp
        try:
            self.client_ip = ip_address(self.request)
        except (TypeError, AttributeError):
            self.client_ip = '127.0.0.1'

        if not self.client_ip:
            # this is primarily for tests that sometimes don't have a remote_addr set on the request
            self.client_ip = '127.0.0.1'
        octets = self.client_ip.split('.')
        ip_chunk = '.'.join(octets[0:3])
        plain = '%d:%s:%s' % (
            timestamp, ip_chunk, tg.config.get('spinner_secret', 'abcdef'))
        return hashlib.sha1(six.ensure_binary(plain)).digest()

    @classmethod
    def validate_request(cls, request=None, now=None, params=None):
        if request is None:
            request = tg.request
        if params is None:
            params = request.params
        new_params = dict(params)
        if request.method != 'GET':
            obj = None
            try:
                new_params.pop('timestamp', None)
                new_params.pop('spinner', None)
                obj = cls(request)
                expected_spinner = obj.make_spinner(obj.timestamp)
                if now is None:
                    now = time.time()
                if obj.timestamp > now + 5:
                    raise ValueError('Post from the future')
                if now - obj.timestamp > int(tg.config.get('spam.form_post_expiration', 24 * 60 * 60)):
                    raise ValueError('Post from the distant past')
                if obj.spinner != expected_spinner:
                    raise ValueError('Bad spinner value')
                for k in list(new_params.keys()):
                    try:
                        new_params[obj.dec(k)] = new_params[k]
                        new_params.pop(k)
                    except Exception as ex:
                        pass
                for fldno in range(obj.num_honey):
                    try:
                        value = new_params.pop('honey%s' % fldno)
                    except KeyError:
                        raise ValueError('Missing honeypot field: honey%s' % fldno)
                    if value:
                        raise ValueError('Value in honeypot field: %s' % value)
            except Exception as ex:
                attrs = dict(now=now, obj=vars(obj) if obj else None)
                log.info(f'Form validation failure: {attrs}')
                log.info('Error is', exc_info=ex)
                raise
        return new_params

    @classmethod
    def validate(cls, error_msg, error_url=None):
        '''Controller decorator to raise Invalid errors if bot protection is engaged'''
        def antispam_hook(remainder, params):
            '''Converts various errors in validate_request to a single Invalid message'''
            try:
                new_params = cls.validate_request(params=params)
                params.update(new_params)

                if tg.request.POST:
                    # request.params is immutable, but will reflect changes to request.POST
                    tg.request.POST.update(new_params)
            except (ValueError, TypeError, binascii.Error):
                testing = tg.request.environ.get('paste.testing', False)
                if testing and not tg.request.environ.get('regular_antispam_err_handling_even_when_tests'):
                    # re-raise so we can see problems more easily
                    raise
                else:
                    # regular antispam failure handling
                    tg.flash(error_msg, 'error')
                    redirect(error_url or six.ensure_text(tg.request.referer or '.'))
        return before_validate(antispam_hook)


class TransformedDict(MutableMapping):

    """
    A dictionary which applies an arbitrary
    key-altering function before accessing the keys.

    From: http://stackoverflow.com/questions/3387691/python-how-to-perfectly-override-a-dict
    """

    def __init__(self, *args, **kwargs):
        self.store = dict()
        self.update(dict(*args, **kwargs))  # use the free update to set keys

    def __getitem__(self, key):
        return self.store[self.__keytransform__(key)]

    def __setitem__(self, key, value):
        self.store[self.__keytransform__(key)] = value

    def __delitem__(self, key):
        del self.store[self.__keytransform__(key)]

    def __iter__(self):
        return iter(self.store)

    def __len__(self):
        return len(self.store)

    def __keytransform__(self, key):
        return key


class CaseInsensitiveDict(TransformedDict):

    def __keytransform__(self, key):
        return key.lower()


def postmortem_hook(etype, value, tb):  # pragma no cover
    import sys
    import pdb  # noqa: T100
    import traceback
    sys.stderr.write('Entering post-mortem PDB shell\n')
    traceback.print_exception(etype, value, tb)
    pdb.post_mortem(tb)


class LineAnchorCodeHtmlFormatter(HtmlFormatter):

    def _wrap_pre(self, inner):
        style = []
        if self.prestyles:
            style.append(self.prestyles)
        if self.noclasses:
            style.append('line-height: 125%')
        style = '; '.join(style)

        num = self.linenostart
        yield 0, ('<pre' + (style and ' style="%s"' % style) + '>')
        for tup in inner:
            yield (tup[0], f'<div id="l{num}" class="code_block">{tup[1]}</div>')
            num += 1
        yield 0, '</pre>'


def generate_code_stats(blob):
    from allura.lib import helpers as h

    stats = {'line_count': 0,
             'code_size': 0,
             'data_line_count': 0}
    code = h.really_unicode(blob.text)
    lines = code.split('\n')
    stats['code_size'] = blob.size
    stats['line_count'] = len(lines)
    spaces = re.compile(r'^\s*$')
    stats['data_line_count'] = sum(1 for l in lines if not spaces.match(l))
    return stats


def is_text_file(file):
    try:
        msg = magic.from_buffer(file[:1024])
    except magic.MagicException as e:
        try:
            url = tg.request.path_info
        except TypeError:
            url = six.ensure_text(file[:50]) + '...'
        log.exception(f"can't detect file type: {e!r} on {url}")
        return False
    if ("text" in msg) or ("empty" in msg):
        return True
    return False


def take_while_true(source):
    x = source()
    while x:
        yield x
        x = source()


def serve_file(fp, filename, content_type, last_modified=None,
               cache_expires=None, size=None, embed=True, etag=None):
    '''Sets the response headers and serves as a wsgi iter'''
    if not etag and filename and last_modified:
        # must be latin1, no unicode
        etag = filename.encode("latin1", "backslashreplace").decode('latin1') + f'?{last_modified}'
    if etag:
        etag_cache(etag)
    tg.response.headers['Content-Type'] = ''
    tg.response.content_type = content_type.split('\n', 1)[0].split('\r', 1)[0]  # enforce single line, no header splitting
    if 'Pragma' in tg.response.headers:
        del tg.response.headers['Pragma']
    if 'Cache-Control' in tg.response.headers:
        del tg.response.headers['Cache-Control']
    tg.response.cache_expires = cache_expires or asint(
        tg.config.get('files_expires_header_secs', 60 * 60))
    if not tg.tmpl_context.user.is_anonymous():
        # may not be public, so shared caches (CDNs, proxies) must not keep it
        tg.response.cache_control.private = True
    tg.response.last_modified = last_modified
    if size:
        tg.response.content_length = size
    if not embed:
        from allura.lib import helpers as h
        tg.response.headers.add(
            'Content-Disposition',
            'attachment;filename="%s"' % h.urlquote(filename))
    # http://code.google.com/p/modwsgi/wiki/FileWrapperExtension
    block_size = 4096
    if 'wsgi.file_wrapper' in tg.request.environ:
        return tg.request.environ['wsgi.file_wrapper'](fp, block_size)
    else:
        return iter(lambda: fp.read(block_size), b'')


class ForgeHTMLSanitizerFilter(html5lib.filters.sanitizer.Filter):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # remove some elements from the sanitizer whitelist
        # <form> and <input> could be used for a social engineering attack to construct a form
        # others are just unexpected and confusing, and have no need to be used in markdown
        ns_html = html5lib.constants.namespaces['html']
        _form_elements = {(ns_html, 'button'),
                          (ns_html, 'datalist'),
                          (ns_html, 'dialog'),
                          (ns_html, 'fieldset'),
                          (ns_html, 'form'),
                          (ns_html, 'input'),
                          (ns_html, 'label'),
                          (ns_html, 'legend'),
                          (ns_html, 'meter'),
                          (ns_html, 'optgroup'),
                          (ns_html, 'option'),
                          (ns_html, 'output'),
                          (ns_html, 'progress'),
                          (ns_html, 'select'),
                          (ns_html, 'textarea'),
                          }
        _extra_allowed_elements = {
            (ns_html, 'summary'),
        }
        self.allowed_elements = (
            (set(html5lib.filters.sanitizer.allowed_elements) | _extra_allowed_elements)
            - _form_elements
        )
        # SVG is not worth the attack surface, so block SVG entirely
        ns_svg = html5lib.constants.namespaces['svg']
        self.allowed_elements = {el for el in self.allowed_elements if el[0] != ns_svg}

        # srcset is used in our own project_list/project_summary widgets
        # which are used as macros so go through markdown
        self.allowed_attributes = (html5lib.filters.sanitizer.allowed_attributes | {(None, 'srcset')})

        self.valid_iframe_srcs = ('https://www.youtube.com/embed/',
                                  'https://www.youtube-nocookie.com/embed/',
                                  )

        self.valid_class_values = {
            'markdown_content',  # our wrapper class
            # standard extensions:
            'codehilite', 'footnote', 'checklist', 'toc', 'footnote-ref', 'footnote-backref',
            # macros:
            'user-mention', 'proj_icon', 'list', 'card', 'feature', 'box', 'notch', 'desc',
            'neighborhood_feed_entry', 'md-users-list', 'md-users-list-more',
            # ForgeLinkPattern:
            'strikethrough', 'alink', 'notfound',
            # codehilite classes, and our extra related classes:
            'p', 'n', 'hll', 'c', 'k', 'o', 'cm', 'cp', 'c1', 'cs', 'gd', 'ge', 'gr', 'gh', 'gi', 'go', 'gp', 'gs',
            'gu', 'gt', 'kc', 'kd', 'kn', 'kp', 'kr', 'kt', 'm', 's', 'na', 'nb', 'nc', 'no', 'nd', 'ni', 'ne', 'nf',
            'nl', 'nn', 'nt', 'nv', 'ow', 'w', 'mf', 'mh', 'mi', 'mo', 'sb', 'sc', 'sd', 's2', 'se', 'sh', 'si', 'sx',
            'sr', 's1', 'ss', 'bp', 'vc', 'vg', 'vi', 'il', 'code_block', 'lineno', 'codehilitetable', 'linenodiv',
            'linenos', 'ch', 'code', 'normal', 'err', 'nx', 'nb-Type', 'n-Quoted', 'cpf',
            # helpful classes:
            'error', 'notice', 'success', 'ok', 'info',
            'fa',
        } | set(aslist(tg.config.get('safe_html.classes', [])))
        self.valid_partial_class_prefixes = tuple(['fa-'] + aslist(tg.config.get('safe_html.class_prefixes', None)))
        self.valid_id_prefixes = {
            'h-',  # see toc_slugify_with_prefix
            'fn:', 'fnref:',  # from footnotes extension
        } | set(aslist(tg.config.get('safe_html.id_prefixes', [])))
        self._prev_token_was_ok_iframe = False
        self._inside_ok_iframe = False
        self._current_link = None
        self._pending_link_suffix = None

    def __iter__(self):
        # override to inject link suffixes in the output
        for token in super().__iter__():
            yield token
            if self._pending_link_suffix is not None:
                yield self._pending_link_suffix
                self._pending_link_suffix = None

    def sanitize_token(self, token):
        """
        Allow iframe tags if the src attribute matches our list of valid sources.
        Allow input tags if the type attribute matches "checkbox"
        Otherwise use default sanitization.
        """

        iframe_el = (html5lib.constants.namespaces['html'], 'iframe')
        self.allowed_elements.discard(iframe_el)
        ok_opening_iframe = False

        input_el = (html5lib.constants.namespaces['html'], 'input')
        self.allowed_elements.discard(input_el)

        if token.get('name') == 'iframe' and token.get('namespace') in (None, html5lib.constants.namespaces['html']):
            attrs = token.get('data') or {}
            if token.get('type') == 'StartTag' and attrs.get((None, 'src'), '').startswith(self.valid_iframe_srcs):
                self.allowed_elements.add(iframe_el)
                ok_opening_iframe = True
            elif token.get('type') == "EndTag" and self._prev_token_was_ok_iframe:
                self.allowed_elements.add(iframe_el)
            self._prev_token_was_ok_iframe = ok_opening_iframe
            self._inside_ok_iframe = ok_opening_iframe if token.get('type') == 'StartTag' else False

        # drop an allowed iframe's body: it's serialized unescaped (iframe is rawtext), which is
        # only safe if a browser re-parses it as HTML content - not guaranteed if an escaped
        # ancestor (e.g. <math><ms>) leaves it as a direct child of <math> on reparse (mXSS)
        if self._inside_ok_iframe and token.get('type') in ('Characters', 'SpaceCharacters'):
            return None

        # sanitize classes and ids
        # (void elements like <img>/<br>/<input> are 'EmptyTag', not 'StartTag')
        if token.get('type') in ('StartTag', 'EmptyTag'):
            classes = token.get('data', {}).get((None, 'class'), '')
            if classes:
                classes = classes.split()
                cleaned_classes = [c for c in classes if c in self.valid_class_values or c.startswith(self.valid_partial_class_prefixes)]
                if cleaned_classes != classes:
                    log.info(f'Removed invalid classes: {classes} => {cleaned_classes}')
                token['data'][(None, 'class')] = ' '.join(cleaned_classes)

            id = token.get('data', {}).get((None, 'id'), '')
            if id:
                if not any(id.startswith(prefix) for prefix in self.valid_id_prefixes):
                    token['data'][(None, 'id')] = 'user-content-' + id

        if token.get('name') == 'input':
            attrs = token.get('data') or {}
            if attrs.get((None, 'type'), '') == "checkbox":
                self.allowed_elements.add(input_el)
                for attr in ('form', 'name', 'value'):  # don't let it be part of any form on the page
                    attrs.pop((None, attr), None)

        sanitized = super().sanitize_token(token)
        self._track_link_target(sanitized)
        return sanitized

    def _track_link_target(self, token):
        if token is None:
            return

        tag_type = token.get('type')
        tag_name = token.get('name')

        if tag_type == 'StartTag' and tag_name == 'a':
            href = token.get('data', {}).get((None, 'href'))
            hostname = hostname_from_url(href)
            self._current_link = {
                'href': href,
                'hostname': hostname,
                'text_parts': [],
            }
            return

        if self._current_link is None:
            return

        if tag_type in ('Characters', 'SpaceCharacters'):
            self._current_link['text_parts'].append(token.get('data', ''))
            return

        if tag_type == 'EndTag' and tag_name == 'a':
            self._finalize_link_target()
            self._current_link = None

    def _finalize_link_target(self):
        href = self._current_link['href']
        hostname = self._current_link['hostname']
        if not href or not hostname:
            return

        visible_text = ''.join(self._current_link['text_parts']).strip()
        if not visible_text:
            return

        idn_lookalike = 'xn--' in hostname and idn_uses_lookalike_chars(hostname)
        if not idn_lookalike:
            # IDN with ASCII-lookalike chars (e.g. Cyrillic/Greek homographs) always
            # gets the suffix so the deception is visible; all other links only get it
            # when the visible text looks like a URL pointing somewhere different.
            if not text_contains_any_url(visible_text):
                return
            if text_contains_hostname(visible_text, hostname):
                return

        self._pending_link_suffix = {
            'type': 'Characters',
            'data': f' ({hostname})',
        }


# Scripts whose characters are visually distinct from ASCII and unlikely to be used
# in homograph attacks.  Any non-ASCII character whose Unicode name does NOT start
# with one of these prefixes is treated as a potential ASCII lookalike.
NON_MISLEADING_IDN_SCRIPTS = frozenset([
    'CJK', 'HANGUL', 'HIRAGANA', 'KATAKANA',                          # East Asian
    'ARABIC', 'HEBREW',                                               # Semitic
    'THAI', 'LAO', 'KHMER', 'MYANMAR', 'TIBETAN',                     # Southeast/Central Asian
    'DEVANAGARI', 'BENGALI', 'GUJARATI', 'GURMUKHI', 'ORIYA',         # South Asian (Indic)
    'KANNADA', 'MALAYALAM', 'SINHALA', 'TAMIL', 'TELUGU',
    'MONGOLIAN', 'ETHIOPIC', 'GEORGIAN',
])


def idn_uses_lookalike_chars(ascii_hostname: str) -> bool:
    """
    Return True if any non-ASCII character in the IDN hostname could be visually
    confused with an ASCII character (e.g. Cyrillic or Greek lookalikes).
    """
    try:
        unicode_hostname = idna.decode(ascii_hostname)
    except (idna.IDNAError, UnicodeError):
        return True  # can't decode → assume misleading
    for char in unicode_hostname:
        if ord(char) <= 127:
            continue
        name = unicodedata.name(char, '')
        script = name.split()[0] if name else ''
        if script not in NON_MISLEADING_IDN_SCRIPTS:
            return True
    return False


def normalize_hostname(hostname: str) -> str:
    # handles IDN -> ascii punycode
    if not hostname:
        return ''

    hostname = hostname.strip().rstrip('.').lower()
    if not hostname:
        return ''

    try:
        return idna.encode(hostname, uts46=True).decode('ascii').lower()
    except idna.IDNAError:
        return hostname


def hostname_from_url(url: str) -> str:
    if not url:
        return ''
    # Browsers treat ///foo.com as //foo.com (protocol-relative); urlparse does not,
    # so collapse three or more leading slashes to two before parsing.
    # Browsers also treat a backslash as / there.
    url = re.sub(r'^/{3,}', '//', url.replace('\\', '/'))
    return normalize_hostname(urlparse(url).hostname)


_HOST_TOKEN_RE = re.compile(r'[^\s<>()]+')  # a run of non-whitespace, non <>() characters


def text_contains_any_url(text: str) -> bool:
    """Return True if the visible text appears to contain a URL or domain name."""
    for token in _HOST_TOKEN_RE.findall(text):
        candidate = token.strip('\'"[]{}()<>,;!?')
        if not candidate or ('@' in candidate and '://' not in candidate):
            continue
        if '://' in candidate or candidate.startswith('//'):
            if urlparse(candidate).hostname:
                return True
        elif '.' in candidate and re.search(r'[a-zA-Z0-9-]{2,}\.[a-zA-Z]{2,}([/?]|$)', candidate):
            if urlparse('//' + candidate).hostname:
                return True
    return False


def text_contains_hostname(text: str, hostname: str) -> bool:
    for token in _HOST_TOKEN_RE.findall(text):
        candidate = token.strip('\'"[]{}()<>,;!?')
        if not candidate or ('@' in candidate and '://' not in candidate):
            continue

        if '://' in candidate:
            candidate_hostname = urlparse(candidate).hostname
        else:
            candidate_hostname = urlparse('//' + candidate).hostname

        if normalize_hostname(candidate_hostname) == hostname:
            return True

    return False


def ip_address(request):
    ip = request.remote_addr
    if tg.config.get('ip_address_header'):
        ip = request.headers.get(tg.config['ip_address_header']) or ip
    return ip


def display_host(uri: str) -> str:
    # OAuth1 apps with no registered redirect URLs skip callback validation, so hide any user:pass@ and
    # show unicode lookalike hosts as punycode
    netloc = urlparse(uri).netloc.rpartition('@')[2]
    if not netloc:
        return uri
    try:
        return netloc.encode('idna').decode()
    except UnicodeError:
        return quote(netloc, safe=':[]')


class EmptyCursor(ODMCursor):
    """Ming cursor with no results"""

    def __init__(self, *args, **kw):
        pass

    @property
    def extensions(self):
        return []

    def count(self):
        return 0

    def _next_impl(self):
        raise StopIteration

    def next(self):
        raise StopIteration
    __next__ = next

    def options(self, **kw):
        return self

    def limit(self, limit):
        return self

    def skip(self, skip):
        return self

    def hint(self, index_or_name):
        return self

    def sort(self, *args, **kw):
        return self


class DateJSONEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, datetime.datetime):
            return obj.strftime('%Y-%m-%dT%H:%M:%SZ')
        return json.JSONEncoder.default(self, obj)


def clean_phone_number(number):
    pattern = re.compile(r'\W+')
    number = pattern.sub('', number)
    return number


def phone_number_hash(number):
    number = clean_phone_number(number)
    return hashlib.sha1(number.encode('utf-8')).hexdigest()


@contextmanager
def skip_mod_date(model_cls):
    """ Avoids updating 'mod_date'

    Useful for saving cache on a model and things like that.

    .. note:: This only works when the changes made to the model are flushed.

    :Example:

    from allura import model as M
    key = self.can_merge_cache_key()
    with utils.skip_mod_date(M.MergeRequest):
        self.can_merge_cache[key] = val
        session(self).flush(self)

    :param model_cls: The model *class* being updated.
    """
    skip_mod_date = getattr(session(model_cls)._get(), 'skip_mod_date', False)
    session(model_cls)._get().skip_mod_date = True
    try:
        yield
    finally:
        session(model_cls)._get().skip_mod_date = skip_mod_date


@contextmanager
def skip_last_updated(model_cls):
    skip_last_updated = getattr(session(model_cls)._get(), 'skip_last_updated', False)
    session(model_cls)._get().skip_last_updated = True
    try:
        yield
    finally:
        session(model_cls)._get().skip_last_updated = skip_last_updated


def unique_attachments(attachments):
    """Given a list of :class:`allura.model.attachments.BaseAttachment` return
    a list where each filename present only once. If original list contains
    multiple attachmnets with the same filename the most recent one (i.e. with
    max :class:`bson.ObjectId`) will make it to the resulting list."""
    if not attachments:
        return []
    result = []
    # list passed to groupby should be sorted in order to avoid group key repetition
    attachments = sorted(attachments, key=op.attrgetter('filename'))
    for _, atts in groupby(attachments, op.attrgetter('filename')):
        result.append(max(atts, key=op.attrgetter('_id')))
    return result


def is_ajax(request):
    if request.headers.get('X-Requested-With', None) == 'XMLHttpRequest':
        return True
    # fetch - see https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Sec-Fetch-Mode
    if (
        request.headers.get('Sec-Fetch-Mode', None) in ('cors', 'no-cors', 'same-origin')
        and request.headers.get('Sec-Fetch-Dest', None) == 'empty'
    ):
        return True
    return False


class JSONForExport(tg.jsonify.JSONEncoder):
    def default(self, obj):
        if hasattr(obj, '__json__') and callable(obj.__json__):
            try:
                return obj.__json__(is_export=True)
            except TypeError:
                return obj.__json__()
        return super().default(obj)


@contextmanager
def umask(new_mask):
    cur_mask = os.umask(new_mask)
    try:
        yield
    finally:
        os.umask(cur_mask)


def get_reaction_emoji_list():
    """ Get reactions emoji list from .ini file. If not defined there get fixed
    default emoji list """
    emo_list = tg.config.get('reactions.emoji_list')
    if emo_list is None:
        emo_list = [':+1:', ':-1:', ':smile:', ':tada:', ':confused:', ':heart:']
    else:
        emo_list = emo_list.split(',')
    return emo_list


def get_reactions_json():
    """ Returns global reactions json """
    j = OrderedDict()
    for em in get_reaction_emoji_list():
        j[em] = emoji.emojize(em, language='alias')
    return json.dumps(j)


def get_usernames_from_md(text):
    """ Returns a unique usernames set from a text """
    usernames = set()
    html_text = g.markdown.convert(text)
    soup = BeautifulSoup(html_text, 'html.parser')
    for mention in soup.select('a.user-mention'):
        usernames.add(mention.get_text().replace('@', ''))
    return usernames


def get_key_from_value(d, val):
    """ Get key from given value. return empty str if not exists """
    for k, v in d.items():
        if val in v:
            return k
    return ''


def is_nofollow_url(url):
    url_domain = hostname_from_url(url)
    ok_domains = re.split(r'\s*,\s*', tg.config.get('nofollow_exempt_domains', '')) + [tg.config['domain']]
    return url_domain and url_domain not in ok_domains


def smart_str(s):
    '''
    Returns a bytestring version of 's' from any type
    '''
    if isinstance(s, bytes):
        return s
    else:
        return str(s).encode('utf-8')


def generate_smart_str(params):
    if isinstance(params, Mapping):
        params_list = params.items()
    else:
        params_list = params
    for key, value in params_list:
        yield smart_str(key), smart_str(value)


def urlencode(params):
    """
    A version of Python's urllib.urlencode() function that can operate on
    unicode strings. The parameters are first case to UTF-8 encoded strings and
    then encoded as per normal.
    """
    return six.moves.urllib.parse.urlencode([i for i in generate_smart_str(params)])


def close_ipv4_addrs(ip1, ip2):
    return ip1.split('.')[0:3] == ip2.split('.')[0:3]


@contextmanager
def socket_default_timeout(timeout):
    orig_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(timeout)
    try:
        yield
    finally:
        socket.setdefaulttimeout(orig_timeout)


def join_paths_no_traversal(base: str | Path, *paths: str | Path) -> str:
    for p in paths:
        if Path(p).is_absolute():
            raise ValueError(f"Absolute paths is not allowed: {p}")
        if any(part == ".." for part in Path(p).parts):
            raise ValueError(f"Parent directory traversal is not allowed: {p}")
    base = Path(base)
    joined = str(base.joinpath(*paths).resolve())
    base_resolved = str(base.resolve())
    if not joined.startswith(base_resolved):
        raise ValueError("Resulting path escapes base directory")
    if paths and str(paths[-1]).endswith('/'):
        joined += '/'
    return joined


def pkg_file(pkg_name: str, *paths: str) -> str:
    return join_paths_no_traversal(importlib.resources.files(pkg_name), *paths)


def hide_email(email_or_match: str | re.Match | Iterable[str] | None) -> str:
    hide_name_re = re.compile(r'(\w{2,}.\s+)')
    hide_email_re = re.compile(r'<?([_a-zA-Z0-9+.=-]+)@([a-zA-Z0-9-]{2}).*>?')
    hide_email_cleanup_re = re.compile(r'"|=\?.+\?=')
    """
    Emails passed to this method may or may not include brackets, but it
    can't be inferred from just that whether or not they *should* have brackets
    in the place where it'll be displayed.  So, use the optional kwarg to make that explicit.
    Possible places include the mailman heading table and the body of individual messages.
    """
    def erepl(m):
        uname = m.group(1)
        truncate = 2 if len(uname) <= 7 else 3
        res = '{}...@{}...'.format(m.group(1)[:truncate], m.group(2))
        if ensure_brackets and not res.startswith('<'):
            res = f"<{res}>"
        return res

    def hide(email_address):
        email = hide_email_re.sub(erepl, email_address)
        email = hide_email_cleanup_re.sub('', email)
        return email

    def name_tpl(m):
        return f'{m.group(1)[:1]}. '

    def hide_name(email_address):
        str_pieces = email_address.split(' ')
        if len(str_pieces) == 1:
            return email_address
        first_name = str_pieces[0]
        email_address = email_address.replace(first_name, '', 1)
        result = hide_name_re.sub(name_tpl, email_address)
        return f'{first_name}{result}'

    if not email_or_match:
        return ''

    ensure_brackets = False
    if isinstance(email_or_match, re.Match):
        email = email_or_match.group(0)
    elif isinstance(email_or_match, str):
        ensure_brackets = True
        email = email_or_match
    else:
        emails = []
        for address in email_or_match:
            email = hide(address)
            emails.append(email)
        return ', '.join(emails)
    email = hide_name(email)
    email = hide(email)
    return email
