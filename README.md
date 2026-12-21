# RSI CLI

RSI is a command-line toolkit for ticket workflows, isolated development lanes, and verification routing. It requires Python 3.11 or newer and PyYAML. Online ticket commands also require an authenticated `lark-cli` user.

The CLI has three primary entry points:

- `issue` creates, queries, validates, and comments on Bitable tickets.
- `workspace` prepares isolated Git worktrees and IFB directories.
- `verify` routes verification decisions and invokes Base regression checks.

Run `bin/rsi` directly or install the package from `pyproject.toml`.

## Configuration

No internal project, table, or machine paths are built into the package. Configure the relevant environment variables before using online ticket or workspace commands:

| Variable | Purpose |
| --- | --- |
| `RSI_PROJECT_ROOT` | Project root. Defaults to the current directory. |
| `RSI_WORKTREES_ROOT` | Root containing Base, stage, and lane worktrees. |
| `RSI_TOOLS_DIR` | Relative path to shared tools. Defaults to `rsi/tools`. |
| `RSI_LEGACY_LANES` | Optional archive of older lane metadata for Recall. |
| `RSI_FEISHU_BASE_TOKEN` | Bitable app token used by online ticket commands. |
| `RSI_FEISHU_ISSUES_TABLE` | Bitable issue table identifier. |
| `RSI_FEISHU_EVENTS_TABLE` | Bitable activity table identifier. |

See `.env.example` for a starting point. Offline template rendering and structure checks do not require any of these values.

## 工作流

    rsi issue check
    rsi issue template --list
    rsi issue template Performance --stage Prefill --category 算子优化 > draft.md
    rsi issue recall 'Indexer TopK' --stage prefill --repo adapter-das --repo vllm-hcu
    rsi issue validate --file draft.md
    rsi issue create --id TRA-N --file draft.md --term Indexer --term TopK --reason '说明与历史方案的差异' --dry-run

Replace `TRA-N` with an allocated ticket identifier. Preserve the six headings and required fields in the fifth section. `validate` checks structure only and does not verify experimental evidence. Templates live in `rsi_cli/issue/templates/`.

### 标题规则

- Performance 使用三层标题，例如 `[Performance][Prefill][算子优化] 优化长上下文 Indexer TopK 性能`。推理阶段和优化大类各选一项，运行 `rsi issue template Performance --help` 查看选项。省略时生成待填项；新建或替换正文时必须填完整。
- 其他七种类型维持 `[类型][阶段或模块] 目标`。配置见 `rsi_cli/issue/templates/types.yaml`。
- 按编号只读校验兼容历史双层 Performance 标题和旧验收清单，会提示缺少大类，不自动改写。新旧标题仅差优化大类时，Recall 和建单查重视为同一标题。

## 读写边界

- 所有命令支持 --json，写操作默认只输出预览；获得授权后，原命令去掉 --dry-run，追加 --apply PREVIEW_KEY（用预览返回的 preview_key 替换）。参数或表版本发生变化须重新预览。预览键用于防误操作，不是身份授权。使用当前 lark-cli 用户的权限；--actor 仅记录执行者，不冒充系统创建人。
- 写前只读查表，默认 Recall 查标题、动态与历史 Lane。--repo 加 --stage 显式选择代码仓；仅 --public-topic 查询白名单公共关键词。快照不完整（含超过单页上限）停止，不把失败当成无匹配。检索内容仅供参考。
- 工单号和同标题防重；同一用户本地提交串行化，飞书不提供跨主机原子查重。多人协作需统一分配编号。写超时先查远端，不自动重试。动态按完整内容去重，有意重复用不同 --request-id。
- 状态沿用 Backlog、Todo、In Progress、Done、Canceled，不新建列和选项。人工评审后在飞书设置 Done。待确认、阻塞和评审用动态记录；不自动改变状态或唤醒 Agent。父子写父工单字段，其他关联是追加式动态。history 读取工单动态，并非飞书字段修改审计。

## 常用接口（写入示例均为预览）

    rsi issue list --status 'In Progress'
    rsi issue show TRA-1
    rsi issue status TRA-1 --set Todo
    rsi issue assign TRA-1 --to feat-example
    rsi issue update TRA-1 --priority High
    rsi issue link TRA-1 TRA-2 --relation parent
    rsi issue comment TRA-1 --body 'Progress update' --actor example
    rsi issue ask TRA-1 --body 'Question for the owner' --actor example
    rsi issue history TRA-1 --json
    rsi issue answer TRA-1 --question recExample --body 'Answer' --actor owner
    rsi issue report TRA-1 --file report.json --actor example

