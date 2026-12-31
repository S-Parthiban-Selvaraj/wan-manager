"""Self-contained SVG charts that render as images in GitHub Markdown."""

import html
import math


COLORS = ("#2563eb", "#7c3aed", "#0891b2", "#ea580c", "#db2777", "#0d9488")
INK = "#172554"
MUTED = "#475569"


def text(svg, x, y, value, size=24, color=INK, anchor="start", weight="normal"):
    svg.append(
        f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}" '
        f'text-anchor="{anchor}" font-weight="{weight}">{html.escape(str(value))}</text>'
    )


def canvas(title, subtitle, height=900):
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="{height}" '
        f'viewBox="0 0 1600 {height}" role="img">',
        f"<title>{html.escape(title)}</title><desc>{html.escape(subtitle)}</desc>",
        f'<rect width="1600" height="{height}" rx="24" fill="#f8faff"/>',
        '<path d="M24 4 H1576" stroke="#7c3aed" stroke-width="8"/>',
        '<g font-family="system-ui, sans-serif">',
    ]
    text(svg, 60, 64, title, 38, weight="bold")
    text(svg, 60, 105, subtitle, 23, MUTED)
    return svg


def save(svg, path):
    path.write_text("\n".join(svg + ["</g></svg>\n"]))


def trend_bounds(values, percentage=False):
    minimum, maximum = min(values), max(values)
    span = max(maximum - minimum, 0.1 if percentage else 1)
    rough_step = span * 1.2 / 5
    magnitude = 10 ** math.floor(math.log10(rough_step))
    step = next(value * magnitude for value in (1, 2, 2.5, 5, 10) if value * magnitude >= rough_step)
    if not percentage:
        step = max(1, math.ceil(step))
    lower = max(0, math.floor((minimum - span * 0.1) / step) * step)
    upper = math.ceil((maximum + span * 0.1) / step) * step
    if percentage:
        upper = min(100, upper)
    return lower, upper, step


def trend(rows, key, title, color, path, percentage=False):
    values = [row[key] for row in rows]
    lower, upper, tick = trend_bounds(values, percentage)
    changed = [i for i in range(1, len(rows)) if values[i] != values[i - 1]]
    svg = canvas(
        title,
        f"{rows[0]['date']} to {rows[-1]['date']} | {len(rows):,} daily snapshots | "
        f"{len(changed)} days with a change | UTC",
    )
    unit = "%" if percentage else ""

    def display(value):
        return f"{value:,.2f}{unit}" if percentage else f"{value:,.0f}"

    delta = values[-1] - values[0]
    change = f"{delta:+.2f} percentage points" if percentage else f"{delta:+,.0f} uses" if key == "flag_uses" else f"{delta:+,.0f} flags"
    cards = (
        ("START", display(values[0]), COLORS[0]),
        ("LATEST", display(values[-1]), color),
        ("NET CHANGE", change, COLORS[4]),
    )
    for i, (label, value, fill) in enumerate(cards):
        x = 60 + i * 500
        svg.append(f'<rect x="{x}" y="132" width="475" height="105" rx="16" fill="#eef2ff"/>')
        text(svg, x + 24, 166, label, 20, MUTED)
        text(svg, x + 24, 213, value, 36, fill, weight="bold")

    left, right, top, bottom = 125, 1480, 295, 740

    def x(index):
        return left + (right - left) * index / max(1, len(rows) - 1)

    def y(value):
        return bottom - (bottom - top) * (value - lower) / (upper - lower)

    for i in range(math.floor((upper - lower) / tick + 1e-8) + 1):
        value = lower + i * tick
        position = y(value)
        svg.append(f'<path d="M{left} {position:.2f} H{right}" stroke="#dbe4f0"/>')
        label = f"{value:.2f}%" if percentage else f"{value:,.0f}"
        text(svg, left - 15, position + 8, label, 22, MUTED, "end")
    commands = [f"M{x(0):.2f} {y(values[0]):.2f}"]
    for i in range(1, len(rows)):
        commands.append(f"H{x(i):.2f} V{y(values[i]):.2f}")
    svg.append(
        f'<path d="{" ".join(commands)}" fill="none" stroke="{color}" '
        'stroke-width="4" stroke-linejoin="round"/>'
    )
    for i in sorted({0, len(rows) - 1, *changed}):
        svg.append(
            f'<circle cx="{x(i):.2f}" cy="{y(values[i]):.2f}" r="5" fill="{color}">'
            f'<title>{rows[i]["date"]}: {display(values[i])}</title></circle>'
        )
    for i in sorted({round(j * (len(rows) - 1) / 4) for j in range(5)}):
        anchor = "start" if i == 0 else "end" if i == len(rows) - 1 else "middle"
        text(svg, x(i), 785, rows[i]["date"], 22, MUTED, anchor)
    text(svg, 60, 840, "ZOOMED Y-AXIS: not necessarily zero-based. Dots mark changes; steps preserve unchanged days.", 23, color)
    text(svg, 60, 875, f"Observed range: {display(min(values))} to {display(max(values))}. No smoothing or invented intermediate values.", 22, MUTED)
    save(svg, path)


