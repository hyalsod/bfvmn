# Agent 约定

## Git 提交规范

所有提交统一使用 Conventional Commits 格式：

```
<type>(<scope>): <subject>
```

- `type`：`feat`、`fix`、`docs`、`refactor`、`perf`、`test`、`build`、`ci`、`chore`、`revert`
- `scope`：可选但建议填写，如 `bfr`、`bfc`、`stage0`、`stage1`、`stage2`、`https`、`syscalls`、`heatmap`、`explain`、`docs`、`tests`、`examples`
- `subject`：英文、祈使句、小写开头、不加句号，尽量不超过 72 个字符
- 一个提交只包含一个逻辑变更；需要说明动机或影响时写在正文中
- 破坏性变更在 `type` 后加 `!`，或在页脚写 `BREAKING CHANGE:`

示例：

```
feat(bfr): add AOT cache compression
fix(https): separate response body from debug output
docs(bfr): document execution backends and cache
```

## Release 发布规范

- Release 通过 GitHub REST API 发布，仓库为 `hyalsod/bfvmn`，访问令牌保存在仓库根目录的 `.github-release.token`。
- `.github-release.token` 已加入 `.gitignore`，禁止提交、打印、复制到文档或写入日志；命令中通过读取文件或环境变量引用，不把令牌放进命令行参数。
- 发布前确认目标提交已推送，并重新构建、验证发布包（至少解压后运行 `md5.bfc` 示例）。
- 创建 release 使用 `POST https://api.github.com/repos/hyalsod/bfvmn/releases`，请求头包含 `Authorization: Bearer <token>`、`Accept: application/vnd.github+json` 和 `X-GitHub-Api-Version: 2022-11-28`，请求体提供 `tag_name`、`target_commitish`、`name`、`body` 与 `draft`/`prerelease`。
- 上传发布资产使用 `POST https://uploads.github.com/repos/hyalsod/bfvmn/releases/{release_id}/assets?name=<filename>`，请求体为文件内容；重复上传同名资产前先删除旧资产。
- GitHub release 说明必须同时包含英文和中文，英文在上、中文在下；两种语言都说明包内文件、运行命令、依赖和限制。
- 发布包内说明文档按 `NAME.md` / `NAME.zh.md` 配对，不合并成单文件。
- 发布后通过 API 或页面检查 release 的标签、说明和资产列表，确认文件名与大小正确。

示例（令牌只从文件读入，不输出）：

```bash
TOKEN=$(cat .github-release.token)
curl -sS -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/vnd.github+json" \
  -H "X-GitHub-Api-Version: 2022-11-28" \
  https://api.github.com/repos/hyalsod/bfvmn/releases \
  -d '{"tag_name":"v0.1.0","name":"bfvmn v0.1.0","body":"...","draft":false,"prerelease":false}'
```

## 签名要求

- 每次提交必须使用 GPG 签名（优先使用智能卡密钥），贡献者使用各自的 GPG 密钥
- 禁止使用 `--no-gpg-sign`、`-c commit.gpgsign=false` 等方式绕过签名
- 提交前确认 `git config commit.gpgsign` 与 `git config user.signingkey` 已正确配置
- 提交后可用 `git log -1 --show-signature` 检查签名状态

## 注释与文档

### 语言与配对

- 代码注释与 docstring 默认使用英文。
- Markdown 文档以英文为主版本 `NAME.md`，中文翻译为 `NAME.zh.md`；本文件 `AGENTS.md` 是仓库协作约定，保持中文，不参与配对。
- 每个 Markdown 文档顶部提供语言切换链接：英文版写 `[简体中文](NAME.zh.md)`，中文版写 `[English](NAME.md)`。
- 文档内引用其他文档时链接到同语言版本；引用代码文件时链接到仓库内相对路径。

### 写作风格

- 语言平实、清楚、完整；简洁不等于压缩成只剩条目。每个文档先说明主题和背景，表格前后给出必要解释，重要机制配一个小例子、命令或输出示例，让第一次读的人能顺着读下来。
- 不使用宣传性、感叹式或对话式措辞，不使用 emoji。
- 只描述当前代码，不写项目历史或迭代过程，也不写“此前 / 后来 / 旧版本”之类的内容。为了解释当前设计而做的方案对比可以保留，但只比较设计本身；代码中实际存在的兼容逻辑可以描述该逻辑本身。
- 详细程度和严谨性与代码对齐：选项名、默认值、文件格式、覆盖范围、输出示例必须与当前实现核对；无法从代码确认的数字不要写。
- 说明“做什么、为什么、有什么约束”，不复述代码本身。
- 文档之间避免大段重复，各自负责一个主题：
  - `README.md`：总览、用法、目录结构、文档索引
  - `DESIGN.md`：stage 划分、内存模型、编译策略
  - `REPRESENTATION.md`：4×8bit 字节通道的表示选择
  - `LOWERING.md`：stage1 → stage0 polyfill 的布局、代价与覆盖率
  - `LIMITATIONS.md`：已实现与未实现清单
  - `FINDINGS.md`：性能实测与测量方法
  - `STATUS.md`：测试覆盖与复现入口
  - `SYSCALLS.md`：Linux RV32 系统调用支持范围与 BFSC2 协议
  - `examples/README.md`：示例程序说明
  - `stage0/bfr/README.md`：`bfr` 的选项、后端、缓存、热力图
  - `stage1/SPEC.md`：stage1 语言规范
  - `stage1/README.md`：stage1 目录说明
  - `stage2/README_rvasm.md`：汇编器手册

### 代码注释

- 注释以“读者不看外部文档也能理解这个文件”为准：说明意图、不变量、边界条件、非显然的算法步骤、数据布局和副作用。
- 模块级 docstring 写职责、输入输出、关键布局或约定，通常 10–25 行，可以带一个简短的使用示例或布局示意图。
- 关键函数、宏和常量写清语义、参数含义、谁被修改、谁被清零；只在显而易见的赋值或循环上省略注释。
- 不写大段推导、性能表格、历史记录或变更说明；这些内容放在独立文档中，代码里保留结论和指向文档的链接。
- 不保留被注释掉的代码。
- 用户可见的报错与 CLI 文本不属于注释，保持原有语言和措辞，除非任务明确要求修改。

### 同步更新

- 改动行为、选项、格式或覆盖范围时，在同一次变更中更新英文文档与对应中文翻译。
- 修改文档后检查语言切换链接、相对路径和代码引用是否仍然有效。
