"""Dettato Studio —— 音频转多轨 MIDI 的本地工作台（v2：velluwork 套壳版）。

这个文件不含任何转写逻辑。引擎、环境自检、权重下载、更新检查都在 `src/dettato_gui/`
里，和 v1 一字不差；这里只做三件事：把状态摆成面板、把点击接回函数、把进度转给任务中心。

所以判断这个壳套得好不好，标准很硬：删掉 `velluwork/` 和 `web/`，`src/` 里的东西
照样能当库用（`engine.run_batch()` 不依赖任何界面）。界面上能做的一切，本质都是
调那几个函数。

    python app.py            # 起界面
    python app.py --port 8080
"""

from __future__ import annotations

import html as _html
import shutil
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))          # velluwork 在内嵌目录里，拖进项目就能跑
sys.path.insert(0, str(ROOT / "src"))  # 业务层：dettato_gui

import velluwork as kit
from velluwork import files as kfiles

from dettato_gui import config, env_check, midiviz, updates, weights
from dettato_gui.config import apply_env, load, output_dir, weights_ready, weights_root
from dettato_gui.constants import AUDIO_EXTS, DEVICE_CHOICES
from dettato_gui.engine import get_engine
from dettato_gui.paths import find_audio, human_size, workdir

APP_VERSION = "2.0.0"

# 先把下载位置/镜像写进环境，再碰任何可能 import huggingface_hub 的代码。
# 顺序错了的话，HF 会退回用户主目录的全局缓存，下载的权重找不着。
CFG = load()
apply_env(CFG)


class _CfgStore:
    """把框架的镜像通道挂到项目自己的 app_settings.json 上。

    框架只要 get / set / ensure / save / data 五个成员。这样镜像地址和开关跟其他
    业务设置睡在同一个文件里，不会多出一个「镜像配置到底存在哪」的问题；
    业务代码读的还是 CFG，一行不用改。
    """

    def __init__(self, cfg: dict, save) -> None:
        self.data = cfg
        self._save = save

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, **kw):
        self.data.update(kw)

    def ensure(self, key, value):
        if key not in self.data:
            self.data[key] = value

    def save(self):
        self._save(self.data)


# ============================================================ 应用

st = kit.Studio(
    name="Dettato Studio",
    subtitle="音频 → 多轨 MIDI · 本地权重 · CPU / GPU 可选",
    icon="bi-music-note-beamed",
    version=APP_VERSION,
    root=ROOT,
    # 端口只在 studio.json 里管。v1 时代 app_settings.json 也有一份，改错地方
    # 既不报错也不生效，排查起来很费劲。这里的 8080 只是「首次运行的默认值」。
    settings={"port": 8080, "open_browser": True, "max_upload_mb": 512},
    # 项目自己有一个 app_settings.json，框架的设置另存一个文件，别互相洗字段
    settings_file="studio.json",
    # 首次运行按仓库里的模板生成 studio.json；模板入库、本机那份被 .gitignore 忽略
    settings_template="studio.example.json",
    # 镜像地址 + 开关存项目自己的配置（业务代码读 CFG，不用改）
    mirror_store=_CfgStore(CFG, config.save),
    # 顶栏的全局保存指向 Dettato 自己的 cfg:save：业务配置在 app_settings.json，
    # 框架的 settings:save 只认 studio.json，存不到 device / 目录 / 镜像这些。
    global_save=True,
    save_action="cfg:save",
    # 左侧纵向导航，右侧当前导航项的内容。一类卡片一页，避免挤成一列。
    pages=[
        {"id": "home", "label": "工作台", "icon": "bi-speedometer2", "group": "工作"},
        {"id": "results", "label": "转写结果", "icon": "bi-file-earmark-music", "group": "工作"},
        {"id": "single", "label": "单文件", "icon": "bi-file-earmark-play", "group": "转写"},
        {"id": "batch", "label": "批量目录", "icon": "bi-collection-play", "group": "转写"},
        {"id": "settings", "label": "运行设置", "icon": "bi-sliders", "group": "环境"},
        {"id": "env", "label": "环境自检", "icon": "bi-clipboard2-check", "group": "环境"},
        {"id": "deps", "label": "依赖更新", "icon": "bi-box-seam", "group": "环境"},
        {"id": "weights", "label": "模型权重", "icon": "bi-boxes", "group": "环境"},
        # 先占个位：设置项已按分类拆到上面各页，这项以后再启用
        {"id": "advanced", "label": "高级设置", "icon": "bi-wrench-adjustable", "group": "其他",
         "disabled": True,
         "empty": "设置项已经按分类拆到上面的导航里，这一项先留着不用；以后只放不常用的高级开关。"},
    ],
)

