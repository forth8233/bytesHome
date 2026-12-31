from __future__ import annotations

from dataclasses import dataclass, field as dc_field, replace
from typing import Any

DEFAULT_STEPS = {
    "brightness": 10.0,
    "colorTempKelvin": 500.0,
    "position": 10.0,
    "tilt": 10.0,
    "swingAngle": 10.0,
    "targetTemp": 1.0,
    "volumeLevel": 10.0,
    "fanSpeed": 1.0,
    "targetHumidity": 5.0,
}

# 旧词库/旧配置的不准确功能名，导入与查询时自动映射兼容：
# course（窗帘行程）→position（HA cover current_position/set_cover_position）；
# coolTemp/warmTemp（冷光/暖光是双色混光百分比、不是温度）→coolWhite/warmWhite；
# upDown（上一曲/下一曲）→track（HA media_next_track/media_previous_track）；
# fault（故障码）→faultCode。
# angle 已拆分：百叶倾斜 tilt（%，HA cover current_tilt_position）与空调摆风
# swingAngle（°，HA climate swing_mode/厂商角度属性）语义不同，不能无上下文
# 一对一映射，须按设备域判定（见 normalize_function 的 domain 参数），
# 无法判定时保留 angle 由上层落慢路径，不猜。
FUNCTION_ALIASES = {
    "course": "position",
    "coolTemp": "coolWhite",
    "warmTemp": "warmWhite",
    "upDown": "track",
    "fault": "faultCode",
    # 2026-12-31 四组调整：内部名与 HA 名对齐、重复功能合并
    "atomize": "mistLevel",
    "temperature": "targetTemp",  # 目标温度正式名 targetTemp（用户修正），temperature 作兼容别名
    "colorTemp": "colorTempKelvin",
    "volume": "volumeLevel",
    "stop": "playback",
    "systemSwitch": "status",
}

# 旧设备类型名的兼容映射：缩写展开（secu/env）、音箱不是泛称 media、
# 地暖不是泛称 heating。旧词库/旧群控配置导入时自动映射。
DEVICE_TYPE_ALIASES = {
    "secuSensor": "securitySensor",
    "envSensor": "environmentSensor",
    "media": "speaker",
    "heating": "floorHeating",
    # 2026-12-31：smartLock→lock（HA 域）、curtain/window→cover 子类、
    # cleaning 类别与扫地机器人 vacuum 分层。AC 按用户要求保留，不改 climate。
    "smartLock": "lock",
    "curtain": "coverCurtain",
    "window": "coverWindow",
    "cleaning": "categoryCleaning",
    "cooking": "categoryCooking",
    "furniture": "categoryFurniture",
    "bedding": "categoryBedding",
}

# 类别层（不是具体设备类型）：只做分组标注，不冒充可控设备。
DEVICE_CATEGORIES = {
    "categoryCleaning",
    "categoryCooking",
    "categoryFurniture",
    "categoryBedding",
}


def normalize_device_type(device_type: str) -> str:
    return DEVICE_TYPE_ALIASES.get(device_type, device_type)


def normalize_function(function: str, domain: str | None = None) -> str:
    if function == "angle":
        if domain == "cover":
            return "tilt"
        if domain == "climate":
            return "swingAngle"
        return "angle"
    if function == "mode":
        # mode 一词三义已拆：climate 运行模式 hvacMode，其余预设 presetMode
        return "hvacMode" if domain in (None, "climate", "water_heater") else "presetMode"
    if function == "speed":
        # speed 已拆：climate 风速档 fanMode，其余数值风速 fanSpeed
        return "fanMode" if domain == "climate" else "fanSpeed"
    return FUNCTION_ALIASES.get(function, function)


