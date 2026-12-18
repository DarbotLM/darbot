"""Draw weekly routing decisions. Keep independent grades separate from exams."""
from html import escape


def svg(rows):
    height = 134 + 43 * max(1, len(rows))
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="900" height="{height}" '
        f'viewBox="0 0 900 {height}">',
        '<rect width="100%" height="100%" fill="#101922"/>',
        '<g fill="#f1f5f9" font-family="system-ui,sans-serif">',
        '<text x="24" y="36" font-size="21" font-weight="600">Local share of tagged decisions</text>',
        '<g font-size="13" fill="#b3c6d9">',
        '<text x="24" y="70">Week starting (UTC)</text><text x="176" y="70">Bucket</text>',
        '<text x="313" y="70">Local share (0–100%)</text><text x="640" y="70">Local / total</text>',
        '<text x="754" y="70">Correct / graded</text></g>',
        '<g font-family="monospace" font-size="14">',
    ]
    if not rows:
        lines.append('<text x="24" y="111">No eligible decisions recorded.</text>')
    for i, row in enumerate(rows):
        y = 110 + 43 * i
        share = row["local_percent"]
        graded = row["graded_local"]
        ratio = f'{row["correct_local"]} / {graded}' if graded else "ungraded"
        lines.extend([
            f'<text x="24" y="{y}">{escape(row["week"])}</text>',
            f'<text x="176" y="{y}">{escape(row["bucket"][:12])}</text>',
            f'<rect x="313" y="{y-13}" width="238" height="14" fill="#28384c"/>',
            f'<rect x="313" y="{y-13}" width="{share*2.38:.2f}" height="14" fill="#47cdb3"/>',
            f'<text x="564" y="{y}">{share:.1f}%</text>',
            f'<text x="640" y="{y}">{row["local"]} / {row["tagged"]}</text>',
            f'<text x="754" y="{y}">{ratio}</text>',
        ])
    lines.append('</g></g></svg>')
    return "\n".join(lines)
