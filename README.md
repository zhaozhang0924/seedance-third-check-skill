# Seedance 官方与第三方接口验收 Skill

传入 **Base URL + API Key**（及可选 Model ID / Provider），自动区分 **Seedance 官方火山方舟 Ark 接口** 与 **第三方中转/聚合接口**，分别执行针对性验证，输出实时脱敏日志与中文 HTML/PDF 验收报告。

- **零第三方 Python 依赖**（仅需 Python 3.9+；安装 `ffprobe` 可自动执行成片解码与防降配校验；安装 Chrome/Chromium 可同步导出 PDF）。
- **金额与余额仅作提醒，不阻断执行**：余额未知或低于参考估算时会明确提醒并记入报告，但不会阻断功能验证或并发压测。

## 官方接口 vs 第三方接口的差异化验证

| 验证维度 | 官方直连模式 (`--mode official`) | 第三方接口模式 (`--mode third-party`) |
| :--- | :--- | :--- |
| **自动识别** | `ark.*.volces.com` / `bytepluses.com`（自动补 `/api/v3`） | 其他任意第三方域名 |
| **协议路由** | 严格火山 Ark `/api/v3/contents/generations/tasks` | 自动识别 `/v1` OpenAI 风格（`/videos/generations`）或 `/v3` Ark 风格，支持 `--provider` 与 `--header` |
| **探活策略** | 校验标准列表结构 `items` | 尝试 `/models` 自动发现模型；列表返回 `404/405/501` 记为协议差异但不阻断生成 |
| **状态机与字段** | 严格校验官方小写状态枚举与标准 JSON Pointer | 兼容常见第三方状态别名与回退路径，并在报告中集中列出 `protocol_deviations` |
| **错误语义** | 严格核对 4xx/5xx 与异步失败错误码 | 脱敏记录 4xx/422 错误原因后**继续执行后续用例**（仅 `401/402/403` 停止） |
| **防降配与真实性** | `ffprobe` 校验分辨率/时长/音轨/容器/`pix_fmt` + `usage` 官方像素公式比对 + 列表一致性 | `ffprobe` 抓取降配（如要 720p 给 480p、有声缺音轨）+ 越界参数负例 `N01` 抓静默吞参/先预扣 + 产物视频域名核验（非官方域告警，官方域注明非 100% 直连证明）+ `model` 回显核对 + 可选并发压测 `--stress` |

## 安装

```bash
git clone https://github.com/zhaozhang0924/seedance-third-check-skill.git ~/seedance-third-check-skill
mkdir -p ~/.gemini/config/skills ~/.claude/skills
ln -s ~/seedance-third-check-skill ~/.gemini/config/skills/seedance-third-check
ln -s ~/seedance-third-check-skill ~/.claude/skills/seedance-third-check
```

## 快速开始

### 1. 直接验证第三方接口（传入 Base URL + API Key + Model ID）

```bash
SEEDANCE_API_KEY='your-api-key' python3 scripts/check.py verify \
  --base-url 'https://provider.example/v1' \
  --model 'mijing-seedance-2.5' \
  --provider 'mijing'
```

在交互终端直接运行且未设置 `SEEDANCE_API_KEY` 时，脚本会隐藏提示输入 Key（不回显、不落盘）。

### 2. 直接验证官方火山方舟 Ark 接口

```bash
SEEDANCE_API_KEY='your-ark-key' python3 scripts/check.py verify \
  --base-url 'https://ark.cn-beijing.volces.com' \
  --model 'doubao-seedance-2-5-260628' \
  --tier 核心
```

### 3. 常用选项

- `--mode auto|official|third-party`：显式指定官方或第三方验证策略（默认 `auto`）。
- `--api-style auto|v3_ark|v1_openai`：显式指定协议风格（默认 `auto`）。
- `--tier 冒烟|核心|扩展`：
  - **冒烟（默认）**：`N01`（越界参数负向校验，零成本）、`B02-F`（480p 4s 无声）、`B02-AUD`（480p 4s 有声）+ `A01-LIST` 列表一致性。
  - **核心**：增加 `B02-720`（720p 防降配）、`B02-A`（2.5 智能时长 `duration=-1`）、`P13`（尾帧返回）、以及有素材时的 `B03-I`（首帧）与 `B08`（视频编辑）。
  - **扩展**：增加 `P22-MOV`（MOV 容器 4:4:4）、`W01-F/W01-T`（水印开关 `watermark=false/true`）、`B01-F`（Flash）、`B03-2`（首尾帧）、`B03-L`（独立尾帧 `last_frame`）、`B04`（无文字 WebP）、`B05-720`（720p 图音视频三模态联合参考）、`B06`、`B07`、`B09-A/B`、`D04-D/F`（样片转 1080p）、`F01/F02/F03`（写实人物文生与真人照片直传）、`R03-U`、`R03-S-PROBE`（零成本 `asset://` 路由探测）与 `R03-S`。
- `--cases "N01,B02-F,B02-720"`：只跑指定用例。
- `--concurrency 3`：并发执行独立用例。
- `--stress 4`：附加 4 路并发压测，统计成功率、429 限流次数与 P50/P90 延迟。
- `--preflight-only` / `--dry-run`：仅做只读探活与计划检查，不创建任务。
- `--no-download`：跳过下载成片与 `ffprobe` 解码（仅验接口终态与链接字段）。
- `--keep-media`：保留下载的成片到 `<out>/media/`。
- `--html-only`：仅输出 HTML 报告。

## 高级配置（可选）

复制 `examples/config.json` 为 `config.local.json`，可用于配置：
- 供应商余额查询接口 `balance`（支持同域名 `from_origin: true` 或同域名完整 URL，仅提醒不阻断）；
- 图/视频/音频测试素材 `fixtures`（HTTPS URL 或 `asset://` ID）；
- 自定义响应字段 Pointer、`extra_headers`、`extra_payload` 与轮询超时。

```bash
SEEDANCE_API_KEY='your-api-key' python3 scripts/check.py verify \
  --config config.local.json \
  --tier 扩展
```

## 离线重建报告

```bash
python3 scripts/check.py report --run-json runs/run-001/run.json --out runs/report-rebuild
```

## 开发验证

```bash
python3 -m unittest discover -s tests -v
```
