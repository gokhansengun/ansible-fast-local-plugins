# CLAUDE.md — project guide for Claude Code

## What this project is

Performance-optimised Ansible **action plugins** for a local-connection-only controller. Every plugin checks whether the connection is local (`_is_local()`); if so it executes in-process (no SSH, no subprocess spawning a new Python interpreter). If not, it falls back transparently to the equivalent standard Ansible module or action plugin.

Plugins live in `ansible/plugins/action_plugins/`. They are not an Ansible collection — they are standalone `.py` files loaded via `action_plugins` in `ansible.cfg`.

---

## Key patterns

### The local/fallback gate

Every plugin's `run()` starts with this:

```python
if not _is_local(conn) or self._play_context.become:
    return self._execute_module(task_vars=task_vars, ...)  # or instantiate _Standard
```

`_is_local()` is in `_action_utils.py`. It checks `connection.transport`, `connection._load_name`, and `type(connection).__module__`. Setting `conn.transport = 'local'` in tests is sufficient to trigger the fast path.

### Global kill-switch (`AFLP_DISABLE`)

`_is_local()` first consults `_fast_disabled()` (also in `_action_utils.py`), which returns True when the `AFLP_DISABLE` env var is truthy (`1`/`true`/`yes`/`on`). When set, `_is_local()` returns False for *every* connection, so all 8 standalone plugins delegate to stock — an operator can turn the whole fast path off (debugging "is a fast plugin the culprit?", or A/B parity checks) without touching config or playbooks. The env is read at gate time, so it can change between runs. Because the fast path never runs under the switch, results are unmarked, so the summary callback reports `fast=0 fallback=N` (a built-in confirmation the switch took effect). The five `kubernetes.core` overrides live in the separate `aflp.kubernetes_core` collection (see *kubernetes.core overrides* below) and can't import `_action_utils`, so each carries the same inline `AFLP_DISABLE` check at the top of its own `_is_local()` — keep those in sync with the shared one. Under the switch they behave like the standalone plugins but delegate to the **genuine `kubernetes.core` collection** (a real installed dependency) rather than to ansible-core: the task still runs, unmarked, via the upstream plugin. (Only if the genuine collection is absent does a non-local task fail with an actionable message instead.) So unlike the old directory-shadow design, the parity set's `AFLP_DISABLE` stock baseline is now meaningful for these too, though they remain out of the parity set because their output is cluster/service-bound, not deterministic.

### Strict mode (`AFLP_STRICT`)

`strict_guard(connection, play_context, task=None)` in `_action_utils.py` raises `AnsibleActionFail` (with a best-effort reason — non-local / become / check_mode / async / "unsupported arguments") when `AFLP_STRICT` is truthy, so an *unintended* fallback fails the task instead of silently running slow. It is **called at the top of every plugin's fallback branch**, right before the delegate (the `_execute_module(...)` or `_Standard = _load_builtin_action(...)` line) — all 14 standalone plugins import and call it. It is a no-op when `AFLP_STRICT` is unset (so it never affects normal runs or existing tests), and `_fast_disabled()` suppresses it (AFLP_DISABLE is an intentional fallback; the two are not meant to be combined). The five `kubernetes.core` overrides define a self-contained `_strict_guard()` (alongside their own `_is_local()`) and call it at their delegation points — keep these in sync with the shared one. When adding a new plugin, add a `strict_guard(conn, self._play_context, self._task)` call to each of its fallback branches.

### Argspec aliases (`normalize_arg_aliases`)

