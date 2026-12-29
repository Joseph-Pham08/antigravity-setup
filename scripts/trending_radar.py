"""Fetch trending AI/Agent/Skills/Dev GitHub repos, summarize in Vietnamese, and send to Telegram."""

import base64
import datetime
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request


def _gh_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "antigravity-trending-radar",
    }
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"
    return headers


def github_search(query: str, per_page: int = 8) -> list[dict]:
    """Query GitHub Search API for repositories."""
    encoded = urllib.parse.quote(query)
    url = f"https://api.github.com/search/repositories?q={encoded}&sort=stars&order=desc&per_page={per_page}"
    req = urllib.request.Request(url, headers=_gh_headers())
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("items", [])


def fetch_readme_snippet(full_name: str, max_chars: int = 400) -> str:
    """Fetch a short plain-text snippet from a repo's README when description is empty."""
    url = f"https://api.github.com/repos/{full_name}/readme"
    req = urllib.request.Request(url, headers=_gh_headers())
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        raw_b64 = data.get("content", "")
        if not raw_b64:
            return ""
        text = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
        # Strip markdown images, badges, HTML tags, and excessive whitespace
        text = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", text)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"[#*`>\[\]]+", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:max_chars]
    except Exception:
        return ""


def summarize_vietnamese_llm(repos: list[dict]) -> dict[str, str]:
    """Use GitHub Models (free with GITHUB_TOKEN + models:read) to write concise Vietnamese descriptions."""
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not gh_token or not repos:
        return {}

    items_for_prompt = []
    for r in repos:
        desc = (r.get("description") or "").strip()
        if not desc:
            desc = fetch_readme_snippet(r["full_name"])
        items_for_prompt.append({
            "repo": r["full_name"],
            "language": r.get("language") or "Other",
            "info": desc or "No description",
        })

    prompt = (
        "Bạn là biên tập viên công nghệ. Với mỗi repo GitHub trong danh sách JSON sau, "
        "hãy viết ĐÚNG 1 câu mô tả bằng tiếng Việt tự nhiên, súc tích, dễ hiểu (tối đa 120 ký tự), "
        "nêu rõ repo đó làm gì. Nếu không có thông tin gì thì ghi 'Chưa có mô tả chi tiết'.\n"
        "Chỉ trả về duy nhất 1 JSON object dạng {\"owner/repo\": \"mô tả tiếng Việt\", ...}, "
        "không thêm markdown hay giải thích.\n\n"
        f"{json.dumps(items_for_prompt, ensure_ascii=False)}"
    )

    payload = json.dumps({
        "model": "openai/gpt-4o-mini",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://models.github.ai/inference/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {gh_token}",
            "Content-Type": "application/json",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
        result = json.loads(raw_body)
        content = result["choices"][0]["message"]["content"].strip()
        # Strip optional ```json ... ``` fences
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.DOTALL).strip()
        parsed = json.loads(content)
        if isinstance(parsed, dict):
            return {str(k): str(v).strip() for k, v in parsed.items() if v}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:200]
        print(f"GitHub Models HTTP {exc.code}: {err_body}")
    except Exception as exc:
        print(f"GitHub Models error: {exc}")
    return {}


def translate_to_vietnamese_fallback(text: str) -> tuple[str, str]:
    """Fallback free translation to Vietnamese (Google Translate -> MyMemory). Returns (text, source)."""
    cleaned = text.strip()
    if not cleaned:
        return "Chưa có mô tả chi tiết.", "empty"

    snippet = cleaned[:300]

    # Try 1: Google Translate public gtx endpoint
    try:
        encoded = urllib.parse.quote(snippet)
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=vi&dt=t&q={encoded}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        translated = "".join(part[0] for part in data[0] if part and part[0]).strip()
        if translated and translated.lower() != snippet.lower():
            return translated, "gtx"
    except Exception as exc:
        print(f"GTX translate error: {exc}")

    # Try 2: MyMemory free translation API (works reliably from GitHub Actions IPs)
    try:
        encoded = urllib.parse.quote(snippet)
        url = f"https://api.mymemory.translated.net/get?q={encoded}&langpair=en|vi"
        req = urllib.request.Request(url, headers={"User-Agent": "antigravity-trending-radar"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        translated = (data.get("responseData") or {}).get("translatedText", "").strip()
        if translated and "MYMEMORY WARNING" not in translated.upper():
            return translated, "mymemory"
    except Exception as exc:
        print(f"MyMemory translate error: {exc}")

    return cleaned, "raw"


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


def format_repo_line(idx: int, repo: dict, vi_desc: str) -> str:
    """Format one repository entry as an HTML list item with Vietnamese description."""
    name = html.escape(repo["full_name"])
    url = html.escape(repo["html_url"])
    stars = repo.get("stargazers_count", 0)
    lang = html.escape(repo.get("language") or "Other")
    desc = vi_desc.strip() or "Chưa có mô tả chi tiết."
    if len(desc) > 150:
        desc = desc[:147].rstrip() + "..."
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
    selected_a: list[dict] = []
    for r in agent_repos:
        if r["full_name"] in seen:
            continue
        seen.add(r["full_name"])
        selected_a.append(r)
        if len(selected_a) >= 5:
            break

    selected_b: list[dict] = []
    for r in breakout_repos:
        if r["full_name"] in seen:
            continue
        seen.add(r["full_name"])
        selected_b.append(r)
        if len(selected_b) >= 5:
            break

    all_selected = selected_a + selected_b
    vi_map = summarize_vietnamese_llm(all_selected)
    source_counts = {"llm": len(vi_map), "gtx": 0, "mymemory": 0, "raw": 0, "empty": 0}
    for r in all_selected:
        if r["full_name"] not in vi_map:
            raw_desc = (r.get("description") or "").strip()
            if not raw_desc:
                raw_desc = fetch_readme_snippet(r["full_name"], max_chars=220)
            translated, src = translate_to_vietnamese_fallback(raw_desc)
            vi_map[r["full_name"]] = translated
            source_counts[src] = source_counts.get(src, 0) + 1

    lines = [f"🔥 <b>GitHub Radar ({datetime.date.today().isoformat()})</b>\n"]

    lines.append("<b>🤖 AI Agent / Skills / MCP đang hot:</b>")
    if selected_a:
        for idx, r in enumerate(selected_a, start=1):
            lines.append(format_repo_line(idx, r, vi_map[r["full_name"]]))
    else:
        lines.append("<i>(Chưa có repo mới nổi bật)</i>")

    lines.append("\n<b>🚀 Repo mới nổi (tạo trong 30 ngày):</b>")
    if selected_b:
        for idx, r in enumerate(selected_b, start=1):
            lines.append(format_repo_line(idx, r, vi_map[r["full_name"]]))
    else:
        lines.append("<i>(Chưa có repo mới nổi bật)</i>")

    message = "\n".join(lines)
    if len(message) > 4000:
        message = message[:3997] + "..."
    send_telegram(bot_token, chat_id, message)
    print(f"Sent {len(all_selected)} repos to Telegram | sources={source_counts}")
    for r in all_selected[:2]:
        print(f"Sample -> {r['full_name']}: {vi_map[r['full_name']]}")


if __name__ == "__main__":
    main()
