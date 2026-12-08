"""humanize-claude-code 스킬의 결정적 처리를 모은 스크립트.

모델이 판단해야 하는 일(세션별 AI 문체 판정, 항목 문구 작성, 메모리 문장 고치기)만 SKILL.md 가 맡고,
세션 고르기·텍스트 추출·횟수 누적·가이드 재구성·훅 출력·메모리 백업과 검사는 여기서 한다.
훅에서도 불리므로 표준 라이브러리만 쓰고 macOS·Windows 의 python 3.8 이상에서 돈다.

상태·가이드·기준 사본은 플러그인 데이터 폴더(${CLAUDE_PLUGIN_DATA})에 둔다.
플러그인 폴더는 업데이트할 때마다 바뀌어서 그 안에 쓰면 상태가 사라진다.

사용법:
    python3 humanize.py <서브커맨드> <데이터 폴더> [인자...]

서브커맨드:
    hook            SessionStart 훅. 가이드를 주입하고 분석이 필요하면 알림을 띄운다
    refs            im-not-ai 원본 기준 파일이 바뀌었는지 보고 바뀌었으면 갱신한다
    collect         프로젝트별 미분석 세션을 최대 10개씩 골라 응답 텍스트를 work/ 에 뽑는다
    commit          work/run.json 판정 결과를 누적하고 guide.md·evicted.md 를 다시 쓴다
    ban             <낱말> <대신> [예외...] 금지 낱말을 등록하고 guide.md 를 다시 쓴다
    unban           <낱말> 금지 낱말을 지우고 guide.md 를 다시 쓴다
    ban-scan        <낱말> 메모리 파일에서 그 낱말이 나온 줄을 '경로:줄번호:줄' 로 출력한다
    memory-collect  [낱말] 메모리 파일마다 볼 패턴·낱말을 고르고 백업한 뒤 결과 파일을 만든다
    memory-check    결과 파일에서 바뀌면 안 되는 자리가 바뀌었는지 원본과 비교한다
    memory-apply    검사를 통과한 결과 파일을 메모리 원본 자리에 쓰고 기록한다
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shutil
import sys
import urllib.request
import webbrowser
from pathlib import Path
from typing import Dict, List, Tuple, TypedDict

DEFAULT_SKILL_NAME = "humanize-claude-code"
DEFAULT_SKILL_COMMAND = "/humanize-claude-code:humanize-claude-code"
DEFAULT_SESSIONS_PER_PROJECT = 10
DEFAULT_GUIDE_LIMIT = 15
DEFAULT_RECUR_SESSIONS = 2
DEFAULT_ALERT_DAYS = 7
DEFAULT_REFERENCE_BASE = (
    "https://raw.githubusercontent.com/epoko77-ai/im-not-ai/main/skills/humanize-korean/references/"
)
DEFAULT_REFERENCE_FILES = ("diagnosis-rules.md", "quick-rules.md", "ai-tell-taxonomy.md", "rewriting-playbook.md")
DEFAULT_SKILL_REPO = "https://github.com/HiMyNameIsDavidKim/humanize-claude-code-skill"
DEFAULT_BACKUP_KEEP = 3
# 서브에이전트 하나가 맡는 메모리 묶음의 글자 수 상한
DEFAULT_BATCH_CHARS = 30000
# Claude Code 메모리 형식이 정한 볼드 라벨. 볼드 남용 패턴으로 고치면 안 된다
DEFAULT_KEEP_LABELS = ("**Why:**", "**How to apply:**")
# 개념어 따옴표 강조 패턴. 고치면 따옴표가 사라지므로 이 패턴을 볼 때는 인용 비교를 하지 않는다
DEFAULT_QUOTE_PATTERN = "J-2"

BUNDLED_REFERENCES = Path(__file__).resolve().parent.parent / "references"
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))).expanduser()
PROJECTS_DIR = CLAUDE_DIR / "projects"
SETTINGS_PATH = CLAUDE_DIR / "settings.json"
DATA_DIR = Path(sys.argv[2])
STATE_PATH = DATA_DIR / "state.json"
GUIDE_PATH = DATA_DIR / "guide.md"
EVICTED_PATH = DATA_DIR / "evicted.md"
ALERT_PATH = DATA_DIR / "alert.html"
BANNED_PATH = DATA_DIR / "banned.json"
BACKUP_DIR = DATA_DIR / "memory-backup"
REFERENCES_DIR = DATA_DIR / "references"
WORK_DIR = DATA_DIR / "work"
MANIFEST_PATH = WORK_DIR / "manifest.json"
RUN_PATH = WORK_DIR / "run.json"
MEMORY_WORK_DIR = WORK_DIR / "memory"
MEMORY_MANIFEST_PATH = MEMORY_WORK_DIR / "manifest.json"

CODE_FENCE = re.compile(r"```.*?```", re.S)
FRONTMATTER = re.compile(r"\A---\r?\n.*?\r?\n---", re.S)
# 메모리 윤문에서 원본과 결과가 같은 순서·같은 바이트여야 하는 자리
PROTECTED: Dict[str, re.Pattern[str]] = {
    "코드 블록": CODE_FENCE,
    "인라인 코드": re.compile(r"`[^`\n]+`"),
    "URL": re.compile(r"https?://[^\s)>\]]+"),
    "파일 경로": re.compile(r"(?:[A-Za-z]:)?[\w.~-]*(?:[\\/][\w.-]+)+", re.ASCII),
    "링크": re.compile(r"\[\[[^\]\n]+\]\]"),
    "링크 주소": re.compile(r"\]\(([^)\s]+)\)"),
    "라벨": re.compile("|".join(map(re.escape, DEFAULT_KEEP_LABELS))),
    "인용": re.compile(r"\"[^\"\n]*\"|“[^”\n]*”|'[^'\n]*'|‘[^’\n]*’"),
}


class ItemText(TypedDict):
    """가이드 항목 하나를 이루는 문구. example 은 "원문" → "고친 문장" 한 줄이다."""

    rule: str
    instead: str
    example: str


class EvictedEntry(TypedDict):
    """가이드에서 뺀 항목의 기록."""

    evicted_on: str
    count_at_eviction: int
    recurrences: List[List[str]]


class MemoryRecord(TypedDict):
    """메모리 파일 하나에 이미 적용한 패턴·낱말과 그때의 내용 해시."""

    sha: str
    patterns: List[str]
    words: List[str]


class State(TypedDict):
    """state.json 의 형태. memory 키는 메모리 파일 경로별 적용 기록이다."""

    last_analyzed: str
    analyzed_ids: List[str]
    counts: Dict[str, int]
    items: Dict[str, ItemText]
    guide: List[str]
    evicted: Dict[str, EvictedEntry]
    reference_sha: Dict[str, str]
    memory: Dict[str, MemoryRecord]


# banned.json 의 낱말 하나. except 는 금지 낱말을 글자로 포함하지만 뜻이 다른 낱말이다(예약어라 함수형으로 정의)
BannedWord = TypedDict("BannedWord", {"instead": str, "except": List[str], "added_on": str})


class MemoryTarget(TypedDict):
    """memory-collect 가 고른 메모리 파일 하나.

    sha 는 고치기 전 원본 해시다. words 는 파일에 실제로 들어 있어 고칠 낱말,
    seen_words 는 본 것으로 기록할 낱말(들어 있지 않은 낱말 포함)이다.
    """

    source: str
    sha: str
    patterns: List[str]
    words: List[str]
    seen_words: List[str]
    result: str


class MemoryManifest(TypedDict):
    """memory-collect 결과. backup 은 이번 회차 백업 폴더다."""

    backup: str
    files: List[MemoryTarget]


class ManifestSession(TypedDict):
    """collect 가 고른 세션 하나."""

    id: str
    project: str
    chars: int


class Manifest(TypedDict):
    """collect 결과. commit 이 이것과 run.json 을 맞춰 본다."""

    current: str
    sessions: List[ManifestSession]


class RunResult(TypedDict):
    """모델이 work/run.json 에 쓰는 판정 결과."""

    sessions: Dict[str, List[str]]
    items: Dict[str, ItemText]


class HumanizeError(RuntimeError):
    """판정 결과가 collect 결과와 맞지 않아 반영할 수 없을 때 발생한다."""


def load_state() -> State:
    """state.json 을 읽는다. 아직 없으면 빈 상태를 돌려준다.

    Returns:
        현재 상태.
    """
    if not STATE_PATH.exists():
        return State(
            last_analyzed="",
            analyzed_ids=[],
            counts={},
            items={},
            guide=[],
            evicted={},
            reference_sha={},
            memory={},
        )
    state: State = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    # 메모리 윤문 이전 버전이 쓴 state.json 에는 memory 키가 없다
    state.setdefault("memory", {})
    return state


def save_state(state: State) -> None:
    """state.json 에 쓴다.

    Args:
        state: 저장할 상태.
    """
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_banned() -> Dict[str, BannedWord]:
    """banned.json 을 읽는다. 아직 없으면 빈 목록을 돌려준다.

    Returns:
        금지 낱말별 대신 쓸 말·예외 낱말·등록 날짜.
    """
    if not BANNED_PATH.exists():
        return {}
    return json.loads(BANNED_PATH.read_text(encoding="utf-8"))


def count_banned(text: str, word: str, excepted: List[str]) -> int:
    """예외 낱말 자리를 가린 뒤 금지 낱말이 나온 횟수를 센다.

    Args:
        text: 셀 글.
        word: 금지 낱말.
        excepted: 금지 낱말을 글자로 포함하지만 뜻이 다른 낱말.

    Returns:
        예외 낱말 밖에서 나온 횟수.
    """
    for other in excepted:
        text = text.replace(other, "\0")
    return text.count(word)


def banned_lines(text: str, word: str, excepted: List[str]) -> List[Tuple[int, str]]:
    """예외 낱말 밖에서 금지 낱말이 나온 줄을 찾는다. ban-scan 과 memory-collect 가 함께 쓴다.

    Args:
        text: 찾을 글.
        word: 금지 낱말.
        excepted: 금지 낱말을 글자로 포함하지만 뜻이 다른 낱말.

    Returns:
        (줄 번호, 줄) 목록. 줄 번호는 1부터 센다.
    """
    return [(i, line) for i, line in enumerate(text.splitlines(), 1) if count_banned(line, word, excepted)]


def memory_dirs() -> List[Path]:
    """메모리 폴더 목록을 돌려준다.

    프로젝트별 기본 위치에 더해 유저 설정의 autoMemoryDirectory 를 따른다.

    Returns:
        메모리 폴더 경로 목록.
    """
    # 최소 구현: 프로젝트 설정의 autoMemoryDirectory 는 보지 않는다. 폴더 이름으로는 프로젝트 경로를 되살릴 수 없어서다
    settings = json.loads(SETTINGS_PATH.read_text(encoding="utf-8")) if SETTINGS_PATH.exists() else {}
    custom = settings.get("autoMemoryDirectory")
    return sorted(PROJECTS_DIR.glob("*/memory")) + ([Path(custom).expanduser()] if custom else [])


def memory_files() -> List[Path]:
    """메모리 폴더 아래 모든 .md 파일을 하위 폴더까지 찾는다. MEMORY.md 인덱스도 들어간다.

    Returns:
        메모리 파일 경로 목록.
    """
    return sorted(f for folder in memory_dirs() for f in folder.glob("**/*.md"))


def file_sha(path: Path) -> str:
    """파일 내용의 sha256 을 구한다.

    Args:
        path: 파일 경로.

    Returns:
        16진수 해시.
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_keep_newlines(path: Path) -> str:
    """줄바꿈을 바꾸지 않고 utf-8 로 읽는다. read_text 는 CRLF 를 LF 로 바꾼다.

    Args:
        path: 파일 경로.

    Returns:
        파일 내용.
    """
    return path.read_bytes().decode("utf-8")


