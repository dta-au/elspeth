"""Static payload inventory. Keys are relative to the elspeth package.

Count terminal operations everywhere, including references used as values.
This keeps a new helper visible even if all its arguments have generic names.
Also count the edges at which the current application passes a capability,
so changing the input of an existing helper is a separate reviewable change.
This is a source inventory, not runtime path resolution.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator

type Site = tuple[str, str, str]

# Keep the two-argument os.replace form even under a module alias, as
# well as the one-argument Path method. Include open regardless of flags.
_FILES = frozenset(
    [
        "open",
        "mkdir",
        "makedirs",
        "chmod",
        "fchmod",
        "unlink",
        "remove",
        "rename",
        "renames",
        "replace",
        "link",
        "hardlink_to",
        "link_to",
        "symlink",
        "symlink_to",
        "rmdir",
        "removedirs",
        "rmtree",
        "move",
        "copy",
        "copy2",
        "copyfile",
        "copytree",
        "touch",
        "write_bytes",
        "write_text",
        "truncate",
        "mkstemp",
        "mkdtemp",
        "NamedTemporaryFile",
        "TemporaryDirectory",
    ]
)
_STORES = frozenset(["store", "store_as", "retrieve", "retrieve_bounded", "read_registered", "read_output", "restore_output"])
_FACTORIES = frozenset(
    [
        "FilesystemPayloadStore",
        "SourceBoundPayloadStore",
        "PayloadStoreReadRepository",
        "LedgerStore",
        "PayloadIssuer",
        "PurgeQualification",
        "LocalSupervisor",
        "RunPayloadStore",
        "RunPayloadContext",
        "DiagnosticPayloadStore",
        "ShareGrants",
        "HeldShare",
    ]
)
_ROUTES = frozenset(
    [
        "_open_payload_parent",
        "_path_for_hash",
        "_write_temp_payload_file",
        "_open_validated_directory",
        "get_payload_store_path",
        "_probe_directory",
        "_check_payload_store",
        "_classify_storage_kind",
        "_configured_replay_blob_fields",
        "collect_source_payload_refs",
        "insert_row_with_token_on",
        "_prepare_source_row_record",
        "_materialize_routing_reason_before_insert",
        "_materialize_call_ref_after_insert",
        "load_committed_source_snapshot",
        "encode_source_snapshot",
        "replay_source_rows",
        "_persist_pipeline_member_payloads",
        "_unlink_custody_file",
        "_replace_custody_file",
        "_atomic_write_blob",
        "_stage_blob_deletion",
        "_remove_blob_temp_artifacts",
        "_finalize_staged_blob_deletion",
        "_restore_staged_blob_deletion",
        "_inline_custody_directory_fds",
        "inline_custody_storage_path",
        "_blob_dir",
        "_storage_path",
        "BlobServiceImpl",
        "BlobReplacementCoordinator",
        "retrieve_share_payload",
        "provision_payload_root",
        "provision_share_root",
        "preflight_payload_root",
        "require_ready_payload_root",
        "require_ready_registration_on",
        "open_existing",
        "write_uses_on",
        "registered_on",
        "sites_on",
        "load_admission_on",
        "admit_run_on",
        "inherit_on",
        "require_direct_on",
        "settle_staged",
        "prepare_uses",
        "web_eligible",
        "stage_for_permit",
        "cancellation_for_permit",
        "member_payload_store",
        "for_member",
        "for_claim",
        "execute_purge_batch",
        "execute_purge_pass",
        "execute_reconcile_batch",
        "activate_share_on",
        "accept_import_on",
        "require_read_authority_on",
        "acquire_many",
        "claim_on",
        "seal_on",
        "verify_member",
        "install_again",
        "repair_member",
        "_install",
        "publish_on",
        "publish_staging_on",
        "store_staged_rows_on",
        "cleanup_temp",
        "open_epoch_on",
        "issue_on",
        "confirm_issuance_on",
        "transfer_on",
        "confirm_transfer_on",
        "_confirm_active",
        "settle_on",
        "retry_on",
        "_verify_bound_files",
        "_publish_file",
        "_remove_regular_temp",
        "_unlink_owned_temp",
        "_open_directory",
        "_open_root",
    ]
)
_ROOTS = frozenset(["payload_root", "payload_path", "payload_store_path", "payload_dir", "payload_base_path"])
_TABLE_NAMES = {
    "rows_table",
    "tokens_table",
    "operations_table",
    "calls_table",
    "routing_events_table",
    "aggregation_result_outputs_table",
    "coalesce_effects_table",
    "sink_effect_members_table",
}
_OPERATIONS = _FILES | _STORES | _FACTORIES | _ROUTES
_FILE_MODULES = {"os", "posix", "pathlib", "io", "shutil", "tempfile", "builtins"}
_BINDINGS = _ROOTS | {"payload_store", "_payload_store", "share_grants"}
_PATH_INPUTS = {
    "FilesystemPayloadStore.__init__": {"base_path", "raw_base_path"},
    "FilesystemPayloadStore._open_validated_directory": {"flags"},
    "FilesystemPayloadStore._path_for_hash": {"path"},
    "FilesystemPayloadStore._write_temp_payload_file": {"flags", "temp_name"},
    "_attempt_lock": {"flags"},
    "_verify_bound_files": {"flags"},
    "provision_storage": {"probe", "roots", "blob_root"},
    "_check_payload_store": {"path", "directory"},
    "_classify_storage_kind": {"payloads"},
    "_persist_blob_content": {"storage"},
    "BlobServiceImpl.__init__": {"_data_dir"},
    "BlobReplacementCoordinator.__init__": {"_data_dir"},
    "BlobReplacementCoordinator._validated_paths": {"session_dir", "storage"},
    "BlobReplacementCoordinator._directory": {"session_path"},
    "_inline_custody_directory_fds": {"custody_root", "session_dir", "data_dir"},
}


def _leaf(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _capability(node: ast.AST) -> bool:
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        return node.slice.value in _BINDINGS
    return _leaf(node) in _BINDINGS or (isinstance(node, ast.Attribute) and node.attr == "base_path")


def _sites(node: ast.AST, scope: str, parent: ast.AST, aliases: dict[str, str]) -> Iterator[Site]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        scope = f"{scope}.{node.name}" if scope else node.name
        if node.name in {"_InvariantPayloadStore", "_ProbePayloadStore"}:
            for method in node.body:
                if isinstance(method, ast.FunctionDef):
                    yield scope, "fake", ast.unparse(method)
    if isinstance(node, ast.ImportFrom):
        for item in node.names:
            if item.name in _FACTORIES | _ROUTES or (node.module in _FILE_MODULES and item.name in _FILES):
                yield scope, "import", f"{node.module}.{ast.unparse(item)}"
    if isinstance(node, ast.Return) and scope in {
        "inline_custody_storage_path",
        "BlobServiceImpl._blob_dir",
        "BlobServiceImpl._storage_path",
    }:
        yield scope, "session root", ast.unparse(node)
    if isinstance(node, ast.Return) and scope == "WebSettings.get_payload_store_path":
        yield scope, "parent root", ast.unparse(node)
    if isinstance(node, ast.arg) and node.arg == "payload_store" and node.annotation is not None:
        yield scope, "capability", ast.unparse(node.annotation)
    if isinstance(node, ast.keyword) and (
        (node.arg and (node.arg.endswith("payload_store") or node.arg in _ROOTS)) or _capability(node.value)
    ):
        assert isinstance(parent, (ast.Call, ast.ClassDef))
        target = ast.unparse(parent.func) if isinstance(parent, ast.Call) else parent.name
        yield scope, "pass", f"{target}({ast.unparse(node)})"
    if isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values, strict=True):
            if key is not None and _capability(value):
                yield scope, "mapping", f"{ast.unparse(key)} = {ast.unparse(value)}"
    if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if any(_leaf(t).endswith("payload_store") or _leaf(t) in _ROOTS for t in targets):
            yield scope, "bind", ast.unparse(node)
        elif any(_leaf(t) in _PATH_INPUTS.get(scope, ()) for t in targets):
            yield scope, "path", ast.unparse(node)
        elif scope == "MultiQueryStrategy.execute" and any(_leaf(t) == "execute" for t in targets):
            yield scope, "route", ast.unparse(node)
        elif isinstance(node.value, (ast.Name, ast.Attribute, ast.BinOp, ast.IfExp, ast.Tuple)) and any(
            _capability(part) for part in ast.walk(node.value)
        ):
            yield scope, "alias", ast.unparse(node)
    if isinstance(node, ast.Call):
        name = aliases.get(node.func.id, node.func.id) if isinstance(node.func, ast.Name) else _leaf(node.func)
        # Dispatch is also a common data field. Track invocations separately
        # from the issuer, its confirmation and each terminal filesystem effect.
        if name == "dispatch":
            yield scope, "route", ast.unparse(node)
        for index, arg in enumerate(node.args):
            if _capability(arg):
                yield scope, "argument", f"{ast.unparse(node.func)}[{index}] = {ast.unparse(arg)}"
        if name == "getattr" and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and node.args[1].value in _OPERATIONS:
            yield scope, "lookup", ast.unparse(node)
        if name in {"insert", "update", "sqlite_insert", "postgresql_insert"}:
            table = _leaf(node.func.value) if isinstance(node.func, ast.Attribute) else ""
            if table not in _TABLE_NAMES and node.args:
                table = _leaf(node.args[0])
            if aliases.get(table, table) in _TABLE_NAMES:
                yield scope, "publish", ast.unparse(node)
    if isinstance(node, (ast.Attribute, ast.Name)) and isinstance(node.ctx, ast.Load):
        name = aliases.get(node.id, node.id) if isinstance(node, ast.Name) else node.attr
        called = isinstance(parent, ast.Call) and parent.func is node
        if (
            isinstance(node, ast.Attribute)
            and _leaf(node.value) in {"grants", "share_grants"}
            and name
            in {
                "create",
                "hold",
                "remint",
                "close",
                "cleanup",
            }
        ):
            yield scope, "grant" if called else "grant value", ast.unparse(parent)
        # FieldNameResolution.renames is a data field. Keep calls and module references.
        field_map = name == "renames" and not called and isinstance(node, ast.Attribute) and _leaf(node.value) not in aliases
        if (
            not field_map
            and name in _OPERATIONS
            and (isinstance(node, ast.Attribute) or node.id in aliases or name in _FACTORIES | _ROUTES or name == "open")
        ):
            if name in _FILES:
                kind = "filesystem"
            elif name in _STORES:
                kind = "store"
            elif name in _FACTORIES:
                kind = "construct"
            else:
                kind = "route"
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and parent.returns is node:
                yield scope, "returns", ast.unparse(node)
            elif not called:
                yield scope, f"{kind} value", ast.unparse(parent)
            elif isinstance(parent, ast.Call) and not _non_file_call(parent, name, aliases):
                yield scope, kind, ast.unparse(parent)
        elif name == "exists" and isinstance(node, ast.Attribute) and "store" in ast.unparse(node.value):
            yield scope, "exists", ast.unparse(parent)
    for child in ast.iter_child_nodes(node):
        yield from _sites(child, scope, node, aliases)


def _non_file_call(call: ast.Call, name: str, aliases: dict[str, str]) -> bool:
    if isinstance(call.func, ast.Name):
        return False
    if isinstance(call.func, ast.Attribute):
        receiver = _leaf(call.func.value)
        if aliases.get(receiver, receiver) in _FILE_MODULES | {"Path", "PosixPath"}:
            return False
    if name == "remove":
        return True  # set/list and event listeners
    if name == "copy":
        return not call.args and not call.keywords
    if name != "replace":
        return False
    # Path.replace takes one target. Module and unbound forms were handled above.
    if any(k.arg not in {"src", "dst", "src_dir_fd", "dst_dir_fd", "target", None} for k in call.keywords):
        return True
    return len(call.args) > 1 or (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Constant))


def payload_sites(tree: ast.Module) -> Counter[Site]:
    """Return the exact multiset, including enclosing function and operands."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for item in node.names:
                if item.name in _FILE_MODULES | _TABLE_NAMES | _ROUTES | _FACTORIES | {"Path", "PosixPath", "insert", "update"} or (
                    isinstance(node, ast.ImportFrom) and node.module in _FILE_MODULES and item.name in _FILES
                ):
                    aliases[item.asname or item.name] = item.name
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.Name, ast.Attribute)):
            origin = aliases.get(node.value.id) if isinstance(node.value, ast.Name) else node.value.attr
            if origin is None or origin not in _FILE_MODULES | _OPERATIONS | _TABLE_NAMES:
                continue
            for target in node.targets:
                if isinstance(target, ast.Name):
                    aliases[target.id] = origin
    return Counter(_sites(tree, "", tree, aliases))