FUNCTION_LABELS = {
    "brightness": "亮度",
    "colorTempKelvin": "色温",
    "color": "颜色",
    "hvacMode": "运行模式",
    "fanMode": "风速模式",
    "presetMode": "预设模式",
    "mistLevel": "雾化量",
    "fanSpeed": "风速",
    "targetTemp": "温度",
    "coolWhite": "冷光",
    "warmWhite": "暖光",
    "targetHumidity": "湿度",
    "position": "行程",
    "tilt": "倾斜角度",
    "swingAngle": "摆风角度",
    "swingMode": "摆风模式",
    "angle": "角度",
    "volumeLevel": "音量",
    "source": "音源",
    "playback": "播放控制",
    "track": "切歌",
    "mute": "静音",
        "status": "状态",
    "faultCode": "故障码",
    "value": "数值",
}

DEVICE_TYPE_LABELS = {
    "light": "灯光",
    "AC": "空调",
    "floorHeating": "地暖",
    "freshAir": "新风",
    "coverCurtain": "窗帘",
    "coverWindow": "窗户",
    "speaker": "音箱",
    "fan": "风扇",
    "tv": "电视",
    "humidifier": "加湿器",
    "dehumidifier": "除湿机",
    "airPurifier": "空气净化器",
    "lock": "智能锁",
    "switch": "开关",
    "vacuum": "扫地机器人",
    "categoryCleaning": "清洁类",
    "categoryCooking": "厨电类",
    "categoryFurniture": "家私类",
    "categoryBedding": "寝具类",
    "environmentSensor": "环境传感",
    "securitySensor": "安防传感",
    "fireSensor": "消防传感",
}

DEVICE_TYPE_BY_DOMAIN = {
    "light": "light",
    "cover": "coverCurtain",
    "media_player": "speaker",
    "fan": "fan",
    "humidifier": "humidifier",
    "lock": "lock",
    "switch": "switch",
    "vacuum": "vacuum",
    "scene": "scene",
    "script": "script",
    "automation": "automation",
}

CONTROLLABLE_DOMAINS = {
    "light",
    "switch",
    "climate",
    "cover",
    "media_player",
    "fan",
    "humidifier",
    "lock",
    "water_heater",
    "scene",
    "script",
    "automation",
}

SENSOR_TYPES = {
    "temperature": "environmentSensor",
    "humidity": "environmentSensor",
    "illuminance": "environmentSensor",
    "co2": "environmentSensor",
    "pm25": "environmentSensor",
    "motion": "securitySensor",
    "occupancy": "securitySensor",
    "door": "securitySensor",
    "window": "securitySensor",
    "smoke": "fireSensor",
    "gas": "fireSensor",
    "moisture": "fireSensor",
}

OFF_SERVICES = {"turn_off", "close_cover", "lock"}
ON_SERVICES = {"turn_on", "open_cover", "unlock"}


@dataclass(frozen=True)
class FunctionSpec:
    name: str
    kind: str
    attribute: str = ""
    unit: str = ""
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    values: tuple[str, ...] = ()
    service: str = ""
    field: str = ""
    read_factor: float = 1.0
    write_factor: float = 1.0
    readonly: bool = False
    value_labels: dict[str, str] = dc_field(default_factory=dict)

    def read(self, state: dict[str, Any]) -> Any:
        attributes = (state or {}).get("attributes") or {}
        if self.attribute == "state" or not self.attribute:
            raw = (state or {}).get("state")
        else:
            raw = attributes.get(self.attribute)
            if raw is None and self.attribute == "color_temp":
                mired = attributes.get("color_temp")
                raw = 1_000_000 / float(mired) if mired else None
        if raw is None:
            return None
        if self.kind == "number":
            try:
                return round(float(raw) * self.read_factor, 2)
            except (TypeError, ValueError):
                return None
        return str(raw)

    def clamp(self, value: float) -> float:
        if self.minimum is not None:
            value = max(self.minimum, value)
        if self.maximum is not None:
            value = min(self.maximum, value)
        return value

    def in_range(self, value: float) -> bool:
        if self.minimum is not None and value < self.minimum:
            return False
        if self.maximum is not None and value > self.maximum:
            return False
        return True


