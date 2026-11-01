from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '../../ansible/plugins/action_plugins')
))

_TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), 'templates')


def _load_template(name):
    with open(os.path.join(_TEMPLATES_DIR, name)) as f:
        return f.read()

# Load the collection plugin module directly to test module-level helpers.
_PLUGIN_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..',
                 'ansible', 'collections', 'ansible_collections',
                 'aflp', 'kubernetes_core', 'plugins', 'action', 'k8s.py')
)
_spec = importlib.util.spec_from_file_location('_aflp_k8s', _PLUGIN_PATH)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

from tests.conftest import (
    COLLECTION_PLUGIN_DIRS,
    FAST_PLUGIN_MARKER,
    _load_plugin,
    make_action,
    mock_collection_run,
)

PLUGIN_DIR = COLLECTION_PLUGIN_DIRS['aflp.kubernetes_core']
FQCN = 'kubernetes.core.plugins.action.k8s'


def _action(args, **kwargs):
    return make_action('k8s', args, plugin_dir=PLUGIN_DIR, **kwargs)


# ------------------------------------------------------------------ helpers --


def _obj(name='test-obj', kind='ConfigMap', namespace='default'):
    return {
        'apiVersion': 'v1',
        'kind': kind,
        'metadata': {'name': name, 'namespace': namespace},
    }


class _FakeKube:
    """Stand-in for the _kube_client functions the plugin calls.

    ``existing`` is what get_or_none returns (a dict, None, or a name -> dict
    map for multi-object runs); create/replace/patch return the object they
    were given unless ``patched``/``replaced``/``created`` override it;
    ``patch_outcomes`` and ``delete_outcomes`` script successive calls (a dict/
    bool to return, or an exception to raise). Every call is recorded in
    ``calls`` as (op, kwargs) so tests assert the shape of the API traffic.
    """

    def __init__(self, existing=None, created=None, patched=None, replaced=None,
                 deleted=True, patch_outcomes=None, delete_outcomes=None):
        self.existing = existing
        self.created, self.patched, self.replaced, self.deleted = created, patched, replaced, deleted
        self.patch_outcomes = list(patch_outcomes or [])
        self.delete_outcomes = list(delete_outcomes or [])
        self.client = object()
        self.calls = []

    def ops(self):
        return [op for op, _ in self.calls if op != 'client_for']

    def _outcome(self, scripted, default):
        if scripted:
            outcome = scripted.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return default

    def client_for(self, **kw):
        self.calls.append(('client_for', kw))
        return self.client

    def get_or_none(self, client, kind, api_version, name, namespace=None):
        assert client is self.client
        self.calls.append(('get', dict(kind=kind, api_version=api_version, name=name,
                                       namespace=namespace)))
        if isinstance(self.existing, Exception):
            raise self.existing
        if isinstance(self.existing, dict) and 'kind' not in self.existing:
            return self.existing.get(name)
        return self.existing

    def create(self, client, obj):
        self.calls.append(('create', dict(obj=obj)))
        if isinstance(self.created, Exception):
            raise self.created
        return self.created if self.created is not None else obj

    def replace(self, client, obj):
        self.calls.append(('replace', dict(obj=obj)))
        return self.replaced if self.replaced is not None else obj

    def patch(self, client, obj, merge_type):
        self.calls.append(('patch', dict(obj=obj, merge_type=merge_type)))
        return self._outcome(self.patch_outcomes,
                             self.patched if self.patched is not None else obj)

    def delete(self, client, kind, api_version, name=None, namespace=None,
               label_selectors=None, field_selectors=None):
        self.calls.append(('delete', dict(kind=kind, api_version=api_version, name=name,
                                          namespace=namespace, label_selectors=label_selectors,
                                          field_selectors=field_selectors)))
        return self._outcome(self.delete_outcomes, self.deleted)

    def ctx(self):
        # patch.object per name: patch.multiple would read create=/spec= as its own flags
        stack = contextlib.ExitStack()
        for name in ('client_for', 'get_or_none', 'create', 'replace', 'patch', 'delete'):
            stack.enter_context(patch.object(_mod._kube, name, getattr(self, name)))
        return stack


