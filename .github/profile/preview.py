#!/usr/bin/env python3
"""Local preview of README.md as GitHub renders it — nothing is pushed.

Uses GitHub's markdown API (render only, nothing is stored) and opens the result
in your browser with a light/dark toggle.

    python3 .github/profile/preview.py            # render + open
    python3 .github/profile/preview.py --regen    # regenerate cards first (needs GH_TOKEN or gh login)
"""
import os, re, subprocess, sys, tempfile, webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if "--regen" in sys.argv:
    env = {**os.environ}
    env.setdefault("GH_TOKEN", subprocess.check_output(["gh", "auth", "token"], text=True).strip())
    subprocess.run([sys.executable, str(ROOT / ".github/profile/generate.py")], check=True, env=env)

OUT_DIR = Path(tempfile.gettempdir()) / "profile-readme-preview"
OUT_DIR.mkdir(exist_ok=True)
for old in OUT_DIR.glob("*.html"):
    old.unlink()


def out_name(md: Path) -> Path:
    return OUT_DIR / ("index.html" if md.name == "README.md" else f"stats-{md.stem}.html")


def link(md_dir: Path, target: str) -> str:
    target, _, frag = target.partition("#")
    frag = f"#{frag}" if frag else ""
    if target.startswith("https://github.com/") and target.rstrip("/").count("/") == 3:
        return out_name(ROOT / "README.md").as_uri() + frag  # profile link -> local README
    if not target:
        return frag
    m = re.match(r"https://github\.com/[^/]+/[^/]+/blob/[^/]+/(.+\.md)$", target)
    if m:  # links into this repo -> local preview page
        return out_name(ROOT / m[1]).as_uri() + frag
    if target.startswith(("http:", "https:", "mailto:")):
        return target + frag
    path = (md_dir / target).resolve()
    return (out_name(path).as_uri() if path.suffix == ".md" else path.as_uri()) + frag


def render(md: Path) -> Path:
    html = subprocess.check_output(["gh", "api", "markdown", "-f", "mode=gfm", "-F", f"text=@{md}"], text=True)
    html = re.sub(r'(src|srcset|href)="([^"]+)"', lambda m: f'{m[1]}="{link(md.parent, m[2])}"', html)
    html = html.replace('name="user-content-', 'id="')  # GitHub resolves #x to user-content-x via JS
    page = f"""<!doctype html><html><head><meta charset="utf-8"><title>README preview</title>
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/github-markdown-css/5.5.1/github-markdown.min.css">
    <style>
     body{{margin:0;background:#fff}} body.dark{{background:#0d1117}}
     .wrap{{max-width:1012px;margin:24px auto;padding:0 16px}}
     .box{{border:1px solid #d0d7de;border-radius:6px;padding:24px 32px}} .dark .box{{border-color:#30363d}}
     .head{{font:600 14px system-ui;color:#656d76;margin-bottom:8px;display:flex;justify-content:space-between;align-items:center}}
     button{{font:inherit;padding:4px 10px;border-radius:6px;border:1px solid #d0d7de;background:#f6f8fa;cursor:pointer}}
     .dark button{{background:#21262d;color:#c9d1d9;border-color:#30363d}}
     .narrow .wrap{{max-width:420px}}
    </style></head><body>
    <div class="wrap"><div class="head"><span>paulkczw / README.md — local preview</span>
    <span><button onclick="document.body.classList.toggle('narrow')">mobile</button>
    <button id="t">toggle theme</button></span></div>
    <div class="box"><article class="markdown-body">{html}</article></div></div>
    <script>
    const art=document.querySelector('.markdown-body');
    function apply(dark){{
      document.body.classList.toggle('dark',dark);
      art.setAttribute('data-theme',dark?'dark':'light');
      art.style.colorScheme=dark?'dark':'light';
      // <picture> follows the OS theme; force the matching source for the preview
      document.querySelectorAll('picture').forEach(p=>{{
        const s=p.querySelector('source'),i=p.querySelector('img');
        i.dataset.light ??= i.src;
        i.srcset = dark ? s.srcset : i.dataset.light;
      }});
    }}
    let dark=matchMedia('(prefers-color-scheme: dark)').matches; apply(dark);
    document.getElementById('t').onclick=()=>apply(dark=!dark);
    </script></body></html>"""
    dest = out_name(md)
    dest.write_text(page)
    return dest


out = render(ROOT / "README.md")
for md in sorted((ROOT / "stats").glob("*.md")):
    render(md)
print(out)
if "--no-open" not in sys.argv:
    webbrowser.open(out.as_uri())