@dataclass(frozen=True)
class DeviceCapability:
    entity_id: str
    domain: str
    device_type: str
    name: str
    area_id: str | None
    functions: dict[str, FunctionSpec]

    def spec(self, function: str) -> FunctionSpec | None:
        spec = self.functions.get(normalize_function(function, self.domain))
        if spec is not None:
            return spec
        # 旧名 speed/mode 拆分后的候选回退（如只有 presetMode 的风扇）；
        # 新名同族互通：词库「风速」→fanSpeed，空调能力是 fanMode，反之亦然
        legacy = {
            "speed": ("fanSpeed", "fanMode", "presetMode"),
            "fanSpeed": ("fanMode", "presetMode"),
            "fanMode": ("fanSpeed", "presetMode"),
            "mode": ("hvacMode", "fanMode", "presetMode"),
            "hvacMode": ("presetMode",),
            "presetMode": ("hvacMode", "fanMode"),
        }.get(function, ())
        for name in legacy:
            if name in self.functions:
                return self.functions[name]
        return None

    def supports(self, function: str) -> bool:
        return self.spec(function) is not None

    @property
    def controllable(self) -> bool:
        return self.domain in CONTROLLABLE_DOMAINS

    @property
    def function_names(self) -> list[str]:
        return [
            name for name, spec in self.functions.items() if not spec.readonly
        ]


def _attrs(state: dict[str, Any] | None) -> dict[str, Any]:
    return ((state or {}).get("attributes") or {})


def _number(
    name: str,
    attribute: str,
    *,
    unit: str = "",
    minimum: float | None = None,
    maximum: float | None = None,
    step: float | None = None,
    service: str = "",
    field_name: str = "",
    read_factor: float = 1.0,
    write_factor: float = 1.0,
) -> FunctionSpec | None:
    if minimum is None or maximum is None or minimum >= maximum:
        return None
    return FunctionSpec(
        name=name,
        kind="number",
        attribute=attribute,
        unit=unit,
        minimum=minimum,
        maximum=maximum,
        step=step if step and step > 0 else DEFAULT_STEPS.get(name),
        service=service,
        field=field_name or name,
        read_factor=read_factor,
        write_factor=write_factor,
    )


def _enum(
    name: str,
    attribute: str,
    values: list[str] | tuple[str, ...],
    *,
    service: str,
    field_name: str,
    unit: str = "",
) -> FunctionSpec | None:
    cleaned = tuple(str(value) for value in values if value)
    if not cleaned:
        return None
    return FunctionSpec(
        name=name,
        kind="enum",
        attribute=attribute,
        unit=unit,
        values=cleaned,
        service=service,
        field=field_name or name,
    )


def _status_spec(domain: str) -> FunctionSpec:
    if domain == "cover":
        values = ("open", "closed", "opening", "closing")
        labels = {"open": "打开", "closed": "关闭", "opening": "正在打开", "closing": "正在关闭"}
    elif domain == "lock":
        values = ("locked", "unlocked")
        labels = {"locked": "已上锁", "unlocked": "已解锁"}
    elif domain == "scene":
        values = ("on", "off")
        labels = {"on": "已执行", "off": "未执行"}
    else:
        values = ("on", "off")
        labels = {"on": "打开", "off": "关闭"}
    return FunctionSpec(
        name="status",
        kind="state",
        attribute="state",
        values=values,
        value_labels=labels,
    )


def _light_functions(state: dict[str, Any]) -> dict[str, FunctionSpec]:
    attributes = _attrs(state)
    functions: dict[str, FunctionSpec] = {"status": _status_spec("light")}
    brightness = _number(
        "brightness",
        "brightness",
        unit="%",
        minimum=1,
        maximum=100,
        service="turn_on",
        field_name="brightness_pct",
        read_factor=100 / 255,
    )
    if brightness is not None:
        functions["brightness"] = brightness

    modes = set(attributes.get("supported_color_modes") or ())
    if attributes.get("color_temp_kelvin") is not None or attributes.get("color_temp") is not None or "color_temp" in modes:
        minimum = float(attributes.get("min_color_temp_kelvin") or 2000)
        maximum = float(attributes.get("max_color_temp_kelvin") or 6500)
        spec = _number(
            "colorTempKelvin",
            "color_temp_kelvin",
            unit="K",
            minimum=minimum,
            maximum=maximum,
            service="turn_on",
            field_name="color_temp_kelvin",
        )
        if spec is not None:
            functions["colorTempKelvin"] = spec
    if modes & {"rgb", "rgbw", "rgbww", "hs", "xy"}:
        functions["color"] = FunctionSpec(
            name="color",
            kind="color",
            attribute="rgb_color",
            service="turn_on",
            field="rgb_color",
        )
    return functions