def _err(msg):
    return _mod._kube.KubeError(msg)


def test_plugin_does_not_shell_out():
    # the fast path is in-process via the kubernetes client; the provisioner
    # image carries no kubectl, so a subprocess here would be a regression
    assert not hasattr(_mod, 'subprocess')
    assert 'binary_path' not in _mod._SUPPORTED_ARGS


class TestToManifestStr:
    def test_dict_input(self):
        d = {'apiVersion': 'v1', 'kind': 'ConfigMap'}
        out = _mod._to_manifest_str(d)
        assert json.loads(out) == d

    def test_list_input(self):
        lst = [{'kind': 'ConfigMap'}, {'kind': 'Secret'}]
        out = _mod._to_manifest_str(lst)
        assert json.loads(out) == lst

    def test_json_string_input(self):
        d = {'apiVersion': 'v1', 'kind': 'ConfigMap'}
        out = _mod._to_manifest_str(json.dumps(d))
        assert json.loads(out) == d

    def test_yaml_string_input(self):
        yaml_str = (
            'apiVersion: rbac.authorization.k8s.io/v1\n'
            'kind: ClusterRole\n'
            'metadata:\n'
            '  name: registry-creds-reader\n'
            '  namespace: default\n'
            'rules:\n'
            '- apiGroups: [""]\n'
            '  resources: ["secrets"]\n'
            '  verbs: ["get", "list"]\n'
        )
        out = _mod._to_manifest_str(yaml_str)
        parsed = json.loads(out)
        assert parsed['apiVersion'] == 'rbac.authorization.k8s.io/v1'
        assert parsed['kind'] == 'ClusterRole'
        assert parsed['metadata']['name'] == 'registry-creds-reader'
        assert parsed['rules'][0]['resources'] == ['secrets']

    def test_yaml_multidoc_string_input(self):
        # lookup('template', ...) can return a multi-document YAML (3 objects
        # separated by ---).  _to_manifest_str must return a JSON list of all 3.
        out = _mod._to_manifest_str(_load_template('rbac_multidoc.yml'))
        parsed = json.loads(out)
        assert parsed['kind'] == 'List', 'expected a k8s List for multi-document YAML'
        assert len(parsed['items']) == 3
        kinds = [obj['kind'] for obj in parsed['items']]
        assert kinds == ['ServiceAccount', 'ClusterRole', 'ClusterRoleBinding']

    def test_invalid_string_raises(self):
        # A plain scalar is valid YAML but not a mapping/sequence — must fail.
        with pytest.raises(ValueError, match='not valid JSON'):
            _mod._to_manifest_str('just plain text')

    def test_unsupported_type_raises(self):
        with pytest.raises(ValueError, match='dict, list, or JSON string'):
            _mod._to_manifest_str(42)


class TestMergeTypes:
    def test_default_order_matches_genuine(self):
        assert _mod._merge_types(None) == ['strategic-merge', 'merge']

    def test_explicit_list_is_kept(self):
        assert _mod._merge_types(['merge']) == ['merge']

    def test_bare_string_is_comma_split(self):
        assert _mod._merge_types('json,merge') == ['json', 'merge']


class TestObjectsMatch:
    def test_identical_objects_match(self):
        assert _mod._objects_match(_obj(), _obj()) is True

    def test_resource_version_only_diff_matches(self):
        before, after = _obj(), _obj()
        before['metadata']['resourceVersion'] = '1'
        after['metadata']['resourceVersion'] = '2'
        after['metadata']['generation'] = 3
        assert _mod._objects_match(before, after) is True

    def test_real_diff_does_not_match(self):
        before, after = _obj(), _obj()
        after['data'] = {'k': 'v'}
        assert _mod._objects_match(before, after) is False


