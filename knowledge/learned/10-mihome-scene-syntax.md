# 米家云端自动化语法（从 126 条真实场景逆向总结）

> **这份文档是实测结论，不是文档抄来的。**
> 2026-11-29 从本机米家账号里导出全部 **126 条**真实自动化，
> 逐字段统计触发（134 个）、动作（143 个）得出。
>
> 适用场景：`app/compiler.py` 里所有 `mihome_scene` 的生成逻辑。
> **中枢极客版（gateway）是完全不同的一套，别混用。**

---

## 0. 一句话总结

> 米家自动化 = **触发(key+value_json) → 条件 → 动作(command+value)**，
> 每一层都有自己固定的字段集和枚举值。少一个字段被拒，值类型对不上也被拒，
> **而且 `name` 字段直接就是 App 里显示给用户看的那行字**。

---

## 0.5 `sc_id` / `sa_id` 从哪来（最容易踩的坑）

每个触发条件带 `sc_id`，每个动作带 `sa_id`。**它们不是设备 id，也不是 siid/piid**，
而是云端为「这个型号的这个具体条件」分配的编号：

```
同一台人体传感器，同一个 prop.2.1：
  value_json=1  → sc_id 19093 「感应有人」
  value_json=0  → sc_id 19094 「感应无人」
```

### 云端不校验，App 才校验

实测：给 `sc_id=1` 也能建成功，回读还是 `1`。**但米家 App 拿这个 id 去匹配
它自己认识的条件，匹配不上 → 打开「编辑自动化」，单选框全是空的。**

用户看到的现象就是：名字显示对了（那是 `name` 字段），但点进去
「灯开 / 灯关」两个选项**一个都没选中**。这个场景看着正常，实际是个坏场景。

### 有查询接口（2026-11-29 从米家安卓包里挖出来的）

**结论先说：有。** 之前写「没有」是我只试了猜的路径名。

```
POST /appgateway/miot/appsceneservice/AppSceneService/GetSceneTCAConfigV3

{"app_version": 13, "query_type": 0, "with_spec": 1,
 "limit": 500, "status_filter": 1}
```

返回 `result.TCA_list.model_TCA_list[]`，一次给出**全账号所有型号**的可用条件和动作：

```jsonc
{
  "model": "xiaomi.switch.2wpro1",
  "ptName": "开关",
  "dids": ["..."],
  "value": {
    "launch": [                       // 触发条件
      {"sc_id": "53681", "key": "prop.xiaomi.switch.2wpro1.2.1",
       "value": true, "value_type": 4, "name": "开", "protocol_type": 2},
      {"sc_id": "53682", "key": "prop.xiaomi.switch.2wpro1.2.1",
       "value": false, "value_type": 4, "name": "关", "protocol_type": 2}
    ],
    "action_list": [                  // 动作
      {"sa_id": "66008", "name": "打开",
       "payload": {"command": "xiaomi.switch.2wpro1.set_properties",
                   "value": [{"siid": 2, "piid": 1, "value": true, "value_type": 4}]}}
    ]
  }
}
```

#### 怎么挖到的（方法可复用）

1. `unzip mihome.apk "*.dex"` → 12 个 dex
2. `strings -a classes*.dex | grep -oE "AppSceneService/[A-Za-z]+" | sort -u`
   → 一次列出 50 多个真实方法名（比猜路径靠谱一万倍）
3. 看到 `GetSceneTCAConfigV` / `GetStdSceneTCAConfig`，TCA = Trigger/Condition/Action
4. `jadx -d out classes10.dex`，读调用点的参数构造：
   `app_version=13, query_type, with_spec, limit, home_data_list, status_filter`
5. 实测 `query_type=0` 不需要 `home_data_list`，直接返回全量

#### 参数坑

| 参数 | 坑 |
|---|---|
| `query_type` | **只用 0**。1/2 需要 `home_data_list` 且会做归属校验（`user X is not permit the home`） |
| `limit` | **必须 ≥500**。给 100 只返回 50 个型号，看着像「只有这么多设备」 |
| `with_spec` | 给 1，返回值里带 `spec_info`（urn / pea_name 等） |

#### 覆盖情况（本机实测）

- 家里 111 个型号 → TCA 覆盖 **99 个**（`has_more=false`，已取全）
- 剩下 12 个是不支持场景的设备（手环、鱼缸灯这类）
- **交叉验证 0 不一致**：真实场景里当过触发源的 29 个型号，TCA 全都有 `launch`

#### 两条关键规律（都能从 TCA 直接读出来）

