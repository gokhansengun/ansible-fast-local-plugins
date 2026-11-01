from __future__ import annotations

import importlib.util
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '../../ansible/plugins/action_plugins')
))

# Load the collection plugin module directly so we can test its helpers.
_PLUGIN_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..',
                 'ansible', 'collections', 'ansible_collections',
                 'aflp', 'kubernetes_core', 'plugins', 'action', 'k8s_info.py')
)
_spec = importlib.util.spec_from_file_location('_aflp_k8s_info', _PLUGIN_PATH)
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
FQCN = 'kubernetes.core.plugins.action.k8s_info'


def _action(args, **kwargs):
    return make_action('k8s_info', args, plugin_dir=PLUGIN_DIR, **kwargs)


class _FakeCluster:
    """Stand-in for the _kube_client module functions the plugin calls.

    ``find`` records its arguments and returns ``items`` (or raises ``error``);
    ``client_for`` records how the client was configured.
    """

    def __init__(self, items=None, error=None):
        self.items = items if items is not None else []
        self.error = error
        self.client = object()
        self.client_calls = []
        self.find_calls = []

    def client_for(self, **kwargs):
        self.client_calls.append(kwargs)
        return self.client

    def find(self, client, **kwargs):
        assert client is self.client
        self.find_calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return list(self.items)

    def patch(self):
        return patch.multiple(_mod._kube, client_for=self.client_for, find=self.find)


# ------------------------------------------------------------------ #
# no kubectl                                                          #
# ------------------------------------------------------------------ #
def test_plugin_does_not_shell_out():
    # the fast path is in-process via the kubernetes client; the provisioner
    # image carries no kubectl, so a subprocess here would be a regression
    assert not hasattr(_mod, 'subprocess')
    assert 'binary_path' not in _mod._SUPPORTED_ARGS


# ------------------------------------------------------------------ #
# argspec coercion helpers (_as_list mirrors type=list check_type_list) #
# ------------------------------------------------------------------ #
class TestArgspecCoercion:
    def test_as_list_passes_through_list(self):
        assert _mod._as_list(['a=1', 'b=2']) == ['a=1', 'b=2']

    def test_as_list_none_is_empty(self):
        assert _mod._as_list(None) == []

    def test_as_list_comma_string_is_split(self):
        # stock argspec (type=list) comma-splits a bare string; without this the
        # fast path would hand the client a list of single characters.
        assert _mod._as_list('app=foo,tier=bar') == ['app=foo', 'tier=bar']

    def test_as_list_single_string_is_wrapped(self):
        assert _mod._as_list('app=foo') == ['app=foo']

    def test_selector_string_reaches_client_as_a_list(self):
        cluster = _FakeCluster()
        action = _action({'kind': 'Pod', 'label_selectors': 'app=foo,tier=bar'})
        with cluster.patch():
            action.run(task_vars={})
        assert cluster.find_calls[0]['label_selectors'] == ['app=foo', 'tier=bar']