def list_sessions() -> List[Path]:
    """모든 프로젝트의 세션 기록 파일을 돌려준다.

    서브에이전트 기록은 세션 폴더 안에 따로 있으므로 프로젝트 폴더 바로 아래 jsonl 만 본다.

    Returns:
        세션 기록 파일 경로 목록.
    """
    return list(PROJECTS_DIR.glob("*/*.jsonl"))


def session_text(path: Path) -> str:
    """세션 기록에서 Claude 응답 텍스트만 뽑는다.

    도구 호출·도구 결과·thinking·서브에이전트 줄은 건너뛰고, 코드 블록은 지운다.

    Args:
        path: 세션 기록 파일.

    Returns:
        응답 사이를 구분선으로 이은 텍스트.
    """
    texts: List[str] = []
    with path.open(encoding="utf-8") as lines:
        for line in lines:
            record = json.loads(line)
            if record.get("type") != "assistant" or record.get("isSidechain"):
                continue
            content = record.get("message", {}).get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if block.get("type") == "text":
                    text = CODE_FENCE.sub("", block["text"]).strip()
                    if text:
                        texts.append(text)
    return "\n\n---\n\n".join(texts)


def find_current_session() -> str:
    """지금 스킬을 돌리는 세션 ID 를 찾는다.

    스킬이 도는 동안 계속 기록되는 파일이라 가장 최근에 수정됐고, 안에 스킬 호출이 있다.

    Returns:
        현재 세션 ID. 찾지 못하면 빈 문자열.
    """
    for path in sorted(list_sessions(), key=lambda p: p.stat().st_mtime, reverse=True):
        if DEFAULT_SKILL_NAME in path.read_text(encoding="utf-8"):
            return path.stem
    return ""