# 作业控制条：开始 / 停止 / 强制停止放在工作台。
# 开始默认走「单文件」模式，跨页从 single 和 cfg 取值——面板藏在别的页但没从 DOM 摘掉，
# 照样本能拿到。批量模式仍走「批量目录」页自己的「开始批量转写」。
st.jobbar(
    start={"id": "transcribe", "label": "开始转写", "icon": "bi-play-fill",
           "params": {"mode": "single"}, "from": ["single", "cfg"]},
    page="home",
    hint="任务在服务端跑：刷新页面、关标签页都不影响，重新打开还能接上进度。批量转写请到「批量目录」页开始。",
)

# 老版本把 host/port 写在 app_settings.json 里。只在 studio.json 还不存在时抄一次，
# 之后 studio.json 是唯一权威；已有 studio.json 的项目不会被覆盖。
st.settings.seed_from(ROOT / "app_settings.json", keys=["host", "port"])

st.paths.allow(output_dir(CFG))
st.paths.allow(weights_root(CFG))


# ============================================================ 辅助

def _device_text() -> str:
    pref = str(CFG.get("device") or "auto")
    try:
        info = get_engine().detect()
        if info.get("cuda"):
            vram = f" · {info['vram']}" if info.get("vram") else ""
            return f"{'GPU' if pref != 'cpu' else 'CPU（限制）'} · {info.get('device_name') or 'CUDA'}{vram}"
        return "CPU · 未检测到可用 GPU"
    except Exception:
        return DEVICE_CHOICES.get(pref, pref)


def _device_tone() -> tuple[str, str]:
    """(tone, icon)——GPU 绿、CPU 中性、强制 cuda 但没卡是红。"""
    pref = str(CFG.get("device") or "auto")
    try:
        has = bool(get_engine().detect().get("cuda"))
    except Exception:
        has = False
    if pref == "cuda" and not has:
        return "fail", "bi-exclamation-triangle"
    return ("ok", "bi-gpu-card") if has else ("", "bi-cpu")


def paint_device_badge() -> None:
    st.view.badge("device", _device_text(), *_device_tone())


def _cfg_from(values: dict, effective: bool = True) -> dict:
    """把界面上「当前值」并进配置。没点保存也生效——v1 里最坑的就是「改了源却没反应」。

    `effective=True` 时把三个镜像地址换成「实际生效值」：开关关着就是官方源。
    任务和装包都走这一路，免得把界面上那个「暂时不用」的地址拿去下载。
    保存设置要用 `effective=False`——否则用户填的地址会被官方值覆盖掉。
    """
    cfg = dict(CFG)
    for key in ("device", "weights_dir", "output_dir", "input_dir",
                "hf_endpoint", "py_index", "torch_base",
                "hf_timeout", "hf_retries", "py_timeout", "py_retries"):
        if key in values:
            val = values[key]
            if key in ("hf_timeout", "hf_retries", "py_timeout", "py_retries"):
                try:
                    val = int(val)
                except (TypeError, ValueError):
                    continue
            elif isinstance(val, str):
                val = val.strip()
            cfg[key] = val
    # 开关跟着一起收：界面上勾没勾，保存时要落盘
    for key, val in values.items():
        if key.endswith("_on") and isinstance(val, bool):
            cfg[key] = val
    if effective:
        for channel, key in (("hf", "hf_endpoint"), ("pypi", "py_index"),
                             ("torch", "torch_base")):
            try:
                cfg[key] = st.mirrors.value(channel)
            except Exception:
                pass
    return cfg


