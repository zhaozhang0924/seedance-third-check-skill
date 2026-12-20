"""生成离线验收报告；传入的运行记录应已脱敏。

返回 html 路径，以及成功时的 pdf 路径或打印失败时的 error。
证据字典的原始字段在附录中展示；以下可选字段用于形成更具体的结论：
* verified: True 表示该检查的预期与观测已核对；通常同时提供观测详情。
* output_verified: True 且 output_count 为正整数，表示已核验实际成片。
* media: ffprobe 提取的真实成片规格（width/height/actual_duration/fps/video_codec/has_audio 等）。
* protocol_deviations: 第三方接口相对于官方 Ark 协议的偏差列表。
* human_review: {visual/audio: {verdict, notes}}，其中 notes 为非空的人工审片记录。
* elapsed_scope: "end_to_end" 表示计时从提交至实际出片；否则只作为检查耗时。
"""

from __future__ import annotations

import html
import json
import math
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import tempfile


_STATUS = {
    "pass": "通过", "fail": "失败", "blocked": "受阻", "manual": "待人工",
    "skipped": "跳过", "inconclusive": "未定论",
}
_SECTIONS = (
    ("scope", "一、测试目的与范围"), ("summary", "二、结论摘要与协议差异"),
    ("capability", "三、生成能力与成片实测规格"), ("quality", "四、生成质量观察"),
    ("speed", "五、生成速度与稳定性"), ("prompt", "六、提示词行为"),
    ("limits", "七、使用限制与建议"), ("issues", "八、问题与风险汇总"),
    ("api", "附录 A　接口可用性"),
    ("results", "附录 B　全量检查结果"), ("billing", "附录 C　余额与参考估算"),
)
_GROUPS = {
    "capability": (
        "generation", "capability", "generation_capability",
        "生成能力", "能力", "生成", "出片", "成片规格", "历史回归",
    ),
    "quality": (
        "quality", "generation_quality", "manual_review", "audio",
        "生成质量", "生成质量观察", "质量", "人工审片", "音频", "画面与音频",
    ),
    "speed": (
        "speed", "stability", "performance", "latency",
        "生成速度", "速度", "稳定性", "性能", "生成速度与稳定性", "速度与稳定性", "压测与并发",
    ),
    "prompt": ("prompt", "prompt_behavior", "提示词", "提示词行为"),
    "limits": (
        "limit", "limits", "restriction", "restrictions",
        "使用限制", "限制", "使用限制与建议", "素材边界", "真人支持", "模型来源",
    ),
    "api": (
        "api", "availability", "interface", "interface_availability",
        "接口", "接口可用性", "可用性", "接口一致性", "协议差异",
    ),
    "billing": ("billing", "cost", "pricing", "计费", "账单", "计费回归"),
}
_SPECIALS = (
    ("第三方降配与静默吞参复核", "对照请求参数（分辨率、时长、有声开关、容器）与 ffprobe 实测成片规格及负向越界校验结果。"),
    ("自动画幅／时长计费", "核对实际产物的画幅、时长与最终扣费；不能用请求参数代替实际规格。"),
    ("Draft 转正回显和结算", "核对转正后的终态、产物与计费回显，并检查是否生成重复扣费。"),
    ("URL／asset 混合图视频异步失败", "核对任务终态、错误回显与扣费结果；提交成功不代表生成成功。"),
)
_CSS = """
@page { size: A4; margin: 17mm 16mm 18mm; }
* { box-sizing: border-box; }
body { margin: 0; background: #eef2f5; color: #17283a; font: 10.5pt/1.6
  'Noto Sans CJK SC', 'Source Han Sans SC', 'Microsoft YaHei', 'PingFang SC', sans-serif; }
main { max-width: 210mm; padding: 16mm; margin: 1.25rem auto; background: white; }
.cover { min-height: 160mm; padding-top: 30mm; border-top: 4px solid #24516c; }
.cover h1 { font-size: 28pt; line-height: 1.3; margin: 0.4em 0 1em; }
.kicker { color: #24516c; font-weight: bold; letter-spacing: .12em; }
.toc { padding: 0 0 2em; }
.toc ol { list-style: none; padding: 0; }
.toc li { border-bottom: 1px solid #dce4ea; padding: .3em 0; }
a { color: #24516c; text-underline-offset: .2em; }
h2 { font-size: 16pt; border-bottom: 1px solid #9bb0bf; padding-bottom: .25em; margin: 1.4em 0 .6em; }
h3 { font-size: 12pt; margin-bottom: .25em; }
h2, h3 { break-after: avoid; }
p, li, td, pre, h1, h3 { overflow-wrap: anywhere; }
p, li { widows: 2; orphans: 2; }
table { width: 100%; border-collapse: collapse; table-layout: fixed; margin: .6em 0 1em; }
th, td { border-bottom: 1px solid #dce4ea; padding: .4em .5em; vertical-align: top; text-align: left; }
th { background: #e9f0f5; }
thead { display: table-header-group; }
.meta th { width: 26%; }
.checks th:first-child { width: 23%; }
.checks th:nth-child(2) { width: 14%; }
.checks th:last-child { width: 14%; }
.record { border-bottom: 1px solid #dce4ea; padding: .25em 0; }
.detail { white-space: pre-wrap; }
pre { white-space: pre-wrap; font: 9pt/1.5 monospace; padding: .65em; background: #f2f5f7; }
.muted { color: #475b6c; }
.notice { background: #fff8e6; border-left: 3px solid #d48806; padding: .5em .8em; margin: .6em 0; }
@media screen and (max-width: 600px) { main { margin: 0; padding: 16px; } }
@media print {
  html, body, main { color: #17283a; background: white; }
  main { max-width: none; margin: 0; padding: 0; }
  .cover, .toc { break-after: page; }
  body { print-color-adjust: exact; -webkit-print-color-adjust: exact; }
}
"""


