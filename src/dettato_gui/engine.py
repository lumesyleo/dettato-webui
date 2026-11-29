"""转写引擎：模型按设备缓存、阶段回调、批量处理与结果保存。"""

from __future__ import annotations

import functools
import json
import threading
import time
from pathlib import Path

from . import midiviz
from .config import output_dir
from .logging_setup import get
from .paths import ensure_dir

log = get("engine")


class Cancelled(Exception):
    """优雅取消：在当前阶段/文件结束时退出。"""


class HardStop(BaseException):
    """强制停止：由 PyThreadState_SetAsyncExc 注入到转写线程。

    继承 BaseException 是刻意的——dettato 内部有若干 `except Exception`，
    若用普通异常会被就地吞掉，注入就白做了。
    """


class Engine:
    def __init__(self) -> None:
        self._models: dict[str, object] = {}
        self._lock = threading.RLock()
        self._emit_fn = None
        self._cancel = threading.Event()
        self._hard = threading.Event()
        self._worker_ident: int | None = None
        self._worker_thread: threading.Thread | None = None
        self._batch: tuple[int, int] | None = None
        self.hard_stopped = False
        self.loaded_devices: list[str] = []

    # ---------- 与界面的通道 ----------
    def bind(self, emit_fn, cancel: threading.Event) -> None:
        self._emit_fn = emit_fn
        self._cancel = cancel

    def unbind(self) -> None:
        self._emit_fn = None

    def emit(self, kind: str, payload) -> None:
        fn = self._emit_fn
        if fn is not None:
            try:
                fn(kind, payload)
            except Exception:
                pass

    def log(self, text: str) -> None:
        self.emit("log", text)

    def _overall_text(self) -> str:
        if self._batch:
            i, n = self._batch
            return f"批量转写 · 第 {min(i, n)}/{n} 个文件"
        return "转写"

    def stage(self, label: str, frac: float) -> None:
        """阶段进度。有批量上下文时顺带折算总进度，界面上两条进度条各有各的活。"""
        frac = max(0.0, min(1.0, float(frac)))
        overall = frac
        if self._batch:
            i, n = self._batch
            overall = ((i - 1) + frac) / max(1, n)
        self.emit("progress", {
            "overall": overall, "overall_text": self._overall_text(),
            "current": frac, "current_text": label,
        })

    def batch_slot(self, index: int, total: int) -> None:
        self._batch = (index, total)
        self.stage(f"准备第 {index}/{total} 个文件", 0.02)

    def _check_cancel(self) -> None:
        if self._hard.is_set():
            raise HardStop()
        if self._cancel.is_set():
            raise Cancelled()

    def request_hard_stop(self) -> bool:
        """立刻中断正在跑的转写线程，返回是否成功发出中断。

        做法是往目标线程挂一个待抛异常（CPython 会在该线程下一次回到字节码
        循环时抛出）。torch 的单个算子是无法被打断的，但 dettato 内部是按片段
        循环推进的，所以实际生效通常在毫秒到一两秒内。
        """
        self._cancel.set()
        self._hard.set()
        ident = self._worker_ident
        worker = self._worker_thread
        # 线程可能已经收尾、ident 还被复用，先确认目标线程真的还活着再注入
        if ident is None or worker is None or not worker.is_alive():
            log.warning("强制停止：当前没有正在运行的转写线程")
            return False
        try:
            import ctypes

            res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
                ctypes.c_ulong(ident), ctypes.py_object(HardStop)
            )
        except Exception:
            log.exception("强制停止：注入中断失败")
            return False
        if res == 0:
            log.warning("强制停止：线程 %s 已退出，无需中断", ident)
            return False
        if res > 1:
            # 文档要求：命中多个线程时必须撤销，否则会误伤
            ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(ident), None)
            log.error("强制停止：中断命中 %d 个线程，已撤销", res)
            return False
        log.warning("强制停止：已向线程 %s 注入中断", ident)
        return True

    def _drop_models_after_hard_stop(self) -> None:
        """被强行打断的模型可能停在半途，直接丢掉，下次重新加载。"""
        try:
            self.unload()
            log.info("强制停止后已卸载模型缓存")
        except BaseException:  # noqa: BLE001
            log.exception("强制停止后卸载模型失败")
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.synchronize()
                torch.cuda.empty_cache()
        except BaseException:  # noqa: BLE001
            pass

    # ---------- 设备 ----------
    def detect(self) -> dict:
        import torch

        info = {
            "torch": torch.__version__,
            "cuda": torch.cuda.is_available(),
            "device_name": None,
            "vram": None,
            "cu": torch.version.cuda,
        }
        if info["cuda"]:
            try:
                info["device_name"] = torch.cuda.get_device_name(0)
                props = torch.cuda.get_device_properties(0)
                info["vram"] = f"{props.total_memory / (1024 ** 3):.1f} GB"
            except Exception:
                log.debug("读取显卡属性失败", exc_info=True)
        log.debug("torch %s（CUDA 构建 %s）· 可用 %s · %s",
                  info["torch"], info["cu"], info["cuda"], info["device_name"])
        return info

    def resolve_device(self, pref: str) -> str:
        import torch

        if pref == "cpu":
            log.info("设备：cpu（用户指定）")
            return "cpu"
        if pref == "cuda":
            if not torch.cuda.is_available():
                log.error("要求 cuda，但 torch %s 不可用（CUDA 构建 %s）", torch.__version__, torch.version.cuda)
                raise RuntimeError(
                    "当前 PyTorch 不是 CUDA 版本或未检测到可用显卡。\n"
                    "请在「环境自检」里点「换成 CUDA 版」，或先把设备切到 CPU。"
                )
            log.info("设备：cuda（用户指定）")
            return "cuda"
        dev = "cuda" if torch.cuda.is_available() else "cpu"
        log.info("设备：%s（auto，torch %s）", dev, torch.__version__)
        return dev

    # ---------- 模型 ----------
    def _instrument(self, model) -> None:
        """给四个子模型挂上阶段回调，让界面能显示进行到哪一步。"""
        stages = [
            (model.transcriber, "run", "声学转写：逐键定位音符", 0.12),
            (model.repairer, "from_run", "证据修正：删、改、补音符", 0.52),
            (model.grouper, "group", "乐器分组：分配到各轨道", 0.72),
            (model.drums, "transcribe", "鼓组识别：抽取打击乐", 0.88),
        ]
        for obj, attr, label, frac in stages:
            try:
                orig = getattr(obj, attr)
            except Exception:
                continue
            if getattr(orig, "_dettato_hooked", False):
                continue

            @functools.wraps(orig)
            def inner(*a, __orig=orig, __label=label, __frac=frac, **k):
                self._check_cancel()
                self.stage(__label, __frac)
                log.info("阶段开始：%s", __label)
                t0 = time.time()
                out = __orig(*a, **k)
                log.info("阶段完成：%s · %.1fs", __label, time.time() - t0)
                self.log(f"    {__label} 完成 · {time.time() - t0:.1f}s")
                return out

            inner._dettato_hooked = True  # type: ignore[attr-defined]
            try:
                setattr(obj, attr, inner)
            except Exception:
                pass

    def load(self, device: str):
        if device in ("auto", "", None):
            device = self.resolve_device("auto")
        with self._lock:
            if device in self._models:
                log.debug("复用已加载的模型（%s）", device)
                return self._models[device]
        self.stage(f"加载四个模型（{device}）", 0.04)
        log.info("加载模型（%s）…", device)
        t0 = time.time()
        from dettato import Dettato

        model = Dettato.from_pretrained(device)
        self._instrument(model)
        with self._lock:
            self._models[device] = model
            if device not in self.loaded_devices:
                self.loaded_devices.append(device)
        log.info("模型就绪（%s）· %.1fs", device, time.time() - t0)
        self.log(f"模型就绪 · 设备 {device} · 用时 {time.time() - t0:.1f}s")
        return model

    def unload(self) -> None:
        with self._lock:
            self._models.clear()
            self.loaded_devices.clear()
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    # ---------- 转写 ----------
    def _save(self, result, out_base: Path) -> tuple[str, str]:
        out_base.parent.mkdir(parents=True, exist_ok=True)
        midi_path = out_base.with_suffix(".mid")
        json_path = out_base.with_suffix(".json")
        try:
            result.save_midi(str(midi_path))
        except BaseException:
            # 强制停止可能正好落在写盘中途，别留下半截 MIDI
            midi_path.unlink(missing_ok=True)
            raise
        try:
            json_path.write_text(json.dumps(result.summary(), ensure_ascii=False, indent=1), encoding="utf-8")
        except BaseException:
            json_path.unlink(missing_ok=True)
            raise
        return str(midi_path), str(json_path)

    def transcribe_one(self, path: Path, out_base: Path, device: str) -> dict:
        self._check_cancel()
        device = self.resolve_device(device)
        model = self.load(device)
        self._check_cancel()
        log.info("转写开始：%s（%s）→ %s", path.name, device, out_base)
        self.stage(f"转写 {path.name}", 0.08)
        t0 = time.time()
        result = model.transcribe(str(path))
        elapsed = time.time() - t0
        midi, js = self._save(result, out_base)
        log.debug("产物：%s | %s", midi, js)

        tracks = [
            {
                "name": t.name,
                "program": None if t.is_drum else int(t.program),
                "is_drum": bool(t.is_drum),
                "count": int(len(t.notes)),
                "notes": t.notes,
            }
            for t in result.tracks
        ]
        total_notes = sum(t["count"] for t in tracks)
        log.info("转写完成：%s · 音频 %.1fs / 耗时 %.1fs · %d 音符 · %d 轨",
                 path.name, float(result.seconds), elapsed, total_notes, len(tracks))
        self.log(f"✓ {path.name} · {result.seconds:.0f}s 音频 / 用时 {elapsed:.0f}s · {total_notes} 个音符 · {len(tracks)} 条轨道")
        for t in tracks:
            tag = "打击乐" if t["is_drum"] else f"GM {t['program']}"
            self.log(f"    {t['name']}（{tag}）{t['count']} 个音")

        return {
            "name": path.stem,
            "source": str(path),
            "seconds": float(result.seconds),
            "elapsed": elapsed,
            "midi": midi,
            "json": js,
            "info": result.info,
            "tracks": tracks,
            "svg": midiviz.piano_roll(tracks, float(result.seconds)),
        }

    def run_batch(self, files: list[Path], input_root: Path | None, cfg: dict, device_pref: str) -> list[dict]:
        """逐个文件转写，每完成一个就 emit('result', ...)，便于界面增量显示。"""
        # 每次开跑都重置两个停止标志：上一次的强制停止不该污染这一次
        self._cancel.clear()
        self._hard.clear()
        self.hard_stopped = False
        self._worker_ident = threading.get_ident()
        self._worker_thread = threading.current_thread()
        log.debug("工作线程 ident=%s", self._worker_ident)
        device = self.resolve_device(device_pref)
        info = self.detect()
        if device == "cuda":
            self.log(f"设备：GPU（{info.get('device_name') or 'CUDA'}，{info.get('vram') or '显存未知'}）")
        else:
            self.log(f"设备：CPU（torch {info['torch']}）")

        out_root = output_dir(cfg)
        ensure_dir(out_root)
        results: list[dict] = []
        t_all = time.time()
        current = files[0].name if files else ""
        log.info("批量任务开始：%d 个文件 · 设备 %s · 输出 %s", len(files), device, out_root)

        try:
            for i, path in enumerate(files, start=1):
                if self._cancel.is_set():
                    log.warning("已取消，剩余 %d 个文件不再处理", len(files) - i + 1)
                    self.log("已取消，剩余文件不再处理。")
                    break
                current = path.name
                log.info("[%d/%d] %s", i, len(files), path)
                self.log(f"[{i}/{len(files)}] {path.name}")
                self.batch_slot(i, len(files))
                try:
                    if input_root and input_root.is_dir():
                        try:
                            rel = path.relative_to(input_root)
                        except ValueError:
                            rel = Path(path.name)
                        out_base = out_root / rel
                    else:
                        out_base = out_root / path.name
                    res = self.transcribe_one(path, out_base, device)
                    results.append(res)
                    self.emit("result", res)
                except Cancelled:
                    log.warning("转写被取消：%s", path.name)
                    self.log("已取消。")
                    break
                except Exception as exc:  # noqa: BLE001
                    log.exception("转写失败：%s", path.name)
                    msg = str(exc)
                    if "out of memory" in msg.lower():
                        log.error("显存不足，建议切 CPU 或缩短片段")
                        self.log("[显存不足] 建议切到 CPU，或先截取较短片段再转写。")
                    self.log(f"[失败] {path.name}：{msg}")
                    self.emit("file_error", str(path))
        except HardStop:
            self.hard_stopped = True
            log.warning("强制停止：已中断 %s", current)
            self.log("已强制停止，正在清理模型…")
            self._drop_models_after_hard_stop()
            self.log("模型已卸载，下次转写会重新加载（约几秒）。")
        finally:
            self._worker_ident = None
            self._worker_thread = None
            self._batch = None

        if self.hard_stopped:
            log.warning("批量任务被强制停止：已完成 %d 个文件", len(results))
        elif results:
            calc = sum(r["elapsed"] for r in results)
            log.info("批量任务结束：%d 个成功 · 计算 %.0fs · 总耗时 %.0fs",
                     len(results), calc, time.time() - t_all)
            self.log(f"全部完成 · {len(results)} 个文件 · {calc:.0f}s 计算时间"
                     f"（总耗时 {time.time() - t_all:.0f}s）")
        else:
            log.warning("批量任务结束：没有产出任何结果")
        if results:
            self.emit("progress", {
                "overall": 1.0,
                "overall_text": "转写完成" if not self.hard_stopped else "已停止",
                "current": 1.0,
                "current_text": f"{len(results)} 个文件已产出",
            })
        self.emit("batch_done", results)
        return results


# 整个进程共用一个引擎：模型缓存在这里，多开页面不会重复加载
_ENGINE: Engine | None = None
_ENGINE_LOCK = threading.Lock()


def get_engine() -> Engine:
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            _ENGINE = Engine()
        return _ENGINE
