# 船闸实航与省水循环台账

离线单闸室台账，记录双向编组、四池水量和门阀检修的人工证据。演练数据全部为合成数据。运行环境为 Python 3.11+ 与自带 SQLite。

```sh
python3 -B -m unittest
python3 -B -m shiplock --help
python3 -B -m shiplock init --db /tmp/lock.sqlite
python3 -B -m shiplock demo --db /tmp/lock-demo.sqlite
python3 -B -m shiplock navigation show --db /tmp/lock-demo.sqlite --kind cycle
python3 -B -m shiplock water show --db /tmp/lock-demo.sqlite --kind ledger
python3 -B -m shiplock equipment show --db /tmp/lock-demo.sqlite --kind device
python3 -B -m shiplock audit --db /tmp/lock-demo.sqlite --seq 20
```

`init` 创建模式版本 1 的空库。三组 `configure` 可分别加载 `fixtures/lock.json` 中的载荷。`demo` 从空库加载该配置，依次办理节水池余额下降、关门中断和吃水复测。同库重复运行使用原命令身份及版本，返回原回执。

## 命令协议

写命令接受 `--db`、`--command-id`、`--at`、`--received`、`--expected` 和 `--data`。两个时间使用带时区的 ISO 8601 字符串。载荷是 JSON 对象，支持 `@文件`。目标实体的期望版本从 0 开始。回执提供 `ok`、`code`、提交序号 `seq`、对象 `object`、当前 `version`、`basis`、`affected`，以及 `result` 或 `detail`。同身份同载荷返回原回执。`COMMAND_ID_CONFLICT` 表示身份已绑定到另一请求。`STALE_VERSION` 要求查看当前对象并使用新命令。`RETRY_BUSY` 可使用原命令重试。CLI 成功退出码为 0，领域拒绝退出码为 1。

| 子系统及操作 | JSON 字段 |
| --- | --- |
| `navigation configure` | `id`、`length`、`width`、`margin`、`gap`、`sides`（每侧 `sill`、`bed`、`clearance`）、`incompatible` |
| `navigation register` | `id`、`length`、`width`、`draft`、`category`，可带 `operator` |
| `navigation apply` | `id`、`ship`、`direction`（`up` 或 `down`）、`sequence`、`priority` |
| `navigation group` | 循环 `id`、`direction`、`positions`（申请 ID 到 `[x,y]`）、`exit_order`（船 ID 列表）、可选 `alternatives`（跳过申请的备选位置列表）；候选编组改用 `candidates`（队首连续申请 ID 到按现场偏好排序的 `[x,y]` 列表），两种契约不得混用 |
| `navigation enter` / `exit` | 循环 `id`、`ship`、`side`（`upper` 或 `lower`）、`operator`、`receipt`、`authorization` |
| `navigation cancel` / `review` | 循环 `id`，撤船带 `ship`，复核可带 `pause: true` 记录值班暂停 |
| `navigation sound-draft` | 船 `id`、`draft`、`observer`、可选 `measured_at` |
| `water configure` | `id`、`pools`（`upper`、`lower`、`chamber`、`saving`），每池 `volume` 和 `points`，`paths` 的 `source`、`destination`、`valve` 及可选 `exclusive` |
| `water plan` | 计划 `id`、有序 `segments`（每段 `path`、`litres`），联合计划加 `cycle` |
| `water transfer` / `release` | 计划 `id`，转水带 `segment`（`计划ID:从零开始的段序号`）、`litres`、`receipt`，联合转水另带 `authorization` |
| `equipment configure` | `id`、`tolerance`、`devices`（每台 `position`、`limit`、初始 `witness`） |
| `equipment issue` / `receipt` | 设备 `id`、`action`，发令带 `position`、`operator`，回执带 `receipt`、`generation`、`outcome`（`completed`、`interrupted` 或 `cancelled`） |
| `equipment defect` / `isolate` | 设备 `id`，缺陷另带 `defect`、`description`，可带 `blocking` |
| `equipment repair` / `restore` | 设备 `id`、`work`，检修另带 `technician`、可选 `defects` 及 `replacement` |
| `equipment witness` | 设备 `id`、`work`、`witness`、`generation`、`observer`、`position`，行程另带 `start` |

所有长度、宽度、坐标、吃水、标高、净深、等位容差用毫米。标定点为 `[升, 毫米]`。实量和承诺使用整数升，报告中的精确有理标高使用字符串，例如 `401/10`。设备实位是 `open`、`closed` 或 `unknown`。磨耗是可信完成行程的累计次数，复役记录新的维护基线。

