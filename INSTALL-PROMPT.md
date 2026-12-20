# 一键接入提示词

把下面代码块里的文字复制给你的 AI 助手，填入 Base URL、API Key（可选 Model ID / Provider）即可安装并验证；只想先安装时把接口信息留空即可。

```text
请帮我安装并使用 Seedance 官方/第三方接口验收 Skill：
https://github.com/zhaozhang0924/seedance-third-check-skill
Base URL：<填写 URL，留空则只安装>
API Key：<填写 Key，留空则只安装>
Model ID（可选）：<供应商模型名，如 mijing-seedance-2.5 或 doubao-seedance-2-5-260628>
Provider（可选）：<多上游聚合网关通道名，如 mijing>

按以下方式处理：
1. 检查本机是否已克隆并安装 seedance-third-check Skill；未安装则克隆并链接到当前助手的 skills 目录，并检查 python3 scripts/check.py verify --help 可正常执行。
2. 若我提供了 Base URL 和 API Key，通过环境变量 SEEDANCE_API_KEY 直接调用 scripts/check.py verify 执行验证（不要把 Key 写入配置文件、日志或报告）。
3. 自动识别官方 Ark 接口与第三方接口，使用对应策略验证（包含只读探活、越界参数负向校验、生成轮询与 ffprobe 成片防降配核验）。
4. 余额未知或不足时仅提醒并记录，不阻断测试执行。
5. 完成后输出通过/失败汇总、发现的协议差异或降配情况，以及 HTML/PDF 验收报告和 run.json 路径。
```
