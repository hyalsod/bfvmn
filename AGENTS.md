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

## 签名要求

- 每次提交必须使用 GPG 签名（优先使用智能卡密钥），贡献者使用各自的 GPG 密钥
- 禁止使用 `--no-gpg-sign`、`-c commit.gpgsign=false` 等方式绕过签名
- 提交前确认 `git config commit.gpgsign` 与 `git config user.signingkey` 已正确配置
- 提交后可用 `git log -1 --show-signature` 检查签名状态