**一、开/关 id 永远相邻差 1**

```
yeelink.light.ceiling12  开 2416 / 关 2417
yeelink.light.panel1     开 2613 / 关 2614
qdhkl.aircondition.ac    开 21017 / 关 21018
xiaomi.switch.2wpro1     开 53681 / 关 53682
```

编号按「型号 → 属性」由云端全局分配，**起始号推不出来**，只能查。

**二、command 由型号决定，不是由语义决定**

同一句「开灯」，不同型号完全不同：

```
yeelink.light.ceiling12 → set_power       value=["on","smooth",500]
yeelink.light.lamp2     → set_power       value="on"            ← 裸字符串
xiaomi.switch.2wpro1    → set_properties  value=[{siid:2,piid:1,value:true}]
yeelink.light.ceil40    → set_properties  value=[{siid:2,piid:1,value:true}]
```

**所以绝对不能按语义硬编码 command** —— 照抄 TCA 里那条动作就对了。

#### 还有个大坑：界面别照 spec 列属性

`xiaomi.switch.2wpro1` 的 spec 里，service 2 和 service 5 各有一个叫「开关」的
`property:on`（主开关 vs 指示灯），**按 spec 猜会挑错**：

```
spec 猜 → 5.1  ← 指示灯，米家场景不认，部署报 `scene trigger extra invalid`
TCA 说 → 2.1  ← 主开关，正确
```

所以界面上「能选哪些属性」也应该由 TCA 决定，不是由 spec 决定。
实现见 `app/capabilities.py` 的 `_tca_props()`。

#### 兜底：从已有场景学（现在只作为 TCA 不可用时的备用）

拉账号里所有场景，从它们的 `sc_id`/`sa_id` 反查。但这条路覆盖不全
（本机 111 个型号只能学到 29 个当触发源），而且**必须排除本工具自己建的场景**，
否则会把瞎填的 `1` 当真值学进来。

### 一个有用的规律：sa_id 与具体值无关

同一型号同一属性，改值不改 id：

```
qdhkl.aircondition.ac  siid2.piid4 = 24 → sa_id 21019
qdhkl.aircondition.ac  siid2.piid4 = 26 → sa_id 21019
qdhkl.aircondition.ac  siid2.piid4 = 28 → sa_id 21019
```

所以用户设 25 度时应该复用 21019，不该报「查不到」。

---

## 1. 场景顶层字段

```jsonc
{
  "name": "自动托管·客厅主灯联动",   // 只允许中文和数字，见 §5
  "enable": true,
  "type": 1,                      // 1=自动化，0=手动场景（见下表）
  "value_format": 1,              // ⚠️ 必填，缺了报 scene trigger extra invalid
  "home_id": "<你自己的 home_id>",
  "scene_trigger":   { "express": 0, "triggers": [...] },
  "scene_condition": { "express": 0, "conditions": [] },  // 没有条件也必须给空块
  "scene_action":    { "mode": 1, "actions": [...] }      // mode 125/126 条是 1
}
```

### `type` 的真实含义

家里 126 条实测分布：**`type=0` 86 条，`type=1` 41 条**（不是「全是 1」）。

| type | 含义 | 触发源 |
|---|---|---|
| `0` | 手动场景（含碰碰贴、老版本创建的） | 有 nfc |
| `1` | 自动化 | 只有 device / timer / user |

我们建的是自动化 → 传 `1`。
**但云端会自己归一化**：传 `1` 存回来可能变成 `0`，
不影响执行。别看到 type 变了就以为写错了。

### 踩坑记录

| 字段 | 错误值 | 报错 | 备注 |
|---|---|---|---|
| `value_format` | 缺失 | `scene trigger extra invalid` | **报错名字极具误导性**：看着像触发节点的问题，实际是顶层缺字段。我在这上面绕了很久 |
| `scene_condition` | 缺失/`null` | `scene condition is nil` | 没有条件也要给 `{express:0, conditions:[]}` |

---

## 2. 触发（scene_trigger.triggers[]）

### 2.1 通用字段（每种触发都要）

```jsonc
{
  "id": 0,                  // 新建时给 0
  "order": 1,               // 第几个触发，从 1 开始
  "src": "device",          // 触发源类型，见下
  "key": "prop.2.1",        // 见 §2.2
  "extra": "",              // 基本都是空串
  "name": "客厅主灯 打开",       // ⚠️ App 里显示的就是这句
  "value": "",              // 基本都是空串
  "value_type": 4,          // ⚠️ 必须匹配 value_json 的类型，见 §2.3
  "extra_json": {...},      // 设备相关，见 §2.4
  "value_json": true,       // 触发值
  "protocol_type": 2,
  "sc_id": 1,               // ⚠️ 不能是 0
  "from": 1,
  "value_operation": 0,
  "std_sc_id": "",
  "duration": 0,
  "option_ids": [],
  "data_ver": 0,
  "need_fill": 0
}
```

