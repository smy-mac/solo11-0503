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
| `cell group-survey / group-supplement` | 成组复测（共享测量控制网）。首报给 `id`（组身份）、`bounds`（受影响分面的有序层界，端点可为毫米定值或 `{"base":..,"error":"<控制点>","sign":±1}`）、`errors`（具名控制点有限区间 `[low,high]` 或 `{"low","high"}`）、`constraints`（控制点差值等式 `{"a":"x","b":"y","delta":0}`，即 e_a−e_b=delta）。补测给 `group` 引用当前组，可给 `readings`（点名定值）、`intervals`（只许收窄的区间）、`constraints`（追加差值约束）。同义命令名 `cell survey-group / survey-supplement`；带 `errors` 的 `cell survey` 申报也按成组复测受理 |
| `liquid configure` | `wells`、`pools`、`trucks`、`facilities` 按身份映射，给出 `category` 与适用 `capacity`。井另给 `zero_mm`、`mm_per_l`、`tolerance_mm`、`limit_mm`、`recover_mm`、`drain_ok`。井池可有 `opening`，包含全场唯一 `origin` 和 `liters`。`pumps` 为身份列表。`exceptions` 把具名待转位置映射到液体类别 |
| `liquid inspect / drain-fault / drain-test / collect` | 复测给 `well`、`generation`、`balance_seq`、`mm`。排水故障给 `well`，修复见证另给 `generation`、`passed`。收集给 `origin`、`liters` |
| `liquid accrue / reconcile` | 关账给 `face`、`shift`、`start`、`end`、`production_per_kg`、`rain`。各雨段有 `id`、`start`、`end`、`mm` 及更正时的 `replaces`。雨量复核给 `rain`、`position`、`source_evidence`、`witness` |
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

## 成组复测与误差约束

同一单元的多个卸料面共用测量控制网、复测只能给出控制点误差范围时，用 `cell group-survey` 立一个可引用的组身份（`id`，如 `GS-AB`）。组内同名控制点误差在所有层界表达式与差值约束中取同一个值；求解器用精确分数做线性消元与顶点枚举，把申报约束和原有的层界连续、厚度严格为正条件一起求出「仍可能成立的整组几何」。

- 首报或补测无解（约束矛盾、厚度不可能为正等）返回 `accepted:false`、`reasons:["survey_group_infeasible"]`，不产生组实体与任何层界变动。
- 有解但全组层界尚未唯一：正式 `layer` 行保留原来确证的层界（确值历史、批次、抽采不受影响），组实体以 `status:"open"` 保存当前仍适用的区间与约束，命令结果 `state:"pending"` 并带每个端点的 `min_mm/max_mm/unique`。
- `cell group-supplement` 用 `group` 引用当前组；读数把控制点误差收为定值，区间只能是原区间的子集（否则 `survey_group_not_narrowing`），差值约束只能追加。补测与现有约束矛盾时整笔退回，原测量范围和当时的支路占额决定继续有效。
- 全组层界在可行几何上已唯一时，补测（或首报即单值）一次把全部层界落入正式 `layer`（版本号递增并写 `survey_geometry` 事实），随后按既有规则复核容量与筛管；组置 `status:"resolved"`。
- 待核期间，涉及组内分面的 `cell compact`（含向该面追加新层）和针对组内层界的另一次 `cell survey` 一律先退回 `survey_group_pending`，防止补测覆盖已变动的层。

容量核验对含待核组的单元改为「同一份可能几何上合计全单元，再取最不利余容」：分面门槛取该面层体积在组可行赋值上的最大值；单元门槛取**组内耦合层体积之和**在同一赋值上的最大值（例如 A=1000+x、B=1000−y、x−y=0、x,y∈[−200,200] 时 A+B 恒为 2.0 m³，不会被误算成各面最大之和 2.4），并照常计入此后入账的松散料、覆盖、批次与活动承诺扣减。申领超额返回 `capacity_exceeded` 且明细带 `guarantee.remaining/face_remaining/unit_remaining/unit_worst_usage`；余容为 0 时按既有流程返回 `face_unavailable` 且 `blockers` 含 `no_capacity`。

