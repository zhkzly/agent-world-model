# 执行计划：从现有代码到完整多步任务合成与验收

> 一次完整交付，以下 W0–W7 是内部依赖顺序，不是多个产品版本或用户逐项批准。
> 当前只创建 planning 材料。后续用户明确开始实现后才执行 start/worker/模型调用。

## 0. 实施者的第一条指令

在实际仓库读 AGENTS、PROJECT、DECISIONS 与当前 Trellis workflow；读取 implement.jsonl、prd.md、design.md、本文件及 research/evaluation-protocol.md。旧 research 的代码事实可参考，已被新规格否定的范围不得重新加入。

```bash
TASK=.trellis/tasks/09-06-s2-task-evolution
python3 .trellis/scripts/task.py validate "$TASK"
python3 .trellis/scripts/task.py start "$TASK"
python3 .trellis/scripts/task.py current --source
```

使用现有任务，不 create 同名任务。用户提供的本机目录需核验；若 CLI 已变化先读实际 help，不伪造运行。按 channel implement/check 流程协作，主会话负集成责任，不能因 worker done 就宣布项目完成。修改共享类型和 evaluator 的工作不要交给多个 worker 同时盲改。

## 1. 工作顺序与退出条件

```text
W0 基线/真实输入
 ├─ W1 失败反馈与场景/可选受控修补
 └─ W2 固定请求 + W3 共用判定/策略/正式消费
          ↓
W4 probe/完成进度/纯函数收录
          ↓
W5 三算子、队列、反馈、恢复、CLI
          ↓
W6 真实运行与同条件实验
          ↓
W7 独立检查、证据报告、交付
```

W2与W3允许小范围交叉集成；每次共同类型改动立即回归 TaskPack→S3。不得把所有文件写完才第一次真实运行。不在任一内部关口结束交付；也不在关口失败时无限加需求。

### W0：核实基线、资源与现有数字

**读/运行：** `git status`、当前分支/HEAD、pyproject/lock、experiments 中 S1/S2/S3 manifest/report、正式 Release/TaskPack readers。

1. 比较当前 HEAD 与规划基线 e3610af，识别用户改动。保护原 artifacts/cache，不 clean/reset --hard。
2. 原 S3 报告记录的是 c38e2a0d... 和具体 campaign；核对已跑通 1a6d342... 的关系。先列清代码/产物版本，不能用文档提交作为模型实际运行版本。
3. 在 reader 修改前，核验旧包并导出公开根 instruction、Host reset、Release引用和源hash；原始expected/Goal/trace不进入新提案/Acting视图。只读基线用于旧格式验证，不做自动兼容fallback。
4. 从原记录重算69/552/530/132等指标；成功轨迹均值3.04/3.10、P95 8/7需在同分母同分位数算法下解释，不任选有利版本。缺原始记录则标未重算。
5. 执行已有测试与一个真实既有Task的正式S3/冷读回归，记录当前能力而不是保证每次策略都成功。

**输出：** `baseline-report.json`、真实 `input-manifest.json`、公开种子快照、实际失败/外部阻塞清单。
**通过：** 输入身份真实且链路定位清楚。服务/凭据缺失不阻碍可独立完成的编码，但对应live不能标passed。

### W1：场景接入与修复可行性

**位置：** preparation_v3.py、diagnostic_scenarios.py、task_starts.py；必要的builder/conformance反馈。

1. 只读访问实际start schema和原始diagnostic reset；分清输入与report.reset投影，null/{}保留。
2. 实现有限候选盘点、两实例reset/reopen、实际配置生效和公开可发现性检查，产出StartOption及未检查项。
3. 原世界不同对象与不同reset分别记录，不要求全部环境必须支持新场景。
4. 给现有diagnostic错误补充实际observation、工具参数、reset/前缀、状态差异与日志引用，脱敏传到Builder；不新增发布检查类别。
5. 因确证缺陷/原Need内初始化缺口需要改actor时，实现design §11的受控修补入口：保留空目录保护，将已有工程复制到新author根，复用同一Builder迭代/检查内核，资格通过后发布新ID。无需修补时记录原因，不人为制造一次修补。

**输出：** `starts.json`、检查证据、按证据冻结的repair manifest（可空）、必要的新Release与回归。
**通过：** 选中配置确实生效，源包不变；失败任务不会自动触发S1重建，复杂度未进入S1 gate。

### W2：固定场景—目标请求贯穿已有S2

**位置：** task_draft.py/task_proposal.py、task_evolution.py、task_candidate.py、campaign调用端。

