import ast
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
import re

PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "src" / "sonoplay"
RULE = 'CLAUDE.md "## Rules" > "Parse at the boundary"'

XML_PARSER_MODULES = ("xmltodict", "xml", "lxml", "defusedxml")
RAW_XML_HELPERS_MODULE = "sonoplay.dlna.xml"
XML_PARSING_MODULE = "dlna/xml.py"
RAW_XML_READERS = frozenset({"dlna/renderer_replies.py", "dlna/upnp_documents.py", "plex/pin_login.py"})
XML_NAMES_SAFE_ANYWHERE = frozenset(
    {
        "UPNP_AVT_SERVICE_TYPE",
        "UPNP_RC_SERVICE_TYPE",
        "escape_bare_ampersands",
    }
)

ISINSTANCE_ANYWHERE_IN = frozenset({XML_PARSING_MODULE})
ISINSTANCE_SITES = Counter(
    {
        ("core/logging.py", "_redact_tokens_in_existing_handlers_keeping_their_format"): 1,
        ("dlna/discover.py", "SsdpDiscoveryProtocol.connection_made"): 1,
        ("dlna/dlna_device.py", "describe_control_failure"): 2,
        ("dlna/dlna_device.py", "DlnaDeviceService.sid"): 1,
        ("dlna/dlna_device.py", "DlnaDeviceService._give_up_control"): 1,
        ("dlna/dlna_device.py", "DlnaDeviceService.subscribe"): 1,
        ("dlna/dlna_device.py", "DlnaDeviceService._subscribe_fresh"): 1,
        ("dlna/dlna_device.py", "DlnaDevice.loop_subscribe"): 1,
        ("dlna/dlna_device.py", "DlnaDevice.__eq__"): 1,
        ("dlna/virtual/devices.py", "VirtualDlnaDevice.set_volume"): 1,
        ("dlna/virtual/devices.py", "_raise_last_member_failure"): 1,
        ("dlna/virtual/store.py", "read_store._read"): 1,
        ("plex/gdm.py", "GdmClientProtocol.connection_made"): 1,
        ("plex/subscribe.py", "SubscribeManager.notify_server"): 1,
        ("plex/subscribe.py", "SubscribeManager.notify"): 1,
        ("plex/subscribe.py", "Subscriber.__eq__"): 1,
        ("settings/__init__.py", "Settings._read_data_file"): 1,
        ("settings/datastore.py", "QuirkOverrides._remember_stored_key_order"): 1,
        ("settings/datastore.py", "_deepest_existing_path"): 4,
        ("settings/datastore.py", "_remove_value_at"): 8,
        ("web/lifecycle.py", "_log_rejected_device_once_per_ttl"): 1,
        ("web/lifecycle.py", "on_shutdown"): 1,
        ("web/lifecycle.py", "SuppressNoisyHTTPLogsFilter.filter"): 2,
        ("web/routes/player.py", "timeline_poll"): 1,
    }
)

EMPTY_STRING_SITES = Counter(
    {
        ("core/host_ip.py", "_routable_ip_the_request_reached"): 2,
        ("core/ids.py", "location_host"): 1,
        ("core/ids.py", "parse_client_id"): 1,
        ("core/ids.py", "parse_plex_token"): 1,
        ("core/ids.py", "parse_sid"): 1,
        ("core/ids.py", "parse_track_uri"): 1,
        ("dlna/didl.py", "build_didl_lite_metadata.esc"): 1,
        ("dlna/renderer_replies.py", "play_allowed_from_soap"): 1,
        ("dlna/upnp_documents.py", "_service_endpoint"): 3,
        ("dlna/upnp_documents.py", "parse_device_description"): 3,
        ("dlna/xml.py", "parse_timedelta"): 1,
        ("plex/models.py", "_source_of_first_media"): 1,
        ("settings/__init__.py", "_configured_host_ip"): 1,
    }
)

