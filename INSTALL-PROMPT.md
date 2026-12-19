# 一键接入提示词

把下面代码块里的整段文字复制给你的 AI 助手，在第一段填入 Base URL。未安装时会先安装；只想安装时把 Base URL 留空即可。

```text
请帮我安装 Seedance 2.5 第三方验收 Skill：
https://github.com/zhaozhang0924/seedance-third-check-skill
我的 API Base URL：<填写 URL；Key 等本机终端提示时再输入>
Model ID（可选）：<供应商要求不同模型名时填写>

这个 Skill 能检查第三方接口的余额和预算，分档验证 Seedance 2.5 的生成接口，实时输出脱敏日志，最后生成中文 Seedance 2.5 PDF 验收报告。

按以下方式接入：

1. 检查是否已经有 seedance-third-check Skill 或对应的本地克隆。`connect --help` 已列出可选 `--model` 时直接复用；只有确认克隆来自上述仓库、当前在 main 且工作区干净时，才尝试 `git pull --ff-only` 更新旧版本。已有同名但来源不同、存在未提交修改或不能快进时，不覆盖、不强制更新，先说明现状。
2. 检查 Git 和 Python 3.9+。在 macOS/Linux 的 Claude Code 环境中，如果还没有克隆且目标路径都未被占用，执行：

   git clone https://github.com/zhaozhang0924/seedance-third-check-skill.git "$HOME/seedance-third-check-skill"
   mkdir -p "$HOME/.claude/skills"
   ln -s "$HOME/seedance-third-check-skill" "$HOME/.claude/skills/seedance-third-check"

   已有可信克隆但尚未安装时，跳过克隆，只创建缺少的链接。如果依赖缺失、链接路径已存在，或宿主不是 Claude Code，不要照搬命令。其他支持 Skill 的助手，按宿主规则安装整个技能目录，保留 SKILL.md、scripts/ 和 examples/ 的相对位置。若宿主不支持 Skill，保留本地克隆并通过 python3 scripts/check.py 使用。PDF 需要本机 Chrome 或 Chromium；没有浏览器也可以安装，报告可先输出 HTML。
3. 读取本地 SKILL.md 和 README.md，检查 scripts/check.py --help 是否可运行，然后告诉我技能路径、安装是否成功、当前会话是否需要重新加载技能。安装检查不要请求第三方 API，不需要 Key，不产生费用。
4. 如果我提供了 Base URL，给我一条可以直接复制到本机终端的完整命令：`python3 <实际脚本绝对路径> connect --base-url '<我的 URL>'`；只有我提供 Model ID 时才加 `--model '<我的 Model ID>'`。脚本会提示我隐藏输入这一次的 Key。同一次运行会继续检查和出报告，不要求设置环境变量、回复「已注入」，也不保存 Key。只想安装时不要问 Key。
5. 先只读检查，查不到余额就明确告知，并给出一条冒烟任务的费用估算。只有我在终端确认才创建任务。执行后告诉我日志和 PDF 路径；未实际创建并轮询任务时，不要把 HTTP 200 或别人的测试报告当成这次测试通过。不要擅自上传报告。

请先安装，然后用我提供的 Base URL 接入。没提供 Base URL 就只安装，不查询接口或扣费。
```
