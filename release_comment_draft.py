#!/usr/bin/env python3
"""
Build (and optionally post) a sign-off comment on a Release-type JIRA ticket from your
verification comments on the linked task tickets (COR, LINUX, ...).

Given a task key (or a release key) it:
  1. finds the linked Release-type ticket (task -> release),
  2. collects every task linked to that release,
  3. picks YOUR comments on each task that contain one of the configured keywords
     (default: "verified on FT"), merging several comments (text, mentions, screenshots,
     files) of one task into one block,
  4. orders tasks so tickets of the same reporter sit together, and joins the task blocks
     with a horizontal rule (---),
  5. splits that into several comments only if it would exceed JIRA's comment size limit,
  6. builds a SEPARATE sign-off comment: "@reporter1 @reporter2 - Please verify
     and provide sign off for your respective tasks" (reporters de-duplicated, you excluded).

JIRA has no draft-comment API, so by default this is a preview only (printed, plus
release_comment_preview.json/.html). --post [all|comments|signoff] publishes.
"""

from __future__ import annotations

import sys
from pathlib import Path

_VENDOR = Path(__file__).resolve().parent / ".vendor"
if _VENDOR.is_dir():
    sys.path.insert(0, str(_VENDOR))

import argparse
import copy
import json
import os
from typing import Any

import requests
from dotenv import load_dotenv

from sync import (
    _require_env,
    adf_to_plain_text,
    jira_get_issue_comments,
    parse_env_csv,
)

DEFAULT_KEYWORDS = ("verified on FT",)
DEFAULT_RELEASE_TYPE = "Release"
DEFAULT_SIGNOFF_TEXT = "Please verify and provide sign off for your respective tasks"
PREVIEW_FILE = Path(__file__).resolve().parent / "release_comment_preview.json"
PREVIEW_HTML = PREVIEW_FILE.with_suffix(".html")
# JIRA rejects comment bodies over 32,767 characters; stay under it (JIRA_COMMENT_MAX_CHARS).
DEFAULT_MAX_COMMENT_CHARS = 30000
ISSUE_FIELDS = "summary,issuetype,status,reporter,issuelinks"


# ---------------------------------------------------------------- config

def comment_keywords() -> tuple[str, ...]:
    """JIRA_RELEASE_DRAFT_KEYWORDS (comma-separated, case-insensitive substring match)."""
    configured = parse_env_csv("JIRA_RELEASE_DRAFT_KEYWORDS")
    return tuple(configured) if configured else DEFAULT_KEYWORDS


def release_type_names() -> set[str]:
    raw = os.environ.get("JIRA_RELEASE_ISSUE_TYPE", DEFAULT_RELEASE_TYPE)
    return {p.strip().lower() for p in raw.split(",") if p.strip()} or {DEFAULT_RELEASE_TYPE.lower()}


def max_comment_chars() -> int:
    try:
        return int(os.environ.get("JIRA_COMMENT_MAX_CHARS", DEFAULT_MAX_COMMENT_CHARS))
    except ValueError:
        return DEFAULT_MAX_COMMENT_CHARS


def signoff_text() -> str:
    return os.environ.get("JIRA_RELEASE_DRAFT_SIGNOFF_TEXT", DEFAULT_SIGNOFF_TEXT).strip() or DEFAULT_SIGNOFF_TEXT


# ---------------------------------------------------------------- JIRA