def count_pending(state: State, exclude_id: str) -> int:
    """아직 분석하지 않은 세션 수를 센다.

    Args:
        state: 현재 상태.
        exclude_id: 셈에서 뺄 세션 ID(진행 중인 세션).

    Returns:
        미분석 세션 수.
    """
    analyzed = set(state["analyzed_ids"])
    return sum(1 for p in list_sessions() if p.stem not in analyzed and p.stem != exclude_id)


def open_alert(message: str) -> None:
    """할 일을 적은 로컬 HTML 을 기본 브라우저로 연다.

    VS Code 확장이 SessionStart 의 systemMessage 를 화면에 그리지 않아 OS 와 상관없이 보이는 경로로 알린다.

    Args:
        message: 분석 경과와 미분석 세션 수를 담은 문장.
    """
    ALERT_PATH.write_text(
        '<!doctype html><meta charset="utf-8"><title>humanize-claude-code</title>'
        "<style>html{background:#16181c;color:#d4d7dd}a{color:#8ab4f8}code{background:#2a2d33;padding:2px 6px;"
        "border-radius:4px}</style>"
        '<body style="font-family:sans-serif;max-width:640px;margin:48px auto;padding:0 16px;line-height:1.6">'
        f"<h1>응답 문체 분석이 필요합니다</h1><p>{message}</p>"
        f"<p>Claude Code 에서 <code>{DEFAULT_SKILL_COMMAND}</code> 를 실행하세요.</p>"
        f'<p>스킬 저장소: <a href="{DEFAULT_SKILL_REPO}">HiMyNameIsDavidKim/humanize-claude-code-skill</a></p></body>',
        encoding="utf-8",
    )
    webbrowser.open(ALERT_PATH.as_uri())


