#!/usr/bin/env python3
"""Render dns-nodelocal/README.md to index.html (relative links preserved)."""
import os
import re
import mistune

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "README.md")
OUT = os.path.join(ROOT, "index.html")

text = open(SRC, encoding="utf-8").read()


def slugify(title: str) -> str:
    t = title.replace("`", "")
    t = re.sub(r"<[^>]+>", "", t)
    t = re.sub(r"\*\*", "", t)
    t = t.strip().lower()
    t = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9 -]", "-", t)
    t = re.sub(r"[\s-]+", "-", t).strip("-")
    return t or "section"


toc = []
seen = {}
in_code = False
for line in text.split("\n"):
    if line.strip().startswith("```"):
        in_code = not in_code
        continue
    if in_code:
        continue
    m = re.match(r"^(##|###)\s+(.*)$", line)
    if m:
        title = m.group(2).strip()
        sid = slugify(title)
        n = seen.get(sid, 0)
        seen[sid] = n + 1
        if n:
            sid = f"{sid}-{n}"
        toc.append((m.group(1), title, sid))

md = mistune.create_markdown(plugins=["table", "strikethrough", "task_lists"])
body = md(text)

counter = {"i": 0}


def add_id(m):
    if counter["i"] >= len(toc):
        return m.group(0)
    sid = toc[counter["i"]][2]
    counter["i"] += 1
    return f'<h{m.group(1)} id="{sid}">{m.group(2)}</h{m.group(1)}>'


body = re.sub(r"<h([23])>(.*?)</h\1>", add_id, body, flags=re.S)


def add_target(m):
    href = m.group(1)
    if href.startswith("#"):
        return m.group(0)
    return f'<a href="{href}" target="_blank" rel="noopener"'


body = re.sub(r'<a href="([^"]+)"', add_target, body)

toc_items = []
for level, title, sid in toc:
    cls = "lvl2" if level == "##" else "lvl3"
    disp = title.replace("`", "").replace("**", "")
    toc_items.append(f'<a class="{cls}" href="#{sid}">{disp}</a>')
toc_html = "\n".join(toc_items)

CSS = """
:root{--ink:#183047;--muted:#597083;--line:#d9e4ed;--blue:#16658d;--pale:#edf7fc;--bg:#f4f7fa}
*{box-sizing:border-box}
html{scroll-behavior:smooth;scroll-padding-top:18px}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.85 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft Yahei",sans-serif}
main{max-width:1180px;margin:0 auto;padding:28px 22px 80px}
h1{font-size:30px;line-height:1.35;margin:8px 0 14px}
h2{font-size:24px;line-height:1.45;margin:42px 0 14px;padding-bottom:8px;border-bottom:1px solid var(--line)}
h3{font-size:19px;margin:30px 0 10px}
h4{font-size:17px;margin:22px 0 8px}
p{margin:12px 0}
ul,ol{margin:10px 0 10px 24px;padding:0}
li{margin:5px 0}
a{color:var(--blue);text-decoration:none}
a:hover{text-decoration:underline}
code{font:13px/1.7 ui-monospace,SFMono-Regular,Menlo,monospace;background:#e9f1f6;padding:2px 5px;border-radius:4px;overflow-wrap:anywhere}
pre{background:#102b3e;color:#e1eef5;border-radius:10px;padding:16px;overflow:auto;line-height:1.65}
pre code{background:none;color:inherit;padding:0;font-size:12.5px}
table{border-collapse:collapse;width:100%;font-size:14px;margin:16px 0;background:#fff}
th{background:#edf4f8;text-align:left;font-size:13px}
th,td{padding:10px 12px;border:1px solid var(--line);vertical-align:top}
td:first-child{font-weight:600}
blockquote{margin:16px 0;padding:10px 16px;border-left:4px solid #4d97b5;background:#f0f7fb;border-radius:0 8px 8px 0;color:#294b61}
blockquote p{margin:6px 0}
hr{border:0;border-top:1px solid var(--line);margin:30px 0}
.toc{background:#fff;border:1px solid var(--line);border-radius:12px;padding:16px 20px;margin:18px 0 26px}
.toc b{display:block;margin-bottom:8px}
.toc a{display:block;padding:3px 0;color:var(--muted)}
.toc a.lvl3{padding-left:18px;font-size:14px}
.note{background:#fff6e8;border:1px solid #f0d3a8;border-radius:10px;padding:14px 18px;margin:16px 0}
.meta{color:var(--muted);font-size:13px}
"""

html = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>cls-94kdwxfj 集群 DNS / NodeLocal 现状说明</title>
<style>{CSS}</style>
</head>
<body>
<main>
<div class="note">
本页由 <a href="README.md">README.md</a> 生成（源码为准）。
如果当前预览器里相对链接不可点，请用浏览器直接打开本文件，或在 VS Code / Typora / GitHub 中打开 README.md。
原始材料：<a href="sources/README.md">sources/</a>；整理后的证据：<a href="evidence/README.md">evidence/</a>；YAML：<a href="yaml/README.md">yaml/</a>。
</div>
<nav class="toc"><b>目录</b>
{toc_html}
</nav>
{body}
</main>
</body>
</html>
"""
open(OUT, "w", encoding="utf-8").write(html)
print(f"wrote {OUT} ({len(html)} bytes, {len(toc)} toc entries)")
