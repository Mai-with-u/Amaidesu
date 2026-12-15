"""工具提供者分类目录装配

工具页侧边栏与提供者分组的数据源装配：以运行时注册表为事实源
（``ToolOperations.list_providers()``，含连接失败降级登记的 0 工具 Provider），
∪ 配置声明态（``[tools.*]`` 段键：enabled=false 未装配的提供者也展示）。
HTTP 语义（503 / 400 / 写回映射）留在 api 层。
"""

from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from src.modules.logging import get_logger
from src.modules.tools.models import ToolExecutionResult

logger = get_logger("ToolCatalog")

# 分类展示顺序（固定词表；注册表出现词表外分类时按名排序追加在后）。
# 提供者成员不再静态硬编码——注册表（运行态）∪ 配置段键（声明态）。
CATEGORY_ORDER: Tuple[str, ...] = ("avatar", "studio", "vision", "memory", "web", "mcp", "game", "framework")

# 已知提供者的展示描述（(分类, 提供者键) → 文案）。仅为显示元数据，不构成
# 成员事实；查不到的提供者按分类给默认描述。
PROVIDER_DESCRIPTIONS: Dict[Tuple[str, str], str] = {
    ("avatar", "vts"): "VTubeStudio 控制",
    ("avatar", "vrchat"): "VRChat OSC 桥接",
    ("avatar", "warudo"): "Warudo 控制",
    ("studio", "obs"): "OBS Studio 控制",
    ("vision", "vision"): "视觉感知（vision_look_at_screen）",
    ("memory", "memory"): "主播记忆（memory_recall）",
    ("web", "search"): "联网搜索（web_search / web_fetch_url）",
    ("game", "text_adv"): "文字冒险游戏（text_adv_*）",
    ("framework", "framework"): "框架内置（framework_*，如 AgentControl）",
}

# 成员来自 [tools.<分类>] 直接子段键的分类（enabled / config 之外的子键 =
# 提供者声明；enabled=false 的声明提供者也展示——"配置已声明、重启后装配"）。
# （avatar 分类已迁出：成员段在 avatar.toml [avatar.platform]，下方单独补卡。）
_CONFIG_MEMBER_CATEGORIES: Tuple[str, ...] = ("studio", "web")
# 工具分类 "game" 的判据：名册里除框架自己的主播 Agent 之外，剩下的都是游戏 Agent
# （主播 Agent 唯一且自我驱动，游戏 Agent 命令驱动）。这里不列举任何具体游戏名——
# 接哪款游戏由 agents.enabled 决定，后端分类不随游戏增减而改。
_NON_GAME_AGENT_NAMES: Tuple[str, ...] = ("streamer",)

# 分类级开关的成员（键与分类名相同，配置段为 [tools.<分类>]）。
CATEGORY_LEVEL_KEYS = {"vision"}

# 随 Agent 启用的分类（不可开关；提供者 = Agent 自声明，注册表动态发现）。
# memory = 主播记忆工具，随主播 Agent 注册；game = 游戏 Agent 自有工具；framework = 框架内置
AGENT_CATEGORIES: Tuple[str, ...] = ("game", "framework", "memory")

# MCP 分类（提供者 = 注册表 MCP Provider ∪ [tools.mcp.config.servers] 配置键）。
MCP_CATEGORY = "mcp"


# 开关地址解析（control 端点的写回键位与名单增删，HTTP 语义留在 api 层）


class ProviderSwitchError(ValueError):
    """提供者开关地址无法解析（api 层按子类映射 HTTP 状态码）。"""


class ProviderNotSwitchableError(ProviderSwitchError):
    """随 Agent 启用的分类不可开关（开关随 agents.enabled）。"""


class UnknownProviderError(ProviderSwitchError):
    """分类与提供者键不构成可识别的开关成员。"""


class SwitchAddressIncompleteError(ProviderSwitchError):
    """注册表记录透出的开关地址声明缺 file 或 key。"""


class McpServerAddressMissingError(ProviderSwitchError):
    """全局 MCP server 未配置连接地址（http 传输缺 url / stdio 传输缺 command），启用被拒绝。"""


class ProviderSwitchChange(NamedTuple):
    """一次提供者开关写回的统一形状：统一写管线的 API 键、目标值与响应话术主语。"""

    api_key: str
    value: Any
    subject: str


