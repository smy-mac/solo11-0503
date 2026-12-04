# 卫生填埋场堆体、渗滤液与井气交班台账

这是单场、离线的合成运行模型。衬层、施工、井池车库存、抽气和火炬回执分别登记。适用于 Python 3.11 及以上版本，依赖标准库及 SQLite。

```sh
python3 -B -m landfill_ops --help
python3 -B -m landfill_ops --db site.sqlite init
python3 -B -m landfill_ops --db /tmp/landfill-demo.sqlite demo
python3 -B -m landfill_ops --db /tmp/landfill-demo.sqlite gas show --id GA
python3 -B -m landfill_ops --db /tmp/landfill-demo.sqlite audit --seq 85
python3 -B -m unittest
```

`init` 可重复执行，并为已有第一版数据库补建请求别名索引表。演示用正式业务服务，按固定业务时钟执行合成夹具。同库重跑返回已有业务裁定。`show` 和 `audit` 都接受 `--at` 和 `--seq`，两个截止均含边界。提交序号可用于复看某次交班时已知的证据。查询结果保留缺证、待核及拒绝记录。

## 写入约定

在 `cell`、`liquid` 或 `gas` 下选择子命令，传 `--file 请求.json`。每个文件包含一个对象。公共字段如下。

| 字段 | 用途 |
|---|---|
| `request` | 全库唯一的请求身份。相同请求可在退出、锁忙或连接故障后重试 |
| `at` | 业务发生时间，须带时区。系统转为 UTC，另存收到时间 |
| `receipt` | 实物回执身份，和请求身份独立。实际动作须提供 |
| `id` | 新建对象或操作对象身份，具体命令见下表 |
| `expected` | 可选版本约束，例 `{"well:WA":4}` |
| `replaces` | 证据更正引用的当前叶证据，必须属于该对象及范围 |

定量输入用整数或十进制字符串，例如 `"0.2"`。JSON 浮点数和布尔值不能作为数量。结果保留精确分数，`"599999/10000"` 表示 59.9999。质量为 kg、体积为 m³、面积为 m²、高程和液头为 mm、负压强度为 Pa、液体为 L、气体为标准 L。气体组成、入渗系数为 0 至 1 的比例。零雨深、零产液或零冷凝液表示经确认无该项流入，缺失的检测凭证维持未知。泵登记时为第一代可用，井排水和设施资格由配置显式启用。未验分面、未读井况与待点火窗口分别按待验、停井和待点火处理。阈值和资产随配置版本保存。

## 配置与操作字段

夹具 [handover.json](landfill_ops/fixtures/handover.json) 包含可直接取出 `data` 作为请求文件的实例。夹具中的 `seq_of` 由演示入口替换为对应命令的实际提交序号。首次单独使用某组时，先配置其引用的资产。独立气井可在 `gas configure` 声明 `existing_layers`，每层给定 `bottom`、`top`、`basis`，版本从 1 起。液体组无需填埋数据即可启账。