def _climate_functions(state: dict[str, Any]) -> dict[str, FunctionSpec]:
    attributes = _attrs(state)
    domain = "climate"
    functions: dict[str, FunctionSpec] = {"status": _status_spec(domain)}
    minimum = float(attributes.get("min_temp") or 16)
    maximum = float(attributes.get("max_temp") or 30)
    step = float(attributes.get("target_temp_step") or STATE_DEFAULT_TEMP_STEP)
    unit = str(attributes.get("temperature_unit") or "°C")
    spec = _number(
        "targetTemp",
        "temperature",
        unit=unit,
        minimum=minimum,
        maximum=maximum,
        step=step,
        service="set_temperature",
        field_name="temperature",
    )
    if spec is not None and (attributes.get("temperature") is not None or attributes.get("hvac_modes")):
        functions["targetTemp"] = spec
    mode = _enum(
        "hvacMode",
        "hvac_mode",
        attributes.get("hvac_modes") or (),
        service="set_hvac_mode",
        field_name="hvac_mode",
    )
    if mode is not None:
        functions["hvacMode"] = mode
    speed = _enum(
        "fanMode",
        "fan_mode",
        attributes.get("fan_modes") or (),
        service="set_fan_mode",
        field_name="fan_mode",
        unit="档",
    )
    if speed is not None:
        functions["fanMode"] = speed
    # 摆风：HA 标准只有 swing_mode 枚举（off/on/vertical/horizontal/both），
    # 无标准角度服务。厂商若把角度档位暴露为 swing_modes 数值字符串，
    # swingAngle 可经 set_swing_mode 写角度档；厂商角度属性（swing_angle 等）
    # 只读展示，数值控制无标准服务时由上层落慢路径，不编造服务。
    swing_modes = [str(v) for v in (attributes.get("swing_modes") or ()) if v]
    numeric_modes = []
    for value in swing_modes:
        try:
            numeric_modes.append(float(value))
        except ValueError:
            pass
    if swing_modes and len(numeric_modes) == len(swing_modes):
        spec = _number(
            "swingAngle",
            "swing_mode",
            unit="°",
            minimum=min(numeric_modes),
            maximum=max(numeric_modes),
            service="set_swing_mode",
            field_name="swing_mode",
        )
        if spec is not None:
            functions["swingAngle"] = spec
    elif swing_modes:
        swing = _enum(
            "swingMode",
            "swing_mode",
            swing_modes,
            service="set_swing_mode",
            field_name="swing_mode",
        )
        if swing is not None:
            functions["swingMode"] = swing
    for attr in ("swing_angle", "vertical_swing_angle", "horizontal_swing_angle"):
        if attributes.get(attr) is not None and "swingAngle" not in functions:
            try:
                minimum = float(attributes.get("min_swing_angle") or 0)
                maximum = float(attributes.get("max_swing_angle") or 180)
            except (TypeError, ValueError):
                minimum, maximum = 0.0, 180.0
            spec = _number(
                "swingAngle", attr, unit="°", minimum=minimum, maximum=maximum
            )
            if spec is not None:
                functions["swingAngle"] = replace(spec, readonly=True)
            break
    return functions


STATE_DEFAULT_TEMP_STEP = 1.0


