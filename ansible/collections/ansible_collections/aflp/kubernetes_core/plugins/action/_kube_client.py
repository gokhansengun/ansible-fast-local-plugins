"""In-process Kubernetes access for the aflp.kubernetes_core fast paths.

k8s and k8s_info used to shell out to kubectl. This module replaces that with the
``kubernetes`` Python client (a hard dependency of the genuine kubernetes.core
collection, so it is present wherever the overrides can run), which removes the
kubectl binary from the fast path and the process spawn from every task.

The leading underscore keeps the aflp_kubernetes_redirect callback from treating
this file as an override; the plugins import it the way the standalone plugins
import ``_action_utils`` (sibling dir on sys.path).

Everything raises :class:`KubeError` carrying the API server's message, so the
plugins turn any failure into ``dict(failed=True, msg=...)`` the way the kubectl
RuntimeError used to.
"""

from __future__ import annotations

import json
import os

_PATCH_CONTENT_TYPES = {
    'strategic-merge': 'application/strategic-merge-patch+json',
    'strategic': 'application/strategic-merge-patch+json',
    'merge': 'application/merge-patch+json',
    'json': 'application/json-patch+json',
}


class KubeError(Exception):
    """Any failure talking to the cluster; ``str(e)`` is the message to report."""


class KubePatchUnsupported(KubeError):
    """The API server rejected the patch content type (HTTP 415); the caller
    tries the next merge_type, like kubernetes.core's update() does."""


def _exceptions():
    try:
        from kubernetes.dynamic import exceptions
    except ImportError as e:
        raise KubeError('the kubernetes Python library is required: %s' % e)
    return exceptions


def _default_kubeconfig_present():
    paths = os.environ.get('KUBECONFIG') or os.path.expanduser('~/.kube/config')
    # KUBECONFIG may list several files; one existing is enough for load_kube_config
    return any(os.path.isfile(os.path.expanduser(p)) for p in paths.split(os.pathsep) if p)


def client_for(kubeconfig=None, context=None, insecure=False):
    """Return a DynamicClient for the task's kubeconfig/context.

    Mirrors how kubernetes.core picks its config: an explicit kubeconfig path (or
    a context) loads that file; otherwise the default kubeconfig when one exists,
    else the in-cluster service account. ``insecure`` is validate_certs=false.
    """
    try:
        from kubernetes import client, config, dynamic
        from kubernetes.config.config_exception import ConfigException
    except ImportError as e:
        raise KubeError('the kubernetes Python library is required: %s' % e)

    configuration = client.Configuration()
    try:
        if kubeconfig or context or _default_kubeconfig_present():
            config.load_kube_config(config_file=kubeconfig or None, context=context or None,
                                    client_configuration=configuration)
        else:
            config.load_incluster_config(client_configuration=configuration)
    except (ConfigException, OSError) as e:
        raise KubeError('failed to load kubernetes configuration: %s' % e)
    if insecure:
        configuration.verify_ssl = False
    if not configuration.verify_ssl:
        # In-process, urllib3's warning would reach the worker's stderr and Ansible would
        # report it; the genuine module runs in its own process, where it stays hidden.
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    return dynamic.DynamicClient(client.ApiClient(configuration=configuration))


def api_error_message(exc):
    """The API server's message from a dynamic-client exception, else str(exc)."""
    body = getattr(exc, 'body', None)
    if body:
        try:
            parsed = json.loads(body)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and parsed.get('message'):
            return parsed['message']
        return body if isinstance(body, str) else str(body)
    return str(exc)


def _call(fn, not_found=None):
    """Run a client call, mapping dynamic-client errors onto KubeError.

    ``not_found`` is returned for an HTTP 404 when given (callers that treat a
    missing object as a normal outcome); otherwise 404 is an error like any other.
    """
    ex = _exceptions()
    try:
        return fn()
    except ex.NotFoundError as e:
        if not_found is not None:
            return not_found
        raise KubeError(api_error_message(e))
    except ex.DynamicApiError as e:
        if getattr(e, 'status', None) == 415:
            raise KubePatchUnsupported(api_error_message(e))
        raise KubeError(api_error_message(e))
    except KubeError:
        raise
    except Exception as e:  # transport / urllib3 / unexpected client errors
        raise KubeError(str(e))