Stock modules resolve argspec aliases (`uri`'s `user` → `url_username`, `stat`'s `checksum` → `checksum_algorithm`, `helm_info`'s `namespace` → `release_namespace`, ...) inside `AnsibleModule`, which action plugins never run — so a fast plugin sees the raw task keys. Unhandled, an aliased task either looks "unsupported" to a whitelist gate (needless fallback — how this was found: 76 `uri` fallbacks from `user:`/`password:`) or, worse, has the argument **silently ignored** by plugins without a whitelist (`stat`, the k8s overrides). Every plugin whose stock counterpart has aliases therefore folds them at the top of `run()` via `normalize_arg_aliases(self._task.args, _ARG_ALIASES)` from `_action_utils.py` (the five `kubernetes.core` overrides inline the same 4-line fold, self-contained as usual; their maps mirror the **pinned** genuine collection's argspecs — re-check on a version bump). If a task sets both an alias and its canonical name, the alias is deliberately left in place so a whitelist gate falls back and the stock module applies its own precedence rules. When adding a plugin, check the stock module's argspec (including `argument_spec.update`/dict-style specs in module_utils) for `aliases=` and add a `_ARG_ALIASES` map.

### Unsupported-arg gates (`_SUPPORTED_ARGS`)

A fast path that implements only a subset of its stock counterpart's arguments must carry a `_SUPPORTED_ARGS` frozenset (canonical names — aliases are folded first) and delegate whenever `set(args) - _SUPPORTED_ARGS` is non-empty, passing the unsupported names to the strict guard via `extra_reasons`. Without the gate an unimplemented argument is *silently ignored* — the task runs fast, reports ok, carries the marker, and did something different from stock (this is how `stat`'s `checksum:` produced sha1 and `helm_info`'s `namespace:` queried the wrong namespace before the alias work). `uri`, `get_url`, `lineinfile`, `stat`, `hashivault_read`, and all five `kubernetes.core` overrides now gate this way; keep each set exactly in sync with what its `_run_local` reads. Values can gate conditionally where only some are reproducible in-process — `k8s`/`k8s_info` honour `validate_certs=false` (kubectl `--insecure-skip-tls-verify`) but delegate an explicit `true`, since enforcing verification over the kubeconfig is something only the genuine client can do.

### Argspec type coercion (`type=bool` / `type=int` / `type=list`)

Same root cause as the alias gap: stock coerces argument *types* inside `AnsibleModule` (`check_type_bool`/`_int`/`_list`), which the fast path never runs — so a fast plugin sees whatever YAML/templating produced. A templated value is frequently a **string**, and the raw string misbehaves silently:

- **`type=bool`** — `if args.get('flag')` treats the string `"false"`/`"no"`/`"0"` as truthy (non-empty string). Always read bool args through `boolean(x, strict=False)` (standalone plugins) or the self-contained `_bool_arg(x)` (the k8s/helm overrides), never bare truthiness or `bool(x)` (`bool("false")` is `True`). This is why `command`/`shell` (`stdin_add_newline`, `strip_empty_ends`), `k8s` (`force`, `apply`, `wait`), `hashivault_read` (`verify`), and the `helm_*` flag gates (`pass_credentials`, `force_update`, `provenance`, …) coerce.
- **`type=int`** — `int("200,204")` on `uri`'s `status_code` was the real regression that started this; a comma string is a *list*, see below. Plain int args (`uri`/`get_url` `timeout`, `hashivault_read` `timeout`/`secret_version`) are wrapped in `int(...)` so a string `"30"` doesn't reach `open_url`/`hvac.Client` as a non-numeric timeout.
- **`type=list`** (incl. `elements=int`) — stock's `check_type_list` **comma-splits a bare string** (`"200,204"` → `["200","204"]`, `"app=foo,tier=bar"` → two selectors) and wraps a scalar. Without this, `[int(s)]` throws or `','.join(s)` explodes the string character-by-character. `uri` (`status_code`) inlines the split; `k8s`/`k8s_info` (`label_selectors`/`field_selectors`) and `helm_info` (`release_state`) use a shared-shape `_as_list()` helper.

When adding a plugin, check the stock module's argspec for `type=bool/int/list` on any argument `_run_local` reads and coerce it — a raw read is a silent-parity bug the `_SUPPORTED_ARGS` gate won't catch (the arg *is* supported; only its type is wrong).

### Error-message parity (`hashivault_read`)

