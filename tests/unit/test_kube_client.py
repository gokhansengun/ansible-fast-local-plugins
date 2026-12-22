"""Unit tests for the shared in-process client helper of aflp.kubernetes_core.

A fake DynamicClient stands in for the cluster: ``resources.get`` returns a fake
resource whose get/create/replace/patch/delete are MagicMocks, so each helper's
call shape and error mapping can be asserted without a cluster. The dynamic
client's own exception classes are used for the error paths.
"""
from __future__ import annotations

import importlib.util
import json
import os
from unittest.mock import MagicMock

import pytest

from kubernetes.client.rest import ApiException
from kubernetes.dynamic import exceptions as ex

_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..',
                 'ansible', 'collections', 'ansible_collections',
                 'aflp', 'kubernetes_core', 'plugins', 'action', '_kube_client.py')
)
_spec = importlib.util.spec_from_file_location('_kube_client', _PATH)
kube = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kube)


def _api_error(status, message=None, reason=None):
    """A dynamic-client error of the class the status maps to, with a JSON body."""
    body = json.dumps({'message': message}) if message else None
    base = ApiException(status=status, reason=reason or 'err')
    base.body = body
    base.headers = {'Content-Type': 'application/json'} if body else None
    return ex.api_exception(base)


class _Instance:
    """A ResourceInstance stand-in: to_dict() returns the wrapped dict."""

    def __init__(self, data):
        self._data = data

    def to_dict(self):
        return self._data


def _cluster(resource=None):
    client = MagicMock()
    resource = resource if resource is not None else MagicMock()
    client.resources.get.return_value = resource
    return client, resource


def _obj(name='cm', kind='ConfigMap', namespace='ns', **extra):
    o = {'apiVersion': 'v1', 'kind': kind, 'metadata': {'name': name, 'namespace': namespace}}
    o.update(extra)
    return o


# ------------------------------------------------------------------ #
# resource_for                                                         #
# ------------------------------------------------------------------ #
class TestResourceFor:
    def test_resolves_kind_and_api_version(self):
        client, resource = _cluster()
        assert kube.resource_for(client, 'Deployment', 'apps/v1') is resource
        client.resources.get.assert_called_once_with(api_version='apps/v1', kind='Deployment')

    def test_ambiguous_match_prefers_top_level_resource(self):
        client, _ = _cluster()
        client.resources.get.side_effect = ex.ResourceNotUniqueError()
        sub = MagicMock(); sub.name = 'deployments/scale'
        top = MagicMock(); top.name = 'deployments'
        client.resources.search.return_value = [sub, top]
        assert kube.resource_for(client, 'Deployment', 'apps/v1') is top

    def test_unknown_kind_is_a_kube_error(self):
        client, _ = _cluster()
        client.resources.get.side_effect = ex.ResourceNotFoundError()
        with pytest.raises(kube.KubeError, match='no resource found for kind=Foo'):
            kube.resource_for(client, 'Foo', 'v1')

    def test_discovery_api_error_carries_server_message(self):
        client, _ = _cluster()
        client.resources.get.side_effect = _api_error(403, 'forbidden by policy')
        with pytest.raises(kube.KubeError, match='forbidden by policy'):
            kube.resource_for(client, 'Pod', 'v1')


# ------------------------------------------------------------------ #
# api_error_message                                                    #
# ------------------------------------------------------------------ #
class TestApiErrorMessage:
    def test_json_body_message(self):
        assert kube.api_error_message(_api_error(409, 'already exists')) == 'already exists'

    def test_plain_body(self):
        e = _api_error(500)
        e.body = 'plain text'
        assert kube.api_error_message(e) == 'plain text'

    def test_no_body_falls_back_to_str(self):
        assert kube.api_error_message(RuntimeError('boom')) == 'boom'