def _default_sample() -> str:
    """工作目录里放了 song.mp3 就填上——第一次用的人不该先去找音频。"""
    sample = workdir() / "song.mp3"
    return str(sample) if sample.exists() else ""


def _cfg_line() -> str:
    """设置面板折叠后那一行：设备 + 输出目录，两个最常确认的东西。"""
    dev = DEVICE_CHOICES.get(str(CFG.get("device") or "auto"), "auto")
    return f"{dev.split('（')[0]} · {output_dir(CFG)}"


def _tracks_table(tracks: list[dict]) -> str:
    rows = "".join(
        "<tr>"
        f"<td>{_html.escape(str(t['name']))}</td>"
        f"<td class='dim'>{'打击乐' if t['is_drum'] else 'GM ' + str(t['program'])}</td>"
        f"<td class='num'>{t['count']}</td>"
        "</tr>"
        for t in tracks
    )
    return (
        "<table class='tracks'><thead><tr><th>轨道</th><th>音色</th>"
        f"<th class='num'>音符</th></tr></thead><tbody>{rows}</tbody></table>"
    )


def _result_card(res: dict) -> dict:
    """引擎给的结果 → 结果面板的一张卡。SVG 钢琴卷帘直接当 body 的 html。"""
    tracks = res.get("tracks") or []
    total_notes = sum(int(t.get("count") or 0) for t in tracks)
    meta = [
        {"text": f"{float(res.get('seconds') or 0):.0f}s 音频"},
        {"text": f"用时 {float(res.get('elapsed') or 0):.0f}s"},
        {"text": f"{len(tracks)} 轨"},
        {"text": f"{total_notes} 音符"},
    ]

    info = res.get("info") or {}
    bits: list[str] = []
    notes = info.get("notes") or {}
    if notes:
        bits.append(
            f"检出 {notes.get('transcribed', '—')} · 丢弃 {notes.get('dropped', '—')} · "
            f"补齐 {notes.get('inserted', '—')} · 归轨 {notes.get('grouped', '—')}"
        )
    if info.get("tuning_cents") is not None:
        try:
            bits.append(f"音准偏差 {float(info['tuning_cents']):+.0f} 音分")
        except (TypeError, ValueError):
            pass
    drums = info.get("drums")
    if isinstance(drums, dict):
        bits.append(f"鼓击 {drums.get('hits', 0)} 次")
    elif isinstance(drums, str) and drums:
        bits.append(drums)

    body = _tracks_table(tracks)
    if res.get("svg"):
        body += f"<div class='roll'>{res['svg']}</div>"
    if bits:
        body += f"<div class='res-note'>{_html.escape(' · '.join(bits))}</div>"

    links = []
    for key, label, icon in (("midi", "MIDI", "bi-file-earmark-music"),
                             ("json", "JSON", "bi-filetype-json")):
        path = res.get(key)
        if path:
            links.append({"label": label, "href": st.file_url(path),
                          "icon": icon, "download": True})

    return {"name": res.get("name") or "结果", "meta": meta, "links": links,
            "body": {"type": "html", "html": body}}


# ============================================================ 面板

notice = st.notice(
    "setup", title="", text="", tone="warn", icon="bi-rocket-takeoff",
    col="full-top", visible=False, page="home",
    actions=[
        {"label": "补齐依赖", "id": "fix:install_deps", "icon": "bi-box-seam"},
        {"label": "安装 dettato", "id": "fix:install_dettato", "icon": "bi-github"},
        {"label": "下载权重", "id": "fix:download_weights", "icon": "bi-cloud-download"},
    ],
)

