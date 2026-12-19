# 一键接入提示词

把下面代码块里的整段文字复制给你的 AI 助手，在第一段填入 Base URL。未安装时会先安装；只想安装时把 Base URL 留空即可。

```text
请帮我安装 Seedance 2.5 第三方验收 Skill：
https://github.com/zhaozhang0924/seedance-third-check-skill
我的 API Base URL：<填写 URL；不要在这里填写 Key>

这个 Skill 能检查第三方接口的余额和预算，分档验证 Seedance 2.5 的生成接口，实时输出脱敏日志，最后生成中文 Seedance 2.5 PDF 验收报告。

按以下方式接入：

1. 检查是否已经有 seedance-third-check Skill 或对应的本地克隆。有 `connect` 命令就直接复用；只有确认克隆来自上述仓库、当前在 main 且工作区干净时，才尝试 `git pull --ff-only` 更新旧版本。已有同名但来源不同、存在未提交修改或不能快进时，不覆盖、不强制更新，先说明现状。
2. 检查 Git 和 Python 3.9+。在 macOS/Linux 的 Claude Code 环境中，如果还没有克隆且目标路径都未被占用，执行：

   git clone https://github.com/zhaozhang0924/seedance-third-check-skill.git "$HOME/seedance-third-check-skill"
   mkdir -p "$HOME/.claude/skills"
   ln -s "$HOME/seedance-third-check-skill" "$HOME/.claude/skills/seedance-third-check"

   已有可信克隆但尚未安装时，跳过克隆，只创建缺少的链接。如果依赖缺失、链接路径已存在，或宿主不是 Claude Code，不要照搬命令。其他支持 Skill 的助手，按宿主规则安装整个技能目录，保留 SKILL.md、scripts/ 和 examples/ 的相对位置。若宿主不支持 Skill，保留本地克隆并通过 python3 scripts/check.py 使用。PDF 需要本机 Chrome 或 Chromium；没有浏览器也可以安装，报告可先输出 HTML。
3. 读取本地 SKILL.md 和 README.md，检查 scripts/check.py --help 是否可运行，然后告诉我技能路径、安装是否成功、当前会话是否需要重新加载技能。安装检查不要请求第三方 API，不需要 Key，不产生费用。
4. 如果我提供了 Base URL，安装后直接进入 `python3 <Skill 下 scripts/check.py 的绝对路径> connect --base-url <我的 URL>`，不要先让我填写配置、模型或兑换比例。需要我本机交互时，请给出这条完整命令；我在本机终端隐藏输入 Key 一次，或由安全环境变量自动提供。不把 Key 写进聊天、命令或日志。
5. 先只读检查；同一地址已有余额配置时查余额，否则明确说余额未知，只建议一条冒烟验证。付费前让我在本机终端确认一次；未确认不生成。执行后提供日志位置与 PDF 验收报告，不擅自上传。只有默认接口不兼容、确实需要高级档位或素材时，再补问必要信息。

请先安装，然后用我提供的 Base URL 接入。没提供 Base URL 就只安装，不查询接口或扣费。
```