# ------------------------------------------------------------------ #
# find / get_or_none / list_objects                                    #
# ------------------------------------------------------------------ #
class TestFind:
    def test_named_object_is_wrapped_in_a_list(self):
        client, resource = _cluster()
        resource.get.return_value = _Instance(_obj('p1', kind='Pod'))
        out = kube.find(client, 'Pod', 'v1', name='p1', namespace='ns')
        assert out == [_obj('p1', kind='Pod')]
        resource.get.assert_called_once_with(name='p1', namespace='ns')

    def test_named_object_not_found_is_empty_list(self):
        # genuine k8s_info returns resources: [] for a missing named object, so
        # `until: r.resources | length == 0` keeps working
        client, resource = _cluster()
        resource.get.side_effect = _api_error(404, 'pods "p1" not found')
        assert kube.find(client, 'Pod', 'v1', name='p1') == []

    def test_list_returns_items_with_selectors_joined(self):
        client, resource = _cluster()
        resource.get.return_value = _Instance({'items': [_obj('a'), _obj('b')]})
        out = kube.find(client, 'ConfigMap', 'v1', namespace='ns',
                        label_selectors=['app=web', 'env=prod'],
                        field_selectors=['metadata.name=a'])
        assert [o['metadata']['name'] for o in out] == ['a', 'b']
        resource.get.assert_called_once_with(
            namespace='ns', label_selector='app=web,env=prod', field_selector='metadata.name=a')

    def test_list_without_namespace_or_selectors(self):
        client, resource = _cluster()
        resource.get.return_value = _Instance({'items': []})
        assert kube.find(client, 'Namespace', 'v1') == []
        resource.get.assert_called_once_with(namespace=None)

    def test_list_api_error_is_a_kube_error(self):
        client, resource = _cluster()
        resource.get.side_effect = _api_error(401, 'Unauthorized')
        with pytest.raises(kube.KubeError, match='Unauthorized'):
            kube.find(client, 'Pod', 'v1')

    def test_transport_error_is_a_kube_error(self):
        client, resource = _cluster()
        resource.get.side_effect = ConnectionError('server unreachable')
        with pytest.raises(kube.KubeError, match='server unreachable'):
            kube.find(client, 'Pod', 'v1')

    def test_get_or_none(self):
        client, resource = _cluster()
        resource.get.return_value = _Instance(_obj())
        assert kube.get_or_none(client, 'ConfigMap', 'v1', 'cm', 'ns') == _obj()
        resource.get.side_effect = _api_error(404, 'not found')
        assert kube.get_or_none(client, 'ConfigMap', 'v1', 'cm', 'ns') is None


# ------------------------------------------------------------------ #
# create / replace / patch                                             #
# ------------------------------------------------------------------ #
class TestWrite:
    def test_create_posts_body_in_its_namespace(self):
        client, resource = _cluster()
        resource.create.return_value = _Instance(_obj())
        assert kube.create(client, _obj()) == _obj()
        resource.create.assert_called_once_with(body=_obj(), namespace='ns')
        client.resources.get.assert_called_once_with(api_version='v1', kind='ConfigMap')

    def test_create_conflict_carries_server_message(self):
        client, resource = _cluster()
        resource.create.side_effect = _api_error(409, 'configmaps "cm" already exists')
        with pytest.raises(kube.KubeError, match='already exists'):
            kube.create(client, _obj())

    def test_replace_puts_by_name(self):
        client, resource = _cluster()
        resource.replace.return_value = _Instance(_obj())
        kube.replace(client, _obj())
        resource.replace.assert_called_once_with(body=_obj(), name='cm', namespace='ns')

    @pytest.mark.parametrize('merge_type, content_type', [
        (None, 'application/strategic-merge-patch+json'),
        ('strategic-merge', 'application/strategic-merge-patch+json'),
        ('merge', 'application/merge-patch+json'),
        ('json', 'application/json-patch+json'),
    ])
    def test_patch_content_type_per_merge_type(self, merge_type, content_type):
        client, resource = _cluster()
        resource.patch.return_value = _Instance(_obj())
        kube.patch(client, _obj(), merge_type)
        resource.patch.assert_called_once_with(
            body=_obj(), name='cm', namespace='ns', content_type=content_type)

    def test_patch_unsupported_media_type_is_distinct(self):
        # a CRD rejecting strategic-merge: the caller tries the next merge_type
        client, resource = _cluster()
        resource.patch.side_effect = _api_error(415, 'the body of the request was in an unknown format')
        with pytest.raises(kube.KubePatchUnsupported):
            kube.patch(client, _obj(), 'strategic-merge')

    def test_patch_unknown_merge_type_is_a_kube_error(self):
        client, resource = _cluster()
        with pytest.raises(kube.KubeError, match='unsupported merge_type'):
            kube.patch(client, _obj(), 'bogus')
        resource.patch.assert_not_called()


# ------------------------------------------------------------------ #
# delete                                                               #
# ------------------------------------------------------------------ #
class TestDelete:
    def test_named_delete_returns_true(self):
        client, resource = _cluster()
        assert kube.delete(client, 'ConfigMap', 'v1', name='cm', namespace='ns') is True
        resource.delete.assert_called_once_with(name='cm', namespace='ns')

    def test_named_delete_not_found_returns_false(self):
        # kubectl --ignore-not-found semantics: absent is idempotent, not an error
        client, resource = _cluster()
        resource.delete.side_effect = _api_error(404, 'not found')
        assert kube.delete(client, 'ConfigMap', 'v1', name='cm', namespace='ns') is False

    def test_named_delete_other_error_raises(self):
        client, resource = _cluster()
        resource.delete.side_effect = _api_error(403, 'forbidden')
        with pytest.raises(kube.KubeError, match='forbidden'):
            kube.delete(client, 'ConfigMap', 'v1', name='cm')

    def test_selector_delete_with_no_match_returns_false_without_deleting(self):
        client, resource = _cluster()
        resource.get.return_value = _Instance({'items': []})
        assert kube.delete(client, 'Pod', 'v1', namespace='ns', label_selectors=['app=x']) is False
        resource.delete.assert_not_called()

    def test_selector_delete_with_matches_deletes_collection(self):
        client, resource = _cluster()
        resource.get.return_value = _Instance({'items': [_obj('a', kind='Pod')]})
        assert kube.delete(client, 'Pod', 'v1', namespace='ns',
                           label_selectors=['app=x'], field_selectors=['status.phase=Failed']) is True
        resource.delete.assert_called_once_with(
            namespace='ns', label_selector='app=x', field_selector='status.phase=Failed')