1. 定义FrozenIntent和SamplingRequest union、稳定请求ID，复用Draft终止格式。
2. 所有读取target_id、to_document、_task_draft_contract、_sampling_terminal、_validate_sampled_draft以及materialize_candidate的调用一起适配；不要只改顶层函数签名。
3. 分离coverage硬约束与共同有效性检查；fixed任务不再为了focus tool加读步骤。
4. reset只存在一个权威payload；未提供参数用sentinel，明确null不等于未传；双重来源冲突拒绝。
5. 模型首个请求前核对fresh起点；新Acting上下文无父摘要/预检/隐藏答案，返回题目必须不变。新增独立审查提供条款到实际证据映射，不返默认true。
6. 改题/改起点必须新请求全量重跑，不能修改旧包的reset并沿用gold。

**输出：** 从FrozenIntent进入现有materialize/filter/seal/load的自动路径及输入泄漏测试。
**通过：** 一条实际新需求能穿过正式消费边界；人工写题只算集成证据，不计自动算法效果。

### W3：有限验证修复、策略和产物适配

**位置：** task_goal.py、task_admission.py、public_agent.py、episodes/episode_runtime/episode_artifacts及source/batch调用者。

1. 实现FinalStateGoal及严格parser，保留完整初态/终态/答案/source和未解释修改保护。只有审查合格的纯结果修改可编译，过程任务不得无条件转换。
2. 提取一个共有来源+Goal判定helper；对同一健康trace在S2/probe/S3逐项比结果，保留S3post-reopen/null优先级。
3. Host显式注入default/efficient prompt并核对PolicySpec、请求、PublicEpisodeInput、capture摘要；from_route、_public_input、_capture、adapter调用链都覆盖。
4. 写`format-impact.md`表列实际变化的契约/预映像/consumer。需要改的格式完整升级，不需要的公共视图不盲升；旧包新旧语义不混用。
5. 正式seal后重新读磁盘包，进入既有S3和paired reader，不能将内存candidate旁路传入“演示版S3”。

**通过：** 等价公开路线在支持域通过，错对象/错答案/错状态/绕过程失败；合法不同ID等未支持情况明确隔离；冷读可重算相同判定。

### W4：测量实际工作，并执行明确语料选择

**位置：** task_complexity.py，复用公开capture和现有replay组件。

1. 对正式Good Task运行两次fresh efficient probe，所有成功/失败/typed defect保留，不更改准入次数。
2. 抽取/复用真实公开trace重放组件获取逐步状态；默认审计最多两条最短efficient成功路线，参考状态尽量复用。无公共来源不得填旧ID。
3. 实现design §8各指标：总长度、固定协议最短值、首次/稳定终态、答案证据时点、可确认的完成候选与尾部；null有明确含义。
4. 公开答案来源按当前trace的实体/字段/时点判断，不能拿gold字符串出现或参考seq代替。不能将Host补写final伪装成模型短解；本次不截断SFT。
5. 保存局部依赖节点/边和证据级别，机械可算与语义审查分列，不用LLM自报depth直接收录。
6. 实现纯函数select_task和四类分流，严格使用保存的facts；所有模式共用同一规则。新增短解只更新assessment/corpus，不改reward。

**通过：** 八步轨迹在第二步已完成全部要求时不算八步成果；第二步改状态但第六步才取得必要答案的轨迹不误裁；证据不足不标困难。

### W5：完整提案、反馈、队列与CLI

1. 同一提案器的prerequisite/discovery/outcome_extension模式全部接入，LLM选择合法start_id，不能任意生成世界。
2. 实现最多12根×3轮×每父2提案，每根下一轮最多1个后代，72提案上限；固定日程、根覆盖和有证据的增量优先。全部尝试有terminal。
3. 去重不以旧structure_id提前硬删同终态不同定位任务；精确重复、根家族和不确定同义分开。父子不跨heldout。
4. 短解/早完成/起点无效/验证争议使下一轮不同；no_feedback不得偷看这些指标决定前沿，终局仍使用相同收录函数。
5. 复用原子写入、Release-level并发，单任务因果串行；completed skip，正常policy失败不重跑；中断新实例恢复。
6. 实现design §12五个CLI形态及schema验证，run前preflight，compare复用相同内核，audit-export脱去组名/评分但保留语义核验所需证据。

**通过：** 配置能驱动完整pipeline，不是几段示例函数；不同worker顺序不改变已冻结逻辑日程；更改配置需新campaign。

### W6：真实运行与审稿可接受的证据

严格执行research/evaluation-protocol.md，不临时为达到quota改变selection。

主2×2比较固定环境/规则/验证/预算，四组全部使用相同后处理和筛选。选定小型no-feedback消融，最终独立探测与生产两次probe隔离。保存全部已准入任务和选中任务，不能只报告幸存长任务。

至少三个真实适用Release运行完整算法；观察六根家族、两环境成果等预声明目标。其结果有可能未达目标，应报告而非加新发布门槛。原/修补Release独立记录，模型/缺文件问题不得用合成fixture替换。

