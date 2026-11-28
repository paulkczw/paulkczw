#!/usr/bin/env python3
"""Render the profile README cards (assets/*.svg) from config.toml + the GitHub GraphQL API.

Stdlib only. Needs a token in GH_TOKEN (a PAT with `repo` scope if private repos
should count toward stats / be readable for the "now" card).

    GH_TOKEN=$(gh auth token) python3 .github/profile/generate.py
"""

from __future__ import annotations

import json
import os
import sys
import tomllib
import urllib.request
from datetime import date, datetime, timedelta, timezone
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = tomllib.loads((Path(__file__).parent / "config.toml").read_text())
OUT = ROOT / "assets"
NOW = datetime.now(timezone.utc)

W = 840  # card width; GitHub's README column is ~830px and scales <img> down on mobile
FONT = "'JetBrains Mono','SFMono-Regular',ui-monospace,Menlo,Consolas,'Liberation Mono',monospace"
CHAR = 0.6  # monospace advance width in em
MIN_YEAR = CONFIG.get("stats", {}).get("min_year_contributions", 20)  # smaller years get no own card

THEMES = {
    "dark": dict(
        bg="#0f0d0b", bar="#18130f", border="#2e251d", text="#efe6dd", muted="#9c8c7e",
        dim="#3b3129", accent="#ff8a3d", accent2="#ffc069", warn="#ffd166", red="#ff5f56",
        heat=["#1e1814", "#5a2a0c", "#9e440f", "#e5661a", "#ffa25c"],
    ),
    "light": dict(
        bg="#fffdfb", bar="#fbf3ec", border="#ecd9c8", text="#2a1d14", muted="#7c6a5c",
        dim="#e4d4c6", accent="#d9590b", accent2="#b7791f", warn="#b45309", red="#dc2626",
        heat=["#f6ece3", "#fed7aa", "#fdba74", "#f97316", "#c2410c"],
    ),
}
LEVELS = ["NONE", "FIRST_QUARTILE", "SECOND_QUARTILE", "THIRD_QUARTILE", "FOURTH_QUARTILE"]


# ----------------------------------------------------------------------------- data


def gql(query: str, **variables) -> dict:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        sys.exit("GH_TOKEN is not set")
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Authorization": f"bearer {token}", "User-Agent": "profile-readme-generator"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.load(resp)
    if body.get("errors") and not body.get("data"):
        sys.exit(f"GraphQL error: {body['errors']}")
    return body["data"]