### 2.2 `src` 与 `key` 的对应关系

| src | key 形态 | 说明 | 实测条数 |
|---|---|---|---|
| `device` | `prop.<siid>.<piid>` | 设备属性变化 | 102 |
| `device` | `event.<eiid>` / `event.<siid>.<eiid>` | 设备事件（有人移动、单击） | 32 |
| `timer` | `timer.crontab` | 定时 | 19 |
| `nfc` | `nfc.ponpontag` | 碰碰贴 | 4 |
| `user` | `user.click` | 手动点击执行 | 2 |

**⚠️ `key` 里绝对不能带 model。**
错误写法 `prop.lumi.curtain.acn002.2.1`（把 model 拼进去了）→ 云端拒收。
正确写法 `prop.2.1`。

### 2.3 `value_type` 必须匹配 `value_json` 的类型（最容易踩）

| value_json | value_type | 实测 |
|---|---|---|
| `true` / `false` | **4** | ✅ |
| `0` / `1` / `50` | **1** | ✅ |
| `"away"` / `"home"` | **5** | ✅ |
| `true` + value_type=1 | ❌ | `scene trigger value invalid` |
| `1` + value_type=4 | ❌ | `scene trigger value invalid` |

**这条跟「设备是不是纯云端」无关，只跟值的类型有关。**
（我一开始以为是代理设备用 4、本地设备用 1，测了 4 种组合才发现真相。）

判定顺序要注意：**Python 里 `bool` 是 `int` 的子类**，
先判 `int` 会把 `True` 当成 `1`。必须先 `isinstance(value, bool)`。

### 2.3.1 `value_type = 6`：`sub_props` 型（遥控器按键）

遥控器（`xiaomi.remote.mcn002` 等无线开关）的按键**不是标量值**，而是一个结构体：

```jsonc
{
  "key": "event.2.1012",
  "value_type": 6,
  "value_json": {
    "sub_props": {
      "attr": [
        { "key": "prop.xiaomi.remote.mcn002.2.2", "value": 0, "value_type": 1 }
      ],
      "express": 0
    }
  }
}
```

`attr[].value` 区分**按的哪个键**（0=左，1=右，2=同时）。同一个 `2.1012` 坐标上：

| attr value | sc_id | 米家文案 |
|---|---|---|
| 0 | 62119 | 单击左键 |
| 1 | 62120 | 单击右键 |
| 2 | 62125 | 同时单击左右两键 |

**三个必须做对的点**（每个都踩过）：

1. **`key` 前缀是 `event` 不是 `prop`**。spec 里 1012/1013/1014 在 `events` 不在 `props`。
   写 `prop.2.1012` → 云端查不到、App 解析不出。
2. **`value_json` 必须原样照抄 TCA 的 `sub_props` 结构**，不能退化成 `0` / `true`。
   退化了云端照样建成功，但 App 里不知道该点亮哪个键。
3. **能力列表去重不能只看 `(siid, piid)`**。7 个按键全挂在 3 个坐标上，
   只按坐标去重会把右键全删掉（7 条 → 3 条）。要去重必须带上 `value`。

判据：`key.startswith("event.")` 且 `value_type == 6` 时，`value_json` 就是 TCA 给的那个 dict。

### 2.3.2 纯事件设备（遥控器）在 spec 里长什么样

`xiaomi.remote.mcn002` 的 service 2：

```
props:  { "1020": "模式", "2": "按键类型" }
events: { "1012": "单击", "1013": "双击", "1014": "长按", "1028": "设备被重置" }
```

**按键是 event，不是 prop。** 所以：

- 按「角色」推导能力（`role=wall_switch` → 找 `property:on`）会得到空列表
- 界面上表现为「设备列表里没有这台设备」
- 这类设备只能当**触发源**，永远不能当执行器（TCA 里 `action_list` 是空的）

### 2.4 `extra_json` 两种形态

**中枢本地设备**（did 是普通数字 / MAC / blt.*）：
```jsonc
{ "device_name": "客厅主灯", "did": "1234567890",
  "extra": "[(null)]",              // ⚠️ 必须有，值固定
  "model": "yeelink.light.ceil40" }
```