真实TaskPack磁盘重载，S3每任务配置的rollout全部落盘；同实例reopen无reset；复制声明依赖到新根再读。记录首次成功、修复次数、人类/实施AI介入与所有成本。

盲审必须声明reviewer究竟是人、独立模型还是项目实现者；没有人审不能写“专家标签精度”。独立审查发现具体真值错误时隔离相应包，修复版本后重新验证，不能只在表格中抹掉失败。

### W7：检查与最终交付

独立check读取代码、测试和报告，不只看作者总结。将R01–R10逐项映射到symbol、test、真实artifact。确认全套运行无占位/假结果、S1发布标准没有膨胀、支撑创新的对照不是循环论证。

输出实际命令、实现commit、所有产物ID、format-impact、evidence-index、completion报告。仅在完整工程/live条件有证据时按Trellis完成；效果可以inconclusive/not_improved，不能为了结束填improved。外部阻塞未解时保留恢复入口，不声称验收通过。

## 2. 行为测试矩阵

下列是具体反例，不是要求每环境生成专属压力测试。用现有可注入driver/fixture测试Framework行为；真实业务成果另用原生Release。保留原有全部回归。

| ID | 必测行为 |
|---|---|
| T01 | fixed请求题目实际进入模型且不能缩题；coverage原模式回归 |
| T02 | fixed不伪造target；Draft contract/terminal/materialize的请求身份一致 |
| T03 | 提案父信息、reset全文、预检/诊断trace、gold和阈值不进入Acting |
| T04 | null、{}、未提供分别处理；双reset来源冲突拒绝，无默认回退 |
| T05 | 首个请求前发现初态漂移即停；变化起点必须新ID新证据 |
| T06 | diagnostic.reset是输入、qualification.reset不是；旧seed导出不泄漏 |
| T07 | 稳定忽略配置、别名无变化、无关ID差异、关系不一致分别判定 |
| T08 | 预检读实际修改状态则证据失效；所有正式会话fresh |
| T09 | 原Draft/AnswerProjection复用，schema type-only；来源不足不伪造值 |
| T10 | 部分目标/未解释修改/多加答案字段不能靠审查同意放过 |
| T11 | FinalStateGoal不是无条件true；不变/错终态/错答案失败 |
| T12 | list/inspect及不同公开写路线到同一合法终点通过 |
| T13 | 过程要求不能编译绕过；动态ID/合法历史差异明确争议 |
| T14 | 同capture在S2/probe/S3的source+Goal一致；post-reopen异常优先null |
| T15 | 改验证语义有版本与reader回归，不能旧ID静默换义 |
| T16 | 实际prompt/PolicySpec/capture/request一致，默认不被效率角色污染 |
| T17 | driver不可复用；预算与SDK/外层重试不额外凑成功 |
| T18 | 五次可信语义准入/2-of-5边界，1/5不发布、2/5不提前停止 |
| T19 | 两次eff失败为undetermined，非第六七次准入、非困难证明 |
| T20 | 已知正确2步解即basic，原Episode仍成功；8步参考不能覆盖短解 |
| T21 | 逐步audit replay观察/终态不一致标audit defect，不更改原记录 |
| T22 | 第2步state已到、第6步答案才可得，不裁为2；答案早现状态未到同理 |
| T23 | 瞬时终态后破坏再恢复区分first/stable；必要过程无法判定则null |
| T24 | 错对象同值/gold子串/旧版本证据不能建立k_answer_supported |
| T25 | 不给早期前缀补reference final，不生成伪SFT短样本 |
| T26 | 实体/字段/时间来源边和独立重复区分，三节点不是三条边 |
| T27 | select_task纯函数同输入同输出；dispute优先、unknown不默认multistep |
| T28 | 同任务新assessment/短解只更新Corpus，不改Task truth/reward |
| T29 | O1早期工作真实存在、前置已满足、先破坏再修复区分 |
| T30 | O2唯一范围、分页不全、同义替换、父ID泄漏正反例 |
| T31 | O3相关结果与无关拼接区分，未执行条件分支不声称验证 |
| T32 | direct/discovery、不同reset不被粗结构键全合并；改写/seed不新增根 |
| T33 | 前沿/轮数/提案/起点/审计预算有界，正常失败resume不重跑 |
| T34 | 固定schedule不受worker完成顺序影响，prepared/state_events不共享污染 |
| T35 | 中断新实例恢复、completed跳过、配置变化不续写原campaign |
| T36 | no_feedback前沿/提案不可见probe/进度结果，终局仍同筛选器 |
| T37 | 所有组共用支持域/规则/预算；最终holdout结果不可反向调参 |
| T38 | 封包后磁盘重载进正式S3；probe/admission不冒充S3训练 |
| T39 | 密封Task不依赖可变scene菜单，迁移依赖/公共投影/reward一致 |
| T40 | 篡改/缺文件/缺服务正确失败，不mock替代真实验收 |
| T41 | 失败反馈保留实际observation、参数、前缀及异常原因并脱敏 |
| T42 | 原Builder空目录保护保留，受控repair不改源Release/cache/Need |
| T43 | repair共用loop/资格/发布，no-op反馈停滞与基础设施异常准确归因 |
| T44 | 任务短/未知依赖/低产绝不触发S1发布拒绝或无限修环境 |
| T45 | 同分母统一分位数/归根统计，失败/审计/修补费用不遗漏 |
| T46 | 盲审导出无组名/选题分数，标注缺失不编造人审精度 |
| T47 | prefix_only/final_hit等代理指标不得输出全局最少步数证书 |
| T48 | run/compare/verify/audit-export真实参数解析，报告逐项映射完成与未完成 |

