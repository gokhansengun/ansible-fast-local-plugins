from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Mapping, MutableMapping
from copy import deepcopy
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin

from ansible.errors import AnsibleActionFail
from ansible.module_utils.common.text.converters import to_native, to_text
from ansible.module_utils.urls import open_url, prepare_multipart
from ansible.plugins.action import ActionBase
from ansible.utils.display import Display

# Make sibling utilities importable without requiring action_plugins on sys.path.
_plugin_dir = os.path.dirname(os.path.abspath(__file__))
if _plugin_dir not in sys.path:
    sys.path.insert(0, _plugin_dir)
from _action_utils import _is_local, _load_builtin_action, mark_fast_result, normalize_arg_aliases, strict_guard  # noqa: E402

display = Display()

FAST_URI_VERSION = '1.1'

JSON_CANDIDATES = {'json', 'javascript'}

# Arguments the in-process fast path knows how to honour. If a task sets any
# argument outside this set (dest, src, client_cert, unix_socket, creates,
# removes, ca_path, ...), we delegate to the standard uri module so behaviour
# stays correct rather than silently ignoring it.
_SUPPORTED_ARGS = frozenset({
    'url', 'method', 'return_content', 'body', 'body_format', 'headers',
    'status_code', 'timeout', 'validate_certs', 'url_username', 'url_password',
    'force_basic_auth', 'follow_redirects', 'http_agent', 'decompress',
})

# Stock uri argspec aliases, folded onto canonical names by normalize_arg_aliases.
_ARG_ALIASES = {'user': 'url_username', 'password': 'url_password'}


def _str2bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


