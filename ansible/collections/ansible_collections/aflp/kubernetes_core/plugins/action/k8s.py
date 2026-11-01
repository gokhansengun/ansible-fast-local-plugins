from __future__ import annotations

import json
import os
import sys

import yaml

from ansible.module_utils.common.text.converters import to_native
from ansible.plugins.action import ActionBase
from ansible.utils.display import Display

# Make the sibling client helper importable without requiring this dir on sys.path.
_plugin_dir = os.path.dirname(os.path.abspath(__file__))
if _plugin_dir not in sys.path:
    sys.path.insert(0, _plugin_dir)
import _kube_client as _kube  # noqa: E402

display = Display()

FAST_K8S_VERSION = '2.0'

# Patch strategies kubernetes.core's update() tries, in order, when the task
# sets no merge_type.
_DEFAULT_MERGE_TYPES = ('strategic-merge', 'merge')

# diff_objects() in kubernetes.core treats a difference confined to these
# metadata keys as "no meaningful change"; _objects_match mirrors that.
_VOLATILE_METADATA = ('generation', 'resourceVersion')

# Genuine kubernetes.core k8s argspec aliases (module_utils/args_common.py plus
# the module's own delete_all), folded onto canonical names at the top of run().
# Keep in sync with the pinned kubernetes.core version (requirements.yml).
_ARG_ALIASES = {
    'api': 'api_version', 'version': 'api_version',
    'definition': 'resource_definition', 'inline': 'resource_definition',
    'all': 'delete_all',
    'verify_ssl': 'validate_certs', 'ssl_ca_cert': 'ca_cert',
    'cert_file': 'client_cert', 'key_file': 'client_key',
}