def _update_list_membership(names: List[str], key: str, add: bool) -> List[str]:
    """名单成员关系增删（add 加入 / 移除，保持既有顺序，去重不重排）。"""
    if add:
        if key not in names:
            names.append(key)
        return names
    return [n for n in names if n != key]


def _ensure_mcp_server_address_configured(tools_cfg: Dict[str, Any], key: str) -> None:
    """启用全局 MCP server 前校验其连接地址已配置，缺则拒绝写回。

    enabled=true 而 url（http 传输）/ command（stdio 传输）为空是"必然连不上"
    的组合——Schema 允许空串占位，连接期才报错且运营面只见泛化失败文案；
    本校验把这种条目挡在落盘前。transport 缺省按 Schema 默认 http 判。
    """
    mcp_section = tools_cfg.get(MCP_CATEGORY)
    mcp_section = mcp_section if isinstance(mcp_section, dict) else {}
    config_section = mcp_section.get("config")
    config_section = config_section if isinstance(config_section, dict) else {}
    servers = config_section.get("servers")
    servers = servers if isinstance(servers, dict) else {}
    server_cfg = servers.get(key)
    server_cfg = server_cfg if isinstance(server_cfg, dict) else {}
    transport = server_cfg.get("transport")
    transport = transport if isinstance(transport, str) and transport else "http"
    required_field = "url" if transport == "http" else "command"
    if server_cfg.get(required_field):
        return
    raise McpServerAddressMissingError(
        f"MCP server '{key}' 未配置连接地址（transport={transport} 需要 {required_field}）：先补齐再启用，"
        "否则会落成必然连不上的条目"
    )


def build_provider_switch_change(
    category: str,
    key: str,
    enable: bool,
    provider_records: List[Dict[str, Any]],
    read_avatar_platform_doc: Callable[[], Dict[str, Any]],
    tools_cfg: Dict[str, Any],
) -> ProviderSwitchChange:
    """解析提供者开关的写回地址并算出目标值。

    写回位置按成员类型区分（点分键，带配置文件 scope 前缀，直接可投
    ``apply_config_updates``）：
    - 提供者自带开关地址（``switch_config``，如 Agent 私有 MCP）：写声明的
      文件与键（``agents.minecraft.mcp.enabled`` → agents.toml）
    - avatar 平台成员：``avatar.platform.enabled`` 启用名单增删（文件根即
      AvatarRootConfig，无 avatar 前缀）
    - mcp 全局 server：``tools.mcp.config.servers.<键>.enabled``；启用方向
      先校验连接地址已配置（缺则抛 ``McpServerAddressMissingError``），
      避免"enabled=true 而 url/command 为空"的必然连不上条目落盘
    - 分类级开关（键与分类名相同）：``tools.<分类>.enabled``；其余成员写
      ``tools.<分类>.<键>.enabled``
    - game / framework / memory 等随 Agent 分类与未知成员抛
      ``ProviderSwitchError`` 子类（api 层映射 400 / 500）

    Args:
        provider_records: 运营面提供者记录清单（``list_providers`` 透出，
            含 ``switch_config`` 声明）。
        read_avatar_platform_doc: avatar.toml 文档惰性读取器（仅 avatar
            分支调用，文件 I/O 留在调用方）。
        tools_cfg: ``[tools]`` 段配置文档（仅 mcp 全局 server 分支调用，
            供连接地址校验读取）。
    """
    if category in AGENT_CATEGORIES:
        raise ProviderNotSwitchableError("随 Agent 启用的工具分类不可开关（随 agents.enabled）")

    switch = next(
        (
            record["switch"]
            for record in provider_records
            if record.get("name") == key and isinstance(record.get("switch"), dict)
        ),
        None,
    )
    if switch is not None:
        file_name = str(switch.get("file") or "")
        dotted_key = str(switch.get("key") or "")
        if not file_name or not dotted_key:
            raise SwitchAddressIncompleteError(f"提供者 {category}/{key} 的开关地址声明不完整")
        scope = file_name.removesuffix(".toml")
        return ProviderSwitchChange(f"{scope}.{dotted_key}", enable, f"工具提供者 {category}.{key}")

    if category == MCP_CATEGORY:
        if enable:
            _ensure_mcp_server_address_configured(tools_cfg, key)
        return ProviderSwitchChange(
            f"tools.tools.{MCP_CATEGORY}.config.servers.{key}.enabled", enable, f"工具提供者 {category}.{key}"
        )
    if category == "avatar":
        doc = read_avatar_platform_doc()
        platform = doc.get("platform")
        platform = platform if isinstance(platform, dict) else {}
        raw = platform.get("enabled", [])
        names = [n for n in raw if isinstance(n, str)] if isinstance(raw, list) else []
        return ProviderSwitchChange(
            "avatar.platform.enabled", _update_list_membership(names, key, add=enable), f"虚拟形象平台 {category}.{key}"
        )
    if (category, key) in PROVIDER_DESCRIPTIONS:
        # tools.toml 的文件 scope 前缀也是 "tools"（与段名同字），故 API 键呈双 tools
        in_file_key = f"tools.{category}.enabled" if key in CATEGORY_LEVEL_KEYS else f"tools.{category}.{key}.enabled"
        return ProviderSwitchChange(f"tools.{in_file_key}", enable, f"工具提供者 {category}.{key}")
    raise UnknownProviderError(f"未知工具提供者: {category}/{key}")


