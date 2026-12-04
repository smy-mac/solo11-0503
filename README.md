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

`init` 可重复执行，并为已有第一版数据库补建请求别名索引表、为第二版数据库补建压实质量快账表。演示用正式业务服务，按固定业务时钟执行合成夹具。同库重跑返回已有业务裁定。`show` 和 `audit` 都接受 `--at` 和 `--seq`，两个截止均含边界。提交序号可用于复看某次交班时已知的证据。查询结果保留缺证、待核及拒绝记录。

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
| `liquid accrue / reconcile` | 关账给 `face`、`shift`、`start`、`end`、`production_per_kg`、`rain`，可选 `legacy_limit` 限制本次补录的旧压实凭证条数。各雨段有 `id`、`start`、`end`、`mm` 及更正时的 `replaces`。雨量复核给 `rain`、`position`、`source_evidence`、`witness` |
| `liquid pump-plan / pump / pump-fault / pump-test` | 工次给 `id`、`pump`、`well`、`pool`、`liters`。实抽给 `plan`、`generation`、`liters`。报故障和试验给 `pump`、`generation`，试验另给 `passed` |
| `liquid dispatch / load / depart` | 派车给 `id`、`pool`、`truck`、`facility`、`start`、`end`、`liters`。装车给 `trip`、`liters`。出场给 `trip` |
| `liquid sign / return / reconcile / treat / qualify` | 签收给 `trip`、`facility`、`driver_liters`、`facility_liters`、接收计量的 `facility_witness`。退回给 `trip`、`pool`、`liters`。行程复核给 `trip`、`signature`、`position`、`liters`、`witness`。处理给 `facility`、`liters`。资格见证给 `facility`、`qualified` |
| `gas configure` | `flares` 含 `capacity`，`branches` 含 `flare`、`capacity`，`wells` 含 `layer`、`branch`、`sump`、可用的 `exception` 及阈值，见下表 |
| `gas observe / group / extract` | 井况给 `well`、`layer`、`geometry`、`repair_generation`、`mouth_mm`、`depth_mm`、`screen_low`、`screen_high`、`vacuum_pa`、`methane`、`oxygen`、`other`、`liquid_mm`。井组给 `id`、`window`、`requests`。实抽给 `well`、`group`、`window`、`sl`、气体比例、`liquid_mm`、`condensate_liters` |
| `gas flare-receipt / repair / restore` | 火炬给 `flare`、`window`、`kind`。处置给 `share`、`sl`，燃烧另给 `interval`。修井给 `well`、`screen_low`、`screen_high`、`condensate_liters`。复役给 `well`、`repair` |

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

## 压实质量快账

`cell compact` 的实做压实随实物回执在同一事务写入本作业面的质量快账，复测只改层界、不增垃圾质量。`liquid accrue` 关账按班初业务时刻从快账合计本面已压实质量，再乘 `production_per_kg` 入账，不再重放全场 `changes`。从未建快账的旧库经 `init` 迁移后照常接收压实回执；库内既有压实凭证作为旧账，按作业面以提交序号前沿逐步补录，各面可独立证明旧账完整。

关账请求可带 `legacy_limit`（非负整数）限制本次最多补录的旧凭证条数，不带则一次补完。额度内补不完时，本次请求只留存已完成的补录进度，返回 `state: "pending"` 与 `legacy_compaction_backlog`，不生成班次、不记来水，也不先收同单雨段；关库重开后用新的请求身份继续补。补账期间实做的新压实随回执直接入账、不占旧账额度，补录扫描不会对其重复入账。快账补齐后按原流程关账，班次实体另存 `basis_seq` 记录所用提交序号截面，可结合来水来源 `shift:作业面:班次` 核对实际用的是哪一个截面。