def composition(metrics, statuses, path):
    svg = canvas(
        "Source composition & owner review",
        "Current production C only | Headers and tests excluded | Percentages use actual counts",
        790,
    )
    groups = (
        (400, "SOURCE LINES", [
            ("Generic / unconditional", metrics["generic_loc"], "#0d9488"),
            ("Named-flag controlled", metrics["flag_loc"], "#7c3aed"),
            ("Other conditional", metrics["other_conditional_loc"], "#64748b"),
        ]),
        (1200, "ACTIVE FLAGS", [
            ("Owner accepted", statuses["accepted"], "#2563eb"),
            ("Pending owner review", statuses["pending"], "#d97706"),
            ("Deprecated", statuses["deprecated"], "#db2777"),
        ]),
    )
    for center, label, parts in groups:
        total = sum(value for _, value, _ in parts)
        angle = -math.pi / 2
        radius, cy = 185, 360
        svg.append(f'<circle cx="{center}" cy="{cy}" r="{radius}" fill="#e2e8f0"/>')
        for name, value, color in parts:
            if not value:
                continue
            end = angle + 2 * math.pi * value / total
            if value == total:
                svg.append(f'<circle cx="{center}" cy="{cy}" r="{radius}" fill="{color}"/>')
            else:
                x1, y1 = center + radius * math.cos(angle), cy + radius * math.sin(angle)
                x2, y2 = center + radius * math.cos(end), cy + radius * math.sin(end)
                svg.append(
                    f'<path d="M{center} {cy} L{x1:.3f} {y1:.3f} '
                    f'A{radius} {radius} 0 {int(value > total / 2)} 1 {x2:.3f} {y2:.3f} Z" '
                    f'fill="{color}"><title>{html.escape(name)}: {value:,} ({100 * value / total:.2f}%)</title></path>'
                )
            angle = end
        svg.append(f'<circle cx="{center}" cy="{cy}" r="118" fill="#f8faff"/>')
        text(svg, center, cy - 2, f"{total:,}", 48, anchor="middle", weight="bold")
        text(svg, center, cy + 40, label if total else "NO DATA", 22, MUTED, "middle")
        for i, (name, value, color) in enumerate(parts):
            y = 595 + i * 48
            svg.append(f'<rect x="{center - 330}" y="{y - 19}" width="20" height="20" rx="5" fill="{color}"/>')
            text(svg, center - 296, y, name, 23)
            text(svg, center + 335, y, f"{value:,} / {100 * value / total if total else 0:.2f}%", 23, color, "end", "bold")
    text(svg, 60, 755, "Pending is not accepted. Product/PRD and customer categories remain unknown until an owner confirms them.", 23, MUTED)
    save(svg, path)


