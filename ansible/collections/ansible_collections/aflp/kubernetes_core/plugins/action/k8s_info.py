from __future__ import annotations

import os
import sys

from ansible.module_utils.common.text.converters import to_native
from ansible.plugins.action import ActionBase
from ansible.utils.display import Display

# Make the sibling client helper importable without requiring this dir on sys.path.
_plugin_dir = os.path.dirname(os.path.abspath(__file__))
if _plugin_dir not in sys.path:
    sys.path.insert(0, _plugin_dir)
import _kube_client as _kube  # noqa: E402

display = Display()

FAST_K8S_INFO_VERSION = '2.0'

# Genuine kubernetes.core k8s_info argspec aliases (module_utils/args_common.py),
# folded onto canonical names at the top of run(). Keep in sync with the pinned
# kubernetes.core version (requirements.yml).
_ARG_ALIASES = {
    'api': 'api_version', 'version': 'api_version',
    'verify_ssl': 'validate_certs', 'ssl_ca_cert': 'ca_cert',
    'cert_file': 'client_cert', 'key_file': 'client_key',
}


# Arguments the in-process fast path honours (canonical names; aliases are
# folded first). Anything else delegates to the genuine collection so its
# behaviour is preserved rather than silently ignored. validate_certs is
# conditional (an explicit true also delegates), and kubeconfig only as a path
# (genuine also accepts the file's content as a dict).
_SUPPORTED_ARGS = frozenset({
    'kind', 'api_version', 'name', 'namespace', 'label_selectors',
    'field_selectors', 'kubeconfig', 'context', 'validate_certs',
})