def run_hook() -> None:
    """SessionStart 훅. 가이드를 주입하고, 분석 주기가 지났으면 유저에게 알린다.

    브라우저 알림은 새 세션 시작에서만 띄운다. 압축·/clear·재개에서도 이 훅이 돌기 때문이다.
    출력 JSON 은 ASCII 로 이스케이프한다. Windows 에서 콘솔 인코딩이 끼어들어도 깨지지 않게 하기 위해서다.
    """
    hook_input: Dict[str, str] = json.loads(sys.stdin.read() or "{}")
    session_id = hook_input.get("session_id", "")
    state = load_state()
    output: Dict[str, object] = {}
    if GUIDE_PATH.exists():
        output["hookSpecificOutput"] = {
            "hookEventName": "SessionStart",
            "additionalContext": GUIDE_PATH.read_text(encoding="utf-8"),
        }
    pending = count_pending(state, session_id)
    if state["last_analyzed"]:
        days = (datetime.date.today() - datetime.date.fromisoformat(state["last_analyzed"])).days
        due = days >= DEFAULT_ALERT_DAYS
        since = f"마지막 분석 후 {days}일 지남"
    else:
        due = True
        since = "아직 분석한 적 없음"
    if due and pending:
        message = f"{since}, 미분석 세션 {pending}개."
        output["systemMessage"] = f"[{DEFAULT_SKILL_NAME}] {message} {DEFAULT_SKILL_COMMAND} 를 실행하세요."
        if hook_input.get("source") == "startup":
            open_alert(message)
    if output:
        print(json.dumps(output))


def run_refs() -> None:
    """im-not-ai 원본 기준 파일을 받아 데이터 폴더 사본과 비교하고, 다르면 갱신한다.

    사본이 아직 없으면 플러그인에 묶어 배포한 파일로 먼저 채운다.
    받기에 실패하면 기존 사본을 그대로 쓰도록 실패만 알리고 넘어간다.
    """
    state = load_state()
    REFERENCES_DIR.mkdir(exist_ok=True)
    for name in DEFAULT_REFERENCE_FILES:
        local = REFERENCES_DIR / name
        if not local.exists():
            shutil.copyfile(BUNDLED_REFERENCES / name, local)
        try:
            with urllib.request.urlopen(DEFAULT_REFERENCE_BASE + name, timeout=20) as response:
                remote = response.read()
        except OSError as error:
            print(f"{name}: 받기 실패, 기존 사본 사용 ({error})")
            continue
        sha = hashlib.sha256(remote).hexdigest()
        if hashlib.sha256(local.read_bytes()).hexdigest() == sha:
            print(f"{name}: 변경 없음")
        else:
            local.write_bytes(remote)
            print(f"{name}: 원본이 바뀌어 갱신함")
        state["reference_sha"][name] = sha
    save_state(state)


def run_collect() -> None:
    """프로젝트별 미분석 세션을 최대 10개씩 골라 응답 텍스트를 work/ 에 쓰고, 금지 낱말이 나온 횟수를 센다."""
    state = load_state()
    banned = load_banned()
    analyzed = set(state["analyzed_ids"])
    current = find_current_session()
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    WORK_DIR.mkdir()
    sessions: List[ManifestSession] = []
    used = dict.fromkeys(banned, 0)
    for project in sorted(p for p in PROJECTS_DIR.iterdir() if p.is_dir()):
        candidates = [p for p in project.glob("*.jsonl") if p.stem not in analyzed and p.stem != current]
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for path in candidates[:DEFAULT_SESSIONS_PER_PROJECT]:
            text = session_text(path)
            if text:
                (WORK_DIR / f"{path.stem}.txt").write_text(text, encoding="utf-8")
            sessions.append(ManifestSession(id=path.stem, project=project.name, chars=len(text)))
            for word, entry in banned.items():
                used[word] += count_banned(text, word, entry["except"])
    manifest = Manifest(current=current, sessions=sessions)
    MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    to_read = [s for s in sessions if s["chars"]]
    print(f"현재 세션: {current or '찾지 못함'}")
    print(f"고른 세션 {len(sessions)}개, 읽을 세션 {len(to_read)}개(응답 텍스트가 없는 세션은 기록만 한다)")
    print(f"금지 낱말이 나온 횟수: {used or '-'}")
    for s in to_read:
        print(f"{WORK_DIR / (s['id'] + '.txt')}\t{s['chars']}자\t{s['project']}")