def build_disabled_tools_change(tools_doc: Dict[str, Any], full_name: str, enable: bool) -> List[str]:
    """算出工具级停用名单 ``tools.disabled_tools`` 的新值（排序去重）。

    Args:
        tools_doc: tools.toml 文档（调用方读文件，本函数只做名单增删）。
    """
    tools_section = tools_doc.get("tools")
    tools_section = tools_section if isinstance(tools_section, dict) else {}
    raw = tools_section.get("disabled_tools")
    disabled = [n for n in raw if isinstance(n, str)] if isinstance(raw, list) else []
    # 停用名单是排除名单：启用 = 移出名单，停用 = 加入名单（与启用名单方向相反）
    return sorted(set(_update_list_membership(disabled, full_name, add=not enable)))


def runtime_tool_counts(registry: Any) -> Dict[Tuple[str, str], Tuple[int, int]]:
    """按 (分类, 工具 provider 标识) 统计工具数，返回 (全集数, 停用数)。

    统计包含停用工具——工具页展示提供者的工具全集，停用数供行级开关渲染。
    熔断（tripped）工具也纳入全集统计（与停用并列可见），便于面板观察
    运行态健康徽标。
    """
    counts: Dict[Tuple[str, str], Tuple[int, int]] = {}
    try:
        for spec in registry.list_tools(include_disabled=True, include_tripped=True):
            # category_of 按注册表索引键（全名）反查，传短名会落空导致计数归错类
            key = (registry.category_of(spec.full_name), getattr(spec, "provider", "") or "")
            total, disabled = counts.get(key, (0, 0))
            # is_disabled 按注册表全名键判停用（_disabled 存 _tools 的键，即全名），
            # 传裸名恒判 False——停用计数会恒 0
            counts[key] = (total + 1, disabled + (1 if registry.is_disabled(spec.full_name) else 0))
    except Exception:
        logger.warning("统计运行态工具计数失败，提供者卡片按 0 工具展示", exc=True)
    return counts


def safe_list_providers(operations: Any) -> List[Dict[str, Any]]:
    """取 Provider 运营摘要清单（``ToolOperations.list_providers``；mock 未实现时返回空列表）。"""
    fn = getattr(operations, "list_providers", None)
    if fn is None:
        return []
    try:
        records = fn()
    except Exception:  # noqa: BLE001 - 兼容层兜底
        logger.warning("list_providers 调用失败，按空提供者列表处理", exc=True)
        return []
    return [r for r in records if isinstance(r, dict)]


def _default_description(category: str, key: str) -> str:
    known = PROVIDER_DESCRIPTIONS.get((category, key), "")
    if known:
        return known
    return "MCP server" if category == MCP_CATEGORY else ""


def _dotted_get(data: Dict[str, Any], dotted: str) -> Any:
    """按点分路径读嵌套 dict 值（任一层缺失返回 None）。"""
    current: Any = data
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _config_only_card(category: str, key: str, counts: Dict[Tuple[str, str], Tuple[int, int]]) -> Dict[str, Any]:
    total, disabled = counts.get((category, key), (0, 0))
    return {
        "key": key,
        "provider_name": key,
        "description": _default_description(category, key),
        "tool_count": total,
        "disabled_count": disabled,
        "registered": False,
        "degraded": False,
        "supports_reconnect": False,
        "last_error": "",
        "switch": None,
    }


