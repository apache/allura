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
from tg import tmpl_context as c

from allura import model as M
from allura.lib import security
from allura.lib.search import search
from allura.lib.solr import quote_solr_arg


FACET_PARAMS = {
    'facet': 'true',
    # fields used in faceting should have docValues="true" in solr, for faster performance
    'facet.field': ['_milestone_s', 'status_s', 'assigned_to_s', 'reported_by_s'],
    'facet.limit': -1,
    'facet.sort': 'index',
    'facet.mincount': 1,
}


def private_tickets_fq(user: M.User, project: M.Project) -> list[str]:
    """
    Solr filter that leaves out private tickets the user can't read, so facets and hit counts don't reveal them.
    Mirrors the ACL from Ticket._set_private: Developers, the ticket creator, and project/neighborhood admins.
    """
    project = project.root_project
    developer = M.ProjectRole.by_name('Developer', project)
    if developer and security.Credentials.get().user_has_any_role(user._id, project._id, [developer._id]):
        return []
    if security.has_access(project, 'admin', user):
        return []
    if user.is_anonymous():
        return ['private_b:false']
    return [f'private_b:false OR reported_by_s:{quote_solr_arg(user.username)}']


def query_filter_choices(arg=None, fq=[]):
    """
    Makes solr query and returns facets for tickets.

    :param arg: solr query, string
    """
    params = {
        'short_timeout': True,
        'fq': [
            'project_id_s:%s' % c.project._id,
            'mount_point_s:%s' % c.app.config.options.mount_point,
            'type_s:Ticket',
        ] + fq,
        'rows': 0,
    }
    params.update(FACET_PARAMS)
    result = search(arg, **params)
    return get_facets(result)


def get_facets(solr_hit):
    """
    Filter and reshape facets for given solr result.

    :param solr_hit: solr result instance.
    """
    result = {}
    if solr_hit is not None:
        for facet_name, values in solr_hit.facets['facet_fields'].items():
            field_name = facet_name.rsplit('_s', 1)[0]
            values = [(values[i], values[i+1]) for i in range(0, len(values), 2)]
            result[field_name] = values
    return result