| 命令 | 主要业务字段与作用 |
|---|---|
| `cell configure` | `units` 含容量 `capacity` 和 `categories`。`faces` 含 `unit`、`well`、`area`、`capacity`、`base_mm`、`channels`、`exclusive`、`coefficients`，可指定待转 `exception`。`conflicts` 为通道对列表 |
| `cell inspect / activate` | `face`，验收另给 `scope` 为 `liner` 或 `drain`、布尔 `ok`，排水范围给 `well`。启用可指定 `unit`，用 `closed` 登记封闭 |
| `cell claim / finish` | `id` 为工次。领用给 `face`、`kind`、`equipment`、`crew`、`channels`，卸料另给 `category` 和承诺 `volume`。结束可给 `state` 为 `finished`、`paused` 或 `cancelled` |
| `cell unload / compact` | 回执、`job`、`face`、`mass`、`volume`。卸料用 `id`、`category`，压实用 `batch`、`loose`、`layer` |
| `cell cover / damage / survey` | 覆盖用 `job`、`face`、`layer`、`mass`、`volume`。破损给 `face`。测量给 `face` 和有序 `bounds`，逐层给 `layer`、`bottom`、`top` |
| `liquid configure` | `wells`、`pools`、`trucks`、`facilities` 按身份映射，给出 `category` 与适用 `capacity`。井另给 `zero_mm`、`mm_per_l`、`tolerance_mm`、`limit_mm`、`recover_mm`、`drain_ok`。井池可有 `opening`，包含全场唯一 `origin` 和 `liters`。`pumps` 为身份列表。`exceptions` 把具名待转位置映射到液体类别 |
| `liquid inspect / drain-fault / drain-test / collect` | 复测给 `well`、`generation`、`balance_seq`、`mm`。排水故障给 `well`，修复见证另给 `generation`、`passed`。收集给 `origin`、`liters` |
| `liquid accrue / reconcile` | 关账给 `face`、`shift`、`start`、`end`、`production_per_kg`、`rain`。各雨段有 `id`、`start`、`end`、`mm` 及更正时的 `replaces`。雨量复核给 `rain`、`position`、`source_evidence`、`witness` |
| `liquid pump-plan / pump / pump-fault / pump-test` | 工次给 `id`、`pump`、`well`、`pool`、`liters`。实抽给 `plan`、`generation`、`liters`。报故障和试验给 `pump`、`generation`，试验另给 `passed` |
| `liquid dispatch / load / depart` | 派车给 `id`、`pool`、`truck`、`facility`、`start`、`end`、`liters`。装车给 `trip`、`liters`。出场给 `trip` |
| `liquid sign / return / reconcile / treat / qualify` | 签收给 `trip`、`facility`、`driver_liters`、`facility_liters`、接收计量的 `facility_witness`。退回给 `trip`、`pool`、`liters`。行程复核给 `trip`、`signature`、`position`、`liters`、`witness`。处理给 `facility`、`liters`。资格见证给 `facility`、`qualified` |
| `gas configure` | `flares` 含 `capacity`，`branches` 含 `flare`、`capacity`，`wells` 含 `layer`、`branch`、`sump`、可用的 `exception` 及阈值，见下表 |
| `gas observe / group / extract` | 井况给 `well`、`layer`、`geometry`、`repair_generation`、`mouth_mm`、`depth_mm`、`screen_low`、`screen_high`、`vacuum_pa`、`methane`、`oxygen`、`other`、`liquid_mm`。井组给 `id`、`window`、`requests`。实抽给 `well`、`group`、`window`、`sl`、气体比例、`liquid_mm`、`condensate_liters` |
| `gas flare-receipt / repair / restore` | 火炬给 `flare`、`window`、`kind`。处置给 `share`、`sl`，燃烧另给 `interval`。修井给 `well`、`screen_low`、`screen_high`、`condensate_liters`。复役给 `well`、`repair` |
| `gas meter-group` | 成组总表读数。组级给 `id`（组号）、`flare`、`window`、`readings[]`；每条读数给 `receipt`（独立计量身份）、`at`（实测时刻，须落在 `interval` 稳定段内，熄火时刻本身不算）、`interval`（稳定段回执身份，即 `stable` 的 `receipt`）、`sl`（标准升）、`candidates`（现场可能来源的抽采份额回执列表）。候选份额必须已入账、与组同火炬同窗口、其抽采时刻不晚于该读数。整组做联合可行性与额度查验，整组入账或整组拒绝；入账即占住窗口燃烧上限（与原有具名燃烧合计），但来源归属只是可调整试算，不扣各份额余额 |
| `gas meter-settle` | 值班员结清来源。给 `group`（读数组号），可选 `allocations`：`{读数回执: [{"share": 抽采份额回执, "sl": 升数}, ...]}`，须覆盖组内每条读数、每行份额在该读数候选内且每行合计等于读数 `sl`。省略 `allocations` 时系统按精确分流流求一个可行冻结方案。结清把分摊冻结到每条读数及其份额，按冻结量增加份额 `burned` 并扣减 `remaining`；重复办理（同请求重放或同组再办）返回同一冻结结果，不重复扣气；已冻结分摊不能被新请求挪动或重分 |