A stock module's *failure text* can be a behavioural contract, not just human-facing prose. `hashivault_read` is the case that proved it: stock catches `hvac.exceptions.InvalidPath` and reports a missing secret as `Secret <mount>/<secret> is not in vault`, which callers match on to implement read-or-create ("read the cert from Vault; generate and store it if absent"). The fast path originally funnelled *every* exception into `vault read failed: %s`, so a missing secret surfaced as hvac's opaque `None, on get <url>` — the guard never matched and first-run provisioning failed hard across five product namespaces. `_run_local` now mirrors the stock function's control flow exactly: `InvalidPath` → not-found branch, the `default:` argument short-circuiting both the missing-secret and missing-key cases to a successful result, stock's `Error <Class>(<msg>) reading <path>` wording for genuine errors, and stock's leading-slash rule (`secret: /a/b` drops the mount point) since `secret_path` appears in those messages.

Because the shared `test_parity` harness denylists `msg` and requires a marked (i.e. successful) fast result, this contract has its own harness: `hashivault_not_found_parity.yml` + `test_hashivault_read_not_found_parity`, which runs the same missing read fast and under `AFLP_DISABLE=1` and compares `failed`/`rc`/`msg`, using a second *successful* read as the path-validity probe. When a fast plugin's callers can branch on an error, compare the error.

### Atomic writes

