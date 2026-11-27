# 工具

`build_html.py` 把 `../README.md` 渲染成 `../index.html`（保留相对链接，供浏览器直接打开）。

```bash
python3 build_html.py
```

依赖：Python 3 + `mistune>=3`（`pip install mistune`）。

> `README.md` 是源码；`index.html` 是生成物，改完 README 后重新运行一次即可。