## 状态与裁定

- 申请从 `queued` 进入 `grouped`，随后随实际离闸进入 `completed`，或在候进时撤为 `withdrawn`。循环先 `pending`，联合签发后 `authorized`，实际阶段按 `entry`、`transfer`、`exit`、`completed` 推进。未开始失效进入 `review` 并释放闸室。已开始失效进入 `paused` 并继续保有闸室。逐船位置保留 `waiting`、`inside`、`exited` 或 `withdrawn`。
- 候选编组（`candidates`）面向队首连续的同向申请：按现有队列次序逐船推演入闸扫掠路径，船沿固定横向坐标从下游驶入，整段闸内扫掠区须与当时已停入的船保持净距，恰好达到净距允许通过；再以同一套边界、净距、类别相容规则和出闸扫掠，证明全部船能逐艘从原定出口离开。无解退回 `NO_FEASIBLE_LAYOUT`（细节给出每个候选被拒的依据，如入闸受阻 `PASSAGE_BLOCKED`），所有申请保持 `queued`；仅静态矩形泊位合格而扫掠路径不通的布置不得签发。循环记录的 `route` 保存候选、选中泊位、初始可行出闸顺序、全部可行组合和取舍说明。默认取舍是先最小化单船滞留时被连带堵住的船数（`collateral`），平手再按各船候选偏好序排序；值班员只报真实候选，无需选择模式。混用 `candidates` 与 `positions`/`exit_order` 拒绝为 `MIXED_GROUP_MODE`。
- 候选编组的出闸顺序只是初始可行安排：出闸阶段按最新吃水和仍在闸内的实际船位逐船裁定，浅吃水但通道独立的船可先行离闸；同横向带被在闸船挡住时拒绝为 `PASSAGE_BLOCKED` 并指出 `blocked_by`，拒绝不移走船位、不完成申请。旧的直接给定泊位与出闸顺序编组（无 `route` 记录，含旧库）继续按原契约和原顺序放行。
- `QUEUE_WAITING` 表示排在前面的申请缺少候选位置，`QUEUE_BYPASS` 表示候选位置有可行解。`BERTH_BOUNDARY`、`BERTH_CLEARANCE`、`INCOMPATIBLE` 分别定位边界、间隙和相容规则。`WRONG_SIDE`、`PASSAGE_ORDER`、`PASSAGE_POSITION`、`PASSAGE_BLOCKED`、`UNDER_KEEL` 分别报告侧别、顺序、设备实位、实位通道受阻和船底余隙。
- 水量预留为 `reserved`，可撤为 `released`，也可在最后一笔实转后成为 `completed`。`INSUFFICIENT_WATER`、`INSUFFICIENT_CAPACITY` 分别检查可出量和可收容量。`EXCEEDS_REMAINING`、`SEGMENT_ORDER`、`PATH_POSITION` 分别检查剂量、顺序和阀路。放弃预留后复核使用原段剩余量和新授权。
- 发令记录 `pending`。可信完成成为 `completed`，故障或动作取消成为 `interrupted`。`NOT_LEVEL`、`INTERLOCK`、`ACTION_IN_PROGRESS` 分别报告水位、闭锁、在途动作。`MECHANICAL_CONFLICT` 保存当前矛盾证据并使实位置未知。`OLD_GENERATION`、`WRONG_WORK`、`SELF_WITNESS`、`MISSING_TRIAL`、`OPEN_DEFECT` 检查检修证据资格。`DUPLICATE_RECEIPT` 保护物理事实身份，`OLD_AUTHORIZATION` 保护续作授权窗口。

## 存储与交班查询

SQLite `events` 记录规范化请求、决定和实体变更。`entities` 分实体类型保存各自的版本和业务字段。`locations` 和 `chamber` 通过外键和唯一键约束实际船位和独占闸室。写入在 `BEGIN IMMEDIATE` 中读取当前快照，领域拒绝回滚业务保存点后仍提交决定。系统异常回滚整笔事务。

各组的 `show` 支持 `--seq`、`--kind` 与 `--id`。循环记录包含当前船位、拘留依据、暂停责任、计划和授权标识。配合水量 `segment`、设备 `device` 和通航 `authorization` 可查段余量、未知实位和历次授权。`audit` 由提交序号重建状态，对照初始池量和双边流水、有效预留、逐船回执、设备证据和磨耗。当前核对还对照 SQLite 物化实体、实际船位及闸室锁。