def fetch() -> dict:
    user = CONFIG["user"]
    base = gql(
        """
        query($login: String!) {
          user(login: $login) {
            id createdAt
            followers { totalCount }
            repositories(ownerAffiliations: OWNER, isFork: false, first: 100) {
              totalCount
              nodes {
                isPrivate
                languages(first: 10, orderBy: {field: SIZE, direction: DESC}) {
                  edges { size node { name color } }
                }
              }
            }
            contributionsCollection {
              totalCommitContributions restrictedContributionsCount
              totalPullRequestContributions totalPullRequestReviewContributions
              totalIssueContributions
              contributionCalendar {
                totalContributions
                weeks { contributionDays { date contributionCount contributionLevel } }
              }
            }
          }
        }""",
        login=user,
    )["user"]

    since = (NOW - timedelta(weeks=12)).isoformat()
    projects = []
    for item in CONFIG.get("now", []):
        repo = None
        try:
            repo = gql(
                """
                query($owner: String!, $name: String!, $author: ID!, $since: GitTimestamp!) {
                  repository(owner: $owner, name: $name) {
                    isPrivate pushedAt url
                    primaryLanguage { name color }
                    refs(refPrefix: "refs/heads/", first: 15, orderBy: {field: TAG_COMMIT_DATE, direction: DESC}) {
                      nodes { target { ... on Commit {
                        history(since: $since, author: {id: $author}, first: 100) { nodes { oid committedDate } }
                      } } }
                    }
                  }
                }""",
                owner=item.get("owner", user), name=item["repo"], author=base["id"], since=since,
            )["repository"]
        except Exception as exc:  # unreadable repo should not break the whole render
            print(f"warn: {item['repo']}: {exc}", file=sys.stderr)
        projects.append({**item, "data": repo})
    if CONFIG.get("now_sort") == "pushed":
        projects.sort(key=lambda p: (p["data"] or {}).get("pushedAt") or "", reverse=True)
    years = []
    for y in range(int(base["createdAt"][:4]), NOW.year + 1):
        cc = gql(
            """query($login: String!, $from: DateTime!, $to: DateTime!) { user(login: $login) {
                 contributionsCollection(from: $from, to: $to) {
                   totalPullRequestContributions totalPullRequestReviewContributions
                   contributionCalendar { totalContributions
                     weeks { contributionDays { date contributionCount contributionLevel } } } } } }""",
            login=user, **{"from": f"{y}-01-01T00:00:00Z", "to": f"{y}-12-31T23:59:59Z"},
        )["user"]["contributionsCollection"]
        years.append({"year": y, "cc": cc, "total": cc["contributionCalendar"]["totalContributions"]})
    # orgs shown publicly on the profile (REST lists public memberships only)
    req = urllib.request.Request(f"https://api.github.com/users/{user}/orgs", headers={"User-Agent": "profile-readme-generator"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        public_orgs = {o["login"] for o in json.load(resp)}
    return {"user": base, "projects": projects, "timeline": fetch_timeline(base["id"]), "years": years, "public_orgs": public_orgs}


LANG_Q = "languages(first: 10, orderBy: {field: SIZE, direction: DESC}) { edges { size node { name color } } }"


def quarters_until_now(first_year: int) -> list[tuple[int, int]]:
    out, y, q = [], first_year, 1
    while (y, q) <= (NOW.year, (NOW.month - 1) // 3 + 1):
        out.append((y, q))
        y, q = (y + 1, 1) if q == 4 else (y, q + 1)
    return out


def fetch_timeline(author_id: str) -> dict:
    """Commits by quarter and language across own repos, all orgs and extra_repos."""
    cfg = CONFIG.get("timeline", {})
    repos: dict[str, dict] = {}

    def page(path: str, query: str, **kw):
        cursor = None
        while True:
            conn = gql(query, cursor=cursor, **kw)
            for key in path.split("."):
                conn = conn[key]
            yield from conn["nodes"]
            if not conn["pageInfo"]["hasNextPage"]:
                return
            cursor = conn["pageInfo"]["endCursor"]

    repo_fields = f"nameWithOwner isFork createdAt {LANG_Q}"
    org_repos = 0
    for r in page(
        "user.repositories",
        f"""query($login: String!, $cursor: String) {{ user(login: $login) {{
              repositories(first: 100, after: $cursor, ownerAffiliations: OWNER) {{
                pageInfo {{ hasNextPage endCursor }} nodes {{ {repo_fields} }} }} }} }}""",
        login=CONFIG["user"],
    ):
        repos[r["nameWithOwner"]] = r
    orgs = list(page(
        "user.organizations",
        """query($login: String!, $cursor: String) { user(login: $login) {
              organizations(first: 100, after: $cursor) { pageInfo { hasNextPage endCursor }
                nodes { login name description url websiteUrl avatarUrl(size: 96) } } } }""",
        login=CONFIG["user"],
    ))
    for org in orgs:
        for r in page(
            "organization.repositories",
            f"""query($org: String!, $cursor: String) {{ organization(login: $org) {{
                  repositories(first: 100, after: $cursor) {{
                    pageInfo {{ hasNextPage endCursor }} nodes {{ {repo_fields} }} }} }} }}""",
            org=org["login"],
        ):
            repos[r["nameWithOwner"]] = r
            org_repos += 1
    for full in cfg.get("extra_repos", []):
        o, n = full.split("/")
        r = gql(f'query($o: String!, $n: String!) {{ repository(owner: $o, name: $n) {{ {repo_fields} }} }}', o=o, n=n)
        if r["repository"]:
            repos[full] = r["repository"]
    skip = set(cfg.get("exclude_repos", []))
    repos = {k: v for k, v in repos.items() if k not in skip and not v["isFork"]}

    first_year = min(int(r["createdAt"][:4]) for r in repos.values())
    qs = quarters_until_now(first_year)
    excl = set(CONFIG["languages"].get("exclude", [])) | set(cfg.get("exclude_languages", []))
    per_q = {q: {} for q in qs}  # (y, q) -> {lang: weighted commits}
    owners: dict[str, dict] = {}  # org -> commits, first/last quarter, langs
    colors: dict[str, str] = {}
    items = list(repos.values())
    for i in range(0, len(items), 6):
        chunk = items[i : i + 6]
        parts = []
        for j, r in enumerate(chunk):
            o, n = r["nameWithOwner"].split("/")
            created = (int(r["createdAt"][:4]), (int(r["createdAt"][5:7]) - 1) // 3 + 1)
            fields = " ".join(
                f'q{y}_{q}: history(author: {{id: "{author_id}"}}, since: "{y}-{3 * q - 2:02d}-01T00:00:00Z", '
                f'until: "{y + (q == 4)}-{1 if q == 4 else 3 * q + 1:02d}-01T00:00:00Z") {{ totalCount }}'
                for y, q in qs if (y, q) >= created
            )
            if fields:
                parts.append(
                    f'r{j}: repository(owner: "{o}", name: "{n}") {{ defaultBranchRef {{ target {{ ... on Commit {{ {fields} }} }} }} }}'
                )
        if not parts:
            continue
        data = gql("{ " + " ".join(parts) + " }")
        for j, r in enumerate(chunk):
            target = (((data.get(f"r{j}") or {}).get("defaultBranchRef") or {}).get("target")) or {}
            langs = [(e["node"]["name"], e["size"], e["node"]["color"]) for e in r["languages"]["edges"] if e["node"]["name"] not in excl]
            total = sum(s for _, s, _ in langs)
            if not total:
                continue
            owner = r["nameWithOwner"].split("/")[0]
            for y, q in qs:
                n = (target.get(f"q{y}_{q}") or {}).get("totalCount", 0)
                if n and owner != CONFIG["user"]:
                    o = owners.setdefault(owner, {"commits": 0, "by_q": {}, "langs": {}})
                    o["commits"] += n
                    o["by_q"][(y, q)] = o["by_q"].get((y, q), 0) + n
                    for lang, size, color in langs:
                        o["langs"][lang] = o["langs"].get(lang, 0) + n * size / total
                for lang, size, color in langs:
                    if n:
                        per_q[(y, q)][lang] = per_q[(y, q)].get(lang, 0) + n * size / total
                        colors[lang] = color or "#888888"
    # Main phase = the run of active quarters (gaps of <= 2 quarters) with the most commits.
    # Later short bursts are reported separately as maintenance, stray commits are ignored.
    qi = lambda q: q[0] * 4 + q[1]
    for o in owners.values():
        floor = max(5, o["commits"] * 0.03)
        active = sorted(q for q, n in o["by_q"].items() if n >= floor) or sorted(o["by_q"])
        runs = [[active[0]]]
        for q in active[1:]:
            (runs[-1].append(q) if qi(q) - qi(runs[-1][-1]) <= 3 else runs.append([q]))
        main_run = max(runs, key=lambda r: sum(o["by_q"][q] for q in r))
        o["first"], o["last"] = main_run[0], main_run[-1]
        o["later"] = sorted({q[0] for r in runs if r is not main_run for q in r if q > main_run[-1]})
    start = cfg.get("start", "auto")
    if start == "auto":
        first = next((q for q in qs if sum(per_q[q].values()) > 0), qs[-1])
    else:
        first = (int(start[:4]), (int(start[5:7]) - 1) // 3 + 1)
    qs = [q for q in qs if q >= first]
    return {"quarters": qs, "per_q": {q: per_q[q] for q in qs}, "colors": colors, "orgs": [o["login"] for o in orgs], "org_info": orgs, "owners": owners,
            "repos": len(repos), "org_repos": org_repos}


# ----------------------------------------------------------------------------- helpers


def ago(ts: str | None) -> str:
    if not ts:
        return "—"
    d = NOW - datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if d < timedelta(hours=1):
        return "just now"
    if d < timedelta(days=1):
        return f"{d.seconds // 3600}h ago"
    if d < timedelta(days=60):
        return f"{d.days}d ago"
    return f"{d.days // 30}mo ago"


def uptime(created: str) -> str:
    c = datetime.fromisoformat(created.replace("Z", "+00:00"))
    months = (NOW.year - c.year) * 12 + NOW.month - c.month
    return f"{months // 12}y {months % 12}m on GitHub (since {c.year})"


def fit(s: str, px: float, size: float) -> str:
    n = int(px / (size * CHAR))
    return s if len(s) <= n else s[: max(n - 1, 0)].rstrip() + "…"


def fmt(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def streaks(days: list[dict]) -> tuple[int, int, int]:
    counts = [d["contributionCount"] for d in days]
    longest = run = 0
    for c in counts:
        run = run + 1 if c else 0
        longest = max(longest, run)
    current = 0
    tail = counts[:-1] if counts and counts[-1] == 0 else counts  # today may not have started yet
    for c in reversed(tail):
        if not c:
            break
        current += 1
    return current, longest, sum(1 for c in counts if c)


def t(x, y, s, *, size=13, fill="text", weight=400, anchor="start", extra="") -> str:
    return (
        f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" '
        f'text-anchor="{anchor}" class="{fill}"{extra}>{escape(str(s))}</text>'
    )


def window(theme: str, title: str, height: int, body: str, *, defs: str = "") -> str:
    c = THEMES[theme]
    classes = "".join(f".{k}{{fill:{v}}}" for k, v in c.items() if isinstance(v, str))
    return f"""<svg xmlns="http://www.w3.org/2000/svg" xml:space="preserve" width="{W}" height="{height}" viewBox="0 0 {W} {height}" role="img" aria-label="{escape(title)}">
<defs>{defs}<clipPath id="r"><rect width="{W}" height="{height}" rx="10"/></clipPath></defs>
<style>
text{{font-family:{FONT};dominant-baseline:auto}}
{classes}
.blink{{animation:b 1.1s steps(1) infinite}}@keyframes b{{50%{{opacity:0}}}}
.fade{{animation:f .5s ease-out backwards}}@keyframes f{{from{{opacity:0}}}}
.grow{{transform-box:fill-box;transform-origin:left;animation:g .9s cubic-bezier(.2,.7,.2,1) backwards}}@keyframes g{{from{{transform:scaleX(0)}}}}
@media (prefers-reduced-motion:reduce){{.blink,.fade,.grow{{animation:none}}}}
</style>
<g clip-path="url(#r)">
<rect width="{W}" height="{height}" class="bg"/>
<rect width="{W}" height="34" class="bar"/>
<rect y="34" width="{W}" height="1" class="border"/>
<circle cx="{W - 56}" cy="17" r="5.5" fill="#febc2e"/><circle cx="{W - 38}" cy="17" r="5.5" fill="#28c840"/><circle cx="{W - 20}" cy="17" r="5.5" fill="#ff5f57"/>
{t(W / 2, 21.5, title, size=12, fill="muted", anchor="middle")}
{body}
</g>
<rect x=".5" y=".5" width="{W - 1}" height="{height - 1}" rx="10" fill="none" stroke="{c['border']}"/>
</svg>
"""


# ----------------------------------------------------------------------------- cards

# 7x5 pixel glyphs for the neofetch "logo"
GLYPHS = {
    "P": ["11110", "10001", "10001", "11110", "10000", "10000", "10000"],
    "K": ["10001", "10010", "10100", "11000", "10100", "10010", "10001"],
}


def card_about(theme: str, d: dict) -> str:
    c = THEMES[theme]
    u = d["user"]
    repos = u["repositories"]
    public = sum(1 for r in repos["nodes"] if not r["isPrivate"])
    auto = {
        "auto:uptime": uptime(u["createdAt"]),
        "auto:repos": f"{public} public · {repos['totalCount'] - public} private · {d['timeline']['org_repos']} in {len(d['timeline']['orgs'])} orgs",
        "auto:followers": str(u["followers"]["totalCount"]),
        "auto:stack": " · ".join(recent_languages(d["timeline"], 4)),
    }

    # pixel logo
    px, gap, ox, oy = 15, 3, 44, 70
    cells = []
    for gi, ch in enumerate("PK"):
        for ry, row in enumerate(GLYPHS[ch]):
            for rx, bit in enumerate(row):
                if bit == "1":
                    x = ox + (gi * 6 + rx) * (px + gap)
                    y = oy + ry * (px + gap)
                    delay = (gi * 6 + rx + ry) * 0.03
                    cells.append(
                        f'<rect x="{x}" y="{y}" width="{px}" height="{px}" rx="2" class="accent fade" '
                        f'style="animation-delay:{delay:.2f}s"/>'
                    )
    lx = 300
    lines = CONFIG["about"]["lines"]
    y0 = 66
    head = f"{CONFIG['user']}@{CONFIG['host']}"
    body = [
        *cells,
        f'<text x="{lx}" y="{y0}" font-size="14" font-weight="700"><tspan class="accent">{CONFIG["user"]}</tspan>'
        f'<tspan class="muted">@</tspan><tspan class="accent2">{CONFIG["host"]}</tspan></text>',
        f'<rect x="{lx}" y="{y0 + 9}" width="{len(head) * 14 * CHAR:.0f}" height="1" class="dim"/>',
    ]
    for i, (k, v) in enumerate(lines):
        y = y0 + 32 + i * 21
        val = fit(auto.get(v, v), W - lx - 110 - 24, 13)
        body.append(
            f'<text x="{lx}" y="{y}" font-size="13" class="fade" style="animation-delay:{0.25 + i * 0.06:.2f}s">'
            f'<tspan class="accent" font-weight="700">{escape(k)}</tspan>'
            f'<tspan x="{lx + 96}" class="text">{escape(val)}</tspan></text>'
        )
    # neofetch colour blocks
    yb = y0 + 32 + len(lines) * 21 - 4
    for i, key in enumerate(["dim", "red", "warn", "accent", "accent2", "muted", "text"]):
        body.append(f'<rect x="{lx + i * 26}" y="{yb}" width="22" height="12" rx="2" class="{key}"/>')
    # prompt under the logo
    py = oy + 7 * (px + gap) + 34
    body.append(
        f'<text x="{ox}" y="{py}" font-size="13"><tspan class="accent">~</tspan><tspan class="muted"> $ </tspan>'
        f'<tspan class="text">neofetch</tspan></text>'
        f'<rect x="{ox + 13 * CHAR * 13:.0f}" y="{py - 11}" width="8" height="14" class="accent blink"/>'
    )
    return window(theme, f"{CONFIG['user']} — neofetch", yb + 34, "\n".join(body))


# ps-style process state per project status
STATUS = {"building": "R", "maintaining": "S", "idea": "I", "paused": "T"}


def weekly(nodes: list[dict]) -> list[int]:
    weeks = [0] * 12
    for n in nodes:
        age = (NOW - datetime.fromisoformat(n["committedDate"].replace("Z", "+00:00"))).days // 7
        if 0 <= age < 12:
            weeks[11 - age] += 1
    return weeks


def card_now(theme: str, d: dict) -> str:
    size, cw = 12.5, 12.5 * CHAR
    col = lambda n: 24 + n * cw  # character-grid columns
    S, REPO, LANG, VIS, PUSH, CMT, ACT = 0, 4, 28, 41, 47, 57, 64
    body = [
        f'<rect x="16" y="48" width="{W - 32}" height="20" class="accent"/>',
        *(t(col(c) + (cw * 5 if c == CMT else 0), 62, label, size=size, fill="bg", weight=700, anchor="end" if c == CMT else "start")
          for c, label in [(S, "S"), (REPO, "REPO"), (LANG, "LANG"), (VIS, "VIS"), (PUSH, "PUSHED"), (CMT, "12W"), (ACT, "ACTIVITY (12 weeks)")]),
    ]
    y, total, running = 90, 0, 0
    for i, p in enumerate(d["projects"]):
        r = p["data"] or {}
        seen = {}
        for ref in (r.get("refs") or {}).get("nodes", []):
            for n in (((ref.get("target") or {}).get("history")) or {}).get("nodes", []):
                seen[n["oid"]] = n
        weeks = weekly(list(seen.values()))
        total += len(seen)
        state = STATUS.get(p.get("status", "building"), "R")
        running += state == "R"
        lang = (r.get("primaryLanguage") or {}).get("name", "—")
        row = [
            t(col(S), y, state, size=size, fill="accent" if state == "R" else "muted", weight=700),
            t(col(REPO), y, fit(p["repo"], (LANG - REPO - 1) * cw, size), size=size, weight=700),
            t(col(LANG), y, fit(lang, (VIS - LANG - 1) * cw, size), size=size, fill="muted"),
            t(col(VIS), y, ("priv" if r.get("isPrivate") else "pub") if r else "?", size=size, fill="muted"),
            t(col(PUSH), y, ago(r.get("pushedAt")), size=size),
            t(col(CMT) + cw * 5, y, str(len(seen)) if r else "?", size=size, anchor="end", fill="text" if seen else "muted"),
        ]
        top = max(weeks) or 1
        for k, v in enumerate(weeks):  # one block per week on the char grid
            bh = 3 + (v / top) * 11 if v else 1.5
            row.append(f'<rect x="{col(ACT) + k * cw * 1.5:.1f}" y="{y - bh + 1:.1f}" width="{cw * 1.5 - 2:.1f}" height="{bh:.1f}" class="{"accent" if v else "dim"}"/>')
        row.append(t(col(REPO), y + 18, "└─ " + fit(p.get("desc") or "", W - 24 - col(REPO) - 3 * cw, 11.5), size=11.5, fill="muted"))
        body.append(f'<g class="fade" style="animation-delay:{0.05 + i * 0.05:.2f}s">' + "".join(row) + "</g>")
        y += 44
    body.append(f'<rect x="16" y="{y - 16}" width="{W - 32}" height="1" class="border"/>')
    body.append(
        f'<text x="24" y="{y + 4}" font-size="{size}"><tspan class="muted">Projects: </tspan><tspan class="text" font-weight="700">{len(d["projects"])}</tspan>'
        f'<tspan class="muted">, </tspan><tspan class="accent" font-weight="700">{running}</tspan><tspan class="muted"> running   Commits (12 weeks): </tspan>'
        f'<tspan class="text" font-weight="700">{fmt(total)}</tspan><tspan class="muted">   R running · S maintained</tspan></text>'
    )
    return window(theme, "~ $ ps --currently-working-on", y + 22, "\n".join(body))


def stat_tiles(theme: str, tiles: list[tuple[str, str, str]]) -> list[str]:
    body = []
    tw = (W - 48 - 3 * 12) / 4
    for i, (label, value, sub) in enumerate(tiles):
        x = 24 + i * (tw + 12)
        body.append(
            f'<g class="fade" style="animation-delay:{i * 0.08:.2f}s">'
            f'<rect x="{x:.1f}" y="52" width="{tw:.1f}" height="78" rx="8" class="bar"/>'
            f'<rect x="{x:.1f}" y="52" width="3" height="78" rx="1.5" class="{"accent" if i % 2 == 0 else "accent2"}"/>'
            + t(x + 16, 74, label.upper(), size=10.5, fill="muted", weight=700)
            + t(x + 16, 104, value, size=24, weight=700)
            + t(x + 16, 121, sub, size=11, fill="muted")
            + "</g>"
        )
    return body


def heatmap(theme: str, weeks: list[dict], hy: float) -> tuple[list[str], float]:
    c = THEMES[theme]
    cell, gap = 11, 3
    grid_w = len(weeks) * (cell + gap)
    hx = 24 + 28 + max(0, (W - 48 - 28 - grid_w) / 2)
    body = [t(24, hy - 12, "contribution heatmap", size=10.5, fill="muted", weight=700)]
    last_label = -9
    for wi, w in enumerate(weeks):
        for day in w["contributionDays"]:
            dow = date.fromisoformat(day["date"]).isoweekday() % 7  # Sun=0
            lvl = LEVELS.index(day["contributionLevel"]) if day["contributionLevel"] in LEVELS else 0
            body.append(
                f'<rect x="{hx + wi * (cell + gap):.1f}" y="{hy + dow * (cell + gap)}" width="{cell}" height="{cell}" '
                f'rx="2.5" fill="{c["heat"][lvl]}"><title>{day["date"]}: {day["contributionCount"]}</title></rect>'
            )
        first = w["contributionDays"][0]["date"]
        if first[8:10] <= "07" and wi < len(weeks) - 2 and wi - last_label >= 3:
            last_label = wi
            body.append(t(hx + wi * (cell + gap), hy + 7 * (cell + gap) + 12, date.fromisoformat(first).strftime("%b").lower(), size=10, fill="muted"))
    for i, lbl in [(1, "mon"), (3, "wed"), (5, "fri")]:
        body.append(t(hx - 8, hy + i * (cell + gap) + 9, lbl, size=9.5, fill="muted", anchor="end"))
    return body, hy + 7 * (cell + gap) + 12


def year_bars(theme: str, d: dict, hy: float) -> tuple[list[str], float]:
    """All-time: contributions per year, each bar split by that year's language mix."""
    c, tl = THEMES[theme], d["timeline"]
    years = [y for y in d["years"] if y["total"]]
    body = [t(24, hy - 12, "contributions per year · coloured by language mix", size=10.5, fill="muted", weight=700)]
    h, top = 120, max(y["total"] for y in years)
    slot = (W - 48) / len(years)
    bw = min(56, slot * 0.6)
    for i, y in enumerate(years):
        x = 24 + i * slot + (slot - bw) / 2
        bh = max(3, y["total"] / top * h)
        mix: dict[str, float] = {}
        for q in tl["quarters"]:
            if q[0] == y["year"]:
                for lang, v in tl["per_q"][q].items():
                    mix[lang] = mix.get(lang, 0) + v
        tot = sum(mix.values())
        segs, yy = [], hy + h
        for lang, v in sorted(mix.items(), key=lambda kv: -kv[1]):
            sh = v / tot * bh
            yy -= sh
            segs.append(f'<rect x="{x:.1f}" y="{yy:.1f}" width="{bw:.1f}" height="{sh:.1f}" fill="{tl["colors"].get(lang, c["muted"])}"><title>{escape(lang)}</title></rect>')
        if not segs:
            segs.append(f'<rect x="{x:.1f}" y="{hy + h - bh:.1f}" width="{bw:.1f}" height="{bh:.1f}" class="accent"/>')
        body.append(
            f'<clipPath id="yb{i}"><rect x="{x:.1f}" y="{hy + h - bh:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="4"/></clipPath>'
            f'<g clip-path="url(#yb{i})" class="fade" style="animation-delay:{i * 0.06:.2f}s">{"".join(segs)}</g>'
        )
        body.append(t(x + bw / 2, hy + h - bh - 7, fmt(y["total"]), size=11, anchor="middle", weight=700))
        body.append(t(x + bw / 2, hy + h + 18, y["year"], size=11.5, fill="muted", anchor="middle", weight=700))
    return body, hy + h + 18


def language_bar(theme: str, d: dict, quarters: list, ly: float, label: str) -> tuple[list[str], float]:
    c, tl = THEMES[theme], d["timeline"]
    totals: dict[str, list] = {}
    for q in quarters:
        for lang, v in tl["per_q"].get(q, {}).items():
            totals.setdefault(lang, [0, tl["colors"].get(lang, c["muted"])])[0] += v
    top = sorted(totals.items(), key=lambda kv: -kv[1][0])[: CONFIG["languages"].get("top", 6)]
    if not top:
        return [], ly - 30
    total = sum(v[0] for _, v in top) or 1
    body = [t(24, ly, label, size=10.5, fill="muted", weight=700)]
    bx, bw = 24, W - 48
    body.append(f'<rect x="{bx}" y="{ly + 10}" width="{bw}" height="10" rx="5" class="bar"/>')
    segs, x = [], bx
    for name, (size, color) in top:
        sw = size / total * bw
        segs.append(f'<rect x="{x:.1f}" y="{ly + 10}" width="{max(sw - 2, 1):.1f}" height="10" fill="{color}"/>')
        x += sw
    body.append(
        f'<clipPath id="lb"><rect x="{bx}" y="{ly + 10}" width="{bw}" height="10" rx="5"/></clipPath>'
        f'<g clip-path="url(#lb)"><g class="grow">{"".join(segs)}</g></g>'
    )
    lx, lyy = 24, ly + 42
    for name, (size, color) in top:
        lbl = f"{name} {size / total * 100:.1f}%"
        w = 15 + len(lbl) * 12 * CHAR
        if lx + w > W - 24:
            break
        body.append(f'<circle cx="{lx + 5}" cy="{lyy - 4}" r="5" fill="{color}"/>')
        body.append(t(lx + 15, lyy, lbl, size=12))
        lx += w + 26
    return body, lyy


def period_card(theme: str, d: dict, cc: dict, title: str, sub: str, quarters: list, lang_label: str) -> str:
    days = [day for w in cc["contributionCalendar"]["weeks"] for day in w["contributionDays"]]
    if quarters and quarters[-1] == d["timeline"]["quarters"][-1]:
        days = [x for x in days if x["date"] <= NOW.date().isoformat()]
    current, longest, active = streaks(days)
    tiles = [
        ("contributions", fmt(cc["contributionCalendar"]["totalContributions"]), sub),
        ("pull requests", fmt(cc["totalPullRequestContributions"]), f"+ {cc['totalPullRequestReviewContributions']} reviewed"),
        ("longest streak", f"{longest}d", f"current {current}d" if sub in ("last 12 months", f"in {NOW.year}") else "in a row"),
        ("active days", f"{active}", f"of {len(days)}"),
    ]
    body = stat_tiles(theme, tiles)
    hm, bottom = heatmap(theme, cc["contributionCalendar"]["weeks"], 166)
    lb, end = language_bar(theme, d, quarters, bottom + 34, lang_label)
    return window(theme, title, end + 22, "\n".join(body + hm + lb))


def card_year(theme: str, d: dict, y: dict) -> str:
    qs = [q for q in d["timeline"]["quarters"] if q[0] == y["year"]]
    return period_card(theme, d, y["cc"], f"~ $ git stats --year {y['year']}", f"in {y['year']}", qs, f"languages · {y['year']}, weighted by commits")


def card_alltime(theme: str, d: dict) -> str:
    years = d["years"]
    days = [x for y in years for w in y["cc"]["contributionCalendar"]["weeks"] for x in w["contributionDays"]]
    seen, uniq = set(), []
    for x in sorted(days, key=lambda x: x["date"]):
        if x["date"] not in seen and x["date"] <= NOW.date().isoformat():
            seen.add(x["date"]); uniq.append(x)
    _, longest, active = streaks(uniq)
    since = next((y["year"] for y in years if y["total"]), years[0]["year"])
    tiles = [
        ("contributions", fmt(sum(y["total"] for y in years)), f"since {since}"),
        ("pull requests", fmt(sum(y["cc"]["totalPullRequestContributions"] for y in years)),
         f"+ {sum(y['cc']['totalPullRequestReviewContributions'] for y in years)} reviewed"),
        ("longest streak", f"{longest}d", "in a row"),
        ("active days", fmt(active), f"best year {max(years, key=lambda y: y['total'])['year']}"),
    ]
    body = stat_tiles(theme, tiles)
    bars, bottom = year_bars(theme, d, 166)
    lb, end = language_bar(theme, d, d["timeline"]["quarters"], bottom + 34, "languages · all time, weighted by commits")
    return window(theme, "~ $ git stats --all-time", end + 22, "\n".join(body + bars + lb))


CHIP_STAT_W, CHIP_STAT_H = 112, 46


def card_chip(theme: str, label: str, value: str, active: bool) -> str:
    c = THEMES[theme]
    w, h = CHIP_STAT_W, CHIP_STAT_H
    fill, fg, sub = (c["accent"], c["bg"], c["bg"]) if active else (c["bar"], c["text"], c["muted"])
    return f"""<svg xmlns="http://www.w3.org/2000/svg" xml:space="preserve" width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img" aria-label="{escape(label)}">
<style>text{{font-family:{FONT}}}</style>
<rect x=".5" y=".5" width="{w - 1}" height="{h - 1}" rx="8" fill="{fill}" stroke="{c['accent'] if active else c['border']}"/>
<text x="{w / 2}" y="20" font-size="13" font-weight="700" text-anchor="middle" fill="{fg}">{escape(label)}</text>
<text x="{w / 2}" y="35" font-size="10.5" text-anchor="middle" fill="{sub}">{escape(value)}</text>
</svg>
"""


def recent_languages(tl: dict, n: int) -> list[str]:
    tot: dict[str, float] = {}
    for q in tl["quarters"][-4:]:
        for lang, v in tl["per_q"][q].items():
            tot[lang] = tot.get(lang, 0) + v
    return [k for k, _ in sorted(tot.items(), key=lambda kv: -kv[1])[:n]]


def ribbon(points: list[tuple[float, float, float]]) -> str:
    """Closed smooth path around a centre line; points are (x, y_centre, half_thickness)."""
    def smooth(pts):
        d = f"L{pts[0][0]:.1f},{pts[0][1]:.1f}"
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            mx = (x0 + x1) / 2
            d += f" C{mx:.1f},{y0:.1f} {mx:.1f},{y1:.1f} {x1:.1f},{y1:.1f}"
        return d
    top = [(x, y - h) for x, y, h in points]
    bot = [(x, y + h) for x, y, h in reversed(points)]
    return "M" + smooth(top)[1:] + " " + smooth(bot) + " Z"


def card_timeline(theme: str, d: dict) -> str:
    c = THEMES[theme]
    tl = d["timeline"]
    qs, per_q = tl["quarters"], tl["per_q"]
    totals: dict[str, float] = {}
    for q in qs:
        for lang, v in per_q[q].items():
            totals[lang] = totals.get(lang, 0) + v
    langs = [k for k, _ in sorted(totals.items(), key=lambda kv: -kv[1])[: CONFIG["timeline"].get("top", 7)]]

    def share(q, lang):
        s = sum(per_q[q].get(l, 0) for l in langs)
        return per_q[q].get(lang, 0) / s if s else 0

    first_used = {l: next(i for i, q in enumerate(qs) if share(q, l) > 0.02) if any(share(q, l) > 0.02 for q in qs) else len(qs) for l in langs}
    langs.sort(key=lambda l: (first_used[l], -totals[l]))

    lx, rx = 168, W - 28  # plot area
    step = (rx - lx) / max(len(qs) - 1, 1)
    xq = lambda i: lx + i * step
    q_of = lambda s: (int(s[:4]), (int(s[5:7]) - 1) // 3 + 1) if s != "now" else qs[-1]

    # eras (greedy lane assignment)
    eras, lanes = [], []
    for e in CONFIG["timeline"].get("eras", []):
        a, b = q_of(e["from"]), q_of(e["to"])
        a, b = max(a, qs[0]), min(b, qs[-1])
        if a > b:
            continue
        i0, i1 = qs.index(a), qs.index(b)
        lane = next((k for k, end in enumerate(lanes) if end < i0), len(lanes))
        if lane == len(lanes):
            lanes.append(i1)
        lanes[lane] = i1
        eras.append((i0, i1, lane, e["label"]))
    era_y0, era_h = 54, 22
    body = []
    for n, (i0, i1, lane, label) in enumerate(eras):
        x0, x1 = xq(i0) - step * 0.45, xq(i1) + step * 0.45
        y = era_y0 + lane * (era_h + 6)
        cls = ["accent", "accent2"][n % 2]
        body.append(
            f'<g class="fade" style="animation-delay:{n * 0.08:.2f}s">'
            f'<rect x="{x0:.1f}" y="{y}" width="{x1 - x0:.1f}" height="{era_h}" rx="5" class="{cls}" opacity=".14"/>'
            f'<rect x="{x0:.1f}" y="{y}" width="3" height="{era_h}" rx="1.5" class="{cls}"/>'
            + t(x0 + 10, y + 15, fit(label, x1 - x0 - 16, 11.5), size=11.5, fill="text")
            + "</g>"
        )
    body.insert(0, t(24, era_y0 + 15, "eras", size=10.5, fill="muted", weight=700))

    # language lanes
    lane_h = 34
    y0 = era_y0 + max(len(lanes), 1) * (era_h + 6) + 22
    gy0, gy1 = y0 - 10, y0 + len(langs) * lane_h - 10
    for i, (y, q) in enumerate(qs):  # year grid
        if q == 1:
            body.append(f'<rect x="{xq(i) - step / 2:.1f}" y="{era_y0 - 6}" width="1" height="{gy1 - era_y0 + 14}" class="dim" opacity=".6"/>')
            body.append(t(xq(i) - step / 2 + 6, gy1 + 22, str(y), size=12, fill="muted", weight=700))
    if qs[0][1] != 1:
        body.append(t(xq(0) - step / 2 + 2, gy1 + 22, str(qs[0][0]), size=12, fill="muted", weight=700))
    for li, lang in enumerate(langs):
        cy = y0 + li * lane_h + lane_h / 2 - 10
        color = tl["colors"].get(lang, c["muted"])
        body.append(f'<rect x="{lx - step / 2:.1f}" y="{cy:.1f}" width="{rx - lx + step:.1f}" height="1" class="dim" opacity=".5"/>')
        body.append(f'<circle cx="30" cy="{cy:.1f}" r="5" fill="{color}"/>')
        body.append(t(42, cy + 4.5, fit(lang, lx - 42 - step / 2 - 6, 12.5), size=12.5, weight=700))
        pts = [(lx - step / 2, cy, 0)] + [(xq(i), cy, max(share(q, lang) * (lane_h - 6) / 2 * 1.6, 0) if share(q, lang) > 0.01 else 0) for i, q in enumerate(qs)] + [(rx + step / 2, cy, 0)]
        pts = [(x, y, min(h, lane_h / 2 - 2)) for x, y, h in pts]
        body.append(
            f'<path d="{ribbon(pts)}" fill="{color}" fill-opacity=".85" class="grow" '
            f'style="animation-delay:{0.2 + li * 0.07:.2f}s"><title>{escape(lang)}</title></path>'
        )
    # "now" marker
    xn = xq(len(qs) - 1)
    body.append(f'<rect x="{xn:.1f}" y="{era_y0 - 6}" width="1.5" height="{gy1 - era_y0 + 14}" class="accent" opacity=".8"/>')
    body.append(t(xn, gy1 + 22, "now", size=11, fill="accent", weight=700, anchor="middle"))
    foot = gy1 + 46
    body.append(t(24, foot, f"commits per quarter by language · {tl['repos']} repos across {len(tl['orgs'])} orgs + personal", size=10.5, fill="muted"))
    return window(theme, "~ $ git log --stat --by-language --all-orgs", foot + 18, "\n".join(body))


def avatar_data_uri(url: str) -> str:
    import base64
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "profile-readme-generator"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            mime = resp.headers.get_content_type() or "image/png"
            return f"data:{mime};base64," + base64.b64encode(resp.read()).decode()
    except Exception as exc:
        print(f"warn: avatar {url}: {exc}", file=sys.stderr)
        return ""


def span(a: tuple[int, int], b: tuple[int, int]) -> str:
    return str(a[0]) if a[0] == b[0] else f"{a[0]}–{b[0]}"


def org_list(d: dict) -> list[dict]:
    """Orgs with your commits, oldest first, merged with [orgs.*] config overrides."""
    tl, cfg = d["timeline"], CONFIG.get("orgs", {})
    out = []
    for o in tl["org_info"]:
        stats = tl["owners"].get(o["login"])
        over = cfg.get(o["login"], {})
        if over.get("hide") or not (o["login"] in d["public_orgs"] or over.get("show")):
            continue
        stats = stats or {"commits": 0, "first": None, "last": None, "langs": {}}
        langs = [k for k, _ in sorted(stats["langs"].items(), key=lambda kv: -kv[1])[:2]]
        out.append({
            "login": o["login"],
            "name": over.get("name") or o["name"] or o["login"],
            "desc": over.get("desc") or o["description"] or "",
            "role": over.get("role", ""),
            "url": over.get("url") or o["url"],
            "avatar": o["avatarUrl"],
            "years": span(stats["first"], stats["last"]) if stats["first"] else "",
            "later": stats.get("later", []),
            "langs": langs,
            "commits": stats["commits"],
            "color": tl["colors"].get(langs[0]) if langs else None,
        })
    out.sort(key=lambda o: (tl["owners"].get(o["login"], {}).get("first") or (9999, 0)))
    return out


CHIP_W, CHIP_H = 272, 72


def card_org(theme: str, o: dict, avatar: str) -> str:
    c = THEMES[theme]
    w, h = CHIP_W, CHIP_H
    meta = " · ".join(x for x in [o["years"], " / ".join(o["langs"])] if x)
    sub = f"{fmt(o['commits'])} commits" + (f" · {o['role']}" if o["role"] else "")
    img = (
        f'<clipPath id="av"><rect x="16" y="16" width="40" height="40" rx="9"/></clipPath>'
        f'<image href="{avatar}" x="16" y="16" width="40" height="40" clip-path="url(#av)" preserveAspectRatio="xMidYMid slice"/>'
        if avatar else f'<rect x="16" y="16" width="40" height="40" rx="9" class="dim"/>'
    )
    return f"""<svg xmlns="http://www.w3.org/2000/svg" xml:space="preserve" width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img" aria-label="{escape(o['name'])}">
<title>{escape(o['name'])}: {escape(o['desc'])}</title>
<style>text{{font-family:{FONT}}}{"".join(f".{k}{{fill:{v}}}" for k, v in c.items() if isinstance(v, str))}</style>
<rect x=".5" y=".5" width="{w - 1}" height="{h - 1}" rx="10" class="bg" stroke="{c['border']}"/>
<rect x="1" y="14" width="3" height="{h - 28}" rx="1.5" fill="{o['color'] or c['accent']}"/>
{img}
<rect x="16.5" y="16.5" width="39" height="39" rx="8.5" fill="none" stroke="{c['border']}"/>
{t(68, 31, fit(o['name'], w - 68 - 34, 13.5), size=13.5, weight=700)}
{t(68, 48, fit(meta, w - 68 - 16, 11), size=11, fill="accent")}
{t(68, 62, fit(sub, w - 68 - 16, 10.5), size=10.5, fill="muted")}
<path d="M{w - 26} 22 l8 -8 m-6 0 h6 v6" fill="none" stroke="{c['muted']}" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
</svg>
"""


def write_org_block(orgs: list[dict]) -> None:
    """Rewrite the README section between the orgs markers with linked, tooltipped chips."""
    readme = ROOT / "README.md"
    text = readme.read_text()
    start, end = "<!-- orgs:start -->", "<!-- orgs:end -->"
    if start not in text or end not in text:
        return
    chips = []
    for o in orgs:
        lines = [" — ".join(x for x in [o["name"], o["desc"]] if x)]
        later = f" (maintenance in {', '.join(map(str, o['later']))})" if o["later"] else ""
        lines += [x for x in [o["role"] and f"Me: {o['role']}", o["years"] and f"Active: {o['years']}{later}"] if x]
        tip = "&#10;".join(escape(x, quote=True) for x in lines)  # &#10; = line break in the tooltip
        chips.append(
            f'<a href="{escape(o["url"])}" title="{tip}"><picture>'
            f'<source media="(prefers-color-scheme: dark)" srcset="assets/org-{o["login"].lower()}-dark.svg">'
            f'<img src="assets/org-{o["login"].lower()}-light.svg" alt="{escape(o["name"])}" title="{tip}" width="32.5%">'
            f"</picture></a>"
        )
    block = f"{start}\n<p>\n" + "\n".join(chips) + f"\n</p>\n{end}"
    i, j = text.index(start), text.index(end) + len(end)
    readme.write_text(text[:i] + block + text[j:])


def pic(name: str, alt: str) -> str:
    return (
        f'<picture><source media="(prefers-color-scheme: dark)" srcset="assets/{name}-dark.svg">'
        f'<img src="assets/{name}-light.svg" alt="{escape(alt)}" width="100%"></picture>'
    )


def stat_pages(d: dict) -> list[tuple[str, str, str]]:
    """(key, chip label, chip subtitle) for all-time + every year with enough activity."""
    years = [y for y in reversed(d["years"]) if y["total"] >= MIN_YEAR]
    return [("all", "all time", fmt(sum(y["total"] for y in d["years"])))] + [
        (str(y["year"]), str(y["year"]), fmt(y["total"])) for y in years
    ]


def chip_row(d: dict, prefix: str, link: callable, active: str) -> str:
    chips = []
    for key, label, _ in stat_pages(d):
        name = f"chip-{key}{'-active' if key == active else ''}"
        chips.append(
            f'<a href="{link(key)}"><picture>'
            f'<source media="(prefers-color-scheme: dark)" srcset="{prefix}assets/{name}-dark.svg">'
            f'<img src="{prefix}assets/{name}-light.svg" alt="{escape(label)}" width="13.2%"></picture></a>'
        )
    return '<p align="center">\n' + "\n".join(chips) + "\n</p>"


def stats_block(d: dict, key: str, prefix: str, link: callable) -> str:
    card = f"stats-{key}"
    label = "all time" if key == "all" else key
    return (
        '<a name="stats"></a>\n\n'
        f'<picture><source media="(prefers-color-scheme: dark)" srcset="{prefix}assets/{card}-dark.svg">'
        f'<img src="{prefix}assets/{card}-light.svg" alt="GitHub stats {escape(label)}" width="100%"></picture>\n\n'
        + chip_row(d, prefix, link, active=key)
    )


def write_stats_block(d: dict) -> None:
    """README shows the current year; every other chip opens a copy of the README
    (stats/<key>.md) where only the stats card is swapped, anchored at #stats."""
    readme = ROOT / "README.md"
    text = readme.read_text()
    start, end = "<!-- stats:start -->", "<!-- stats:end -->"
    if start not in text or end not in text:
        return
    i, j = text.index(start), text.index(end) + len(end)
    current = str(NOW.year)
    profile = f"https://github.com/{CONFIG['user']}"

    def page(key: str, in_stats_dir: bool) -> str:
        prefix = "../" if in_stats_dir else ""
        def link(k: str) -> str:  # absolute: relative links aren't reliable on the profile page
            if k == current:
                return f"{profile}#stats" if in_stats_dir else "#stats"
            return f"{profile}/{CONFIG['user']}/blob/{CONFIG.get('branch', 'main')}/stats/{k}.md#stats"
        block = f"{start}\n{stats_block(d, key, prefix, link)}\n{end}"
        out = text[:i] + block + text[j:]
        if in_stats_dir:  # rebase the README's other relative asset paths
            out = out[:i].replace('="assets/', '="../assets/') + block + out[i + len(block):].replace('="assets/', '="../assets/')
        return out

    readme.write_text(page(current, False))
    pages = ROOT / "stats"
    pages.mkdir(exist_ok=True)
    for old in pages.glob("*.md"):
        old.unlink()
    for key, _, _ in stat_pages(d):
        if key != current:
            (pages / f"{key}.md").write_text(page(key, True))


def main() -> None:
    data = fetch()
    OUT.mkdir(exist_ok=True)
    for name, fn in [("about", card_about), ("now", card_now), ("timeline", card_timeline)]:
        for theme in THEMES:
            (OUT / f"{name}-{theme}.svg").write_text(fn(theme, data))
    orgs = org_list(data)
    for old in OUT.glob("org-*.svg"):
        old.unlink()
    for o in orgs:
        av = avatar_data_uri(o["avatar"])
        for theme in THEMES:
            (OUT / f"org-{o['login'].lower()}-{theme}.svg").write_text(card_org(theme, o, av))
    write_org_block(orgs)
    for old in OUT.glob("stats-*-*.svg"):
        old.unlink()
    for theme in THEMES:
        (OUT / f"stats-all-{theme}.svg").write_text(card_alltime(theme, data))

        for y in data["years"]:
            if y["total"] >= MIN_YEAR:
                (OUT / f"stats-{y['year']}-{theme}.svg").write_text(card_year(theme, data, y))
    for old in OUT.glob("chip-*.svg"):
        old.unlink()
    for key, label, value in stat_pages(data):
        for theme in THEMES:
            for active in (False, True):
                (OUT / f"chip-{key}{'-active' if active else ''}-{theme}.svg").write_text(card_chip(theme, label, value, active))
    write_stats_block(data)
    print(f"wrote {len(list(OUT.glob('*.svg')))} cards to {OUT.relative_to(ROOT)}/")


if __name__ == "__main__":
    main()