def _bool_arg(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def _as_list(value):
    # Mirror AnsibleModule's check_type_list (type=list): a bare string is
    # comma-split, a scalar is wrapped, a list passes through. The fast path
    # skips argspec, so callers must coerce list-typed args themselves.
    if isinstance(value, (list, tuple)):
        return list(value)
    if value is None:
        return []
    if isinstance(value, str):
        return [v for v in value.split(',')]
    return [value]


def _is_local(connection):
    # AFLP_DISABLE kill-switch: force fallback to the genuine kubernetes.core plugin.
    if os.environ.get('AFLP_DISABLE', '').strip().lower() in ('1', 'true', 'yes', 'on'):
        return False
    if getattr(connection, 'transport', None) == 'local':
        return True
    load_name = getattr(connection, '_load_name', '') or ''
    if load_name == 'local' or load_name.endswith('.local'):
        return True
    if 'connection.local' in type(connection).__module__:
        return True
    return False


def _strict_guard(connection, play_context, extra_reasons=None):
    # AFLP_STRICT: raise rather than fall back to the genuine collection, so an
    # unintended k8s task in a local-only run is caught. AFLP_DISABLE (the global
    # kill-switch) is an intentional fallback and suppresses this.
    truthy = ('1', 'true', 'yes', 'on')
    if (os.environ.get('AFLP_STRICT', '').strip().lower() in truthy
            and os.environ.get('AFLP_DISABLE', '').strip().lower() not in truthy):
        reasons = []
        if not _is_local(connection):
            reasons.append('non-local connection')
        if getattr(play_context, 'become', False):
            reasons.append('become')
        if extra_reasons:
            if isinstance(extra_reasons, str):
                extra_reasons = [extra_reasons]
            reasons.extend(extra_reasons)
        reason = ', '.join(reasons) or 'an unsupported argument'
        from ansible.errors import AnsibleActionFail
        raise AnsibleActionFail(
            'AFLP_STRICT: this kubernetes.core task would fall back to the genuine '
            'collection (%s); refusing because AFLP_STRICT is set.' % reason)


def _load_standard_action():
    """Import the genuine kubernetes.core k8s_info action plugin class for delegation.

    These fast plugins live in the separate `aflp.kubernetes_core` collection and
    are routed onto the `kubernetes.core.k8s_info` action by the
    `aflp_kubernetes_redirect` callback, so this import resolves to the *genuine*
    collection (a real installed dependency), never back to ourselves. Returns
    None only when that collection is absent, in which case the caller fails with
    an actionable message.
    """
    try:
        from ansible_collections.kubernetes.core.plugins.action.k8s_info import ActionModule as _Standard
    except ImportError:
        return None
    return _Standard


def mark_fast_result(result):
    """Stamp a successful fast-path result so tests can confirm the in-process
    override handled the task (the delegated fallback returns it absent)."""
    if isinstance(result, dict) and not result.get('failed'):
        result.setdefault('__produced_by_fast_plugin', True)
    return result


class ActionModule(ActionBase):
    TRANSFERS_FILES = False

    def run(self, tmp=None, task_vars=None):
        if task_vars is None:
            task_vars = {}

        result = super().run(tmp, task_vars)
        del tmp

        conn = self._connection
        args = dict(self._task.args)
        for alias, canonical in _ARG_ALIASES.items():
            if alias in args and canonical not in args:
                args[canonical] = args.pop(alias)

        display.debug(
            'fast_k8s_info v%s: transport=%r  _load_name=%r  class=%s.%s' % (
                FAST_K8S_INFO_VERSION,
                getattr(conn, 'transport', 'N/A'),
                getattr(conn, '_load_name', 'N/A'),
                type(conn).__module__,
                type(conn).__name__,
            )
        )

        unsupported = set(args) - _SUPPORTED_ARGS
        # validate_certs=false switches TLS verification off on the client; an
        # explicit true would have to *enforce* verification over whatever the
        # kubeconfig says, which only the genuine client does.
        if _bool_arg(args.get('validate_certs')):
            unsupported = unsupported | {'validate_certs'}
        # genuine also takes the kubeconfig's content as a dict; the fast path only a path
        if args.get('kubeconfig') is not None and not isinstance(args.get('kubeconfig'), str):
            unsupported = unsupported | {'kubeconfig'}
        if not _is_local(conn) or self._play_context.become or unsupported:
            extra_reasons = None
            if unsupported:
                extra_reasons = ['unsupported arguments: %s' % ', '.join(sorted(unsupported))]
                display.debug('fast_k8s_info: unsupported args %r, delegating' % sorted(unsupported))
            _strict_guard(conn, self._play_context, extra_reasons=extra_reasons)
            display.debug('fast_k8s_info: non-local/become/unsupported args, delegating to collection plugin')
            _Standard = _load_standard_action()
            if _Standard is not None:
                std = _Standard(
                    self._task, conn, self._play_context,
                    self._loader, self._templar, self._shared_loader_obj,
                )
                return std.run(task_vars=task_vars)
            if not _is_local(conn):
                return dict(failed=True, msg=(
                    'kubernetes.core.k8s_info is provided by the fast local override, '
                    'which only supports local connections, and the genuine '
                    'kubernetes.core collection is not installed to delegate to. '
                    'Run the task on the controller (e.g. delegate_to: localhost) '
                    'or install the genuine kubernetes.core collection.'
                ))
            if unsupported:
                return dict(failed=True, msg=(
                    'kubernetes.core.k8s_info: arguments not supported by the fast local '
                    'override (%s), and the genuine kubernetes.core collection is not '
                    'installed to delegate to.' % ', '.join(sorted(unsupported))))
            display.warning(
                'fast_k8s_info: become cannot be honoured because no genuine '
                'kubernetes.core collection is installed; continuing with the '
                'in-process fast path (become has no effect on API queries)'
            )

        return mark_fast_result(self._run_local(args, result))

    def _run_local(self, args, result):
        display.debug('fast_k8s_info: local connection, querying the API server in-process')

        kind = args.get('kind')
        if not kind:
            return dict(failed=True, msg='kind is required')

        try:
            client = _kube.client_for(
                kubeconfig=args.get('kubeconfig'),
                context=args.get('context'),
                insecure=_bool_arg(args.get('validate_certs')) is False,
            )
            resources = _kube.find(
                client,
                kind=kind,
                api_version=args.get('api_version') or 'v1',
                name=args.get('name'),
                namespace=args.get('namespace'),
                label_selectors=_as_list(args.get('label_selectors')),
                field_selectors=_as_list(args.get('field_selectors')),
            )
        except _kube.KubeError as e:
            return dict(failed=True, msg=to_native(e))

        result.update(dict(changed=False, api_found=True, resources=resources))
        return result