env = st.checks("env", title="环境自检", col="main", page="env")
env.panel.collapsible(collapsed=False)
# Checks 是「检查项注册表」，真正那块面板是 env.panel。这里不注册 spec（自检逻辑在
# env_check.collect 里，一次全跑），所以顺带把框架默认的「重新检测」接过来。
st.action("checks:refresh", lambda p: (refresh_checks(), {"toast": "正在重新检测"})[1])

cfg_form = st.form(
    "cfg", "运行设置", col="main", page="settings", save=True,
    fields=[
        {"type": "select", "key": "device", "label": "计算设备",
         "value": CFG.get("device") or "auto",
         "options": [{"label": v, "value": k} for k, v in DEVICE_CHOICES.items()]},
        {"type": "text", "key": "output_dir", "label": "输出目录",
         "value": CFG.get("output_dir") or "", "pick": "folder",
         "placeholder": str(workdir() / "output")},
        {"type": "text", "key": "weights_dir", "label": "权重目录",
         "value": CFG.get("weights_dir") or "", "pick": "folder",
         "placeholder": str(workdir() / "models")},
        # 三个源由框架的 mirror 通道生成：预设 + 测速 + 自动选最快 + 「启用」开关。
        # 关掉开关 = 直接用官方源，地址还留着，重新勾上就回来。
        st.mirrors.field("hf", "hf_endpoint", "权重下载源",
                         hint="填到域名即可，不要带 /api 或 /resolve。"),
        st.mirrors.field("pypi", "py_index", "Python 包源",
                         hint="作用于「补齐依赖」和换 torch。"),
        st.mirrors.field("torch", "torch_base", "PyTorch 轮子源",
                         hint="CUDA 轮子不在 PyPI 上，所以单独一个源。"),
        {"type": "number", "key": "hf_timeout", "label": "单请求超时（秒）",
         "value": int(CFG.get("hf_timeout") or 30), "min": 5, "max": 300, "step": 5},
        {"type": "number", "key": "hf_retries", "label": "每个文件重试次数",
         "value": int(CFG.get("hf_retries") or 3), "min": 1, "max": 10, "step": 1},
    ],
    hint="设置存在项目自己的 app_settings.json。改完点「保存设置」，或在任意页用顶栏的「保存全部设置」。",
)
# 单页布局下设置页只有这一张卡，默认展开才看得到字段；用户仍可手动收起。
cfg_form.collapsible(collapsed=False, summary=_cfg_line())

upd = st.list("updates", "依赖更新", col="main", page="deps", empty="点下面的「检查」对比包索引与 GitHub 提交",
              actions=[{"label": "检查", "id": "updates:check", "kind": "job", "icon": "bi-arrow-repeat"},
                       {"label": "全部更新", "id": "updates:install", "kind": "job",
                        "icon": "bi-cloud-arrow-down"}])

assets = st.list("assets", "模型权重", col="main", page="weights", empty="尚未检测",
                 actions=[{"label": "重新下载", "id": "fix:download_weights",
                           "icon": "bi-cloud-download"},
                          {"label": "本地导入", "id": "fix:import_weights",
                           "icon": "bi-box-arrow-in-down"}])

single = st.form(
    "single", "单文件", col="main", page="single",
    fields=[
        {"type": "file", "key": "upload", "label": "音频文件", "target": "path",
         "accept": ",".join(AUDIO_EXTS), "accept_label": "音频",
         "placeholder": "拖进来，或填下面的路径"},
        {"type": "text", "key": "path", "label": "", "value": _default_sample(),
         "pick": "file", "placeholder": "音频路径，例如 D:/Audio/song.mp3"},
    ],
    submit={"id": "transcribe", "label": "开始转写", "kind": "job", "icon": "bi-play-fill",
            "params": {"mode": "single"}, "from": ["single", "cfg"]},
    hint="关掉页面任务也会继续跑，重新打开能接上进度。",
)