SETTINGS_MODULE = "settings/__init__.py"
SETTINGS_PACKAGE = "sonoplay.settings"
SETTINGS_BASE = "BaseSettings"
DETECTED_AT_RUNTIME_WHEN_NOT_CONFIGURED = "the host ip is detected or learned by core/host_ip.py"
NOT_CONFIGURED_MEANS_SSDP_DISCOVERY = "discovery multicasts SSDP instead of probing one location"
NOT_CONFIGURED_MEANS_THE_ADVERTISED_SERVER_ADDRESS = "PlexConnection uses the address Plex sent"
NOT_CONFIGURED_MEANS_THE_DEVICE_MODEL = "PlexClientHeaders uses the renderer model"
NOT_CONFIGURED_MEANS_THE_RESOLVED_MODEL = "PlexClientHeaders sends the resolved model as X-Plex-Device"
NOT_CONFIGURED_MEANS_THE_HEADER_IS_NOT_SENT = "X-Plex-Client-Profile-Name is left out"
NOT_CONFIGURED_MEANS_THE_HOST_IP = "HostIpSource.callback_host falls back to the host ip"
SETTINGS_DEFAULTING_TO_NONE = {
    "host_ip": DETECTED_AT_RUNTIME_WHEN_NOT_CONFIGURED,
    "location_url": NOT_CONFIGURED_MEANS_SSDP_DISCOVERY,
    "pms_address": NOT_CONFIGURED_MEANS_THE_ADVERTISED_SERVER_ADDRESS,
    "client_model": NOT_CONFIGURED_MEANS_THE_DEVICE_MODEL,
    "client_device": NOT_CONFIGURED_MEANS_THE_RESOLVED_MODEL,
    "client_profile": NOT_CONFIGURED_MEANS_THE_HEADER_IS_NOT_SENT,
    "dlna_callback_host": NOT_CONFIGURED_MEANS_THE_HOST_IP,
}
SETTINGS_NAMES = frozenset({"settings", "_settings"})
NONE_SETTING_READ_SITES = Counter(
    {
        ("core/host_ip.py", "HostIpSource._known"): 2,
        ("core/host_ip.py", "HostIpSource.callback_host"): 2,
        ("dlna/discover.py", "DlnaDiscover._location_url_retry_loop"): 3,
        ("dlna/discover.py", "DlnaDiscover.discover"): 1,
        ("plex/headers.py", "PlexClientHeaders.identifying"): 5,
        ("plex/plex_lib.py", "PlexConnection.to"): 2,
    }
)
TYPED_DICT = "TypedDict"
TYPED_DICT_SITES: Counter[tuple[str, str]] = Counter()
NOT_NONE_OPERATORS = (ast.IsNot, ast.NotEq)
NONE_CHECK_OPERATORS = (ast.Is, *NOT_NONE_OPERATORS, ast.Eq)
NONE_FILTERED_DICT_SITES = Counter(
    {
        ("dlna/renderer_replies.py", "_out_args"): 1,
        ("settings/datastore.py", "parse_data_file"): 1,
    }
)

ROUTES_PACKAGE = "web/routes/"
HTTP_PARAMETER_MARKERS = frozenset({"Header", "Query", "Path", "Form"})
ID_WORDS = frozenset({"uuid", "id", "identifier", "key", "pin"})
WORD_BOUNDARY_RE = re.compile(r"[_\-]+|(?<=[a-z])(?=[A-Z])")


@dataclass(frozen=True)
class Site:
    module: str
    function: str
    node: ast.AST
    line: int

    def where(self) -> str:
        return f"{self.module}:{self.line} in {self.function or '<module>'}"


def _modules() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        yield path.relative_to(PACKAGE_ROOT).as_posix(), ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _sites(module: str, tree: ast.AST, function: str = "", line: int = 0) -> Iterator[Site]:
    for child in ast.iter_child_nodes(tree):
        child_line = child.lineno if isinstance(child, (ast.stmt, ast.expr)) else line
        scope = function
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = f"{function}.{child.name}" if function else child.name
        yield Site(module, scope, child, child_line)
        yield from _sites(module, child, scope, child_line)


def _all_sites() -> list[Site]:
    return [site for module, tree in _modules() for site in _sites(module, tree)]


def _imported_xml_parser(node: ast.AST) -> str | None:
    if isinstance(node, ast.Import):
        return next((a.name for a in node.names if a.name.split(".")[0] in XML_PARSER_MODULES), None)
    if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] in XML_PARSER_MODULES:
        return node.module
    return None