def resource_for(client, kind, api_version):
    """Resolve kind + api_version to a dynamic Resource (discovery).

    An ambiguous match (a kind served by a resource and a subresource) picks the
    top-level resource, like kubernetes.core's find_resource().
    """
    ex = _exceptions()
    try:
        return client.resources.get(api_version=api_version, kind=kind)
    except ex.ResourceNotUniqueError:
        candidates = [r for r in client.resources.search(api_version=api_version, kind=kind)
                      if '/' not in (getattr(r, 'name', '') or '')]
        if candidates:
            return candidates[0]
        raise KubeError('ambiguous resource for kind=%s api_version=%s' % (kind, api_version))
    except ex.ResourceNotFoundError:
        raise KubeError('no resource found for kind=%s api_version=%s' % (kind, api_version))
    except ex.DynamicApiError as e:
        raise KubeError(api_error_message(e))
    except Exception as e:
        raise KubeError(str(e))


def _to_dict(obj):
    if obj is None:
        return None
    return obj.to_dict() if hasattr(obj, 'to_dict') else obj


def _selector_kwargs(label_selectors, field_selectors):
    kwargs = {}
    if label_selectors:
        kwargs['label_selector'] = ','.join(label_selectors)
    if field_selectors:
        kwargs['field_selector'] = ','.join(field_selectors)
    return kwargs


def _meta(obj):
    meta = obj.get('metadata') or {}
    return meta.get('name'), meta.get('namespace')


_MISSING = object()


def get_or_none(client, kind, api_version, name, namespace=None):
    """The live object as a dict, or None when it does not exist."""
    resource = resource_for(client, kind, api_version)
    found = _call(lambda: resource.get(name=name, namespace=namespace or None),
                  not_found=_MISSING)
    return None if found is _MISSING else _to_dict(found)


def list_objects(client, kind, api_version, namespace=None,
                 label_selectors=None, field_selectors=None):
    """Every matching object as a dict."""
    resource = resource_for(client, kind, api_version)
    kwargs = _selector_kwargs(label_selectors, field_selectors)
    response = _call(lambda: resource.get(namespace=namespace or None, **kwargs))
    data = _to_dict(response) or {}
    return list(data.get('items') or [])


def find(client, kind, api_version, name=None, namespace=None,
         label_selectors=None, field_selectors=None):
    """k8s_info semantics: the matching objects; a missing named object is []."""
    if name:
        obj = get_or_none(client, kind, api_version, name, namespace)
        return [obj] if obj is not None else []
    return list_objects(client, kind, api_version, namespace, label_selectors, field_selectors)


def create(client, obj):
    resource = resource_for(client, obj['kind'], obj.get('apiVersion') or 'v1')
    _, namespace = _meta(obj)
    return _to_dict(_call(lambda: resource.create(body=obj, namespace=namespace)))


def replace(client, obj):
    resource = resource_for(client, obj['kind'], obj.get('apiVersion') or 'v1')
    name, namespace = _meta(obj)
    return _to_dict(_call(lambda: resource.replace(body=obj, name=name, namespace=namespace)))


def patch(client, obj, merge_type):
    """PATCH with the given strategy; raises KubePatchUnsupported on HTTP 415 so
    the caller can try the next strategy."""
    content_type = _PATCH_CONTENT_TYPES.get(merge_type or 'strategic-merge')
    if content_type is None:
        raise KubeError('unsupported merge_type: %s' % merge_type)
    resource = resource_for(client, obj['kind'], obj.get('apiVersion') or 'v1')
    name, namespace = _meta(obj)
    return _to_dict(_call(lambda: resource.patch(body=obj, name=name, namespace=namespace,
                                                 content_type=content_type)))


def delete(client, kind, api_version, name=None, namespace=None,
           label_selectors=None, field_selectors=None):
    """Delete the named object or every selector match; True when something
    existed to delete (kubectl --ignore-not-found --output=name semantics)."""
    resource = resource_for(client, kind, api_version)
    if name:
        outcome = _call(lambda: resource.delete(name=name, namespace=namespace or None),
                        not_found=_MISSING)
        return outcome is not _MISSING

    if not list_objects(client, kind, api_version, namespace, label_selectors, field_selectors):
        return False
    kwargs = _selector_kwargs(label_selectors, field_selectors)
    _call(lambda: resource.delete(namespace=namespace or None, **kwargs))
    return True
