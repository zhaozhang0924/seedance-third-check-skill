# 一键接入提示词

把下面代码块里的整段文字复制给你的 AI 助手。只想安装时保留最后一句；想立即检查余额时，把最后一句改成“安装后先做余额预查，不发起生成任务”。

```text
请帮我安装 Seedance 2.5 第三方验收 Skill：
https://github.com/zhaozhang0924/seedance-third-check-skill

这个 Skill 能检查第三方接口的余额和预算，分档验证 Seedance 2.5 的生成接口，实时输出脱敏日志，最后生成中文 Seedance 2.5 PDF 验收报告。

按以下方式接入：

1. 检查是否已经有 seedance-third-check Skill 或对应的本地克隆。能复用就复用；如果已有同名 Skill、不同来源或未提交修改，不要覆盖，也不要强制更新。先说明现状。
2. 检查 Git 和 Python 3.9+。在 macOS/Linux 的 Claude Code 环境中，如果还没有克隆且目标路径都未被占用，执行：

   git clone https://github.com/zhaozhang0924/seedance-third-check-skill.git "$HOME/seedance-third-check-skill"
   mkdir -p "$HOME/.claude/skills"
   ln -s "$HOME/seedance-third-check-skill" "$HOME/.claude/skills/seedance-third-check"

   如果依赖缺失、链接路径已存在，或宿主不是 Claude Code，不要照搬命令。其他支持 Skill 的助手，按宿主规则安装整个技能目录，保留 SKILL.md、scripts/ 和 examples/ 的相对位置。若宿主不支持 Skill，保留本地克隆并通过 python3 scripts/check.py 使用。PDF 需要本机 Chrome 或 Chromium；没有浏览器也可以安装，报告可先输出 HTML。
3. 读取本地 SKILL.md 和 README.md，检查 scripts/check.py --help 是否可运行，然后告诉我技能路径、安装是否成功、当前会话是否需要重新加载技能。安装检查不要请求第三方 API，不需要 Key，不产生费用。
4. 如果我明确要求继续验收，先向我确认 API Base URL、模型 ID、积分单位、兑换比例和已知余额接口。没有通用的 Seedance 余额接口，不要猜接口路径。不要让我把 API Key 发在聊天里；用本机终端的 --prompt-key 隐藏输入，或由我通过 SEEDANCE_API_KEY 注入。先跑 preflight，只查余额、给预算和推荐档位；余额未知或不足如实说明。
5. 只有我明确确认本次档位和预算上限，再发起付费验证。执行时显示当前用例和进度，给出实时脱敏日志 events.jsonl 的位置。不要保存或回显 API Key，不要自动重试状态不明的付费任务。最后交付 PDF；未测、受阻或需要人工复核的项目不得写成通过。除非我明确要求，不上传报告。

现在只安装并做本地检查，不连接第三方 API、不生成视频、不扣积分。
```