def _raw_xml_helpers_imported(node: ast.AST) -> list[str]:
    if isinstance(node, ast.ImportFrom) and node.module == RAW_XML_HELPERS_MODULE:
        return [a.name for a in node.names if a.name not in XML_NAMES_SAFE_ANYWHERE]
    if isinstance(node, ast.ImportFrom) and node.module == "sonoplay.dlna":
        return [f"sonoplay.dlna.{a.name}" for a in node.names if a.name == "xml"]
    if isinstance(node, ast.Import):
        return [a.name for a in node.names if a.name == RAW_XML_HELPERS_MODULE]
    return []


def find_raw_xml_imports(sites: list[Site]) -> list[str]:
    violations: list[str] = []
    for site in sites:
        parser = _imported_xml_parser(site.node)
        if parser is not None and site.module != XML_PARSING_MODULE:
            violations.append(f"{site.where()}: imports the XML parser `{parser}` outside {XML_PARSING_MODULE}")
        helpers = _raw_xml_helpers_imported(site.node)
        if helpers and site.module not in RAW_XML_READERS:
            violations.append(f"{site.where()}: imports raw XML helpers {helpers} outside {sorted(RAW_XML_READERS)}")
    return violations


def _is_isinstance_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "isinstance"


def _is_empty_string(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == ""


def _is_value_read(node: ast.AST) -> bool:
    return isinstance(node, (ast.Name, ast.Attribute, ast.Subscript, ast.Call))


def _is_empty_string_default(node: ast.AST) -> bool:
    if isinstance(node, ast.IfExp):
        branches = (node.body, node.orelse)
        return any(map(_is_empty_string, branches)) and any(map(_is_value_read, branches))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
        return len(node.args) == 2 and _is_empty_string(node.args[1])
    return False


def _is_empty_string_sentinel(node: ast.AST) -> bool:
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return _is_empty_string(node.values[-1])
    if _is_empty_string_default(node):
        return True
    if not isinstance(node, ast.Compare):
        return False
    operands = [node.left, *node.comparators]
    return any(
        _is_empty_string(operand)
        or (isinstance(operand, (ast.Tuple, ast.List, ast.Set)) and any(map(_is_empty_string, operand.elts)))
        for operand in operands
    )


def _count_by_function(sites: list[Site]) -> Counter[tuple[str, str]]:
    return Counter((site.module, site.function) for site in sites)


def _over_allowance(found: list[Site], allowed: Counter[tuple[str, str]], what: str) -> list[str]:
    counts = _count_by_function(found)
    return [
        f"{site.where()}: {what} ({counts[(site.module, site.function)]} found, "
        f"{allowed[(site.module, site.function)]} allowed)"
        for site in found
        if counts[(site.module, site.function)] > allowed[(site.module, site.function)]
    ]


def find_unlisted_isinstance(sites: list[Site]) -> list[str]:
    found = [s for s in sites if _is_isinstance_call(s.node) and s.module not in ISINSTANCE_ANYWHERE_IN]
    return _over_allowance(found, ISINSTANCE_SITES, "isinstance() outside a listed boundary function")


def find_unlisted_empty_string_sentinels(sites: list[Site]) -> list[str]:
    found = [s for s in sites if _is_empty_string_sentinel(s.node)]
    return _over_allowance(
        found,
        EMPTY_STRING_SITES,
        '`or ""` / `if ... else ""` / `.get(key, "")` / comparison with "" outside a listed boundary function',
    )


def _uses_typed_dict(node: ast.AST) -> bool:
    if isinstance(node, ast.ImportFrom):
        return any(alias.name == TYPED_DICT for alias in node.names)
    if isinstance(node, ast.Name):
        return node.id == TYPED_DICT
    return isinstance(node, ast.Attribute) and node.attr == TYPED_DICT


def _is_none_constant(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _checks_none(node: ast.expr, operators: tuple[type[ast.cmpop], ...] = NONE_CHECK_OPERATORS) -> bool:
    return any(
        isinstance(child, ast.Compare)
        and any(isinstance(op, operators) for op in child.ops)
        and any(map(_is_none_constant, [child.left, *child.comparators]))
        for child in ast.walk(node)
    )


def _is_dict_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict"


def _is_filter_call(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "filter"


def _filters_on_none(generators: list[ast.comprehension]) -> bool:
    return any(_checks_none(condition) for generator in generators for condition in generator.ifs)


def _assigns_a_key(statements: list[ast.stmt]) -> bool:
    return any(
        isinstance(target, ast.Subscript)
        for statement in statements
        if isinstance(statement, (ast.Assign, ast.AnnAssign))
        for target in (statement.targets if isinstance(statement, ast.Assign) else [statement.target])
    )


def _is_none_filtered_dict(node: ast.AST) -> bool:
    if isinstance(node, ast.DictComp):
        return _filters_on_none(node.generators)
    if _is_dict_call(node) and isinstance(node, ast.Call):
        return any(
            (isinstance(arg, ast.GeneratorExp) and _filters_on_none(arg.generators)) or _is_filter_call(arg)
            for arg in node.args
        )
    if isinstance(node, ast.IfExp):
        return _checks_none(node.test) and any(isinstance(branch, ast.Dict) for branch in (node.body, node.orelse))
    if isinstance(node, ast.If):
        return _checks_none(node.test, NOT_NONE_OPERATORS) and _assigns_a_key(node.body)
    return False


def _settings_aliases(sites: list[Site]) -> frozenset[str]:
    return SETTINGS_NAMES | {
        alias.asname
        for site in sites
        if isinstance(site.node, ast.ImportFrom) and site.node.module == SETTINGS_PACKAGE
        for alias in site.node.names
        if alias.name == "settings" and alias.asname
    }


def _settings_field(node: ast.AST, names: frozenset[str]) -> str | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
        owner, field, *_ = [*node.args, None, None]
        owner_is_settings = isinstance(owner, ast.Name) and owner.id in names
        is_named_field = isinstance(field, ast.Constant) and isinstance(field.value, str)
        return field.value if owner_is_settings and is_named_field and isinstance(field, ast.Constant) else None
    if not isinstance(node, ast.Attribute):
        return None
    owner = node.value
    if isinstance(owner, ast.Name):
        return node.attr if owner.id in names else None
    if isinstance(owner, ast.Attribute) and owner.attr in names:
        return node.attr
    return _settings_field(owner, names)


def _reads_settings(node: ast.expr, names: frozenset[str]) -> bool:
    return any(_settings_field(child, names) is not None for child in ast.walk(node))


def _is_settings_fallback(node: ast.AST, names: frozenset[str]) -> bool:
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return any(_reads_settings(value, names) for value in node.values[:-1])
    return isinstance(node, ast.IfExp) and _reads_settings(node.test, names)


def find_unlisted_typed_dicts(sites: list[Site]) -> list[str]:
    found = [s for s in sites if _uses_typed_dict(s.node)]
    return _over_allowance(found, TYPED_DICT_SITES, "TypedDict; build a frozen model and serialize it at the edge")


def find_unlisted_none_filtered_dicts(sites: list[Site]) -> list[str]:
    found = [s for s in sites if _is_none_filtered_dict(s.node)]
    return _over_allowance(
        found,
        NONE_FILTERED_DICT_SITES,
        "dict filtered on None; use a model dumped with exclude_none at the edge",
    )


def find_settings_fallbacks(sites: list[Site]) -> list[str]:
    names = _settings_aliases(sites)
    return [
        f"{site.where()}: `settings.<field> or ...` / `... if settings.<field> ... else ...` resolves a default "
        "at the use site; resolve it in Settings"
        for site in sites
        if _is_settings_fallback(site.node, names) and (site.module, site.function) not in NONE_SETTING_READ_SITES
    ]


def _none_setting_reads(sites: list[Site]) -> list[Site]:
    names = _settings_aliases(sites)
    return [s for s in sites if _settings_field(s.node, names) in SETTINGS_DEFAULTING_TO_NONE]


def find_unlisted_none_setting_reads(sites: list[Site]) -> list[str]:
    return _over_allowance(
        _none_setting_reads(sites),
        NONE_SETTING_READ_SITES,
        "reads a Settings field that defaults to None outside the function that resolves it",
    )


def _is_none_field_call(node: ast.expr) -> bool:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Field"):
        return False
    default = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "default"), None)
    return default is not None and _is_none_constant(default)


def _annotated_none_field(annotation: ast.expr) -> bool:
    return any(_is_none_field_call(child) for child in ast.walk(annotation) if isinstance(child, ast.expr))


def _defaults_to_none(node: ast.AST) -> str | None:
    if not (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)):
        return None
    value = node.value
    if value is None:
        return node.target.id if _annotated_none_field(node.annotation) else None
    return node.target.id if _is_none_constant(value) or _is_none_field_call(value) else None


