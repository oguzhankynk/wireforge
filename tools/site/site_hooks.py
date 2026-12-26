"""MkDocs hook: publish docs/GUIDE.md as the site's home page, write .nojekyll,
and redirect the old GUIDE/ address and the six renumbered tutorial chapters."""
from pathlib import Path

_REDIRECT = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>WireForge</title>
<link rel="canonical" href="{canonical}">
<script>location.replace("{relative}"+location.search+location.hash)</script>
<meta http-equiv="refresh" content="0; url={relative}">
</head>
<body><p>This page moved to <a href="{relative}">{canonical}</a>.</p></body>
</html>
"""

_TUTORIAL_REDIRECTS = {
    "05_tests":                 "06_tests",
    "06_versions_and_ci":       "07_versions_and_ci",
    "07_wireshark":             "08_wireshark",
    "08_ai_agents_mcp":         "09_ai_agents_mcp",
    "09_team_server":           "10_team_server",
    "10_documents_and_evidence": "11_documents_and_evidence",
}


def on_files(files, config):
    guide = files.get_file_from_path("GUIDE.md")
    if guide is None:
        raise SystemExit("site_hooks: docs/GUIDE.md not found")
    guide.dest_uri = "index.html"
    guide.url = "./"
    return files


def on_post_build(config):
    site = Path(config["site_dir"])
    base = config["site_url"].rstrip("/")

    (site / ".nojekyll").touch()

    guide = site / "GUIDE" / "index.html"
    guide.parent.mkdir(parents=True, exist_ok=True)
    guide.write_text(
        _REDIRECT.format(canonical=base + "/", relative="../"),
        encoding="utf-8",
    )

    for old, new in _TUTORIAL_REDIRECTS.items():
        target = site / "tutorial" / old / "index.html"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            _REDIRECT.format(
                canonical=f"{base}/tutorial/{new}/",
                relative=f"../{new}/",
            ),
            encoding="utf-8",
        )
