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
| `gas quota-config` | 可选的火炬未燃甲烷额度：`flare`、`limit_methane`（任意连续 60 分钟半开窗口内记作未燃的甲烷标准升上限，按气份实抽登记的甲烷比例精确换算）、`window_minutes`（默认 60）、`policy`（`busy_aware` 默认 / `earliest`）、`busy` 已知繁忙时段 `[{id,start,end}]`（仅作选时依据，不是硬约束）。可重复提交修订；未配置的旧账不启用额度核算 |
| `gas booking-group / booking-cancel` | 成组预约：`id` 组身份、`flare`、`requests` 为成员列表，每成员给 `id`（预约身份）、`share`（已实抽气份）、`sl`（交接标准升数）、`candidates`（有限个带时区候选时刻，不得早于签发或实抽），可选 `policy`、`busy`。整组联合求解：任一组合不满足全部滚动窗口、实物余额或“一份气一条在约”即整组退回且不留账；成功则整体入账，返回每笔 `chosen`、候选序号与 `selection_options` 排序依据。`booking-cancel` 给 `id` 撤销预约（含冲突预约） |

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

## 火炬未燃甲烷额度与成组预约

`gas quota-config` 为某火炬开启离线核算：同一火炬任意连续 60 分钟**半开**窗口 `[t, t+60min)` 内，记作未燃的甲烷不得超过 `limit_methane`。恰隔 60 分钟的两笔分属相邻半开窗口，不共占同一窗口；负载恰等于上限可入账，严格超过才拒绝。所有甲烷量按 `gas_share` 实抽时登记的甲烷比例以 `Fraction` 精确换算。

占额度的只有两类量：已入账的 `unburned` 火炬回执（含事后补录），以及已签发未兑现的 `gas_booking`（`active` 与 `conflict` 都占；`cancelled/fulfilled/closed_short` 不占）。已燃回执只扣 `gas_share.remaining`、不占额度；燃烧扣减会让在约气份的有效待交量收缩为 `min(预约未交升数, 气份当前余额)`，因此重开账后原预约时刻不变、占用随实物收缩。未配置 `quota_config` 的库行为与旧版完全一致：实抽与火炬回执照旧，新预约动作退化为只校验实物余额与一份气一条在约（无窗口上限）。

成组预约是原子裁定：搜索整组候选时刻的全部可行分配（DFS 剪枝 + 全窗口复核），不存在“先签 A 再发现 B 无路”的部分落账；已公布的在先预约时刻作为固定负载参与核算，组内方案不得挪动它们。默认选时策略 `busy_aware` 是稳定全序：先在全部可行组合中最小化各笔前向 60 分钟足迹与已知繁忙时段的重叠总量，再按所选时刻的字典序最早排列，最后按候选顺序定序；`earliest` 则直接取字典序最早方案。繁忙时段只影响排序：唯一候选落在繁忙时段内且额度充足时仍签发。每笔预约的 `selection_basis` 与组文档的 `selection_options`（含每个方案的繁忙重叠与是否选中）随命令结果和 `changes` 留痕。

兑现沿用原火炬回执入口：`gas.flare-receipt` 的 `kind=unburned` 可带 `booking` 引用原预约，仍执行气份归属、`tx.at` 不早于实抽、回执身份幂等等原有检查；累计兑现不超过预约量，回执入账后实际未燃接替预约占量并重算冲突。补录的实际未燃若使已公布预约超载，相关预约自动置为 `conflict` 并记录 `conflict_windows`（窗口起止、负载、上限、成员），时刻不变、不当作已排放，且其额度继续被占用以防新约抢占；值班员用 `gas booking-cancel` 撤销后可凭新预约重办。

核对入口：`gas show --id <预约id> [--seq N|--at ...]` 可双截止回看预约与冲突状态；`audit` 的实物余额复核不变；`gas.quota_report(db, at=..., seq=...)` 返回每火炬的配置、占用条目、超载窗口、预约有效待交甲烷与实际未燃明细。完整受理与兑现情节见 `tests/test_gas_quota_bookings.py`（`python3 -B -m unittest tests.test_gas_quota_bookings -v`），一键临时 SQLite 演练与两份交班报告见 `python3 -B scripts/verify_gas_quota_workbench.py [工作目录]`。

## 状态与复核

- 分面 `pending/open/restricted/closed` 对应待验、可接纳、受限、封闭。`liner_unverified`、`face_drain_unverified`、`head_evidence_stale`、`head_high`、`no_capacity` 和 `geometry_pending` 可并存。`resource_conflict` 指向冲突工次。
- 泵工次按 `active/finished/fault_closed` 区分可执行、完毕、故障关闭。`pump_plan_obsolete` 指已关闭或代次错误。`destination_full` 表示目标余量不足。
- 行程 `loading/departed/pending/closed` 对应待装、途中、争议待核及结清。接收位置的余额是已签收未处理量。差量复核记录原签收和见证。`return_not_proven` 表示申请退回量超出已无争议的受控余额。
- 井组 `stopped/limited/available` 对应停、限、可抽。`screen_outside_layer`、`air_intrusion`、`well_liquid_high` 和 `gas_throughput` 指向井况或支路问题。火炬阶段 `waiting/ignited/stable/extinguished` 由 `ignite/stable/extinguish` 推进，`burn/unburned` 记入两种终端实量。
- `identity_conflict` 表示身份载荷不一致，`stale_version` 表示对象已变化，`evidence_not_current` 表示更正无法接续证据叶，`physical_time_regression` 表示实物时点回拨，`invalid_payload` 表示字段无效。`accepted: true` 也可返回 `state: "pending"`，例如错过稳定时段的燃烧声明作为差异留账。业务拒绝由 JSON 的 `accepted` 表达，非法输入和存储错误退出码为 2。
