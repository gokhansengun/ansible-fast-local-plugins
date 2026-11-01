from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '../../ansible/plugins/action_plugins')
))

import find_next_helm_release_number as mod
from tests.conftest import FAST_PLUGIN_MARKER, _load_plugin, make_action

# make_action loads the plugin under its own cache key, so fast-path tests patch
# the helper on that instance, not on the plainly imported `mod`.
_plugin = _load_plugin('find_next_helm_release_number')


def _versions(versions):
    """Patch the cluster query of the plugin instance make_action uses."""
    return patch.object(_plugin, '_release_versions', return_value=[str(v) for v in versions])


def test_plugin_does_not_shell_out():
    # in-process via the kubernetes client; the provisioner image carries no kubectl
    assert not hasattr(mod, 'subprocess')


class TestReleaseVersions:
    """_release_versions is the one place that touches the cluster: the same
    label query kubectl used to run, through CoreV1Api."""

    def _secret(self, labels):
        secret = MagicMock()
        secret.metadata.labels = labels
        return secret

    def test_lists_deployed_release_secrets_and_returns_version_labels(self, monkeypatch):
        import kubernetes
        api = MagicMock()
        api.list_namespaced_secret.return_value.items = [
            self._secret({'name': 'r', 'status': 'deployed', 'version': '2'}),
            self._secret({'name': 'r', 'status': 'deployed', 'version': '3'}),
        ]
        monkeypatch.setattr(kubernetes.config, 'load_kube_config', lambda **kw: None)
        monkeypatch.setattr(kubernetes.client, 'CoreV1Api', lambda *a, **kw: api)
        monkeypatch.setenv('KUBECONFIG', '/some/config')
        assert mod._release_versions('r', 'ns') == ['2', '3']
        api.list_namespaced_secret.assert_called_once_with(
            'ns', label_selector='name=r,status=deployed')

    def test_api_error_raises_runtime_error(self, monkeypatch):
        import kubernetes
        api = MagicMock()
        api.list_namespaced_secret.side_effect = kubernetes.client.ApiException(
            status=403, reason='Forbidden')
        monkeypatch.setattr(kubernetes.config, 'load_kube_config', lambda **kw: None)
        monkeypatch.setattr(kubernetes.client, 'CoreV1Api', lambda *a, **kw: api)
        monkeypatch.setenv('KUBECONFIG', '/some/config')
        with pytest.raises(RuntimeError, match='Forbidden'):
            mod._release_versions('r', 'ns')

    def test_in_cluster_config_when_no_kubeconfig(self, monkeypatch, tmp_path):
        import kubernetes
        calls = []
        monkeypatch.delenv('KUBECONFIG', raising=False)
        monkeypatch.setenv('HOME', str(tmp_path))  # no ~/.kube/config
        monkeypatch.setattr(kubernetes.config, 'load_incluster_config',
                            lambda **kw: calls.append('incluster'))
        api = MagicMock()
        api.list_namespaced_secret.return_value.items = []
        monkeypatch.setattr(kubernetes.client, 'CoreV1Api', lambda *a, **kw: api)
        assert mod._release_versions('r', 'ns') == []
        assert calls == ['incluster']


class TestGetCurrentVersion:
    def test_single_version(self):
        with patch.object(mod, '_release_versions', return_value=['3']):
            assert mod._get_current_version('myrelease', 'mynamespace') == 3

    def test_multiple_versions_returns_highest(self):
        with patch.object(mod, '_release_versions', return_value=['1', '3', '2']):
            assert mod._get_current_version('myrelease', 'mynamespace') == 3

    def test_no_versions_returns_none(self):
        with patch.object(mod, '_release_versions', return_value=[]):
            assert mod._get_current_version('myrelease', 'mynamespace') is None

    def test_query_failure_raises(self):
        with patch.object(mod, '_release_versions', side_effect=RuntimeError('connection refused')):
            with pytest.raises(RuntimeError, match='connection refused'):
                mod._get_current_version('myrelease', 'mynamespace')

    def test_non_integer_version_raises(self):
        with patch.object(mod, '_release_versions', return_value=['badvalue']):
            with pytest.raises(RuntimeError, match='non-integer'):
                mod._get_current_version('myrelease', 'mynamespace')

    def test_missing_version_label_raises(self):
        with patch.object(mod, '_release_versions', return_value=[None]):
            with pytest.raises(RuntimeError, match='non-integer'):
                mod._get_current_version('myrelease', 'mynamespace')


