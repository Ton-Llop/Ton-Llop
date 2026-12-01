#!/usr/bin/env python3
"""Rank languages by additions in the profile owner's recent GitHub commits."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


EXTENSIONS = {
    ".astro": "Astro", ".bash": "Shell", ".c": "C", ".cc": "C++",
    ".cpp": "C++", ".cs": "C#", ".css": "CSS", ".cu": "CUDA",
    ".dart": "Dart", ".ex": "Elixir", ".exs": "Elixir", ".fish": "Shell",
    ".go": "Go", ".h": "C/C++ Headers", ".hcl": "HCL", ".hpp": "C++",
    ".hs": "Haskell", ".html": "HTML", ".java": "Java", ".jl": "Julia",
    ".js": "JavaScript", ".jsx": "JavaScript", ".kt": "Kotlin",
    ".kts": "Kotlin", ".lua": "Lua", ".mjs": "JavaScript", ".cjs": "JavaScript",
    ".php": "PHP", ".pl": "Perl", ".ps1": "PowerShell", ".py": "Python",
    ".r": "R", ".rb": "Ruby", ".rs": "Rust", ".s": "Assembly",
    ".scala": "Scala", ".scss": "SCSS", ".sh": "Shell", ".sql": "SQL",
    ".sv": "SystemVerilog", ".svelte": "Svelte", ".swift": "Swift",
    ".tf": "HCL", ".ts": "TypeScript", ".tsx": "TypeScript",
    ".v": "Verilog", ".vhd": "VHDL", ".vue": "Vue", ".zsh": "Shell",
}
FILENAMES = {"dockerfile": "Dockerfile", "containerfile": "Dockerfile",
             "makefile": "Makefile", "gnumakefile": "Makefile"}
EXCLUDED_DIRS = {"node_modules", "vendor", "dist", "build", "third_party"}
EXCLUDED_SUFFIXES = (".min.js", ".min.css", ".g.dart", ".freezed.dart", ".pb.go")
EXCLUDED_REPOSITORIES = {"biosfer-teslab/lipopotamo"}

LANGUAGE_COLORS = {
    "Python": "#428beb", "JavaScript": "#e9c34f", "TypeScript": "#5368d7",
    "Dart": "#2ab7b1", "CSS": "#a571df", "SQL": "#e38c5d", "C": "#798da9",
    "Shell": "#74b85e", "Rust": "#cf775a", "Go": "#38b4d2", "Java": "#d99944",
    "Kotlin": "#a071df", "HTML": "#df765f", "C++": "#d36893", "HCL": "#856adf",
}
FALLBACK_COLORS = ("#d36893", "#569d83", "#9d83df", "#c89b56", "#688cba")

DISCOVER = """
query($login: String!, $from: DateTime!) {
  user(login: $login) {
    contributionsCollection(from: $from) {
      commitContributionsByRepository(maxRepositories: 100) {
        repository { nameWithOwner isPrivate }
      }
    }
  }
}
"""


def request(path, token, body=None):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "profile-language-chart"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = Request(
        f"https://api.github.com{path}", headers=headers,
        data=json.dumps(body).encode() if body is not None else None,
    )
    with urlopen(req, timeout=60) as response:
        return json.load(response), 'rel="next"' in response.headers.get("Link", "")


def pages(path, token, **params):
    page = 1
    while True:
        query = urlencode(dict(params, per_page=100, page=page))
        data, has_next = request(f"{path}?{query}", token)
        yield data
        if not has_next:
            break
        page += 1


def repositories(user, since, token, private_token, extra):
    found = {}
    if private_token:
        for batch in pages("/user/repos", token, affiliation="owner,collaborator,organization_member"):
            found.update((repo["full_name"].lower(), repo["private"]) for repo in batch)
    else:
        for batch in pages(f"/users/{quote(user)}/repos", token, type="owner"):
            found.update((repo["full_name"].lower(), False) for repo in batch)
    if token:
        result, _ = request(
            "/graphql", token, {"query": DISCOVER, "variables": {"login": user, "from": since}},
        )
        if result.get("errors"):
            raise RuntimeError("GitHub could not discover contribution repositories.")
        contributions = result["data"]["user"]["contributionsCollection"]
        for item in contributions["commitContributionsByRepository"]:
            repo = item["repository"]
            found[repo["nameWithOwner"].lower()] = repo["isPrivate"]
    if private_token:
        for repo in extra.split():
            found.setdefault(repo.lower(), True)
    return found


def language(filename):
    path = PurePosixPath(filename.lower())
    if EXCLUDED_DIRS.intersection(path.parts[:-1]) or path.name.endswith(EXCLUDED_SUFFIXES):
        return None
    if path.name.startswith("dockerfile."):
        return "Dockerfile"
    return FILENAMES.get(path.name) or EXTENSIONS.get(path.suffix)


def commit_files(repo, sha, token):
    for batch in pages(f"/repos/{repo}/commits/{sha}", token):
        yield from batch.get("files", [])


def authored_commits(user, days, token, private_token, extra):
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    seen = set()
    own = f"{user}/{user}".lower()
    for repo, private in sorted(repositories(user, since, token, private_token, extra).items()):
        if repo == own or repo in EXCLUDED_REPOSITORIES or (private and not private_token):
            continue
        # A repo with no Git history responds with 409.
        try:
            commits = [
                commit for batch in pages(f"/repos/{repo}/commits", token, author=user, since=since)
                for commit in batch
            ]
        except HTTPError as error:
            if error.code == 409:
                continue
            raise
        for commit in commits:
            sha = commit["sha"]
            if sha in seen or len(commit["parents"]) > 1:
                continue
            seen.add(sha)
            yield repo, sha


def collect(user, days, token, private_token, extra):
    def additions(commit):
        repo, sha = commit
        counts = Counter()
        for file in commit_files(repo, sha, token):
            name = language(file["filename"])
            if name and file["additions"]:
                counts[name] += file["additions"]
        return counts

    counts = Counter()
    commits = list(authored_commits(user, days, token, private_token, extra))
    with ThreadPoolExecutor(max_workers=4 if token else 1) as pool:
        for commit_counts in pool.map(additions, commits):
            counts.update(commit_counts)
    return counts


def palette(dark):
    """window, title bar, ink, muted, faint cell, border, prompt, other."""
    if dark:
        return "#0d1117", "#161b22", "#e6edf3", "#7d8590", "#1f2630", "#30363d", "#7ee787", "#6e7681"
    return "#ffffff", "#f6f8fa", "#1f2328", "#656d76", "#eaeef2", "#d0d7de", "#1a7f37", "#8c959f"


def segments(counts, other_color):
    """The top eight languages and the rest, as (name, share, colour)."""
    top = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:10]
    total = sum(counts.values())
    if not total:
        return []
    result = [
        (name, value / total, LANGUAGE_COLORS.get(name, FALLBACK_COLORS[index % len(FALLBACK_COLORS)]))
        for index, (name, value) in enumerate(top)
    ]
    other = total - sum(value for _, value in top)
    if other:
        result.append(("Other", other / total, other_color))
    return result


def render(counts, days, dark, public_only=False):
    return render_segments(segments(counts, palette(dark)[7]), days, dark, public_only)


def render_segments(parts, days, dark, public_only=False):
    """The ranking as a command's output in a terminal window, in the profile's console voice.

    Each language gets an htop-style meter of cells, scaled to the top language so the
    order reads at a glance; the share beside it is the true proportion.
    """
    window, bar, ink, muted, faint, border, prompt, _ = palette(dark)
    width, left = 789, 28
    cells, cell, step = 46, 7, 9  # meter: 46 cells, 7px wide, 2px apart
    meter_x = width - left - cells * step + 2
    share_x = meter_x - 18
    row_height = 25
    first_row = 128
    rows = len(parts)
    footer_y = first_row + max(rows, 1) * row_height + 14
    height = footer_y + 30
    scope = "default branches" + (", public repositories" if public_only else "")
    summary = ", ".join(f"{name} {share:.1%}" for name, share, _ in parts)
    peak = max((share for _, share, _ in parts), default=1.0)
    mono = "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"

    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="{mono}" font-size="14" '
        'role="img" aria-labelledby="title description">',
        '<title id="title">Most used languages</title>',
        f'<desc id="description">Lines added in my commits, last {days} days, {escape(scope)}. '
        f'{escape(summary)}</desc>',
        f'<rect x=".5" y=".5" width="{width - 1}" height="{height - 1}" rx="10" '
        f'fill="{window}" stroke="{border}"/>',
        # Title bar: three quiet buttons and the session, as the terminal draws it.
        f'<path d="M.5 34.5V10.5a10 10 0 0 1 10-10h{width - 21}a10 10 0 0 1 10 10v24z" fill="{bar}"/>',
        f'<line x1=".5" y1="34.5" x2="{width - .5}" y2="34.5" stroke="{border}"/>',
    ]
    for index in range(3):
        svg.append(f'<circle cx="{20 + index * 18}" cy="17.5" r="5" fill="none" stroke="{muted}" '
                   'stroke-opacity=".6"/>')
    svg.extend([
        f'<text x="{width / 2:g}" y="22" text-anchor="middle" font-size="12" fill="{muted}">'
        'ton@homelab: ~/profile</text>',
        f'<text x="{left}" y="68"><tspan fill="{prompt}" font-weight="700">$</tspan>'
        f'<tspan fill="{ink}"> langs --since {days}d --by lines-added</tspan></text>',
        f'<text x="{left}" y="100" font-size="12" fill="{muted}" letter-spacing=".5">LANGUAGE</text>',
        f'<text x="{share_x}" y="100" font-size="12" fill="{muted}" text-anchor="end" '
        'letter-spacing=".5">SHARE</text>',
        f'<text x="{meter_x}" y="100" font-size="12" fill="{muted}" letter-spacing=".5">LINES</text>',
        f'<line x1="{left}" y1="109.5" x2="{width - left}" y2="109.5" stroke="{border}" '
        'stroke-dasharray="2 3"/>',
    ])
    if not parts:
        svg.append(f'<text x="{left}" y="{first_row}" fill="{muted}">no language data available</text>')
    for index, (name, share, color) in enumerate(parts):
        y = first_row + index * row_height
        filled = max(1, round(cells * share / peak))
        svg.append(f'<text x="{left}" y="{y}" fill="{color}" font-weight="700">{escape(name)}</text>')
        svg.append(f'<text x="{share_x}" y="{y}" fill="{ink}" text-anchor="end">{share * 100:5.1f}%</text>')
        svg.append(f'<g><title>{escape(name)} · {share:.1%}</title>')
        for number in range(cells):
            fill = color if number < filled else faint
            svg.append(f'<rect x="{meter_x + number * step}" y="{y - 11}" width="{cell}" height="13" '
                       f'rx="1.5" fill="{fill}"/>')
        svg.append('</g>')
    svg.extend([
        f'<text x="{left}" y="{footer_y}" font-size="12" fill="{muted}"># lines added in my commits, '
        f'last {days} days, {escape(scope)}</text>',
        f'<text x="{left}" y="{footer_y + 22}"><tspan fill="{prompt}" font-weight="700">$</tspan></text>',
        f'<rect x="{left + 16}" y="{footer_y + 10}" width="8" height="15" fill="{ink}" opacity=".8"/>',
        "</svg>",
    ])
    return "\n".join(svg) + "\n"


def update_readme_links(readme, output):
    original = readme.read_bytes()
    updated = original
    for mode in ("light", "dark"):
        chart = output / f"languages-{mode}.svg"
        version = sha256(chart.read_bytes()).hexdigest()[:16]
        pattern = rf'(/languages-{mode}\.svg)(?:\?v=[0-9a-f]+)?(?=")'
        updated = re.sub(pattern.encode(), rb"\1?v=" + version.encode(), updated)
    if updated != original:
        readme.write_bytes(updated)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("user")
    parser.add_argument("output", type=Path)
    parser.add_argument("--days", type=int, default=365, choices=range(1, 366), metavar="1..365")
    parser.add_argument("--readme", type=Path, help="update the language chart URLs after rendering")
    args = parser.parse_args()
    private_token = os.environ.get("LANGUAGE_STATS_TOKEN")
    try:
        counts = collect(
            args.user, args.days, private_token or os.environ.get("GITHUB_TOKEN"),
            private_token, os.environ.get("LANGUAGE_REPOSITORIES", ""),
        )
    except HTTPError as error:
        sys.exit(f"GitHub language scan failed (HTTP {error.code}).")
    except (URLError, TimeoutError, RuntimeError) as error:
        sys.exit(f"GitHub language scan failed ({type(error).__name__}).")
    for mode in ("light", "dark"):
        (args.output / f"languages-{mode}.svg").write_text(
            render(counts, args.days, dark=mode == "dark", public_only=not private_token),
            encoding="utf-8",
        )
    if args.readme:
        update_readme_links(args.readme, args.output)


if __name__ == "__main__":
    main()
