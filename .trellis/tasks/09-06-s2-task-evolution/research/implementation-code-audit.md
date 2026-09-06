# 实施接入审查：当前源码事实与要补的接口

2026-09-06；固定基线 `e3610afb00f3383db14cbfac123da5c2edf8d72d`。这是静态代码审查，不是新功能或原生环境已实测的声明。

## 1. 代码依据

下列文件均在指定分支读取，引用为符号，不给以后可能漂移的行号。实施前先检查HEAD差异。

| 文件/符号 | 已有事实 | 本次落实 |
|---|---|---|
| task_proposal.py::sample_task_draft | target必须SamplingTarget；已接reset_start；先执行后返回Draft | 适配小union与fixed public input，完整调用链而非只加Prompt |
| task_proposal.py::_SAMPLING_SCHEMA | status/instruction/goal_json/answer_json的已有终止方式 | 不新增done协议或Extractor |
| task_proposal.py::TaskSamplingEvidence | 包含target ID/reset/before/after/public trace/schema | 复用并核对fixed请求来源，不混入assessment |
| task_candidate.py::CandidateTask | reset_start已进to_document与candidate_id | 不重建初始化身份 |
| task_candidate.py::materialize_candidate | 逐步真实replay/read_state；保存mutation标记；拒绝目标外修改 | 复用/提取审计replay取逐步证据；保留构造保护 |
| scripts/run_s2_task_campaign.py::_run_attempt | 未传reset_start；按structure_id在filter前排重 | 显式选择参数；固定意图不可被粗结构键一律吞掉 |
| task_goal.py::evaluate_goal/_atom_matches | reset/before/after/answer精确比较，同时匹配工具与参数 | 最小FinalStateGoal只解除受支持任务的路径绑定，不能解决任意多终态 |
| task_admission.py::TaskFilterEvidence/PolicyFilterRun | 固定5次/2通过；有argument_origins和policy_failure_codes | 复用准入，不把效率probe变成更多补考 |
| episode_runtime_v2.py::run_task_episode | reset(candidate.reset_start)，同实例重开后调用Goal | 保留生命周期，补组合source判定，与reader保持一致 |
| public_agent.py::ResponsesPolicyDriver.from_route | 创建的PolicySpec固定默认prompt digest | 参数贯穿Host，不能只换模型请求文字 |
| public_agent.py::_public_input/_capture/start | public input使用默认文字，driver校验实际digest | actual input/request/capture/spec一起适配；默认回归 |
| public_agent.py::ResponsesPolicyDriver.start | SDK max_retries=2；sampler为0 | 记录真实retry差异，不混作额外语义run或零成本 |
| preparation_v3.py::OpenPreparedReleaseV3 | 已有受保护_read_state与内置start schema | 小Host-only访问器，不暴露私有release全部对象 |
| diagnostic_scenarios.py::DiagnosticScenario | reset是参数、steps是环境诊断 | 提取起点，不抄任务/答案/流程 |
| environment_conformance_v3.py::_qualification_evidence | report.reset是观察/初态投影 | 不将其作为reset配置 |
| environment_conformance_v3.py::_validate_diagnostic_step | mismatch详情不足以完整呈现实际工具错误 | 补实际observation/参数/前缀引用，不加验收类别 |
| builder.py::prepare_builder_workspace | 非空目录拒绝workspace_not_empty | 不能复制旧工程后直接调用旧run_builder；保留保护，增加受控repair准备 |
| builder.py::run_builder/_feedback | 同thread有限修复；默认4外层轮；同失败digest停滞 | 共用loop，改善事实反馈，别靠无关改动或无限重试 |
| generation_v3.py::_semantic_acceptance_check | 返回失败可进反馈，直接异常走stage失败 | 依责任保留异常，不一律要求Builder改业务 |

## 2. 尚未确认的事实

没有在本会话读取本机20个原生Release、69包和552原Episode，也没有本机模型凭据。不能声称所有场景都支持非默认reset、所有规则都生效、全部新接口能跑通，或新算法已有提升。

原报告使用c38e2a0d...的source commit；已跑通分支还出现1a6d342...等标记。实施必须核对实际关系和环境版本，不能把规划提交等同于运行版本。

## 3. 不再允许的实现误解

- “复用S1修补”不是已经有resume-existing入口；必须做受控workspace准备而非删除空目录保护。
- 新增FinalStateGoal不等于解决动态ID/历史差异；未知/争议必须留在报告分母。
- 首次终态命中不等于答案充分，也不等于模型在那个时刻实际成功结束。
- 审计replay/预检/Host状态读不进入policy tool count。
- runtime判定加来源检查，cold reader也要用同一版本，不能只改内存逻辑。
- 任务短、多个agent没找到短解、场景不适用都不是S1发布失败，更不是加压力挑战的理由。

## 4. 配置模板的明确语义

config.example.json是待实现的接口样例，不是当前可以执行的运行配置。`plan_only_template=true`、null路径/model或空release_ids必须被run拒绝；实施者依据W0的实际配置生成resolved文件，不凭空猜路径或模型。

generation_route供提案/固定采样/只读审查复用模型路由但使用不同上下文；solver_route供标准/效率/S3复用。凭据只来自环境，base_url_env按名称解析为实际URL。heldout_model_route为null时不做跨模型声明。

repairs.requests为空表示不自动修任何环境；有确证缺口时按当前授权任务在大批S2前形成有证据、有限的repair清单。语义修补请求上限与Builder内部外层轮数是两层不同预算；不叠加无限重试。

C0–C3对应evaluation-protocol表；feedback消融使用另外冻结的、配对24提案/组子实验，不能拿72提案主结果与24提案F0直接混比。全部花费分别记账。

新字段只有实际被程序校验/执行后才可在resolved-config中标生效。模板不规定未支持的token/tool硬上限。日志中的费用未知不能填0。
