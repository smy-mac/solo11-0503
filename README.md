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
| `liquid dispatch / load / depart` | 派车给 `id`、`pool`、`truck`、`facility`、`start`、`end`、`liters`。装车给 `trip`、`liters`。出场给 `trip`。派车与实装都计入已签更正单的来源保全（见下节） |
| `liquid correct-sign / correct-post` | 雨段向下更正已成组泵入调蓄池时用。签认给 `id`（更正单）、`reviewer`、`lines`：每段 `rain`、`witness` 与 `caps`（各可冲减池→见证上限升数）；可选 `allocation_mode:"fixed"` 加 `allocations` 锁死扣量位置。过账给 `id` 与独立 `receipt`，一次从实际可扣来源记入 `correction:<类别>` |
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

## 雨段向下更正：成组签认与独立回执过账

夜班复核发现雨段报高、而折算渗滤液早已由井泵入调蓄池、车队也已领装车单时，旧的 `liquid reconcile` 仍从雨段记录位置（通常是井）扣减；水已泵走会被 `insufficient_liquid` 退回并保留 `rain_difference` 待核差额（该入口原样保留，回归见 `tests/test_baseline.py` 的 `test_late_rain_and_failed_correction_preserve_pumped_water`）。新流程只处理**仍在调蓄池里、且按雨段来源 lot（`rain:<雨段id>`）可辨认**的估算库存；现场已确认的装车、签收、处理量留在原账，不参与冲减。

一张更正单（`correction_sheet` 实体）由 `liquid correct-sign` 整单签认或整单退回，载荷：

```json
{"request":"sign-CS-1","at":"2043-02-01T02:10:00Z","id":"CS-1","reviewer":"night-reviewer",
 "lines":[
   {"rain":"R","witness":"复核依据-R","caps":{"P":4,"Q":4}},
   {"rain":"S","witness":"复核依据-S","caps":{"P":2}}]}
```

- 每段应减量取当前 `rain_difference` 的 `credited - revised`（必须为向下更正且仍 pending），签认快照当时的雨段证据叶；`caps` 是复核员认可的“该段在每个池最多冲减多少”的见证上限。
- 签认用同一个精确 Fraction 最大流求解器做**全局**安排：每张仍在有效装车时段内、尚有未装量的旧车单，其未装升数是所在池的硬需求；每段差额只能走本雨段来源 lot，边容量同时受见证上限与该 lot 实际余额约束。逐段贪心（先让 R 从 P 扣 2 再去 Q 补 2，最后 S 无池可扣）会把可办理的整单错误退回，全局求解避免该陷阱。任一约束不可行即 `correction_arrangement_unfeasible`，整张退回且不写更正单、不留占量。
- **默认模式 `flex`（弹性整单担保）**：签认只登记义务、上限和一份可行草案 `plan`（边标记 `state:"planned"`、`adjustable:true`），并在 `trip_plan`/返回值中给出旧车单的保全来源（如“P 原车留 `rain:R` 4L”）；签认本身不产生任何分录、不变库存。此后 `liquid dispatch` 与 `liquid load` 都用同一求解器按当时台账重算：新派车只有在加入后全部车单与已签更正仍可整体兑现时才签发（不能只看全场剩余总量）；实装按求解出的来源分片走真实池到车分录，绝不按原 FIFO 顺序吃掉已留给更正的雨段 lot，并据此减少原车单余额。
- 需要在签认时锁死扣量位置的班组可传 `"allocation_mode":"fixed"` 与完整 `allocations`（每段分摊之和必须等于应减量、每条不得超出 `caps`）；锁定边以 `state:"fixed"` 存入 `locks`/`plan`，锁量从派车、装车和其他更正的可用供给中剔除，与弹性边在查询中可区分。
- 过账由持单的**独立回执**调用 `liquid correct-post`（`receipt` 必填）一次完成：弹性单按过账当时余额与全部在途车单重新求最终分配，固定单复核锁边仍可扣；随后对每条实际边执行 `pool:<池> → correction:<类别>`、`origin=rain:<段>` 的 `move`，把对应 `rain` 的 `credited` 改为当前 `revised`、差额置 `resolved` 并清除井待核标记，更正单边标记 `state:"posted"`。同一请求或同一回执重送取回原裁定（Store 请求/回执去重 + 单据 `posted` 幂等），不会二次冲减。
- 过账前若另一份已受理雨段证据替换签认依据，或覆盖证据重算改变某段应减量（`accrue` 的 `replaces`、`cell.cover/damage` 触发的 `flag_rain_changes`、旧 `reconcile` 办结），相关已签单被主动置为 `void`（`void_reason` 记录原因），旧占量释放，已装车水量与分录不动；持旧单过账返回 `correction_sheet_void`（或 `correction_basis_superseded`/`correction_amount_changed`）且无更正分录，可按当前差额用新单重新签认。
- 查询用既有 `python3 -B -m landfill_ops --db <库> liquid show --id CS-1`（或 `audit.show`）查看单据的 `lines/plan/locks/trip_plan/posted_edges/state`；`audit --seq <序号>` 可核对签认、装车、过账各时点的 `liquid_liters`、`liquid_origins` 与 `haul_commitments`（原车单 `remaining/loaded`）。

题目两池账（P：R4+S2；Q：R4；R 减 4 且 P/Q 见证上限各 4；S 减 2 仅 P；P 原有 4L 有效车单、Q 无车单 → 可签且 P 车保 R4；Q 上限 3 → 整单退回且 P 车照常装 4）以及“P 车未装 2L、签认后重开库给 Q 派 2L 新车”的弹性/固定两种结局、证据 4→3 失效重签、过账幂等等全部情形，均在 `tests/test_corrections.py` 中以临时 SQLite 台账经生产入口重放，`python3 -B -m unittest` 全量运行（含原 12 个基线用例共 20 个）。

## 状态与复核

- 分面 `pending/open/restricted/closed` 对应待验、可接纳、受限、封闭。`liner_unverified`、`face_drain_unverified`、`head_evidence_stale`、`head_high`、`no_capacity` 和 `geometry_pending` 可并存。`resource_conflict` 指向冲突工次。
- 泵工次按 `active/finished/fault_closed` 区分可执行、完毕、故障关闭。`pump_plan_obsolete` 指已关闭或代次错误。`destination_full` 表示目标余量不足。
- 行程 `loading/departed/pending/closed` 对应待装、途中、争议待核及结清。接收位置的余额是已签收未处理量。差量复核记录原签收和见证。`return_not_proven` 表示申请退回量超出已无争议的受控余额。
- 井组 `stopped/limited/available` 对应停、限、可抽。`screen_outside_layer`、`air_intrusion`、`well_liquid_high` 和 `gas_throughput` 指向井况或支路问题。火炬阶段 `waiting/ignited/stable/extinguished` 由 `ignite/stable/extinguish` 推进，`burn/unburned` 记入两种终端实量。
- `identity_conflict` 表示身份载荷不一致，`stale_version` 表示对象已变化，`evidence_not_current` 表示更正无法接续证据叶，`physical_time_regression` 表示实物时点回拨，`invalid_payload` 表示字段无效。`accepted: true` 也可返回 `state: "pending"`，例如错过稳定时段的燃烧声明作为差异留账。业务拒绝由 JSON 的 `accepted` 表达，非法输入和存储错误退出码为 2。