| 阈值字段 | 单位与判定方向 |
|---|---|
| `capacity` | 单元与分面 m³、液体资产 L、支路与火炬标准 L，每窗口。等于容量可入账 |
| `tolerance_mm` | mm，实测与计算差的绝对值严格超过时待核 |
| `limit_mm` / `recover_mm` | mm，严格超过操作线上锁，恢复线及以下满足液位条件 |
| `margin_mm` | mm，取气段距上下层界至少保留该值 |
| `oxygen_limit` / `oxygen_stop` | 比例，达到第一线限抽，严格超过第二线停井 |
| `liquid_stop` | mm，严格超过停井 |
| `vacuum_min` / `vacuum_max` | Pa，闭区间内有效 |
| `max_sl` / `limited_sl` | 每口井、每窗口标准 L 上限，依据当前井况选用 |

## 独立业务样例

将以下请求保存为 `/tmp/landfill-config.json` 并执行 `python3 -B -m landfill_ops --db /tmp/landfill-example.sqlite liquid configure --file /tmp/landfill-config.json`。

```json
{"request":"open-sump","at":"2042-01-01T00:00:00Z","wells":{"S":{"category":"raw","zero_mm":0,"mm_per_l":1,"limit_mm":80,"recover_mm":60,"tolerance_mm":0,"drain_ok":true,"opening":{"origin":"survey-opening-S","liters":30}}}}
```

空库首次执行返回 `accepted: true`、`state: "accepted"`、`seq: 1`，`updated` 包含 `well:S`、`position:well:S` 及 `opening:survey-opening-S`。随后用 `liquid inspect` 提交 `{"request":"head-S","at":"2042-01-01T00:01:00Z","well":"S","generation":1,"balance_seq":1,"mm":30}`，可查看 `state: "verified"`。

## 状态与复核

- 分面 `pending/open/restricted/closed` 对应待验、可接纳、受限、封闭。`liner_unverified`、`face_drain_unverified`、`head_evidence_stale`、`head_high`、`no_capacity` 和 `geometry_pending` 可并存。`resource_conflict` 指向冲突工次。
- 泵工次按 `active/finished/fault_closed` 区分可执行、完毕、故障关闭。`pump_plan_obsolete` 指已关闭或代次错误。`destination_full` 表示目标余量不足。
- 行程 `loading/departed/pending/closed` 对应待装、途中、争议待核及结清。接收位置的余额是已签收未处理量。差量复核记录原签收和见证。`return_not_proven` 表示申请退回量超出已无争议的受控余额。
- 井组 `stopped/limited/available` 对应停、限、可抽。`screen_outside_layer`、`air_intrusion`、`well_liquid_high` 和 `gas_throughput` 指向井况或支路问题。火炬阶段 `waiting/ignited/stable/extinguished` 由 `ignite/stable/extinguish` 推进，`burn/unburned` 记入两种终端实量。
- `identity_conflict` 表示身份载荷不一致，`stale_version` 表示对象已变化，`evidence_not_current` 表示更正无法接续证据叶，`physical_time_regression` 表示实物时点回拨，`invalid_payload` 表示字段无效。`accepted: true` 也可返回 `state: "pending"`，例如错过稳定时段的燃烧声明作为差异留账。业务拒绝由 JSON 的 `accepted` 表达，非法输入和存储错误退出码为 2。

## 成组总表与逐来源核销

同一火炬、同一窗口的多口井气进同一座总表时，`gas meter-group` 受理一组总表读数。**本仓库只实现“归属延后到结清冻结”这一种默认做法**：组入账确认的是每条读数在稳定段内实测到的燃烧事实（合计立即计入窗口 `flare_window.burned` 与火炬容量），并要求整组读数在候选来源限制下存在一个精确的分流落账方案（二分图最大流，全部分数运算）；但入账时不把试算分摊写成逐井核销，`gas_share.remaining` 仍只扣原有具名燃烧/未燃回执。试算归属在 `audit` 的 `gas_meter_groups[].readings[].trial_allocation` 中以 `trial_feasible: true` 标出，不是逐井实测。