def monthly_changes(rows, path):
    months = {row["date"][:7]: [0, 0] for row in rows}
    for previous, row in zip(rows, rows[1:]):
        delta = row["flag_uses"] - previous["flag_uses"]
        months[row["date"][:7]][0 if delta >= 0 else 1] += delta
    svg = canvas(
        "When did flag usage change?",
        "Monthly sum of positive and negative DAILY NET changes | Increases and decreases are not quality scores",
    )
    left, right, top, bottom = 125, 1500, 185, 675
    maximum = max(1, *(abs(value) for values in months.values() for value in values))
    limit = maximum * 1.15
    zero = (top + bottom) / 2
    scale = (bottom - top) / (2 * limit)
    for fraction in (-1, -0.5, 0, 0.5, 1):
        value = maximum * fraction
        y = zero - value * scale
        svg.append(f'<path d="M{left} {y:.2f} H{right}" stroke="{"#64748b" if value == 0 else "#dbe4f0"}"/>')
        text(svg, left - 15, y + 7, f"{value:+g}" if value else "0", 22, MUTED, "end")
    slot = (right - left) / len(months)
    for i, (month, (positive, negative)) in enumerate(months.items()):
        center = left + slot * (i + 0.5)
        for value, color in ((positive, "#0891b2"), (negative, "#db2777")):
            height = abs(value) * scale
            y = zero - height if value > 0 else zero
            svg.append(
                f'<rect x="{center - slot * 0.31:.2f}" y="{y:.2f}" width="{slot * 0.62:.2f}" '
                f'height="{height:.2f}" rx="3" fill="{color}">'
                f'<title>{month}: {value:+d}</title></rect>'
            )
            if value:
                text(svg, center, y - 10 if value > 0 else y + height + 25, f"{value:+d}", 20, color, "middle", "bold")
        svg.append(
            f'<text transform="translate({center:.2f},710) rotate(-50)" text-anchor="end" '
            f'font-size="20" fill="{MUTED}">{month}</text>'
        )
    text(svg, 60, 820, "BLUE = increases in daily total    PINK = decreases in daily total    Zero bars = no measured daily net changes", 23, MUTED)
    text(svg, 60, 860, "The first snapshot is a baseline, not an increase. Intraday edits can cancel out before a daily snapshot.", 23, MUTED)
    save(svg, path)


def churn_bars(files, path):
    selected = sorted(files, key=lambda row: (-row["churn"]["commits_365d"], row["path"]))[:10]
    quiet = sum(row["churn"]["commits_365d"] == 0 for row in files)
    svg = canvas(
        "Change hotspots | most frequently changed files",
        f"First-parent integration commits in the last 365 days | {quiet} of {len(files)} current files had zero changes",
    )
    maximum = max([1, *(row["churn"]["commits_365d"] for row in selected)])
    left, width = 635, 800
    for i, row in enumerate(selected):
        y = 170 + i * 60
        value = row["churn"]["commits_365d"]
        color = COLORS[i % len(COLORS)]
        text(svg, left - 20, y + 29, row["path"].rsplit("/", 1)[-1], 22, anchor="end")
        svg.append(f'<rect x="{left}" y="{y}" width="{width}" height="40" rx="8" fill="#e2e8f0"/>')
        svg.append(f'<rect x="{left}" y="{y}" width="{width * value / maximum:.2f}" height="40" rx="8" fill="{color}"/>')
        text(svg, left + width * value / maximum + 15, y + 29, value, 24, color, weight="bold")
    text(svg, 60, 825, "Bar lengths start at zero. Colors distinguish files, not severity. See the tables for 30/90-day counts and quiet files.", 23, MUTED)
    text(svg, 60, 865, "High churn is a review signal, not proof of poor quality. Historical path renames are not followed.", 23, MUTED)
    save(svg, path)