def _settings_classes(sites: list[Site]) -> frozenset[str]:
    classes = {site.node for site in sites if isinstance(site.node, ast.ClassDef)}
    names = {SETTINGS_BASE}
    grown = True
    while grown:
        found = {
            c.name
            for c in classes
            if any((base.id if isinstance(base, ast.Name) else getattr(base, "attr", "")) in names for base in c.bases)
        }
        grown = not found <= names
        names |= found
    return frozenset(names - {SETTINGS_BASE})


def _none_settings(sites: list[Site]) -> list[tuple[Site, str]]:
    classes = _settings_classes(sites)
    return [
        (site, name)
        for site in sites
        if site.function in classes and (name := _defaults_to_none(site.node)) is not None
    ]


def find_unlisted_none_settings(sites: list[Site]) -> list[str]:
    return [
        f"{site.where()}: {site.function}.{name} defaults to None; give it a real default "
        "or name why None is a real absence in SETTINGS_DEFAULTING_TO_NONE"
        for site, name in _none_settings(sites)
        if name not in SETTINGS_DEFAULTING_TO_NONE
    ]


def _is_id_name(name: str) -> bool:
    return any(word.lower() in ID_WORDS for word in WORD_BOUNDARY_RE.split(name))


def _is_bare_str(annotation: ast.expr) -> bool:
    if isinstance(annotation, ast.Name):
        return annotation.id == "str"
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        return _is_bare_str(annotation.left) or _is_bare_str(annotation.right)
    return False