class TestResolveObjects:
    def test_arguments_fill_gaps_in_definition(self):
        objs = _mod._resolve_objects({'spec': {'replicas': 2}}, None, 'Deployment',
                                     'apps/v1', 'web', 'ns')
        assert objs == [{'spec': {'replicas': 2}, 'apiVersion': 'apps/v1',
                         'kind': 'Deployment',
                         'metadata': {'name': 'web', 'namespace': 'ns'}}]

    def test_definition_wins_over_arguments(self):
        objs = _mod._resolve_objects({'kind': 'ConfigMap', 'metadata': {'name': 'a'}},
                                     None, 'Deployment', 'apps/v1', 'b', 'ns')
        assert objs[0]['kind'] == 'ConfigMap'
        assert objs[0]['metadata']['name'] == 'a'

    def test_multidoc_yields_every_object(self):
        objs = _mod._resolve_objects(_load_template('rbac_multidoc.yml'), None,
                                     None, 'v1', None, None)
        assert [o['kind'] for o in objs] == ['ServiceAccount', 'ClusterRole',
                                             'ClusterRoleBinding']

    def test_plain_list_definition_yields_every_object(self):
        objs = _mod._resolve_objects([_obj('a'), _obj('b')], None, None, 'v1',
                                     None, None)
        assert [o['metadata']['name'] for o in objs] == ['a', 'b']

    def test_no_definition_builds_manifest_from_arguments(self):
        objs = _mod._resolve_objects(None, None, 'ConfigMap', 'v1', 'cm', 'ns')
        assert objs == [{'apiVersion': 'v1', 'kind': 'ConfigMap',
                         'metadata': {'name': 'cm', 'namespace': 'ns'}}]

    def test_src_file_is_read(self, tmp_path):
        src = tmp_path / 'cm.yml'
        src.write_text('apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: from-src\n')
        objs = _mod._resolve_objects(None, str(src), None, 'v1', None, 'ns')
        assert objs[0]['metadata'] == {'name': 'from-src', 'namespace': 'ns'}