def build_tool_catalog(
    operations: Any, registry: Any, tools_cfg: Dict[str, Any], main_config: Dict[str, Any]
) -> Dict[str, List[Dict[str, Any]]]:
    """装配工具提供者分类目录（注册表运行态 ∪ 配置声明态）。

    Args:
        operations: 工具运营面（``ToolOperations``）——提供者卡片记录来源
            （``list_providers``，含连接失败降级登记的 0 工具 Provider）。
        registry: 工具注册表——运行态工具计数来源（``list_tools`` /
            ``category_of`` / ``is_disabled``）。
        tools_cfg: 主配置 ``[tools]`` 段（声明态）。
        main_config: 主配置全集（agents 启用名单 / avatar 平台名单）。

    每个提供者卡片携带：配置态（``enabled`` / ``in_config`` / ``switchable``）、
    运行态（``tool_count`` / ``disabled_count`` / ``registered`` / ``degraded`` /
    ``last_error`` / ``supports_reconnect``）与 ``notice`` 管理提示。
    分类 = Provider 自声明 ``category``，固定词表外按名排序追加。
    """
    main_config = main_config if isinstance(main_config, dict) else {}
    agents_cfg = main_config.get("agents")
    agents_cfg = agents_cfg if isinstance(agents_cfg, dict) else {}
    agents_enabled = agents_cfg.get("enabled", [])
    agents_enabled = agents_enabled if isinstance(agents_enabled, list) else []
    counts = runtime_tool_counts(registry)

    # 卡片收集：注册表记录建卡（provider 自声明分类）∪ 配置段键补卡
    entries: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for record in safe_list_providers(operations):
        key = str(record.get("name") or "")
        category = str(record.get("category") or "")
        if not key or not category:
            continue
        tool_count = int(record.get("tool_count", 0) or 0)
        switch = record.get("switch") if isinstance(record.get("switch"), dict) else None
        entries[(category, key)] = {
            "key": key,
            "provider_name": key,
            "description": _default_description(category, key),
            "tool_count": tool_count,
            "disabled_count": int(record.get("disabled_count", 0) or 0),
            "registered": True,
            # 0 工具才可能是降级；报告了"已连接"的（如不向 LLM 暴露工具的 VTS）不算
            "degraded": tool_count == 0 and record.get("connected") is not True,
            "supports_reconnect": bool(record.get("supports_reconnect", False)),
            "last_error": str(record.get("last_error", "") or ""),
            "switch": switch,
        }

    for category in _CONFIG_MEMBER_CATEGORIES:
        section = tools_cfg.get(category)
        section = section if isinstance(section, dict) else {}
        for key, member_cfg in section.items():
            if key in ("enabled", "config") or not isinstance(member_cfg, dict):
                continue
            entries.setdefault((category, key), _config_only_card(category, key, counts))

    # avatar 平台声明补卡：成员段 = avatar.toml [platform] 下除 enabled 名单外的表
    # （合并视图拍平后 avatar.toml 顶层段直接在 main_config 顶层：platform / lipsync）
    avatar_platform = main_config.get("platform")
    avatar_platform = avatar_platform if isinstance(avatar_platform, dict) else {}
    avatar_enabled = avatar_platform.get("enabled", [])
    avatar_enabled = avatar_enabled if isinstance(avatar_enabled, list) else []
    for key, member_cfg in avatar_platform.items():
        if key == "enabled" or not isinstance(member_cfg, dict):
            continue
        entries.setdefault(("avatar", key), _config_only_card("avatar", key, counts))
    for category in sorted(CATEGORY_LEVEL_KEYS):
        section = tools_cfg.get(category)
        if isinstance(section, dict) and section:
            entries.setdefault((category, category), _config_only_card(category, category, counts))
    mcp_cfg = tools_cfg.get(MCP_CATEGORY)
    mcp_cfg = mcp_cfg if isinstance(mcp_cfg, dict) else {}
    mcp_config = mcp_cfg.get("config")
    mcp_config = mcp_config if isinstance(mcp_config, dict) else {}
    servers_cfg = mcp_config.get("servers")
    servers_cfg = servers_cfg if isinstance(servers_cfg, dict) else {}
    for key, cfg in servers_cfg.items():
        if isinstance(cfg, dict) and cfg:
            entries.setdefault((MCP_CATEGORY, key), _config_only_card(MCP_CATEGORY, key, counts))
    # 首次发现：已知提供者元数据表补卡（从未声明也未装配的提供者保持可见
    # 可开启）；随 Agent 分类（game/framework）不预设——由注册表动态发现
    for category, key in PROVIDER_DESCRIPTIONS:
        if category in AGENT_CATEGORIES:
            continue
        entries.setdefault((category, key), _config_only_card(category, key, counts))

    # 配置态叠加：enabled / in_config / switchable / notice
    for (category, key), entry in entries.items():
        switch = entry.pop("switch", None)
        if switch:
            # 提供者自带开关地址（Agent 私有 MCP 等）：按声明从对应文件读状态
            value = _dotted_get(main_config, str(switch.get("key") or ""))
            entry["enabled"] = bool(value) if value is not None else True
            entry["in_config"] = value is not None
            entry["notice"] = (
                "停用只卸载工具清单；独立装配的身体事件采集器仍会连接此 server（见采集器页）"
                if switch.get("file") == "agents.toml"
                else ""
            )
        elif category in AGENT_CATEGORIES:
            # 随 Agent 启用：分类级 flag（有启用中的游戏 Agent / 主播 Agent 在册）
            if category == "game":
                entry["enabled"] = any(name not in _NON_GAME_AGENT_NAMES for name in agents_enabled)
            elif category == "memory":
                entry["enabled"] = all(name in agents_enabled for name in _NON_GAME_AGENT_NAMES)
            else:
                entry["enabled"] = category in agents_enabled
            entry["in_config"] = True
            entry["notice"] = ""
        elif key in CATEGORY_LEVEL_KEYS and category == key:
            section = tools_cfg.get(category)
            section = section if isinstance(section, dict) else {}
            entry["enabled"] = bool(section.get("enabled", False))
            entry["in_config"] = bool(section)
            entry["notice"] = ""
        elif category == MCP_CATEGORY:
            cfg = servers_cfg.get(key)
            entry["enabled"] = bool((cfg or {}).get("enabled", True)) if isinstance(cfg, dict) else True
            entry["in_config"] = isinstance(cfg, dict) and bool(cfg)
            entry["notice"] = ""
        elif category == "avatar":
            # avatar 平台开合 = 启用名单的成员关系；名单即声明（typed 成员段
            # 因禁 None 全量落盘，段存在不等于用户声明，名单外 = 待开启）
            entry["enabled"] = key in avatar_enabled
            entry["in_config"] = key in avatar_enabled
            entry["notice"] = ""
        else:
            category_cfg = tools_cfg.get(category)
            category_cfg = category_cfg if isinstance(category_cfg, dict) else {}
            member_cfg = category_cfg.get(key)
            member_cfg = member_cfg if isinstance(member_cfg, dict) else {}
            entry["enabled"] = bool(member_cfg.get("enabled", False))
            entry["in_config"] = bool(member_cfg)
            entry["notice"] = ""
        entry["switchable"] = category not in AGENT_CATEGORIES

    # 分类组装：固定词表全量输出（空分类保持侧边栏稳定），词表外按名追加
    seen = {category for category, _key in entries}
    ordered = list(CATEGORY_ORDER) + sorted(seen - set(CATEGORY_ORDER))
    categories: List[Dict[str, Any]] = []
    for category in ordered:
        providers = [entry for (cat, _key), entry in entries.items() if cat == category]
        providers.sort(key=lambda e: (e["description"] == "", e["key"]))
        categories.append({"category": category, "providers": providers})
    return {"categories": categories}


