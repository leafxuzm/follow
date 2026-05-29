#!/usr/bin/env python3
"""follow — 邮件追踪 & AI 摘要工具

从 Gmail 拉取指定标签的邮件（默认前一天），交 AI 分析总结，生成 HTML 日报。
"""

import argparse
import email.parser
import email.policy
import imaplib
import json
import os
import smtplib
import sqlite3
import sys
import textwrap
import time
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from pathlib import Path

import jinja2
import markdown
import yaml


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config(path: str) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


# ---------------------------------------------------------------------------
# SQLite cache
# ---------------------------------------------------------------------------

class Cache:
    def __init__(self, db_path: str):
        self.conn = sqlite3.connect(db_path)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS processed (message_id TEXT PRIMARY KEY, fetched_at TEXT)"
        )
        self.conn.commit()

    def is_processed(self, message_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM processed WHERE message_id = ?", (message_id,)
        ).fetchone()
        return row is not None

    def mark_processed(self, message_id: str):
        self.conn.execute(
            "INSERT OR IGNORE INTO processed VALUES (?, ?)",
            (message_id, datetime.now().isoformat()),
        )
        self.conn.commit()


# ---------------------------------------------------------------------------
# Email fetching
# ---------------------------------------------------------------------------

def connect_gmail(email_addr: str, app_password: str) -> imaplib.IMAP4_SSL:
    conn = imaplib.IMAP4_SSL("imap.gmail.com", 993)
    conn.login(email_addr, app_password)
    return conn


def fetch_emails(conn: imaplib.IMAP4_SSL, label: str, since_date: str, max_emails: int) -> list[dict]:
    """Fetch emails from a Gmail label since a given date."""
    if label:
        folder = f'"{label}"'
    else:
        folder = "INBOX"

    status, _ = conn.select(folder, readonly=True)
    if status != "OK":
        print(f"  [warn] 无法选择文件夹: {folder}", file=sys.stderr)
        return []

    search_criteria = f'(SINCE "{since_date}")'
    status, data = conn.search(None, search_criteria)
    if status != "OK":
        print(f"  [warn] IMAP 搜索失败: {status}", file=sys.stderr)
        return []

    message_ids = data[0].split()
    if not message_ids:
        return []

    # Most recent first (IMAP returns oldest first)
    message_ids = message_ids[-max_emails:]

    emails = []
    parser = email.parser.BytesParser(policy=email.policy.default)

    for mid in reversed(message_ids):
        status, msg_data = conn.fetch(mid, "(RFC822)")
        if status != "OK":
            continue
        raw = msg_data[0][1]
        msg = parser.parsebytes(raw)

        body = _extract_body(msg)
        if not body:
            continue

        emails.append({
            "message_id": msg.get("Message-ID", "").strip(),
            "subject": msg.get("Subject", "(no subject)"),
            "from": msg.get("From", ""),
            "date": msg.get("Date", ""),
            "body": body,
        })

    return emails


