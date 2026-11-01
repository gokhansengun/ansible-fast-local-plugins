from __future__ import annotations

import os
import sys
import time

from ansible.module_utils.common.text.converters import to_native
from ansible.plugins.action import ActionBase
from ansible.utils.display import Display

# Make sibling utilities importable without requiring action_plugins on sys.path.
_plugin_dir = os.path.dirname(os.path.abspath(__file__))
if _plugin_dir not in sys.path:
    sys.path.insert(0, _plugin_dir)
from _action_utils import _is_local, mark_fast_result, strict_guard  # noqa: E402

display = Display()

FAST_FIND_NEXT_HELM_RELEASE_NUMBER_VERSION = '2.0'


def _release_versions(release_name, namespace):
    """The `version` label of every deployed Helm release Secret of release_name.

    In-process via the kubernetes client (no kubectl): the same query as
    `kubectl get secrets -l name=<release>,status=deployed`. The kubeconfig is
    resolved the way kubectl does it, KUBECONFIG / ~/.kube/config, else the
    in-cluster service account. Raises RuntimeError on any failure.
    """
    try:
        from kubernetes import client, config
        from kubernetes.config.config_exception import ConfigException
    except ImportError as e:
        raise RuntimeError('the kubernetes Python library is required: %s' % to_native(e))

    configuration = client.Configuration()
    try:
        if os.environ.get('KUBECONFIG') or os.path.isfile(os.path.expanduser('~/.kube/config')):
            config.load_kube_config(client_configuration=configuration)
        else:
            config.load_incluster_config(client_configuration=configuration)
    except (ConfigException, OSError) as e:
        raise RuntimeError('failed to load kubernetes configuration: %s' % to_native(e))

    api = client.CoreV1Api(client.ApiClient(configuration=configuration))
    try:
        secrets = api.list_namespaced_secret(
            namespace, label_selector='name=%s,status=deployed' % release_name)
    except client.ApiException as e:
        raise RuntimeError('%s %s' % (e.status, e.reason) if e.status else to_native(e))
    except Exception as e:
        raise RuntimeError(to_native(e))

    return [(secret.metadata.labels or {}).get('version') for secret in secrets.items]


def _get_current_version(release_name, namespace):
    versions = []
    for raw in _release_versions(release_name, namespace):
        # a release Secret without a version label is as unexpected as a
        # non-integer one (kubectl printed <none> there and we rejected it)
        try:
            versions.append(int(str(raw).strip()))
        except (TypeError, ValueError):
            raise RuntimeError('unexpected non-integer version label: %r' % (raw,))
    if not versions:
        return None
    return sorted(versions, reverse=True)[0]


class ActionModule(ActionBase):
    TRANSFERS_FILES = False

    def run(self, tmp=None, task_vars=None):
        if task_vars is None:
            task_vars = {}

        result = super().run(tmp, task_vars)
        del tmp

        conn = self._connection
        args = self._task.args

        display.debug(
            'fast_find_next_helm_release_number v%s: transport=%r  _load_name=%r  class=%s.%s' % (
                FAST_FIND_NEXT_HELM_RELEASE_NUMBER_VERSION,
                getattr(conn, 'transport', 'N/A'),
                getattr(conn, '_load_name', 'N/A'),
                type(conn).__module__,
                type(conn).__name__,
            )
        )

        if not _is_local(conn):
            display.debug('fast_find_next_helm_release_number: non-local, delegating to module')
            strict_guard(conn, self._play_context, self._task)
            return self._execute_module(task_vars=task_vars, wrap_async=self._task.async_val)

        return mark_fast_result(self._run_local(args, result))

    def _run_local(self, args, result):
        display.debug('fast_find_next_helm_release_number: local connection, running in-process')

        release_name = args.get('release_name')
        namespace = args.get('namespace')

        if not release_name or not namespace:
            return dict(failed=True, msg='release_name and namespace are required')

        try:
            current_version = _get_current_version(release_name, namespace)
        except Exception as e:
            return dict(failed=True, msg='failed to query helm secrets: %s' % to_native(e))

        result.update(dict(
            changed=False,
            current_version=current_version if current_version is not None else 0,
            next_version=current_version + 1 if current_version is not None else 1,
            modified_at=int(time.time()),
        ))
        return result