`atomic_write()` in `_action_utils.py` writes to a same-directory temp file then `shutil.move()`s it. Used by `copy.py`, `template.py`, `lineinfile.py`, and `get_url.py`. Mode handling matches stock ansible's `atomic_move`: an explicit `mode` is applied; otherwise an *existing* file keeps its perms and a *new* file gets the umask default (`0666 & ~umask`) — **not** mkstemp's restrictive `0600`. This umask default lives only here, so `copy`/`template`/`lineinfile`/`get_url` all inherit it (don't re-implement it per plugin).

### Copy vs Template fallback style

`copy.py`, `template.py` and `uri.py` instantiate the standard action plugin class directly (`from ansible.plugins.action.copy import ActionModule as _Standard`). For `uri` this matters: the stock *action* is what ships a controller-side `src` or form-multipart `filename` to the target, and the bare module skips that. `uri`'s fast path handles form-multipart itself. A `filename` part with no `content` resolves through `_find_needle('files', ...)`, the same lookup stock uses, and the body is built with ansible-core's own `prepare_multipart`, whose Content-Type (with the boundary) replaces any user-set one, as stock does. `stat.py`, `tempfile.py`, `hashivault_read.py`, and `find_next_helm_release_number.py` call `self._execute_module()`.

`copy.py` fast-paths **three** shapes to a local `dest`: inline `content`; a single local-file `src` (resolved via `self._find_needle('files', ...)`, read on the controller, written with `atomic_write`; a directory dest receives the file by basename, matching stock); and a **local-directory `src`**, copied recursively in-process (`_copy_dir`). The directory path honors stock's trailing-slash semantics (`src: dir/` copies the *contents* into dest, `src: dir` nests the dir by basename), creates empty dirs, is per-file checksum-idempotent, and applies `mode` to files / `directory_mode` to dirs (both default to the umask, like stock); its result is `{changed, dest (with trailing slash), src}` — no top-level `checksum`, matching stock's directory result. It falls back for `remote_src`, a **symlink anywhere in the source tree** (the fast path can't reproduce `local_follow`), `mode: preserve`, `directory_mode: preserve`, `both/neither content+src`, and the usual ownership/backup/validate args. Because these copy-specific triggers are invisible to `strict_guard`'s generic detection (non-local / become / check_mode / async), `copy.py` passes them as `extra_reasons=[...]` so `AFLP_STRICT` names the real cause (e.g. `remote_src`, `symlink in source tree`) instead of the catch-all "unsupported arguments". A new override that falls back for plugin-specific reasons should do the same. The directory copy is held to stock byte-for-byte by the `copy_dir` / `copy_dir_slash` parity cases (which compare the whole produced tree's type+mode+relpath and per-file checksums).

### Fast-path marker

Every plugin stamps a successful in-process result with `__produced_by_fast_plugin: True` so tests can prove the fast path ran rather than the standard fallback (whose result never carries it). The standalone plugins import `mark_fast_result` / `FAST_PLUGIN_MARKER` from `_action_utils.py`; the five `kubernetes.core` overrides define a local `mark_fast_result` (they live in the separate `aflp.kubernetes_core` collection and cannot cleanly import `_action_utils` without breaking the file-path unit-test loader, so they stay self-contained). The marker is applied centrally: each `run()` resolves the fallback/delegate gate, then returns `mark_fast_result(self._run_local(...))`. By default only non-failed dicts are marked (`setdefault`, so an explicit value is never clobbered), so a *plugin* failure (it couldn't do its job) and delegated/fallback results stay unmarked. **Exception — `command`/`shell`:** a non-zero command `rc` is the command's outcome, not a fallback, so the result of a command that actually ran is marked via `mark_fast_result(result, force=True)` even when `failed` is True. Otherwise a `failed_when:`-rescued probe (e.g. `kubectl get cm` that exits non-zero when absent) would become an unmarked *ok* result and the summary callback would misreport it as a `fallback`. Their pre-execution bails (no command, missing `chdir`) are returned without `force` and stay unmarked. ansible-core only strips `_ansible_`-prefixed keys, so the marker survives into the registered result; read it in playbooks via subscript (`r['__produced_by_fast_plugin']`), not dotted access, which the templating sandbox blocks for `_`-prefixed names.

### FQCN redirect (`ansible.builtin.*` → fast plugins)

Local action plugins live in the *legacy* namespace, so bare `template:` and `ansible.legacy.template:` hit the fast plugin, but `ansible.builtin.template:` does **not** (that FQCN is hard-bound to stock ansible-core). To let role authors keep `ansible.builtin.*` names and still get the fast path *without editing roles*, a callback plugin rewrites the name at resolution time.

`ansible/plugins/callback_plugins/aflp_builtin_redirect.py` wraps `ansible.plugins.loader.action_loader.get` so that `ansible.builtin.<name>` becomes `ansible.legacy.<name>` whenever a `<name>.py` exists in the `action_plugins` path. It is enabled via `callback_plugins` in `ansible.cfg` and auto-loads (`CALLBACK_NEEDS_ENABLED = False`); `load_callbacks()` runs before the worker fork, so the patch is inherited by every task worker. Overrides are auto-discovered — adding a new action plugin needs no change here. The patch is **fail-open**: any error installing it or rewriting a name falls back to stock behaviour. It also patches `action_loader.has_plugin` to report overridden `ansible.builtin.*` names as present: `TaskExecutor` only routes a task through `action_loader.get(<fqcn>)` when `has_plugin(<fqcn>)` is True, and otherwise runs the stock *module* via the `normal` action. So without that second patch, every override that is **module-only** in ansible-core (`tempfile`, `stat`, `file`, `slurp`, `lineinfile`, `get_url`) silently ran stock when written as an FQCN. Only names with a core action plugin (`copy`, `template`, `shell`, …) were redirected. `test_builtin_fqcn_redirect.yml` covers `tempfile`/`stat`/`file` by FQCN.

> Why a callback and not a strategy plugin: custom strategy plugins (the other interception point) are deprecated in ansible-core 2.19 and slated for removal (~2.21) — see ansible/ansible#84725. The patched symbols (`action_loader.get`, `action_loader.has_plugin`) are verified against the 2.20 / 2.21 matrix; re-check on a matrix bump.

### kubernetes.core overrides (`aflp.kubernetes_core` + redirect + genuine fallback)

The five k8s/helm overrides (`k8s`, `k8s_info`, `helm_repository`, `helm_pull`, `helm_info`) are **not** standalone `action_plugins`; they are a real collection, `aflp.kubernetes_core`, under `ansible/collections/ansible_collections/aflp/kubernetes_core/` (loaded from source via `collections_path`). They used to shadow `kubernetes.core` by occupying its collection directory — but that made their fallback import (`from ansible_collections.kubernetes.core...`) resolve back to themselves, so they could never delegate (only fail or, with a self-shadow guard, avoid infinite recursion). The current design fixes that:

- **Separate name.** Living under `aflp.kubernetes_core` means the delegation import `from ansible_collections.kubernetes.core.plugins.action.<name> import ActionModule` resolves to the **genuine** upstream collection, which is installed as a real dependency (`requirements.yml`; Dockerfile `ansible-galaxy collection install`, plus the `kubernetes` pip client). `_load_standard_action()` is now a plain import wrapped in `try/except ImportError` (returns `None` only if genuine is absent). There is no `_FAST_LOCAL_OVERRIDE` marker and no recursion guard any more — the self-import is structurally impossible.
- **Transparency via redirect.** `ansible/plugins/callback_plugins/aflp_kubernetes_redirect.py` mirrors `aflp_builtin_redirect`: it wraps `action_loader.get` so `kubernetes.core.<name>` → `aflp.kubernetes_core.<name>` for *only* the overridden names (auto-discovered from the collection's `action/` dir; every other `kubernetes.core.*` action passes through to genuine). Roles keep their `kubernetes.core.*` names and still get the fast path. Crucially the redirect patches `action_loader.get`, **not** Python imports, so the in-plugin delegation import still reaches genuine `kubernetes.core`. It also patches `action_loader.has_plugin` to report our overridden names as present: ansible-core's `TaskExecutor._get_action_handler_with_module_context` only routes a task through `action_loader.get(<fqcn>)` when `has_plugin(<fqcn>)` is True — otherwise it runs the genuine *module* via the `normal` action and bypasses the rewrite. This matters because some genuine plugins are **module-only** (e.g. `helm_pull` has a module but no action plugin in `kubernetes.core` 5.x).
- **helm_pull is the module-only exception.** Because genuine `kubernetes.core.helm_pull` has no action plugin to instantiate, its override delegates via `self._execute_module(task_vars=...)` (module_name defaults to `self._task.action`, resolved by `module_loader`, untouched by the redirect) instead of importing a standard action class. It therefore has no `_load_standard_action`; the other four delegate by instantiating the genuine action class.
- **No kubectl.** `k8s` and `k8s_info` reach the API server in-process through the `kubernetes` Python client (`_kube_client.py`, a sibling helper the two plugins import the way the standalone plugins import `_action_utils`; its leading underscore keeps the redirect from treating it as an override). The client is a hard dependency of genuine `kubernetes.core`, so it exists wherever the overrides can run, and the task no longer pays a process spawn. Config resolution mirrors genuine: explicit `kubeconfig`/`context` → that file, else the default kubeconfig when present, else in-cluster. `apply: true` / `server_side_apply` delegate (that is genuine's own three-way merge, not a verb to reproduce), as do a `kubeconfig` given as a dict and `binary_path` (which genuine `k8s*` never had). `find_next_helm_release_number` reads the release Secrets through `CoreV1Api` for the same reason. `test_no_cli_tools.yml` runs all three with kubectl and helm stripped from PATH.
- **helm overrides need the binary.** `helm_info`/`helm_pull`/`helm_repository` still shell out to `helm`; when `shutil.which(binary_path)` finds nothing they delegate to genuine (reason `helm not on PATH` under `AFLP_STRICT`) instead of failing on the exec, so an image without helm (the provisioner image) behaves like one without the fast path. `test_helm_without_binary.yml` covers it.
- **Real fallback.** Non-local / `become` / unsupported-arg tasks now genuinely delegate to upstream `kubernetes.core` (unmarked result), instead of failing. `collections_path` in `ansible.cfg` is `./ansible/collections:~/.ansible/collections` so both the source `aflp.kubernetes_core` and the galaxy-installed genuine `kubernetes.core` resolve.

### Semantic parity: the CLI verb is not the module's verb (`k8s`)

`_SUPPORTED_ARGS` catches arguments the fast path ignores, but it cannot catch a *supported* argument mapped onto the wrong API verb. `k8s` was the case that proved it (back when it drove kubectl): `state: present` was implemented as `kubectl apply`, while `kubernetes.core` defaults `apply` to **false** and does create-or-patch. The two differ exactly where it hurts — `kubectl apply` three-way-merges against the `last-applied-configuration` annotation and **deletes every field the manifest omits**, so a task passing a *partial* definition (the `hostAliases`-only patch a role applies to Rancher's `cattle-cluster-agent`, itself created by `kubectl apply`) nulled `spec.selector` and `spec.template.spec.containers` and was rejected by the API server. A plain PATCH never prunes.

`_run_local` now mirrors `perform_action()` in `kubernetes.core`'s `module_utils/k8s/runner.py` object by object: `apply: true` delegates to genuine; absent → POST (`state: patched` warns instead and creates nothing); `force: true` → PUT (replace, never delete-and-recreate); otherwise PATCH, trying each `merge_type` in turn (`strategic-merge` then `merge` by default, so a CRD that answers HTTP 415 to strategic falls through). `changed` compares the pre-fetched object with the returned one and ignores `metadata.generation`/`resourceVersion`, mirroring `diff_objects()`; the result shape (`method`, and `result.results` for a multi-document definition) mirrors `run_module()`. When adding or changing an override, read the genuine module's dispatcher, not just its argspec.

When adding a sixth override: drop `<name>.py` in the collection's `action/` dir (the redirect auto-discovers it), keep the self-contained `_is_local`/`_strict_guard`/`mark_fast_result`/`_load_standard_action` helpers, and add `tests/unit/test_<name>.py` (point `PLUGIN_DIR` at `COLLECTION_PLUGIN_DIRS['aflp.kubernetes_core']`).

### Fast-path summary callback (`aflp_fast_path_summary`)

`ansible/plugins/callback_plugins/aflp_fast_path_summary.py` tallies, per action, fast (in-process) vs fallback (stock) results — classified by the `__produced_by_fast_plugin` marker — and prints a table at `v2_playbook_on_stats`. It exists to surface *silent* fallbacks (a task that should be fast but hit become / non-local / an unsupported arg). Unlike the redirect callback it is **opt-in** (`CALLBACK_NEEDS_ENABLED = True`), enabled via `callbacks_enabled = aflp_fast_path_summary` in `ansible.cfg` — the convention for informational callbacks (profile_tasks/timer). It discovers which actions to report the same way the redirect callback does (sibling `action_plugins` dir + config paths), ignores failures/skips (the marker is absent on failures regardless of path), and is fail-open. Loop items are counted from **`v2_runner_item_on_ok`**, which ansible fires only for items that actually ran; the aggregated `v2_runner_on_ok` of a looped task (any result carrying a `results` list) is deliberately ignored so items are never double-counted. It used to walk the aggregated `results` list and drop entries with `skipped: True`, but ansible-core 2.21 rewrote results around `UnifiedTaskResult` and declares `skipped` with `Destination.NOT_CALLBACK`, so per-item dicts handed to callbacks no longer carry the flag (only `skip_reason`/`false_condition`) — every item skipped by a per-item `when:` was then tallied as an unmarked *fallback* (a jenkins role showed `template fast=116 fallback=154` where the 154 were skipped loop items). The item hook makes the exclusion structural instead of shape-dependent; `test_fast_path_summary.yml` keeps a looped `template` with per-item skips and asserts `fast=2 fallback=0`.

> Gotcha: because this callback is *enabled*, ansible parses its `DOCUMENTATION` block as YAML at load. A bare `: ` (colon-space) inside prose there aborts the **whole run** with a YAML scan error pointing at a `<unicode string>` — not at your playbook. Keep colons out of description/notes text (the redirect callback, being auto-loaded but never doc-parsed the same way, was less sensitive). The fast-path tests catch this.

---

## Test architecture

### Unit tests (`tests/unit/`)

Use `make_action(plugin_name, args, **kwargs)` from `tests/conftest.py`. It wires a real `DataLoader` + `Templar` with `MagicMock` task/connection/play-context so `ActionModule.__init__` and `ActionBase.run()` succeed without a real Ansible inventory.

To test the **fast path**: `make_action('stat', {...})` — defaults to `local=True`.  
To test the **fallback gate**: `make_action('stat', {...}, local=False)`, then assert `_execute_module` was called via `patch.object`.

Unit tests do not require any Docker service. Run with:

```
make test-unit
```

### Integration tests (`tests/integration/`)

`test_integration.py` is a thin pytest wrapper that invokes `ansible-playbook` as a subprocess and fails the test if the exit code is non-zero. The playbooks contain the actual assertions via Ansible's `assert` module.

Integration tests require the full Docker Compose stack (vault, kind, ssh-target). Run with:

```
make test-int   # or: make test  (unit + integration)
```

### Output-parity tests (`test_parity`)

`tests/integration/playbooks/parity.yml` + the `test_parity` parametrisation in `test_integration.py` prove each deterministic local plugin (copy, template, lineinfile, stat, slurp, fetch, get_url, command, shell) produces output equivalent to stock ansible-core. For each plugin the runner runs `parity.yml` twice — stock via `AFLP_DISABLE=1` (the #4 kill-switch), then fast — and compares the two dumped results. Two checks: **side-effect parity** (the produced file's checksum+mode match) and **result parity** (`_parity_diffs` recurses and compares only keys present in *both* dumps, since fast plugins intentionally return a minimal subset, skipping a volatile `_PARITY_DENYLIST`). Validity asserts the fast dump carries the marker and the stock dump does not, so it can never silently compare fast-vs-fast.

> Two real divergences this surfaced: (1) stock copy/template report `src` as an internal AnsiballZ tmp staging path while the fast plugins report the real source — denylisted as an implementation detail. (2) fast copy/template created a *new* file at `0600` (mkstemp) whereas stock uses the umask default `0644` — **fixed** by giving `atomic_write` the umask default for new files (see Atomic writes above), which also let get_url/lineinfile drop their own per-plugin umask code. `parity.yml` therefore sets no mode, so the sidecar verifies the default-perms path too.

---

## Test matrix

Defined at the top of `Makefile`:

```makefile
MATRIX := 3.14:2.21.1:5.6.0 3.14:2.20.5:5.6.0
#          ^Python  ^ansible-core  ^ansible-modules-hashivault
```

The third slot exists because `ansible-modules-hashivault` versions are tied to `ansible-core`. Adding a new pair means appending one entry here (and in `.github/workflows/ci.yml`).

---

## Docker Compose services

| Service | Image | Purpose |
|---|---|---|
| `dind` | `docker:29-dind` | Docker daemon for kind to create containers in |
| `kind-setup` | custom Alpine | Creates a 1-node kind cluster inside DinD; exposes API at `dind:6443` |
| `vault` | `hashicorp/vault:1.21.4` | Dev-mode Vault; root token `root` |
| `vault-seed` | same vault image | One-shot: seeds KV v1 at `secret/test-kv1`, KV v2 at `secretv2/test-kv2` |
| `ssh-target` | custom Debian | openssh-server; generates ED25519 key pair into `ssh-keys` volume |
| `controller` | custom Python | Runs pytest; mounts repo read-only, kubeconfig and ssh-keys volumes |

### Kind networking

Kind runs inside DinD. `kind-cluster.yaml` sets `apiServerAddress: 0.0.0.0` and `apiServerPort: 6443`, and maps `containerPort 6443 → hostPort 6443` on the DinD container. `setup.sh` patches the exported kubeconfig so `server:` points to `https://dind:6443` with `insecure-skip-tls-verify: true` (the TLS cert is issued for `127.0.0.1`, not `dind`).

Pre-seeded Kubernetes objects:
- Namespace `test-ns` with Helm release secrets for `test-release` at versions 2 and 3 (both `status=deployed`), so `current_version=3, next_version=4`.
- Namespace `test-ns-empty` — no secrets, so `current_version=0, next_version=1`.

### SSH target

The `ssh-target` container generates a fresh ED25519 key pair into the `ssh-keys` named volume on every cold start. The controller's `entrypoint.sh` waits for `/ssh-keys/id_ed25519` before running pytest. The SSH inventory at `tests/integration/inventory/ssh.ini` references that path.

---

## Adding a new plugin

1. Drop `myplugin.py` in `ansible/plugins/action_plugins/`. Follow the local-gate pattern.
2. Add `tests/unit/test_myplugin.py` with fast-path and fallback classes.
3. Add `tests/integration/playbooks/test_myplugin.yml` with `assert` tasks.
4. Add a `test_myplugin()` function in `tests/integration/test_integration.py`.
5. If the plugin uses external services, add them to `docker/docker-compose.yml` and seed data if needed.

## Benchmark harness (`bench/`)

`make bench` quantifies the fast-path speedup vs stock ansible-core. It runs the controller image with `--no-deps` (like `make test-unit`) — no external services. `bench/benchmark.py` drives `bench/playbooks/bench.yml` once per plugin per mode:

- **fast** → `ANSIBLE_CONFIG=./ansible.cfg` (the repo config, fast plugins loaded)
- **stock** → `ANSIBLE_CONFIG=bench/ansible_stock.cfg` (a deliberately stripped config with *no* `action_plugins`/`callback_plugins`, so bare names resolve to ansible-core modules)

`bench.yml` is parametrised by `bench_plugin` (selects one timed block via `when:`) and `bench_iterations`. The reported figure is `time(N iterations) − time(0 iterations)`: the zero-iteration run captures ansible startup + per-run setup so the runner subtracts it, isolating the plugin's per-invocation cost. The N>0 run is repeated (`--repeat`, default 3) and the **median** is reported.

Each block captures the `__produced_by_fast_plugin` marker from its *own* fresh `register` into the `bench_marker_present` fact, then one assert at the end checks it matches the mode (present in fast, absent in stock). This is load-bearing: all `TIMED <plugin>` tasks would otherwise share `register: bench_probe`, and a **skipped** task still overwrites its register with a skip result — so the marker must be captured per-block (`set_fact`) while the register is fresh, never read from a single shared `bench_probe` after the fact. The assert makes an accidentally-invalid comparison (both modes running the same code) fail loudly instead of silently reporting ~1x.

Adding a plugin to the benchmark: add a `when: bench_plugin == '<name>'` block in `bench.yml` (timed task named `TIMED <name>` + the `Capture marker` `set_fact`) and append the name to `ALL_PLUGINS` in `benchmark.py`. Only pure-local plugins belong here; the hashivault/k8s plugins are network/service-bound, not CPU-bound local wins.

## Adding a new matrix pair

1. Append `PY:AC:HV` to `MATRIX` in `Makefile`.
2. Add a matching `include` entry in `.github/workflows/ci.yml`.

---

## Dependency notes

- `hvac` — Python client used by `hashivault_read.py` in the fast path.
- `ansible-modules-hashivault` — provides the `hashivault_read` *module* used in the fallback path; version is coupled to `ansible-core` (see matrix).
- `kubectl` — installed in the controller image for the test playbooks' own setup steps (`kubectl apply` pre-conditions); no plugin uses it any more.
- `helm` — installed in the controller image; used by the `helm_*` fast plugins via `subprocess.run`, which delegate to genuine when it is absent.
- `kubernetes.core` (genuine, upstream) — installed via `requirements.yml` (`ansible-galaxy collection install`); the `aflp.kubernetes_core` overrides delegate to it for non-local / `become` tasks. Pinned to one version that spans the ansible-core matrix.
- `kubernetes` / `jsonpatch` (pip) — Python clients the genuine `kubernetes.core` modules need when a delegated task actually runs; `kubernetes` is also what the `k8s`/`k8s_info`/`find_next_helm_release_number` fast paths use in-process.