**纯云端代理设备**（did 是 `proxy.<id>.<idx>`）：
```jsonc
{ "device_name": "示例空调", "did": "proxy.123456789.0100",
  "model": "qdhkl.aircondition.ac" }   // ⚠️ 没有 extra 字段
```

多给或少给字段都会被拒。

### 2.5 定时触发（timer.crontab）

```jsonc
{
  "src": "timer", "key": "timer.crontab",
  "name": "04:30 每天",
  "value_type": 5,
  "value_json": "0 30 4 * * * *",     // ⚠️ cron 表达式，不是 "04:30"
  "extra_json": { "time_zone": "Asia/Shanghai" },
  "sc_id": 12,
  "protocol_type": 2
}
```

cron 是 **7 段**：`秒 分 时 日 月 周 年`。
每天 4:30 → `0 30 4 * * * *`。

**不是 `timer.clock` + `"04:30"`** —— 那是错的，云端报
`CheckTriggerConditionSrcKeyExtraValueValueTypeDuration`。

### 2.6 触发 `name` 的真实文案（App 里显示这行）

| name | 场景 |
|---|---|
| `空调开启` / `空调关闭` | 空调属性变化 |
| `感应有人` / `感应无人` | 存在传感器 |
| `无人持续时间大于 5 分钟` | 持续时间类 |
| `单击` / `单击左键` | 无线开关 |
| `插孔一开` / `插孔一关` | 多孔插座 |
| `04:30 每天` | 定时 |

**别写成 `"客厅主灯 是"`** —— 用户看不懂。要按「动作语义」写：
`"客厅主灯 打开"`、`"客厅主灯 关闭"`、`"客厅主灯 亮度调到 50%"`。

---

## 3. 动作（scene_action.actions[]）

### 3.1 通用字段

```jsonc
{
  "group_id": 0,
  "order": 1,
  "type": 0,
  "name": "开灯",          // ⚠️ App 里显示的就是这句
  "payload": "",
  "payload_json": { ... },  // 见 §3.2
  "sa_id": 1,               // ⚠️ 不能是 0，报 scene action sa_id or from invalid
  "protocol_type": 1,       // set_power=1, set_properties=2
  "from": 1,
  "device_group_id": 0,
  "nested_scene_info": null,
  "std_sa_id": "",
  "option_ids": [],
  "data_ver": 0,
  "need_fill": 0
}
```

### 3.2 四种动作 command（143 个动作的实测分布）

| command | 条数 | value 形态 | 用途 |
|---|---|---|---|
| `set_power` | 36 | `["on","smooth",500]` 或 `"off"` | 开关类设备（灯、浴霸、净化器） |
| `set_properties` | 33 | `[{did,siid,piid,value}]` | 通用属性写入（空调温度、插座） |
| `action` | 34 | `{aiid,did,siid,in:[]}` | 设备自定义动作（播放、风扇模式） |
| `act_player_tts` | 4 | `["要说的话", 1]` | 小爱播报 |
| `tts` | 4 | `["要说的话"]` | 小爱播报（老写法） |
| `set_curtain_level` | 3 | `"100"` | 窗帘开合度 |
| `set_scene` | 2 | `["color", 颜色值, 亮度]` | 灯效 |

### 3.3 灯：优先用 `set_power`，别用 `set_properties`

**两种都能建成功**，但：

```jsonc
// ✅ set_power —— App 显示「开灯」「关灯」
{ "command": "set_power", "value": ["on", "smooth", 500],
  "did": "...", "device_name": "客厅主灯", "model": "yeelink.light.ceil40" }

// ⚠️ set_properties —— 也能建，但 App 显示成「客厅主灯 是」这种看不懂的
{ "command": "set_properties",
  "value": [{ "did": "...", "siid": 2, "piid": 1, "value": true }] }
```

`set_power` 的 value 三元素：`[开关状态, 渐变方式, 渐变毫秒]`。
- `["on","smooth",500]` = 平滑开，0.5 秒渐变
- `"off"` = 直接关（也可以写 `["off","smooth",500]`）

### 3.4 空调等纯云端设备：必须 `set_properties`

```jsonc
{ "command": "set_properties",
  "value": [{ "did": "proxy.123456789.0100", "siid": 2, "piid": 1, "value": true }] }
```

### 3.5 小爱播报

```jsonc
{ "command": "act_player_tts",
  "value": ["中央空调已打开", 1],
  "did": "1234567890", "device_name": "Redmi小爱触屏音箱 8",
  "model": "xiaomi.wifispeaker.x08c",
  "protocol_type": 1 }
```

