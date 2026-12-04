# GXP 低代码受控编辑

编辑已有未发布动作草稿：原生画布生成、独立复验、完整候选 C# 编译、逐实际 SQL 人工审批和保存后核对。支持同一插件选择全量、增量或自动模式；默认全量。同一草稿的元件、JS、C# 修改合并为一条主记录更新，只审批一次；额外实际 SQL 分别审批。

要撤回最后一次 Write 保存，明确启用技能并说“回滚动作 `<业务编号或 RefId>` 的最后一次草稿修改”。工具自动定位已核验的保存及备份，在独立审批窗口中核对后，只需点击一次 **“确认并回滚草稿”**。当前草稿或关联已被后续修改时会阻断，不覆盖新改动。回滚只恢复草稿，人工检查并发布后才影响运行。详见[草稿回滚](skills/gxp-lowcode-edit/references/session-workflows.md#last-save-draft-rollback)。

已有编排遵循最小必要原则：优先原位局部修改，尽可能保留节点、分支和顺序；完成本次需求所需的关联及上下游调整一并处理并解释原因，不擅自整理未请求部分，不设节点数量或改动比例限额。按实际改动选择生成方式，尽可能保留未涉及组，增删改移足迹仅作说明。简单 LINQ 可以保留，长集合链、嵌套业务计算和大块表达式阻断审批。验证保存完成后列出实际需要手动发布的动作名称、编号及所属表单或公共动作。

多个动作可先批量生成修改，再统一打开审批窗口。勾选动作或全选，核对完整 SQL、参数和目标后批量批准，再单独确认批量保存。动作逐个独立保存；失败或保存结果未核实就停止后续执行，已保存的动作保留。

逐条审批点击“批准”即完成审批，自动显示下一条，无重复确认弹窗。保存只确认一次，共享账户提示合并在同一窗口；双击批准不会误批下一条。

Codex 插件当前只注册动作编排 MCP 与 `$gxp-lowcode-edit` 技能。表单适配器源码和技能资料仍保留在仓库，但平台草稿读写、并发与关联保存协议未核实，故不随当前 Codex 安装包提供。

## 文档入口

| 要做什么 | 阅读位置 |
| --- | --- |
| 开发、调试、验证和交付 | [主要开发文档](DEVELOPMENT.md)，开发流程统一在此维护 |
| 启用编辑、定位草稿、规划和审批 | [编辑技能](skills/gxp-lowcode-edit/SKILL.md) |
| 查某类操作、原值守卫或参数路径 | [操作契约](skills/gxp-lowcode-edit/references/patch-schema.md)和[目标定位](skills/gxp-lowcode-edit/references/targeting-and-source.md) |
| 固定需求、场景和业务验收 | [业务复核](skills/gxp-lowcode-edit/references/business-review.md) |
| 生成便于排查和维护的编排 | [真实变量、条件变量和子动作](skills/gxp-lowcode-edit/references/readability.md) |
| 回滚最后一次草稿保存，或处理审批、恢复、取消及多动作队列 | [会话流程](skills/gxp-lowcode-edit/references/session-workflows.md)，只读对应分支 |
| 选择全量、增量或自动生成 | [生成模式](docs/incremental-generation.md) |
| 查看或修改本机数据库设置 | [统一设置](skills/gxp-lowcode-edit/references/database-settings.md) |
| 查专题参考、优化交付及历史测量 | [资料索引](docs/README.md) |

当前版本以 [.codex-plugin/plugin.json](.codex-plugin/plugin.json) 为准。源码开发和维护统一从 [DEVELOPMENT.md](DEVELOPMENT.md) 开始。

规划按 2 MiB 体积控制操作清单，不再限制 100 项；可用 `append_to_plan_id` 继续追加到最新计划，最终统一审批。新分组和节点的别名也可用于需求、断言和场景。候选内容、编译器及引用未变化时，审批复用已有生成和编译结果。

## 最短使用流程

1. 首次业务编辑明确调用 `$gxp-lowcode-edit`，提供已有动作 code / RefId、修改要求及需要保留的行为。同一已授权对话和草稿可继续，不重复启用。普通只读排查和“按方案继续”本身不激活编辑。
2. 定位节点，按需精读字段，从原始要求固定验收期望；一次规划同一草稿的已确认修改。Look 和 `handoff_ref` 都是可选证据来源。
3. 计划及复核通过后打开正式本机审批窗口，由用户核对实际 SQL 并确认执行。完成保存核对及会话释放后，再人工检查画布、发布并验证运行结果。

详细门禁以[技能入口](skills/gxp-lowcode-edit/SKILL.md)和[安全契约](skills/gxp-lowcode-edit/references/safety-contract.md)为准。

## 大配置按需读取

MCP 默认返回摘要；**全量生成是生成模式，摘要是响应格式**。`begin_edit_session` 和 `inspect_edit_context` 默认 `response_detail="summary"`；后者可用 `parameter_paths` 聚焦字段。显式 `include_context` 继续按旧语义优先处理。

优先使用服务端签名的 `guard_ref` 绑定基线旧值，避免把长配置再传回模型；它与 `expected_old_value` 二选一。需要精确内容时用 `read_edit_value`：预算按 UTF-8 字节计算，默认 16 KiB、最大 64 KiB，偏移按 Unicode 码点计算。依赖同批中间结果的旧值继续使用完整格式。细节见[目标定位](skills/gxp-lowcode-edit/references/targeting-and-source.md)和[操作契约](skills/gxp-lowcode-edit/references/patch-schema.md)。

`read_plan_review` 默认返回摘要，可按单项字段续读；完整配置和审批证据仍保留在服务端。只读取当前判断需要的字段，不自动遍历全部页。

## 数据库设置

在任一插件目录运行 `python scripts/database_settings.py`（macOS/Linux 可用 `python3`）打开 Look/Write 共用窗口。地址、端口、库名统一管理，各自账户和编译器等专属设置保留；密码隐藏输入到操作系统凭据库。用户也可明确指定非敏感字段，由 `database_settings` 测试后保存；这个本机入口无需启用编辑技能或创建会话。旧编辑流程未结束时阻止切换，测试失败保留原配置。

Codex 插件注册一个编排 MCP，提供 32 个工具。`rollback_last_write` 按精确动作定位最后一次已核验的非队列 Write 保存并打开草稿回滚审批。`prepare_write_batch` 将同一队列的多个编排计划准备完成后统一打开审批。`find_edit_nodes` 从编排会话备份中分页查找分组和节点，`inspect_edit_context` 默认返回参数摘要及绑定原值的 `guard_ref`，`read_edit_value` 按需分页读取精确值。`read_plan_review` 默认返回证据摘要，可继续读取指定字段；完整证据仍保留在计划和审批工件。`record_graph_review` 记录已核对、拒绝、待发布等复核进度，均不写业务数据。`database_settings` 只处理用户明确要求的本机设置，不授予业务编辑或审批权限。

源码维护不会自动安装或更新已运行插件、重启 Codex、保存或发布业务草稿。

指定对话的慢点与本轮体量优化见[性能复核](docs/thread-performance-2026-11-06.md)。可用 `python scripts/profile_codex_thread.py <明确指定的JSONL> --output output/thread-profile.json` 生成不含正文的统计；计时不能把模型、网络和人工等待混算为编辑器耗时。
