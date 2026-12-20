---
name: seedance-third-check
description: 传入 Base URL、API Key（及可选 Model ID / Provider），自动区分 Seedance 官方火山方舟 Ark 接口与第三方中转/聚合接口，采用对应验证策略执行只读探活、参数负向校验、异步生成与 ffprobe 成片规格反降配核验，并输出实时脱敏日志与中文 HTML/PDF 验收报告。余额与估算仅作提醒，不阻断测试或并发压测。
---

# Seedance 官方与第三方接口验证 Skill (`seedance-third-check`)

本 Skill 目录包含 `scripts/check.py`、`scripts/report.py` 和 `examples/config.json`。所有命令使用本 Skill 下 `scripts/check.py` 的绝对路径执行。

## 核心原则

1. **拿到 Base URL + API Key（+ 可选 Model ID）即可直接验证。**
   - 通过环境变量 `SEEDANCE_API_KEY` 传入当前命令（**不要把 Key 写入配置文件、命令参数、报告或 Git 仓库**）。
   - 如果用户同时给了 `model` 或多上游通道 `provider`（如 `mijing`、`chinamobile`、`MegaVolcengine`），直接通过 `--model` / `--provider` 传入。
   - 若第三方接口未传 `--model`，脚本会先尝试 `GET /models` 自动发现可用的 Seedance 模型。
2. **自动区分官方接口 vs 第三方接口的不同验证方法（`--mode auto|official|third-party`）。**
   - **官方直连 (`official`，自动识别 `ark.*.volces.com` / `bytepluses.com`)**：严格按火山 Ark `/api/v3` 契约校验——强制官方状态枚举（`queued`/`running`/`succeeded`/`failed`/`expired`/`cancelled`）、标准响应路径（`/id`、`/status`、`/content/video_url`）、任务列表与详情一致性（`A01-LIST`）、`usage.completion_tokens` 像素公式核对、越界参数同步拒收校验（`N01`）与 `ffprobe` 成片规格核验。
   - **第三方接口 (`third-party`)**：自动识别 OpenAI `/v1`（`/videos/generations`）或 Ark `/v3`（`/contents/generations/tasks`）风格；列表接口 404/405/501 不误杀；兼容非标准状态枚举与字段回退路径并**在报告中汇总所有 `protocol_deviations` 协议差异**；脱敏提取 HTTP 4xx/5xx 与异步 `failed` 错误码后继续执行剩余用例；下载成片执行 `ffprobe` **防降配核验**（分辨率、时长、有声/无声、容器、`pix_fmt`）与 `model` 回显审计；**核验返回视频资源域名是否为官方域**（`*.volces.com` / `*.bytepluses.com`，非官方域突出告警；若为官方域则标注“是官方资源域名，但不能 100% 确定为官方直连接口”）；支持 `--concurrency` / `--stress` 并发压测。
3. **余额与金额仅作提醒，不作为阻断条件。**
   - 若配置了余额接口且余额低于参考估算，或余额未知，只输出提醒并记入报告备注，**不会阻断执行或并发压测**。
   - 仅当接口明确返回鉴权/账户硬拒绝（HTTP `401`/`402`/`403`）时才停止后续任务。

## 标准调用命令

### 1) 快速功能验证（默认 `冒烟`：负向越界校验 + 480p 无声 + 480p 有声 + 列表一致性）

```bash
SEEDANCE_API_KEY="<API_KEY>" python3 <脚本绝对路径> verify \
  --base-url "<BASE_URL>" \
  --model "<MODEL_ID>"
```

- 如需多上游通道字段，加 `--provider "<PROVIDER>"`。
- 如需自定义非鉴权请求头，加 `--header "x-pengyoo-provider: mijing"`。
- 如需仅只读探活不创建生成任务，加 `--preflight-only`。

### 2) 核心能力 + 防降配核验（加测 720p 防降配、2.5 智能时长 `duration=-1`、尾帧等）

```bash
SEEDANCE_API_KEY="<API_KEY>" python3 <脚本绝对路径> verify \
  --base-url "<BASE_URL>" \
  --model "<MODEL_ID>" \
  --tier 核心 \
  --concurrency 2
```

### 3) 定向用例复测或并发压测

```bash
# 指定用例（如负向校验 + 无声 + 有声 + 720p + 智能时长 + MOV + 水印开关 + 独立尾帧 + 720p 三模态 + 素材 ID 探测 + 真人）
SEEDANCE_API_KEY="<API_KEY>" python3 <脚本绝对路径> verify \
  --base-url "<BASE_URL>" \
  --model "<MODEL_ID>" \
  --cases "N01,B02-F,B02-AUD,B02-720,B02-A,P13,P22-MOV,W01-F,W01-T,B03-L,B05-720,R03-S-PROBE,F01"

# 附加 4 路并发压测（统计成功率、429 限流次数与 P50/P90 耗时）
SEEDANCE_API_KEY="<API_KEY>" python3 <脚本绝对路径> verify \
  --base-url "<BASE_URL>" \
  --model "<MODEL_ID>" \
  --stress 4
```

## 交付与报告

- 每次运行会在输出目录（默认 `runs/<timestamp>-<id>`）实时写入：
  - `events.jsonl`（脱敏实时进度日志）
  - `run.json`（脱敏结构化全量结果、协议差异与 `ffprobe` 实测规格）
  - `acceptance-report.html` 与 `acceptance-report.pdf`（本机缺少 Chrome/Chromium 时交付 HTML）
- 汇报时给出：验证模式（官方/第三方）、协议风格、通过/失败/受阻汇总、产物视频资源域名核验结论（是否官方域及审慎边界）、发现的协议差异或降配问题、文末问题与风险汇总，以及报告与 `run.json` 的可点击路径。
- 不保存 Key、签名成片 URL 和原始任务 ID 到报告或日志；未要求时不自动上传报告。