def render_guide(state: State, banned: Dict[str, BannedWord], today: str) -> str:
    """가이드 문서를 만든다. 패턴 절은 순위대로 바뀌고, 낱말 절은 유저가 지우기 전까지 남는다.

    Args:
        state: 반영을 마친 상태.
        banned: 금지 낱말 목록.
        today: 갱신 날짜.

    Returns:
        guide.md 내용.
    """
    lines = [f"# 응답 문체 가이드 ({DEFAULT_SKILL_NAME}, 갱신 {today})", ""]
    if state["guide"]:
        lines += ["지난 세션 응답에서 반복해 나온 AI 문체다. 응답을 쓸 때 아래 표현을 쓰지 말고 '대신' 형태로 쓴다.", ""]
    for pattern_id in state["guide"]:
        item = state["items"][pattern_id]
        lines.append(f"- **{pattern_id}** {item['rule']} → 대신: {item['instead']}")
        lines.append(f"  예: {item['example']}")
    if banned:
        lines += ["", "## 쓰지 않는 낱말", ""]
    for word, entry in banned.items():
        # 예외 낱말 끝 글자에 따라 조사(은/는)가 갈리므로 조사 없이 쓴다
        excepted = f" (해당 없음: {'·'.join(entry['except'])})" if entry["except"] else ""
        lines.append(f"- {word} → 대신: {entry['instead']}{excepted}")
    return "\n".join(lines) + "\n"


def write_guide(state: State) -> None:
    """guide.md 를 다시 쓴다. 가이드 패턴도 금지 낱말도 없으면 주입할 것이 없으므로 지운다.

    Args:
        state: 반영을 마친 상태.
    """
    banned = load_banned()
    if not state["guide"] and not banned:
        GUIDE_PATH.unlink(missing_ok=True)
        return
    GUIDE_PATH.write_text(render_guide(state, banned, datetime.date.today().isoformat()), encoding="utf-8")


def render_evicted(state: State) -> str:
    """가이드에서 뺀 항목 문서를 만든다.

    Args:
        state: 반영을 마친 상태.

    Returns:
        evicted.md 내용.
    """
    lines = [
        "# 가이드에서 뺀 항목",
        "",
        f"재발 기록은 분석 회차마다 그 패턴이 지배 패턴으로 나온 세션 수다. "
        f"한 회차에 {DEFAULT_RECUR_SESSIONS}세션 이상 재발하면 그 회차에 가이드로 되돌린다.",
        "",
        "| ID | 내용 | 뺀 날짜 | 뺄 때 누적 | 재발 기록 |",
        "|---|---|---|---|---|",
    ]
    for pattern_id, entry in sorted(state["evicted"].items()):
        recur = ", ".join(f"{d} {n}세션" for d, n in entry["recurrences"]) or "-"
        rule = state["items"][pattern_id]["rule"]
        lines.append(f"| {pattern_id} | {rule} | {entry['evicted_on']} | {entry['count_at_eviction']} | {recur} |")
    return "\n".join(lines) + "\n"


def run_commit() -> None:
    """work/run.json 판정 결과를 누적하고 가이드를 다시 만든다.

    Raises:
        HumanizeError: 판정하지 않은 세션이 있거나, 문구가 없는 패턴이나 예시가 없는 가이드 항목이 있을 때.
    """
    state = load_state()
    manifest: Manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    run: RunResult = json.loads(RUN_PATH.read_text(encoding="utf-8"))
    expected = {s["id"] for s in manifest["sessions"] if s["chars"]}
    missing = expected - set(run["sessions"])
    if missing:
        raise HumanizeError(f"판정하지 않은 세션: {sorted(missing)}")

    this_run: Dict[str, int] = {}
    for patterns in run["sessions"].values():
        for pattern_id in set(patterns):
            this_run[pattern_id] = this_run.get(pattern_id, 0) + 1
    for pattern_id, n in this_run.items():
        state["counts"][pattern_id] = state["counts"].get(pattern_id, 0) + n
    # run.json 문구가 기존 문구를 덮어쓴다. 기준이 바뀐 뒤 옛 항목을 다시 쓰는 경로다
    state["items"].update(run["items"])
    no_text = sorted(i for i in this_run if i not in state["items"])
    if no_text:
        raise HumanizeError(f"문구가 없는 새 패턴: {no_text}")

    today = datetime.date.today().isoformat()
    for pattern_id, entry in state["evicted"].items():
        if this_run.get(pattern_id):
            entry["recurrences"].append([today, str(this_run[pattern_id])])
    reinserted = [i for i in state["evicted"] if this_run.get(i, 0) >= DEFAULT_RECUR_SESSIONS]
    # 최소 구현: 누적 순위로만 고르므로, 가이드 덕에 줄어든 항목이 빠졌다가 재발하면 되돌아오는 순환이 생긴다
    ranked = sorted(state["counts"], key=lambda i: (-state["counts"][i], i))
    previous = state["guide"]
    state["guide"] = (reinserted + [i for i in ranked if i not in reinserted])[:DEFAULT_GUIDE_LIMIT]
    no_example = [i for i in state["guide"] if "example" not in state["items"][i]]
    if no_example:
        raise HumanizeError(f"예시가 없는 가이드 항목: {no_example}")
    newly_evicted = [i for i in previous if i not in state["guide"]]
    for pattern_id in newly_evicted:
        state["evicted"][pattern_id] = EvictedEntry(
            evicted_on=today, count_at_eviction=state["counts"][pattern_id], recurrences=[]
        )
    for pattern_id in state["guide"]:
        state["evicted"].pop(pattern_id, None)

    state["last_analyzed"] = today
    new_ids = [s["id"] for s in manifest["sessions"]] + ([manifest["current"]] if manifest["current"] else [])
    state["analyzed_ids"] = sorted(set(state["analyzed_ids"]) | set(new_ids))
    save_state(state)
    write_guide(state)
    EVICTED_PATH.write_text(render_evicted(state), encoding="utf-8")
    # Windows 는 다른 프로세스가 폴더를 잠깐 잡고 있으면 지우기를 거부한다. 남은 폴더는 다음 collect 가 지운다
    shutil.rmtree(WORK_DIR, ignore_errors=True)

    print(f"분석 세션 {len(manifest['sessions'])}개 반영, 이번 회차 패턴: {this_run}")
    print(f"가이드 {len(state['guide'])}개: {[(i, state['counts'][i]) for i in state['guide']]}")
    print(f"새로 뺀 항목: {newly_evicted or '-'}")
    print(f"되돌린 항목: {reinserted or '-'}")