class ActionModule(ActionBase):
    TRANSFERS_FILES = False
    _supports_async = True

    def run(self, tmp=None, task_vars=None):
        if task_vars is None:
            task_vars = {}

        result = super().run(tmp, task_vars)
        del tmp

        conn = self._connection
        args = normalize_arg_aliases(self._task.args, _ARG_ALIASES)

        display.debug(
            'fast_uri v%s: transport=%r  _load_name=%r  class=%s.%s' % (
                FAST_URI_VERSION,
                getattr(conn, 'transport', 'N/A'),
                getattr(conn, '_load_name', 'N/A'),
                type(conn).__module__,
                type(conn).__name__,
            )
        )

        # Fall back for: non-local, become, async, check-mode, or any argument
        # the fast path does not handle (dest/src/remote_src/client_cert/...).
        # The fallback is stock's uri *action* plugin, not the bare module: it is
        # what transfers controller-side files (src, form-multipart filename) to
        # the target before running the module.
        unsupported = set(args) - _SUPPORTED_ARGS
        if (not _is_local(conn) or self._play_context.become
                or self._task.async_val or self._play_context.check_mode
                or unsupported):
            extra_reasons = []
            if unsupported:
                display.debug('fast_uri: unsupported args %r, delegating to stock' % sorted(unsupported))
                extra_reasons.append('unsupported arguments: %s' % ', '.join(sorted(unsupported)))
            else:
                display.debug('fast_uri: delegating to stock uri action')
            strict_guard(conn, self._play_context, self._task, extra_reasons=extra_reasons)
            _Standard = _load_builtin_action('uri').ActionModule
            return _Standard(
                self._task, self._connection, self._play_context,
                self._loader, self._templar, self._shared_loader_obj,
            ).run(task_vars=task_vars)

        if str(args.get('body_format', 'raw')).lower() == 'form-multipart':
            args = dict(args, body=self._resolve_multipart_files(args.get('body')))

        return mark_fast_result(self._run_local(args, result))

    def _resolve_multipart_files(self, body):
        """Mirror stock's uri action for form-multipart: a part given by
        ``filename`` (and no ``content``) names a controller file, looked up in
        the role/play ``files/`` search path. Stock copies it to the target's tmp
        dir; on a local connection the controller file *is* the target file, so
        the resolved path is used as-is (the part's filename is its basename
        either way)."""
        if not isinstance(body, Mapping):
            raise AnsibleActionFail(
                'body must be mapping, cannot be type %s' % body.__class__.__name__
            )
        new_body = deepcopy(body)
        for value in new_body.values():
            if not isinstance(value, MutableMapping):
                continue
            filename = value.get('filename')
            if not filename or value.get('content'):
                continue
            value['filename'] = self._find_needle('files', filename)
        return new_body

    def _run_local(self, args, result):
        display.debug('fast_uri: local connection, using in-process open_url')

        url = args.get('url')
        if not url:
            return dict(failed=True, msg='url is required')

        method = str(args.get('method', 'GET')).upper()
        return_content = _str2bool(args.get('return_content', False))
        validate_certs = _str2bool(args.get('validate_certs', True), default=True)
        force_basic_auth = _str2bool(args.get('force_basic_auth', False))
        follow_redirects = args.get('follow_redirects', 'safe')
        timeout = int(args.get('timeout', 30))  # stock argspec: type=int
        decompress = _str2bool(args.get('decompress', True), default=True)
        http_agent = args.get('http_agent', 'ansible-httpget')
        body_format = str(args.get('body_format', 'raw')).lower()

        headers = dict(args.get('headers') or {})
        try:
            data = self._encode_body(args.get('body'), body_format, headers)
        except (TypeError, ValueError) as e:
            if body_format != 'form-multipart':
                raise
            # stock's module reports a malformed multipart body this way
            return dict(failed=True, msg='failed to parse body as form-multipart: %s' % to_native(e))

        # Stock uri declares status_code as type=list, elements=int, so
        # AnsibleModule's check_type_list splits a comma-separated string
        # ("200,204") into a list before coercing each element to int. The
        # fast path skips argspec, so replicate that here.
        status_code = args.get('status_code', [200])
        if isinstance(status_code, str):
            status_code = status_code.split(',')
        elif not isinstance(status_code, (list, tuple)):
            status_code = [status_code]
        status_code = [int(str(x).strip()) for x in status_code]

        start = time.time()
        try:
            resp_info, body = self._request(
                url, method, data, headers, timeout, validate_certs,
                args.get('url_username'), args.get('url_password'),
                force_basic_auth, follow_redirects, http_agent, decompress,
            )
        except URLError as e:
            return dict(failed=True, url=url, status=-1,
                        elapsed=int(time.time() - start),
                        msg='Request failed: %s' % to_native(e))
        except Exception as e:
            return dict(failed=True, url=url, status=-1,
                        elapsed=int(time.time() - start),
                        msg='Request failed: %s' % to_native(e))
        elapsed = int(time.time() - start)

        status = int(resp_info['status'])
        final_url = resp_info.get('url', url)

        # Lowercase + underscore every header key (dashes break templating).
        uresp = {}
        for key, value in resp_info.items():
            uresp[key.replace('-', '_').lower()] = value
        uresp['url'] = final_url
        uresp['status'] = status
        uresp['elapsed'] = elapsed
        uresp['changed'] = False
        uresp['redirected'] = final_url != url
        uresp.setdefault('msg', 'OK (%s bytes)' % len(body or b''))
        if 'location' in uresp:
            uresp['location'] = urljoin(url, uresp['location'])

        content_type = uresp.get('content_type', 'application/octet-stream')
        u_content = to_text(body, encoding=self._charset(content_type)) if body is not None else ''

        if self._maybe_json(content_type) and u_content:
            try:
                uresp['json'] = json.loads(u_content)
            except Exception:
                pass

        if return_content:
            uresp['content'] = u_content

        if status not in status_code:
            uresp['failed'] = True
            uresp['msg'] = 'Status code was %s and not %s: %s' % (
                status, status_code, uresp.get('msg', ''))

        result.update(uresp)
        return result

    def _request(self, url, method, data, headers, timeout, validate_certs,
                 url_username, url_password, force_basic_auth, follow_redirects,
                 http_agent, decompress=True):
        """Perform the HTTP request, returning (info_dict, body_bytes).

        A non-2xx response arrives as an HTTPError, which is itself a readable
        response — we treat it as a normal result so status_code can accept it.
        """
        try:
            r = open_url(
                url, data=data, headers=headers, method=method,
                timeout=timeout, validate_certs=validate_certs,
                url_username=url_username, url_password=url_password,
                force_basic_auth=force_basic_auth,
                follow_redirects=follow_redirects, http_agent=http_agent,
                decompress=decompress,
            )
            info = {'status': r.getcode(), 'url': r.geturl()}
            info.update({k: v for k, v in r.headers.items()})
            return info, r.read()
        except HTTPError as e:
            info = {'status': e.code, 'url': getattr(e, 'url', None) or url,
                    'msg': to_native(e)}
            if e.headers:
                info.update({k: v for k, v in e.headers.items()})
            try:
                body = e.read()
            except Exception:
                body = b''
            return info, body

    @staticmethod
    def _encode_body(body, body_format, headers):
        if body is None:
            return None
        has_ct = any(h.lower() == 'content-type' for h in headers)
        if body_format == 'json':
            if not has_ct:
                headers['Content-Type'] = 'application/json'
            if isinstance(body, (dict, list)):
                return json.dumps(body).encode('utf-8')
            return to_native(body).encode('utf-8')
        if body_format == 'form-urlencoded':
            if not has_ct:
                headers['Content-Type'] = 'application/x-www-form-urlencoded'
            if isinstance(body, dict):
                return urlencode(body).encode('utf-8')
            if isinstance(body, (list, tuple)):
                return urlencode(list(body)).encode('utf-8')
            return to_native(body).encode('utf-8')
        if body_format == 'form-multipart':
            # Same builder as the stock module; it owns the boundary, so its
            # Content-Type always wins (stock documents it as not overridable).
            content_type, data = prepare_multipart(body)
            for key in [k for k in headers if k.lower() == 'content-type']:
                del headers[key]
            headers['Content-Type'] = content_type
            return data
        # raw
        if isinstance(body, bytes):
            return body
        return to_native(body).encode('utf-8')

    @staticmethod
    def _maybe_json(content_type):
        sub_type = content_type.split(';')[0].split('/')[-1].lower()
        if '+' in sub_type:
            sub_type = sub_type.partition('+')[2]
        return sub_type in JSON_CANDIDATES

    @staticmethod
    def _charset(content_type):
        for part in content_type.split(';')[1:]:
            part = part.strip()
            if part.lower().startswith('charset='):
                return part.split('=', 1)[1].strip() or 'utf-8'
        return 'utf-8'
