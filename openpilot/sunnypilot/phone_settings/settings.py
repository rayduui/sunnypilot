"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import math
import threading
from typing import Any

from openpilot.common.params import Params, ParamKeyType, UnknownKeyName
from openpilot.common.swaglog import cloudlog
from openpilot.sunnypilot.sunnylink.capabilities import generate_capabilities
from openpilot.sunnypilot.sunnylink.tools.generate_settings_schema import generate_schema

WIDGETS = ("toggle", "option", "multiple_button")
# changes other settings too when it's set on the device, which only the device's own page does
EXCLUDED_KEYS = {"ToyotaEnforceStockLongitudinal"}
# the device also asks before it turns these on
CONFIRM_KEYS = {"AlphaLongitudinalEnabled", "ToyotaStopAndGoHack", "ToyotaTSS2Smooth"}

UNSET = ""  # the option of a number that means it isn't stored, like the default torque tune
ZERO_VALUES = {ParamKeyType.STRING: "", ParamKeyType.BOOL: False, ParamKeyType.INT: 0, ParamKeyType.FLOAT: 0.0}


class SettingsError(Exception):
  """The message is shown on the phone."""


class PhoneSettings:
  """
  The settings a phone can change, from the same definition that sunnylink uses.
  Everything is checked here and not only on the page, since requests come from the network.
  """
  def __init__(self, params: Params | None = None):
    self._params = params or Params()
    self._schema = generate_schema()
    self._lock = threading.Lock()

  def state(self) -> dict:
    """What the page shows. Hidden settings are left out."""
    capabilities = generate_capabilities(self._params)
    panels = []
    for panel in self._schema["panels"]:
      # panels like the models have their own page in sunnylink, their settings alone aren't enough
      if panel.get("remote_configurable"):
        panels.append((panel, panel["order"], panel.get("sections", [])))
    brand = self._schema["vehicle_settings"].get(capabilities["brand"])
    if brand:
      vehicle = {"id": "vehicle", "label": brand["title"], "description": "Only for this make of car"}
      panels.append((vehicle, math.inf, [{"title": "", "items": brand["items"]}]))

    result = []
    for panel, _, sections in sorted(panels, key=lambda p: p[1]):
      groups = [group for section in sections for group in self._groups(section, capabilities)]
      if groups:
        result.append({"id": panel["id"], "label": panel["label"], "description": panel.get("description") or "", "groups": groups})
    return {"offroad": self._offroad, "panels": result}

  def change(self, key: Any, value: Any) -> None:
    with self._lock:
      if not self._offroad:
        raise SettingsError("Settings can't be changed while driving")
      item = next((i for p in self.state()["panels"] for g in p["groups"] for i in g["items"] if i["key"] == key), None)
      if item is None:
        raise SettingsError("This setting isn't available")
      if not item["enabled"]:
        raise SettingsError("This setting is locked right now")
      parsed = self._parse(item, value)
      if parsed == UNSET and self._has_unset(item):
        self._params.remove(item["key"])
      else:
        self._params.put(item["key"], parsed, block=True)
      cloudlog.event("phone settings: changed", key=item["key"], value=value)
      self._bump_version()

  @property
  def _offroad(self) -> bool:
    return self._params.get_bool("IsOffroad")

  def _bump_version(self) -> None:
    # lets sunnylink know that something changed
    try:
      self._params.put("ParamsVersion", self._convert("ParamsVersion", int(self._params.get("ParamsVersion") or 0) + 1), block=True)
    except Exception:
      cloudlog.exception("phone settings: failed to update the version")

  def _convert(self, key: str, value: Any) -> Any:
    return {ParamKeyType.BOOL: bool, ParamKeyType.INT: int, ParamKeyType.FLOAT: float, ParamKeyType.STRING: str}[self._params.get_type(key)](value)

  def _value(self, key: str) -> Any:
    value = self._params.get(key, return_default=True)
    return ZERO_VALUES.get(self._params.get_type(key)) if value is None else value

  def _has_unset(self, item: dict) -> bool:
    return self._params.get_type(item["key"]) != ParamKeyType.STRING and any(o["value"] == UNSET for o in item.get("options", []))

  # *** definition ***

  def _groups(self, section: dict, capabilities: dict) -> list[dict]:
    # these need an attestation, which stays on the device
    if section.get("attestation_required") or not self._all(section.get("visibility"), capabilities):
      return []
    enabled = self._all(section.get("enablement"), capabilities)
    groups = [{"title": section["title"], "items": self._items(section.get("items", []), enabled, capabilities)}]
    for sub in section.get("sub_panels", []):
      condition = sub.get("trigger_condition")
      if condition is None or self._check(condition, capabilities):
        groups.append({"title": sub["label"], "items": self._items(sub["items"], enabled, capabilities)})
    return [g for g in groups if g["items"]]

  def _items(self, items: list[dict], parent_enabled: bool, capabilities: dict) -> list[dict]:
    result = []
    for item in items:
      if not self._all(item.get("visibility"), capabilities):
        continue
      enabled = parent_enabled and self._all(item.get("enablement"), capabilities)
      try:
        if item["widget"] in WIDGETS and not item.get("blocked") and item["key"] not in EXCLUDED_KEYS:
          result.append(self._item(item, enabled))
      except (UnknownKeyName, KeyError, ValueError):
        cloudlog.exception(f"phone settings: can't show {item['key']}")  # the others still work
      result += self._items(item.get("sub_items", []), enabled, capabilities)
    return result

  def _item(self, item: dict, enabled: bool) -> dict:
    result = {k: item[k] for k in ("key", "widget", "min", "max", "step") if k in item}
    title = item.get("title", item["key"])
    if suffix := item.get("title_param_suffix"):
      title = f"{title} {suffix['values'].get(str(self._value(suffix['param'])).lower(), '')}".strip()
    unit = item.get("unit", "")
    if isinstance(unit, dict):
      unit = unit["metric" if self._params.get_bool("IsMetric") else "imperial"]
    result |= {"title": title, "description": "\n".join(filter(None, (item.get("description"), item.get("details")))), "unit": unit,
               "enabled": enabled and self._offroad, "value": self._value(item["key"]), "confirm": item["key"] in CONFIRM_KEYS}
    if "options" in item:
      has_unset = self._has_unset(item)
      if has_unset and self._params.get(item["key"]) is None:
        result["value"] = UNSET
      result["options"] = [{"value": UNSET if has_unset and o["value"] == UNSET else self._convert(item["key"], o["value"]), "label": o["label"]}
                           for o in item["options"]]
    return result

  def _parse(self, item: dict, value: Any) -> Any:
    """The value to store. Only what the page can send is valid."""
    if item["widget"] == "toggle":
      if type(value) is bool:
        return self._convert(item["key"], value)
    elif "options" in item:
      for option in item["options"]:
        if type(option["value"]) is type(value) and option["value"] == value:
          return value
        if isinstance(option["value"], float) and type(value) is int and option["value"] == value:
          return option["value"]  # JavaScript has no 1.0
    elif type(value) in (int, float) and math.isfinite(value) and item["min"] <= value <= item["max"]:
      steps = round((value - item["min"]) / item["step"])
      stepped = min(item["max"], round(item["min"] + steps * item["step"], 6))
      if math.isclose(stepped, value, abs_tol=item["step"] / 100):
        return self._convert(item["key"], stepped)
    raise SettingsError("Invalid value")

  # *** rules ***

  def _all(self, rules: list[dict] | None, capabilities: dict) -> bool:
    return all(self._check(rule, capabilities) for rule in rules or [])

  def _check(self, rule: dict, capabilities: dict) -> bool:
    kind = rule["type"]
    if kind in ("offroad_only", "not_engaged"):
      return self._offroad
    if kind == "capability":
      return capabilities.get(rule["field"]) == rule["equals"]
    if kind == "not":
      return not self._check(rule["condition"], capabilities)
    if kind == "any":
      return any(self._check(r, capabilities) for r in rule["conditions"])
    if kind == "all":
      return self._all(rule["conditions"], capabilities)
    if kind in ("param", "param_compare"):
      try:
        value = self._value(rule["key"])
      except UnknownKeyName:
        return False
      if kind == "param":
        return value == rule["equals"]
      try:
        return {">": value > rule["value"], "<": value < rule["value"], ">=": value >= rule["value"], "<=": value <= rule["value"]}[rule["op"]]
      except (KeyError, TypeError):
        return False
    return False  # unknown rules lock the setting
