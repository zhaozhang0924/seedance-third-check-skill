# Seedance 2.5 第三方验收 Skill

余额预查 → 预算选档 → 用户确认 → 逐项生成与轮询 → 中文 PDF 验收报告。自动部分验证异步 API；画质、真人授权、完整官方对照和实际计费仍按证据判定。不会把第三方模型字符串当作底层来源证据。

## 安装

想让 AI 助手直接安装？复制 [一键接入提示词](INSTALL-PROMPT.md)。默认只安装和做本地检查，不连接第三方 API 或扣积分。

需要 Python 3.9+。生成 PDF 另需 Chrome、Chromium 或兼容的无头浏览器，推荐安装 Noto Sans CJK SC。使用 Claude Code 时，可以先检查仓库，再让 Skill 目录指向克隆目录：

```bash
git clone https://github.com/zhaozhang0924/seedance-third-check-skill.git ~/seedance-third-check-skill
mkdir -p ~/.claude/skills
ln -s ~/seedance-third-check-skill ~/.claude/skills/seedance-third-check
```

也可直接运行 Python，无需安装 Skill，不依赖第三方 Python 包。

## 快速开始：只填 Base URL

```bash
python3 scripts/check.py connect --base-url 'https://provider.example/api/v3'
```

不用配置文件或环境变量。脚本会隐藏提示输入**本次供应商的 Key**，只用于这一进程，不保存。默认使用 Seedance 2.5 标准版；如果供应商给了不同的 Model ID，在命令后加 `--model <ID>`。如果没有显式提供高级余额映射，先说明余额未知，再按标准版刊例建议一条冒烟任务，估算约 **¥4.37**（含 30% 预留，不是供应商报价）。

只有你在终端输入「确认」才会创建任务；Key 留在同一进程，无需重输，日志和报告自动写入 `runs/`。只想检查加 `--preflight-only`；没有交互终端时不读取 Key、不发送请求。如果任务列表不可用，不能据此判定生成接口不可用；最终仍以付费生成和查询结果为准。精确余额、多模型、指定素材以及自动化可使用下面的高级配置。

## 高级用法 1：配置与预查（不产生生成任务）

在本机复制 `examples/config.json` 为 `config.local.json`。`base_url` 填提供方的 API 前缀，例如 `https://provider.example/api/v3`；`create_path` 和 `query_path` 都拼在该前缀后面。按供应商约定填模型 ID、任务 ID/状态/产物字段 JSON Pointer，以及 `unit` 和 `units_per_cny`。第三方采用不同编辑字段时，可显式设置 `"task_type_field": "reference_task_type"`。

用官方 Seedance 2.5 刊例作为初始估算，`price_ratio` 为实付倍率（例如八折 `0.8`），`reserve_ratio` 为预算余量（例如 `0.3`），`estimated_cost_by_case` 可按实际单位覆盖每条用例费用（未加余量）。供应商使用人民币时设 `unit` 为 `CNY`、`units_per_cny` 为 `1`。示例 `100 积分/元` 并非通用兑换比例；开测前务必核对自己的价格、素材视频计费和预扣。

Seedance 生成协议没有通用查余额路径。按已知供应商文档启用只读 GET 映射，例如，一个虚构的供应商返回 `{"data":{"available":5000,"unit":"积分"}}`，其配置可能为：

```json
{"path":"/account/balance","value_pointer":"/data/available","unit_pointer":"/data/unit"}
```

如果余额接口位于不同主机或不在同一个 API 前缀之下、采用其他鉴权或需 POST，本版不转发 Key 或猜测路由；先在供应商控制台确认余额，必要时明确采用未知余额模式。`multiplier` 仅用于把返回数值归一化为已约定的单位，例如分转元为 `0.01`。

```bash
cd ~/seedance-third-check-skill
python3 scripts/check.py connect --base-url 'https://provider.example/api/v3' --config config.local.json
```

用同一条命令输入 Key、预查和确认，避免两次输入。如果只是预查，可加 `--preflight-only`。不要把 Key 放在聊天、命令参数、Git、素材 URL 或配置文件中。

## 2. 授权执行和实时日志

```bash
python3 scripts/check.py run --config config.local.json \
  --tier 核心 --max-spend 5000 --confirm --out runs/run-001
```

将 `5000` 替换为本次已同意的金额/积分上限。冒烟默认仅跑固定 4 秒文本生成；核心增加自动时长及有素材时的首帧、编辑；扩展增加 Flash、首尾帧、无文本 WebP、混合视频/音频、延长、样片转正与混合参考复验；缺素材标阻塞。示例素材键：`first_image`、`last_image`、`webp`、`mp4`、`mov`、`mp3`、`wav`、`image_asset`、`video_asset`。仅提供已授权 HTTPS URL 或 `asset://` ID。配置文件中的素材会由目标平台拉取，请勿填入私密或未经授权的素材。

```bash
tail -f runs/run-001/events.jsonl
```

`events.jsonl` 是实时进度和脱敏事件，`run.json` 保存逐项结果。不保存 Key、完整请求/回包、原始任务 ID 和产物签名 URL（原始证据需用户在独立受限位置归档）。余额不足会停止；收到无法判断创建结果、爆限或轮询超时时，不重试创建并停止后续付费任务。预算只是放行门槛，取消本地运行不会撤回已创建的任务，也不能控制供应商的实际扣费。陌生余额不得默认放行；明确授权后可指定档位并加 `--allow-unknown-balance`。

## 3. PDF 验收报告

`runs/run-001/acceptance-report.pdf` 包含测试范围、验收结论、能力与质量观察，以及接口、全量用例和结算记录。HTML 同步生成，可传 `--html-only`；若 Chrome 不可用，保留 HTML 并报错提示。已有经过脱敏的 `run.json` 可离线重建报告，不产生调用：

```bash
python3 scripts/check.py report --run-json runs/run-001/run.json --out runs/report-rebuild
```

自动通过的含义仅是该生成请求达到成功终态，且查询包含视频产物链接；不默认下载产物或审核画质。PDF 会区分自动接口证据、受阻用例、人工补证和来源未证实。对于使用约定、画质/试听、尺寸解码、完整计费、双向延长及真人素材，需按报告中对应项提供额外证据。默认不上传报告。

## 开发验证

```bash
python3 -m unittest discover -s tests -v
```

测试用本地模拟服务器，使用合成数据，不消耗真实积分。仅测试配置 `allow_local_http: true` 允许 loopback HTTP；运行真实供应商时使用 HTTPS。