气井层界落在待核组内时，`gas.evaluate` 做稳健净距判定：筛管在所有可能几何中都满足 `margin_mm` 才按原状态放行；只要存在越界几何，井进入新的 `pending` 模式、`reasons:["geometry_pending"]`——`gas group` 不能再给该井签额度（`well_capacity`），`gas extract` 用原授权也被拒（`extraction_unauthorized`）。**默认做法是保留支路占额并暂停兑现**：原 `grant` 不关闭、`remaining` 不释放，其 `remaining+extracted` 仍全额计入支路/火炬占用；补测唯一落界且筛管合格后，井恢复 `available`，可继续兑现原授权。若补测证实越界（如 x=−100 使层顶 900 < 筛管顶 950），落界复核走原有路径：置 `repair_required`、井 `stopped`（`screen_outside_layer`+`repair_required`），`update` 关闭该井未用授权（`grant.state:"closed"`、剩余归零），已抽量与 `gas_share` 来源份额原样保留，之后用既有 `gas repair/observe/restore` 流程复役。

交班查询：`cell show --id GS-AB` 可看组约束与端点区间；`audit` 报告新增 `survey_groups`（全部组文档）与 `branch_occupancy_sl`（按 `支路:窗口` 汇总 `capacity_sl/occupied_sl/extracted_sl/unused_reserved_sl/closed_unused_sl` 及每笔授权的 `well_mode/well_reasons`），可直接看出待核未用额度是否仍占支路。

题面 A/B/C 与 G/H 交班场景的端到端演练（63 项核对，全程走 CLI 子进程并多次重开 SQLite）由脚本提供：

```sh
python3 -B scripts/group_handover_drill.py --db /tmp/group-main.sqlite --bad-db /tmp/group-bad.sqlite
python3 -B -m unittest tests.test_group_survey
```

主账按默认「保留占额」路径核对：A 申领 0.9 m³ 因最不利本面余容 0.8 退回；C 申领并卸料 1 m³ 受理后单元无余容；重开后 H 申请 6 L 因 G 仍占支路被拒；矛盾补测 x=0,y=100 退回且范围不变；补测 x=0 唯一落界后 G 兑现原授权 6 L，G 累计 10 L、支路上限 10 L、C 批次与 G 的 4 L 来源份额均保住。旁账核对 x=−100 证实越界后 G 进修井限制、6 L 未用额度关闭、4 L 保留。

## 状态与复核

- 分面 `pending/open/restricted/closed` 对应待验、可接纳、受限、封闭。`liner_unverified`、`face_drain_unverified`、`head_evidence_stale`、`head_high`、`no_capacity` 和 `geometry_pending` 可并存；分面 `basis.geometry_guarantee` 给出待核组的最不利余容明细，`basis.survey_group` 指向当前组身份。`resource_conflict` 指向冲突工次。
- 成组复测状态 `open/resolved`；业务退回码包括 `survey_group_infeasible`（首报或补测无解/矛盾）、`survey_group_scope`（层序与现有正式层不一致）、`survey_group_pending`（待核期间压实或确值复测撞组内层界）、`survey_group_not_narrowing`（补测放宽区间）、`survey_group_closed`（对已落界组补测）、`survey_group_exists`、`survey_group_unknown_error`。
- 泵工次按 `active/finished/fault_closed` 区分可执行、完毕、故障关闭。`pump_plan_obsolete` 指已关闭或代次错误。`destination_full` 表示目标余量不足。
- 行程 `loading/departed/pending/closed` 对应待装、途中、争议待核及结清。接收位置的余额是已签收未处理量。差量复核记录原签收和见证。`return_not_proven` 表示申请退回量超出已无争议的受控余额。
- 井组 `stopped/limited/available` 对应停、限、可抽；另有 `pending` 表示层界仍在待核成组复测的可能几何中、筛管未被保证合格：原授权保留占额但暂停兑现，不能新签额度。`screen_outside_layer`、`geometry_pending`、`air_intrusion`、`well_liquid_high` 和 `gas_throughput` 指向井况或支路问题。火炬阶段 `waiting/ignited/stable/extinguished` 由 `ignite/stable/extinguish` 推进，`burn/unburned` 记入两种终端实量。
- `identity_conflict` 表示身份载荷不一致，`stale_version` 表示对象已变化，`evidence_not_current` 表示更正无法接续证据叶，`physical_time_regression` 表示实物时点回拨，`invalid_payload` 表示字段无效。`accepted: true` 也可返回 `state: "pending"`，例如错过稳定时段的燃烧声明作为差异留账。业务拒绝由 JSON 的 `accepted` 表达，非法输入和存储错误退出码为 2。