class Jira:
    def __init__(self, base_url: str, email: str, token: str) -> None:
        self.base = base_url.rstrip("/")
        self.auth = (email, token)
        self.email, self.token = email, token

    def _request(self, method: str, path: str, **kw: Any) -> Any:
        resp = requests.request(
            method,
            f"{self.base}{path}",
            auth=self.auth,
            headers={"Accept": "application/json"},
            timeout=60,
            **kw,
        )
        if not resp.ok:
            print(f"JIRA error {resp.status_code} for {method} {path}: {resp.text}", file=sys.stderr)
            sys.exit(1)
        return resp.json() if resp.text else {}

    def myself(self) -> dict[str, Any]:
        return self._request("GET", "/rest/api/3/myself")

    def issue(self, key: str) -> dict[str, Any]:
        return self._request("GET", f"/rest/api/3/issue/{key}", params={"fields": ISSUE_FIELDS})

    def post_comment(self, key: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/rest/api/3/issue/{key}/comment", json={"body": body})


def issue_type(issue: dict[str, Any]) -> str:
    return ((issue.get("fields") or {}).get("issuetype") or {}).get("name", "").strip()


def is_release(issue: dict[str, Any]) -> bool:
    return issue_type(issue).lower() in release_type_names()


def linked_issues(issue: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for link in (issue.get("fields") or {}).get("issuelinks") or []:
        for other in (link.get("inwardIssue"), link.get("outwardIssue")):
            key = (other or {}).get("key")
            if key and key not in seen:
                seen.add(key)
                out.append(other)
    return out


def is_done(issue: dict[str, Any]) -> bool:
    status = ((issue.get("fields") or {}).get("status") or {}).get("statusCategory") or {}
    return status.get("key") == "done"


def find_release_for_task(jira: Jira, task: dict[str, Any]) -> dict[str, Any]:
    releases = [i for i in linked_issues(task) if is_release({"fields": i.get("fields") or {}})]
    if not releases:
        sys.exit(f"{task['key']}: no linked {'/'.join(sorted(release_type_names()))}-type ticket found.")
    if len(releases) > 1:
        open_ones = [r for r in releases if not is_done({"fields": r.get("fields") or {}})]
        chosen = (open_ones or releases)[0]
        names = ", ".join(r["key"] for r in releases)
        print(
            f"{task['key']}: multiple release tickets linked ({names}); using {chosen['key']}. "
            "Pass the release key explicitly to choose another.",
            file=sys.stderr,
        )
        return jira.issue(chosen["key"])
    return jira.issue(releases[0]["key"])


def tasks_of_release(jira: Jira, release: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        jira.issue(i["key"])
        for i in linked_issues(release)
        if not is_release({"fields": i.get("fields") or {}})
    ]


# ---------------------------------------------------------------- ADF helpers

def paragraph(*nodes: dict[str, Any]) -> dict[str, Any]:
    return {"type": "paragraph", "content": list(nodes)} if nodes else {"type": "paragraph"}


def text_node(text: str, *marks: dict[str, Any]) -> dict[str, Any]:
    node: dict[str, Any] = {"type": "text", "text": text}
    if marks:
        node["marks"] = list(marks)
    return node


def mention_node(account_id: str, display_name: str) -> dict[str, Any]:
    return {"type": "mention", "attrs": {"id": account_id, "text": f"@{display_name}"}}


def matching_comments(
    comments: list[dict[str, Any]], account_id: str, keywords: tuple[str, ...]
) -> list[dict[str, Any]]:
    wanted = [k.lower() for k in keywords]
    out = []
    for c in comments:
        if ((c.get("author") or {}).get("accountId") or "").strip() != account_id:
            continue
        text = adf_to_plain_text(c.get("body")).lower()
        if any(k in text for k in wanted):
            out.append(c)
    return sorted(out, key=lambda c: c.get("created") or "")


def task_block(jira: Jira, task: dict[str, Any], comments: list[dict[str, Any]], header: bool) -> list[dict[str, Any]]:
    """ADF nodes for one task: optional bold linked header + its comments merged in order."""
    nodes: list[dict[str, Any]] = []
    if header:
        key = task["key"]
        summary = (task["fields"].get("summary") or "").strip()
        link = {"type": "link", "attrs": {"href": f"{jira.base}/browse/{key}"}}
        parts = [text_node(key, {"type": "strong"}, link)]
        if summary:
            parts.append(text_node(f" - {summary}", {"type": "strong"}))
        nodes.append(paragraph(*parts))
    for i, c in enumerate(comments):
        if i:
            nodes.append(paragraph())
        # media (screenshots/files) and mentions are kept as-is, like copy/paste in the UI
        nodes.extend(copy.deepcopy((c.get("body") or {}).get("content") or []))
    return nodes


def signoff_paragraph(reporters: list[tuple[str, str]]) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    for i, (account_id, name) in enumerate(reporters):
        if i:
            nodes.append(text_node(" "))
        nodes.append(mention_node(account_id, name))
    nodes.append(text_node(f" - {signoff_text()}"))
    return paragraph(*nodes)


def doc(content: list[dict[str, Any]]) -> dict[str, Any]:
    return {"version": 1, "type": "doc", "content": content}


def doc_size(content: list[dict[str, Any]]) -> int:
    """Size of the ADF body as sent to JIRA (what the comment limit is checked against)."""
    return len(json.dumps(doc(content), separators=(",", ":")))


def pack_blocks(blocks: list[list[dict[str, Any]]], limit: int) -> list[list[dict[str, Any]]]:
    """Group task blocks into comment bodies <= limit, keeping order; '---' between tasks.

    A task block is never split unless it alone exceeds the limit (then it is cut at
    top-level node boundaries).
    """
    parts: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for block in blocks:
        if doc_size(block) > limit:
            if current:
                parts.append(current)
                current = []
            piece: list[dict[str, Any]] = []
            for node in block:
                if piece and doc_size(piece + [node]) > limit:
                    parts.append(piece)
                    piece = []
                piece.append(node)
            current = piece
            continue
        candidate = current + ([{"type": "rule"}] if current else []) + block
        if current and doc_size(candidate) > limit:
            parts.append(current)
            current = list(block)
        else:
            current = candidate
    if current:
        parts.append(current)
    return parts


def build_comments(
    jira: Jira,
    tasks: list[dict[str, Any]],
    my_id: str,
    keywords: tuple[str, ...],
    separate: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, list[str], list[str]]:
    """Returns (verification comments, sign-off body, used task keys, skipped task keys).

    Each verification comment is {"pool": "combined" | reporter name, "body": ADF doc}.
    Reporters matching `separate` (case-insensitive name/accountId substring) get their own
    comment(s); everyone else is combined. Tickets of one reporter are kept together in the
    same comment whenever that reporter's tickets fit in one.
    """
    limit = max_comment_chars()
    found: list[tuple[dict[str, Any], list[dict[str, Any]], str]] = []
    skipped: list[str] = []
    for task in tasks:
        comments = matching_comments(
            jira_get_issue_comments(jira.base, jira.email, jira.token, task["key"]), my_id, keywords
        )
        if not comments:
            skipped.append(task["key"])
            continue
        rid = ((task["fields"].get("reporter") or {}).get("accountId") or "").strip()
        found.append((task, comments, rid))
    if not found:
        return [], None, [], skipped

    # reporter groups in first-seen order; task order is kept inside a group
    groups: dict[str, list[tuple[dict[str, Any], list[dict[str, Any]]]]] = {}
    names: dict[str, str] = {}
    for task, comments, rid in found:
        groups.setdefault(rid, []).append((task, comments))
        rep = task["fields"].get("reporter") or {}
        names.setdefault(rid, rep.get("displayName") or rid)

    def wants_separate(rid: str) -> bool:
        hay = f"{names[rid]} {rid}".lower()
        return any(term.lower() in hay for term in separate)

    header = len(found) > 1
    combined_units: list[list[list[dict[str, Any]]]] = []
    separate_pools: list[tuple[str, list[list[dict[str, Any]]]]] = []
    for rid, items in groups.items():
        blocks = [task_block(jira, t, c, header) for t, c in items]
        if separate and wants_separate(rid):
            separate_pools.append((names[rid], blocks))
        else:
            combined_units.append(blocks)

    def pack_units(units: list[list[list[dict[str, Any]]]]) -> list[list[dict[str, Any]]]:
        flat: list[list[dict[str, Any]]] = []
        for blocks in units:
            merged: list[dict[str, Any]] = []
            for i, blk in enumerate(blocks):
                merged += ([{"type": "rule"}] if i else []) + blk
            # whole reporter group as one unit if it fits, else task by task
            flat.extend([merged] if doc_size(merged) <= limit else blocks)
        return pack_blocks(flat, limit)

    out: list[dict[str, Any]] = []
    for part in pack_units(combined_units):
        out.append({"pool": "combined", "body": doc(part)})
    for name, blocks in separate_pools:
        for part in pack_blocks(blocks, limit):
            out.append({"pool": name, "body": doc(part)})

    reporters = {rid: names[rid] for rid in groups if rid and rid != my_id}
    signoff = doc([signoff_paragraph(list(reporters.items()))])
    used = [t["key"] for items in groups.values() for t, _ in items]
    return out, signoff, used, skipped


# ---------------------------------------------------------------- HTML preview

def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _inline(node: dict[str, Any]) -> str:
    t = node.get("type")
    if t == "text":
        out = _esc(node.get("text", ""))
        for m in node.get("marks") or []:
            mt = m.get("type")
            if mt == "strong":
                out = f"<b>{out}</b>"
            elif mt == "em":
                out = f"<i>{out}</i>"
            elif mt == "code":
                out = f"<code>{out}</code>"
            elif mt == "link":
                out = f'<a href="{_esc((m.get("attrs") or {}).get("href", "#"))}">{out}</a>'
        return out
    if t == "hardBreak":
        return "<br>"
    if t == "mention":
        return f'<span class="mention">{_esc((node.get("attrs") or {}).get("text", "@user"))}</span>'
    return "".join(_inline(c) for c in node.get("content") or [])


def adf_to_html(node: dict[str, Any]) -> str:
    t = node.get("type")
    kids = "".join(adf_to_html(c) for c in node.get("content") or [])
    if t == "doc":
        return kids
    if t == "paragraph":
        return f"<p>{_inline(node) or '&nbsp;'}</p>"
    if t == "heading":
        return f"<h{(node.get('attrs') or {}).get('level', 3)}>{_inline(node)}</h{(node.get('attrs') or {}).get('level', 3)}>"
    if t == "rule":
        return "<hr>"
    if t == "bulletList":
        return f"<ul>{kids}</ul>"
    if t == "orderedList":
        return f"<ol>{kids}</ol>"
    if t == "listItem":
        return f"<li>{kids}</li>"
    if t == "codeBlock":
        return f"<pre>{_esc(adf_to_plain_text(node))}</pre>"
    if t == "blockquote":
        return f"<blockquote>{kids}</blockquote>"
    if t in ("mediaSingle", "mediaGroup"):
        return f'<div class="media">{kids}</div>'
    if t == "media":
        a = node.get("attrs") or {}
        name = _esc(a.get("alt") or a.get("id") or "attachment")
        size = f" ({a['width']}x{a['height']})" if a.get("width") else ""
        return f'<div class="shot">[attachment: {name}{size}]<br><small>shown as the real image/file in JIRA</small></div>'
    return kids or _inline(node)


def write_html_preview(release_key: str, comments: list[dict[str, Any]]) -> None:
    cards = "".join(
        f"<div class=c><div class=h>Comment {i} of {len(comments)} on <b>{_esc(release_key)}</b> - "
        f"{_esc(c['label'])} (not posted)</div>{adf_to_html(c['body'])}</div>"
        for i, c in enumerate(comments, 1)
    )
    PREVIEW_HTML.write_text(
        "<!doctype html><meta charset=utf-8><title>Release comment preview</title><style>"
        "body{font:14px -apple-system,Segoe UI,sans-serif;background:#f4f5f7;margin:0;padding:24px}"
        ".c{max-width:860px;margin:0 auto 20px;background:#fff;border:1px solid #dfe1e6;border-radius:3px;padding:16px 20px}"
        ".h{color:#5e6c84;font-size:12px;margin-bottom:10px}p{margin:0 0 8px}hr{border:0;border-top:2px solid #dfe1e6;margin:16px 0}"
        "pre{background:#f4f5f7;padding:10px;overflow:auto;border-radius:3px}.mention{background:#deebff;color:#0747a6;border-radius:3px;padding:0 3px}"
        ".shot{border:1px dashed #97a0af;background:#fafbfc;color:#5e6c84;padding:18px;margin:6px 0;text-align:center}"
        "a{color:#0052cc}code{background:#f4f5f7;padding:0 3px}"
        f"</style>{cards}"
    )


def labelled(bodies: list[dict[str, Any]], signoff: dict[str, Any] | None) -> list[dict[str, Any]]:
    out = []
    for i, b in enumerate(bodies, 1):
        who = "combined" if b["pool"] == "combined" else f"separate: {b['pool']}"
        out.append({
            "label": f"verification {i}/{len(bodies)} ({who}, {doc_size(b['body']['content'])} chars)",
            "kind": "comments",
            "body": b["body"],
        })
    if signoff:
        out.append({"label": "sign-off (separate comment)", "kind": "signoff", "body": signoff})
    return out


# ---------------------------------------------------------------- main

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("key", nargs="?", help="Task key (e.g. LINUX-123) or Release key (e.g. DEVOPS-456)")
    parser.add_argument("--only-given", action="store_true",
                        help="With a task key: use just that task instead of every task linked to the release")
    parser.add_argument("--keyword", action="append", help="Override keywords (repeatable)")
    parser.add_argument(
        "--post", nargs="?", const="all", choices=("all", "comments", "signoff"),
        help="Publish on the release ticket: all (verification + sign-off, default when the flag is "
             "given alone), comments (verification only) or signoff (sign-off only). Omit for preview only.",
    )
    parser.add_argument("--separate-reporter", action="append", default=[], metavar="NAME",
                        help="Post this reporter's task comments as their own comment(s) (name or accountId "
                             "substring, repeatable); all other tasks stay combined")
    parser.add_argument("--render-json", action="store_true",
                        help="Only re-render release_comment_preview.json to HTML (no JIRA calls)")
    args = parser.parse_args()
    if args.render_json:
        saved = json.loads(PREVIEW_FILE.read_text())
        write_html_preview(saved["release"], saved.get("comments") or [{"label": "comment", "body": saved["body"]}])
        print(f"Wrote {PREVIEW_HTML}")
        return
    if not args.key:
        parser.error("key is required")

    load_dotenv(Path(__file__).resolve().parent / ".env")
    jira = Jira(_require_env("JIRA_BASE_URL"), _require_env("JIRA_EMAIL"), _require_env("JIRA_API_TOKEN"))
    keywords = tuple(args.keyword) if args.keyword else comment_keywords()

    start = jira.issue(args.key.strip().upper())
    if is_release(start):
        release, tasks = start, tasks_of_release(jira, start)
    else:
        release = find_release_for_task(jira, start)
        tasks = [start] if args.only_given else tasks_of_release(jira, release)
    if not tasks:
        sys.exit(f"{release['key']}: no linked task tickets found.")

    me = jira.myself()
    bodies, signoff, used, skipped = build_comments(
        jira, tasks, (me.get("accountId") or "").strip(), keywords, tuple(args.separate_reporter)
    )

    print(f"Release ticket : {release['key']}")
    print(f"Keywords       : {', '.join(keywords)}")
    print(f"Tasks included : {', '.join(used) or '-'}  (grouped by reporter)")
    if skipped:
        print(f"No matching comment from you on: {', '.join(skipped)}", file=sys.stderr)
    if not bodies:
        sys.exit("Nothing to draft.")

    limit = max_comment_chars()
    for pool in dict.fromkeys(b["pool"] for b in bodies):
        n = sum(1 for b in bodies if b["pool"] == pool)
        if n > 1:
            print(
                f"\n!! '{pool}' comments exceed the JIRA size limit ({limit} chars), so they are split "
                f"into {n} comments (reporter groups and tasks are kept whole where possible).",
                file=sys.stderr,
            )

    items = labelled(bodies, signoff)
    for i, item in enumerate(items, 1):
        print(f"\n----- comment {i}/{len(items)}: {item['label']} -----")
        print(adf_to_plain_text(item["body"]))
    PREVIEW_FILE.write_text(json.dumps({"release": release["key"], "comments": items}, indent=2))
    write_html_preview(release["key"], items)
    print(f"\n(Saved {PREVIEW_FILE.name} and {PREVIEW_HTML.name} - open the .html in a browser)")

    if not args.post:
        print("Preview only. Re-run with --post [all|comments|signoff] to publish on the release ticket.")
        return
    for item in items:
        if args.post != "all" and item["kind"] != args.post:
            continue
        res = jira.post_comment(release["key"], item["body"])
        print(f"Posted {item['label']} -> comment {res.get('id')} on {release['key']}")
    print(f"{jira.base}/browse/{release['key']}")


if __name__ == "__main__":
    main()