class TestFindNextHelmReleaseNumberFastPath:
    def test_returns_next_version(self):
        action = make_action('find_next_helm_release_number', {
            'release_name': 'myrelease',
            'namespace': 'mynamespace',
        })
        with _versions([3]) as query:
            result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['current_version'] == 3
        assert result['next_version'] == 4
        assert result['changed'] is False
        query.assert_called_once_with('myrelease', 'mynamespace')

    def test_no_existing_release_returns_version_1(self):
        action = make_action('find_next_helm_release_number', {
            'release_name': 'newrelease',
            'namespace': 'mynamespace',
        })
        with _versions([]):
            result = action.run(task_vars={})
        assert result['current_version'] == 0
        assert result['next_version'] == 1

    def test_picks_highest_of_multiple_versions(self):
        action = make_action('find_next_helm_release_number', {
            'release_name': 'myrelease',
            'namespace': 'mynamespace',
        })
        with _versions([1, 5, 3]):
            result = action.run(task_vars={})
        assert result['current_version'] == 5
        assert result['next_version'] == 6

    def test_missing_release_name_returns_failed(self):
        action = make_action('find_next_helm_release_number', {'namespace': 'ns'})
        result = action.run(task_vars={})
        assert result.get('failed') is True

    def test_missing_namespace_returns_failed(self):
        action = make_action('find_next_helm_release_number', {'release_name': 'r'})
        result = action.run(task_vars={})
        assert result.get('failed') is True

    def test_query_failure_returns_failed(self):
        action = make_action('find_next_helm_release_number', {
            'release_name': 'r',
            'namespace': 'ns',
        })
        with patch.object(_plugin, '_release_versions', side_effect=RuntimeError('not found')):
            result = action.run(task_vars={})
        assert result.get('failed') is True
        assert 'not found' in result['msg']

    def test_result_has_modified_at(self):
        action = make_action('find_next_helm_release_number', {
            'release_name': 'r',
            'namespace': 'ns',
        })
        with _versions([1]):
            result = action.run(task_vars={})
        assert isinstance(result.get('modified_at'), int)
        assert result['modified_at'] > 0

    def test_fast_path_sets_marker(self):
        action = make_action('find_next_helm_release_number', {
            'release_name': 'r', 'namespace': 'ns',
        })
        with _versions([1]):
            result = action.run(task_vars={})
        assert result[FAST_PLUGIN_MARKER] is True

    def test_fast_path_failure_is_unmarked(self):
        action = make_action('find_next_helm_release_number', {'namespace': 'ns'})  # no release_name
        result = action.run(task_vars={})
        assert result.get('failed') is True
        assert FAST_PLUGIN_MARKER not in result


class TestFindNextHelmFallback:
    def test_delegates_for_non_local(self):
        action = make_action('find_next_helm_release_number', {
            'release_name': 'r',
            'namespace': 'ns',
        }, local=False)
        with patch.object(action, '_execute_module', return_value={'changed': False}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_fallback_result_is_unmarked(self):
        action = make_action('find_next_helm_release_number', {
            'release_name': 'r', 'namespace': 'ns',
        }, local=False)
        with patch.object(action, '_execute_module', return_value={'changed': False}):
            result = action.run(task_vars={})
        assert FAST_PLUGIN_MARKER not in result
