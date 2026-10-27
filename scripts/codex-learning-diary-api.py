#!/usr/bin/env python3
"""Scan local Codex evidence and update the Hugo learning diary through API mode."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


UTC = timezone.utc
SHANGHAI = timezone(timedelta(hours=8))

BLOG_ROOT = Path(os.environ.get("DIARY_BLOG_ROOT", "/Users/liuhaihan/Documents/ChatGPT/非洲鸡的小窝"))
DATA_PATH = BLOG_ROOT / "data" / "learning.yaml"
SESSIONS_ROOT = Path(os.environ.get("DIARY_SESSIONS_ROOT", "/Users/liuhaihan/.codex/sessions"))
CODEX_HOME = Path(os.environ.get("CODEX_HOME", "/Users/liuhaihan/.codex"))
STATE_PATH = Path(
    os.environ.get(
        "DIARY_STATE_PATH",
        "/Users/liuhaihan/.codex/automation-state/codex-project-learning-diary-api.json",
    )
)
LEGACY_STATE_PATH = Path(
    os.environ.get(
        "DIARY_LEGACY_STATE_PATH",
        "/Users/liuhaihan/.codex/automation-state/codex-project-learning-diary.json",
    )
)
CODEX_CLI = os.environ.get(
    "CODEX_CLI",
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
)
HUGO = os.environ.get("HUGO", "/opt/homebrew/bin/hugo")
MAX_EVIDENCE_CHARS = 60000
MAX_SESSION_MESSAGES = 8
EXCLUDED_CWDS = {
    BLOG_ROOT.resolve(),
    Path("/Users/liuhaihan/Documents/Codex/2026-10-10/di").resolve(),
}
ALLOWED_PROJECT_BASES = (
    Path("/Users/liuhaihan/Documents").resolve(),
    Path("/Users/liuhaihan/Downloads").resolve(),
)
SKIP_DIRS = {".git", "node_modules", "public", "resources", ".venv", "venv", "__pycache__"}


def parse_timestamp(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def format_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def redact_private_text(value: str) -> str:
    value = re.sub(r"/Users/[^\s,;，。)]+", "本地项目", value)
    value = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}\b", "[redacted]", value)
    return value.strip()


def run_command(command: List[str], cwd: Optional[Path] = None, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        cwd=str(cwd) if cwd else None,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )


def read_json(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def write_json_atomic(path: Path, value: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent), prefix=f".{path.name}.", delete=False
    ) as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temporary = Path(handle.name)
    temporary.replace(path)


def load_state() -> Dict[str, Any]:
    state = read_json(STATE_PATH) if STATE_PATH.exists() else {}
    if state.get("last_successful_scan_utc"):
        return state

    legacy = read_json(LEGACY_STATE_PATH)
    legacy_timestamp = legacy.get("last_successful_scan_utc")
    if legacy_timestamp:
        return {
            "schema_version": 1,
            "automation_id": "codex-learning-diary-api",
            "last_successful_scan_utc": legacy_timestamp,
            "projects": legacy.get("projects") or {},
        }

    return {
        "schema_version": 1,
        "automation_id": "codex-learning-diary-api",
        "last_successful_scan_utc": format_timestamp(datetime.now(UTC) - timedelta(days=1)),
        "projects": {},
    }


def extract_message_text(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    pieces = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("type") not in {"output_text", "input_text"}:
            continue
        text = item.get("text")
        if isinstance(text, str) and text.strip():
            pieces.append(text.strip())
    return normalize_text(" ".join(pieces))


def path_is_allowed(path: Path) -> bool:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return False
    if resolved in EXCLUDED_CWDS or not resolved.exists() or not resolved.is_dir():
        return False
    return any(resolved == base or base in resolved.parents for base in ALLOWED_PROJECT_BASES)


def scan_session_file(path: Path, since: datetime) -> Optional[Dict[str, Any]]:
    try:
        if datetime.fromtimestamp(path.stat().st_mtime, UTC) < since:
            return None
    except OSError:
        return None

    metadata: Dict[str, Any] = {}
    messages: List[Tuple[datetime, str]] = []
    completion_messages: List[Tuple[datetime, str]] = []

    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                try:
                    record = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue

                record_type = record.get("type")
                payload = record.get("payload") or {}
                if record_type == "session_meta" and isinstance(payload, dict):
                    for key in ("id", "cwd", "originator", "source", "model_provider"):
                        if payload.get(key) is not None and key not in metadata:
                            metadata[key] = payload[key]

                timestamp = parse_timestamp(record.get("timestamp"))
                if timestamp is None or timestamp < since:
                    continue

                if record_type == "response_item" and payload.get("type") == "message":
                    if payload.get("role") != "assistant":
                        continue
                    text = extract_message_text(payload.get("content"))
                    if text:
                        messages.append((timestamp, text))
                elif record_type == "event_msg" and payload.get("type") == "task_complete":
                    text = payload.get("last_agent_message")
                    if isinstance(text, str) and text.strip():
                        completion_messages.append((timestamp, normalize_text(text)))
    except OSError:
        return None

    cwd_value = metadata.get("cwd")
    if not isinstance(cwd_value, str):
        return None
    cwd = Path(cwd_value).expanduser()
    if not path_is_allowed(cwd):
        return None
    if not messages and not completion_messages:
        return None

    combined: List[Tuple[datetime, str]] = []
    seen = set()
    for timestamp, text in messages + completion_messages:
        key = normalize_text(text)
        if key in seen:
            continue
        seen.add(key)
        combined.append((timestamp, text))
    combined.sort(key=lambda item: item[0])

    return {
        "session_id": metadata.get("id") or path.stem.removeprefix("rollout-")[:80],
        "cwd": str(cwd.resolve()),
        "originator": metadata.get("originator"),
        "source": metadata.get("source"),
        "started_at": combined[0][0].isoformat(),
        "messages": [
            {"timestamp": timestamp.isoformat(), "text": redact_private_text(text[:2400])}
            for timestamp, text in combined[-MAX_SESSION_MESSAGES:]
        ],
    }


def scan_sessions(since: datetime) -> List[Dict[str, Any]]:
    if not SESSIONS_ROOT.exists():
        return []
    sessions = []
    for path in SESSIONS_ROOT.rglob("*.jsonl"):
        session = scan_session_file(path, since)
        if session:
            sessions.append(session)
    sessions.sort(key=lambda item: item["started_at"])
    return sessions


def git_evidence(project: Path, since: datetime) -> Tuple[List[str], str]:
    is_git = run_command(["git", "rev-parse", "--is-inside-work-tree"], cwd=project).returncode == 0
    if not is_git:
        return [], ""

    log_result = run_command(
        [
            "git",
            "log",
            f"--since={since.astimezone(SHANGHAI).strftime('%Y-%m-%d %H:%M:%S %z')}",
            "--date=iso",
            "--pretty=format:%h | %ad | %s",
            "-12",
        ],
        cwd=project,
    )
    status_result = run_command(["git", "status", "--short"], cwd=project)
    commits = [line.strip() for line in log_result.stdout.splitlines() if line.strip()]
    status = [line.strip() for line in status_result.stdout.splitlines() if line.strip()]
    fingerprint = hashlib.sha256(
        (log_result.stdout + "\n" + status_result.stdout).encode("utf-8", errors="replace")
    ).hexdigest()
    lines = []
    if commits:
        lines.append("Recent commits:\n" + "\n".join(commits))
    if status:
        lines.append("Current worktree changes (not proof by themselves):\n" + "\n".join(status[:40]))
    return lines, fingerprint


def nongit_evidence(project: Path, since: datetime) -> Tuple[List[str], str]:
    changed = []
    digest = hashlib.sha256()
    try:
        for root, directories, files in os.walk(project):
            directories[:] = [name for name in directories if name not in SKIP_DIRS and not name.startswith(".")]
            root_path = Path(root)
            for name in files:
                file_path = root_path / name
                try:
                    stat = file_path.stat()
                except OSError:
                    continue
                digest.update(f"{file_path}:{stat.st_size}:{stat.st_mtime_ns}".encode("utf-8"))
                if datetime.fromtimestamp(stat.st_mtime, UTC) >= since:
                    changed.append(str(file_path.relative_to(project)))
    except OSError:
        return [], digest.hexdigest()
    changed.sort()
    return (["Files changed since the last scan (not proof by themselves):\n" + "\n".join(changed[:40])] if changed else []), digest.hexdigest()


def discover_projects(state: Dict[str, Any], sessions: Iterable[Dict[str, Any]]) -> List[Path]:
    candidates = set()
    for value in (state.get("projects") or {}).keys():
        candidates.add(Path(value))
    for session in sessions:
        candidates.add(Path(session["cwd"]))
    projects = []
    for candidate in candidates:
        if path_is_allowed(candidate):
            projects.append(candidate.resolve())
    return sorted(set(projects), key=lambda path: str(path))


def load_existing_entries() -> Tuple[List[Dict[str, str]], str]:
    if not DATA_PATH.exists():
        return [], ""
    text = DATA_PATH.read_text(encoding="utf-8")
    entries = []
    current: Optional[Dict[str, str]] = None
    for line in text.splitlines():
        date_match = re.match(r'^\s*-\s+date:\s*["\']?(\d{4}-\d{2}-\d{2})["\']?\s*$', line)
        title_match = re.match(r'^\s+title:\s*["\'](.*)["\']\s*$', line)
        if date_match:
            if current:
                entries.append(current)
            current = {"date": date_match.group(1)}
        elif current and title_match:
            current["title"] = title_match.group(1).replace('\\"', '"')
    if current:
        entries.append(current)
    return entries, text


def yaml_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").strip() + '"'


def parse_model_json(text: str) -> Dict[str, Any]:
    candidates = [text]
    candidates.extend(re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE))
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise RuntimeError("API 返回的内容不是可解析的 JSON")


def validate_entries(raw_entries: Any, evidence: str, existing: List[Dict[str, str]]) -> List[Dict[str, str]]:
    if not isinstance(raw_entries, list):
        return []
    known_urls = set(re.findall(r"https?://[^\s)\]>]+", evidence))
    known_fingerprints = {
        (entry.get("date", ""), normalize_text(entry.get("title", "")).lower()) for entry in existing
    }
    today = datetime.now(SHANGHAI).date().isoformat()
    accepted = []
    for raw in raw_entries:
        if not isinstance(raw, dict):
            continue
        date = raw.get("date")
        title = raw.get("title")
        if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or date > today:
            continue
        if not isinstance(title, str) or not normalize_text(title):
            continue
        title = redact_private_text(normalize_text(title))[:120]
        fingerprint = (date, title.lower())
        if fingerprint in known_fingerprints:
            continue
        note = raw.get("note", "")
        if not isinstance(note, str):
            note = ""
        note = redact_private_text(normalize_text(note))[:420]
        url = raw.get("url")
        if not isinstance(url, str):
            url = ""
        url = url.strip()
        if url.startswith("http") and url not in known_urls:
            url = ""
        if url.startswith("/posts/"):
            slug = url.removeprefix("/posts/").strip("/")
            if not any(BLOG_ROOT.joinpath("content", "posts").glob(f"{slug}.md")):
                url = ""
        if url and not (url.startswith("http") or url.startswith("/posts/")):
            url = ""
        entry = {"date": date, "title": title}
        if note:
            entry["note"] = note
        if url:
            entry["url"] = url
        accepted.append(entry)
        known_fingerprints.add(fingerprint)
    return accepted


def insert_entries(text: str, entries: List[Dict[str, str]]) -> str:
    marker = "entries:\n"
    index = text.find(marker)
    if index < 0:
        raise RuntimeError(f"{DATA_PATH} 缺少 entries: 根节点")
    blocks = []
    for entry in sorted(entries, key=lambda item: item["date"], reverse=True):
        lines = [f"  - date: {yaml_quote(entry['date'])}", f"    title: {yaml_quote(entry['title'])}"]
        if entry.get("url"):
            lines.append(f"    url: {yaml_quote(entry['url'])}")
        if entry.get("note"):
            lines.append(f"    note: {yaml_quote(entry['note'])}")
        blocks.append("\n".join(lines))
    suffix = text[index + len(marker) :]
    separator = "\n\n" if suffix and not suffix.startswith("\n") else "\n"
    return text[: index + len(marker)] + "\n\n".join(blocks) + separator + suffix


def build_evidence(since: datetime, sessions: List[Dict[str, Any]], state: Dict[str, Any]) -> Tuple[str, Dict[str, str]]:
    projects = discover_projects(state, sessions)
    sessions_by_project: Dict[str, List[Dict[str, Any]]] = {}
    for session in sessions:
        sessions_by_project.setdefault(session["cwd"], []).append(session)

    evidence_parts = [
        f"Scan window starts at {since.astimezone(SHANGHAI).isoformat()} Asia/Shanghai.",
        "Only local project evidence is included. Assistant messages are the primary evidence; file changes alone are not proof of learning progress.",
    ]
    fingerprints: Dict[str, str] = {}
    for project in projects:
        git_lines, fingerprint = git_evidence(project, since)
        if not fingerprint:
            nongit_lines, fingerprint = nongit_evidence(project, since)
            evidence_lines = nongit_lines
        else:
            evidence_lines = git_lines
        fingerprints[str(project)] = fingerprint
        project_sessions = sessions_by_project.get(str(project), [])
        if not evidence_lines and not project_sessions:
            continue
        evidence_parts.append(f"\n## Project: {project.name} ({project})")
        if evidence_lines:
            evidence_parts.extend(evidence_lines)
        for session in project_sessions:
            evidence_parts.append(
                f"\n### Codex session {session['session_id']} ({session.get('started_at', '')})"
            )
            for message in session["messages"]:
                evidence_parts.append(f"- {message['timestamp']}: {message['text']}")

    evidence = "\n".join(evidence_parts)
    if len(evidence) > MAX_EVIDENCE_CHARS:
        evidence = evidence[:MAX_EVIDENCE_CHARS] + "\n[Evidence truncated]"
    return evidence, fingerprints


def build_prompt(evidence: str, existing: List[Dict[str, str]]) -> str:
    existing_titles = [f"{entry.get('date', '')} | {entry.get('title', '')}" for entry in existing[:120]]
    return f"""你是一个本地学习日记筛选器。你只能根据下面的可核实证据，判断是否有值得写入 Hugo 学习日记的实际进展。