## 3. 运行与配置

先按当前pyproject/lock执行并记录：

```bash
uv sync --frozen --group dev
uv run ruff check src tests scripts
uv run mypy src
uv run pytest
python3 .trellis/scripts/task.py validate .trellis/tasks/09-06-s2-task-evolution
```

命令若已有基线问题，单独记录并解释；不关规则或改测试制造绿色。实现后将新CLI的CONFIG/ROOT替换成实际确认的文件路径，报告保存完整命令、返回码和日志。

配置模板见config.example.json；模板中的null输入不是有效真实配置。run必须在开始付费调用前拒绝未解析路径/模型/密钥/非法预算，生成resolved-config后冻结。预估的是最大逻辑运行/请求数，不编造准确费用或执行时长。

新模块的函数至少提供以下可测试边界（名字可随现有类型合理调整，职责不可缺）：

```text
collect_start_options / check_start / resolve_start
propose_intent / freeze_intent
sample_task_draft(SamplingRequest) / materialize_candidate(SamplingRequest)
evaluate_public_completion
run_efficiency_probes / replay_for_assessment / assess_completion_progress
select_task(assessment, policy)                 # 无外部副作用
select_frontier(records, mode, budget)        # 固定日程与可测输入
run_evolution_campaign / verify_campaign / compare_campaigns
export_blind_audit / read_audit_annotations
repair_released_actor                        # 独立、受控、条件调用
```

## 4. 故障归因和停止规则

| 情况 | 行为 |
|---|---|
| 任意schema/contract在实现者修改后不一致 | 修代码及对应consumer，重跑受影响测试，不要求用户接线 |
| 固定题目没完成、短解、重复 | 终结该语义尝试，保存结果，不触发Builder |
| 来源/终态差异含合法解争议 | 隔离候选/版本，形成最小事实证据，不能当高难 |
| 已有Need规则或reset确证缺陷 | 进入独立修补清单和正常发布，不无限扩大 |
| Provider/网络/锁定依赖/Host错误 | 保留原异常，按责任修复/有限重试，不随意改业务逻辑 |
| 原产物/凭据确实不可访问 | 已可做代码继续，live项明确blocked并留恢复入口 |
| 全部样本被新筛选器拒绝 | 报告低产/阈值与支持域问题，不能直接标improved或无限采样 |
| 同预算强基线同样好而更便宜 | 保留事实，降低复杂搜索贡献主张，不为创新名义掩盖 |

## 5. 最终交付清单与给AI的任务口令

交付：源代码/测试、同步后的实际产品规范、format-impact、真实命令、完整valid/selected Corpus、S3产物与冷读、四组比较和消融、盲审包/真实标注、REPORT与completion.json、evidence-index。工程日志记录人工/实施AI干预，不伪造个人贡献或专家review。

completion.json包含R01–R10→code/test/live映射、输入/策略/verifier/选择协议ID、全部阶段计数、成本、完成状态及外部阻塞。effect_status由独立证据决定，不能用平均tool calls增加直接填improved。

可直接给实施AI：

```text
启动并完整实现现有Trellis任务 .trellis/tasks/09-06-s2-task-evolution。
读取当前prd/design/implement、JSONL和evaluation-protocol；不要恢复旧大范围规格。
保护指定分支已有修改和历史产物；按W0–W7内部顺序完成全部R01–R10。
保持原S1发布条件，不新增逐环境/逐任务压力测试或复杂度发布门槛。
完成场景—目标采样、三算子、统一判定、真实probe/完成进度、语料选择、
有界反馈队列、正式S3与冷读、同预算同筛选器对照和诚实报告。
不要在单测、一个canary、一个算子或中间提交后停止。
遇到自己引入的代码/接口问题修复后继续；外部资源阻塞明确报告，
不能用mock/假数据/无限重试冒充完整验收或正向效果。
```