# Arguments the in-process fast path honours (canonical names; aliases are
# folded first). Anything else delegates to the genuine collection so its
# behaviour is preserved rather than silently ignored. wait/wait_condition/
# template/apply/server_side_apply are listed because dedicated gates below
# delegate them, validate_certs is conditional (an explicit true also
# delegates), and kubeconfig only as a path (genuine also accepts a dict).
_SUPPORTED_ARGS = frozenset({
    'state', 'kind', 'api_version', 'name', 'namespace', 'resource_definition',
    'src', 'kubeconfig', 'context', 'force', 'label_selectors',
    'field_selectors', 'merge_type', 'server_side_apply', 'validate_certs',
    'wait', 'wait_condition', 'template', 'apply',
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
    """Import the genuine kubernetes.core k8s action plugin class for delegation.

    These fast plugins live in the separate `aflp.kubernetes_core` collection and
    are routed onto the `kubernetes.core.k8s` action by the
    `aflp_kubernetes_redirect` callback, so this import resolves to the *genuine*
    collection (a real installed dependency), never back to ourselves. Returns
    None only when that collection is absent, in which case the caller fails with
    an actionable message.
    """
    try:
        from ansible_collections.kubernetes.core.plugins.action.k8s import ActionModule as _Standard
    except ImportError:
        return None
    return _Standard


def _to_manifest_str(definition):
    """Convert a dict/list/JSON-string/YAML-string definition to a JSON string.

    Accepts dicts and lists directly, JSON strings, and YAML strings (as
    produced by lookup('template', ...) or lookup('file', ...)).
    Raises ValueError if the input cannot be parsed or does not represent a
    mapping or sequence.
    """
    if isinstance(definition, (dict, list)):
        return json.dumps(definition)
    if isinstance(definition, str):
        try:
            parsed = json.loads(definition)
            return json.dumps(parsed)
        except json.JSONDecodeError:
            pass
        try:
            docs = [d for d in yaml.safe_load_all(definition) if d is not None]
        except yaml.YAMLError:
            raise ValueError('definition string is not valid JSON or YAML')
        if not docs or not all(isinstance(d, (dict, list)) for d in docs):
            raise ValueError('definition string is not valid JSON or YAML')
        if len(docs) == 1:
            return json.dumps(docs[0])
        return json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': docs})
    raise ValueError(
        'definition must be a dict, list, or JSON string, got %s' % type(definition).__name__
    )


def _objects_from_definition(definition):
    """Return a flat list of resource dicts from a definition value.

    Handles single objects, plain lists of objects, Kubernetes List objects, and
    multi-document YAML (which _to_manifest_str already wraps in a List).
    Raises ValueError if the definition cannot be parsed.
    """
    obj = json.loads(_to_manifest_str(definition))
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict) and obj.get('kind') == 'List':
        return obj.get('items') or []
    return [obj]


def _resolve_objects(definition, src, kind, api_version, name, namespace):
    """Return the resource dicts a present/patched task operates on.

    Mirrors kubernetes.core's create_definitions(): the definition (or the src
    file) supplies the objects, and the task's kind/api_version/name/namespace
    fill in whatever each manifest leaves out.  With no definition and no src,
    the arguments alone build a minimal manifest.
    Raises ValueError if the definition cannot be parsed, OSError if src cannot
    be read.
    """
    if definition is not None:
        objects = _objects_from_definition(definition)
    elif src:
        # The fast path only runs on a local connection, so src is on this host.
        with open(src) as f:
            objects = _objects_from_definition(f.read())
    else:
        objects = [{}]

    resolved = []
    for obj in objects:
        if not isinstance(obj, dict):
            raise ValueError('each definition item must be a mapping, got %s'
                             % type(obj).__name__)
        obj = dict(obj)
        if api_version:
            obj.setdefault('apiVersion', api_version)
        if kind:
            obj.setdefault('kind', kind)
        meta = dict(obj.get('metadata') or {})
        if name:
            meta.setdefault('name', name)
        if namespace:
            meta.setdefault('namespace', namespace)
        obj['metadata'] = meta
        resolved.append(obj)
    return resolved


def _merge_types(merge_type):
    """Return the ordered patch strategies to try.

    Mirrors kubernetes.core's update(): the task's merge_type list, or
    strategic-merge then merge when it is unset.
    """
    types = [t for t in _as_list(merge_type) if t]
    return types or list(_DEFAULT_MERGE_TYPES)


def _without_volatile_metadata(obj):
    if not isinstance(obj, dict):
        return obj
    stripped = dict(obj)
    meta = stripped.get('metadata')
    if isinstance(meta, dict):
        meta = dict(meta)
        for key in _VOLATILE_METADATA:
            meta.pop(key, None)
        stripped['metadata'] = meta
    return stripped


def _objects_match(before, after):
    """True when two versions of a resource are equivalent.

    Mirrors kubernetes.core's diff_objects(): a difference confined to
    metadata.generation / metadata.resourceVersion is not a change.
    """
    return _without_volatile_metadata(before) == _without_volatile_metadata(after)


def mark_fast_result(result):
    """Stamp a successful fast-path result so tests can confirm the in-process
    override handled the task (the delegated fallback returns it absent)."""
    if isinstance(result, dict) and not result.get('failed'):
        result.setdefault('__produced_by_fast_plugin', True)
    return result


class ActionModule(ActionBase):
    TRANSFERS_FILES = False

    def _delegate(self, task_vars, standard_cls):
        std = standard_cls(
            self._task, self._connection, self._play_context,
            self._loader, self._templar, self._shared_loader_obj,
        )
        return std.run(task_vars=task_vars)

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
            'fast_k8s v%s: transport=%r  _load_name=%r  class=%s.%s' % (
                FAST_K8S_VERSION,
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
                display.debug('fast_k8s: unsupported args %r, delegating' % sorted(unsupported))
            _strict_guard(conn, self._play_context, extra_reasons=extra_reasons)
            display.debug('fast_k8s: non-local/become/unsupported args, delegating to collection plugin')
            _Standard = _load_standard_action()
            if _Standard is not None:
                return self._delegate(task_vars, _Standard)
            if unsupported:
                return dict(failed=True, msg=(
                    'kubernetes.core.k8s: arguments not supported by the fast local '
                    'override (%s), and the genuine kubernetes.core collection is not '
                    'installed to delegate to.' % ', '.join(sorted(unsupported))))
            if not _is_local(conn):
                return dict(failed=True, msg=(
                    'kubernetes.core.k8s is provided by the fast local override, '
                    'which only supports local connections, and the genuine '
                    'kubernetes.core collection is not installed to delegate to. '
                    'Run the task on the controller (e.g. delegate_to: localhost) '
                    'or install the genuine kubernetes.core collection.'
                ))
            display.warning(
                'fast_k8s: become cannot be honoured because no genuine '
                'kubernetes.core collection is installed; continuing with the '
                'in-process fast path (become has no effect on API calls)'
            )

        # wait/template need logic not worth reimplementing, and apply (client-side
        # three-way merge against last-applied-configuration, or server-side apply)
        # is genuine's own implementation, not a kubectl verb any more; delegate.
        delegated = []
        if _bool_arg(args.get('wait')) or args.get('wait_condition') or args.get('template'):
            delegated.append('wait/wait_condition/template')
        if _bool_arg(args.get('apply')) or args.get('server_side_apply'):
            delegated.append('apply/server_side_apply')
        if delegated:
            _strict_guard(conn, self._play_context, extra_reasons=delegated)
            display.debug('fast_k8s: %s set, delegating to collection plugin' % ', '.join(delegated))
            _Standard = _load_standard_action()
            if _Standard is None:
                return dict(failed=True, msg=(
                    'kubernetes.core.k8s: %s are not supported by the fast local '
                    'override and no genuine kubernetes.core collection is installed '
                    'to fall back to' % ', '.join(delegated)))
            return self._delegate(task_vars, _Standard)

        return mark_fast_result(self._run_local(args, result))

    def _run_local(self, args, result):
        display.debug('fast_k8s: local connection, calling the API server in-process')

        state = args.get('state', 'present')
        kind = args.get('kind')
        api_version = args.get('api_version', 'v1')
        name = args.get('name')
        namespace = args.get('namespace')
        definition = args.get('definition') or args.get('resource_definition')
        src = args.get('src')
        force = _bool_arg(args.get('force', False))
        label_selectors = _as_list(args.get('label_selectors'))
        field_selectors = _as_list(args.get('field_selectors'))
        merge_type = args.get('merge_type')

        try:
            client = _kube.client_for(
                kubeconfig=args.get('kubeconfig'),
                context=args.get('context'),
                insecure=_bool_arg(args.get('validate_certs')) is False,
            )
        except _kube.KubeError as e:
            return dict(failed=True, msg=to_native(e))

        # ------------------------------------------------------------------ #
        # state: absent                                                        #
        # ------------------------------------------------------------------ #
        if state == 'absent':
            if kind:
                # Explicit kind/name/namespace (or selectors).
                try:
                    changed = _kube.delete(
                        client, kind=kind, api_version=api_version, name=name,
                        namespace=namespace, label_selectors=label_selectors,
                        field_selectors=field_selectors,
                    )
                except _kube.KubeError as e:
                    return dict(failed=True, msg=to_native(e))
                result.update(dict(changed=changed, result={}))
                return result

            if definition is not None:
                # Derive what to delete from the definition (mirrors official module).
                try:
                    objects = _objects_from_definition(definition)
                except ValueError as e:
                    return dict(failed=True, msg=to_native(e))
                changed = False
                for obj in objects:
                    obj_kind = obj.get('kind')
                    obj_api_version = obj.get('apiVersion', 'v1')
                    obj_name = (obj.get('metadata') or {}).get('name')
                    obj_namespace = (obj.get('metadata') or {}).get('namespace')
                    if not obj_kind or not obj_name:
                        return dict(failed=True,
                                    msg='each definition item must have kind and metadata.name')
                    try:
                        changed = _kube.delete(
                            client, kind=obj_kind, api_version=obj_api_version,
                            name=obj_name, namespace=obj_namespace,
                        ) or changed
                    except _kube.KubeError as e:
                        return dict(failed=True, msg=to_native(e))
                result.update(dict(changed=changed, result={}))
                return result

            return dict(failed=True, msg='one of kind or definition is required for state=absent')

        # ------------------------------------------------------------------ #
        # state: present / latest / patched                                   #
        # ------------------------------------------------------------------ #
        if state in ('present', 'latest', 'patched'):
            if definition is None and not src and not kind:
                return dict(failed=True, msg='one of definition, src, or kind is required')
            if state == 'patched' and definition is None:
                return dict(failed=True, msg='definition is required for state=patched')

            try:
                objects = _resolve_objects(definition, src, kind, api_version,
                                           name, namespace)
            except ValueError as e:
                return dict(failed=True, msg=to_native(e))
            except OSError as e:
                return dict(failed=True, msg='failed to read src %s: %s' % (src, to_native(e)))

            results = []
            for obj in objects:
                obj_result = self._reconcile_object(
                    client, obj, state=state, force=force, merge_type=merge_type,
                )
                if obj_result.get('failed'):
                    return obj_result
                results.append(obj_result)

            # Result shape mirrors kubernetes.core's run_module(): a single
            # definition returns its own result, several return a results list.
            if len(results) == 1:
                result.update(results[0])
            else:
                result.update(dict(
                    changed=any(r['changed'] for r in results),
                    result={'results': results},
                ))
            return result

        return dict(failed=True, msg='unsupported state: %s' % state)

    def _reconcile_object(self, client, obj, state, force, merge_type):
        """Bring one object to the desired state the way kubernetes.core does.

        Mirrors perform_action(): create when the resource is absent, replace
        (a PUT) when force=true, otherwise patch with each merge_type in turn.
        A patch only touches the fields the manifest carries; nothing here
        prunes what the manifest omits (that is apply's three-way merge, which
        delegates to genuine).
        """
        kind = obj.get('kind')
        api_version = obj.get('apiVersion') or 'v1'
        meta = obj.get('metadata') or {}
        name = meta.get('name')
        namespace = meta.get('namespace')

        if not kind:
            return dict(failed=True, msg=(
                'kind is required: set it in the definition or as a task argument'))
        if state == 'patched' and not name:
            return dict(failed=True, msg=(
                'name is required for state=patched: set metadata.name in the '
                'definition or pass the name argument'))

        existing = None
        if name:
            try:
                existing = _kube.get_or_none(client, kind, api_version, name, namespace)
            except _kube.KubeError as e:
                return dict(failed=True, msg=to_native(e))

        if existing is None:
            if state == 'patched':
                # Genuine warns and leaves the cluster alone rather than creating.
                return dict(changed=False, result={}, warnings=[
                    "resource 'kind=%s,name=%s' was not found but will not be "
                    "created as 'state' parameter has been set to 'patched'"
                    % (kind, name)])
            try:
                created = _kube.create(client, obj)
            except _kube.KubeError as e:
                return dict(failed=True, msg=to_native(e))
            return dict(changed=True, result=created, method='create')

        if force:
            try:
                replaced = _kube.replace(client, obj)
            except _kube.KubeError as e:
                return dict(failed=True, msg=to_native(e))
            return dict(changed=not _objects_match(existing, replaced),
                        result=replaced, method='replace')

        error = None
        for strategy in _merge_types(merge_type):
            try:
                patched = _kube.patch(client, obj, strategy)
            except _kube.KubeError as e:
                # e.g. strategic-merge is unsupported for a CRD (HTTP 415): try the next.
                error = e
                continue
            return dict(changed=not _objects_match(existing, patched),
                        result=patched, method='update')
        return dict(failed=True, msg=to_native(error))