# ------------------------------------------------------------------ #
# client_for                                                           #
# ------------------------------------------------------------------ #
class TestClientFor:
    def test_explicit_kubeconfig_and_context(self, monkeypatch):
        import kubernetes
        calls = []
        monkeypatch.setattr(kubernetes.config, 'load_kube_config',
                            lambda **kw: calls.append(('kube', kw)))
        monkeypatch.setattr(kubernetes.dynamic, 'DynamicClient', lambda api: ('dyn', api))
        kube.client_for(kubeconfig='/k/config', context='ctx')
        assert calls[0][0] == 'kube'
        assert calls[0][1]['config_file'] == '/k/config'
        assert calls[0][1]['context'] == 'ctx'

    def test_default_kubeconfig_when_present(self, monkeypatch):
        import kubernetes
        calls = []
        monkeypatch.setattr(kube, '_default_kubeconfig_present', lambda: True)
        monkeypatch.setattr(kubernetes.config, 'load_kube_config',
                            lambda **kw: calls.append(kw))
        monkeypatch.setattr(kubernetes.dynamic, 'DynamicClient', lambda api: api)
        kube.client_for()
        assert calls[0]['config_file'] is None and calls[0]['context'] is None

    def test_in_cluster_when_no_kubeconfig(self, monkeypatch):
        import kubernetes
        calls = []
        monkeypatch.setattr(kube, '_default_kubeconfig_present', lambda: False)
        monkeypatch.setattr(kubernetes.config, 'load_incluster_config',
                            lambda **kw: calls.append('incluster'))
        monkeypatch.setattr(kubernetes.dynamic, 'DynamicClient', lambda api: api)
        kube.client_for()
        assert calls == ['incluster']

    def test_insecure_disables_verification(self, monkeypatch):
        import kubernetes
        monkeypatch.setattr(kube, '_default_kubeconfig_present', lambda: True)
        monkeypatch.setattr(kubernetes.config, 'load_kube_config', lambda **kw: None)
        captured = {}
        monkeypatch.setattr(kubernetes.dynamic, 'DynamicClient',
                            lambda api: captured.setdefault('api', api))
        kube.client_for(insecure=True)
        assert captured['api'].configuration.verify_ssl is False

    @pytest.mark.parametrize('insecure, kubeconfig_verifies, warned', [
        (True, True, False),    # validate_certs=false
        (False, False, False),  # insecure-skip-tls-verify in the kubeconfig
        (False, True, True),    # verification on: the warning stays enabled
    ])
    def test_insecure_request_warning_silenced_only_when_unverified(
            self, monkeypatch, insecure, kubeconfig_verifies, warned):
        import warnings

        import kubernetes
        import urllib3

        def load(client_configuration, **kw):
            client_configuration.verify_ssl = kubeconfig_verifies
        monkeypatch.setattr(kube, '_default_kubeconfig_present', lambda: True)
        monkeypatch.setattr(kubernetes.config, 'load_kube_config', load)
        monkeypatch.setattr(kubernetes.dynamic, 'DynamicClient', lambda api: api)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            kube.client_for(insecure=insecure)
            warnings.warn('unverified', urllib3.exceptions.InsecureRequestWarning)
        assert bool(caught) is warned

    def test_config_failure_is_a_kube_error(self, monkeypatch):
        import kubernetes
        from kubernetes.config.config_exception import ConfigException
        monkeypatch.setattr(kube, '_default_kubeconfig_present', lambda: False)

        def boom(**kw):
            raise ConfigException('Service host/port is not set.')
        monkeypatch.setattr(kubernetes.config, 'load_incluster_config', boom)
        with pytest.raises(kube.KubeError, match='failed to load kubernetes configuration'):
            kube.client_for()

    def test_kubeconfig_env_with_several_files(self, monkeypatch, tmp_path):
        one = tmp_path / 'a'
        one.write_text('')
        monkeypatch.setenv('KUBECONFIG', '%s%s%s' % (tmp_path / 'missing', os.pathsep, one))
        assert kube._default_kubeconfig_present() is True
        monkeypatch.setenv('KUBECONFIG', str(tmp_path / 'missing'))
        assert kube._default_kubeconfig_present() is False