report 示例：{"result":"progress","summary":"已完成基线核对"}。result 还可填 blocked、pass、fail、review；后三者须包含文本字段 baseline、candidate、run_id 和 evidence。报告不构成批准。

## 工作区

    rsi workspace create prefill TRA-1 --dry-run
    rsi workspace create prefill TRA-1 --kernel lightop --apply
    rsi workspace list
    rsi workspace init-ifb prefill TRA-1 --dry-run

`create` creates independent worktrees for the configured stage repositories on `rsi/<p|d>-<lane>` branches. Kernel repositories can be added with `--kernel`. Shared tools are resolved through `RSI_TOOLS_DIR`.

create 和 init-ifb 默认预览，传 --apply 后才写入。init-ifb 仅从阶段模板复制独立脚本和配置，Prefill 调优库通过软链接复用。目标已存在时拒绝覆盖，失败时保留现场。可通过 --root 指定其他 worktrees_rsi 根目录。

## 验证

    rsi verify route --file ticket.json
    rsi verify base p --dry-run
    rsi verify base d --check
    rsi verify base pd --check --profile

route 接收规范化 JSON（参见 tests/test_routing.py），只返回建议动作。Base 测试由 worktrees_rsi/rsi/tools/test_run_docker/test.sh 负责，默认预览。--check 只检查本地脚本。实际运行需要宿主机配置和明确的 --run 容器名，将重启该容器。结果写入 base/workspace/verification/test_run_docker/<批次>/，详见工具目录 README.md。

## 离线测试

    python3.11 -B -m unittest discover -s tests -q

## 建单前 Recall（高级复核）


先用一句话写清要改变的指标或行为、触发条件和不允许的回归。不要用候选实现替代问题定义。根据用户描述选阶段、稳定问题键、技术关键词和相关仓库。不要根据飞书项目名猜 P/D。无法判断方向时先澄清。

Run advanced Recall from the package source directory. Online search uses the current `lark-cli` user and the configured issue and activity tables. Python 3.11, Git, and `lark-cli` are required. Community lookup also requires `gh`.

```bash
python3.11 -B -m rsi_cli.issue.recall --stage prefill \
  --title '[Performance][Prefill][算子优化] 优化长上下文 Indexer TopK 性能' \
  --problem-key prefill.indexer.wide_topk --term Indexer --term TopK \
  --repo adapter-das --repo vllm-hcu --repo kernels/lightop --public-topic topk
```

- `--repo` and `--stage` limit source lookup to explicitly selected repositories.
- `--parent` and `--replay` refer to caller-provided ticket identifiers. Do not use `--replay` for a real duplicate check.
- `--public-topic` sends only fixed public keywords to GitHub. Internal titles, paths, and logs must not be forwarded.
- An incomplete snapshot stops Recall. No match is not proof that no implementation exists.

## 复核与分流

脚本输出 JSON。退出码 2 表示没有可采用的决策，读取 action；无合法 JSON 同样停止。retry_recall 先修复失败源或截断；review_reuse / review_gap 进入证据复核。打开相关工单动态、RESULT.md 和实现，核对版本、硬件、负载、已知失败边界。相似不等于重复。证据不足时不要强行选择 explore。

决定后用相同参数重跑，加 --key 上次返回的摘要、--decision、--reason 和 --source。reason 写已有方案的适用性、失败条件及本次增量。source 仅用检索返回的工单编号、Lane 路径、仓库名或公开链接。refresh_decision 须重审最新快照，check_source 须核对引用。

| 决策 | 下一步 |
| --- | --- |
| duplicate | 引用同目标旧工单，不开新单。必须引用命中的工单号。 |
| reuse | 已有实现可直接验证，准备验证草稿。 |
| extend | 对已知不足做增量改进，准备差异草稿。 |
| explore | 无可用方案，解释检索范围及排除依据。可省略 source。 |

以“已有工作 / 可复用资产 / 未解决问题 / 决策与证据”汇报。需起草时按 rsi issue template Performance 六节组织，历史依据进第 2、6 节，本次增量进第 4 节。退出码 0 也只是复用建议，不授权任何写入。真正建单前复查是否已有同单，另按用户授权与 lark-base 规范处理。已建单的开发验收交给独立的 rsi verify route，不把预检当作验收证据。