def _cover_functions(state: dict[str, Any]) -> dict[str, FunctionSpec]:
    attributes = _attrs(state)
    functions: dict[str, FunctionSpec] = {"status": _status_spec("cover")}
    if attributes.get("current_position") is not None:
        position = _number(
            "position",
            "current_position",
            unit="%",
            minimum=0,
            maximum=100,
            service="set_cover_position",
            field_name="position",
        )
        if position is not None:
            functions["position"] = position
    if attributes.get("current_tilt_position") is not None:
        tilt = _number(
            "tilt",
            "current_tilt_position",
            unit="%",
            minimum=0,
            maximum=100,
            service="set_cover_tilt_position",
            field_name="tilt_position",
        )
        if tilt is not None:
            functions["tilt"] = tilt
    return functions


def _media_functions(state: dict[str, Any]) -> dict[str, FunctionSpec]:
    attributes = _attrs(state)
    functions: dict[str, FunctionSpec] = {"status": _status_spec("media_player")}
    if attributes.get("volume_level") is not None:
        volume = _number(
            "volumeLevel",
            "volume_level",
            unit="%",
            minimum=0,
            maximum=100,
            service="volume_set",
            field_name="volume_level",
            read_factor=100,
            write_factor=0.01,
        )
        if volume is not None:
            functions["volumeLevel"] = volume
    source = _enum(
        "source",
        "source",
        attributes.get("source_list") or (),
        service="select_source",
        field_name="source",
    )
    if source is not None:
        functions["source"] = source
    # 播放控制类动作没有状态字段可读，kind="action" 由语音层按枚举值映射服务
    functions["playback"] = FunctionSpec(
        name="playback", kind="action", values=("play", "pause", "stop")
    )
    functions["track"] = FunctionSpec(
        name="track", kind="action", values=("previous", "next")
    )
    functions["mute"] = FunctionSpec(
        name="mute", kind="action", values=("mute", "unmute")
    )
    return functions


def _fan_functions(state: dict[str, Any]) -> dict[str, FunctionSpec]:
    attributes = _attrs(state)
    functions: dict[str, FunctionSpec] = {"status": _status_spec("fan")}
    if attributes.get("percentage") is not None:
        speed = _number(
            "fanSpeed",
            "percentage",
            unit="%",
            minimum=0,
            maximum=100,
            step=float(attributes.get("percentage_step") or 10),
            service="set_percentage",
            field_name="percentage",
        )
        if speed is not None:
            functions["fanSpeed"] = speed
    else:
        preset = _enum(
            "presetMode",
            "preset_mode",
            attributes.get("preset_modes") or attributes.get("fan_modes") or (),
            service="set_preset_mode",
            field_name="preset_mode",
            unit="档",
        )
        if preset is not None:
            functions["presetMode"] = preset
    return functions


def _humidifier_functions(state: dict[str, Any]) -> dict[str, FunctionSpec]:
    attributes = _attrs(state)
    functions: dict[str, FunctionSpec] = {"status": _status_spec("humidifier")}
    if attributes.get("humidity") is not None:
        humidity = _number(
            "targetHumidity",
            "humidity",
            unit="%",
            minimum=float(attributes.get("min_humidity") or 0),
            maximum=float(attributes.get("max_humidity") or 100),
            step=DEFAULT_STEPS["targetHumidity"],
            service="set_humidity",
            field_name="humidity",
        )
        if humidity is not None:
            functions["targetHumidity"] = humidity
    mode = _enum(
        "presetMode",
        "mode",
        attributes.get("available_modes") or (),
        service="set_mode",
        field_name="mode",
    )
    if mode is not None:
        functions["presetMode"] = mode
    return functions


def _switch_functions(state: dict[str, Any]) -> dict[str, FunctionSpec]:
    return {"status": _status_spec("switch")}


def _sensor_functions(state: dict[str, Any], domain: str) -> dict[str, FunctionSpec]:
    attributes = _attrs(state)
    unit = str(attributes.get("unit_of_measurement") or "")
    functions: dict[str, FunctionSpec] = {
        "value": FunctionSpec(
            name="value",
            kind="number",
            attribute="state",
            unit=unit,
            readonly=True,
        )
    }
    if domain == "binary_sensor" or attributes.get("device_class") in (
        "problem",
        "smoke",
        "gas",
        "moisture",
        "door",
        "window",
    ):
        functions["faultCode"] = FunctionSpec(
            name="faultCode", kind="state", attribute="state", readonly=True
        )
    if attributes.get("device_class") == "temperature" and unit != "°C":
        functions["value"] = replace(functions["value"], unit=unit or "°C")
    return functions