规则：
1. 只记录已经完成、复核、提交或形成实质学习材料的进展。普通聊天、计划、进行中、没有结果的文件变化不要记录。
2. 助手消息是主要证据；Git 提交可作为辅助证据。不要把文件修改时间单独当成学习成果。
3. 日期使用事件发生的北京时间日期；不能使用未来日期。
4. title 用简洁中文，不暴露本地绝对路径、凭据、隐私或未公开项目细节。
5. note 最多一句到两句，事实不足时保留“待验证”，不要杜撰掌握程度、效果、作者感受或公开链接。
6. 只有证据中出现并且确实相关的公开链接才填写 url，否则省略。
7. 已有条目只用于去重，不要重复改写。

只返回一个 JSON 对象，不要 Markdown，不要解释：
{{"has_progress": true, "entries": [{{"date": "YYYY-MM-DD", "title": "...", "note": "...", "url": "https://..."}}], "reason": "简短说明"}}

已有条目：
{json.dumps(existing_titles, ensure_ascii=False)}

本次扫描证据：
{evidence}
"""


def ensure_api_mode() -> None:
    config_path = CODEX_HOME / "config.toml"
    try:
        config_text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"无法读取 Codex 配置: {config_path}") from exc
    if not re.search(r"^\s*preferred_auth_method\s*=\s*[\"']apikey[\"']\s*$", config_text, re.MULTILINE):
        raise RuntimeError("当前 Codex 不是 API Key 模式，已停止以免误用订阅账号")


def call_api(prompt: str) -> Dict[str, Any]:
    ensure_api_mode()
    output_path = None
    environment = os.environ.copy()
    environment.update(
        {
            "CODEX_HOME": str(CODEX_HOME),
            "HOME": "/Users/liuhaihan",
            "CODEX_API_AUTOMATION": "1",
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        }
    )
    with tempfile.TemporaryDirectory(prefix="codex-learning-diary-") as temporary_dir:
        output_path = Path(temporary_dir) / "last-message.txt"
        command = [
            CODEX_CLI,
            "exec",
            "--ephemeral",
            "--sandbox",
            "read-only",
            "--color",
            "never",
            "-C",
            str(BLOG_ROOT),
            "--output-last-message",
            str(output_path),
            "-",
        ]
        model = os.environ.get("CODEX_DIARY_MODEL", "gpt-6.1-sol")
        if model not in {"gpt-6.1-sol", "gpt-6-luna"}:
            raise RuntimeError("仅允许使用 gpt-6.1-sol 或 gpt-6-luna")
        command[2:2] = ["--model", model]
        result = subprocess.run(
            command,
            input=prompt,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            timeout=int(os.environ.get("CODEX_DIARY_API_TIMEOUT", "900")),
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout)[-4000:]
            raise RuntimeError(f"Codex API 调用失败 (exit {result.returncode}):\n{detail}")
        if not output_path.exists():
            raise RuntimeError("Codex API 调用成功但没有生成最终消息")
        return parse_model_json(output_path.read_text(encoding="utf-8", errors="replace"))


def validate_hugo() -> None:
    result = run_command(
        [HUGO, "--gc", "--minify", "--baseURL", "https://seasealji.github.io/"],
        cwd=BLOG_ROOT,
        timeout=300,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout)[-6000:]
        raise RuntimeError(f"Hugo 构建失败:\n{detail}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="调用 API 并输出结果，但不写入文件或推进水位")
    parser.add_argument("--since", help="覆盖扫描起点，使用 ISO 8601 时间")
    args = parser.parse_args()

    if not BLOG_ROOT.is_dir() or not DATA_PATH.exists():
        raise RuntimeError(f"博客目录或学习日记不存在: {BLOG_ROOT}")
    state = load_state()
    since = parse_timestamp(args.since) if args.since else parse_timestamp(state.get("last_successful_scan_utc"))
    if since is None:
        raise RuntimeError("扫描水位无效")

    sessions = scan_sessions(since)
    evidence, fingerprints = build_evidence(since, sessions, state)
    existing, yaml_text = load_existing_entries()
    if len(evidence.strip().splitlines()) <= 2:
        print(json.dumps({"status": "no_evidence", "since": format_timestamp(since)}, ensure_ascii=False))
        if not args.dry_run:
            state.update(
                {
                    "last_successful_scan_utc": format_timestamp(datetime.now(UTC)),
                    "projects": {path: {"fingerprint": value, "exists": True} for path, value in fingerprints.items()},
                }
            )
            write_json_atomic(STATE_PATH, state)
        return 0

    result = call_api(build_prompt(evidence, existing))
    entries = validate_entries(result.get("entries"), evidence, existing)
    report = {
        "status": "dry_run" if args.dry_run else "ok",
        "has_progress": bool(result.get("has_progress")),
        "new_entries": entries,
        "reason": redact_private_text(str(result.get("reason", "")))[:500],
        "sessions": len(sessions),
        "projects": len(fingerprints),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.dry_run:
        return 0

    if entries:
        backup = DATA_PATH.read_bytes()
        try:
            DATA_PATH.write_text(insert_entries(yaml_text, entries), encoding="utf-8")
            validate_hugo()
        except Exception:
            DATA_PATH.write_bytes(backup)
            raise

    state.update(
        {
            "last_successful_scan_utc": format_timestamp(datetime.now(UTC)),
            "projects": {path: {"fingerprint": value, "exists": True} for path, value in fingerprints.items()},
        }
    )
    write_json_atomic(STATE_PATH, state)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as error:
        print(f"codex-learning-diary-api: {error}", file=sys.stderr)
        raise SystemExit(1)