# 工具清单 / 调试调用的条目构造（工具页前端消费的字典形态）


# JSON Schema 类型 → 前端 ParameterType 的映射。
# 标量类型映射为对应控件；array/object/缺失 type 等一律落 "json"
# （前端渲染 JSON 文本域，提交时解析）——参数不允许被静默丢弃。
_TYPE_MAP: Dict[str, str] = {
    "string": "string",
    "integer": "integer",
    "number": "number",
    "boolean": "boolean",
}


def convert_parameters_schema(schema: Any) -> Dict[str, Dict[str, Any]]:
    """把 JSON Schema 形态的 parameters_schema 转成前端 ParameterSpec 字典。

    输入形态（ToolSpec.parameters_schema 约定的 JSON Schema 形状）：
        {"type": "object", "properties": {"k": {"type": "string", "description": "..."}},
         "required": ["k"]}

    输出形态（前端工具页消费的 ``Record<key, ParameterSpec>``）：
        {"k": {"type": "string", "required": True, "description": "...",
               "default": ..., "minimum": ..., "maximum": ...}}

    标量类型按 _TYPE_MAP 映射；array/object/缺失 type 等非标量一律落
    "json"（MCP 工具的复杂参数经此保留完整形态，前端以 JSON 文本域承载）。
    非 dict 输入返回空 dict；缺 properties 时返回空 dict。
    """
    if not isinstance(schema, dict):
        return {}
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return {}
    required = schema.get("required")
    required_set: set[str] = set(required) if isinstance(required, list) else set()

    result: Dict[str, Dict[str, Any]] = {}
    for key, prop in properties.items():
        if not isinstance(key, str):
            continue
        prop_dict = prop if isinstance(prop, dict) else {}
        json_type = prop_dict.get("type")
        param_type = _TYPE_MAP.get(json_type) if isinstance(json_type, str) else None
        if param_type is None:
            # array/object/缺失 type 等非标量 → json（前端 JSON 文本域承载），
            # 参数不允许被静默丢弃——MCP 工具普遍带复杂参数
            param_type = "json"
        entry: Dict[str, Any] = {"type": param_type, "required": key in required_set}
        for src_key, dst_key in (
            ("description", "description"),
            ("default", "default"),
            ("minimum", "minimum"),
            ("maximum", "maximum"),
        ):
            if src_key in prop_dict:
                entry[dst_key] = prop_dict[src_key]
        result[key] = entry
    return result


