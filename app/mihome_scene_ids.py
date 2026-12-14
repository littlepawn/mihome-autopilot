"""米家场景的 sc_id / sa_id 解析（来自云端 TCA 接口）。

## 这两个 id 是什么

米家场景里每个触发条件带 `sc_id`，每个动作带 `sa_id`：

- **它们不是设备 id，也不是 siid/piid**
- 是云端为「这个型号的这个具体条件」分配的编号
- 同一个 `prop.2.1`，「开」和「关」是两个不同的 id

```
xiaomi.switch.2wpro1  prop.2.1 = true  → sc_id 53681「开」
xiaomi.switch.2wpro1  prop.2.1 = false → sc_id 53682「关」
```

## 为什么必须给对

云端**完全不校验**这两个 id 的真实性 —— 给 `1` 也能建成功，回读还是 `1`。
但米家 App 拿它们去匹配自己认识的条件，匹配不上 → 打开「编辑自动化」，
触发条件和动作里的**单选框全是空的**。名字显示正常（那是 `name` 字段），
但场景实际是个解析不出来的坏场景。

## 数据从哪来（关键：不要预置任何表）

**接口**：`POST /appgateway/miot/appsceneservice/AppSceneService/GetSceneTCAConfigV3`

```json
{"app_version": 13, "query_type": 0, "with_spec": 1,
 "limit": 500, "status_filter": 1}
```

返回 `result.TCA_list.model_TCA_list[]`，每项：

```jsonc
{
  "model": "xiaomi.switch.2wpro1",
  "ptName": "开关",
  "dids": ["1234567890"],
  "value": {
    "launch": [                       // 触发条件
      {"sc_id": "53681", "src": "device",
       "key": "prop.xiaomi.switch.2wpro1.2.1",   // ⚠️ 带 model
       "value": true, "value_type": 4, "name": "开",
       "protocol_type": 2, ...}
    ],
    "action_list": [                  // 动作
      {"sa_id": "66008", "name": "打开",
       "payload": {"command": "...", "value": [...], "did": "...", ...}}
    ]
  }
}
```

### 这个接口是怎么找到的（2026-11-29）

它**不在**任何公开文档里，是反编译米家安卓包（230MB，12 个 dex）挖出来的：

1. `strings classes*.dex | grep "AppSceneService/"` → 列出 50 多个方法名
2. 其中 `GetSceneTCAConfigV` / `GetStdSceneTCAConfig` 看着像 TCA（Trigger/Condition/Action）
3. `jadx` 反编译调用点，读到参数构造：
   `app_version=13, query_type, with_spec, limit, home_data_list, status_filter`
4. 实测 `query_type=0` 不需要 `home_data_list`，直接返回全量型号

踩过的弯路（别再走）：
- 试了 40 多个猜的路径全 404
- `GetSceneTCAConfigV`（不带 3）会报 `param is invalid`
- `limit=100` 只返回 50 个型号，**必须 ≥500** 才拿全（99 个）
- `query_type=1/2` 需要 `home_data_list` 且会做归属校验，别用

### 为什么不在仓库里预置 id 表

那些 id 是**每个账号各自注册**的，换个账号就变。预置一张表既对别人无用，
也把作者家里的设备结构泄露到公开仓库。所以：运行时查、按 `home_id` 缓存。
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

_CACHE_KIND = "mihome_tca"
# 缓存多久算新鲜。TCA 是设备能力，不会天天变；但新加设备后要能刷新到。
_CACHE_TTL_SEC = 6 * 3600

_TCA_PATH = "/app/appgateway/miot/appsceneservice/AppSceneService/GetSceneTCAConfigV3"


class SceneIdUnknown(LookupError):
    """查不到某个条件/动作在米家云端的 id。"""


# ---------------------------------------------------------------- 拉取
# ---------------------------------------------------------------- 进程内缓存
#
# ⚠️ 为什么必须有：`_models()` 每次都要开一次 SQLite（kv_get）再反序列化
# 99 个型号的全量 TCA 大 JSON。实测单次 **10.4ms**。
# 而一次编译会查几十上百次（每个触发/动作都要 find_launch / find_action），
# 累计就是秒级开销，全压在用户点「生成方案」的那一下。
#
# TCA 是低频变化数据（型号能力不会分钟级变），完全可以放进程内存。
_MEM: dict[str, Any] = {}          # {home_id: models}
_MEM_AT: dict[str, float] = {}     # {home_id: 拉取时间}
_MEM_LOCK = threading.Lock()
# 当前家庭的 id。缓存它是为了省掉热路径上「为了一个字符串开一次 SQLite」。
# _NO_HOME 是哨兵：表示「查过了，确实没有画像」，与「还没查过」("") 区分开。
_NO_HOME = "\x00none"
_KNOWN_HOME_ID: str = ""


def _mem_get(home_id: str) -> dict[str, Any] | None:
    with _MEM_LOCK:
        models = _MEM.get(home_id)
        at = _MEM_AT.get(home_id, 0.0)
    if models is not None and time.time() - at < _CACHE_TTL_SEC:
        return models
    return None


def _mem_put(home_id: str, models: dict[str, Any]) -> None:
    with _MEM_LOCK:
        _MEM[home_id] = models
        _MEM_AT[home_id] = time.time()


def fetch_tca(*, force: bool = False) -> dict[str, Any]:
    """拉全量 TCA 表并缓存。返回 {model: {"launch": [...], "action_list": [...]}}。

    两级缓存：进程内存（快，命中 0.001ms 级）→ SQLite kv（跨进程/重启后仍有效）。
    """
    from . import store, xiaomi_cloud

    # ⚠️ 用轻量函数拿 home_id。别用 get_home_profile()：那份 JSON 有 185 台设备，
    # 而这里只需要一个 id，却在热路径上被调上百次。
    #
    # 更进一步：连 get_current_home_id() 也不每次都调 —— 它要开一次 SQLite（~0.2ms）。
    # 只有「内存缓存里已经有东西」时才能确定 home_id，所以先试全局已知值。
    global _KNOWN_HOME_ID
    # 已经知道 home_id（且不是「确实没有」的哨兵）就直接用内存缓存
    if _KNOWN_HOME_ID and _KNOWN_HOME_ID != _NO_HOME:
        if not force:
            hit = _mem_get(_KNOWN_HOME_ID)
            if hit is not None:
                return hit
        home_id = _KNOWN_HOME_ID
    elif _KNOWN_HOME_ID == _NO_HOME and not force:
        # 上次查过确实没有画像。别每次都再开一次库（force=True 时允许重查）。
        return {}
    else:
        home_id = store.get_current_home_id()
        if not home_id:
            # ⚠️ 「没有画像」也要记住，否则热路径每次都开一次 SQLite 查个空。
            _KNOWN_HOME_ID = _NO_HOME
            return {}
        _KNOWN_HOME_ID = home_id

    if not force:
        hit = _mem_get(home_id)
        if hit is not None:
            return hit

    key = f"{_CACHE_KIND}:{home_id}"
    if not force:
        raw = store.kv_get(key)
        if raw:
            try:
                cached = json.loads(raw)
                if time.time() - float(cached.get("_at") or 0) < _CACHE_TTL_SEC:
                    models = cached.get("models") or {}
                    _mem_put(home_id, models)   # 回填内存，下次不用再解 JSON
                    return models
            except (json.JSONDecodeError, ValueError, TypeError):
                pass

    res = xiaomi_cloud._api(
        _TCA_PATH,
        {
            "app_version": 13,
            "query_type": 0,   # 0 = 按用户，不需要 home_data_list
            "with_spec": 1,
            "limit": 500,      # ⚠️ 100 只返回 50 个型号，必须 ≥500
            "status_filter": 1,
        },
    )

    models: dict[str, Any] = {}
    for item in (res.get("result") or {}).get("TCA_list", {}).get("model_TCA_list") or []:
        model = str(item.get("model") or "")
        if not model:
            continue
        value = item.get("value") or {}
        models[model] = {
            "launch": value.get("launch") or [],
            "action_list": value.get("action_list") or [],
        }

    store.kv_set(key, json.dumps({"_at": time.time(), "models": models}, ensure_ascii=False))
    _mem_put(home_id, models)
    return models


def _models() -> dict[str, Any]:
    return fetch_tca()


def invalidate_cache() -> None:
    """清掉进程内缓存（force 拉取前 / 家庭切换时）。"""
    global _KNOWN_HOME_ID
    with _MEM_LOCK:
        _MEM.clear()
        _MEM_AT.clear()
    _KNOWN_HOME_ID = ""


def refresh() -> dict[str, Any]:
    """强制重拉（用户在页面上点「刷新设备能力」时调）。"""
    invalidate_cache()
    return fetch_tca(force=True)


# ---------------------------------------------------------------- 触发条件
def _norm_key(key: str, model: str) -> str:
    """把带 model 的 key 归一成 `prop.<siid>.<piid>` / `event.<siid>.<eiid>`。

    TCA 接口返回的 key 是 `prop.xiaomi.switch.2wpro1.2.1`（带 model），
    但**写场景时**要用不带 model 的 `prop.2.1`（实测云端这样才对）。
    """
    if not key:
        return ""
    if model and f".{model}." in key:
        return key.replace(f".{model}.", ".", 1)
    return key


def _same_value(a: Any, b: Any) -> bool:
    """比较两个触发值是否等价（注意 bool 和 int 不能混）。

    支持 `sub_props` 型（遥控器按键）：
    ```jsonc
    {"sub_props": {"attr": [{"key": "prop.xiaomi.remote.mcn002.2.2",
                             "value": 0, "value_type": 1}], "express": 0}}
    ```
    同一个 `2.1012` 靠 `attr[].value` 区分左右键，所以必须比到 attr 层。
    """
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)

    # sub_props 型：只比 attr 里的 key/value，不比 express（0/1 都可能等价）
    if isinstance(a, dict) and isinstance(b, dict):
        sa = (a.get("sub_props") or {}).get("attr")
        sb = (b.get("sub_props") or {}).get("attr")
        if sa is not None or sb is not None:
            if not (isinstance(sa, list) and isinstance(sb, list)):
                return False
            if len(sa) != len(sb):
                return False
            for x, y in zip(sa, sb):
                if str(x.get("key") or "") != str(y.get("key") or ""):
                    return False
                if not _same_value(x.get("value"), y.get("value")):
                    return False
            return True
        return a == b

    return a == b


def _match_range_launch(it: dict[str, Any], value: Any, operator: str) -> bool:
    """匹配米家 TCA 数值范围型触发（value_type == 99，如温度高于/低于、光照高于/低于）。"""
    if int(it.get("value_type") or 0) != 99:
        return False
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    tca_val = it.get("value")
    if not isinstance(tca_val, dict):
        return False
    lo = tca_val.get("min")
    hi = tca_val.get("max")
    if lo is not None and float(value) < float(lo):
        return False
    if hi is not None and float(value) > float(hi):
        return False
    op = (operator or "").strip()
    tag = str((((it.get("attr_new") or {}).get("params") or {}).get("json_val_tag")) or "").lower()
    name = str(it.get("name") or "")
    if op in (">", ">="):
        return tag == "max" or any(w in name for w in ("高于", "大于", "超过"))
    if op in ("<", "<="):
        return tag == "min" or any(w in name for w in ("低于", "小于", "不足"))
    return True


def build_range_value(it: dict[str, Any], value: Any, operator: str) -> dict[str, Any]:
    """为 value_type == 99 的范围触发构造米家云端 value_json。"""
    tca_val = it.get("value") if isinstance(it.get("value"), dict) else {}
    params = ((it.get("attr_new") or {}).get("params")) or {}
    lo = tca_val.get("min", params.get("min_val", 0))
    hi = tca_val.get("max", params.get("max_val", 100))
    op = (operator or "").strip()
    tag = str(params.get("json_val_tag") or "").lower()
    if op in (">", ">=") or (not op and tag == "max"):
        return {"min": value, "max": hi}
    if op in ("<", "<=") or (not op and tag == "min"):
        return {"min": lo, "max": value}
    return {"min": value, "max": value}


def find_launch(model: str, key: str, value: Any, operator: str = "") -> dict[str, Any] | None:
    """在 TCA 表里找匹配的触发条件。

    Args:
        model: 设备型号
        key: `prop.<siid>.<piid>` 或 `event.<siid>.<eiid>`（不带 model）
        value: 触发值
        operator: 比较运算符（用于匹配 value_type==99 的范围触发，如 > / <）
    """
    entry = _models().get(str(model)) or {}
    want = _norm_key(key, str(model))
    range_candidates: list[dict[str, Any]] = []
    for it in entry.get("launch") or []:
        if _norm_key(str(it.get("key") or ""), str(model)) != want:
            continue
        if _same_value(it.get("value"), value):
            return it
        if _match_range_launch(it, value, operator):
            range_candidates.append(it)
    return range_candidates[0] if range_candidates else None


def describe_model_tca(model: str) -> dict[str, Any]:
    """返回某型号在米家云端 TCA 里支持的触发条件与动作摘要（给 AI 工具用）。"""
    entry = _models().get(str(model)) or {}
    launches = []
    for it in (entry.get("launch") or [])[:25]:
        launches.append({
            "name": it.get("name") or "",
            "key": it.get("key") or "",
            "sc_id": it.get("sc_id") or "",
            "value_type": it.get("value_type"),
            "value": it.get("value"),
            "json_val_tag": (((it.get("attr_new") or {}).get("params")) or {}).get("json_val_tag"),
        })
    actions = []
    for it in (entry.get("action_list") or [])[:25]:
        pl = it.get("payload") or {}
        actions.append({
            "name": it.get("name") or "",
            "sa_id": it.get("sa_id") or "",
            "command": pl.get("command") or it.get("command") or "",
            "value": pl.get("value") if "value" in pl else it.get("value"),
            "protocol_type": pl.get("protocol_type") if "protocol_type" in pl else it.get("protocol_type"),
        })
    return {"model": model, "triggers": launches, "actions": actions}


def trigger_id(model: str, key: str, value: Any) -> int:
    """查触发的 sc_id。

    Raises:
        SceneIdUnknown: 这个型号的这个条件云端没提供。
    """
    hit = find_launch(model, key, value)
    if hit and hit.get("sc_id"):
        return int(hit["sc_id"])
    raise SceneIdUnknown(
        f"米家云端没有「{model}」的 {key}={json.dumps(value, ensure_ascii=False)} 这个触发条件。\n"
        f"这台设备可能不支持作为自动化触发源（比如纯传感器只上报不触发，"
        f"或该型号的场景能力还没开放）。"
    )


def trigger_name(model: str, key: str, value: Any) -> str:
    hit = find_launch(model, key, value)
    return str(hit.get("name") or "") if hit else ""


# ---------------------------------------------------------------- 动作
def _norm_command(command: str, model: str) -> str:
    """TCA 里 command 带 model 前缀（`xiaomi.switch.2wpro1.set_properties`），
    写场景时用不带前缀的 `set_properties`。这里统一去掉前缀比较。"""
    cmd = str(command or "")
    if model and cmd.startswith(f"{model}."):
        return cmd[len(model) + 1:]
    return cmd


def norm_command(command: str, model: str) -> str:
    """公开版：去掉 command 的 model 前缀。"""
    return _norm_command(command, model)


def find_action_by_prop(
    model: str, siid: int, piid: int, value: Any
) -> dict[str, Any] | None:
    """按「属性坐标 + 值」找米家定义的动作。

    这是编译器该用的入口 —— 用户说的是「把 2.1 设成 true」，
    米家那边可能叫 `set_power` 也可能叫 `set_properties`，由它自己决定。
    """
    entry = _models().get(str(model)) or {}
    acts = entry.get("action_list") or []

    # 形态一：[{siid,piid,value}] —— set_properties 系，直接按坐标匹配
    for it in acts:
        pl = it.get("payload") or {}
        cand = pl.get("value")
        if not (isinstance(cand, list) and cand and isinstance(cand[0], dict)):
            continue
        first = cand[0]
        if first.get("siid") is None or first.get("piid") is None:
            continue
        if int(first["siid"]) != int(siid) or int(first["piid"]) != int(piid):
            continue
        if "value" in first and _same_value(first.get("value"), value):
            return it

    # 形态二：set_power 系。这种 action 的 value 里**没有** siid/piid，
    # 坐标只能靠约定：米家所有「开关」语义都在 2.1。只有 (2,1)+布尔值走这条路。
    #
    # set_power 的 value 有三种形态（都在真实数据里见过）：
    #   ["on", "smooth", 500]   ← ceiling12 这种
    #   "on"                    ← lamp2 这种裸字符串
    #   true / false            ← 少数型号
    if (int(siid), int(piid)) == (2, 1) and isinstance(value, bool):
        want = "on" if value else "off"
        for it in acts:
            pl = it.get("payload") or {}
            cmd = _norm_command(pl.get("command"), str(model))
            if cmd != "set_power":
                continue
            cand = pl.get("value")
            if isinstance(cand, list) and cand and isinstance(cand[0], str):
                if cand[0] == want:
                    return it
            elif isinstance(cand, str) and cand == want:
                return it
            elif isinstance(cand, bool) and cand == value:
                return it
    return None


def find_action(model: str, command: str, value: Any) -> dict[str, Any] | None:
    """在 TCA 表里找匹配的动作。"""
    entry = _models().get(str(model)) or {}
    acts = entry.get("action_list") or []
    want_cmd = _norm_command(command, str(model))

    # 先按 command + 值精确匹配
    for it in acts:
        pl = it.get("payload") or {}
        if _norm_command(pl.get("command"), str(model)) != want_cmd:
            continue
        if _payload_value_matches(pl.get("value"), value):
            return it
    # 退一步：同 command 唯一一条时直接用
    same = [
        it for it in acts
        if _norm_command((it.get("payload") or {}).get("command"), str(model)) == want_cmd
    ]
    if len(same) == 1:
        return same[0]
    return None


def _payload_value_matches(cand: Any, want: Any) -> bool:
    """比较动作的 payload.value 和我们要设的值。

    TCA 里 `set_properties` 的值是 `[{siid,piid,value,value_type}]`，
    `set_power` 是 `["on","smooth",500]`，`action` 是 `{siid,aiid,in}`。
    """
    if cand is None:
        return True
    # 形态一：[{siid, piid, value}]  —— set_properties 系
    if isinstance(cand, list) and cand and isinstance(cand[0], dict):
        if isinstance(want, list) and want and isinstance(want[0], dict):
            for c, w in zip(cand, want):
                if c.get("siid") is not None and w.get("siid") is not None:
                    if int(c["siid"]) != int(w["siid"]):
                        return False
                if c.get("piid") is not None and w.get("piid") is not None:
                    if int(c["piid"]) != int(w["piid"]):
                        return False
                if "value" in w and not _same_value(c.get("value"), w.get("value")):
                    return False
            return True
        return False
    # 形态二：["on","smooth",500] —— set_power 系
    if isinstance(cand, list) and cand and isinstance(cand[0], str):
        if isinstance(want, list) and want and isinstance(want[0], str):
            return cand[0] == want[0]
        return False
    # 形态三：{siid, aiid, in} —— action 系
    if isinstance(cand, dict):
        if isinstance(want, dict):
            if cand.get("siid") is not None and want.get("siid") is not None:
                if int(cand["siid"]) != int(want["siid"]):
                    return False
            if cand.get("aiid") is not None and want.get("aiid") is not None:
                if int(cand["aiid"]) != int(want["aiid"]):
                    return False
            return True
        return False
    return _same_value(cand, want)


def action_id(model: str, command: str, value: Any) -> int:
    """查动作的 sa_id。

    Raises:
        SceneIdUnknown: 这个型号的这个动作云端没提供。
    """
    hit = find_action(model, command, value)
    if hit and hit.get("sa_id"):
        return int(hit["sa_id"])
    raise SceneIdUnknown(
        f"米家云端没有「{model}」的 {command} 这个动作。\n"
        f"这台设备可能不支持被自动化控制（只读设备），或该型号的场景能力还没开放。"
    )


def action_name(model: str, command: str, value: Any) -> str:
    hit = find_action(model, command, value)
    return str(hit.get("name") or "") if hit else ""


# ---------------------------------------------------------------- 供界面用
def supports(model: str) -> dict[str, bool]:
    """这个型号能不能作为触发源 / 被控制。"""
    entry = _models().get(str(model)) or {}
    return {
        "trigger": bool(entry.get("launch")),
        "action": bool(entry.get("action_list")),
    }


def stats() -> dict[str, int]:
    models = _models()
    return {
        "models": len(models),
        "trigger_models": sum(1 for m in models.values() if m.get("launch")),
        "action_models": sum(1 for m in models.values() if m.get("action_list")),
        "triggers": sum(len(m.get("launch") or []) for m in models.values()),
        "actions": sum(len(m.get("action_list") or []) for m in models.values()),
    }
