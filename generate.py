import calendar
import datetime
import html
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).parent
LINE_WIDTH = 58  # Character width of the right-hand info panel

THEMES = {
    "dark": {
        "bg": "#161b22",
        "text": "#c9d1d9",
        "key": "#ffa657",
        "value": "#a5d6ff",
        "dot": "#484f58",
        "add": "#3fb950",
        "del": "#f85149",
    },
    "light": {
        "bg": "#f6f8fa",
        "text": "#24292f",
        "key": "#953800",
        "value": "#0a3069",
        "dot": "#8c959f",
        "add": "#1a7f37",
        "del": "#cf222e",
    },
}


def esc(s: str) -> str:
    return html.escape(s, quote=False)


def format_uptime(birthday_str: str) -> str:
    born = datetime.date.fromisoformat(birthday_str)
    today = datetime.date.today()
    years = today.year - born.year
    months = today.month - born.month
    days = today.day - born.day

    if days < 0:
        months -= 1
        prev_month = today.month - 1 or 12
        prev_year = today.year if today.month > 1 else today.year - 1
        days += calendar.monthrange(prev_year, prev_month)[1]
    if months < 0:
        years -= 1
        months += 12

    y_unit = "year" if years == 1 else "years"
    m_unit = "month" if months == 1 else "months"
    d_unit = "day" if days == 1 else "days"
    return f"{years} {y_unit}, {months} {m_unit}, {days} {d_unit}"