batch = st.form(
    "batch", "批量目录", col="main", page="batch",
    fields=[
        {"type": "text", "key": "folder", "label": "音频目录（递归查找）",
         "value": str(workdir()), "pick": "folder"},
    ],
    buttons=[{"label": "扫描", "id": "scan", "icon": "bi-search"}],
    submit={"id": "transcribe", "label": "开始批量转写", "kind": "job", "icon": "bi-play-fill",
            "params": {"mode": "batch"}, "from": ["batch", "cfg"]},
)

progress = st.progress("progress", col="main", page="home", overall_label="整批进度",
                       current_label="当前阶段")
results = st.results("results", title="转写结果", col="main", page="results", empty="转写完成后，MIDI 与钢琴卷帘会出现在这里")

console = st.console(
    "console", title="终端 · 排障用", col="full", page="home", prompt=f"{workdir().name}>",
    cwd=workdir(), placeholder="pip list / nvidia-smi / python -c \"import torch;print(torch.cuda.is_available())\"",
    hint="直接敲命令在本机执行，输出回到这里。跑长任务时和转写共用同一个任务槽。",
)


# ============================================================ 刷新

_check_lock = threading.Lock()


def _check_items() -> list[dict]:
    out = []
    for c in env_check.collect(CFG):
        out.append({
            "key": c.key, "label": c.label, "status": c.status, "detail": c.detail,
            "action": f"fix:{c.action}" if c.action else None,
            "action_label": c.action_label or "修复",
        })
    return out


def _paint_assets() -> None:
    root = weights_root(CFG)
    rows = []
    for s in weights.scan(root):
        total = len(s.present) + len(s.missing)
        rows.append({
            "key": s.key,
            "label": s.label,
            "status": "ok" if s.ok else ("warn" if s.present else "fail"),
            "detail": f"{s.repo} · {human_size(s.size)}"
                      + ("" if s.ok else f" · 缺 {len(s.missing)} 个文件"),
            "value": "就绪" if s.ok else f"{len(s.present)}/{total}",
        })
    assets.set_items(rows, note=weights.summary_line(root))


def _paint_notice(items: list[dict]) -> None:
    """缺东西才出现，齐了自动消失。加载完就知道还差什么，不用点。"""
    hard = [i for i in items
            if i["status"] == "fail" and i.get("action")
            and i["key"] in ("python", "torch", "dettato", "weights")]
    if not hard:
        notice.hide()
        return
    names = "、".join(i["label"] for i in hard[:4])
    notice.show("还差点东西才能转写", f"缺：{names}。点右边补齐，装完不用重启。", tone="warn")


def _collect_and_paint() -> None:
    try:
        items = _check_items()
    except Exception as exc:  # noqa: BLE001
        env.panel.set_items([{"key": "err", "label": "自检失败", "status": "fail",
                        "detail": f"{type(exc).__name__}：{exc}"}])
        return
    env.panel.set_items(items)
    _paint_notice(items)
    try:
        _paint_assets()
    except Exception:
        pass
    try:
        paint_device_badge()
    except Exception:
        pass
    cfg_form.summary = _cfg_line()
    cfg_form.bump()


def refresh_checks(block: bool = False) -> None:
    """自检要跑 nvidia-smi、读包版本，可能秒级。动作必须快，所以默认扔后台线程：
    结果画到面板上不占 HTTP 请求时间，前端下一轮轮询就拿到了。"""
    if block:
        _collect_and_paint()
        return
    if not _check_lock.acquire(blocking=False):
        return

    def run() -> None:
        try:
            _collect_and_paint()
        finally:
            _check_lock.release()

    threading.Thread(target=run, daemon=True, name="envcheck").start()


# ============================================================ 动作

FIX_LABELS = {
    "install_deps": "安装依赖",
    "install_dettato": "安装 dettato",
    "install_torch_cuda": "换成 CUDA 版",
    "install_torch_cpu": "回退 CPU 版",
    "download_weights": "下载权重",
    "import_weights": "导入权重",
}