def build_action_entry(
    spec: Any,
    category: str,
    disabled: bool = False,
    owner_agent: str = "",
    supports_reconnect: bool = False,
) -> Dict[str, Any]:
    """构造单个工具条目（工具清单视图，供前端展示）。

    ``full_name`` 是注册表调用键（``<provider>_<工具名>``），前端调试调用与
    停用开关都以它为标识——裸名仅作展示。

    ``owner_agent`` 由调用方从 registry 传入（scoped_owner_of）；空串表示无
    归属限定（通用工具）。前端"归属列展示"留待后续——目前默认返回全部已含。

    ``supports_reconnect`` 由调用方按归属 Provider 判定（registry 提
    供 ``provider_supports_reconnect(name)``）；用于工具行渲染"手动重连"
    按钮的可视条件。无连接语 Provider 一律 False。
    """
    entry: Dict[str, Any] = {
        "name": spec.name,
        "full_name": spec.full_name,
        "description": getattr(spec, "description", "") or "",
        "parameters": convert_parameters_schema(getattr(spec, "parameters_schema", None)),
        "provider": getattr(spec, "provider", "") or "",
        "kind": getattr(spec, "kind", "") or "sync",
        "category": category,
        "disabled": disabled,
        "owner_agent": owner_agent,
        "supports_reconnect": supports_reconnect,
    }
    if entry["kind"] == "async":
        entry["result_event"] = spec.resolve_result_event()
    return entry


def format_tool_health(entry: Any) -> Optional[Dict[str, Any]]:
    """从快照单项构建响应 health 字段；absent / 无效输入返回 None。

    触发条件：工具有过失败历史（即出现在快照里）；不存在则视为"无历史"，
    响应字段不出现 health。前端按"无徽标"渲染。
    """
    if not isinstance(entry, dict):
        return None
    state = entry.get("state")
    if state not in ("tripped", "healthy"):
        return None
    return {
        "state": state,
        "failure_count": int(entry.get("failure_count", 0) or 0),
        "last_error": str(entry.get("last_error", "") or ""),
        "tripped_at_ms": int(entry.get("tripped_at_ms", 0) or 0),
    }


def _json_safe(value: Any) -> Any:
    """把工具返回值收敛为 JSON 可序列化形态（dict/list 递归，其余兜底 str()）。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return str(value)


def serialize_execution_result(result: ToolExecutionResult) -> Dict[str, Any]:
    """ToolExecutionResult（dataclass）→ 调试调用响应 dict（blocks 原样透出）。"""
    return {
        "success": result.success,
        "content": result.content,
        "blocks": [
            {
                "kind": block.kind,
                "text": block.text,
                "data": block.data,
                "mime_type": block.mime_type,
            }
            for block in result.blocks
        ],
        "error_message": result.error_message,
        "structured_content": _json_safe(result.structured_content),
        "duration_ms": result.duration_ms,
        "timestamp_ms": result.timestamp_ms,
    }