def _extract_body(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            if content_type == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(errors="replace")
        return ""
    else:
        payload = msg.get_payload(decode=True)
        return payload.decode(errors="replace") if payload else ""


# ---------------------------------------------------------------------------
# Email truncation
# ---------------------------------------------------------------------------

def truncate_email(body: str, max_len: int = 8000) -> str:
    """Smart truncation: keep header + tail to preserve diffs at the bottom."""
    if len(body) <= max_len:
        return body
    head_len = 2000
    tail_len = max_len - head_len - 100
    return body[:head_len] + "\n\n... [中间部分已截断] ...\n\n" + body[-tail_len:]


# ---------------------------------------------------------------------------
# AI analysis (supports DeepSeek and Anthropic)
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = textwrap.dedent("""\
你是一位资深 Linux 内核技术分析助手。用户每天会给你一批内核邮件列表的邮件（patch、review、讨论），
请根据邮件内容输出一份结构化的日报。

请按以下结构输出 Markdown：

## 今日改动概览
- 一句话总结今日邮件涉及的主要改动方向
- 涉及的关键子系统/模块

## 重点 Patch 摘要
对每个重要的 patch/series：
- **主题**: patch 标题
- **作者**:
- **改动范围**: 涉及的文件/函数
- **变更说明**: 做了什么，为什么
- **状态**: 是 RFC / vN / 已合并倾向？

## 讨论焦点
今天社区讨论最热烈的话题，各方观点摘要

## 风险与关注点
- 需要注意的潜在 bug、回退、性能影响
- 值得在本周关注的未决讨论

请使用中文撰写。""")

ANALYSIS_PROMPT_TEMPLATE = "以下是 {date} 的内核邮件汇总，共 {count} 封邮件。请按结构输出日报。\n\n---\n\n{emails_text}"


def _build_emails_text(emails: list[dict]) -> str:
    parts = []
    for i, em in enumerate(emails):
        body = truncate_email(em["body"])
        parts.append(f"### 邮件 #{i+1}\n**发件人**: {em['from']}\n**主题**: {em['subject']}\n**日期**: {em['date']}\n\n{body}")
    return "\n\n---\n\n".join(parts)


def _analyze_deepseek(api_key: str, model: str, base_url: str, emails: list[dict], date_str: str) -> str:
    import openai

    client = openai.OpenAI(api_key=api_key, base_url=base_url)
    emails_text = _build_emails_text(emails)

    max_retries = 3
    for attempt in range(max_retries):
        try:
            response = client.chat.completions.create(
                model=model,
                max_tokens=4096,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": ANALYSIS_PROMPT_TEMPLATE.format(
                        date=date_str, count=len(emails), emails_text=emails_text,
                    )},
                ],
            )
            usage = response.usage
            if usage:
                cost = (usage.prompt_tokens * 1.0 + usage.completion_tokens * 2.0) / 1_000_000
                print(f"  token 消耗: prompt={usage.prompt_tokens}, completion={usage.completion_tokens}, total={usage.total_tokens}  (¥{cost:.4f})")
            return response.choices[0].message.content
        except Exception as e:
            if attempt < max_retries - 1:
                wait = 2 ** attempt
                print(f"  [warn] DeepSeek API 失败 (attempt {attempt + 1}/{max_retries}): {e}", file=sys.stderr)
                print(f"  {wait}s 后重试...", file=sys.stderr)
                time.sleep(wait)
            else:
                raise


def _analyze_anthropic(api_key: str, model: str, emails: list[dict], date_str: str) -> str:
    import anthropic

    client = anthropic.Anthropic(api_key=api_key)
    emails_text = _build_emails_text(emails)

    max_retries = 3
    for attempt in range(max_retries):
        try:
            message = client.messages.create(
                model=model,
                max_tokens=4096,
                system=SYSTEM_PROMPT,
                messages=[
                    {"role": "user", "content": ANALYSIS_PROMPT_TEMPLATE.format(
                        date=date_str, count=len(emails), emails_text=emails_text,
                    )}
                ],
            )
            return message.content[0].text
        except Exception as e:
            if attempt < max_retries - 1:
                wait = 2 ** attempt
                print(f"  [warn] Anthropic API 失败 (attempt {attempt + 1}/{max_retries}): {e}", file=sys.stderr)
                print(f"  {wait}s 后重试...", file=sys.stderr)
                time.sleep(wait)
            else:
                raise