只要窗口里还有未结清（`state: "open"`）的读数组，原有 `gas flare-receipt` 的具名 `burn`/`unburned` 就改用全局可行性裁决：新回执是一份固定的逐来源核销，必须在所有已确认读数（含既往未冻结组）仍能足量落到候选份额的前提下才受理；因此不会拿某次试算的剩余量直接拒绝，也不会为放行新回执重排已冻结分摊。窗口没有任何 `meter_group` 时（包括旧库），完全走原来的单份额余额校验。

`gas meter-settle` 把归属冻结到每条读数及其份额（可由值班员在 `allocations` 中指定，或由系统求可行方案），冻结量才成为已成立的逐来源销账：份额 `burned` 增加、`remaining` 扣减，并出现在审计的 `frozen_meter`/`frozen_allocation` 中。结清不新增已燃量、不产生火炬回执；重复办理返回同一冻结结果。

审计 `audit` 新增 `gas_meter_windows_sl`（按 `flare:window` 给出 `extracted`、`burned_named`、`unburned_named`、`burned_meter`（总表已燃）、`frozen_meter`（已冻结销账）、`unfrozen_meter`（待归属）、`share_pending`（份额账面余额合计）、`outstanding`（待核 = 抽采 − 具名已燃 − 总表已燃 − 具名未燃））与 `gas_meter_groups`（每组每条读数的候选、`frozen_allocation` 与只读 `trial_allocation`）。守恒式 `outstanding = share_pending - unfrozen_meter` 不成立时记入 `differences`（`meter_window_balance` / `meter_attribution_infeasible`）。`gas show --id <组号>` 也可查 `meter_group` 与 `meter_reading` 对象。

典型验收（两口井各抽采 10 标准升，份额 `SHARE-A`/`SHARE-B`，火炬额度充足，稳定段 `STAB-W`）：

```json
{"request":"mg-1","at":"2044-01-01T00:20:00Z","id":"G1","flare":"F","window":"W","readings":[
  {"receipt":"MR1","at":"2044-01-01T00:12:00Z","interval":"STAB-W","sl":10,"candidates":["SHARE-A","SHARE-B"]},
  {"receipt":"MR2","at":"2044-01-01T00:13:00Z","interval":"STAB-W","sl":5,"candidates":["SHARE-A"]}]}
```

整组入账后 `F:W` 为总表已燃 15、待核 5（`outstanding: "5"`）。关账重开后经原入口提交 `{"kind":"unburned","share":"SHARE-A","sl":5,...}`：系统保留 `MR2` 在 A 的 5、把 `MR1` 全归 B，受理该未燃回执，窗口变为已燃 15、未燃 5、待核 0；随后 `gas meter-settle --file settle.json` 冻结为 `MR1→SHARE-B 10`、`MR2→SHARE-A 5`。若同组再加一条只能来自 A 的 6 升读数，或把任一读数时刻改到稳定段结束（熄火时刻），整组拒绝且不占用任何份额或燃烧额度，20 升抽采仍全数待核。回归见 `tests/test_meter_group.py`（含重开 SQLite、换组号复用计量身份、三个 `audit --seq` 截止点与 CLI 子进程用例）。

新业务拒绝码：`meter_identity_used`（计量身份已入账）、`meter_group_exists`、`meter_settled`（已冻结组不得改分摊）、`meter_attribution_infeasible`（无可行来源落账）、`outside_stable_interval`（实测不在稳定段内或落在熄火时刻）、`stable_interval_missing`、`flare_window_missing`、`extraction_after_reading`（候选抽采晚于读数）、`wrong_gas_source`（候选份额火炬/窗口不符）、`candidate_mismatch`、`allocation_amount_mismatch`、`allocation_readings_incomplete`、`duplicate_meter_reading`、`duplicate_candidate`、`duplicate_allocation_line`。
