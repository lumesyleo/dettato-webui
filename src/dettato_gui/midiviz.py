"""钢琴卷帘：把音符画成 SVG，直观看到每个乐器轨在时间轴上的分布。"""

from __future__ import annotations

from html import escape

PALETTE = [
    "#378ADD", "#1D9E75", "#D85A30", "#7F77DD",
    "#BA7517", "#D4537E", "#639922", "#888780",
]

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def _name(pitch: int) -> str:
    return f"{NOTE_NAMES[pitch % 12]}{pitch // 12 - 1}"


def piano_roll(tracks, seconds: float, max_notes: int = 12000) -> str:
    """tracks: [{'name','is_drum','notes': ndarray(N,4)}]，返回可直接塞进 ui.html 的片段。"""
    notes: list[tuple[float, float, int, int]] = []
    colors: list[str] = []
    for i, t in enumerate(tracks):
        arr = t["notes"]
        if arr is None or len(arr) == 0:
            continue
        color = PALETTE[i % len(PALETTE)]
        step = max(1, len(arr) // max(1, max_notes // max(1, len(tracks))))
        for row in arr[::step]:
            on, off, pitch, _vel = float(row[0]), float(row[1]), int(row[2]), int(row[3])
            notes.append((on, max(off, on + 0.03), pitch, i))
            colors.append(color)

    seconds = max(float(seconds), 1.0)
    if not notes:
        return '<div class="text-sm" style="opacity:.6">没有检测到音符。</div>'

    widths = 9.0  # 每秒像素
    left, top, right, bottom = 46, 12, 16, 26
    plot_w = max(760.0, seconds * widths)
    height = 250
    plot_h = height - top - bottom

    pitches = [n[2] for n in notes]
    lo = max(21, min(pitches) - 1)
    hi = min(108, max(pitches) + 1)
    if hi - lo < 12:
        pad = (12 - (hi - lo)) / 2
        lo = max(21, int(lo - pad))
        hi = min(108, int(hi + pad))
    span = max(1, hi - lo)

    def y_of(pitch: int) -> float:
        return top + (hi - pitch) / span * plot_h

    def x_of(t: float) -> float:
        return left + min(t, seconds) / seconds * plot_w

    parts: list[str] = []
    parts.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{plot_w + left + right:.0f}" '
        f'height="{height}" viewBox="0 0 {plot_w + left + right:.0f} {height}" '
        f'style="font-family:var(--font-sans,system-ui);display:block">'
    )
    parts.append(f'<rect x="{left}" y="{top}" width="{plot_w:.0f}" height="{plot_h}" '
                 f'fill="var(--color-background-secondary,#f7f7f5)" rx="4"/>')

    # 八度分隔线 + 左侧音名
    p = (lo // 12) * 12
    while p <= hi:
        if p >= lo:
            y = y_of(p)
            parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{left + plot_w:.0f}" y2="{y:.1f}" '
                         f'stroke="var(--color-border-tertiary,#e2e1dd)" stroke-width="0.5"/>')
            parts.append(f'<text x="{left - 6}" y="{y + 3.5:.1f}" font-size="10" text-anchor="end" '
                         f'fill="var(--color-text-tertiary,#8a8a85)">{_name(p)}</text>')
        p += 12

    # 时间刻度
    step_t = 5 if seconds <= 60 else (10 if seconds <= 180 else 30)
    t = 0.0
    while t <= seconds:
        x = x_of(t)
        parts.append(f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{top + plot_h}" '
                     f'stroke="var(--color-border-tertiary,#e2e1dd)" stroke-width="0.5" stroke-dasharray="2 4"/>')
        parts.append(f'<text x="{x:.1f}" y="{height - 8}" font-size="10" text-anchor="middle" '
                     f'fill="var(--color-text-tertiary,#8a8a85)">{int(t // 60)}:{int(t % 60):02d}</text>')
        t += step_t

    for (on, off, pitch, idx), color in zip(notes, colors):
        x = x_of(on)
        w = max(2.0, x_of(off) - x)
        y = y_of(pitch)
        h = max(3.0, plot_h / span - 0.6)
        parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" '
                     f'fill="{color}" opacity="0.85" rx="1.5"/>')

    parts.append("</svg>")

    legend = "".join(
        f'<span style="display:inline-flex;align-items:center;gap:6px;margin:0 14px 6px 0;font-size:12px">'
        f'<i style="width:10px;height:10px;border-radius:2px;background:{PALETTE[i % len(PALETTE)]};display:inline-block"></i>'
        f'{escape(t["name"])}</span>'
        for i, t in enumerate(tracks) if t["notes"] is not None and len(t["notes"]) > 0
    )
    return (
        '<div>'
        f'<div style="margin-bottom:6px">{legend}</div>'
        f'<div style="overflow-x:auto;overflow-y:hidden;padding-bottom:4px">{"".join(parts)}</div>'
        "</div>"
    )
