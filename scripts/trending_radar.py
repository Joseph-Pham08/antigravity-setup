"""Fetch trending AI/Agent/Skills/Dev GitHub repos and send a digest to Telegram."""

import datetime
import html
import json
import os
import urllib.error
import urllib.parse
import urllib.request


def github_search(query: str, per_page: int = 8) -> list[dict]:
    """Query GitHub Search API for repositories."""
    encoded = urllib.parse.quote(query)
    url = f"https://api.github.com/search/repositories?q={encoded}&sort=stars&order=desc&per_page={per_page}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "antigravity-trending-radar",
    }
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("items", [])


def send_telegram(bot_token: str, chat_id: str, text: str) -> None:
    """Send an HTML-formatted message via Telegram Bot API."""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = json.dumps({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Telegram API HTTP {exc.code}: {body}") from None
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error: {result}")


def format_repo_line(idx: int, repo: dict) -> str:
    """Format one repository entry as an HTML list item."""
    name = html.escape(repo["full_name"])
    url = html.escape(repo["html_url"])
    stars = repo.get("stargazers_count", 0)
    lang = html.escape(repo.get("language") or "Other")
    desc = (repo.get("description") or "No description").strip()
    if len(desc) > 110:
        desc = desc[:107].rstrip() + "..."
    desc = html.escape(desc)
    return f"{idx}. <a href=\"{url}\"><b>{name}</b></a> (⭐ {stars:,} · {lang})\n   <i>{desc}</i>"


def main() -> None:
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not bot_token or not chat_id:
        raise SystemExit("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID secret.")

    since_60d = (datetime.date.today() - datetime.timedelta(days=60)).isoformat()
    since_30d = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()

    # 1. Hot AI Agent / Skills / MCP repos created recently (separate queries; GitHub Search ignores parens around topic:)
    raw_agent_repos = (
        github_search(f"topic:agent-skills created:>={since_60d} stars:>=30", per_page=5)
        + github_search(f"topic:mcp created:>={since_60d} stars:>=50", per_page=5)
        + github_search(f"topic:ai-agents created:>={since_60d} stars:>=100", per_page=5)
    )
    agent_by_name: dict[str, dict] = {}
    for r in raw_agent_repos:
        agent_by_name.setdefault(r["full_name"], r)
    agent_repos = sorted(
        agent_by_name.values(),
        key=lambda r: r.get("stargazers_count", 0),
        reverse=True,
    )

    # 2. Newly created breakout repos in the last 30 days
    breakout_repos = github_search(
        f"created:>={since_30d} stars:>=200",
        per_page=10,
    )

    seen: set[str] = set()
    lines = [f"🔥 <b>GitHub Radar ({datetime.date.today().isoformat()})</b>\n"]

    lines.append("<b>🤖 AI Agent / Skills / MCP đang hot:</b>")
    count_a = 0
    for r in agent_repos:
        if r["full_name"] in seen:
            continue
        seen.add(r["full_name"])
        count_a += 1
        lines.append(format_repo_line(count_a, r))
        if count_a >= 5:
            break
    if count_a == 0:
        lines.append("<i>(Chưa có repo mới nổi bật)</i>")

    lines.append("\n<b>🚀 Repo mới nổi (tạo trong 30 ngày):</b>")
    count_b = 0
    for r in breakout_repos:
        if r["full_name"] in seen:
            continue
        seen.add(r["full_name"])
        count_b += 1
        lines.append(format_repo_line(count_b, r))
        if count_b >= 5:
            break
    if count_b == 0:
        lines.append("<i>(Chưa có repo mới nổi bật)</i>")

    message = "\n".join(lines)
    if len(message) > 4000:
        message = message[:3997] + "..."
    send_telegram(bot_token, chat_id, message)
    print(f"Sent {count_a + count_b} repos to Telegram.")


if __name__ == "__main__":
    main()