# ------------------------------------------------------------------ #
# ActionModule – state: present                                        #
# ------------------------------------------------------------------ #
class TestK8sFastPathPresent:
    """state=present without apply=true is create-or-patch, never apply.

    kubernetes.core defaults apply to false, i.e. an existing resource is
    PATCHed with exactly the fields the manifest carries. apply three-way
    merges against last-applied-configuration and *deletes* every field the
    manifest omits; that path delegates to genuine.
    """

    def test_creates_resource_when_absent(self):
        kube = _FakeKube(existing=None)
        action = _action({'kind': 'ConfigMap', 'name': 'cm', 'namespace': 'default',
                          'definition': _obj()})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is True
        assert result['method'] == 'create'
        assert kube.ops() == ['get', 'create']
        assert kube.calls[-1][1]['obj'] == _obj()

    def test_patches_resource_when_it_exists(self):
        patched = _obj()
        patched['data'] = {'key': 'value'}
        kube = _FakeKube(existing=_obj(), patched=patched)
        action = _action({'definition': patched})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is True
        assert result['method'] == 'update'
        assert kube.ops() == ['get', 'patch']

    def test_partial_definition_is_patched_not_applied(self):
        """The regression: a partial definition applied over a resource that was
        created with `kubectl apply` used to null out every omitted field."""
        partial = {'apiVersion': 'apps/v1', 'kind': 'Deployment',
                   'metadata': {'name': 'cattle-cluster-agent', 'namespace': 'cattle-system'},
                   'spec': {'template': {'spec': {'hostAliases': [{'ip': '1.2.3.4'}]}}}}
        live = {'apiVersion': 'apps/v1', 'kind': 'Deployment',
                'metadata': {'name': 'cattle-cluster-agent', 'namespace': 'cattle-system'},
                'spec': {'selector': {'matchLabels': {'app': 'cattle'}}}}
        kube = _FakeKube(existing=live, patched=live)
        action = _action({'state': 'present', 'definition': partial})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert kube.ops() == ['get', 'patch']
        # the patch body carries only what the manifest asked for
        body = kube.calls[-1][1]['obj']
        assert body['spec'] == {'template': {'spec': {'hostAliases': [{'ip': '1.2.3.4'}]}}}
        assert kube.calls[-1][1]['merge_type'] == 'strategic-merge'

    def test_noop_when_patch_changes_nothing(self):
        kube = _FakeKube(existing=_obj(), patched=_obj())
        action = _action({'kind': 'ConfigMap', 'name': 'cm', 'namespace': 'default',
                          'definition': _obj()})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is False

    def test_resource_version_only_change_is_not_a_change(self):
        live, after = _obj(), _obj()
        live['metadata']['resourceVersion'] = '11'
        after['metadata']['resourceVersion'] = '12'
        kube = _FakeKube(existing=live, patched=after)
        action = _action({'definition': _obj()})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['changed'] is False

    def test_falls_back_to_next_merge_type(self):
        """strategic-merge is rejected for CRDs (HTTP 415); genuine retries with merge."""
        kube = _FakeKube(existing=_obj(), patch_outcomes=[
            _mod._kube.KubePatchUnsupported('unable to find api field in struct'), _obj()])
        action = _action({'definition': _obj()})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert [kw['merge_type'] for op, kw in kube.calls if op == 'patch'] == [
            'strategic-merge', 'merge']

    def test_force_replaces_instead_of_patching(self):
        kube = _FakeKube(existing=_obj())
        action = _action({'definition': _obj(), 'force': True})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['method'] == 'replace'
        assert kube.ops() == ['get', 'replace']

    def test_fast_path_sets_marker(self):
        kube = _FakeKube(existing=None)
        action = _action({'kind': 'ConfigMap', 'name': 'cm', 'namespace': 'default',
                          'definition': _obj()})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result[FAST_PLUGIN_MARKER] is True

    def test_noop_result_is_marked(self):
        kube = _FakeKube(existing=_obj(), patched=_obj())
        action = _action({'kind': 'ConfigMap', 'name': 'cm', 'namespace': 'default',
                          'definition': _obj()})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['changed'] is False
        assert result[FAST_PLUGIN_MARKER] is True

    def test_fast_path_failure_is_unmarked(self):
        kube = _FakeKube()
        action = _action({'namespace': 'default'})  # no definition/src/kind -> failure
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert FAST_PLUGIN_MARKER not in result

    def test_get_failure_returns_failed(self):
        kube = _FakeKube(existing=_err('forbidden'))
        action = _action({'definition': _obj()})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'forbidden' in result['msg']

    def test_client_config_failure_returns_failed(self):
        action = _action({'definition': _obj()})
        with patch.object(_mod._kube, 'client_for',
                          side_effect=_err('failed to load kubernetes configuration: x')):
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'configuration' in result['msg']

    def test_missing_definition_src_and_kind_returns_failed(self):
        kube = _FakeKube()
        action = _action({'namespace': 'default'})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'definition' in result['msg'] or 'kind' in result['msg']

    def test_invalid_definition_string_returns_failed(self):
        # A plain scalar is valid YAML but not a k8s manifest — must fail.
        kube = _FakeKube()
        action = _action({'definition': 'just plain text'})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True

    def test_definition_as_yaml_multidoc_string_from_template_lookup(self):
        """definition is a multi-document YAML string (3 objects separated by ---).

        lookup('template', 'rbac.yml.j2') can render a file that contains
        multiple k8s objects in a single stream.  All 3 must be reconciled,
        not just the first document.
        """
        kube = _FakeKube(existing=None)
        action = _action({'state': 'present',
                          'definition': _load_template('rbac_multidoc.yml')})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is True
        created = [kw['obj']['kind'] for op, kw in kube.calls if op == 'create']
        assert created == ['ServiceAccount', 'ClusterRole', 'ClusterRoleBinding']
        # several objects -> genuine's aggregated results shape
        assert len(result['result']['results']) == 3

    def test_definition_as_yaml_string_from_template_lookup(self):
        """definition passed as a YAML string (as returned by lookup('template', ...))."""
        yaml_str = (
            'apiVersion: rbac.authorization.k8s.io/v1\n'
            'kind: ClusterRole\n'
            'metadata:\n'
            '  name: registry-creds-reader\n'
            '  namespace: default\n'
            'rules:\n'
            '- apiGroups: [""]\n'
            '  resources: ["secrets"]\n'
            '  verbs: ["get", "list"]\n'
        )
        kube = _FakeKube(existing=None)
        action = _action({'state': 'present', 'definition': yaml_str})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is True
        assert kube.calls[-1][1]['obj']['kind'] == 'ClusterRole'

    def test_create_failure_returns_failed(self):
        kube = _FakeKube(existing=None, created=_err('server error'))
        action = _action({'definition': _obj()})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'server error' in result['msg']

    def test_uses_src_file(self, tmp_path):
        src = tmp_path / 'cm.yaml'
        src.write_text('apiVersion: v1\nkind: ConfigMap\nmetadata:\n'
                       '  name: from-src\n  namespace: ns\n')
        kube = _FakeKube(existing=None)
        action = _action({'src': str(src)})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is True
        assert kube.calls[-1][1]['obj']['metadata']['name'] == 'from-src'

    def test_unreadable_src_returns_failed(self):
        kube = _FakeKube()
        action = _action({'src': '/manifests/does-not-exist.yaml'})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'failed to read src' in result['msg']

    def test_minimal_manifest_built_from_kind_name(self):
        kube = _FakeKube(existing=None)
        action = _action({'kind': 'ConfigMap', 'name': 'minimal', 'namespace': 'ns',
                          'api_version': 'v1'})
        with kube.ctx():
            action.run(task_vars={})
        manifest = kube.calls[-1][1]['obj']
        assert manifest['kind'] == 'ConfigMap'
        assert manifest['metadata']['name'] == 'minimal'
        assert kube.calls[1] == ('get', dict(kind='ConfigMap', api_version='v1',
                                             name='minimal', namespace='ns'))