def _make_fix(action: str, label: str):
    def fn(params: dict) -> dict:
        if st.jobs.running() is not None:
            return {"error": "已有任务在运行，先等它结束或停止"}
        cfg = _cfg_from(params)
        st.jobs.start(
            "fix", label,
            lambda emit, cancel: env_check.apply_fix(action, cfg, emit, cancel),
            meta={"action": action},
        )
        return {"toast": f"已开始：{label}"}
    return fn


for _action, _label in FIX_LABELS.items():
    st.action(f"fix:{_action}", _make_fix(_action, _label))


def act_save(params: dict) -> dict:
    # effective=False：保存的是用户填的地址，不是「开关关掉后的官方值」。
    # 否则关一次开关再保存，用户填的镜像地址就被官方值顶掉了。
    cfg = _cfg_from(params, effective=False)
    CFG.clear()
    CFG.update(cfg)
    config.save(CFG)
    apply_env(CFG)        # 项目自己的环境（HF_HOME / DETTATO_WEIGHTS …）
    st.apply_env()        # 框架的镜像覆盖：以地址 + 开关为准，后写的赢
    st.paths.allow(output_dir(CFG))
    st.paths.allow(weights_root(CFG))
    # 把存下的值写回表单的声明值：面板若因结构变化重建，输入框才不会拿旧值当种子。
    # 只动这次发来的键——用户正在别处改、还没存的字段不碰。
    for f in cfg_form.data.get("fields", []) or []:
        k = f.get("key")
        if k and k in params:
            f["value"] = CFG.get(k)
        sw = f.get("switch_key")
        if sw and sw in params:
            f["enabled"] = bool(CFG.get(sw))
    cfg_form.summary = _cfg_line()
    cfg_form.bump()
    refresh_checks()
    scope = str((params or {}).get("scope") or "page")
    word = "全部设置" if scope == "all" else "设置"
    return {"toast": {"text": f"{word}已保存", "tone": "ok"}}


def act_scan(params: dict) -> dict:
    raw = str(params.get("folder") or "").strip().strip('"')
    root = Path(raw).expanduser()
    if not root.is_dir():
        return {"error": f"目录不存在：{root}"}
    found = find_audio(root)
    batch.note = f"找到 {len(found)} 个音频文件"
    batch.bump()
    st.view.log_line(f"扫描 {root}：{len(found)} 个音频文件")
    return {"toast": f"找到 {len(found)} 个文件"}


st.action("cfg:save", act_save)
st.action("scan", act_scan)


# ---------- 镜像测速 ----------
# 三个源的预设、测速、自动选最快和「启用」开关全部由 velluwork 的 mirror 通道提供
# （见上面 cfg_form 里的 st.mirrors.field）。这里以前有一份自己的实现，和框架各写一遍，
# 改一处忘另一处——现在只剩框架那一份。


# ============================================================ 任务

def _update_row(u) -> dict:
    tone = {
        updates.STATUS_NEW: "warn",
        updates.STATUS_MISSING: "fail",
        updates.STATUS_UNKNOWN: "warn",
        updates.STATUS_OK: "ok",
    }.get(u.status, "")
    value = ""
    if u.installed and u.latest:
        value = f"{u.installed} → {u.latest}"
    elif u.latest:
        value = u.latest
    return {"key": u.key, "label": u.label, "status": tone,
            "detail": u.detail, "value": value}


@st.job("updates:check", title="检查更新")
def job_check_updates(emit, cancel, params):
    cfg = _cfg_from(params)
    try:
        items = updates.check_all(cfg, emit)
    except Exception as exc:  # noqa: BLE001
        emit("log", f"[失败] 检查更新：{type(exc).__name__}：{exc}")
        return False
    news = sum(1 for u in items if u.status == updates.STATUS_NEW)
    upd.set_items([_update_row(u) for u in items],
                  note=f"{news} 项可更新 · 共 {len(items)} 项")
    return True