def _http_marker_aliases(metadata: list[ast.expr]) -> list[str] | None:
    markers = [m for m in metadata if isinstance(m, ast.Call) and isinstance(m.func, ast.Name)]
    http_markers = [m for m in markers if isinstance(m.func, ast.Name) and m.func.id in HTTP_PARAMETER_MARKERS]
    if not http_markers:
        return None
    return [
        kw.value.value
        for m in http_markers
        for kw in m.keywords
        if kw.arg == "alias" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)
    ]


def _annotation_aliases(sites: list[Site]) -> dict[str, ast.expr]:
    aliases: dict[str, ast.expr] = {}
    for site in sites:
        node = site.node
        if site.function or not isinstance(node, (ast.Assign, ast.TypeAlias)):
            continue
        if isinstance(node, ast.TypeAlias) and isinstance(node.name, ast.Name):
            aliases[node.name.id] = node.value
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            aliases[node.targets[0].id] = node.value
    return aliases


def _raw_str_http_names(arg: ast.arg, aliases: dict[str, ast.expr]) -> list[str] | None:
    annotation = arg.annotation
    if isinstance(annotation, ast.Name) and annotation.id in aliases:
        annotation = aliases[annotation.id]
    if annotation is None:
        return None
    if _is_bare_str(annotation):
        return [arg.arg]
    if not (isinstance(annotation, ast.Subscript) and isinstance(annotation.value, ast.Name)):
        return None
    if annotation.value.id != "Annotated" or not isinstance(annotation.slice, ast.Tuple):
        return None
    inner, *metadata = annotation.slice.elts
    aliases = _http_marker_aliases(metadata)
    if aliases is None or not _is_bare_str(inner):
        return None
    return [arg.arg, *aliases]


