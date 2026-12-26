"""MkDocs hook: publish docs/GUIDE.md as the site's home page and redirect the old GUIDE/ address."""
from pathlib import Path

REDIRECT = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>WireForge user guide</title>
<link rel="canonical" href="{url}">
<script>location.replace("../"+location.search+location.hash)</script>
<meta http-equiv="refresh" content="0; url=../">
</head>
<body><p>The WireForge user guide moved to <a href="../">{url}</a>.</p></body>
</html>
"""

def on_files(files, config):
    guide = files.get_file_from_path("GUIDE.md")
    if guide is None:
        raise SystemExit("site_hooks: docs/GUIDE.md not found")
    guide.dest_uri = "index.html"
    guide.url = "./"
    return files

def on_post_build(config):
    target = Path(config["site_dir"]) / "GUIDE" / "index.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(REDIRECT.format(url=config["site_url"]), encoding="utf-8")
