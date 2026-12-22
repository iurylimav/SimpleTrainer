"""Bundle web/index.html + core.js + app.js into one file: dist/SimpleTrainer-web.html.
    python web/bundle.py
"""
from pathlib import Path

WEB = Path(__file__).resolve().parent
OUT = WEB.parent / "dist" / "SimpleTrainer-web.html"

html = (WEB / "index.html").read_text(encoding="utf-8")
for name in ("core.js", "app.js"):
    tag = f'<script src="{name}"></script>'
    assert tag in html, tag
    js = (WEB / name).read_text(encoding="utf-8").replace("</script", "<\\/script")
    html = html.replace(tag, f"<script>\n{js}\n</script>")
OUT.parent.mkdir(exist_ok=True)
OUT.write_text(html, encoding="utf-8")
print(f"Wrote {OUT} ({OUT.stat().st_size // 1024} KB)")