def save_banned(banned: Dict[str, BannedWord]) -> None:
    """banned.json 에 쓰고 guide.md 를 다시 쓴다.

    Args:
        banned: 저장할 금지 낱말 목록.
    """
    BANNED_PATH.write_text(json.dumps(banned, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_guide(load_state())


def run_ban() -> None:
    """금지 낱말을 등록한다. 같은 낱말이면 덮어쓴다.

    Raises:
        HumanizeError: 낱말이나 대신 쓸 말이 없을 때.
    """
    if len(sys.argv) < 5:
        raise HumanizeError("낱말과 대신 쓸 말을 주세요. 사용법: ban <데이터 폴더> <낱말> <대신> [예외...]")
    word, instead, *excepted = sys.argv[3:]
    banned = load_banned()
    banned[word] = {"instead": instead, "except": excepted, "added_on": datetime.date.today().isoformat()}
    save_banned(banned)
    print(f"등록: {word} → {instead}, 예외: {'·'.join(excepted) or '-'}")


def run_ban_scan() -> None:
    """메모리 파일에서 낱말이 나온 줄을 '경로:줄번호:줄' 로 출력한다. 등록된 낱말이면 예외 낱말 자리는 뺀다.

    Raises:
        HumanizeError: 낱말이 없을 때.
    """
    if len(sys.argv) < 4:
        raise HumanizeError("찾을 낱말을 주세요. 사용법: ban-scan <데이터 폴더> <낱말>")
    word = sys.argv[3]
    banned = load_banned()
    excepted = banned[word]["except"] if word in banned else []
    for path in memory_files():
        for number, line in banned_lines(read_keep_newlines(path), word, excepted):
            print(f"{path}:{number}:{line}")


def run_unban() -> None:
    """금지 낱말을 지운다. 메모리는 건드리지 않는다.

    Raises:
        HumanizeError: 등록되지 않은 낱말일 때.
    """
    banned = load_banned()
    word = sys.argv[3] if len(sys.argv) > 3 else ""
    if word not in banned:
        raise HumanizeError(f"등록되지 않은 낱말: '{word}'. 등록된 낱말: {sorted(banned)}")
    del banned[word]
    save_banned(banned)
    print(f"삭제: {word}")


def backup_path(backup: Path, source: Path) -> Path:
    """메모리 파일의 백업 위치를 구한다. 드라이브·루트를 뺀 원래 경로를 백업 폴더 아래에 살린다.

    Args:
        backup: 이번 회차 백업 폴더.
        source: 메모리 원본 경로.

    Returns:
        백업 파일 경로.
    """
    return backup / source.relative_to(source.anchor)


def backup_order(backup: Path) -> Tuple[str, int]:
    """백업 폴더 이름('2026-12-08', '2026-12-08-2')을 날짜와 같은 날 순번으로 나눈다.

    Args:
        backup: 백업 폴더.

    Returns:
        (날짜, 순번). 순번 없는 이름은 1번이다.
    """
    return backup.name[:10], int(backup.name[11:] or 1)


def record_memory(state: State, source: str, before: str, after: str, patterns: List[str], words: List[str]) -> None:
    """메모리 파일에 적용한 패턴·낱말을 기록한다.

    기록이 고치기 전 내용의 것이면 이어 쌓고, 그 뒤 내용이 바뀌었으면 이번에 본 것만 남긴다.
    가이드에서 빠진 패턴도 지우지 않아서 되돌아오면 이미 본 것으로 친다.

    Args:
        state: 현재 상태.
        source: 메모리 원본 경로.
        before: 고치기 전 내용 해시.
        after: 고친 뒤 내용 해시.
        patterns: 이번에 본 패턴.
        words: 이번에 본 낱말.
    """
    record = state["memory"].get(source)
    keep = record if record and record["sha"] == before else MemoryRecord(sha="", patterns=[], words=[])
    state["memory"][source] = MemoryRecord(
        sha=after,
        patterns=sorted(set(keep["patterns"]) | set(patterns)),
        words=sorted(set(keep["words"]) | set(words)),
    )


def run_memory_collect() -> None:
    """메모리 파일마다 볼 패턴·낱말을 고르고, 고를 파일을 백업하고 결과 파일로 복사한 뒤 묶음 목록을 출력한다.

    처음 보거나 기록 뒤 내용이 바뀐 파일은 현재 가이드 패턴과 금지 낱말 전부를, 그대로인 파일은 기록에 없는 것만 본다.
    금지 낱말은 예외 낱말 밖에서 실제로 나온 파일에서만 볼 것으로 잡고, 나오지 않은 파일은 바로 본 것으로 기록한다.
    인자로 낱말을 주면 패턴은 보지 않고 그 낱말만 본다. 금지 낱말을 등록한 직후에 쓴다.

    Raises:
        HumanizeError: 인자로 준 낱말이 등록되지 않았을 때.
    """
    state = load_state()
    banned = load_banned()
    only = sys.argv[3] if len(sys.argv) > 3 else ""
    if only and only not in banned:
        raise HumanizeError(f"등록되지 않은 낱말: '{only}'. ban 으로 먼저 등록하세요.")
    shutil.rmtree(MEMORY_WORK_DIR, ignore_errors=True)
    MEMORY_WORK_DIR.mkdir(parents=True)
    today = datetime.date.today().isoformat()
    # 오래된 백업을 지워 빈 이름을 다시 쓰면 가장 오래된 것으로 정렬되므로, 같은 날 가장 큰 순번 다음을 쓴다
    n = max((backup_order(p)[1] for p in BACKUP_DIR.glob(f"{today}*")), default=0) + 1
    backup = BACKUP_DIR / (today if n == 1 else f"{today}-{n}")
    batches: List[List[MemoryTarget]] = []
    size = DEFAULT_BATCH_CHARS
    for path in memory_files():
        data = path.read_bytes()
        text = data.decode("utf-8")
        sha = hashlib.sha256(data).hexdigest()
        record = state["memory"].get(str(path))
        if only:
            patterns, seen = [], [only]
        elif record is None or record["sha"] != sha:
            patterns, seen = list(state["guide"]), list(banned)
        else:
            patterns = [p for p in state["guide"] if p not in record["patterns"]]
            seen = [w for w in banned if w not in record["words"]]
        words = [w for w in seen if banned_lines(text, w, banned[w]["except"])]
        if not patterns and not words:
            if seen:
                record_memory(state, str(path), sha, sha, [], seen)
            continue
        # 백업과 결과 파일은 해시를 구한 그 내용으로 쓴다. 그 사이 다른 세션이 원본을 고쳐도 어긋나지 않는다
        result = MEMORY_WORK_DIR / f"{sum(map(len, batches))}.md"
        result.write_bytes(data)
        saved = backup_path(backup, path)
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_bytes(data)
        if size + len(text) > DEFAULT_BATCH_CHARS:
            batches.append([])
            size = 0
        batches[-1].append(MemoryTarget(
            source=str(path), sha=sha, patterns=patterns, words=words, seen_words=seen, result=str(result)
        ))
        size += len(text)
    save_state(state)
    files = [t for batch in batches for t in batch]
    if files:
        # 날짜, 같은 날 순번 순으로 정렬해 오래된 백업부터 지운다
        for old in sorted(BACKUP_DIR.iterdir(), key=backup_order)[:-DEFAULT_BACKUP_KEEP]:
            shutil.rmtree(old)
    manifest = MemoryManifest(backup=str(backup), files=files)
    MEMORY_MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"볼 파일 {len(files)}개, 묶음 {len(batches)}개")
    if files:
        print(f"백업: {backup}")
    for i, batch in enumerate(batches, 1):
        print(f"\n[묶음 {i}]")
        for t in batch:
            print(f"{t['source']}\t결과: {t['result']}\t백업: {backup_path(backup, Path(t['source']))}"
                  f"\t패턴: {','.join(t['patterns']) or '-'}\t낱말: {','.join(t['words']) or '-'}")


def without_description(text: str) -> str:
    """frontmatter 의 description 줄만 뺀 글을 돌려준다. description 값은 고쳐도 되는 자리다.

    Args:
        text: 메모리 파일 내용.

    Returns:
        description 줄을 뺀 글. frontmatter 가 없으면 그대로.
    """
    front = FRONTMATTER.match(text)
    if not front:
        return text
    kept = [line for line in front.group().splitlines(True) if not line.startswith("description:")]
    return "".join(kept) + text[front.end():]


def protected_spans(text: str) -> Dict[str, List[str]]:
    """바뀌면 안 되는 자리를 종류별로 나온 순서대로 뽑는다.

    Args:
        text: 메모리 파일 내용.

    Returns:
        종류별 자리 목록. 모든 종류에서 frontmatter 의 description 줄은 뺀다. 줄바꿈은 CRLF·LF 중 하나다.
    """
    spans = {name: pattern.findall(without_description(text)) for name, pattern in PROTECTED.items()}
    front = FRONTMATTER.match(text)
    lines = front.group().splitlines(True) if front else []
    spans["frontmatter"] = [line for line in lines if not line.startswith("description:")]
    spans["줄바꿈"] = ["CRLF" if "\r\n" in text else "LF"]
    return spans


def check_target(target: MemoryTarget, backup: Path) -> List[str]:
    """결과 파일의 바뀌면 안 되는 자리를 백업한 원본과 비교한다.

    개념어 따옴표 패턴을 보는 파일은 따옴표 표시가 없어져도 되므로, 인용은 안의 글이 결과에 순서대로 남았는지만 본다.

    Args:
        target: memory-collect 가 고른 파일.
        backup: 이번 회차 백업 폴더.

    Returns:
        종류별로 처음 다른 자리. 문제가 없으면 빈 목록.
    """
    original = read_keep_newlines(backup_path(backup, Path(target["source"])))
    result = read_keep_newlines(Path(target["result"]))
    before, after = protected_spans(original), protected_spans(result)
    if DEFAULT_QUOTE_PATTERN in target["patterns"]:
        before["인용"] = after["인용"] = []
        position = 0
        kept = without_description(result)
        for quoted in PROTECTED["인용"].findall(without_description(original)):
            found = kept.find(quoted[1:-1], position)
            if found < 0:
                before["인용"] = [quoted]
                break
            position = found + len(quoted) - 2
    problems: List[str] = []
    for name in before:
        if before[name] != after[name]:
            # 앞부분이 같고 개수만 다르면 개수를 보여 준다
            counts = (f"{len(before[name])}개", f"{len(after[name])}개")
            old, new = next(((a, b) for a, b in zip(before[name], after[name]) if a != b), counts)
            problems.append(f"{name}: 원본 {old!r} / 결과 {new!r}")
    return problems


def run_memory_check() -> None:
    """결과 파일마다 바뀌면 안 되는 자리가 바뀌었는지 보고 걸린 자리를 출력한다."""
    manifest: MemoryManifest = json.loads(MEMORY_MANIFEST_PATH.read_text(encoding="utf-8"))
    failed = 0
    for target in manifest["files"]:
        problems = check_target(target, Path(manifest["backup"]))
        failed += bool(problems)
        for problem in problems:
            print(f"{target['source']}\t{target['result']}\t{problem}")
    print(f"검사한 파일 {len(manifest['files'])}개, 걸린 파일 {failed}개")


def run_memory_apply() -> None:
    """검사를 통과한 결과 파일을 원본 자리에 쓰고, 파일별로 적용한 패턴·낱말을 state.json 에 기록한다.

    고르기 뒤 원본이 바뀌었으면 다른 세션이 쓴 것이니 건너뛰고 다음 회차로 넘긴다.
    결과가 원본과 같아도(고칠 것이 없었음) 기록은 남긴다.
    """
    state = load_state()
    manifest: MemoryManifest = json.loads(MEMORY_MANIFEST_PATH.read_text(encoding="utf-8"))
    changed = 0
    skipped: List[str] = []
    for target in manifest["files"]:
        source = Path(target["source"])
        if not source.exists() or file_sha(source) != target["sha"]:
            skipped.append(f"{source}: 고른 뒤 원본이 바뀌거나 지워짐, 다음 회차로 넘김")
            continue
        if check_target(target, Path(manifest["backup"])):
            skipped.append(f"{source}: memory-check 를 통과하지 못함")
            continue
        result = Path(target["result"]).read_bytes()
        if result != source.read_bytes():
            source.write_bytes(result)
            changed += 1
        after = hashlib.sha256(result).hexdigest()
        record_memory(state, target["source"], target["sha"], after, target["patterns"], target["seen_words"])
    save_state(state)
    shutil.rmtree(MEMORY_WORK_DIR, ignore_errors=True)
    print(f"고친 파일 {changed}개, 고칠 것이 없던 파일 {len(manifest['files']) - changed - len(skipped)}개")
    print(f"백업: {manifest['backup'] if manifest['files'] else '-'}")
    print("건너뛴 파일:" if skipped else "건너뛴 파일: -")
    for line in skipped:
        print(line)


if __name__ == "__main__":
    # Windows 는 파이프 입출력에 시스템 인코딩(cp949 등)을 써서, 훅 입력의 한글 경로와 모델이 읽는 출력·에러 메시지가 깨진다
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    # hook 은 세션 시작을 막으면 안 되므로 확인하지 않는다
    if sys.argv[1] != "hook" and not DATA_DIR.is_dir():
        raise HumanizeError(
            f"데이터 폴더가 없습니다: '{DATA_DIR}'. 사용법: humanize.py <서브커맨드> <데이터 폴더> [인자...]"
        )
    {
        "hook": run_hook,
        "refs": run_refs,
        "collect": run_collect,
        "commit": run_commit,
        "ban": run_ban,
        "unban": run_unban,
        "ban-scan": run_ban_scan,
        "memory-collect": run_memory_collect,
        "memory-check": run_memory_check,
        "memory-apply": run_memory_apply,
    }[sys.argv[1]]()