@st.job("updates:install", title="更新依赖")
def job_update_all(emit, cancel, params):
    last = updates.last_result() or {}
    pending = [u for u in (last.get("items") or [])
               if u.status == updates.STATUS_NEW and getattr(u, "actionable", False)]
    if not pending:
        emit("log", "没有可更新项。先点「检查」看看有没有新版。")
        return False
    cfg = _cfg_from(params)
    ok = updates.install(pending, cfg, emit, cancel)
    upd.set_items([_update_row(u) for u in (updates.last_result() or {}).get("items") or []])
    return ok


@st.job("transcribe", title="转写", hard=lambda: get_engine().request_hard_stop())
def job_transcribe(emit, cancel, params):
    """整个转写流程。真正的计算在 engine.run_batch 里，这里只做参数校验和事件转接。"""
    cfg = _cfg_from(params)
    mode = str(params.get("mode") or "single")

    targets: list[Path] = []
    input_root: Path | None = None

    if mode == "single":
        raw = str(params.get("path") or "").strip().strip('"')
        if not raw:
            st.view.toast("先选一个音频文件", "warn")
            raise ValueError("没有指定音频文件")
        p = Path(raw).expanduser()
        if not p.is_file():
            st.view.toast(f"文件不存在：{p}", "fail")
            raise ValueError(f"文件不存在：{p}")
        targets = [p]
    else:
        raw = str(params.get("folder") or "").strip().strip('"')
        root = Path(raw).expanduser()
        if not root.is_dir():
            st.view.toast(f"目录不存在：{root}", "fail")
            raise ValueError(f"目录不存在：{root}")
        targets = find_audio(root)
        input_root = root
        if not targets:
            st.view.toast("这个目录里没有音频文件", "warn")
            raise ValueError(f"没有音频文件：{root}")

    st.paths.allow(output_dir(cfg))
    device = str(cfg.get("device") or "auto")

    if not weights_ready(cfg):
        emit("log", "权重不完整，先下载权重…")
        ok = weights.download(
            weights_root(cfg), cfg.get("hf_endpoint"), emit, cancel,
            retries=int(cfg.get("hf_retries") or 3),
            timeout=float(cfg.get("hf_timeout") or 30),
        )
        if not ok or cancel.is_set():
            emit("log", "权重没有就绪，转写未开始。")
            return False

    engine = get_engine()

    def bridge(kind, payload):
        """引擎的事件 → 框架的事件。只有 result 要换格式，其余同名同义。"""
        if kind == "result":
            emit("result", _result_card(payload))
        elif kind == "batch_done":
            return                      # 卡片已经逐条发过，收尾事件不必再刷屏
        else:
            emit(kind, payload)

    engine.bind(bridge, cancel)
    try:
        done = engine.run_batch(targets, input_root, cfg, device)
    finally:
        engine.unbind()
    return bool(done) or engine.hard_stopped


@st.on_finish
def _after_job(job) -> None:
    # 任务结束后刷新自检与徽标（刚装完依赖、刚换完 torch 都靠这个反映出来）
    try:
        refresh_checks()
    except Exception:
        pass


# ============================================================ 启动

def _install_torch_cli(cuda: bool) -> int:
    """不启界面，直接在终端里换 torch —— 避开「界面开着、dll 被占用」的经典问题。"""
    from dettato_gui.logging_setup import get, setup

    setup(verbose=True)
    log = get("install")

    def console_emit(kind, payload) -> None:
        if kind == "log":
            log.info("%s", payload)
        elif kind == "stage":
            label, frac = payload
            log.info("── %s (%.0f%%)", label, frac * 100)

    log.info("开始%s PyTorch…", "安装 CUDA 版" if cuda else "回退 CPU 版")
    ok = env_check.install_torch(cuda, console_emit, CFG)
    log.info("结果：%s", "成功" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    # 这两个参数由 bootstrap.ps1 在装完包之后调用，走终端而不是界面
    if "--install-cuda" in sys.argv or "--install-cpu" in sys.argv:
        raise SystemExit(_install_torch_cli("--install-cuda" in sys.argv))

    try:
        _collect_and_paint()          # 首屏就有自检结果，不用等下一次轮询
    except Exception:
        pass
    raise SystemExit(st.run_from_cli())
