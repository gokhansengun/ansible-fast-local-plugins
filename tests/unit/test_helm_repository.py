from __future__ import annotations

import os
import sys

import pytest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '../../ansible/plugins/action_plugins')
))

from tests.conftest import (
    COLLECTION_PLUGIN_DIRS,
    FAST_PLUGIN_MARKER,
    _load_plugin,
    make_action,
    mock_collection_run,
)

PLUGIN_DIR = COLLECTION_PLUGIN_DIRS['aflp.kubernetes_core']
FQCN = 'kubernetes.core.plugins.action.helm_repository'


def _action(args, **kwargs):
    return make_action('helm_repository', args, plugin_dir=PLUGIN_DIR, **kwargs)


class TestHelmRepositoryFastPath:
    def test_adds_repo_successfully(self, tmp_path):
        fake_helm = tmp_path / 'helm'
        fake_helm.write_text('#!/bin/sh\nexit 0\n')
        fake_helm.chmod(0o755)
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts',
                          'binary_path': str(fake_helm)})
        result = action.run(task_vars={})
        assert not result.get('failed')
        assert result['changed'] is True
        assert result['repo_name'] == 'myrepo'
        assert result['repo_url'] == 'https://example.com/charts'

    def test_accepts_repo_name_alias(self, tmp_path):
        fake_helm = tmp_path / 'helm'
        fake_helm.write_text('#!/bin/sh\nexit 0\n')
        fake_helm.chmod(0o755)
        action = _action({'repo_name': 'alias-repo', 'repo_url': 'https://example.com',
                          'binary_path': str(fake_helm)})
        result = action.run(task_vars={})
        assert result['repo_name'] == 'alias-repo'

    def test_url_and_credential_aliases_stay_fast(self, tmp_path):
        """url/username/password are genuine-argspec aliases; without
        normalization they were silently dropped."""
        received = tmp_path / 'args.txt'
        fake_helm = tmp_path / 'helm'
        fake_helm.write_text(f'#!/bin/sh\necho "$@" > {received}\nexit 0\n')
        fake_helm.chmod(0o755)
        action = _action({'name': 'myrepo', 'url': 'https://example.com/charts',
                          'username': 'user', 'password': 'pass',
                          'binary_path': str(fake_helm)})
        result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result[FAST_PLUGIN_MARKER] is True
        args_out = received.read_text()
        assert 'https://example.com/charts' in args_out
        assert '--username' in args_out
        assert '--password' in args_out

    def test_unsupported_arg_delegates(self):
        """kubeconfig is honoured by genuine helm_repository but not read by the
        fast path; it must delegate rather than silently ignore it."""
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts',
                          'kubeconfig': '/kube/config'})
        with mock_collection_run(FQCN, {'changed': True}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_missing_name_returns_failed(self):
        action = _action({'repo_url': 'https://example.com/charts'})
        result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'name' in result['msg']

    def test_missing_repo_url_returns_failed(self):
        action = _action({'name': 'myrepo'})
        result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'repo_url' in result['msg']

    def test_absent_removes_repo(self, tmp_path):
        """repo_state=absent must run `helm repo remove`, not `helm repo add`."""
        received = tmp_path / 'args.txt'
        fake_helm = tmp_path / 'helm'
        fake_helm.write_text(f'#!/bin/sh\necho "$@" > {received}\nexit 0\n')
        fake_helm.chmod(0o755)
        action = _action({'name': 'myrepo', 'repo_state': 'absent',
                          'binary_path': str(fake_helm)})
        result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is True
        assert result[FAST_PLUGIN_MARKER] is True
        args_out = received.read_text()
        assert 'repo remove myrepo' in args_out
        assert 'add' not in args_out

    def test_absent_via_state_alias_without_repo_url(self, tmp_path):
        """`state` is the genuine alias for repo_state, and absent must not
        require repo_url (matches the genuine module's required_if)."""
        received = tmp_path / 'args.txt'
        fake_helm = tmp_path / 'helm'
        fake_helm.write_text(f'#!/bin/sh\necho "$@" > {received}\nexit 0\n')
        fake_helm.chmod(0o755)
        action = _action({'name': 'myrepo', 'state': 'absent',
                          'binary_path': str(fake_helm)})
        result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert 'repo remove myrepo' in received.read_text()

    def test_absent_is_idempotent_when_repo_missing(self, tmp_path):
        fake_helm = tmp_path / 'helm'
        fake_helm.write_text(
            '#!/bin/sh\necho \'Error: no repo named "myrepo" found\' >&2\nexit 1\n')
        fake_helm.chmod(0o755)
        action = _action({'name': 'myrepo', 'repo_state': 'absent',
                          'binary_path': str(fake_helm)})
        result = action.run(task_vars={})
        assert not result.get('failed'), result
        assert result['changed'] is False
        assert result[FAST_PLUGIN_MARKER] is True

    def test_absent_real_failure_returns_failed(self, tmp_path):
        fake_helm = tmp_path / 'helm'
        fake_helm.write_text('#!/bin/sh\necho "permission denied" >&2\nexit 1\n')
        fake_helm.chmod(0o755)
        action = _action({'name': 'myrepo', 'repo_state': 'absent',
                          'binary_path': str(fake_helm)})
        result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'helm repo remove failed' in result['msg']

    def test_helm_nonzero_exit_returns_failed(self, tmp_path):
        fake_helm = tmp_path / 'helm'
        fake_helm.write_text('#!/bin/sh\necho "some error" >&2\nexit 1\n')
        fake_helm.chmod(0o755)
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts',
                          'binary_path': str(fake_helm)})
        result = action.run(task_vars={})
        assert result['failed'] is True
        assert result['rc'] == 1
        assert 'some error' in result['stderr']

    def test_nonexistent_binary_path_delegates(self):
        # a binary_path that resolves to nothing is "helm missing": delegate to
        # genuine (which reports its own error) instead of failing on the exec
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts',
                          'binary_path': '/nonexistent/helm'})
        with mock_collection_run(FQCN, {'failed': True, 'msg': 'genuine ran'}) as mock:
            result = action.run(task_vars={})
        mock.assert_called_once()
        assert result['msg'] == 'genuine ran'

    def test_passes_username_and_password(self, tmp_path):
        received = tmp_path / 'args.txt'
        fake_helm = tmp_path / 'helm'
        fake_helm.write_text(f'#!/bin/sh\necho "$@" > {received}\nexit 0\n')
        fake_helm.chmod(0o755)
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts',
                          'repo_username': 'user', 'repo_password': 'pass',
                          'binary_path': str(fake_helm)})
        action.run(task_vars={})
        args_out = received.read_text()
        assert '--username' in args_out
        assert '--password' in args_out

    def test_passes_force_update_flag(self, tmp_path):
        received = tmp_path / 'args.txt'
        fake_helm = tmp_path / 'helm'
        fake_helm.write_text(f'#!/bin/sh\necho "$@" > {received}\nexit 0\n')
        fake_helm.chmod(0o755)
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts',
                          'force_update': True, 'binary_path': str(fake_helm)})
        action.run(task_vars={})
        assert '--force-update' in received.read_text()

    def test_passes_insecure_skip_tls_verify(self, tmp_path):
        received = tmp_path / 'args.txt'
        fake_helm = tmp_path / 'helm'
        fake_helm.write_text(f'#!/bin/sh\necho "$@" > {received}\nexit 0\n')
        fake_helm.chmod(0o755)
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts',
                          'insecure_skip_tls_verify': True, 'binary_path': str(fake_helm)})
        action.run(task_vars={})
        assert '--insecure-skip-tls-verify' in received.read_text()

    def test_passes_ca_cert(self, tmp_path):
        received = tmp_path / 'args.txt'
        fake_helm = tmp_path / 'helm'
        fake_helm.write_text(f'#!/bin/sh\necho "$@" > {received}\nexit 0\n')
        fake_helm.chmod(0o755)
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts',
                          'ca_cert': '/etc/ssl/ca.crt', 'binary_path': str(fake_helm)})
        action.run(task_vars={})
        assert '--ca-file' in received.read_text()

    def test_fast_path_sets_marker(self, tmp_path):
        fake_helm = tmp_path / 'helm'
        fake_helm.write_text('#!/bin/sh\nexit 0\n')
        fake_helm.chmod(0o755)
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts',
                          'binary_path': str(fake_helm)})
        result = action.run(task_vars={})
        assert result[FAST_PLUGIN_MARKER] is True

    def test_fast_path_failure_is_unmarked(self):
        action = _action({'repo_url': 'https://example.com/charts'})  # no name -> failure
        result = action.run(task_vars={})
        assert result['failed'] is True
        assert FAST_PLUGIN_MARKER not in result