def analyze_emails(config: dict, emails: list[dict], date_str: str) -> str:
    """Dispatch to the configured AI provider."""
    ai = config["ai"]
    provider = ai["provider"]
    api_key = ai["api_key"]
    model = ai["model"]

    if provider == "deepseek":
        base_url = ai.get("base_url", "https://api.deepseek.com")
        return _analyze_deepseek(api_key, model, base_url, emails, date_str)
    elif provider == "anthropic":
        return _analyze_anthropic(api_key, model, emails, date_str)
    else:
        print(f"[error] 不支持的 AI provider: {provider}", file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------------------
# HTML rendering
# ---------------------------------------------------------------------------

HTML_TEMPLATE = """\
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>内核日报 — {{ date }}</title>
<style>
  :root { --bg: #0d1117; --fg: #c9d1d9; --muted: #8b949e; --accent: #58a6ff;
          --border: #30363d; --code-bg: #161b22; --h2: #f0883e; }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
         background: var(--bg); color: var(--fg); line-height: 1.7; padding: 2rem; max-width: 900px; margin: 0 auto; }
  header { border-bottom: 1px solid var(--border); padding-bottom: 1rem; margin-bottom: 2rem; }
  h1 { font-size: 1.6rem; color: var(--accent); }
  header p { color: var(--muted); margin-top: .25rem; }
  .stats { display: flex; gap: 1.5rem; margin: .75rem 0 0; font-size: .9rem; color: var(--muted); }
  .stats span strong { color: var(--fg); }
  h2 { font-size: 1.15rem; color: var(--h2); margin: 2rem 0 .75rem; padding-bottom: .35rem; border-bottom: 1px solid var(--border); }
  h3 { font-size: 1.02rem; margin: 1.25rem 0 .5rem; color: var(--accent); }
  h4 { font-size: .95rem; margin: 1rem 0 .4rem; }
  p, li { margin: .5rem 0; }
  ul, ol { padding-left: 1.5rem; }
  code { background: var(--code-bg); padding: .15em .4em; border-radius: 4px; font-size: .88em; }
  pre { background: var(--code-bg); padding: 1rem; border-radius: 6px; overflow-x: auto; margin: .75rem 0; }
  pre code { background: none; padding: 0; }
  blockquote { border-left: 3px solid var(--accent); padding-left: 1rem; color: var(--muted); margin: .75rem 0; }
  a { color: var(--accent); }
  hr { border: none; border-top: 1px solid var(--border); margin: 2rem 0; }
  table { border-collapse: collapse; width: 100%; margin: .75rem 0; }
  th, td { border: 1px solid var(--border); padding: .4rem .75rem; text-align: left; font-size: .9em; }
  th { background: var(--code-bg); }
  img { max-width: 100%; }
</style>
</head>
<body>
<header>
  <h1>🐧 内核邮件日报</h1>
  <p>{{ date }}</p>
  <div class="stats">
    <span>邮件总数: <strong>{{ total }}</strong></span>
    <span>发件人: <strong>{{ senders }}</strong></span>
  </div>
</header>
{{ content }}
</body>
</html>"""


def render_html(markdown_body: str, date_str: str, total: int, senders: str) -> str:
    md = markdown.Markdown(extensions=["fenced_code", "codehilite", "tables"])
    content = md.convert(markdown_body)

    env = jinja2.Environment()
    template = env.from_string(HTML_TEMPLATE)
    return template.render(date=date_str, total=total, senders=senders, content=content)


# ---------------------------------------------------------------------------
# Evernote import (via email)
# ---------------------------------------------------------------------------

def send_to_evernote(markdown_body: str, date_str: str, config: dict):
    gmail = config["gmail"]
    evernote = config["evernote"]
    notebook = evernote.get("notebook", "")

    subject = f"内核日报 {date_str}"
    if notebook:
        subject += f" @{notebook}"
    subject += " #kernel #daily-report"

    msg = MIMEText(markdown_body, "plain", "utf-8")
    msg["From"] = gmail["email"]
    msg["To"] = evernote["import_email"]
    msg["Subject"] = subject

    with smtplib.SMTP("smtp.gmail.com", 587) as server:
        server.starttls()
        server.login(gmail["email"], gmail["app_password"])
        server.sendmail(gmail["email"], [evernote["import_email"]], msg.as_string())

    print(f"印象笔记已发送: {evernote['import_email']}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="follow — 邮件追踪 & AI 摘要工具"
    )
    parser.add_argument("--config", default="config.yaml", help="配置文件路径 (default: config.yaml)")
    parser.add_argument("--days", type=int, default=None, help="拉取最近 N 天的邮件 (覆盖 config)")
    parser.add_argument("--open", action="store_true", help="生成后在浏览器打开报告")
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.exists():
        print(f"[error] 配置文件不存在: {config_path}", file=sys.stderr)
        print(f"  请复制 config.example.yaml → config.yaml 并填入凭据", file=sys.stderr)
        sys.exit(1)

    config = load_config(str(config_path))
    days = args.days or config["output"].get("days", 1)
    since_date = (datetime.now() - timedelta(days=days)).strftime("%d-%b-%Y")
    max_emails = config["output"].get("max_emails", 200)
    label = config["gmail"].get("label", "")

    output_dir = Path(config["output"]["dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = Path("raw")
    raw_dir.mkdir(parents=True, exist_ok=True)
    cache = Cache("cache.db")

    # Connect Gmail
    print(f"连接 Gmail ({config['gmail']['email']})...")
    conn = connect_gmail(config["gmail"]["email"], config["gmail"]["app_password"])

    # Fetch
    label_desc = f"标签 [{label}]" if label else "INBOX"
    print(f"  拉取 {label_desc} 邮件 (since {since_date})...")
    emails = fetch_emails(conn, label, since_date, max_emails)
    new_emails = [e for e in emails if not cache.is_processed(e["message_id"])]
    print(f"    共 {len(emails)} 封，其中 {len(new_emails)} 封未读")
    all_emails = new_emails

    conn.logout()

    if not all_emails:
        print("没有新邮件，无需分析。")
        return

    # Save raw emails before analysis
    date_str = datetime.now().strftime("%Y-%m-%d")
    raw_path = raw_dir / f"emails-{date_str}.json"
    raw_path.write_text(json.dumps(all_emails, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"原始邮件已保存: {raw_path}")

    # Analyze
    provider = config["ai"]["provider"]
    model = config["ai"]["model"]
    print(f"发送 {len(all_emails)} 封邮件给 {provider}/{model} 分析...")
    try:
        markdown_result = analyze_emails(config, all_emails, date_str)
        print("  分析完成。")
        print("\n" + "─" * 50 + "\n")
        print(markdown_result)
        print("\n" + "─" * 50)
    except Exception as e:
        print(f"[error] AI API 失败（已重试 3 次）: {e}", file=sys.stderr)
        print(f"  原始邮件已保存至 {raw_path}，可稍后重试。", file=sys.stderr)
        sys.exit(1)

    # Render
    senders_list = ", ".join(set(e["from"] for e in all_emails))
    html = render_html(markdown_result, date_str, len(all_emails), senders_list)

    report_path = output_dir / f"report-{date_str}.html"
    report_path.write_text(html, encoding="utf-8")
    print(f"报告已生成: {report_path}")

    # Write to Obsidian vault
    obsidian = config.get("obsidian", {})
    if obsidian.get("enabled", False):
        vault_dir = Path(obsidian["vault_dir"])
        subdir = obsidian.get("subdir", "")
        obsidian_dir = vault_dir / subdir
        obsidian_dir.mkdir(parents=True, exist_ok=True)

        obsidian_content = f"---\ndate: {date_str}\ntags: [kernel, daily-report]\nsenders: [{senders_list}]\n---\n\n{markdown_result}"

        obsidian_path = obsidian_dir / f"kernel-report-{date_str}.md"
        obsidian_path.write_text(obsidian_content, encoding="utf-8")
        print(f"Obsidian 笔记已更新: {obsidian_path}")

    # Send to Evernote
    evernote = config.get("evernote", {})
    if evernote.get("enabled", False):
        try:
            send_to_evernote(markdown_result, date_str, config)
        except Exception as e:
            print(f"  [error] 印象笔记发送失败: {e}", file=sys.stderr)

    # Mark processed
    for e in all_emails:
        cache.mark_processed(e["message_id"])

    # Open in browser
    if args.open:
        import webbrowser
        webbrowser.open(f"file://{report_path.resolve()}")


if __name__ == "__main__":
    main()