# ------------------------------------------------------------------ #
# ActionModule fast path                                               #
# ------------------------------------------------------------------ #
class TestK8sInfoFastPath:
    def test_returns_resources_list(self):
        items = [{'kind': 'Pod', 'metadata': {'name': 'p1'}}]
        cluster = _FakeCluster(items)
        action = _action({'kind': 'Pod', 'namespace': 'default'})
        with cluster.patch():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is False
        assert result['api_found'] is True
        assert len(result['resources']) == 1
        assert result['resources'][0]['metadata']['name'] == 'p1'
        call = cluster.find_calls[0]
        assert call['kind'] == 'Pod' and call['namespace'] == 'default'
        assert call['api_version'] == 'v1'

    def test_api_alias_selects_api_version(self):
        """`api`/`version` are genuine-argspec aliases for api_version; without
        normalization the query silently targeted api_version=v1."""
        cluster = _FakeCluster()
        action = _action({'kind': 'Deployment', 'api': 'apps/v1'})
        with cluster.patch():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert cluster.find_calls[0]['api_version'] == 'apps/v1'

    def test_missing_kind_returns_failed(self):
        action = _action({'namespace': 'default'})
        result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'kind' in result['msg']

    def test_api_failure_returns_failed(self):
        cluster = _FakeCluster(error=_mod._kube.KubeError('server unreachable'))
        action = _action({'kind': 'Pod'})
        with cluster.patch():
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'server unreachable' in result['msg']

    def test_config_failure_returns_failed(self):
        action = _action({'kind': 'Pod'})
        with patch.object(_mod._kube, 'client_for',
                          side_effect=_mod._kube.KubeError('failed to load kubernetes configuration')):
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'configuration' in result['msg']

    def test_named_resource_not_found_returns_empty_resources(self):
        # Regression: `until: r.resources | length == 0` failed with
        # "object of type 'dict' has no attribute 'resources'" because a NotFound
        # for a named resource was returned as a failure (no resources key)
        # instead of resources: [] like genuine kubernetes.core.k8s_info does.
        # _kube_client.find maps that NotFound onto []; the plugin must pass it on.
        cluster = _FakeCluster(items=[])
        action = _action({'kind': 'Pod', 'name': 'secret-unsealer-0', 'namespace': 'default'})
        with cluster.patch():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['resources'] == []
        assert result['changed'] is False
        assert result[FAST_PLUGIN_MARKER] is True

    def test_name_and_selectors_forwarded(self):
        cluster = _FakeCluster()
        action = _action({'kind': 'Pod', 'name': 'specific-pod', 'namespace': 'default',
                          'label_selectors': ['app=web', 'env=prod'],
                          'field_selectors': ['status.phase=Running']})
        with cluster.patch():
            action.run(task_vars={})
        call = cluster.find_calls[0]
        assert call['name'] == 'specific-pod'
        assert call['label_selectors'] == ['app=web', 'env=prod']
        assert call['field_selectors'] == ['status.phase=Running']

    def test_kubeconfig_and_context_configure_the_client(self):
        cluster = _FakeCluster()
        action = _action({'kind': 'Pod', 'kubeconfig': '/home/user/.kube/config',
                          'context': 'my-context'})
        with cluster.patch():
            action.run(task_vars={})
        assert cluster.client_calls == [
            {'kubeconfig': '/home/user/.kube/config', 'context': 'my-context', 'insecure': False}]

    def test_fast_path_sets_marker(self):
        cluster = _FakeCluster([{'kind': 'Pod', 'metadata': {'name': 'p1'}}])
        action = _action({'kind': 'Pod', 'namespace': 'default'})
        with cluster.patch():
            result = action.run(task_vars={})
        assert result[FAST_PLUGIN_MARKER] is True

    def test_fast_path_failure_is_unmarked(self):
        action = _action({'namespace': 'default'})  # no kind -> failure
        result = action.run(task_vars={})
        assert result['failed'] is True
        assert FAST_PLUGIN_MARKER not in result


class TestK8sInfoUnsupportedArgs:
    def test_unsupported_arg_delegates(self):
        action = _action({'kind': 'Pod', 'wait': True})
        with mock_collection_run(FQCN, {'changed': False, 'resources': []}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_binary_path_delegates(self):
        # genuine k8s_info has no binary_path (it is a helm_* argument); the fast
        # path no longer accepts what genuine rejects
        action = _action({'kind': 'Pod', 'binary_path': '/usr/local/bin/kubectl'})
        with mock_collection_run(FQCN, {'changed': False, 'resources': []}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_validate_certs_true_delegates(self):
        action = _action({'kind': 'Pod', 'validate_certs': True})
        with mock_collection_run(FQCN, {'changed': False, 'resources': []}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_kubeconfig_dict_delegates(self):
        # genuine accepts the kubeconfig's content as a dict; the fast path only a path
        action = _action({'kind': 'Pod', 'kubeconfig': {'apiVersion': 'v1', 'clusters': []}})
        with mock_collection_run(FQCN, {'changed': False, 'resources': []}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_validate_certs_false_stays_fast_and_disables_verification(self):
        cluster = _FakeCluster()
        action = _action({'kind': 'Pod', 'validate_certs': False})
        with cluster.patch():
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result[FAST_PLUGIN_MARKER] is True
        assert cluster.client_calls[0]['insecure'] is True


class TestK8sInfoGenuineMissing:
    """The overrides now live in aflp.kubernetes_core and delegate to the genuine
    kubernetes.core collection for non-local / become tasks. When that collection
    is absent, a non-local task fails with an actionable message rather than
    running or recursing into itself."""

    def test_non_local_without_genuine_fails(self, monkeypatch):
        mod = _load_plugin('k8s_info', plugin_dir=PLUGIN_DIR)
        monkeypatch.setattr(mod, '_load_standard_action', lambda: None)
        action = _action({'kind': 'Node', 'api_version': 'v1', 'name': 'x'}, local=False)
        result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'not installed' in result['msg']