# ------------------------------------------------------------------ #
# ActionModule – apply / server_side_apply delegate                    #
# ------------------------------------------------------------------ #
class TestK8sApplyDelegates:
    """apply=true is genuine's own three-way merge (client side) or server-side
    apply, not a kubectl verb any more; both delegate rather than being
    re-implemented in-process."""

    def test_apply_true_delegates(self):
        action = _action({'definition': _obj(), 'apply': True})
        with mock_collection_run(FQCN, {'changed': True, 'result': {}}) as mock:
            result = action.run(task_vars={})
        mock.assert_called_once()
        assert FAST_PLUGIN_MARKER not in result

    def test_server_side_apply_delegates(self):
        action = _action({'definition': _obj(), 'apply': True,
                          'server_side_apply': {'field_manager': 'my-ctrl',
                                                'force_conflicts': True}})
        with mock_collection_run(FQCN, {'changed': True, 'result': {}}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_apply_without_genuine_fails(self, monkeypatch):
        mod = _load_plugin('k8s', plugin_dir=PLUGIN_DIR)
        monkeypatch.setattr(mod, '_load_standard_action', lambda: None)
        action = _action({'definition': _obj(), 'apply': True})
        result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'apply' in result['msg']

    def test_apply_false_stays_on_the_fast_path(self):
        """apply=false is the kubernetes.core default (create-or-patch); the fast
        path implements it, so there is nothing to delegate."""
        kube = _FakeKube(existing=None)
        action = _action({'definition': _obj(), 'apply': False})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result[FAST_PLUGIN_MARKER] is True


# ------------------------------------------------------------------ #
# ActionModule – unsupported arguments                                  #
# ------------------------------------------------------------------ #
class TestK8sUnsupportedArgs:
    def test_unsupported_arg_delegates(self):
        """append_hash changes the created object's name; the fast path must
        delegate to genuine rather than silently ignore it."""
        action = _action({'state': 'present', 'definition': _obj('c', 'ConfigMap', 'ns'),
                          'append_hash': True})
        with mock_collection_run(FQCN, {'changed': True, 'result': {}}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_binary_path_delegates(self):
        # genuine k8s has no binary_path (it is a helm_* argument); the fast path
        # no longer accepts what genuine rejects
        action = _action({'state': 'absent', 'kind': 'ConfigMap', 'name': 'c',
                          'binary_path': '/usr/local/bin/kubectl'})
        with mock_collection_run(FQCN, {'changed': False, 'result': {}}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_validate_certs_true_delegates(self):
        action = _action({'state': 'absent', 'kind': 'ConfigMap', 'name': 'c',
                          'validate_certs': True})
        with mock_collection_run(FQCN, {'changed': False, 'result': {}}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_kubeconfig_dict_delegates(self):
        action = _action({'state': 'absent', 'kind': 'ConfigMap', 'name': 'c',
                          'kubeconfig': {'apiVersion': 'v1'}})
        with mock_collection_run(FQCN, {'changed': False, 'result': {}}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_validate_certs_false_stays_fast_and_disables_verification(self):
        kube = _FakeKube(deleted=True)
        action = _action({'state': 'absent', 'kind': 'ConfigMap', 'name': 'c',
                          'namespace': 'ns', 'validate_certs': False,
                          'kubeconfig': '/k/config', 'context': 'ctx'})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result[FAST_PLUGIN_MARKER] is True
        assert kube.calls[0] == ('client_for', dict(kubeconfig='/k/config', context='ctx',
                                                    insecure=True))


# ------------------------------------------------------------------ #
# ActionModule – state: latest                                         #
# ------------------------------------------------------------------ #
class TestK8sFastPathLatest:
    def test_noop_when_patch_changes_nothing(self):
        """state=latest is idempotent like state=present."""
        kube = _FakeKube(existing=_obj(), patched=_obj())
        action = _action({'state': 'latest', 'definition': _obj()})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is False

    def test_creates_when_absent(self):
        kube = _FakeKube(existing=None)
        action = _action({'state': 'latest', 'definition': _obj()})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['changed'] is True


# ------------------------------------------------------------------ #
# ActionModule – state: absent                                         #
# ------------------------------------------------------------------ #
class TestK8sFastPathAbsent:
    def test_deletes_resource_returns_changed_true(self):
        kube = _FakeKube(deleted=True)
        action = _action({'state': 'absent', 'kind': 'ConfigMap',
                          'name': 'my-cm', 'namespace': 'default'})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is True
        assert kube.calls[1] == ('delete', dict(kind='ConfigMap', api_version='v1', name='my-cm',
                                                namespace='default', label_selectors=[],
                                                field_selectors=[]))

    def test_api_alias_selects_api_version(self):
        """`api`/`version` are genuine-argspec aliases for api_version; without
        normalization the delete silently targeted api_version=v1."""
        kube = _FakeKube(deleted=True)
        action = _action({'state': 'absent', 'kind': 'Deployment', 'name': 'web',
                          'namespace': 'default', 'api': 'apps/v1'})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert kube.calls[1][1]['api_version'] == 'apps/v1'

    def test_noop_when_not_found(self):
        kube = _FakeKube(deleted=False)
        action = _action({'state': 'absent', 'kind': 'ConfigMap',
                          'name': 'ghost', 'namespace': 'default'})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['changed'] is False

    def test_missing_kind_and_definition_returns_failed(self):
        kube = _FakeKube()
        action = _action({'state': 'absent', 'name': 'my-cm'})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'kind' in result['msg'] or 'definition' in result['msg']

    def test_absent_with_single_object_definition(self):
        kube = _FakeKube(deleted=True)
        action = _action({'state': 'absent', 'definition': _obj('my-cm', 'ConfigMap', 'default')})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is True
        assert kube.calls[1][1]['name'] == 'my-cm'

    def test_absent_with_single_object_definition_noop_when_not_found(self):
        kube = _FakeKube(deleted=False)
        action = _action({'state': 'absent', 'definition': _obj('ghost', 'ConfigMap', 'default')})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is False

    def test_absent_with_multidoc_definition(self):
        kube = _FakeKube(deleted=True)
        action = _action({'state': 'absent', 'definition': _load_template('rbac_multidoc.yml')})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is True
        assert [kw['kind'] for op, kw in kube.calls if op == 'delete'] == [
            'ServiceAccount', 'ClusterRole', 'ClusterRoleBinding']

    def test_absent_with_multidoc_definition_noop_when_all_gone(self):
        kube = _FakeKube(deleted=False)
        action = _action({'state': 'absent', 'definition': _load_template('rbac_multidoc.yml')})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is False

    def test_absent_with_definition_missing_name_returns_failed(self):
        kube = _FakeKube()
        bad_obj = {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {}}
        action = _action({'state': 'absent', 'definition': bad_obj})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'metadata.name' in result['msg']

    def test_absent_with_definition_delete_failure_returns_failed(self):
        kube = _FakeKube(delete_outcomes=[_err('forbidden')])
        action = _action({'state': 'absent', 'definition': _obj('my-cm', 'ConfigMap', 'default')})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'forbidden' in result['msg']

    def test_delete_failure_returns_failed(self):
        kube = _FakeKube(delete_outcomes=[_err('forbidden')])
        action = _action({'state': 'absent', 'kind': 'ConfigMap', 'name': 'my-cm'})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'forbidden' in result['msg']

    def test_deletes_by_label_selector(self):
        kube = _FakeKube(deleted=True)
        action = _action({'state': 'absent', 'kind': 'ConfigMap',
                          'label_selectors': ['app=test'], 'namespace': 'default'})
        with kube.ctx():
            result = action.run(task_vars={})
        assert kube.calls[1][1]['label_selectors'] == ['app=test']
        assert kube.calls[1][1]['name'] is None
        assert result['changed'] is True


# ------------------------------------------------------------------ #
# ActionModule – state: patched                                        #
# ------------------------------------------------------------------ #
class TestK8sFastPathPatched:
    def test_patches_resource(self):
        patched = _obj('my-cm')
        patched['metadata']['labels'] = {'env': 'test'}
        kube = _FakeKube(existing=_obj('my-cm'), patched=patched)
        action = _action({'state': 'patched', 'kind': 'ConfigMap',
                          'name': 'my-cm', 'namespace': 'default',
                          'definition': {'metadata': {'labels': {'env': 'test'}}}})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is True
        assert kube.ops() == ['get', 'patch']

    def test_missing_resource_is_not_created(self):
        """Genuine warns and leaves the cluster alone rather than creating."""
        kube = _FakeKube(existing=None)
        action = _action({'state': 'patched', 'kind': 'ConfigMap', 'name': 'ghost',
                          'namespace': 'default',
                          'definition': {'metadata': {'labels': {'env': 'test'}}}})
        with kube.ctx():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is False
        assert kube.ops() == ['get']                      # get only, no create
        assert 'patched' in result['warnings'][0]

    def test_missing_kind_returns_failed(self):
        kube = _FakeKube()
        action = _action({'state': 'patched', 'name': 'cm',
                          'definition': {'metadata': {}}})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'kind' in result['msg']

    def test_missing_name_returns_failed(self):
        kube = _FakeKube()
        action = _action({'state': 'patched', 'kind': 'ConfigMap',
                          'definition': {'metadata': {}}})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'name' in result['msg']

    def test_missing_definition_returns_failed(self):
        kube = _FakeKube()
        action = _action({'state': 'patched', 'kind': 'ConfigMap', 'name': 'cm'})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'definition' in result['msg']

    def test_patch_failure_returns_failed(self):
        """Every merge_type is tried; the last error surfaces."""
        kube = _FakeKube(existing=_obj('cm'), patch_outcomes=[
            _err('strategic unsupported'), _err('patch rejected')])
        action = _action({'state': 'patched', 'kind': 'ConfigMap', 'name': 'cm',
                          'definition': {'metadata': {'labels': {'x': 'y'}}}})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'patch rejected' in result['msg']

    def test_merge_type_forwarded(self):
        kube = _FakeKube(existing=_obj('cm'))
        action = _action({'state': 'patched', 'kind': 'ConfigMap', 'name': 'cm',
                          'definition': {'metadata': {}},
                          'merge_type': 'json'})
        with kube.ctx():
            action.run(task_vars={})
        assert kube.calls[-1][1]['merge_type'] == 'json'


# ------------------------------------------------------------------ #
# ActionModule – unknown state                                         #
# ------------------------------------------------------------------ #
class TestK8sFastPathUnknownState:
    def test_unknown_state_returns_failed(self):
        kube = _FakeKube()
        action = _action({'state': 'bogus', 'kind': 'ConfigMap'})
        with kube.ctx():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'unsupported state' in result['msg']


# ------------------------------------------------------------------ #
# ActionModule – fallback / delegation                                 #
# ------------------------------------------------------------------ #
class TestK8sFallback:
    def test_delegates_for_non_local(self):
        action = _action({'definition': _obj()}, local=False)
        with mock_collection_run(FQCN, {'changed': False, 'result': {}}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_delegates_for_become(self):
        action = _action({'definition': _obj()}, become=True)
        with mock_collection_run(FQCN, {'changed': False, 'result': {}}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_delegates_when_wait_set(self):
        action = _action({'definition': _obj(), 'wait': True})
        with mock_collection_run(FQCN, {'changed': False, 'result': {}}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_delegates_when_wait_condition_set(self):
        action = _action({'definition': _obj(),
                          'wait_condition': {'type': 'Ready', 'status': 'True'}})
        with mock_collection_run(FQCN, {'changed': False, 'result': {}}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_delegates_when_template_set(self):
        action = _action({'template': {'path': '/tmpl/cm.j2'}})
        with mock_collection_run(FQCN, {'changed': True, 'result': {}}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_fallback_result_is_unmarked(self):
        action = _action({'definition': _obj()}, local=False)
        with mock_collection_run(FQCN, {'changed': False, 'result': {}}):
            result = action.run(task_vars={})
        assert FAST_PLUGIN_MARKER not in result

    def test_wait_delegation_result_is_unmarked(self):
        action = _action({'definition': _obj(), 'wait': True})
        with mock_collection_run(FQCN, {'changed': False, 'result': {}}):
            result = action.run(task_vars={})
        assert FAST_PLUGIN_MARKER not in result


class TestK8sGenuineMissing:
    """The overrides now live in aflp.kubernetes_core and delegate to the genuine
    kubernetes.core collection for non-local / become tasks and for unsupported
    args (wait/template/apply). When that collection is absent, those paths fail
    with an actionable message rather than running or recursing."""

    def test_non_local_without_genuine_fails(self, monkeypatch):
        mod = _load_plugin('k8s', plugin_dir=PLUGIN_DIR)
        monkeypatch.setattr(mod, '_load_standard_action', lambda: None)
        action = _action({'definition': _obj()}, local=False)
        result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'not installed' in result['msg']

    def test_wait_without_genuine_fails(self, monkeypatch):
        mod = _load_plugin('k8s', plugin_dir=PLUGIN_DIR)
        monkeypatch.setattr(mod, '_load_standard_action', lambda: None)
        action = _action({'definition': _obj(), 'wait': True})
        result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'wait' in result['msg']