def rest_get(url: str, token: str | None = None) -> tuple[int, object]:
    headers = {
        "User-Agent": "github-profile-readme-generator",
        "Accept": "application/vnd.github+json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = resp.read().decode("utf-8")
        return resp.status, json.loads(body) if body else None


def graphql_query(token: str, query: str, variables: dict) -> dict:
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode("utf-8"),
        headers={
            "Authorization": f"bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "github-profile-readme-generator",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
        if "errors" in payload:
            raise RuntimeError(payload["errors"])
        return payload["data"]


def fetch_loc_via_rest(repo_names: list[str], username: str, token: str | None) -> tuple[int, int]:
    loc_add = 0
    loc_del = 0
    uname_low = username.lower()
    # Limit to 25 repos when unauthenticated to stay under 60 req/hr public rate limit
    targets = repo_names if token else repo_names[:25]

    pending: list[str] = []

    def process_contributors(contributors: object) -> None:
        nonlocal loc_add, loc_del
        if isinstance(contributors, list):
            for entry in contributors:
                author = (entry.get("author") or {}).get("login", "")
                if author.lower() == uname_low:
                    for week in entry.get("weeks", []):
                        loc_add += week.get("a", 0)
                        loc_del += week.get("d", 0)

    # Pass 1: collect immediate 200s and trigger GitHub's async stats cache for 202s
    for full_name in targets:
        url = f"https://api.github.com/repos/{full_name}/stats/contributors"
        try:
            status, contributors = rest_get(url, token)
            if status == 202:
                pending.append(full_name)
            else:
                process_contributors(contributors)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                return loc_add, loc_del
        except urllib.error.URLError:
            pass

    # Pass 2: retry repos that returned 202 after giving GitHub time to compute cache
    if pending:
        time.sleep(3.5)
        for full_name in pending:
            url = f"https://api.github.com/repos/{full_name}/stats/contributors"
            try:
                status, contributors = rest_get(url, token)
                if status == 200:
                    process_contributors(contributors)
            except urllib.error.HTTPError as e:
                if e.code in (403, 429):
                    break
            except urllib.error.URLError:
                pass

    return loc_add, loc_del


def fetch_github_stats_graphql(username: str, token: str) -> dict:
    user_query = """
    query($login: String!) {
      user(login: $login) {
        followers { totalCount }
        repositories(first: 100, ownerAffiliations: OWNER, isFork: false, orderBy: {field: PUSHED_AT, direction: DESC}) {
          totalCount
          nodes {
            nameWithOwner
            stargazers { totalCount }
          }
        }
        repositoriesContributedTo(first: 1, contributionTypes: [COMMIT, ISSUE, PULL_REQUEST, REPOSITORY]) {
          totalCount
        }
        contributionsCollection {
          contributionYears
        }
      }
    }
    """
    data = graphql_query(token, user_query, {"login": username})
    user = data["user"]

    repos_total = user["repositories"]["totalCount"]
    contributed_total = user["repositoriesContributedTo"]["totalCount"]
    followers_total = user["followers"]["totalCount"]

    repo_nodes = user["repositories"]["nodes"]
    stars_total = sum(r["stargazers"]["totalCount"] for r in repo_nodes)
    repo_names = [r["nameWithOwner"] for r in repo_nodes]

    # Sum commits across all contribution years
    commits_total = 0
    years = user["contributionsCollection"]["contributionYears"]
    year_query = """
    query($login: String!, $from: DateTime!, $to: DateTime!) {
      user(login: $login) {
        contributionsCollection(from: $from, to: $to) {
          totalCommitContributions
          restrictedContributionsCount
        }
      }
    }
    """
    for yr in years:
        ydata = graphql_query(
            token,
            year_query,
            {
                "login": username,
                "from": f"{yr}-01-01T00:00:00Z",
                "to": f"{yr}-12-31T23:59:59Z",
            },
        )
        cc = ydata["user"]["contributionsCollection"]
        commits_total += cc["totalCommitContributions"] + cc["restrictedContributionsCount"]

    loc_add, loc_del = fetch_loc_via_rest(repo_names, username, token)
    loc_net = max(0, loc_add - loc_del)
    return {
        "repos": f"{repos_total:,}",
        "contributed": f"{max(contributed_total, repos_total):,}",
        "stars": f"{stars_total:,}",
        "commits": f"{commits_total:,}",
        "followers": f"{followers_total:,}",
        "loc_total": f"{loc_net:,}",
        "loc_add": f"{loc_add:,}",
        "loc_del": f"{loc_del:,}",
    }


def fetch_github_stats_rest(username: str, token: str | None = None) -> dict:
    _, user = rest_get(f"https://api.github.com/users/{username}", token)
    _, repos = rest_get(
        f"https://api.github.com/users/{username}/repos?per_page=100&sort=pushed&type=owner",
        token,
    )
    own_repos = [r for r in repos if not r.get("fork")]
    stars = sum(r.get("stargazers_count", 0) for r in own_repos)
    repo_names = [r["full_name"] for r in own_repos]

    # Total commits via GitHub Search API
    commits_total = 0
    try:
        _, search = rest_get(
            f"https://api.github.com/search/commits?q=author:{username}",
            token,
        )
        commits_total = search.get("total_count", 0)
    except (urllib.error.URLError, KeyError):
        pass

    loc_add, loc_del = fetch_loc_via_rest(repo_names, username, token)
    loc_net = max(0, loc_add - loc_del)
    repos_count = user.get("public_repos", len(own_repos))

    return {
        "repos": f"{repos_count:,}",
        "contributed": f"{repos_count:,}",
        "stars": f"{stars:,}",
        "commits": f"{commits_total:,}",
        "followers": f"{user.get('followers', 0):,}",
        "loc_total": f"{loc_net:,}",
        "loc_add": f"{loc_add:,}",
        "loc_del": f"{loc_del:,}",
    }


def make_kv_tspan(key: str, value: str, width: int = LINE_WIDTH) -> str:
    prefix_len = 2 + len(key) + 2  # ". " + key + ": "
    dots_count = max(2, width - prefix_len - len(value) - 1)
    dots = "." * dots_count
    return (
        f'<tspan class="cc">. </tspan>'
        f'<tspan class="key">{esc(key)}</tspan>'
        f'<tspan class="cc">: {dots} </tspan>'
        f'<tspan class="value">{esc(value)}</tspan>'
    )


def make_section_header(title: str, width: int = LINE_WIDTH, leading_dash: bool = True) -> str:
    if leading_dash:
        prefix = f"- {title} "
        dashes = "-" * max(3, width - len(prefix))
        return f'<tspan class="cc">- </tspan>{esc(title)} <tspan class="cc">{dashes}</tspan>'
    prefix = f"{title} "
    dashes = "-" * max(3, width - len(prefix))
    return f'{esc(title)} <tspan class="cc">{dashes}</tspan>'


def make_split_stat(
    left_key: str,
    left_val_markup: str,
    left_val_len: int,
    right_key: str,
    right_val: str,
    width: int = LINE_WIDTH,
) -> str:
    left_w = 37
    right_w = width - left_w - 3

    l_prefix = 2 + len(left_key) + 2
    l_dots = "." * max(2, left_w - l_prefix - left_val_len - 1)

    r_prefix = len(right_key) + 2
    r_dots = "." * max(2, right_w - r_prefix - len(right_val) - 1)

    return (
        f'<tspan class="cc">. </tspan>'
        f'<tspan class="key">{esc(left_key)}</tspan>'
        f'<tspan class="cc">: {l_dots} </tspan>'
        f'{left_val_markup}'
        f'<tspan class="cc"> | </tspan>'
        f'<tspan class="key">{esc(right_key)}</tspan>'
        f'<tspan class="cc">: {r_dots} </tspan>'
        f'<tspan class="value">{esc(right_val)}</tspan>'
    )


def build_svg(config: dict, ascii_lines: list[str], theme_name: str) -> str:
    t = THEMES[theme_name]
    stats = config["github_stats"]

    right_lines: list[str] = []
    right_lines.append(make_section_header(config["header"], leading_dash=False))
    for item in config["system"]:
        val = format_uptime(config["birthday"]) if item["value"] == "auto" else item["value"]
        right_lines.append(make_kv_tspan(item["key"], val))
    right_lines.append("")
    for item in config["languages"]:
        right_lines.append(make_kv_tspan(item["key"], item["value"]))
    right_lines.append("")
    for item in config["hobbies"]:
        right_lines.append(make_kv_tspan(item["key"], item["value"]))
    right_lines.append("")
    right_lines.append(make_section_header("Contact", leading_dash=True))
    for item in config["contact"]:
        right_lines.append(make_kv_tspan(item["key"], item["value"]))
    right_lines.append("")
    right_lines.append(make_section_header("GitHub Stats", leading_dash=True))

    repos_plain = f'{stats["repos"]} {{Contributed: {stats["contributed"]}}}'
    repos_markup = (
        f'<tspan class="value">{esc(stats["repos"])}</tspan>'
        f' <tspan class="key">{{Contributed: </tspan>'
        f'<tspan class="value">{esc(stats["contributed"])}</tspan>'
        f'<tspan class="key">}}</tspan>'
    )
    right_lines.append(make_split_stat("Repos", repos_markup, len(repos_plain), "Stars", stats["stars"]))

    commits_markup = f'<tspan class="value">{esc(stats["commits"])}</tspan>'
    right_lines.append(make_split_stat("Commits", commits_markup, len(stats["commits"]), "Followers", stats["followers"]))

    loc_key = "Lines of Code on GitHub"
    loc_val_plain = f'{stats["loc_total"]} ( {stats["loc_add"]}++, {stats["loc_del"]}-- )'
    loc_dots = "." * max(2, LINE_WIDTH - (2 + len(loc_key) + 2) - len(loc_val_plain) - 1)
    loc_line = (
        f'<tspan class="cc">. </tspan>'
        f'<tspan class="key">{loc_key}</tspan>'
        f'<tspan class="cc">: {loc_dots} </tspan>'
        f'<tspan class="value">{esc(stats["loc_total"])}</tspan>'
        f' ( <tspan class="addColor">{esc(stats["loc_add"])}++</tspan>, '
        f'<tspan class="delColor">{esc(stats["loc_del"])}--</tspan> )'
    )
    right_lines.append(loc_line)

    y_start = 34
    y_step = 19.0
    total_rows = max(len(ascii_lines), len(right_lines))
    svg_height = int(y_start + total_rows * y_step + 14)

    right_y_offset = max(0.0, (len(ascii_lines) - len(right_lines)) * y_step / 2.0)

    ascii_svg_lines = []
    for i, line in enumerate(ascii_lines):
        y = y_start + i * y_step
        ascii_svg_lines.append(f'<tspan x="22" y="{y:.0f}">{esc(line)}</tspan>')

    right_svg_lines = []
    for i, content in enumerate(right_lines):
        if not content:
            continue
        y = y_start + right_y_offset + i * y_step
        right_svg_lines.append(f'<tspan x="434" y="{y:.0f}">{content}</tspan>')

    return f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" font-family="ConsolasFallback, Consolas, 'Fira Code', 'JetBrains Mono', monospace" width="1000px" height="{svg_height}px" font-size="15.5px">
  <style>
    @font-face {{
      src: local('Consolas'), local('Consolas Bold');
      font-family: 'ConsolasFallback';
      font-display: swap;
      -webkit-size-adjust: 109%;
      size-adjust: 109%;
    }}
    .key {{ fill: {t["key"]}; }}
    .value {{ fill: {t["value"]}; }}
    .addColor {{ fill: {t["add"]}; }}
    .delColor {{ fill: {t["del"]}; }}
    .cc {{ fill: {t["dot"]}; }}
    text, tspan {{ white-space: pre; }}
  </style>
  <rect width="1000px" height="{svg_height}px" fill="{t["bg"]}" rx="15" />
  <text x="22" y="{y_start}" fill="{t["text"]}" class="ascii">
    {"".join(ascii_svg_lines)}
  </text>
  <text x="434" y="{y_start + right_y_offset:.0f}" fill="{t["text"]}">
    {"".join(right_svg_lines)}
  </text>
</svg>
'''


def main() -> None:
    config_path = BASE_DIR / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    ascii_lines = (BASE_DIR / "ascii_portrait.txt").read_text(encoding="utf-8").splitlines()

    username = os.environ.get("USER_NAME") or config.get("username", "")
    access_token = os.environ.get("ACCESS_TOKEN") or ""
    github_token = os.environ.get("GITHUB_TOKEN") or ""

    if username:
        fetched = False
        if access_token:
            try:
                config["github_stats"] = fetch_github_stats_graphql(username, access_token)
                print(f"Fetched full GitHub GraphQL stats for {username}: {config['github_stats']}")
                fetched = True
            except (urllib.error.URLError, RuntimeError, KeyError) as exc:
                print(f"GraphQL with ACCESS_TOKEN failed ({exc}), falling back to REST API...")

        if not fetched:
            try:
                token = access_token or github_token or None
                config["github_stats"] = fetch_github_stats_rest(username, token)
                print(f"Fetched GitHub REST stats for {username}: {config['github_stats']}")
            except (urllib.error.URLError, RuntimeError, KeyError) as exc:
                print(f"Warning: Could not fetch live GitHub stats ({exc}); using config.json values.")

    for theme in ("dark", "light"):
        svg = build_svg(config, ascii_lines, theme)
        out_path = BASE_DIR / f"{theme}_mode.svg"
        out_path.write_text(svg, encoding="utf-8")
        print(f"Generated {out_path}")


if __name__ == "__main__":
    main()