def find_raw_id_route_parameters(sites: list[Site]) -> list[str]:
    aliases = _annotation_aliases(sites)
    violations: list[str] = []
    for site in sites:
        if not (
            site.module.startswith(ROUTES_PACKAGE) and isinstance(site.node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ):
            continue
        for arg in [*site.node.args.posonlyargs, *site.node.args.args, *site.node.args.kwonlyargs]:
            names = _raw_str_http_names(arg, aliases)
            if names and any(map(_is_id_name, names)):
                violations.append(
                    f"{site.where()}: parameter `{arg.arg}` reads an id as a raw str; "
                    "take the typed Annotated dependency from web/validation.py"
                )
    return violations


def _fail_message(violations: list[str]) -> str:
    return f"{RULE} is broken:\n" + "\n".join(violations)


def _parse(source: str, module: str) -> list[Site]:
    return list(_sites(module, ast.parse(source)))


def test_raw_xml_is_read_only_by_the_boundary_modules() -> None:
    violations = find_raw_xml_imports(_all_sites())
    assert not violations, _fail_message(violations)


def test_isinstance_is_called_only_in_listed_boundary_functions() -> None:
    violations = find_unlisted_isinstance(_all_sites())
    assert not violations, _fail_message(violations)


def test_empty_string_sentinels_appear_only_in_listed_boundary_functions() -> None:
    violations = find_unlisted_empty_string_sentinels(_all_sites())
    assert not violations, _fail_message(violations)


def test_route_handlers_take_ids_through_typed_dependencies() -> None:
    violations = find_raw_id_route_parameters(_all_sites())
    assert not violations, _fail_message(violations)


def test_outgoing_data_is_built_from_frozen_models() -> None:
    sites = _all_sites()
    violations = find_unlisted_typed_dicts(sites) + find_unlisted_none_filtered_dicts(sites)
    assert not violations, _fail_message(violations)


def test_setting_defaults_are_resolved_once_in_settings() -> None:
    sites = _all_sites()
    violations = (
        find_unlisted_none_settings(sites) + find_settings_fallbacks(sites) + find_unlisted_none_setting_reads(sites)
    )
    assert not violations, _fail_message(violations)


def test_allowlists_name_only_existing_sites() -> None:
    sites = _all_sites()
    isinstance_counts = _count_by_function([s for s in sites if _is_isinstance_call(s.node)])
    empty_counts = _count_by_function([s for s in sites if _is_empty_string_sentinel(s.node)])
    stale = [f"isinstance {key}" for key in ISINSTANCE_SITES if isinstance_counts[key] < ISINSTANCE_SITES[key]]
    stale += [f"empty string {key}" for key in EMPTY_STRING_SITES if empty_counts[key] < EMPTY_STRING_SITES[key]]
    none_settings = {name for _, name in _none_settings(sites)}
    stale += [f"None setting {name}" for name in SETTINGS_DEFAULTING_TO_NONE if name not in none_settings]
    reads = _count_by_function(_none_setting_reads(sites))
    stale += [
        f"None setting read {key}" for key in NONE_SETTING_READ_SITES if reads[key] < NONE_SETTING_READ_SITES[key]
    ]
    filtered = _count_by_function([s for s in sites if _is_none_filtered_dict(s.node)])
    stale += [
        f"None-filtered dict {key}" for key in NONE_FILTERED_DICT_SITES if filtered[key] < NONE_FILTERED_DICT_SITES[key]
    ]
    assert not stale, "Lower or drop these allowlist entries, the sites are gone:\n" + "\n".join(stale)


def test_detects_an_xml_parser_and_raw_helpers_outside_the_boundary() -> None:
    sites = _parse(
        "import xmltodict\nfrom sonoplay.dlna.xml import element, UPNP_AVT_SERVICE_TYPE\n", "plex/adapters.py"
    )
    assert len(find_raw_xml_imports(sites)) == 2
    assert find_raw_xml_imports(_parse("from sonoplay.dlna.xml import unescape_xml\n", "plex/adapters.py"))
    assert find_raw_xml_imports(_parse("from sonoplay.dlna.xml import element\n", "dlna/upnp_documents.py")) == []


def test_detects_a_new_isinstance_in_a_core_function() -> None:
    source = "def update_state(event):\n    return isinstance(event, str)\n"
    assert find_unlisted_isinstance(_parse(source, "plex/adapters.py"))


def test_detects_an_empty_string_sentinel_in_core_code() -> None:
    assert find_unlisted_empty_string_sentinels(_parse("def f(uri):\n    return uri == ''\n", "plex/adapters.py"))
    assert find_unlisted_empty_string_sentinels(_parse("def f(uri):\n    return uri or ''\n", "plex/adapters.py"))
    defaults = "def f(e):\n    a = e.uri if e.uri else ''\n    b = e.get('uri', '')\n    return a, b\n"
    assert len(find_unlisted_empty_string_sentinels(_parse(defaults, "plex/adapters.py"))) == 2
    suffix = "def f(reason):\n    return f' ({reason})' if reason else ''\n"
    assert find_unlisted_empty_string_sentinels(_parse(suffix, "plex/adapters.py")) == []


def test_detects_a_raw_str_id_parameter_on_a_route() -> None:
    source = (
        "async def link(uuid: Annotated[str, Form()], name: Annotated[str, Form()] = ''): ...\n"
        "async def poll(raw: Annotated[str | None, Header(alias='x-plex-client-identifier')] = None): ...\n"
        "async def page(pin_id: str): ...\n"
    )
    assert len(find_raw_id_route_parameters(_parse(source, "web/routes/ui.py"))) == 3
    aliased = "RawUuid = Annotated[str, Form()]\nasync def link(uuid: RawUuid): ...\n"
    assert find_raw_id_route_parameters(_parse(aliased, "web/routes/ui.py"))
    assert find_raw_id_route_parameters(_parse(source, "web/validation.py")) == []


def test_detects_a_typed_dict_and_a_none_filtered_dict() -> None:
    typed_dicts = (
        "class Row(TypedDict):\n    a: int\n",
        "class Row(typing.TypedDict):\n    a: int\n",
        "Row = TypedDict('Row', {'a': int})\n",
        "from typing import TypedDict as TD\n",
    )
    for source in typed_dicts:
        assert find_unlisted_typed_dicts(_parse(source, "web/schemas.py")), source
    filtered = (
        "def f(d):\n    return {k: v for k, v in d.items() if v is not None}\n",
        "def f(d):\n    return {k: v for k, v in d.items() if k in W and v is not None}\n",
        "def f(d):\n    return {k: v for k, v in d.items() if not v is None}\n",
        "def f(d):\n    return {k: v for k, v in d.items() if v != None}\n",
        "def f(d):\n    return dict((k, v) for k, v in d.items() if v is not None)\n",
        "def f(d):\n    return dict(filter(lambda kv: kv[1] is not None, d.items()))\n",
        "def f(a, b):\n    return {'a': a, **({'b': b} if b is not None else {})}\n",
        "def f(a, b):\n    out = {'a': a}\n    if b is not None:\n        out['b'] = b\n    return out\n",
    )
    for source in filtered:
        assert find_unlisted_none_filtered_dicts(_parse(source, "plex/adapters.py")), source
    kept = "def f(d):\n    return {k: v for k, v in d.items() if k != 'x'}\n"
    assert find_unlisted_none_filtered_dicts(_parse(kept, "plex/adapters.py")) == []


def test_detects_a_none_setting_declared_any_way() -> None:
    declarations = (
        "client_name: str | None = None",
        "client_name: str | None = Field(None, alias='CLIENT_NAME')",
        "client_name: str | None = Field(default=None)",
        "client_name: Annotated[str | None, Field(default=None)]",
    )
    for declaration in declarations:
        source = f"class Settings(BaseSettings):\n    host_ip: str | None = None\n    {declaration}\n"
        violations = find_unlisted_none_settings(_parse(source, SETTINGS_MODULE))
        assert len(violations) == 1 and "client_name" in violations[0], declaration
    mixin = "class Base(BaseSettings):\n    x: int = 1\nclass Extra(Base):\n    client_name: str | None = None\n"
    assert find_unlisted_none_settings(_parse(mixin, "settings/extra.py"))


def test_detects_a_settings_fallback_at_a_use_site() -> None:
    fallbacks = (
        "def f(device):\n    return settings.client_model or device.model\n",
        "def f(self):\n    return self._settings.product or 'x'\n",
        "def f(d):\n    return settings.product if settings.product is not None else d.model\n",
        "def f(d):\n    return settings.product if settings.product else d.model\n",
        "def f(d):\n    return (m := settings.product) or d.model\n",
        "def f(d):\n    return getattr(settings, 'product') or d.model\n",
        "def f(d):\n    return settings.audio.limit or 3\n",
        "from sonoplay.settings import settings as cfg\ndef f(d):\n    return cfg.product or d.model\n",
    )
    for source in fallbacks:
        assert find_settings_fallbacks(_parse(source, "plex/plex_lib.py")), source
    assert find_settings_fallbacks(_parse("def f(a, b):\n    return a or settings.product\n", "x.py")) == []


def test_detects_a_none_setting_read_outside_its_resolution_point() -> None:
    copied = "def f(d):\n    m = settings.client_model\n    return m or d.model\n"
    assert find_unlisted_none_setting_reads(_parse(copied, "plex/plex_lib.py"))
    resolved = (
        "class PlexClientHeaders:\n    def identifying(cls, device):\n"
        "        return settings.client_model, settings.client_device\n"
    )
    assert find_unlisted_none_setting_reads(_parse(resolved, "plex/headers.py")) == []