`value` 第二元素是音量档位（1 常见）。老设备用 `tts` + `["文字"]`。

### 3.6 动作 `name` 的真实文案

| name | command |
|---|---|
| `开` / `关` | set_power |
| `开灯` / `关灯` | set_power / set_properties |
| `播放指定文字` | act_player_tts / tts / action |
| `打开空调` / `关闭空调` | set_properties |
| `窗帘开至100%` | set_curtain_level |
| `开启并设置灯光` | set_scene |
| `开灯/关灯` | action（翻转类） |

**这是用户唯一能看懂的东西，必须写对。**

---

## 4. 场景名限制（踩过）

米家云端对 `sceneName` 的字符集限制比中枢严得多：

```
传 "[AP] TEST 米家模式验证" → code=-8 invalid params
"scene name include space letter,sceneName=[AP] TEST 米家模式验证"
```

**字母和空格都不允许**，中文和数字安全。

所以米家侧用独立前缀 `cloud_scene_prefix`（默认「自动托管」），
**不能复用中枢的 `managed_prefix`（`[AP]`）**。
提交前统一过 `_safe_scene_name()` 清洗。

---

## 5. 完整正确示例（可直接照抄）

```jsonc
{
  "name": "自动托管·客厅主灯联动",
  "enable": true,
  "type": 1,
  "value_format": 1,
  "home_id": "<你的 home_id>",
  "scene_trigger": {
    "express": 0,
    "triggers": [{
      "id": 0, "order": 1, "src": "device", "key": "prop.2.1",
      "extra": "", "name": "客厅主灯 打开", "value": "",
      "value_type": 4,                       // 值是布尔 → 4
      "extra_json": {
        "device_name": "客厅主灯", "did": "1234567890",
        "extra": "[(null)]", "model": "yeelink.light.ceil40"
      },
      "value_json": true,
      "protocol_type": 2, "sc_id": 1, "from": 1,
      "value_operation": 0, "std_sc_id": "", "duration": 0,
      "option_ids": [], "data_ver": 0, "need_fill": 0
    }]
  },
  "scene_condition": { "express": 0, "conditions": [] },
  "scene_action": {
    "mode": 1,
    "actions": [{
      "group_id": 0, "order": 1, "type": 0,
      "name": "开灯",
      "payload": "",
      "payload_json": {
        "command": "set_power",
        "delay_time": 0,
        "device_name": "台灯",
        "did": "1234567891",
        "model": "yeelink.light.lamp15",
        "value": ["on", "smooth", 500]
      },
      "sa_id": 1,                            // 不能是 0
      "protocol_type": 1, "from": 1,
      "device_group_id": 0, "nested_scene_info": null,
      "std_sa_id": "", "option_ids": [], "data_ver": 0, "need_fill": 0
    }]
  }
}
```

---

## 6. 报错 → 真实原因对照表

云端报错经常指向错误的地方，这张表是踩出来的：

| 云端报错 | 真实原因 |
|---|---|
| `scene name include space letter` | 场景名有字母/空格 |
| `scene trigger extra invalid` | **顶层缺 `value_format`**（不是触发字段！） |
| `scene condition is nil` | 缺 `scene_condition` 空块 |
| `CheckTriggerConditionSrcKeyExtraValueValueTypeDuration` | 触发字段不齐，或 key 里带了 model |
| `scene trigger value invalid` | `value_type` 和 `value_json` 类型不匹配 |
| `CheckActionTypePayload` | command 写成了中枢的 `set_prop.2.1` |
| `scene action sa_id or from invalid` | `sa_id` 是 0 |
| `scene device home_id invalid` | 设备 did 形态不对（代理设备 vs 本地设备混了） |

---

## 7. 与中枢极客版的区别（最容易搞混）

| 维度 | 中枢极客版 | 米家云端 |
|---|---|---|
| 结构 | 节点图（nodes + edges） | 扁平三段式（trigger/condition/action） |
| 动作写法 | `deviceOutput` + siid/aiid | `payload_json.command` + value |
| 属性写入 | `set_prop.2.1` | `set_properties` / `set_power` |
| 定时 | `alarmClock` 节点 | `timer.crontab` + cron |
| 名字限制 | 随意（可带 `[AP]`） | 只能中文数字 |
| 本地/云端 | 本地执行，断网可用 | 走云端，慢几十秒 |

**两套语法不能互相套用。** 编译器里 `compile_gateway_graph` 和
`_compile_mihome_*` 是两条完全独立的路径。