def device_type_for(
    entity_id: str, state: dict[str, Any] | None, name: str = ""
) -> str:
    domain = entity_id.split(".", 1)[0]
    attributes = _attrs(state)
    device_class = str(attributes.get("device_class") or "")
    label = name or str(attributes.get("friendly_name") or "")

    if domain == "climate":
        if any(word in label for word in ("地暖", "暖气")):
            return "floorHeating"
        if any(word in label for word in ("新风", "换气")):
            return "freshAir"
        return "AC"
    if domain == "cover":
        if "帘" in label or "幕" in label or "百叶" in label:
            return "coverCurtain"
        return "coverWindow" if "窗" in label else "coverCurtain"
    if domain == "media_player":
        return "tv" if "电视" in label or device_class == "tv" else "speaker"
    if domain == "humidifier":
        return "dehumidifier" if "除湿" in label else "humidifier"
    if domain in ("sensor", "binary_sensor"):
        return SENSOR_TYPES.get(device_class, "environmentSensor")
    mapping = DEVICE_TYPE_BY_DOMAIN.get(domain)
    if mapping:
        return mapping
    return ""


def build_capability(
    entity_id: str,
    state: dict[str, Any] | None,
    *,
    name: str = "",
    area_id: str | None = None,
    profile: dict[str, Any] | None = None,
) -> DeviceCapability:
    domain = entity_id.split(".", 1)[0]
    attributes = _attrs(state)
    display_name = name or str(attributes.get("friendly_name") or entity_id)

    if domain == "light":
        functions = _light_functions(state or {})
    elif domain == "climate":
        functions = _climate_functions(state or {})
    elif domain == "cover":
        functions = _cover_functions(state or {})
    elif domain == "media_player":
        functions = _media_functions(state or {})
    elif domain == "fan":
        functions = _fan_functions(state or {})
    elif domain == "humidifier":
        functions = _humidifier_functions(state or {})
    elif domain == "switch":
        functions = _switch_functions(state or {})
    elif domain == "lock":
        functions = {"status": _status_spec("lock")}
    elif domain == "water_heater":
        functions = _climate_functions(state or {})
    elif domain == "vacuum":
        functions = {"status": _status_spec("vacuum")}
    elif domain in ("scene", "script", "automation"):
        functions = {"status": _status_spec(domain)}
    elif domain in ("sensor", "binary_sensor"):
        functions = _sensor_functions(state or {}, domain)
    else:
        functions = {}

    if profile:
        functions = _apply_profile(functions, profile, domain)

    return DeviceCapability(
        entity_id=entity_id,
        domain=domain,
        device_type=device_type_for(entity_id, state, display_name),
        name=display_name,
        area_id=area_id,
        functions=functions,
    )


def _apply_profile(
    functions: dict[str, FunctionSpec], profile: dict[str, Any], domain: str = ""
) -> dict[str, FunctionSpec]:
    result = dict(functions)
    for name in profile.get("disabled") or ():
        result.pop(normalize_function(str(name), domain), None)
    for name, step in (profile.get("steps") or {}).items():
        name = normalize_function(str(name), domain)
        if name in result:
            try:
                result[name] = replace(result[name], step=float(step))
            except (TypeError, ValueError):
                continue
    for name, bounds in (profile.get("ranges") or {}).items():
        name = normalize_function(str(name), domain)
        if name not in result or not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
            continue
        try:
            minimum, maximum = float(bounds[0]), float(bounds[1])
        except (TypeError, ValueError):
            continue
        if minimum < maximum:
            result[name] = replace(
                result[name], minimum=minimum, maximum=maximum
            )
    return result


def device_type_override(profile_type: str | None) -> str | None:
    return normalize_device_type(profile_type) if profile_type else None