def _text(value, missing="未提供") -> str:
    return html.escape(missing if value is None or value == "" else str(value))


def _evidence(row: dict) -> dict:
    return row.get("evidence") or {}


def _output_confirmed(row: dict) -> bool:
    evidence = _evidence(row)
    count = evidence.get("output_count")
    return evidence.get("output_verified") is True and type(count) is int and count > 0


def _reviews(row: dict, kind: str) -> dict | None:
    review = _evidence(row).get("human_review")
    item = review.get(kind) if isinstance(review, dict) else None
    if isinstance(item, dict) and all(
        isinstance(item.get(key), str) and item[key].strip() for key in ("verdict", "notes")
    ):
        return item
    return None


def _status(row: dict) -> str:
    status = row.get("status", "inconclusive")
    if status != "pass":
        return status if status in _STATUS else "inconclusive"
    return "pass" if _evidence(row).get("verified") is True else "inconclusive"


def _elapsed(row: dict) -> float | None:
    value = row.get("elapsed_seconds")
    if type(value) in (int, float) and value >= 0:
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    return None


def _seconds(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f} 秒"


def _table(headers, rows, css_class="") -> str:
    head = "".join(f"<th scope='col'>{header}</th>" for header in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table class='{css_class}'><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _meta(items) -> str:
    body = "".join(f"<tr><th scope='row'>{label}</th><td>{value}</td></tr>" for label, value in items)
    return f"<table class='meta'><tbody>{body}</tbody></table>"


def _ref(index: int, row: dict) -> str:
    return f"<a href='#check-{index}'>{_text(row.get('name') or row.get('id'), '未命名检查')}</a>"


def _checks(rows: list[tuple[int, dict]], empty="本次没有归入该类别的检查记录。") -> str:
    if not rows:
        return f"<p class='muted'>{empty}</p>"
    return _table(("检查项", "报告判定", "检查详情（原记录）", "耗时"), (
        (_ref(index, row), _STATUS[_status(row)], _text(row.get("detail")), _seconds(_elapsed(row)))
        for index, row in rows
    ), "checks")


def _media_table(rows: list[tuple[int, dict]]) -> str:
    items = []
    for index, row in rows:
        ev = _evidence(row)
        m = ev.get("media")
        if not isinstance(m, dict) or not m.get("decode_ok"):
            continue
        res = f"{m.get('width', '?')}×{m.get('height', '?')}"
        dur = f"{m.get('actual_duration')}s" if m.get("actual_duration") is not None else "—"
        fps = f"{m.get('fps')}" if m.get("fps") is not None else "—"
        codec = _text(m.get("video_codec"), "—")
        if m.get("pix_fmt"):
            codec += f" / {_text(m.get('pix_fmt'))}"
        audio = f"有声（{_text(m.get('audio_codec'), 'unknown')}）" if m.get("has_audio") else "无音轨"
        tok = _text(ev.get("usage_tokens"), "—")
        if ev.get("token_ratio") is not None:
            tok += f"（×{ev['token_ratio']}）"
        items.append((_ref(index, row), res, dur, fps, codec, audio, tok))
    if not items:
        return ""
    return "<h3>成片 ffprobe 实测规格</h3>" + _table(
        ("用例", "分辨率", "实测时长", "FPS", "编码 / 像素格式", "音轨", "用量 Tokens"), items
    )


def _media_domain_block(rows: list[tuple[int, dict]]) -> str:
    hosts: dict[str, bool] = {}
    for _, row in rows:
        ev = _evidence(row)
        host = ev.get("video_url_host")
        if isinstance(host, str) and host.strip():
            hosts[host.strip()] = bool(ev.get("video_url_is_official_domain"))
    if not hosts:
        return "<p class='muted'>本次未采集到产物视频域名信息。</p>"
    official_hosts = sorted(h for h, ok in hosts.items() if ok)
    non_official_hosts = sorted(h for h, ok in hosts.items() if not ok)
    if non_official_hosts:
        host_list = "、".join(f"<code>{_text(h)}</code>" for h in non_official_hosts)
        extra = (
            f"；另检测到官方域名：{'、'.join(f'<code>{_text(h)}</code>' for h in official_hosts)}"
            if official_hosts else ""
        )
        return (
            f"<div class='notice'><strong>警告：检测到非官方视频资源域名（{host_list}）</strong>{extra}。"
            "返回产物域名不属于火山方舟官方资源域（<code>*.volces.com</code> / <code>*.bytepluses.com</code>），"
            "疑似第三方代理、转存或非官方上游，请重点核查真实性与合规性。</div>"
        )
    host_list = "、".join(f"<code>{_text(h)}</code>" for h in official_hosts)
    return (
        f"<p><strong>产物域名核验：是官方视频资源域名</strong>（实测域名：{host_list}）。"
        "<strong>审慎说明：</strong>返回官方资源域名虽构成强关联特征，但仍<strong>不能 100% 确定该接口为官方直连或保证后续路由不变</strong>，"
        "第三方中转仍可能存在动态切流、通道策略差异或中间层校验改写，建议上线后持续监控产物域名并定期与官方直连做双边对照。</p>"
    )


def _issues_summary(rows: list[tuple[int, dict]]) -> str:
    failed = [(i, r) for i, r in rows if _status(r) == "fail"]
    devs = []
    for i, r in rows:
        for d in _evidence(r).get("protocol_deviations") or []:
            devs.append(f"<li>{_ref(i, r)}：{_text(d)}</li>")
        for w in _evidence(r).get("spec_warnings") or []:
            devs.append(f"<li>{_ref(i, r)}（规格提示）：{_text(w)}</li>")
    blocked = [(i, r) for i, r in rows if _status(r) == "blocked"]
    parts = []
    if failed:
        items = "".join(f"<li>{_ref(i, r)}：{_text(r.get('detail'))}</li>" for i, r in failed)
        parts.append(f"<h3>失败项（{len(failed)} 项）</h3><ul>{items}</ul>")
    if devs:
        parts.append(f"<h3>协议差异、域名来源与规格风险（{len(devs)} 项）</h3><ul>{''.join(devs)}</ul>")
    if blocked:
        items = "".join(f"<li>{_ref(i, r)}：{_text(r.get('detail'))}</li>" for i, r in blocked)
        parts.append(f"<h3>受阻 / 缺前置条件项（{len(blocked)} 项）</h3><ul>{items}</ul>")
    if not parts:
        return "<p>本次自动化检查未发现失败项或显著协议偏差；仍需结合人工审片与账单对账完成闭环。</p>"
    return "".join(parts)


def _deviations_block(rows: list[tuple[int, dict]]) -> str:
    entries = []
    for index, row in rows:
        devs = _evidence(row).get("protocol_deviations")
        if isinstance(devs, list):
            for d in devs:
                entries.append(f"<li>{_ref(index, row)}：{_text(d)}</li>")
    if not entries:
        return "<p>本次已执行的检查未记录到与官方 Ark 协议的明显字段/状态偏差。</p>"
    return f"<div class='notice'><strong>检测到 {len(entries)} 处协议/回显差异：</strong><ul>{''.join(entries)}</ul></div>"


def _quality(rows: list[tuple[int, dict]]) -> str:
    parts = []
    for kind, label in (("visual", "人工审片"), ("audio", "音频观察")):
        parts.append(f"<h3>{label}</h3>")
        reviews = [(index, row, review) for index, row in rows if (review := _reviews(row, kind))]
        if reviews:
            parts.append(_table(("样本", "人工判定（原记录）", "人工观察记录"), (
                (_ref(index, row), _text(review["verdict"]), _text(review["notes"]))
                for index, row, review in reviews
            )))
        else:
            parts.append("<p>待审：本次未提供该项人工观察证据。</p>")
    return "".join(parts)


def _times(rows: list[tuple[int, dict]]) -> str:
    checks, outputs = [], []
    for _, row in rows:
        value = _elapsed(row)
        if value is not None:
            checks.append(value)
            if _output_confirmed(row) and _evidence(row).get("elapsed_scope") == "end_to_end":
                outputs.append(value)

    def cells(label, values):
        if not values:
            return label, "0", "—", "—", "—"
        return (label, str(len(values)), _seconds(min(values)),
                _seconds(statistics.median_low(values) / 2 + statistics.median_high(values) / 2),
                _seconds(max(values)))

    return _table(("计时口径", "样本数", "最短", "中位数", "最长"), (
        cells("检查耗时（含各类状态）", checks), cells("端到端出片耗时（已解码核验）", outputs),
    ))


def _records(rows: list[tuple[int, dict]]) -> str:
    if not rows:
        return "<p>本次没有检查记录。</p>"
    parts = []
    for index, row in rows:
        evidence = _evidence(row)
        dump = _text(json.dumps(evidence, ensure_ascii=False, indent=2, default=str)) if evidence else "未提供"
        parts.append(f"<article class='record' id='check-{index}'>"
                     f"<h3>{index}. {_text(row.get('name') or row.get('id'), '未命名检查')}</h3>"
                     + _meta((('检查 ID', _text(row.get('id'))), ('分组', _text(row.get('group'))),
                              ('原始状态', _text(row.get('status'))), ('报告判定', _STATUS[_status(row)]),
                              ('检查耗时', _seconds(_elapsed(row))), ('HTTP 状态', _text(row.get('http_status')))))
                     + f"<p class='detail'>{_text(row.get('detail'))}</p><pre>{dump}</pre></article>")
    return "".join(parts)


def _render_html(run: dict) -> str:
    rows = list(enumerate(run.get("results", []), 1))
    grouped = {key: [] for key in _GROUPS}
    for index, row in rows:
        group = str(row.get("group", "")).strip().casefold().replace("-", "_").replace(" ", "_")
        for key, names in _GROUPS.items():
            if group == key or group in names:
                grouped[key].append((index, row))
                break
    counts = dict.fromkeys(_STATUS, 0)
    for _, row in rows:
        counts[_status(row)] += 1
    confirmed = [(index, row) for index, row in rows if _output_confirmed(row)]
    output_summary = (
        f"<p>有 {len(confirmed)} 条检查记录已完成实际成片下载/解码核验："
        + "、".join(_ref(index, row) for index, row in confirmed) + "。</p>"
        if confirmed else "<p>本次未提供可确认实际成片的解码证据；仅任务成功或返回链接不等于成片规格达标。</p>"
    )
    title = _text(run.get("title"), "Seedance 接口验收报告")
    mode = run.get("mode")
    mode_text = "官方直连（Volcengine Ark）" if mode == "official" else "第三方接口" if mode == "third-party" else _text(mode)
    meta_rows = [
        ("测试阶段", _text(run.get("stage"))),
        ("验证模式", mode_text),
        ("协议风格", _text(run.get("api_style"))),
        ("服务地址（主机）", _text(run.get("base_host"))),
        ("申报模型", _text(run.get("model"))),
    ]
    if run.get("provider"):
        meta_rows.append(("通道 provider", _text(run.get("provider"))))
    meta_rows.extend([
        ("对照基线模型", _text(run.get("baseline_model"))),
        ("开始时间", _text(run.get("started_at"))),
        ("结束时间", _text(run.get("finished_at"))),
    ])
    scope_meta = _meta(meta_rows)
    toc = "".join(f"<li><a href='#{key}'>{heading}</a></li>" for key, heading in _SECTIONS)
    plan = run.get("plan")
    billing = ("<p>本次未提供参考估算与余额记录。</p>" if plan is None else
               _meta((("档位", _text(plan.get("name"))), ("参考估算（不阻断执行）", _text(plan.get("total"))),
                      ("余额（仅提醒）", _text(plan.get("balance"), "未知（未提供余额）")),
                      ("单位", _text(plan.get("unit"))), ("计划用例数", _text(plan.get("selected_count"))))))
    notes = run.get("notes") or []
    note_list = ("<h3>本次运行备注</h3><ul>" + "".join(f"<li>{_text(note)}</li>" for note in notes) + "</ul>") if notes else ""
    api_indices = {index for index, _ in grouped["api"]}
    api_rows = [(index, row) for index, row in rows
                if index in api_indices or row.get("http_status") is not None]
    api = (_table(("检查项", "报告判定", "HTTP 状态", "检查详情（原记录）"), (
        (_ref(index, row), _STATUS[_status(row)], _text(row.get("http_status")), _text(row.get("detail")))
        for index, row in api_rows
    )) if api_rows else "<p>本次未提供接口检查或 HTTP 响应记录。</p>")
    content = {
        "scope": "<p>记录本次视频生成服务的接口验证范围、实际观测结果与协议差异。"
                 "结论仅适用于本次样本，不推及未测场景。</p>" + scope_meta
                 + "<p><strong>模型来源说明：</strong>模型名与接口回显不构成上游来源证明；第三方接入需结合成片实测规格、参数透传与双边对照综合判定。</p>",
        "summary": f"<p>共记录 {len(rows)} 项检查。下表是逐项判定统计，原记录标为 pass 且具备核验证据的计为通过；原始状态见附录 B。</p>"
                   + _table(tuple(_STATUS.values()), (tuple(str(count) for count in counts.values()),))
                   + output_summary
                   + "<h3>产物资源域名与来源审慎核验</h3>" + _media_domain_block(rows)
                   + "<h3>协议与回显差异汇总</h3>" + _deviations_block(rows),
        "capability": output_summary + _media_table(rows) + _checks(grouped["capability"]),
        "quality": "<p>接口回显和 ffprobe 解码不能替代人工审片或听感复核。下表引用人工记录与待审项。</p>"
                   + _quality(rows) + _checks(grouped["quality"], "本次无自动归入画面与音频类别的检查记录。"),
        "speed": "<p>检查耗时可能包括排队、生成与下载；只有实际成片已核验的记录才纳入端到端口径。"
                 "本次样本不能据此推断长期 SLA。</p>" + _times(rows) + _checks(grouped["speed"]),
        "prompt": "<p>以记录中的具体观测为限，不从请求成功推断提示词被遵循。</p>" + _checks(grouped["prompt"]),
        "limits": _checks(grouped["limits"]) + note_list + "<h3>专项复核建议</h3>"
                  + "<ul>" + "".join(f"<li><strong>{name}</strong>：{advice}</li>" for name, advice in _SPECIALS) + "</ul>",
        "issues": "<p>以下汇总本次运行暴露的全部失败项、协议/域名偏差及受阻缺口，供接入决策直接对照。</p>" + _issues_summary(rows),
        "api": "<p>HTTP 状态与协议偏差用于区分官方 Ark 契约与第三方中转适配行为。</p>" + api,
        "results": _records(rows),
        "billing": billing + "<p>余额与估算仅作参考提醒，不阻断测试执行；实际费用以供应商账单明细为准。</p>"
                   + _checks(grouped["billing"], "本次没有归入计费类别的检查记录。"),
    }
    chapters = "".join(f"<section id='{key}'><h2>{heading}</h2>{content[key]}</section>" for key, heading in _SECTIONS)
    return ("<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'; "
            "base-uri 'none'; form-action 'none'\">"
            f"<title>{title}</title><style>{_CSS}</style></head><body><main>"
            f"<header class='cover'><p class='kicker'>Seedance 接口验收 · 检查记录</p><h1>{title}</h1>"
            f"{scope_meta}<p class='muted'>结论以实际记录、成片实测规格与协议差异为准。</p></header>"
            f"<nav class='toc' aria-label='目录'><h2>目录</h2><ol>{toc}</ol></nav>{chapters}</main></body></html>")


def _print_pdf(html_path: Path, pdf_path: Path) -> str | None:
    browser = next((path for name in ("google-chrome", "google-chrome-stable", "chromium",
                                      "chromium-browser", "chrome") if (path := shutil.which(name))), None)
    if browser is None:
        return "未找到本地 Chrome/Chromium；已保留 HTML。"
    try:
        with tempfile.TemporaryDirectory(prefix=".report-print-", dir=pdf_path.parent) as directory:
            workspace = Path(directory)
            output = workspace / "report.pdf"
            command = [browser, "--headless", "--disable-gpu", "--no-sandbox",
                       "--disable-background-networking", "--disable-component-update",
                       "--disable-sync", "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                       "--host-resolver-rules=MAP * ~NOTFOUND", "--no-proxy-server", "--no-pdf-header-footer",
                       f"--user-data-dir={workspace / 'chrome'}", f"--print-to-pdf={output}",
                       html_path.as_uri()]
            process = subprocess.run(command, capture_output=True, timeout=45, check=False)
            if process.returncode != 0:
                lines = process.stderr.decode("utf-8", errors="replace").strip().splitlines()
                detail = f"：{lines[-1][:350]}" if lines else ""
                return f"Chrome/Chromium 打印失败（退出码 {process.returncode}）{detail}；已保留 HTML。"
            if not output.is_file():
                return "Chrome/Chromium 未生成 PDF；已保留 HTML。"
            with output.open("rb") as stream:
                if stream.read(5) != b"%PDF-":
                    return "Chrome/Chromium 未生成有效 PDF；已保留 HTML。"
            os.replace(output, pdf_path)
    except subprocess.TimeoutExpired:
        return "Chrome/Chromium 打印超时；已保留 HTML。"
    except OSError as exc:
        return f"无法完成 PDF 打印：{exc}；已保留 HTML。"
    return None


def render_report(run: dict, out_dir: Path, *, html_only=False) -> dict[str, str]:
    """写入验收报告。HTML 始终先写入，PDF 不可用时仍可独立查阅。"""
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    html_path = out_dir / "acceptance-report.html"
    html_path.write_text(_render_html(run), encoding="utf-8")
    result = {"html": str(html_path)}
    if not html_only:
        pdf_path = out_dir / "acceptance-report.pdf"
        error = _print_pdf(html_path, pdf_path)
        if error is None:
            result["pdf"] = str(pdf_path)
        else:
            result["error"] = error
    return result
