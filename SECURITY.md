<!--
    Licensed to the Apache Software Foundation (ASF) under one
    or more contributor license agreements.  See the NOTICE file
    distributed with this work for additional information
    regarding copyright ownership.  The ASF licenses this file
    to you under the Apache License, Version 2.0 (the
    "License"); you may not use this file except in compliance
    with the License.  You may obtain a copy of the License at

      http://www.apache.org/licenses/LICENSE-2.0

    Unless required by applicable law or agreed to in writing,
    software distributed under the License is distributed on an
    "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
    KIND, either express or implied.  See the License for the
    specific language governing permissions and limitations
    under the License.
-->

# Vulnerability Scope

- Site Admins, Neighborhood (nbhd) Admins, and server administrators are trusted roles.  They are allowed to do things without concern for security vulnerabilities.
- Allura runs with TurboGears and WebOb.  HTTP vulnerabilities must be tested with a full stack (self.app.get or manual in browser)
- Features that are disabled by default (e.g. Trac importer) are not subject to vulnerability reports
- A WAF is expected to be deployed in front of Allura to enforce rate-limiting and other web attacks.  Allura does not protect against them.

# Not Vulnerabilities

Reviewed and considered safe as-is:

- https fetches through `urlopen` don't pin the validated IP (http fetches do), so DNS can be rebound between the check and the connection.  The certificate is still verified against the hostname, so a rebound connection fails the TLS handshake before any request is sent.

# Code Conventions

- When changing Markdown processing or HTML sanitization logic, bump the `bugfix_rev` var to invalidate existing caches.
- Use urlopen instead of requests in most cases, because we've restricted it to prevent SSRF.
- Sensitive fields should be encrypted (see existing ones for examples).
- Avoid using |safe in jinja templates.  Better to use markupsafe.Markup() around the string when it is first built/loaded.
- Use |tojson in jinja templates when rendering vars into JS.
- Use |escape_markdown in .md.jinja2 templates when rendering user-provided content that should not be interpreted as markdown syntax of the file.