class TestHelmRepositoryFallback:
    def test_delegates_for_non_local(self):
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts'},
                         local=False)
        with mock_collection_run(FQCN, {'changed': False, 'rc': 0}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_delegates_for_become(self):
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts'},
                         become=True)
        with mock_collection_run(FQCN, {'changed': False, 'rc': 0}) as mock:
            action.run(task_vars={})
        mock.assert_called_once()

    def test_fallback_result_is_unmarked(self):
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts'},
                         local=False)
        with mock_collection_run(FQCN, {'changed': False, 'rc': 0}):
            result = action.run(task_vars={})
        assert FAST_PLUGIN_MARKER not in result


class TestHelmRepositoryGenuineMissing:
    """The overrides now live in aflp.kubernetes_core and delegate to the genuine
    kubernetes.core collection for non-local / become tasks. When that collection
    is absent, a non-local task fails with an actionable message rather than
    running or recursing into itself."""

    def test_non_local_without_genuine_fails(self, monkeypatch):
        mod = _load_plugin('helm_repository', plugin_dir=PLUGIN_DIR)
        monkeypatch.setattr(mod, '_load_standard_action', lambda: None)
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts'},
                         local=False)
        result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'not installed' in result['msg']


class TestHelmRepositoryMissingBinary:
    """The provisioner image ships no helm: with the binary off PATH every task
    delegates to the genuine collection instead of failing on the exec."""

    def test_missing_helm_delegates(self):
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts'})
        with patch('shutil.which', return_value=None), \
                mock_collection_run(FQCN, {'changed': False, 'rc': 0}) as mock:
            result = action.run(task_vars={})
        mock.assert_called_once()
        assert FAST_PLUGIN_MARKER not in result

    def test_custom_binary_path_missing_delegates(self):
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts', 'binary_path': '/opt/helm/helm'})
        with patch('shutil.which', return_value=None) as which, \
                mock_collection_run(FQCN, {'changed': False, 'rc': 0}) as mock:
            action.run(task_vars={})
        which.assert_called_with('/opt/helm/helm')
        mock.assert_called_once()

    def test_strict_mode_names_the_missing_binary(self, monkeypatch):
        from ansible.errors import AnsibleActionFail
        monkeypatch.setenv('AFLP_STRICT', '1')
        monkeypatch.delenv('AFLP_DISABLE', raising=False)
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts'})
        with patch('shutil.which', return_value=None):
            with pytest.raises(AnsibleActionFail, match='helm not on PATH'):
                action.run(task_vars={})

    def test_missing_helm_without_genuine_fails(self, monkeypatch):
        mod = _load_plugin('helm_repository', plugin_dir=PLUGIN_DIR)
        monkeypatch.setattr(mod, '_load_standard_action', lambda: None)
        action = _action({'name': 'myrepo', 'repo_url': 'https://example.com/charts'})
        with patch('shutil.which', return_value=None):
            result = action.run(task_vars={})
        assert result['failed'] is True
        assert 'not on PATH' in result['msg']
