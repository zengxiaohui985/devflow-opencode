"""DevFlow 确定性状态机：单入口原子维护 task.json 与 logs/flow-log.md。"""
from contextlib import ExitStack, contextmanager
from datetime import datetime
from hashlib import sha256
from html.parser import HTMLParser
import json
import os
from pathlib import Path, PureWindowsPath, PurePosixPath
import re
import secrets
import subprocess
import sys
import tempfile
import time

SCHEMA_VERSION = 2
STATE_FILE = "task.json"
LEGACY_STATE_FILE = "task.yaml"
LOG_REL = Path("logs") / "flow-log.md"
COMMON_STATUSES = {"completed", "blocked", "failed", "stopped"}
ROLE_STATUSES = {
    "devflow-requirement": COMMON_STATUSES,
    "devflow-design": COMMON_STATUSES | {"waiting_user"},
    "devflow-development": COMMON_STATUSES | {"waiting_user", "design_revision_required", "skipped"},
    "devflow-code-review": COMMON_STATUSES | {"waiting_user", "changes_requested", "design_revision_required"},
    "devflow-delivery": COMMON_STATUSES | {"waiting_user", "partial"},
}
STAGE_FOR_AGENT = {
    "devflow-requirement": "REQUIREMENT_RUNNING",
    "devflow-design": "DESIGN_RUNNING",
    "devflow-development": "DEVELOPMENT_RUNNING",
    "devflow-code-review": "REVIEW_RUNNING",
    "devflow-delivery": "DELIVERY_RUNNING",
}
SENSITIVE_RE = re.compile(
    r"(?i)(?:(token|password|passwd|secret|authorization|bearer|cookie|api[_-]?key)\s*[:=]\s*(?:(?:bearer|basic|token)\s+)?\S+|\b(bearer)\s+\S+)"
)
REV_RE = re.compile(r"\[rev=(\d+)\]")


class StateError(Exception):
    def __init__(self, message, *, code=2, error_code="VALIDATION_ERROR", details=None):
        super().__init__(message)
        self.code = code
        self.error_code = error_code
        self.details = details or {}


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _redact(text):
    return SENSITIVE_RE.sub(lambda m: f"{m.group(1) or m.group(2)}=[REDACTED]", text)


def sanitize_text(value, limit=240):
    if value is None:
        return ""
    text = _redact(" ".join(str(value).split()))
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def validate_text(value, limit, label, *, allow_empty=False):
    if value is None:
        ensure(allow_empty, f"{label}不能为空")
        return ""
    ensure(isinstance(value, str), f"{label}必须为字符串")
    text = _redact(" ".join(value.split()))
    if not text:
        ensure(allow_empty, f"{label}不能为空")
        return ""
    ensure(len(text) <= limit, f"{label}超过 {limit} 字符限制，请精简或拆分，禁止静默截断")
    return text


def default_design_scope(*, legacy_exempt=False):
    scope = {
        "aligned": False,
        "scope_type": None,
        "included_features": [],
        "excluded_features": [],
        "change_repos": [],
        "reference_repos": [],
        "excluded_notes": [],
    }
    if legacy_exempt:
        scope["legacy_exempt"] = True
    return scope


def _norm_repo_path(path):
    return os.path.normcase(os.path.normpath(str(path).strip()))


def _normalize_repo_entries(items, label):
    ensure(isinstance(items, list), f"{label}必须为数组")
    out, names, paths = [], set(), set()
    for item in items:
        ensure(isinstance(item, dict), f"{label}元素必须为对象")
        name = validate_text(item.get("name"), 120, f"{label}仓库名")
        path = validate_text(item.get("path"), 500, f"{label}仓库路径")
        norm = _norm_repo_path(path)
        ensure(name not in names and norm not in paths, f"{label}存在重复仓库名称或路径：{name}")
        names.add(name)
        paths.add(norm)
        out.append({"name": name, "path": path})
    return out, names, paths


def _normalize_feature_entries(items, label, *, candidates=None):
    ensure(isinstance(items, list), f"{label}必须为数组")
    cand_map = {c["feature_id"]: c for c in (candidates or []) if isinstance(c, dict) and c.get("feature_id")}
    out, seen = [], set()
    for idx, item in enumerate(items, 1):
        if isinstance(item, str):
            text = validate_text(item, 300, f"{label}[{idx}]")
            if text in cand_map:
                entry = dict(cand_map[text])
            else:
                fid = text if re.fullmatch(r"F-\d+", text) else f"F-{idx:02d}"
                entry = {"feature_id": fid, "title": text, "summary": text}
        elif isinstance(item, dict):
            raw_id = item.get("feature_id") or item.get("id")
            if isinstance(raw_id, str) and raw_id.strip() in cand_map and not (item.get("title") or item.get("summary")):
                entry = dict(cand_map[raw_id.strip()])
            else:
                fid = validate_text(raw_id or f"F-{idx:02d}", 40, f"{label}编号")
                title = validate_text(item.get("title") or item.get("summary"), 300, f"{label}标题")
                summary = validate_text(item.get("summary") or title, 500, f"{label}说明", allow_empty=True) or title
                entry = {"feature_id": fid, "title": title, "summary": summary}
        else:
            raise StateError(f"{label}元素必须为对象或字符串")
        ensure(entry["feature_id"] not in seen, f"{label}存在重复功能点编号：{entry['feature_id']}")
        seen.add(entry["feature_id"])
        out.append(entry)
    return out


def build_pending_questions(result, next_rev, agent, action):
    raw_list = result.get("questions")
    if isinstance(raw_list, list) and len(raw_list) > 0:
        ensure(len(raw_list) <= 4, "批量提问 questions 最多包含 4 个独立问题")
        items = raw_list
    elif raw_list is not None and not isinstance(raw_list, list):
        raise StateError("批量提问 questions 必须为数组")
    else:
        q = result.get("question")
        ensure(isinstance(q, str) and q.strip(), f"{agent} waiting_user 必须提供 question 或非空 questions")
        items = [{"question": q}]
    built, seen_ids = [], set()
    for idx, item in enumerate(items, 1):
        if isinstance(item, str):
            qtext = validate_text(item, 800, f"问题 {idx}")
            qid = f"rev{next_rev:02d}-Q{idx}"
            impact = ""
        elif isinstance(item, dict):
            qtext = validate_text(item.get("question"), 800, f"问题 {idx}")
            raw_id = item.get("id")
            if raw_id is not None:
                raw_id = validate_text(raw_id, 40, "问题 ID")
                qid = raw_id if raw_id.startswith(f"rev{next_rev:02d}-") else f"rev{next_rev:02d}-{raw_id}"
            else:
                qid = f"rev{next_rev:02d}-Q{idx}"
            impact = validate_text(item.get("impact"), 300, "问题影响", allow_empty=True)
        else:
            raise StateError("问题项必须为字符串或对象")
        ensure(qid not in seen_ids, f"同批次存在重复问题 ID：{qid}")
        seen_ids.add(qid)
        built.append({"id": qid, "question": qtext, "impact": impact, "agent": agent, "action": action})
    return built


def payload_digest(data):
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def ensure(condition, message, *, code=2, error_code="VALIDATION_ERROR", details=None):
    if not condition:
        raise StateError(message, code=code, error_code=error_code, details=details)


def read_stdin_json():
    raw = sys.stdin.read()
    ensure(raw and raw.strip(), "标准输入为空，需要 UTF-8 JSON 负载")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StateError(f"JSON 解析失败：{exc}", code=2, error_code="VALIDATION_ERROR") from exc
    ensure(isinstance(data, dict), "JSON 根节点必须是对象")
    return data


def _lock_fd(fd):
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd):
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def acquire_lock(ws_root, task_id, plain_fn):
    """在任务目录之外加进程互斥锁，避免 Windows 重命名 .pending 目录时句柄冲突。"""
    ensure(task_id == "_dispatch" or re.fullmatch(r"[0-9]+|local-[0-9]{8}-[0-9]{6}", str(task_id or "")),
           f"任务标识无效：{task_id}")
    locks_dir = plain_fn(ws_root / ".locks")
    locks_dir.mkdir(parents=True, exist_ok=True)
    plain_fn(locks_dir)
    lock_file = plain_fn(locks_dir / f"{task_id}.lock")
    fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"0")
        locked = False
        for attempt in range(4):
            try:
                _lock_fd(fd)
                locked = True
                break
            except OSError:
                if attempt < 3:
                    time.sleep(0.05)
        if not locked:
            raise StateError(
                f"任务 {task_id} 正被另一会话写入，请关闭重复会话后再操作",
                code=4,
                error_code="LOCK_CONFLICT",
            )
        try:
            yield lock_file
        finally:
            try:
                _unlock_fd(fd)
            except OSError:
                pass
    finally:
        os.close(fd)


def resolve_task_dir(path, configured_root_fn, plain_fn):
    root = plain_fn(Path(path))
    ws_root = configured_root_fn()
    ensure(root.is_absolute() and root.parent == ws_root, "必须指定工作区直接子目录绝对路径")
    # 只在临时路径已经消失时定位正式目录，不跨任务搜索或猜测。
    if not root.exists() and root.name.startswith(".pending-"):
        rid = root.name[len(".pending-"):]
        candidates = []
        for p in ws_root.iterdir():
            if not p.name.startswith(rid + "-") or not plain_fn(p).is_dir():
                continue
            f = plain_fn(p / STATE_FILE)
            if not f.is_file():
                continue
            saved = load_state(f)
            if saved.get("requirement_id") == rid and saved.get("workspace") in (str(root), str(p)):
                candidates.append(p)
        ensure(len(candidates) == 1, "无法唯一定位已定名任务", code=5, error_code="STATE_LOG_CONFLICT")
        root = candidates[0]
    ensure(root.is_dir(), "必须指定已有任务目录绝对路径")
    root = root.resolve(strict=True)
    ensure(root.parent == ws_root, "任务不在当前 DEVFLOW_WORKSPACE 的直接子目录中")
    state_path = plain_fn(root / STATE_FILE)
    legacy_path = plain_fn(root / LEGACY_STATE_FILE)
    if not state_path.is_file():
        if legacy_path.is_file():
            raise StateError(
                "检测到旧版 task.yaml 任务目录，本版本仅维护 task.json，不自动迁移旧任务",
                code=6,
                error_code="LEGACY_TASK_FORMAT",
            )
        raise StateError("缺少任务状态文件 task.json", code=2, error_code="VALIDATION_ERROR")
    return ws_root, root, state_path


def load_state(state_path):
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError(f"task.json 读取或解析失败：{exc}", code=5, error_code="STATE_LOG_CONFLICT") from exc
    ensure(isinstance(data, dict) and data.get("schema_version") == SCHEMA_VERSION,
           "task.json 结构或 schema_version 异常", code=5, error_code="STATE_LOG_CONFLICT")
    ensure(type(data.get("revision")) is int and data["revision"] >= 1,
           "task.json 缺少合法 revision", code=5, error_code="STATE_LOG_CONFLICT")
    ensure(isinstance(data.get("workspace"), str) and isinstance(data.get("requirement_id"), str),
           "任务标识或目录无效", code=5, error_code="STATE_LOG_CONFLICT")
    # 兼容既有 v2；读取不迁移文件，缺失的证据不视为成功。
    data.setdefault("last_idempotency", None)
    data.setdefault("pending_rename", None)
    data.setdefault("aborted_executions", [])
    data.setdefault("pending_verification", None)
    data.setdefault("open_findings", {})
    data.setdefault("delivery_epoch", 0)
    if "design_scope" not in data:
        data["design_scope"] = default_design_scope(legacy_exempt=bool(data.get("design_version", 0) > 0))
    delivery = data.setdefault("delivery_state", {})
    delivery.setdefault("last_api_output_sha256", (delivery.get("api_merge") or {}).get("output_sha256"))
    delivery.setdefault("open_blockers", {})
    # 旧 v2 可能已移动目录却仍保存临时路径；只在唯一同编号且有已登记文档时补内存意图。
    actual = state_path.parent
    if Path(data.get("workspace") or "") != actual and not data["pending_rename"]:
        rid = data["requirement_id"]
        source = actual.parent / f".pending-{rid}"
        title = actual.name.removeprefix(rid + "-")
        matches = [p for p in actual.parent.iterdir()
                   if p.name.startswith(rid + "-") and (p / STATE_FILE).is_file()]
        ensure(matches == [actual] and not source.exists() and Path(data["workspace"]) == source
               and data["artifacts"].get("requirement_document") and not data.get("in_flight"),
               "任务目录与状态路径不一致，缺少唯一归属或提取证据", code=5, error_code="STATE_LOG_CONFLICT")
        data["pending_rename"] = dict(requirement_id=rid, source=str(source), target=str(actual),
                                     title=title, prepared_revision=data["revision"])
    return data


def cleanup_stale_temps(task_dir):
    for tmp in task_dir.glob(".task.json.*.tmp"):
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def atomic_write_json(state_path, data):
    cleanup_stale_temps(state_path.parent)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=state_path.parent,
        prefix=".task.json.",
        suffix=".tmp",
        delete=False,
    ) as f:
        tmp = Path(f.name)
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(tmp, state_path)
    finally:
        tmp.unlink(missing_ok=True)
    # 回读核验字节与 JSON 完整性
    reloaded = json.loads(state_path.read_text(encoding="utf-8"))
    ensure(reloaded.get("revision") == data["revision"], "task.json 写后回读版本不匹配",
           code=1, error_code="INTERNAL_ERROR")


def format_log_line(ts, rev, stage_from, stage_to, event, reason, scope, next_action):
    scope_text = ",".join(scope) if isinstance(scope, list) else str(scope or "-")
    parts = [
        f"- {ts}",
        f"[rev={rev}]",
        f"{stage_from} -> {stage_to}",
        sanitize_text(event, 60),
        sanitize_text(reason or "-", 160),
        f"scope={sanitize_text(scope_text, 120)}",
        f"next={sanitize_text(next_action or '-', 160)}",
    ]
    return " | ".join(parts)


def append_log_line(task_dir, line, plain_fn):
    log_path = plain_fn(task_dir / LOG_REL)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    plain_fn(log_path.parent)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
        f.flush()
        os.fsync(f.fileno())


def last_log_revision(task_dir, plain_fn):
    log_path = plain_fn(task_dir / LOG_REL)
    if not log_path.is_file():
        return None
    lines = [ln.strip() for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return None
    for ln in reversed(lines):
        m = REV_RE.search(ln)
        if m:
            return int(m.group(1))
    return -1


def verify_log_sync(task_dir, state, plain_fn):
    n = state["revision"]
    m = last_log_revision(task_dir, plain_fn)
    if m == n:
        return "ok"
    last_entry = state.get("last_log_entry") or {}
    if ((m == n - 1) or (m is None and n == 1)) and last_entry.get("revision") == n and last_entry.get("line"):
        return "lagging_by_1"
    raise StateError(
        f"状态与日志不一致：task.json revision={n}，logs/flow-log.md 尾部 revision={m}",
        code=5,
        error_code="STATE_LOG_CONFLICT",
        details={"state_revision": n, "log_revision": m},
    )


def maybe_auto_repair_log(task_dir, state, plain_fn):
    sync = verify_log_sync(task_dir, state, plain_fn)
    if sync == "lagging_by_1":
        line = state["last_log_entry"]["line"] + " [recovered]"
        append_log_line(task_dir, line, plain_fn)
        return True
    return False


def compute_design_snapshot(task_dir, sql_files, plain_fn):
    design_dir = plain_fn(task_dir / "02-design")
    doc = plain_fn(design_dir / "设计文档.md")
    ensure(doc.is_file() and doc.stat().st_size > 0, "缺少有效的 02-design/设计文档.md")
    files = {"设计文档.md": sha256(doc.read_bytes()).hexdigest()}
    seen = set()
    for raw in sorted(sql_files or []):
        p = plain_fn(Path(raw))
        if not p.is_absolute():
            p = plain_fn(design_dir / p.name)
        p_res = p.resolve(strict=True)
        ensure(p_res.parent == design_dir.resolve(strict=True) and p_res.suffix == ".sql",
               f"SQL 文件必须位于当前任务 02-design/ 目录：{raw}")
        ensure(p_res.is_file() and p_res.stat().st_size > 0, f"SQL 文件不存在或为空：{raw}")
        ensure(p_res.name not in seen, f"SQL 文件名重复：{p_res.name}")
        seen.add(p_res.name)
        files[p_res.name] = sha256(p_res.read_bytes()).hexdigest()
    return files


def check_file_in_subdir(task_dir, raw_path, subdir, plain_fn, label):
    ensure(isinstance(raw_path, str) and raw_path.strip(), f"缺少 {label} 路径")
    p = plain_fn(Path(raw_path))
    ensure(p.is_absolute(), f"{label} 必须是绝对路径：{raw_path}")
    p = p.resolve(strict=True)
    target_dir = plain_fn(task_dir / subdir).resolve(strict=True)
    ensure(p.is_relative_to(target_dir), f"{label} 必须位于当前任务 {subdir}/ 目录内：{raw_path}")
    ensure(p.is_file() and p.stat().st_size > 0, f"{label} 不存在或为空：{raw_path}")
    return str(p)


def rewrite_paths(obj, old_prefix, new_prefix):
    if isinstance(obj, str):
        cls = PureWindowsPath if PureWindowsPath(old_prefix).drive else PurePosixPath
        path = cls(obj)
        if ".." not in path.parts and path.is_relative_to(old_prefix):
            return str(cls(new_prefix) / path.relative_to(old_prefix))
        return obj
    if isinstance(obj, list):
        return [rewrite_paths(x, old_prefix, new_prefix) for x in obj]
    if isinstance(obj, dict):
        return {k: rewrite_paths(v, old_prefix, new_prefix) for k, v in obj.items()}
    return obj


def sanitize_title(title, *, required=True):
    label = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", str(title or "")).strip().rstrip(" .")
    if not label.strip("- ."):
        ensure(not required, "标题清理后为空，无法作为目录名")
        return ""
    return label


def check_idempotency(state, operation, key, payload):
    if not key:
        return None
    last = state.get("last_idempotency")
    if (not isinstance(last, dict) or last.get("key") != key
            or last.get("operation") != operation
            or last.get("committed_revision") != state["revision"]):
        return None
    digest = payload_digest(payload)
    if last.get("payload_hash") != digest:
        raise StateError(f"幂等键 {key} 重复但请求内容不一致", code=2, error_code="VALIDATION_ERROR")
    resp = dict(last.get("response") or {})
    resp["changed"] = False
    resp["replayed"] = True
    return resp


def check_transition(state, operation, key, payload):
    # 允许最后一次成功写入的原样回放（包括完结回执），不再执行任何动作。
    replay = check_idempotency(state, operation, key, payload)
    if replay is not None:
        return replay
    if operation == "record":
        ensure(key not in state["aborted_executions"], "执行已撤销，拒绝迟到回执")
    expected = payload.get("expected_revision")
    ensure(type(expected) is int and expected == state["revision"],
           f"版本冲突：预期 {expected}，实际 {state['revision']}",
           code=3, error_code="REVISION_CONFLICT")
    if state.get("pending_rename"):
        ensure(operation == "user" and payload.get("type") in ("resume_rename", "set_requirement_title"),
               "定名未完成，请先恢复定名", code=5, error_code="STATE_LOG_CONFLICT")
    if state.get("pending_verification"):
        ensure(operation == "user" and payload.get("type") in ("verify_pending", "stop"),
               "存在未核实的中断执行，仅允许独立 verify_pending 或 stop")
    ensure(state["current_stage"] != "COMPLETED", "任务已完结，禁止继续写入",
           error_code="PRECONDITION_FAILED")
    return None


def commit_state(task_dir, state_path, state, *, stage_from, event, reason, scope, next_action,
                 idem_key=None, idem_payload=None, response=None, plain_fn=None):
    ts = now_iso()
    state["revision"] += 1
    state["updated_at"] = ts
    state["next_action"] = next_action
    line = format_log_line(ts, state["revision"], stage_from, state["current_stage"],
                           event, reason, scope, next_action)
    state["last_log_entry"] = {"revision": state["revision"], "line": line}
    if response is not None:
        response["revision"] = state["revision"]
        response["time"] = ts
    state["last_idempotency"] = None
    if idem_key and response is not None:
        state["last_idempotency"] = {
            "operation": event.partition(":")[0],
            "committed_revision": state["revision"],
            "key": idem_key,
            "payload_hash": payload_digest(idem_payload),
            "response": dict(response),
        }
    atomic_write_json(state_path, state)
    append_log_line(task_dir, line, plain_fn)
    return ts


def compute_repo_manifest_digest(repositories):
    rows = []
    for r in sorted((repositories or []), key=lambda item: str(item.get("name") or "")):
        rows.append({
            "name": str(r.get("name") or ""),
            "path": _norm_repo_path(r.get("path") or ""),
            "base_branch": str(r.get("base_branch") or "origin/master"),
            "development_branch": str(r.get("development_branch") or ""),
        })
    return payload_digest(rows)


def check_cross_task_repo_conflict(ws_root, current_req_id, repo_paths):
    """在调用方已持有 .locks/_dispatch.lock 的前提下，扫描同工作区在途/待核实任务实现同仓互斥。"""
    if not repo_paths:
        return
    targets = {_norm_repo_path(p) for p in repo_paths if p}
    for entry in ws_root.iterdir():
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        sp = entry / STATE_FILE
        if not sp.is_file():
            continue
        try:
            other = json.loads(sp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(other, dict) or other.get("requirement_id") == current_req_id:
            continue
        flight = other.get("in_flight") or {}
        pending = other.get("pending_verification")
        if other.get("current_stage") == "COMPLETED" and not flight and not pending:
            continue
        active_write = (
            flight.get("agent") == "devflow-development"
            or (flight.get("agent") == "devflow-delivery" and bool(set(flight.get("actions") or []) & {"commit", "push"}))
        )
        if not active_write and not pending:
            continue
        other_repos = other.get("repo_state") or {}
        scope_names = set(flight.get("scope") or (pending.get("scope") if isinstance(pending, dict) else []) or other_repos.keys())
        for rname in scope_names:
            rinfo = other_repos.get(rname) or {}
            rpath = rinfo.get("path")
            if rpath and _norm_repo_path(rpath) in targets:
                raise StateError(
                    f"仓库 {rname} 正被另一在途/待核实任务 {other.get('requirement_id')} 占用，请等待其完成或核实后再操作",
                    code=4,
                    error_code="LOCK_CONFLICT",
                )


def apply_user_event(task_dir, state, uev, plain_fn):
    etype = uev.get("type")
    ts = now_iso()
    if etype == "confirm_design":
        ensure(state["current_stage"] == "DESIGN_CONFIRMING",
               f"当前阶段 {state['current_stage']} 不处于 DESIGN_CONFIRMING，不能确认设计")
        des_res = state["results"].get("design") or {}
        ensure(des_res.get("status") == "completed" and not des_res.get("invalidated"),
               "当前设计结果已失效，禁止重新确认旧设计", code=2, error_code="PRECONDITION_FAILED")
        dscope = state.get("design_scope") or {}
        if not dscope.get("legacy_exempt"):
            ensure(dscope.get("aligned") is True and len(dscope.get("included_features") or []) > 0,
                   "当前设计范围未对齐或已失效，禁止确认旧设计", code=2, error_code="PRECONDITION_FAILED")
        instruction = sanitize_text(uev.get("instruction"), 500)
        ensure(bool(instruction), "确认设计必须提供非空的用户原始确认指令")
        snap = state.get("design_snapshot")
        ensure(isinstance(snap, dict) and snap.get("files"), "缺少设计快照，不能确认设计")
        live = compute_design_snapshot(task_dir, snap.get("sql_files") or [], plain_fn)
        ensure(live == snap["files"],
               "设计文档或 SQL 内容已发生变化，旧快照失效，请重新核查设计",
               code=2, error_code="SNAPSHOT_MISMATCH")
        state["confirmations"]["design"] = {
            "confirmed": True,
            "valid": True,
            "design_version": state["design_version"],
            "snapshot_files": live,
            "repo_manifest_sha256": compute_repo_manifest_digest(snap.get("repositories") or []),
            "instruction": instruction,
            "confirmed_at": ts,
        }
        return "设计核查确认通过"
    if etype == "answer":
        ensure("answered_ids" not in uev, "禁止仅传 answered_ids，请使用 answers 对象数组提供具体答复正文")
        pending = state.get("pending_questions") or []
        if "answers" in uev:
            items = uev.get("answers")
            ensure(isinstance(items, list) and len(items) > 0, "answers 必须为非空数组")
            structured = {p["id"]: p for p in pending if isinstance(p, dict) and p.get("id")}
            seen = set()
            summaries = []
            for item in items:
                ensure(isinstance(item, dict), "answers 元素必须为对象")
                qid = validate_text(item.get("id"), 60, "问题 ID")
                ensure(qid not in seen, f"答复中存在重复问题 ID：{qid}")
                ensure(qid in structured, f"未知或已关闭的问题 ID：{qid}")
                ans = validate_text(item.get("answer"), 2000, f"问题 {qid} 答复")
                seen.add(qid)
                qobj = structured[qid]
                state["answers"].append({
                    "question_id": qid,
                    "question": qobj["question"],
                    "answer": ans,
                    "answered_at": ts,
                    "invalidated": False,
                })
                summaries.append(qid)
            state["pending_questions"] = [
                p for p in pending if not (isinstance(p, dict) and p.get("id") in seen)
            ]
            return f"记录批量答复（{len(summaries)} 项）：{', '.join(summaries)}"
        ans = validate_text(uev.get("answer"), 2000, "答复内容")
        structured_pending = [p for p in pending if isinstance(p, dict) and p.get("id")]
        if len(structured_pending) > 1:
            qid = uev.get("question_id") or uev.get("id")
            ensure(isinstance(qid, str) and qid.strip(),
                   "当前存在多个待答问题，必须使用 answers 数组或指定 question_id 精确答复")
            qid = validate_text(qid, 60, "问题 ID")
            match = next((p for p in structured_pending if p["id"] == qid), None)
            ensure(match is not None, f"未知或已关闭的问题 ID：{qid}")
            state["answers"].append({
                "question_id": qid,
                "question": match["question"],
                "answer": ans,
                "answered_at": ts,
                "invalidated": False,
            })
            state["pending_questions"] = [p for p in pending if not (isinstance(p, dict) and p.get("id") == qid)]
            return f"记录用户答复（{qid}）"
        if len(structured_pending) == 1:
            only = structured_pending[0]
            qid = uev.get("question_id") or uev.get("id")
            if qid is not None:
                ensure(validate_text(qid, 60, "问题 ID") == only["id"], f"未知或已关闭的问题 ID：{qid}")
            state["answers"].append({
                "question_id": only["id"],
                "question": only["question"],
                "answer": ans,
                "answered_at": ts,
                "invalidated": False,
            })
            state["pending_questions"] = [p for p in pending if p is not only]
            return f"记录用户答复（{only['id']}）"
        q = validate_text(uev.get("question"), 800, "问题内容", allow_empty=True)
        state["answers"].append({"question": q, "answer": ans, "answered_at": ts, "invalidated": False})
        if state["pending_questions"]:
            state["pending_questions"] = state["pending_questions"][1:]
        return "记录用户答复（1 项）"
    if etype == "confirm_design_scope":
        ensure("clear_requirement_questions" not in uev, "禁止跳过需求待确认问题，请通过 answers 提供具体答复")
        scope_type = uev.get("scope_type") or "code"
        ensure(scope_type in ("code", "mixed", "sql_only", "excluded_all"), f"无效 scope_type：{scope_type}")
        req_res = state["results"].get("requirement") or {}
        cands = req_res.get("candidate_features", []) if not req_res.get("invalidated") else []
        included = _normalize_feature_entries(uev.get("included_features") or [], "included_features", candidates=cands)
        excluded = _normalize_feature_entries(uev.get("excluded_features") or [], "excluded_features", candidates=cands)
        inc_ids = {f["feature_id"] for f in included}
        exc_ids = {f["feature_id"] for f in excluded}
        ensure(not (inc_ids & exc_ids), f"included_features 与 excluded_features 存在重叠功能点：{sorted(inc_ids & exc_ids)}")
        change_repos, ch_names, ch_paths = _normalize_repo_entries(uev.get("change_repos") or [], "change_repos")
        ref_repos, ref_names, ref_paths = _normalize_repo_entries(uev.get("reference_repos") or [], "reference_repos")
        ensure(not (ch_names & ref_names) and not (ch_paths & ref_paths),
               "change_repos 与 reference_repos 不得重叠")
        if scope_type == "sql_only":
            ensure(not change_repos, "纯 SQL 范围确认不应包含 change_repos")
            ensure(len(included) > 0, "纯 SQL 范围确认必须至少包含 1 个功能点")
        elif scope_type == "excluded_all":
            ensure(not included and not change_repos, "excluded_all 不应包含纳入功能点或改动仓库")
        else:
            ensure(len(included) > 0 and len(change_repos) > 0,
                   f"scope_type={scope_type} 必须提供非空 included_features 与 change_repos")
        notes = uev.get("excluded_notes") or []
        ensure(isinstance(notes, list), "excluded_notes 必须为数组")
        norm_notes = [validate_text(n, 300, "excluded_notes") for n in notes]
        if uev.get("answers"):
            apply_user_event(task_dir, state, {"type": "answer", "answers": uev["answers"]}, plain_fn)
        new_scope = {
            "aligned": True,
            "scope_type": scope_type,
            "included_features": included,
            "excluded_features": excluded,
            "change_repos": change_repos,
            "reference_repos": ref_repos,
            "excluded_notes": norm_notes,
            "confirmed_at": ts,
        }
        old_scope = state.get("design_scope") or {}
        if (state["confirmations"].get("design") or {}).get("valid") and (
            old_scope.get("change_repos") != change_repos or old_scope.get("included_features") != included
        ):
            state["confirmations"]["design"]["valid"] = False
            reset_delivery(state, set(state["repo_state"]))
            for key in ("design", "development", "review", "delivery"):
                if key in state["results"] and isinstance(state["results"][key], dict):
                    state["results"][key]["invalidated"] = True
        state["design_scope"] = new_scope
        if scope_type == "excluded_all":
            state["status"] = "stopped"
            return "全部候选功能点均已排除，终止流程，不派发设计"
        return f"确认设计范围：{len(included)} 项功能，{len(change_repos)} 个改动仓"
    if etype in ("invalidate_design", "invalidate_requirement"):
        reason = sanitize_text(uev.get("reason") or uev.get("instruction"), 300)
        ensure(bool(reason), "失效操作必须说明原因")
        reset_delivery(state, set(state["repo_state"]))
        if state["confirmations"].get("design"):
            state["confirmations"]["design"]["valid"] = False
        for key in ("development", "review", "delivery"):
            if key in state["results"] and isinstance(state["results"][key], dict):
                state["results"][key]["invalidated"] = True
        if etype == "invalidate_requirement":
            if "design" in state["results"]:
                state["results"]["design"]["invalidated"] = True
            if "requirement" in state["results"]:
                state["results"]["requirement"]["invalidated"] = True
            state["design_scope"] = default_design_scope()
            state["pending_questions"] = []
            state["current_stage"] = "REQUIREMENT_RUNNING"
            state["status"] = "waiting_user"
            for ans in state.get("answers", []):
                if isinstance(ans, dict):
                    ans["invalidated"] = True
        return f"标记下游失效：{reason}"
    if etype == "pause":
        state["status"] = "waiting_user"
        return sanitize_text(uev.get("reason") or "暂停等待开发者指示", 200)
    if etype == "stop":
        state["status"] = "stopped"
        return sanitize_text(uev.get("reason") or "开发者要求停止当前流程", 200)
    raise StateError(f"不支持的 user_event 类型：{etype}")


def verify_design_confirmed_live(task_dir, state, plain_fn, *, require_repo_manifest=False):
    conf = state.get("confirmations", {}).get("design")
    ensure(isinstance(conf, dict) and conf.get("confirmed") is True and conf.get("valid") is True,
           "当前设计尚未获得有效人工确认，禁止进入开发或评审", code=2, error_code="PRECONDITION_FAILED")
    des_res = state.get("results", {}).get("design")
    if isinstance(des_res, dict):
        ensure(not des_res.get("invalidated"), "当前设计结果已失效，禁止继续开发或评审",
               code=2, error_code="PRECONDITION_FAILED")
    dscope = state.get("design_scope") or {}
    if not dscope.get("legacy_exempt") and state.get("design_version", 0) > 0 and "aligned" in dscope:
        if state.get("results", {}).get("design"):
            ensure(dscope.get("aligned") is True, "当前设计范围已失效，禁止沿用旧设计确认",
                   code=2, error_code="PRECONDITION_FAILED")
    snap = state.get("design_snapshot") or {}
    live = compute_design_snapshot(task_dir, snap.get("sql_files") or [], plain_fn)
    ensure(live == conf.get("snapshot_files"),
           "设计文档或 SQL 在确认后发生变化，原确认已失效，需重新核查",
           code=2, error_code="SNAPSHOT_MISMATCH")
    bound_manifest = conf.get("repo_manifest_sha256")
    if bound_manifest is not None:
        ensure(bound_manifest == compute_repo_manifest_digest(snap.get("repositories") or []),
               "设计仓库结构化清单在确认后发生变化，原确认已失效，需重新核查",
               code=2, error_code="SNAPSHOT_MISMATCH")
    elif require_repo_manifest:
        raise StateError("旧版设计确认未绑定结构化仓库摘要，禁止启用自动建分支工具",
                         code=2, error_code="PRECONDITION_FAILED")


def cmd_init(configured_root_fn, plain_fn):
    payload = read_stdin_json()
    ws_root = configured_root_fn()
    source_type = payload.get("source_type")
    ensure(source_type in ("zentao", "markdown", "natural_language"),
           "source_type 必须是 zentao / markdown / natural_language")
    source_ref = sanitize_text(payload.get("source_reference") or "", 300)
    ts = now_iso()
    req_id = payload.get("requirement_id")
    if source_type == "zentao":
        ensure(isinstance(req_id, str) and re.fullmatch(r"[1-9][0-9]*", req_id),
               "禅道入口必须提供纯数字 requirement_id")
        zentao_id = req_id
    else:
        if req_id:
            ensure(isinstance(req_id, str) and re.fullmatch(r"[1-9][0-9]*|local-[0-9]{8}-[0-9]{6}", req_id),
                   f"requirement_id 格式无效：{req_id}")
            zentao_id = payload.get("zentao_id")
            if zentao_id is not None:
                ensure(isinstance(zentao_id, str) and re.fullmatch(r"[1-9][0-9]*", zentao_id),
                       "zentao_id 必须为数字或 null")
        else:
            req_id = "local-" + datetime.now().strftime("%Y%m%d-%H%M%S")
            zentao_id = None

    title = payload.get("requirement_title")
    folder_name = f"{req_id}-{sanitize_title(title)}" if title else f".pending-{req_id}"
    with acquire_lock(ws_root, req_id, plain_fn):
        conflicts = [
            p.name for p in ws_root.iterdir()
            if p.name in (req_id, f".pending-{req_id}") or p.name.startswith(req_id + "-")
        ]
        ensure(not conflicts, f"工作区已存在同标识目录，禁止新建覆盖：{conflicts}")
        task_dir = plain_fn(ws_root / folder_name)
        ensure(not task_dir.exists(), f"目标目录已存在：{task_dir}")
        init_disp = payload.get("initial_dispatch")
        ensure(init_disp is None or isinstance(init_disp, dict), "initial_dispatch 必须是对象")
        in_flight = None
        stage = "INITIALIZED"
        active_agent = None
        next_action = "派发需求提取"
        exec_id = None
        if init_disp:
            agent = init_disp.get("agent", "devflow-requirement")
            ensure(agent == "devflow-requirement", "初始化阶段仅允许直接派发 devflow-requirement")
            stage = "REQUIREMENT_RUNNING"
            active_agent = agent
            exec_id = f"exec-0001-{secrets.token_hex(4)}-{agent}"
            in_flight = {
                "execution_id": exec_id,
                "agent": agent,
                "action": init_disp.get("action") or "extract",
                "scope": init_disp.get("scope") or [req_id],
                "authorization": None,
                "started_at": ts,
                "idempotency_key": init_disp.get("idempotency_key"),
            }
            next_action = "等待 devflow-requirement 返回提取结果"
        line = format_log_line(ts, 1, "NONE", stage, "init",
                               payload.get("reason") or f"初始化需求 {req_id}", [req_id], next_action)
        state = {
            "schema_version": SCHEMA_VERSION,
            "requirement_id": req_id,
            "zentao_id": zentao_id,
            "requirement_title": title or None,
            "source_type": source_type,
            "source_reference": source_ref,
            "workspace": str(task_dir.resolve()),
            "revision": 1,
            "current_stage": stage,
            "status": "active",
            "active_agent": active_agent,
            "in_flight": in_flight,
            "agent_sessions": {},
            "change_type": None,
            "design_version": 0,
            "design_scope": default_design_scope(),
            "design_snapshot": None,
            "confirmations": {"design": None},
            "artifacts": {
                "requirement_document": None,
                "attachments": [],
                "design_document": None,
                "sql_files": [],
                "review_reports": [],
                "api_document": None,
            },
            "repo_state": {},
            "delivery_state": {"api_docs_status": "not_requested", "api_merge": None, "collect_status": "not_requested"},
            "rework_counts": {},
            "pending_questions": [],
            "answers": [],
            "results": {},
            "last_error": None,
            "next_action": next_action,
            "last_log_entry": {"revision": 1, "line": line},
            "last_idempotency": None,
            "created_at": ts,
            "updated_at": ts,
        }
        task_dir.mkdir(parents=False, exist_ok=False)
        (task_dir / "logs").mkdir(exist_ok=True)
        atomic_write_json(task_dir / STATE_FILE, state)
        append_log_line(task_dir, line, plain_fn)
    return {
        "ok": True,
        "changed": True,
        "requirement_id": req_id,
        "zentao_id": zentao_id,
        "workspace": state["workspace"],
        "revision": 1,
        "current_stage": stage,
        "status": "active",
        "execution_id": exec_id,
        "trusted_task_id": None,
        "time": ts,
    }


def cmd_inspect(workspace_path, configured_root_fn, plain_fn):
    _, task_dir, state_path = resolve_task_dir(workspace_path, configured_root_fn, plain_fn)
    state = load_state(state_path)
    intent = state["pending_rename"]
    repair = bool(intent or Path(state["workspace"]) != task_dir)
    conflict = bool(intent and task_dir == Path(intent["source"]) and Path(intent["target"]).exists())
    title_needed = task_dir.name.startswith(".pending-") and TITLE_QUESTION in state["pending_questions"]
    log_sync = verify_log_sync(task_dir, state, plain_fn)
    snap_current = None
    if state.get("design_snapshot"):
        try:
            live = compute_design_snapshot(task_dir, state["design_snapshot"].get("sql_files") or [], plain_fn)
            snap_current = live == state["design_snapshot"].get("files")
        except (StateError, OSError):
            snap_current = False
    in_flight = state.get("in_flight")
    req = state["results"].get("requirement") or {}
    review = state["results"].get("review") or {}
    side_effect_unknown = bool(
        in_flight
        and in_flight.get("agent") == "devflow-delivery"
        and set(in_flight.get("actions") or []) & {"commit", "push"}
    )
    return {
        "ok": True,
        "changed": False,
        "actual_workspace": str(task_dir),
        "pending_path_repair": repair,
        "repair_action": ("set_requirement_title" if conflict or (title_needed and not repair)
                          else "resume_rename" if repair else None),
        "requirement_id": state["requirement_id"],
        "zentao_id": state["zentao_id"],
        "requirement_title": state["requirement_title"],
        "workspace": state["workspace"],
        "revision": state["revision"],
        "current_stage": state["current_stage"],
        "status": state["status"],
        "active_agent": state["active_agent"],
        "change_type": state["change_type"],
        "design_version": state["design_version"],
        "design_confirmed": bool((state["confirmations"].get("design") or {}).get("confirmed")
                                 and (state["confirmations"].get("design") or {}).get("valid")),
        "design_snapshot_current": snap_current,
        "in_flight": in_flight,
        "in_flight_unclosed": bool(in_flight),
        "side_effect_unknown": side_effect_unknown or bool(state["pending_verification"]),
        "pending_verification": state["pending_verification"],
        "last_verification": state.get("last_verification"),
        "agent_sessions": {k: v.get("task_id") for k, v in state["agent_sessions"].items()},
        "artifacts": state["artifacts"],
        "repo_state": state["repo_state"],
        "delivery_state": state["delivery_state"],
        "rework_counts": state["rework_counts"],
        "open_findings": state["open_findings"],
        "delivery_epoch": state["delivery_epoch"],
        "pending_questions": state["pending_questions"],
        "design_scope": state.get("design_scope"),
        "requirement_context": {
            "candidate_features": req.get("candidate_features", []),
            "open_questions": req.get("open_questions", []),
            "read_limits": req.get("read_limits", []),
            "answers": [a for a in state.get("answers", []) if not (isinstance(a, dict) and a.get("invalidated"))],
        } if req and not req.get("invalidated") else None,
        "current_review_reports": [r["report_path"] for r in review.get("reports", []) if not r.get("invalidated")]
                                  if not review.get("invalidated") else [],
        "review_api_contract_impact": review.get("api_contract_impact") if not review.get("invalidated") else None,
        "review_unknown_api_repos": review.get("unknown_api_repos", []) if not review.get("invalidated") else [],
        "review_blockers": review.get("review_blockers", []) if not review.get("invalidated") else [],
        "last_error": state["last_error"],
        "next_action": state["next_action"],
        "log_sync": log_sync,
        "time": now_iso(),
    }


def check_development_evidence(name, group, key, allowed_skips=()):
    item = group.get(key)
    ensure(isinstance(item, dict), f"{name} 缺少验证或自检项：{key}")
    if item.get("status") in allowed_skips:
        reason = item.get("reason")
        ensure(isinstance(reason, str) and reason.strip(), f"{name} 未执行 {key} 须说明原因")
        return
    ensure(item.get("status") == "passed", f"{name} 验证或自检未通过：{key}")
    evidence = item.get("evidence")
    ensure(isinstance(evidence, str) and evidence.strip(), f"{name} 缺少检查依据：{key}")


def verify_development_ready(state):
    """登记和派评审使用同一门禁，旧 v2 的就绪标记不能替代逐仓证据。"""
    targets = state["design_snapshot"]["repositories"]
    changed = False
    for target in targets:
        name = target["name"]
        repo = state["repo_state"].get(name, {})
        ensure(repo.get("dev_status") == "completed" and repo.get("dev_blockers") == [],
               f"{name} 未完成或存在阻塞")
        ensure(repo.get("current_branch") == target["development_branch"]
               and repo.get("development_branch") == target["development_branch"]
               and isinstance(repo.get("path"), str) and Path(repo["path"]) == Path(target["path"]),
               f"{name} 仓库路径或开发分支与设计不符")
        ensure(isinstance(repo.get("changed"), bool) and isinstance(repo.get("changed_this_round"), bool),
               f"{name} 缺少布尔类型的变更标记")
        changed |= repo["changed"]
        validation = repo.get("validation")
        checks = repo.get("self_review")
        ensure(isinstance(validation, dict) and isinstance(checks, dict), f"{name} 缺少验证或自检记录")
        check_development_evidence(name, validation, "static_check")
        for key in ("compilation", "unit_test"):
            check_development_evidence(name, validation, key, ("not_run", "not_applicable"))
        for key in ("requirement_coverage", "design_consistency", "code_quality"):
            check_development_evidence(name, checks, key)
        check_development_evidence(name, checks, "security", ("not_applicable",))
    ensure(changed, "全部仓库均无实际变更，不能进入代码评审")


def repair_targets(state, agent, scope, override=None):
    targets = []
    approved = override.get("finding_key") if override else None
    if override:
        instruction = override.get("instruction")
        ensure(isinstance(approved, str) and isinstance(instruction, str)
               and instruction.strip() == f"授权 {approved} 再修复一次",
               "须明确逐项授权本次返工，不接受通用继续指令")
    for key, issue in state["open_findings"].items():
        if issue["owner"] != agent:
            continue
        if agent == "devflow-development" and scope and issue["scope"] not in scope:
            continue
        if override and key != approved:
            continue
        ensure(not issue["auto_retry_blocked"] or key == approved, f"{key} 已停止自动返工，须另行明确处理决定")
        targets.append(key)
    if override:
        ensure(approved in targets and state["open_findings"][approved]["auto_retry_blocked"],
               "授权对象未阻断或不属于本次派发")
        if agent == "devflow-development":
            ensure(scope == [state["open_findings"][approved]["scope"]], "单次开发返工仅允许授权对象所在仓库")
    return targets


def update_findings(state, findings, reports, passed, status):
    opened, counts = state["open_findings"], state["rework_counts"]
    reviewed = {"sql" if r["type"] == "sql" else r["repository_name"]
                for r in reports if not r.get("reused")}
    reported = {}
    for f in findings:
        ensure(isinstance(f, dict), "问题须为对象")
        if f.get("severity") == "Minor" and f.get("state") != "needs_decision":
            continue
        scope, cause = f.get("scope"), f.get("root_cause_id")
        ensure(all(isinstance(s, str) and s.strip() and "::" not in s for s in (scope, cause)),
               "缺少稳定的 scope / root_cause_id")
        key = f"{scope}::{cause}"
        ensure(scope in state["repo_state"] or (scope == "sql" and state["change_type"] in ("mixed", "sql_only")),
               "问题范围不属于本轮设计")
        ensure(f.get("state") in ("new", "unresolved", "resolved", "needs_decision"), "问题状态无效")
        ensure(key not in reported or reported[key]["state"] == f["state"], "同根因状态冲突")
        reported[key] = f
        if f["state"] == "resolved":
            ensure(key in opened and scope in reviewed and isinstance(f.get("evidence"), str)
                   and f["evidence"].strip(), f"{key} 缺少原问题、复评报告或解决依据")
            continue
        default_owner = "devflow-design" if scope == "sql" else "devflow-development"
        owner = "user" if f["state"] == "needs_decision" else f.get("owner") or default_owner
        ensure(owner in ("devflow-development", "devflow-design", "user"), "问题责任角色无效")
        ensure(scope != "sql" or owner != "devflow-development", "独立 SQL 问题须退回设计")
        issue = opened.setdefault(key, dict(scope=scope, owner=owner, root_cause_id=cause,
            severity=f.get("severity"), failed_rework_count=counts.get(key, 0), repair_execution_id=None,
            last_counted_repair_id=None, auto_retry_blocked=False))
        issue.update(state=f["state"], title=sanitize_text(f.get("title")),
                     evidence=sanitize_text(f.get("evidence")))
        if f.get("stop_auto_retry") is True:
            issue["auto_retry_blocked"] = True
    for key, issue in list(opened.items()):
        if reported.get(key, {}).get("state") == "resolved":
            del opened[key]
            counts.pop(key, None)
            continue
        ensure(not passed, f"未明确关闭旧问题或仍有阻塞：{key}")
        repair = issue["repair_execution_id"]
        if (repair and repair != issue["last_counted_repair_id"] and issue["scope"] in reviewed
                and status in ("changes_requested", "design_revision_required", "waiting_user")):
            issue["failed_rework_count"] += 1
            issue["last_counted_repair_id"] = repair
        counts[key] = issue["failed_rework_count"]
        if counts[key] >= 2:
            issue["auto_retry_blocked"] = True
    return {key for key, item in opened.items() if item["auto_retry_blocked"]}


def reset_delivery(state, affected):
    state["delivery_epoch"] += 1
    epoch = state["delivery_epoch"]
    old = state["delivery_state"]
    state["delivery_state"] = dict(epoch=epoch, api_docs_status="not_requested", api_merge=None,
        last_api_output_sha256=old.get("last_api_output_sha256"), collect_status="not_requested",
        open_blockers={k: v for k, v in old["open_blockers"].items()
                       if k.partition("::")[2] in state["repo_state"] and k.partition("::")[2] not in affected})
    state["artifacts"]["api_document"] = None
    if state["results"].get("delivery"):
        state["results"]["delivery"]["invalidated"] = True
    for name, repo in state["repo_state"].items():
        if name in affected:
            clear_git(repo)
        repo["delivery_epoch"] = epoch


def clear_git(repo):
    for key in ("commit_status", "commit_hash", "push_status", "pushed_head", "retry_from",
                "remote", "remote_branch", "commit_message"):
        repo.pop(key, None)


def git_dispatch(state, actions, scope, payload):
    requested = set(actions) & {"commit", "push"}
    mode = payload.get("push_mode")
    ensure("push" in requested or mode is None, "非推送动作禁止指定 push_mode")
    if not requested:
        return {}
    auth = payload.get("authorization")
    ensure(isinstance(auth, dict) and isinstance(auth.get("instruction"), str) and auth["instruction"].strip(),
           "Git 操作须本轮明确授权", error_code="PRECONDITION_FAILED")
    ensure(scope and auth.get("scope") == scope and isinstance(auth.get("actions"), list)
           and len(auth["actions"]) == len(requested)
           and all(isinstance(a, str) for a in auth["actions"]) and set(auth["actions"]) == requested,
           "授权动作及明确仓库范围须与本轮一致")
    if "push" in requested:
        ensure(mode == "after_commit" if "commit" in requested else mode in ("retry_recorded", "existing_local_head"),
               "推送模式与请求动作不符")
    targets = {}
    designed = {r["name"] for r in state["design_snapshot"]["repositories"]}
    for name in scope:
        repo = state["repo_state"].get(name, {})
        ensure(name in designed and repo.get("changed") is True and repo.get("delivery_epoch") == state["delivery_epoch"]
               and repo["development_branch"].startswith(("story_", "bugfix_")), "无效的 Git 交付目标：" + name)
        ensure(repo.get("push_status") not in ("completed", "no_changes"), "不得重复交付已送达仓库")
        head = local_head(repo)
        if "commit" in requested:
            ensure(repo.get("commit_status") != "completed" and not repo.get("commit_hash"),
                   "仓库已登记提交，只可重试推送")
        elif "push" in requested:
            if mode == "retry_recorded":
                ensure(head == repo.get("commit_hash"), "缺少已登记提交或本地 HEAD 已变化")
            else:
                ensure(not repo.get("commit_hash") and not repo.get("retry_from"), "已有登记目标，不能改推其他提交")
            targets[name] = head
    return targets


def cmd_dispatch(workspace_path, configured_root_fn, plain_fn):
    payload = read_stdin_json()
    ensure("force_recover" not in payload and "allow_existing_head" not in payload, "不支持旧版跳过检查参数")
    ws_root, task_dir, state_path = resolve_task_dir(workspace_path, configured_root_fn, plain_fn)
    probe = load_state(state_path)
    req_actions = payload.get("actions") or ([payload["action"]] if payload.get("action") else [])
    need_repo_mutex = (
        payload.get("agent") == "devflow-development"
        or (payload.get("agent") == "devflow-delivery" and bool(set(req_actions) & {"commit", "push"}))
    )
    with ExitStack() as stack:
        if need_repo_mutex:
            stack.enter_context(acquire_lock(ws_root, "_dispatch", plain_fn))
        stack.enter_context(acquire_lock(ws_root, probe["requirement_id"], plain_fn))
        state = load_state(state_path)
        replayed = check_transition(state, "dispatch", payload.get("idempotency_key"), payload)
        if replayed is not None:
            return replayed
        log_repaired = maybe_auto_repair_log(task_dir, state, plain_fn)
        if state.get("in_flight"):
            raise StateError("当前存在未关闭的在途派发 in_flight，请先核实或记录结果",
                             code=2, error_code="PRECONDITION_FAILED")
        agent = payload.get("agent")
        ensure(isinstance(agent, str) and agent in ROLE_STATUSES, f"未知角色：{agent}")
        ensure(not task_dir.name.startswith(".pending-") or agent == "devflow-requirement",
               "临时目录必须先完成需求定名")
        stage_from = state["current_stage"]
        notes = []
        event = payload.get("user_event") or {}
        ensure(isinstance(event, dict), "user_event 必须为对象")
        override = event if event.get("type") == "authorize_rework" else None
        skip_re_review_event = event if event.get("type") == "skip_re_review" else None
        skip_re_review_info = None
        if override:
            ensure(agent in ("devflow-development", "devflow-design"), "单次返工授权仅适用于修复角色")
            notes.append(sanitize_text(event.get("instruction")))
        elif skip_re_review_event:
            ensure(agent in ("devflow-development", "devflow-delivery"),
                   "skip_re_review 仅适用于派发 devflow-development 微调或 devflow-delivery 事后跳过复评")
            skip_ins = sanitize_text(skip_re_review_event.get("instruction"), 300)
            skip_norm = re.sub(r"[\s，。！？、,.!?;；:：]+", "", skip_ins or "")
            skip_deny = ("不要跳过", "不能跳过", "不可跳过", "别跳过", "必须评审", "必须复评")
            skip_kw = ("跳过复评", "不用代码评审", "不用评审", "免复评", "不需要代码评审", "不需要评审",
                       "不复评", "跳过评审", "无需评审", "无需复评", "别评审", "别复评", "不要评审",
                       "不用再评", "不用再审")
            ensure(bool(skip_norm) and not any(k in skip_norm for k in skip_deny)
                   and any(k in skip_norm for k in skip_kw),
                   "skip_re_review 必须提供开发者明确跳过复评的原始指令（如“不用代码评审”“跳过复评”“无需评审”）",
                   code=2, error_code="PRECONDITION_FAILED")
            prev_rev = state["results"].get("review") or {}
            if agent == "devflow-development":
                ensure(
                    prev_rev.get("review_passed") is True
                    and not prev_rev.get("invalidated")
                    and prev_rev.get("design_version") == state["design_version"]
                    and not state.get("open_findings")
                    and bool(prev_rev.get("reports")),
                    "尚无当前设计版本的有效已通过评审记录（初评不可跳过），禁止使用 skip_re_review",
                    code=2, error_code="PRECONDITION_FAILED",
                )
            else:
                reports = prev_rev.get("reports") or []
                ensure(
                    prev_rev.get("status") == "completed"
                    and prev_rev.get("design_version") == state["design_version"]
                    and not state.get("open_findings")
                    and bool(reports)
                    and all(
                        isinstance(r, dict)
                        and r.get("review_conclusion") in ("评审通过", "评审通过，但存在建议修改项")
                        and isinstance(r.get("report_path"), str)
                        and Path(r["report_path"]).is_file()
                        and (not r.get("report_sha256")
                             or sha256(plain_fn(Path(r["report_path"])).read_bytes()).hexdigest() == r.get("report_sha256"))
                        for r in reports
                    ),
                    "当前设计版本从未正式通过评审或旧评审报告已缺失/篡改（初评不可跳过），禁止使用 skip_re_review",
                    code=2, error_code="PRECONDITION_FAILED",
                )
            skip_re_review_info = {"authorized": True, "instruction": skip_ins}
            notes.append(f"skip_re_review={skip_ins}")
        elif event:
            notes.append(apply_user_event(task_dir, state, event, plain_fn))
        if agent != "devflow-requirement":
            ensure(not state.get("pending_questions"),
                   "仍有未回答的阻塞问题，请先通过独立 user_event 补齐全部答复后再续派",
                   code=2, error_code="PRECONDITION_FAILED")
        actions = payload.get("actions") or ([payload["action"]] if payload.get("action") else [])
        scope = payload.get("scope", [])
        ensure(isinstance(scope, list) and all(isinstance(n, str) and n.strip() for n in scope)
               and len(set(scope)) == len(scope), "范围须为不重复的名称数组")
        repairs = repair_targets(state, agent, scope, override) if agent in ("devflow-development", "devflow-design") else []
        push_targets = {}

        # 阶段前置门禁
        if agent == "devflow-design":
            dscope = state.get("design_scope") or {}
            if not dscope.get("legacy_exempt"):
                ensure(dscope.get("aligned") is True and len(dscope.get("included_features") or []) > 0,
                       "尚未完成功能点与范围对齐，或已排除全部功能点，禁止派发设计角色",
                       code=2, error_code="PRECONDITION_FAILED")
        elif agent == "devflow-development":
            verify_design_confirmed_live(task_dir, state, plain_fn)
            ensure(state["change_type"] in ("code", "mixed"),
                   f"当前 change_type={state['change_type']} 不允许派发开发角色",
                   code=2, error_code="PRECONDITION_FAILED")
            affected = set(scope or state["repo_state"])
            ensure(affected <= state["repo_state"].keys(), "开发仓库超出设计范围")
            scope = sorted(affected)
            check_cross_task_repo_conflict(
                ws_root, state["requirement_id"],
                [state["repo_state"][n]["path"] for n in scope if state["repo_state"][n].get("path")],
            )
            previous = state["results"].get("review")
            # 复评中断会同时作废 review / delivery 摘要，但不会清除实际交付记录。
            delivery = state["delivery_state"]
            if ((previous and previous.get("review_passed") and not previous.get("invalidated"))
                    or delivery.get("api_docs_status", "not_requested") != "not_requested"
                    or delivery.get("collect_status", "not_requested") != "not_requested"
                    or delivery.get("api_merge") or state["artifacts"].get("api_document")
                    or any(state["repo_state"][name].get(key) for name in affected
                           for key in ("commit_status", "commit_hash", "push_status", "pushed_head"))):
                reset_delivery(state, affected)
            if skip_re_review_info:
                skip_re_review_info["scope"] = scope
            elif previous and not previous.get("invalidated"):
                previous["review_passed"] = False
                for report in previous["reports"]:
                    if report.get("repository_name") in affected:
                        report["invalidated"] = True
            if state["results"].get("development"):
                state["results"]["development"]["invalidated"] = True
        elif agent == "devflow-code-review":
            verify_design_confirmed_live(task_dir, state, plain_fn)
            if state["delivery_state"].get("epoch") != state["delivery_epoch"]:
                # 旧 v2 任务只在实际重评时重建交付资格，不从缺省字段推断已交付。
                reset_delivery(state, set(state["repo_state"]))
            if state["change_type"] in ("code", "mixed"):
                dev_res = state["results"].get("development") or {}
                ensure(dev_res.get("status") == "completed" and dev_res.get("ready_for_review") is True
                       and not dev_res.get("invalidated"),
                       "代码开发尚未全部就绪，禁止进入评审", code=2, error_code="PRECONDITION_FAILED")
                verify_development_ready(state)
        elif agent == "devflow-delivery":
            ensure(isinstance(actions, list) and actions, "派发交付角色必须显式指定 actions")
            ensure(all(isinstance(a, str) for a in actions) and len(set(actions)) == len(actions)
                   and set(actions) <= {"api_docs", "collect", "commit", "push"}, f"非法交付动作：{actions}")
            verify_design_confirmed_live(task_dir, state, plain_fn)
            rev_res = state["results"].get("review") or {}
            if skip_re_review_info:
                if state["change_type"] in ("code", "mixed"):
                    dev_res = state["results"].get("development") or {}
                    ensure(dev_res.get("status") == "completed" and dev_res.get("ready_for_review") is True
                           and not dev_res.get("invalidated"),
                           "当前开发尚未完成就绪，禁止跳过复评进入交付", code=2, error_code="PRECONDITION_FAILED")
                    verify_development_ready(state)
                rev_res["review_passed"] = True
                rev_res["invalidated"] = False
                rev_res["delivery_epoch"] = state["delivery_epoch"]
                for r in rev_res.get("reports", []):
                    r["invalidated"] = False
                rev_res["re_review_skipped"] = {
                    "authorized": True,
                    "instruction": skip_re_review_info["instruction"],
                    "scope": sorted(state["repo_state"]),
                    "at": now_iso(),
                }
            ensure(rev_res.get("review_passed") is True and not rev_res.get("invalidated"),
                   "评审尚未有效通过，禁止进入交付", code=2, error_code="PRECONDITION_FAILED")
            ensure(rev_res.get("design_version") == state["design_version"]
                   and rev_res.get("delivery_epoch") == state["delivery_epoch"] and not state["open_findings"],
                   "缺少本轮有效评审，请重新评审")
            push_targets = git_dispatch(state, actions, scope, payload)
            if set(actions) & {"commit", "push"}:
                check_cross_task_repo_conflict(
                    ws_root, state["requirement_id"],
                    [state["repo_state"][n]["path"] for n in scope if state["repo_state"].get(n, {}).get("path")],
                )

        next_rev = state["revision"] + 1
        exec_id = f"exec-{next_rev:04d}-{secrets.token_hex(4)}-{agent}"
        reset_raw = payload.get("reset_session", False)
        ensure(isinstance(reset_raw, bool), "reset_session 必须为布尔值")
        reset_session = reset_raw
        design_handoff = None
        if reset_session:
            state["agent_sessions"].pop(agent, None)
            if agent == "devflow-design":
                req_res = state["results"].get("requirement") or {}
                req_valid = bool(req_res and not req_res.get("invalidated"))
                des_res = state["results"].get("design") or {}
                design_handoff = {
                    "requirement_document": state["artifacts"].get("requirement_document") if req_valid else None,
                    "candidate_features": req_res.get("candidate_features", []) if req_valid else [],
                    "attachments": state["artifacts"].get("attachments", []) if req_valid else [],
                    "read_limits": req_res.get("read_limits", []) if req_valid else [],
                    "design_scope": state.get("design_scope"),
                    "answers": [a for a in state.get("answers", []) if not (isinstance(a, dict) and a.get("invalidated"))],
                    "pending_questions": state.get("pending_questions", []),
                    "design_version": state["design_version"],
                    "design_document": state["artifacts"].get("design_document"),
                    "design_valid": bool((state["confirmations"].get("design") or {}).get("valid")),
                    "design_invalidated": bool(des_res.get("invalidated")),
                    "rework_reason": sanitize_text(payload.get("reason") or ("；".join(notes) if notes else ""), 300),
                    "open_findings": state.get("open_findings", {}),
                }
            notes.append("session_reset=true")
        sess = state["agent_sessions"].get(agent)
        trusted_id = None
        if not reset_session and isinstance(sess, dict) and sess.get("requirement_id") == state["requirement_id"] and sess.get("workspace") == state["workspace"]:
            trusted_id = sess.get("task_id")

        state["current_stage"] = STAGE_FOR_AGENT[agent]
        state["status"] = "active"
        state["active_agent"] = agent
        state["in_flight"] = {
            "execution_id": exec_id,
            "agent": agent,
            "action": payload.get("action") or (actions[0] if actions else "run"),
            "actions": actions,
            "scope": scope,
            "repair_targets": repairs,
            "rework_authorization": override,
            "skip_re_review": skip_re_review_info,
            "push_mode": payload.get("push_mode"),
            "push_targets": push_targets,
            "authorization": payload.get("authorization"),
            "started_at": now_iso(),
            "idempotency_key": payload.get("idempotency_key"),
        }
        reason = payload.get("reason") or ("；".join(notes) if notes else f"派发 {agent}")
        response = {
            "ok": True,
            "changed": True,
            "workspace": state["workspace"],
            "current_stage": state["current_stage"],
            "status": state["status"],
            "execution_id": exec_id,
            "trusted_task_id": trusted_id,
            "fast_path": bool(
                agent == "devflow-development"
                and (payload.get("action") == "tweak")
                and scope
                and all(isinstance(state["repo_state"].get(n, {}).get("self_review"), dict)
                        and state["repo_state"][n].get("dev_status") == "completed" for n in scope)
            ),
            "design_scope": state.get("design_scope"),
            "design_handoff": design_handoff,
            "review_api_contract_impact": (state["results"].get("review") or {}).get("api_contract_impact"),
            "review_unknown_api_repos": (state["results"].get("review") or {}).get("unknown_api_repos", []),
            "open_findings": state["open_findings"],
            "push_targets": push_targets,
            "design_confirmed": bool((state["confirmations"].get("design") or {}).get("confirmed")
                                     and (state["confirmations"].get("design") or {}).get("valid")),
            "log_repaired": log_repaired,
        }
        commit_state(
            task_dir, state_path, state,
            stage_from=stage_from, event=f"dispatch:{agent}", reason=reason,
            scope=scope or actions, next_action=f"调用 {agent}",
            idem_key=payload.get("idempotency_key"), idem_payload=payload,
            response=response, plain_fn=plain_fn,
        )
        return response


def _update_session(state, agent, outer_task_id):
    if not isinstance(outer_task_id, str) or not outer_task_id.strip():
        return "unchanged"
    tid = outer_task_id.strip()
    prev = state["agent_sessions"].get(agent)
    if prev and prev.get("task_id") == tid:
        prev["workspace"] = state["workspace"]
        prev["updated_at"] = now_iso()
        return "reused"
    action = "rebuilt" if prev else "created"
    state["agent_sessions"][agent] = {
        "requirement_id": state["requirement_id"],
        "workspace": state["workspace"],
        "task_id": tid,
        "updated_at": now_iso(),
    }
    return action


TITLE_QUESTION = "请提供本需求的正式标题以便为临时目录定名"


def move_task_dir(source, target):
    # POSIX rename 默认可覆盖空目录，不能只靠事前 exists 检查。
    if os.name == "nt":
        return source.rename(target)
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(target)
    if sys.platform == "darwin":
        rc = libc.renamex_np(src, dst, 4)  # RENAME_EXCL
    elif hasattr(libc, "renameat2"):
        rc = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD / RENAME_NOREPLACE
    else:
        raise StateError("系统不支持禁止覆盖的目录改名")
    if rc:
        raise OSError(ctypes.get_errno(), "定名失败，保留原任务和定名意图")


def prepare_rename(task_dir, state, title, plain_fn, *, automatic=False):
    rid = state["requirement_id"]
    ensure(task_dir.name == f".pending-{rid}" and Path(state["workspace"]) == task_dir,
           "仅允许给对应临时目录定名")
    ensure(isinstance(title, str), "标题必须是字符串")
    target = task_dir.with_name(f"{rid}-{sanitize_title(title)}")
    previous = state["pending_rename"]
    if previous:
        ensure(previous["source"] == str(task_dir) and Path(previous["target"]).parent == task_dir.parent
               and Path(previous["target"]).exists(), "只能在原目标冲突时重设标题")
    # 自动定名时必须先保存真实提取回执；人工补标题时则可提前拒绝冲突。
    if not automatic:
        ensure(not plain_fn(target).exists(), "新目标已被占用", code=5, error_code="STATE_LOG_CONFLICT")
    state["pending_rename"] = dict(requirement_id=rid, source=str(task_dir), target=str(target),
                                   title=title, prepared_revision=state["revision"] + 1)
    commit_state(task_dir, task_dir / STATE_FILE, state, stage_from=state["current_stage"],
                 event="prepare_rename", reason="已保存提取结果与定名意图", scope=[rid],
                 next_action="继续定名 resume_rename", plain_fn=plain_fn)


def resume_rename(task_dir, state, plain_fn):
    rid = state["requirement_id"]
    intent = state["pending_rename"]
    source = task_dir.parent / f".pending-{rid}"
    ensure(intent and intent["requirement_id"] == rid and intent["prepared_revision"] == state["revision"]
           and Path(intent["source"]) == source == Path(state["workspace"]),
           "定名意图与任务不符", code=5, error_code="STATE_LOG_CONFLICT")
    target = task_dir.parent / f"{rid}-{sanitize_title(intent['title'])}"
    ensure(Path(intent["target"]) == target and task_dir in (source, target)
           and plain_fn(source).exists() != plain_fn(target).exists(),
           "定名目录冲突，原目录仍在时可使用 set_requirement_title 更换标题", code=5,
           error_code="STATE_LOG_CONFLICT")
    allowed = {STATE_FILE, "logs", "01-requirement", "02-design", "03-review", "04-delivery", ".DS_Store"}
    actual = {p.name for p in task_dir.iterdir() if not p.name.startswith(".task.json.")}
    ensure(actual <= allowed, f"临时目录含其他阶段或未知内容，停止定名：{sorted(actual - allowed)}")
    for item in task_dir.rglob("*"):
        plain_fn(item)
    old, new = str(source), str(target)
    artifacts = state["artifacts"]
    for key, subdir in (("requirement_document", "01-requirement"), ("design_document", "02-design"),
                        ("sql_files", "02-design"), ("review_reports", "03-review"), ("api_document", "04-delivery")):
        paths = artifacts.get(key)
        if key == "requirement_document" or paths:
            for raw in paths if isinstance(paths, list) else [paths]:
                check_file_in_subdir(task_dir, rewrite_paths(raw, old, str(task_dir)), subdir, plain_fn, key)
    state["workspace"] = new
    state["artifacts"] = rewrite_paths(artifacts, old, new)
    for session in state["agent_sessions"].values():
        session["workspace"] = new
    for result in state["results"].values():
        for key in ("document", "reports", "attachments", "sql_files"):
            if key in result:
                result[key] = rewrite_paths(result[key], old, new)
    if state.get("design_snapshot"):
        snap = state["design_snapshot"]
        snap["sql_files"] = rewrite_paths(snap.get("sql_files", []), old, new)
    if task_dir == source:
        move_task_dir(source, target)
    state["pending_rename"] = None
    state["requirement_title"] = intent["title"]
    state["pending_questions"] = [q for q in state["pending_questions"] if q != TITLE_QUESTION]
    if state["current_stage"] == "REQUIREMENT_RUNNING":
        state["status"] = "waiting_user" if state["pending_questions"] else "active"
    return target


def repo_read(repo, *args):
    path = Path(repo["path"])
    ensure(path.is_absolute() and path.is_dir() and not path.is_symlink(), "评审仓库目录不可用")
    try:
        proc = subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
                              cwd=path, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=10)
    except subprocess.TimeoutExpired as exc:
        raise StateError("本地 Git 核对超时") from exc
    ensure(proc.returncode == 0, "本地 Git 核对失败，请检查仓库、基线和分支")
    return proc.stdout


def local_head(repo):
    root = os.fsdecode(repo_read(repo, "rev-parse", "--show-toplevel").rstrip(b"\r\n"))
    ensure(Path(root).resolve() == Path(repo["path"]).resolve(), "Git 根目录不符")
    branch = repo_read(repo, "branch", "--show-current").decode().strip()
    ensure(branch and branch == repo["development_branch"], "开发分支不符")
    head = repo_read(repo, "rev-parse", "--verify", "HEAD").decode().strip()
    ensure(re.fullmatch("[0-9a-f]{40}", head), "HEAD 不是完整 SHA")
    return head


def code_fingerprint(repo, plain_fn):
    head = local_head(repo)
    base = repo.get("base_branch") or "origin/master"
    ensure(isinstance(base, str) and not base.startswith("-"), "基线无效")
    ancestor = repo_read(repo, "merge-base", head, base).decode().strip()
    diff = ("diff", "--no-ext-diff", "--no-textconv", "--binary", "--no-renames")
    changes = repo_read(repo, *diff, ancestor, "--")
    staged = repo_read(repo, *diff, "--cached", ancestor, "--")
    extra = {}
    for raw in repo_read(repo, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0"):
        if raw:
            file = plain_fn(Path(repo["path"]) / os.fsdecode(raw))
            ensure(file.resolve().is_relative_to(Path(repo["path"]).resolve()) and file.is_file(),
                   "未跟踪文件归属不符")
            extra[os.fsdecode(raw)] = sha256(file.read_bytes()).hexdigest()
    return payload_digest([repo["path"], base, ancestor, head, sha256(changes).hexdigest(),
                           sha256(staged).hexdigest(), extra])


def report_context(state, kind, name, plain_fn):
    task = Path(state["workspace"])
    verify_design_confirmed_live(task, state, plain_fn)
    branch, files = None, []
    if kind == "sql":
        ensure(name is None and state["change_type"] in ("mixed", "sql_only"), "SQL 报告不在评审范围")
        files = [{"name": k, "sha256": v} for k, v in sorted(state["design_snapshot"]["files"].items())
                 if k.endswith(".sql")]
        ensure(files, "缺少有效 SQL")
        fingerprint = payload_digest(files)
    else:
        ensure(kind == "code" and isinstance(name, str) and state["repo_state"].get(name, {}).get("changed") is True,
               "代码报告对象不符")
        repo = state["repo_state"][name]
        branch = repo["development_branch"]
        fingerprint = code_fingerprint(repo, plain_fn)
    return dict(requirement_id=state["requirement_id"], execution_id=state["in_flight"]["execution_id"],
                design_version=state["design_version"], report_type=kind, repository_name=name,
                development_branch=branch, sql_files=files, input_fingerprint=fingerprint)


class ReportMeta(HTMLParser):
    def __init__(self):
        super().__init__()
        self.blocks = []
        self.active = False

    def handle_starttag(self, tag, attrs):
        if ("id", "devflow-report-meta") in attrs:
            ensure(tag == "script" and ("type", "application/json") in attrs, "报告元数据标签异常")
            self.active = True
            self.blocks.append("")

    def handle_data(self, data):
        if self.active:
            self.blocks[-1] += data

    def handle_endtag(self, tag):
        if tag == "script":
            self.active = False


def report_proof(path):
    raw = path.read_bytes()
    parser = ReportMeta()
    parser.feed(raw.decode("utf-8"))
    parser.close()
    ensure(len(parser.blocks) == 1 and not parser.active, "HTML 须包含唯一完整的报告元数据")
    meta = json.loads(parser.blocks[0])
    ensure(isinstance(meta, dict) and isinstance(meta.get("counts"), dict), "报告元数据无效")
    return dict(meta=meta, report_path=str(path), sha256=sha256(raw).hexdigest())


def receipt_path(task, execution, plain_fn):
    ensure(re.fullmatch(r"exec-[0-9]+(?:-[0-9a-f]{8})?-devflow-code-review", execution), "报告执行标识无效")
    folder = plain_fn(plain_fn(task / "03-review") / ".receipts")
    return plain_fn(folder / (execution + ".jsonl"))


def append_receipt(task, path, context, plain_fn):
    ensure(path.parent == task / "03-review" and path.suffix == ".html", "渲染结果路径不符")
    proof = report_proof(plain_fn(path))
    ensure(all(proof["meta"].get(k) == v for k, v in context.items()), "报告与受管上下文不一致")
    receipt = receipt_path(task, context["execution_id"], plain_fn)
    receipt.parent.mkdir(exist_ok=True)
    with receipt.open("ab") as f:
        f.write(json.dumps(proof, ensure_ascii=False).encode() + b"\n")
        f.flush()
        os.fsync(f.fileno())


def verified_report(state, rep, path, plain_fn):
    kind, name = rep.get("type"), rep.get("repository_name")
    context = report_context(state, kind, name, plain_fn)
    proof = report_proof(path)
    meta = proof["meta"]
    reused = rep.get("reused", False)
    ensure(isinstance(reused, bool), "reused 必须为布尔值")
    if reused:
        previous = state["results"].get("review") or {}
        old = next((r for r in previous.get("reports", []) if r.get("report_path") == str(path)), None)
        ensure(old and old.get("passed") is True and old.get("sha256") == proof["sha256"]
               and not old.get("invalidated") and not previous.get("invalidated"), "旧报告未通过、失效或已改变")
        context["execution_id"] = old["execution_id"]
    ensure(all(k in meta and meta[k] == v for k, v in context.items()), "报告执行、设计版本或实际输入已变化")
    receipt = receipt_path(Path(state["workspace"]), context["execution_id"], plain_fn)
    ensure(receipt.is_file(), "缺少评审凭据")
    matches = []
    for line in receipt.read_bytes().splitlines(keepends=True):
        if not line.endswith(b"\n"):
            continue
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        data = row.get("meta") if isinstance(row, dict) else None
        if isinstance(data, dict) and (data.get("report_type"), data.get("repository_name")) == (kind, name):
            matches.append(row)
    ensure(matches and all(row == proof for row in matches), "评审凭据缺失、冲突或文件已改变")
    for k in ("review_conclusion", "counts", "development_branch"):
        ensure(k not in rep or rep[k] == meta[k], "报告回执与 HTML 不一致：" + k)
    ensure("invalidated" not in rep, "报告回执不得自行提供内部字段 invalidated")
    meta_impact = meta.get("api_contract_impact")
    if kind == "code":
        if meta_impact is not None:
            ensure(meta_impact in ("changed", "unchanged", "unknown"), f"报告元数据 api_contract_impact 无效：{meta_impact}")
        effective_impact = meta_impact or "unknown"
        if reused:
            old_impact = old.get("api_contract_impact") or "unknown"
            ensure("api_contract_impact" not in rep or rep["api_contract_impact"] == old_impact,
                   "复用旧报告不得改写原 api_contract_impact")
            effective_impact = old_impact
        elif "api_contract_impact" in rep and rep["api_contract_impact"] is not None:
            ensure(rep["api_contract_impact"] in ("changed", "unchanged", "unknown"),
                   f"回执 api_contract_impact 无效：{rep['api_contract_impact']}")
            if meta_impact is not None:
                ensure(rep["api_contract_impact"] == meta_impact, "报告回执与 HTML api_contract_impact 不一致")
            else:
                ensure(rep["api_contract_impact"] == "unknown",
                       "报告 HTML 凭据缺少 api_contract_impact，禁止通过回执声称 changed 或 unchanged")
                effective_impact = "unknown"
    else:
        effective_impact = None
    passed = meta["review_conclusion"] in ("评审通过", "评审通过，但存在建议修改项")
    out = dict(rep, report_path=str(path), passed=passed, sha256=proof["sha256"],
               execution_id=meta["execution_id"], input_fingerprint=meta["input_fingerprint"],
               review_conclusion=meta["review_conclusion"], counts=meta["counts"], invalidated=False)
    if kind == "code":
        out["api_contract_impact"] = effective_impact
        out["api_contract_reason"] = meta.get("api_contract_reason") or sanitize_text(rep.get("api_contract_reason"), 300)
    return out


def aggregate_api_contract_impact(verified_reports):
    code_reports = [r for r in verified_reports if r.get("type") == "code" and not r.get("invalidated")]
    if not code_reports:
        return None, []
    impacts = {r.get("repository_name"): (r.get("api_contract_impact") or "unknown") for r in code_reports}
    unknown_repos = sorted(name for name, val in impacts.items() if val == "unknown")
    if any(val == "changed" for val in impacts.values()):
        return "changed", unknown_repos
    if unknown_repos:
        return "unknown", unknown_repos
    return "unchanged", []


def check_api_docs_alignment(state, api_docs_status, *, for_completion, reason=None):
    if state.get("change_type") == "sql_only":
        return True
    impact = (state.get("results", {}).get("review") or {}).get("api_contract_impact") or "unknown"
    if impact == "changed":
        if for_completion:
            return api_docs_status == "completed"
        if api_docs_status == "not_applicable":
            raise StateError("评审已确认存在前端接口契约变化（changed），禁止以 not_applicable 跳过接口文档",
                             code=2, error_code="PRECONDITION_FAILED")
        return True
    if impact == "unknown" and api_docs_status == "not_applicable" and not for_completion:
        ensure(isinstance(reason, str) and reason.strip(),
               "评审接口影响为 unknown 时返回 not_applicable 必须提供非空专用核实依据 api_docs_reason",
               code=2, error_code="PRECONDITION_FAILED")
    return True


def check_review_coverage(state, reports):
    """只校验本需求的变更对象覆盖；实际评审结论仍由独立评审角色给出。"""
    targets = (state.get("design_snapshot") or {}).get("repositories", [])
    changed = {r["name"] for r in targets if state["repo_state"].get(r["name"], {}).get("changed")}
    ensure(changed or state["change_type"] == "sql_only",
           "代码或混合需求缺少实际变更仓库，请核实开发结果或修订设计范围")
    code = [r.get("repository_name") for r in reports if r.get("type") == "code"]
    sql = [r for r in reports if r.get("type") == "sql"]
    ensure(all(isinstance(n, str) for n in code) and len(code) == len(changed) and set(code) == changed,
           f"代码报告须逐一覆盖实际变更仓库：{sorted(changed)}，收到：{code}")
    ensure(len(sql) == int(state["change_type"] in ("mixed", "sql_only"))
           and len(code) + len(sql) == len(reports), "评审报告类型或 SQL 汇总报告数量不符")
    paths = {Path(r["report_path"]) for r in reports}
    ensure(len(paths) == len(reports) and all(p.suffix.lower() == ".html" for p in paths),
           "每个评审对象须有独立的 HTML 报告")
    previous = state["results"].get("review") or {}
    for report in reports:
        name = report.get("repository_name")
        if not report.get("reused"):
            continue
        ensure(not previous.get("invalidated") and any(
            all(old.get(k) == report.get(k) for k in ("type", "repository_name", "report_path"))
            for old in previous.get("reports", [])
        ), "沿用的报告必须属于上轮同一对象且尚未失效")
        # 开发时已作废受影响的旧报告；补生成失败项时上次开发标记仍可能为真。
        target = "sql" if report["type"] == "sql" else name
        ensure(target not in state["in_flight"].get("scope", []), f"指定重评的对象不得沿用旧报告：{target}")


def record_delivery(state, result, task_dir, plain_fn):
    flight = state["in_flight"]
    actions = flight["actions"]
    ensure(result.get("actions") == actions, "回执动作与本轮派发不一致")
    delivery = state["delivery_state"]
    blockers = delivery["open_blockers"]
    succeeded = {"completed", "no_changes"}
    for action in ("api_docs", "collect"):
        status = result.get(action + "_status")
        if action not in actions:
            ensure(status in (None, "not_requested"), "回执包含未派发的文档动作")
            continue
        if not status and result["status"] != "completed":
            status = "failed"
        ensure(status in ("completed", "failed", "blocked", "stopped")
               or (action == "api_docs" and status == "not_applicable"), "文档动作状态无效")
        ensure(result["status"] != "completed" or status in ("completed", "not_applicable"),
               "未完成的文档动作不得宣称成功")
        delivery[action + "_status"] = status
        key = action + "::global"
        if status in ("completed", "not_applicable"):
            blockers.pop(key, None)
        else:
            blockers[key] = status
        if action == "api_docs":
            api_reason = result.get("api_docs_reason")
            check_api_docs_alignment(state, status, for_completion=False, reason=api_reason)
            delivery["api_docs_reason"] = sanitize_text(api_reason, 300) if api_reason else None
            delivery["collect_status"] = "not_requested"
            delivery["api_merge"] = None
            state["artifacts"]["api_document"] = None
            if status == "completed":
                path = check_file_in_subdir(task_dir, (result.get("artifacts") or {}).get("api_document"),
                                            "04-delivery", plain_fn, "前端接口文档合并件")
                merge = result.get("api_merge")
                ensure(Path(path) == task_dir / "04-delivery/接口文档.md" and isinstance(merge, dict)
                       and merge.get("output_sha256") == sha256(Path(path).read_bytes()).hexdigest(),
                       "接口文档路径或摘要不匹配")
                state["artifacts"]["api_document"] = path
                delivery.update(api_merge=merge, last_api_output_sha256=merge["output_sha256"])

    git_actions = set(actions) & {"commit", "push"}
    scope = set(flight["scope"]) if git_actions else set()
    seen = set()
    rows = result.get("repositories", [])
    ensure(isinstance(rows, list), "仓库回执必须为数组")
    for row in rows:
        ensure(isinstance(row, dict) and isinstance(row.get("name"), str), "仓库回执缺少名称")
        name = row.get("name")
        ensure(name in scope and name not in seen, "Git 回执仓库越界或重复")
        seen.add(name)
        repo = state["repo_state"][name]
        for action in ("commit", "push"):
            status = row.get(action + "_status")
            if action not in git_actions:
                ensure(status in (None, "not_requested"), "回执声称执行未授权动作")
                continue
            status = status or "not_requested"
            ensure(status in ("completed", "no_changes", "blocked", "failed", "stopped", "not_requested"),
                   "Git 回执状态无效")
            key = action + "::" + name
            repo[action + "_status"] = status
            if status not in succeeded:
                ensure(result["status"] != "completed", "未完成的 Git 动作不得宣称成功")
                blockers[key] = status
                continue
            blockers.pop(key, None)
            if action == "commit" and status == "no_changes" and (
                    "push" not in git_actions or not row.get("commit_hash")):
                continue
            head = row.get("commit_hash")
            ensure(isinstance(head, str) and re.fullmatch("[0-9a-f]{40}", head), "须提供完整提交 SHA")
            if action == "push":
                ensure("commit" not in git_actions or row.get("commit_status") in succeeded, "提交未完成不能推送")
                expected = head if "commit" in git_actions else flight.get("push_targets", {}).get(name)
                ensure(row.get("pushed_head") == head and expected == head,
                       "推送 SHA 与已核实目标不一致")
                ensure(row.get("remote_branch") in (None, repo["development_branch"], "refs/heads/"+repo["development_branch"]),
                       "推送分支与设计不符")
                repo["pushed_head"] = head
                repo["retry_from"] = None
            if action == "push" or row.get("push_status") not in succeeded:
                ensure(local_head(repo) == head, "回执与本地 HEAD 不符")
            repo["commit_hash"] = head
        for k in ("remote", "remote_branch", "retry_from", "commit_message"):
            if row.get(k) is not None:
                repo[k] = row[k]
        if row.get("push_status") in ("failed", "blocked", "stopped"):
            if name in flight.get("push_targets", {}):
                repo["commit_hash"] = flight["push_targets"][name]
            if not repo.get("commit_hash") and repo.get("retry_from") == "push":
                repo["retry_from"] = None
    ensure(seen == scope or result["status"] != "completed", "未覆盖全部授权仓库")
    for name in scope - seen:
        for action in git_actions:
            blockers[action + "::" + name] = "未收到回执"
    for item in result.get("blockers") or []:
        ensure(isinstance(item, dict), "交付阻塞项须包含动作和对象")
        action = item.get("action") or item.get("retry_from")
        obj = item.get("object") if action in git_actions else "global"
        ensure(action in actions and (action not in git_actions or obj in scope), "交付阻塞项归属不符")
        blockers[action + "::" + obj] = sanitize_text(item.get("reason") or "blocked")
    if result["status"] == "partial":
        ensure(blockers, "部分交付必须说明尚未完成的动作")
    state["results"]["delivery"] = dict(status=result["status"], actions=actions,
        summary=sanitize_text(result.get("summary"), 500), blockers_count=len(blockers), invalidated=False)


def evaluate_delivery_completion(state, task_dir, plain_fn):
    delivery = state["delivery_state"]
    review = state["results"].get("review") or {}
    epoch = state["delivery_epoch"]
    sql_only = state["change_type"] == "sql_only"
    blockers = delivery["open_blockers"]
    if (state["in_flight"] or state["pending_verification"] or state["open_findings"]
            or review.get("review_passed") is not True or review.get("invalidated")
            or review.get("design_version") != state["design_version"]
            or review.get("delivery_epoch") != epoch or delivery.get("epoch") != epoch):
        state["status"] = "blocked"
        return "缺少有效评审或当前交付证据，请重新核实"
    repos = [r for r in state["repo_state"].values() if r.get("changed") is True]
    pending = not sql_only and (not repos or any(
        r.get("delivery_epoch") != epoch or r.get("push_status") not in ("completed", "no_changes")
        or not r.get("pushed_head") or r["pushed_head"] != r.get("commit_hash") for r in repos))
    if pending or any(k.startswith(("commit::", "push::")) for k in blockers):
        state.update(current_stage="WAITING_COMMIT", status="waiting_user")
        return "仍有未交付仓库，等待新的明确 Git 授权"
    state.update(current_stage="DELIVERY_RUNNING", status="blocked")
    if not sql_only:
        api_status = delivery.get("api_docs_status")
        if api_status not in ("completed", "not_applicable") or "api_docs::global" in blockers:
            return "仅恢复 api_docs 并重新 collect，不重复 Git"
        if not check_api_docs_alignment(state, api_status, for_completion=True):
            return "评审已确认前端接口变化，须补齐有效 api_docs 合并件后再完结"
        if api_status == "completed":
            path = plain_fn(plain_fn(task_dir / "04-delivery") / "接口文档.md")
            if not path.is_file() or sha256(path.read_bytes()).hexdigest() != (delivery.get("api_merge") or {}).get("output_sha256"):
                return "api_docs 合并件缺失或已变化，禁止自动覆盖"
    if blockers or delivery.get("collect_status") != "completed":
        return "需要补齐 collect 及未解决的交付项，不重复 Git"
    try:
        verify_design_confirmed_live(task_dir, state, plain_fn)
        for repo in repos:
            if local_head(repo) != repo["pushed_head"]:
                return "已交付仓库 HEAD 发生变化，请核实变更范围并重新评审"
        for report in review["reports"]:
            path = plain_fn(Path(report["report_path"]))
            ensure(report.get("passed") and report.get("sha256") == sha256(path.read_bytes()).hexdigest(),
                   "评审报告已失效")
    except (OSError, ValueError, StateError):
        return "仓库、设计、SQL 或报告缺失或已变更，请重新核实"
    state.update(current_stage="COMPLETED", status="completed")
    return "全部适用仓库及成果已交付"


def cmd_record(workspace_path, configured_root_fn, plain_fn):
    payload = read_stdin_json()
    ws_root, task_dir, state_path = resolve_task_dir(workspace_path, configured_root_fn, plain_fn)
    probe = load_state(state_path)
    with acquire_lock(ws_root, probe["requirement_id"], plain_fn):
        state = load_state(state_path)
        exec_id = payload.get("execution_id")
        replayed = check_transition(state, "record", exec_id, payload)
        if replayed is not None:
            return replayed
        log_repaired = maybe_auto_repair_log(task_dir, state, plain_fn)
        in_flight = state.get("in_flight")
        ensure(isinstance(in_flight, dict), "当前没有在途派发 in_flight，不能调用 record",
               code=2, error_code="PRECONDITION_FAILED")
        agent = payload.get("agent")
        ensure(agent == in_flight.get("agent") and exec_id == in_flight.get("execution_id"),
               f"归属不匹配：in_flight={in_flight.get('execution_id')}/{in_flight.get('agent')}，"
               f"收到={exec_id}/{agent}")
        result = payload.get("result")
        ensure(isinstance(result, dict), "result 必须是 JSON 对象")
        ensure(str(result.get("requirement_id") or "") == state["requirement_id"],
               f"返回 requirement_id 不匹配：{result.get('requirement_id')} != {state['requirement_id']}")

        rstatus = result.get("status")
        ensure(isinstance(agent, str) and agent in ROLE_STATUSES
               and isinstance(rstatus, str) and rstatus in ROLE_STATUSES[agent],
               f"{agent} 返回非法 status：{rstatus}")
        if agent == "devflow-requirement" and rstatus == "completed":
            for key in ("attachments", "open_questions", "read_limits"):
                ensure(isinstance(result.get(key), list), f"需求提取结果缺失或 {key} 不是数组")
            ensure(not result.get("requirement_title") or isinstance(result["requirement_title"], str),
                   "需求标题必须是字符串或 null")
        stage_from = state["current_stage"]
        session_action = _update_session(state, agent, payload.get("outer_task_id"))
        finalized = False
        extra = {}
        next_action = ""

        if agent == "devflow-requirement":
            if rstatus == "completed":
                doc = check_file_in_subdir(task_dir, result.get("document"), "01-requirement", plain_fn, "需求说明文档")
                state["artifacts"]["requirement_document"] = doc
                state["artifacts"]["attachments"] = result.get("attachments") or []
                if result.get("requirement_title"):
                    state["requirement_title"] = result["requirement_title"]
                cand_raw = result.get("candidate_features")
                candidates = _normalize_feature_entries(cand_raw, "candidate_features") if cand_raw is not None else []
                open_qs = result.get("open_questions") or []
                state["results"]["requirement"] = {
                    "execution_id": exec_id,
                    "status": rstatus,
                    "summary": sanitize_text(result.get("summary"), 500),
                    "document": doc,
                    "candidate_features": candidates,
                    "open_questions": open_qs,
                    "read_limits": result.get("read_limits") or [],
                    "invalidated": False,
                }
                req_pending = []
                next_rev_id = state["revision"] + 1
                for idx, oq in enumerate(open_qs, 1):
                    qtxt = oq.get("question") if isinstance(oq, dict) else (str(oq) if oq else "")
                    qtxt = sanitize_text(qtxt, 800)
                    if qtxt:
                        req_pending.append({
                            "id": f"rev{next_rev_id:02d}-RQ{idx}",
                            "question": qtxt,
                            "impact": sanitize_text(oq.get("impact") if isinstance(oq, dict) else "", 300),
                            "agent": "devflow-requirement",
                            "action": "scope_align",
                        })
                if req_pending and not (state.get("design_scope") or {}).get("aligned"):
                    state["pending_questions"] = req_pending
                if task_dir.name == f".pending-{state['requirement_id']}":
                    if sanitize_title(state["requirement_title"], required=False):
                        state["in_flight"] = None
                        prepare_rename(task_dir, state, state["requirement_title"], plain_fn, automatic=True)
                        task_dir = resume_rename(task_dir, state, plain_fn)
                        finalized = True
                        state_path = task_dir / STATE_FILE
                        state["status"] = "waiting_user" if not (state.get("design_scope") or {}).get("aligned") else "active"
                        next_action = "定名完成，展示候选功能点并向开发者确认设计范围"
                    else:
                        state["status"] = "waiting_user"
                        if TITLE_QUESTION not in state["pending_questions"]:
                            state["pending_questions"].append(TITLE_QUESTION)
                        next_action = "向开发者询问正式标题"
                else:
                    state["status"] = "waiting_user" if not (state.get("design_scope") or {}).get("aligned") else "active"
                    next_action = "需求提取完成，展示候选功能点并向开发者确认设计范围"
            else:
                state["status"] = rstatus if rstatus in ("blocked", "failed", "stopped") else "blocked"
                state["last_error"] = sanitize_text(result.get("reason") or result.get("summary"), 300)
                next_action = f"需求提取状态 {rstatus}，暂停汇报"

        elif agent == "devflow-design":
            if rstatus == "completed":
                ctype = result.get("change_type")
                ensure(ctype in ("code", "mixed", "sql_only"), f"无效 change_type：{ctype}")
                repos = result.get("repositories") or []
                sqls = result.get("sql_files") or []
                ensure(isinstance(repos, list) and isinstance(sqls, list), "repositories 和 sql_files 必须为数组")
                if ctype == "code":
                    ensure(len(repos) > 0 and len(sqls) == 0, "change_type=code 必须有仓库且无 SQL")
                elif ctype == "sql_only":
                    ensure(len(repos) == 0 and len(sqls) > 0, "change_type=sql_only 必须无仓库且有 SQL")
                else:
                    ensure(len(repos) > 0 and len(sqls) > 0, "change_type=mixed 必须同时包含仓库与 SQL")
                dscope = state.get("design_scope") or {}
                if dscope.get("aligned") and not dscope.get("legacy_exempt"):
                    allowed_map = {r["name"]: _norm_repo_path(r["path"]) for r in dscope.get("change_repos") or []}
                    seen_repo_paths = set()
                    for r in repos:
                        rname = r.get("name") if isinstance(r, dict) else None
                        rnorm = _norm_repo_path(r.get("path") or "") if isinstance(r, dict) else ""
                        ensure(isinstance(r, dict) and rname in allowed_map and rnorm == allowed_map[rname],
                               f"设计仓库名称或路径与已确认的 design_scope.change_repos 不一致：{rname}",
                               code=2, error_code="PRECONDITION_FAILED")
                        ensure(rnorm not in seen_repo_paths, f"多个设计仓库共用同一路径：{rname}",
                               code=2, error_code="PRECONDITION_FAILED")
                        seen_repo_paths.add(rnorm)
                doc = check_file_in_subdir(task_dir, result.get("document"), "02-design", plain_fn, "设计文档")
                checked_sqls = [check_file_in_subdir(task_dir, s, "02-design", plain_fn, "设计 SQL") for s in sqls]
                snap_files = compute_design_snapshot(task_dir, checked_sqls, plain_fn)
                state["change_type"] = ctype
                state["design_version"] += 1
                state["artifacts"]["design_document"] = doc
                state["artifacts"]["sql_files"] = checked_sqls
                state["design_snapshot"] = {
                    "files": snap_files,
                    "repositories": repos,
                    "sql_files": checked_sqls,
                    "captured_at": now_iso(),
                }
                if state["confirmations"].get("design"):
                    state["confirmations"]["design"]["valid"] = False
                for key in ("development", "review", "delivery"):
                    if key in state["results"]:
                        state["results"][key]["invalidated"] = True
                state["repo_state"] = {}
                for r in repos:
                    name = r.get("name")
                    ensure(name not in state["repo_state"], "设计仓库名称重复")
                    ensure(bool(name) and r.get("path") and r.get("development_branch"),
                           f"设计仓库项缺少必要字段：{r}")
                    existing = state["repo_state"].get(name, {})
                    existing.update({
                        "name": name,
                        "path": r["path"],
                        "base_branch": r.get("base_branch") or "origin/master",
                        "development_branch": r["development_branch"],
                    })
                    state["repo_state"][name] = existing
                reset_delivery(state, set(state["repo_state"]))
                des_impact = result.get("api_contract_impact") or "unknown"
                ensure(des_impact in ("changed", "unchanged", "unknown"), f"无效 api_contract_impact：{des_impact}")
                state["results"]["design"] = {
                    "status": rstatus,
                    "summary": sanitize_text(result.get("summary"), 500),
                    "change_type": ctype,
                    "design_version": state["design_version"],
                    "api_contract_impact": des_impact,
                    "api_contract_reason": sanitize_text(result.get("api_contract_reason"), 300),
                    "invalidated": False,
                }
                state["current_stage"] = "DESIGN_CONFIRMING"
                state["status"] = "waiting_user"
                extra["design_version"] = state["design_version"]
                extra["snapshot_files"] = snap_files
                next_action = "向开发者展示设计摘要、设计文档与 SQL 路径，等待明确核查确认"
            elif rstatus == "waiting_user":
                state["pending_questions"] = build_pending_questions(
                    result, state["revision"] + 1, agent, in_flight.get("action") or "design"
                )
                state["status"] = "waiting_user"
                next_action = "向开发者转问设计待确认问题"
            else:
                state["status"] = rstatus if rstatus in ("blocked", "failed", "stopped") else "blocked"
                state["last_error"] = sanitize_text(result.get("reason") or result.get("summary"), 300)
                next_action = f"设计阶段状态 {rstatus}，暂停汇报"

        elif agent == "devflow-development":
            if state["results"].get("review", {}).get("review_passed") and not in_flight.get("skip_re_review"):
                state["results"]["review"]["invalidated"] = True
            ready = result.get("ready_for_review", False)
            ensure(isinstance(ready, bool), "ready_for_review 必须为布尔值")
            ensure(ready == (rstatus == "completed"), "开发 completed 与 ready_for_review=true 必须一致")
            repos = result.get("repositories", [])
            ensure(isinstance(repos, list), "开发 repositories 必须为数组")
            targets = {r["name"]: r for r in state["design_snapshot"]["repositories"]}
            reported = set()
            for r in repos:
                ensure(isinstance(r, dict), "开发仓库项必须为对象")
                name = r.get("name")
                ensure(isinstance(name, str) and name in targets and name not in reported,
                       f"仓库不在设计范围内或重复：{name}")
                reported.add(name)
                for flag in ("changed", "changed_this_round"):
                    ensure(isinstance(r.get(flag), bool) or (not ready and r.get(flag) is None),
                           f"{name} 的 {flag} 必须为布尔值")
                if ready:
                    ensure(isinstance(r.get("path"), str) and Path(r["path"]) == Path(targets[name]["path"])
                           and r.get("development_branch") == targets[name]["development_branch"],
                           f"{name} 回执路径或开发分支与设计不符")
                ensure(name in state["repo_state"], f"缺少设计仓库状态：{name}")
                cur = state["repo_state"][name]
                if in_flight.get("scope") and name not in in_flight["scope"]:
                    ensure(not r.get("changed_this_round") and r.get("changed") == cur.get("changed"),
                           "不得改变本次开发范围以外的仓库或其变更标识")
                if r.get("changed_this_round") is True:
                    clear_git(cur)
                    if not in_flight.get("skip_re_review"):
                        for old in state["results"].get("review", {}).get("reports", []):
                            if old.get("repository_name") == name:
                                old["invalidated"] = True
                cur["dev_status"] = r.get("status")
                cur["current_branch"] = r.get("current_branch")
                cur["changed"] = r.get("changed")
                cur["changed_this_round"] = r.get("changed_this_round")
                is_tweak = in_flight.get("action") == "tweak"
                new_val = r.get("validation")
                if is_tweak and isinstance(cur.get("validation"), dict):
                    merged_val = dict(new_val) if isinstance(new_val, dict) else {}
                    for vkey in ("compilation", "unit_test"):
                        if vkey not in merged_val and isinstance(cur["validation"].get(vkey), dict):
                            merged_val[vkey] = {**cur["validation"][vkey], "inherited_from": "previous_dev"}
                    cur["validation"] = merged_val
                else:
                    cur["validation"] = new_val
                new_sr = r.get("self_review")
                if is_tweak and isinstance(cur.get("self_review"), dict):
                    merged_sr = dict(new_sr) if isinstance(new_sr, dict) else {}
                    for skey in ("requirement_coverage", "design_consistency", "code_quality", "security"):
                        if skey not in merged_sr and isinstance(cur["self_review"].get(skey), dict):
                            merged_sr[skey] = {**cur["self_review"][skey], "inherited_from": "previous_dev"}
                    cur["self_review"] = merged_sr
                else:
                    cur["self_review"] = new_sr
                cur["dev_blockers"] = r.get("blockers")
            if ready:
                differences = result.get("design_differences", [])
                ensure(isinstance(differences, list) and all(
                    isinstance(d, dict) and isinstance(d.get("description"), str)
                    and d["description"].strip() and d.get("resolved") is True for d in differences
                ), "设计差异未解决或格式不正确，不能进入评审")
                ensure(len(reported) == len(state["design_snapshot"]["repositories"]),
                       "开发结果必须逐一覆盖全部设计仓库")
                verify_development_ready(state)
            state["results"]["development"] = {
                "status": rstatus,
                "summary": sanitize_text(result.get("summary"), 500),
                "ready_for_review": ready,
                "invalidated": False,
            }
            skip_rev = in_flight.get("skip_re_review")
            if rstatus == "completed" and ready:
                if skip_rev and state["results"].get("review") and state["results"]["review"].get("review_passed") is True:
                    state["results"]["review"]["delivery_epoch"] = state["delivery_epoch"]
                    state["results"]["review"]["re_review_skipped"] = {
                        "authorized": True,
                        "instruction": skip_rev.get("instruction"),
                        "scope": skip_rev.get("scope") or [],
                        "at": now_iso(),
                    }
                    state["status"] = "waiting_user"
                    next_action = "开发微调已完成（已按开发者明确授权跳过复评），请核对本地代码无误后进入交付"
                else:
                    state["status"] = "active"
                    next_action = "开发就绪，派发 devflow-code-review 独立评审"
            else:
                if skip_rev and state["results"].get("review"):
                    state["results"]["review"]["review_passed"] = False
                    state["results"]["review"]["invalidated"] = True
                    for old in state["results"]["review"].get("reports", []):
                        if old.get("repository_name") in set(skip_rev.get("scope") or []):
                            old["invalidated"] = True
                if rstatus == "skipped":
                    state["status"] = "blocked"
                    state["last_error"] = "开发角色返回 skipped，请核实设计类型与派发路由"
                    next_action = state["last_error"]
                elif rstatus == "design_revision_required":
                    state["status"] = "waiting_user"
                    state["last_error"] = sanitize_text(result.get("reason") or result.get("summary"), 300)
                    next_action = "需修订设计，退回 devflow-design 并重新核查"
                elif rstatus == "waiting_user":
                    state["pending_questions"] = build_pending_questions(
                        result, state["revision"] + 1, agent, in_flight.get("action") or "implement"
                    )
                    state["status"] = "waiting_user"
                    next_action = "向开发者转问开发问题或编译授权"
                else:
                    state["status"] = rstatus if rstatus in ("blocked", "failed", "stopped") else "blocked"
                    state["last_error"] = sanitize_text(result.get("reason") or result.get("summary"), 300)
                    next_action = f"开发状态 {rstatus}，保留已完成仓库进度并汇报"

        elif agent == "devflow-code-review":
            reports = result.get("reports") or []
            findings = result.get("findings") or []
            ensure(isinstance(reports, list) and isinstance(findings, list)
                   and all(isinstance(f, dict) for f in findings), "评审报告、问题必须为对象数组")
            verified_reports = []
            partial = rstatus in ("failed", "blocked", "stopped", "waiting_user")
            blockers = result.get("blockers", [])
            ensure(isinstance(blockers, list), "评审 blockers 必须为数组")
            review_blockers = blockers.copy()
            for rep in reports:
                ensure(isinstance(rep, dict), "评审报告项必须为对象")
                raw = rep.get("report_path")
                if raw:
                    ensure(isinstance(raw, str) and Path(raw).parent == task_dir / "03-review"
                           and Path(raw).suffix.lower() == ".html", "报告须为本任务 03-review 下的 HTML")
                    plain_fn(task_dir / "03-review")
                    plain_fn(Path(raw))
                if partial and (raw in (None, "") or (raw and (not Path(raw).is_file() or not Path(raw).stat().st_size))):
                    review_blockers.append({"type": rep.get("type"), "repository_name": rep.get("repository_name"),
                                            "reason": "未生成有效报告"})
                    continue
                rp = check_file_in_subdir(task_dir, raw, "03-review", plain_fn, "评审 HTML 报告")
                entry = verified_report(state, rep, Path(rp), plain_fn)
                verified_reports.append(entry)
            passed = result.get("review_passed") is True
            if passed:
                ensure(rstatus == "completed", "仅 status=completed 时允许 review_passed=true")
                ensure(not result.get("blockers"), "存在未解决的评审阻塞项，不能通过")
                ensure(len(verified_reports) >= 1, "评审通过必须至少包含 1 份有效 HTML 报告")
                ensure(all(r["passed"] for r in verified_reports), "存在未通过的单项报告")
                has_blocking = any(
                    f.get("severity") in ("Blocker", "Major") and f.get("state") in ("new", "unresolved")
                    for f in findings
                )
                ensure(not has_blocking and not any(f.get("state") == "needs_decision" for f in findings),
                       "存在阻塞或待决定问题，禁止标记 review_passed=true")
                check_review_coverage(state, verified_reports)

            hit_limit = update_findings(state, findings, verified_reports, passed, rstatus)

            existing_paths = set(state["artifacts"]["review_reports"])
            for r in verified_reports:
                if r["report_path"] not in existing_paths:
                    state["artifacts"]["review_reports"].append(r["report_path"])
                    existing_paths.add(r["report_path"])
            agg_impact, unknown_api_repos = aggregate_api_contract_impact(verified_reports)
            if agg_impact == "changed" and state["delivery_state"].get("api_docs_status") == "not_applicable":
                state["delivery_state"]["api_docs_status"] = "not_requested"
                state["delivery_state"]["collect_status"] = "not_requested"
            state["results"]["review"] = {
                "status": rstatus,
                "summary": sanitize_text(result.get("summary"), 500),
                "review_passed": passed,
                "design_version": state["design_version"],
                "delivery_epoch": state["delivery_epoch"],
                "reports": verified_reports,
                "api_contract_impact": agg_impact,
                "unknown_api_repos": unknown_api_repos,
                "review_blockers": review_blockers,
                "findings_count": len(findings),
                "invalidated": False,
            }
            extra["rework_limit_reached"] = sorted(hit_limit)
            if passed:
                if state["change_type"] == "sql_only":
                    state["status"] = "active"
                    next_action = "SQL 评审通过，自动派发 devflow-delivery 执行汇总交付"
                else:
                    state["status"] = "waiting_user"
                    next_action = "评审通过，等待开发者核对本地代码；如需调整直派开发，确认代码无误后自动进入交付流程"
            elif rstatus == "design_revision_required" and not hit_limit:
                state["status"] = "waiting_user"
                next_action = "评审指出设计或 SQL 问题，立即退回 devflow-design 修订并重新核查"
            elif hit_limit or rstatus == "waiting_user":
                state["status"] = "waiting_user"
                if result.get("questions") or result.get("question"):
                    state["pending_questions"] = build_pending_questions(
                        result, state["revision"] + 1, agent, in_flight.get("action") or "review"
                    )
                next_action = "已达同根因两轮返工上限或需人工决定，停止自动返工并转问开发者"
            elif rstatus == "changes_requested":
                state["status"] = "active"
                next_action = "评审要求代码返工，续派 devflow-development 修复"
            else:
                state["status"] = rstatus if rstatus in ("blocked", "failed", "stopped") else "blocked"
                state["last_error"] = sanitize_text(result.get("reason") or result.get("summary"), 300)
                next_action = f"评审状态 {rstatus}，保留现场并汇报"

        elif agent == "devflow-delivery":
            record_delivery(state, result, task_dir, plain_fn)
            state["in_flight"] = None
            has_doc_question = bool(
                (result.get("question") or (isinstance(result.get("questions"), list) and result.get("questions")))
                and result.get("api_docs_status") in ("blocked", "failed")
            )
            if rstatus == "waiting_user" or (rstatus == "partial" and has_doc_question):
                pending_action = "api_docs" if "api_docs" in (in_flight.get("actions") or []) else (in_flight.get("actions") or ["delivery"])[0]
                state["pending_questions"] = build_pending_questions(
                    result, state["revision"] + 1, agent, pending_action
                )
                state.update(current_stage="DELIVERY_RUNNING", status="waiting_user")
                state["last_error"] = sanitize_text(result.get("reason") or result.get("summary"), 300)
                next_action = f"交付等待开发者答复，完成后仅恢复 {pending_action} 动作，不重复已成功的 Git 操作"
            else:
                next_action = evaluate_delivery_completion(state, task_dir, plain_fn)
                if rstatus in ("failed", "blocked", "stopped"):
                    state.update(current_stage="DELIVERY_RUNNING", status=rstatus)
                    state["last_error"] = sanitize_text(result.get("reason") or result.get("summary"), 300)

        if agent in ("devflow-development", "devflow-design") and rstatus == "completed":
            for key in in_flight.get("repair_targets", []):
                issue = state["open_findings"][key]
                if agent == "devflow-design" or state["repo_state"][issue["scope"]]["changed_this_round"]:
                    issue["repair_execution_id"] = exec_id
        state["in_flight"] = None
        response = {
            "ok": True,
            "changed": True,
            "workspace": state["workspace"],
            "current_stage": state["current_stage"],
            "status": state["status"],
            "session_action": session_action,
            "finalized": finalized,
            "next_action": next_action,
            "log_repaired": log_repaired,
            **extra,
        }
        commit_state(
            task_dir, state_path, state,
            stage_from=stage_from, event=f"record:{agent}:{rstatus}",
            reason=result.get("summary") or result.get("reason") or rstatus,
            scope=in_flight.get("scope") or [], next_action=next_action,
            idem_key=exec_id, idem_payload=payload,
            response=response, plain_fn=plain_fn,
        )
        return response


def abort_in_flight(state, payload):
    flight = state.get("in_flight")
    ensure(flight and flight["execution_id"] == payload.get("execution_id"), "在途执行归属不符")
    ensure(payload.get("session_closed") is True and isinstance(payload.get("reason"), str)
           and payload["reason"].strip(), "须确认原会话已关闭或从未启动，并说明中断原因")
    agent = flight["agent"]
    eid = flight["execution_id"]
    state["aborted_executions"].append(eid)
    stages = ["requirement", "design", "development", "review", "delivery"]
    index = stages.index("review" if agent == "devflow-code-review" else agent.removeprefix("devflow-"))
    for key in stages[index:]:
        if key in state["results"]:
            state["results"][key]["invalidated"] = True
    if index <= 1 and state["confirmations"].get("design"):
        state["confirmations"]["design"]["valid"] = False
    state["agent_sessions"].pop(agent, None)
    state["in_flight"] = None
    state["active_agent"] = None
    state["status"] = "blocked"
    state["pending_verification"] = {
        "execution_id": eid, "agent": agent, "scope": flight.get("scope") or [],
        "actions": flight.get("actions") or [flight.get("action") or "run"],
        "reason": sanitize_text(payload["reason"]), "design_version": state["design_version"],
    }
    return "旧派发与授权已撤销，请独立调用 verify_pending 核实现场"


def query_repo(repo, push, deadline):
    """只查当前设计仓库；命令、目录和远端均不取自恢复事件。"""
    path = Path(repo["path"])
    branch = repo["development_branch"]
    if not path.is_absolute() or not path.is_dir() or path.is_symlink():
        return {"unverified": "仓库目录不可用或为链接"}
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
           "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes",
           "GIT_ASKPASS": "", "GCM_INTERACTIVE": "Never"}

    def git(*args):
        remaining = deadline - time.monotonic()
        ensure(remaining > 0, "核实已超时")
        proc = subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
                              cwd=path, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=remaining, encoding="utf-8", errors="replace")
        # --verify --quiet 对不存在的引用返回 1；其余命令错误仍按查询失败处理。
        if args == ("rev-parse", "--verify", "--quiet", "HEAD") and proc.returncode == 1:
            return ""
        ensure(proc.returncode == 0, "Git 查询失败，请检查仓库、网络与只读权限")
        return proc.stdout.strip()

    # 查询失败才可重查。已经查明的不符不能靠重查修复，尤其是开发尚未建分支时。
    if Path(git("rev-parse", "--show-toplevel")).resolve() != path.resolve():
        return {"unverified": "仓库根目录与设计不符"}
    head = git("rev-parse", "--verify", "--quiet", "HEAD")
    if not re.fullmatch("[0-9a-f]{40}", head):
        return {"unverified": "本地 HEAD 不存在或无效"}
    current = git("rev-parse", "--abbrev-ref", "HEAD")
    if current != branch or current == "HEAD":
        return {"unverified": "当前分支与设计不一致或 HEAD 已分离", "current_branch": current}
    result = {"local_head": head, "dirty": bool(git("status", "--porcelain=v1", "--untracked-files=normal"))}
    git_dir = path / ".git"
    if git_dir.is_file():
        try:
            first = git_dir.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
            if first.lower().startswith("gitdir:"):
                raw_gd = first.split(":", 1)[1].strip()
                git_dir = Path(raw_gd) if Path(raw_gd).is_absolute() else (path / raw_gd)
        except (OSError, IndexError):
            git_dir = path / ".git"
    if git_dir.is_dir():
        if any((git_dir / name).exists() for name in ("index.lock", "HEAD.lock")):
            result["git_lock_present"] = True
        if any((git_dir / name).exists() for name in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD")):
            result["has_conflict_state"] = True
    if push:
        remote = repo.get("remote")
        ref = "refs/heads/" + branch
        if not (isinstance(remote, str) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", remote)
                and repo.get("remote_branch") in (None, branch, ref)):
            return {**result, "unverified": "原推送目标缺失或分支不一致，不查询猜测的远端"}
        fetch_url = git("remote", "get-url", "--all", remote)
        push_url = git("remote", "get-url", "--push", "--all", remote)
        if not push_url or "\n" in push_url or fetch_url != push_url:
            return {**result, "unverified": "远端读写地址不同或不唯一，不能认领送达"}
        row = git("ls-remote", "--heads", "--refs", "--", remote, ref)
        fields = row.split()
        if row and not (len(fields) == 2 and fields[1] == ref and re.fullmatch("[0-9a-f]{40}", fields[0])):
            return {**result, "unverified": "远端返回未能唯一对应目标分支"}
        result["remote_head"] = fields[0] if fields else None
        latest = git("rev-parse", "--verify", "--quiet", "HEAD")
        if not latest:
            return {**result, "unverified": "核实期间本地 HEAD 消失"}
        current = git("rev-parse", "--abbrev-ref", "HEAD")
        if latest != head or current != branch:
            return {**result, "unverified": "核实期间本地分支或 HEAD 改变",
                    "current_branch": current, "current_head": latest}
    return result


def inspect_interrupted(task_dir, state, plain_fn):
    pending = state["pending_verification"]
    agent, actions = pending["agent"], pending["actions"]
    evidence = {}
    folder = {"devflow-requirement": "01-requirement", "devflow-design": "02-design",
              "devflow-code-review": "03-review", "devflow-delivery": "04-delivery"}.get(agent)
    if folder:
        directory = plain_fn(task_dir / folder)
        # 仅记录现场，不能用文件存在推断阶段通过。
        evidence["files"] = {p.name: sha256(p.read_bytes()).hexdigest()
                             for p in directory.iterdir() if plain_fn(p).is_file()
                             and p.suffix.lower() in (".md", ".sql", ".html")} if directory.is_dir() else {}
    is_git = agent == "devflow-delivery" and bool(set(actions) & {"commit", "push"})
    if not is_git and agent != "devflow-development":
        return evidence
    targets = {r["name"]: r for r in (state.get("design_snapshot") or {}).get("repositories", [])}
    scope = pending["scope"] or ([] if is_git else list(targets))
    if not (isinstance(scope, list) and scope and all(isinstance(n, str) and n in targets for n in scope)
            and len(scope) == len(set(scope))):
        return {**evidence, "unverified": "原仓库范围缺失或与设计不一致，不能推断"}
    deadline = time.monotonic() + 28
    if os.environ.get("DEVFLOW_TOOL_DEADLINE_MS"):
        deadline = min(deadline, time.monotonic() + int(os.environ["DEVFLOW_TOOL_DEADLINE_MS"])/1000 - time.time() - 1)
    evidence["repositories"] = {}
    for name in scope:
        repo = state["repo_state"].get(name, {})
        try:
            if not all(repo.get(k) == targets[name][k] for k in ("path", "development_branch")):
                evidence["repositories"][name] = {"unverified": "原仓库与当前设计不符"}
                continue
            evidence["repositories"][name] = query_repo(repo, is_git and "push" in actions, deadline)
        except (OSError, subprocess.TimeoutExpired, StateError) as exc:
            evidence["repositories"][name] = {"error": str(exc) if isinstance(exc, StateError) else "Git 查询超时或不可用"}
    return evidence


def finish_verification(state, evidence):
    pending = state["pending_verification"]
    retry, uncertain = [], [evidence["unverified"]] if "unverified" in evidence else []
    for name, observed in evidence.get("repositories", {}).items():
        if observed.get("error"):
            retry.append(name)
            continue
        if observed.get("unverified"):
            uncertain.append(name)
            continue
        if pending["agent"] != "devflow-delivery":
            if pending["agent"] == "devflow-development" and (
                observed.get("git_lock_present") or observed.get("has_conflict_state")
            ):
                observed["result"] = "仓库存在 Git 锁文件或未完成合并/变基状态，禁止自动恢复写入"
                uncertain.append(name)
            continue
        repo = state["repo_state"][name]
        target = repo.get("commit_hash")
        if not target or observed["local_head"] != target or observed["dirty"] or "commit" in pending["actions"]:
            observed["result"] = "目标缺失、HEAD 漂移或有额外改动，不认领、不重试"
            uncertain.append(name)
        elif "push" in pending["actions"]:
            if observed["remote_head"] == target:
                repo.update(push_status="completed", pushed_head=target, retry_from=None)
                state["delivery_state"]["open_blockers"].pop("push::" + name, None)
                observed["result"] = "原提交已送达"
            else:
                repo.update(push_status="not_requested", pushed_head=None, retry_from="push")
                observed["result"] = "远端不同，须重新授权并核对后才能推送"
                uncertain.append(name)
    previous = state.get("last_verification") or {}
    if previous.get("execution_id") == pending["execution_id"] and "repositories" in evidence:
        evidence["repositories"] = {**previous.get("repositories", {}), **evidence["repositories"]}
    state["last_verification"] = {"execution_id": pending["execution_id"], **evidence}
    if retry:
        pending["scope"] = retry
        pending["unverified"] = list(dict.fromkeys(pending.get("unverified", []) + uncertain))
        state["status"] = "blocked"
        return "查询未完成，保留待核实状态，可重新 verify_pending：" + "、".join(retry)
    uncertain.extend(pending.get("unverified", []))
    state["pending_verification"] = None
    state["status"] = "waiting_user" if uncertain else "active"
    if uncertain:
        return "原授权失效，不认领未知提交或自动重试，请核对现场后给出新指令：" + "、".join(uncertain)
    return "已核实现场，未推断阶段成功；只继续未完成项，Git 写入需新授权"


def cmd_user_event(workspace_path, configured_root_fn, plain_fn, *, before_query=None):
    payload = read_stdin_json()
    ws_root, task_dir, state_path = resolve_task_dir(workspace_path, configured_root_fn, plain_fn)
    probe = load_state(state_path)
    kind = payload.get("type")
    if kind == "verify_pending":
        ensure(set(payload) <= {"type", "execution_id", "expected_revision", "idempotency_key"},
               "核实事件不接受命令、路径或外部结论")
        with acquire_lock(ws_root, probe["requirement_id"], plain_fn):
            snapshot = load_state(state_path)
            replay = check_transition(snapshot, "user", payload.get("idempotency_key"), payload)
            if replay is not None:
                return replay
            pending = snapshot["pending_verification"]
            ensure(pending and pending["execution_id"] == payload.get("execution_id")
                   and pending["design_version"] == snapshot["design_version"], "无对应待核实执行")
        if before_query:
            before_query()
        evidence = inspect_interrupted(task_dir, snapshot, plain_fn)
    with acquire_lock(ws_root, probe["requirement_id"], plain_fn):
        state = load_state(state_path)
        replayed = check_transition(state, "user", payload.get("idempotency_key"), payload)
        if replayed is not None:
            return replayed
        log_repaired = maybe_auto_repair_log(task_dir, state, plain_fn)
        stage_from = state["current_stage"]
        finalized = kind in ("set_requirement_title", "resume_rename")
        if kind == "verify_pending":
            ensure(state == snapshot, "核实期间任务或归属已变化", code=3, error_code="REVISION_CONFLICT")
            note = finish_verification(state, evidence)
            if (state["status"] == "active" and snapshot["pending_verification"]["agent"] == "devflow-delivery"
                    and "push" in snapshot["pending_verification"]["actions"]
                    and (state["results"].get("review") or {}).get("review_passed") is True
                    and state["delivery_state"].get("epoch") == state["delivery_epoch"]):
                note = evaluate_delivery_completion(state, task_dir, plain_fn)
        elif kind == "abort_in_flight":
            note = abort_in_flight(state, payload)
        elif finalized:
            req = state["results"].get("requirement") or {}
            ensure(not state["in_flight"] and req.get("status") == "completed" and not req.get("invalidated"),
                   "必须已完成有效提取且无在途任务")
            ensure(not any(k in payload for k in ("source", "target", "workspace")), "不能指定定名路径")
            if kind == "set_requirement_title":
                check_file_in_subdir(task_dir, state["artifacts"]["requirement_document"],
                                     "01-requirement", plain_fn, "需求说明文档")
                prepare_rename(task_dir, state, payload.get("title"), plain_fn)
            task_dir = resume_rename(task_dir, state, plain_fn)
            state_path = task_dir / STATE_FILE
            note = "已完成定名，按当前阶段继续"
        else:
            note = apply_user_event(task_dir, state, payload, plain_fn)
        next_action = note if kind in ("abort_in_flight", "verify_pending") else payload.get("next_action") or note
        response = {
            "finalized": finalized,
            "pending_verification": state["pending_verification"],
            "verification": state.get("last_verification") if kind == "verify_pending" else None,
            "ok": True,
            "changed": True,
            "workspace": state["workspace"],
            "current_stage": state["current_stage"],
            "status": state["status"],
            "log_repaired": log_repaired,
            "next_action": next_action,
        }
        commit_state(
            task_dir, state_path, state,
            stage_from=stage_from, event=f"user:{payload.get('type')}", reason=note,
            scope=[state["requirement_id"]], next_action=next_action,
            idem_key=payload.get("idempotency_key"), idem_payload=payload,
            response=response, plain_fn=plain_fn,
        )
        return response


def cmd_repair_log(workspace_path, configured_root_fn, plain_fn):
    ws_root, task_dir, state_path = resolve_task_dir(workspace_path, configured_root_fn, plain_fn)
    probe = load_state(state_path)
    with acquire_lock(ws_root, probe["requirement_id"], plain_fn):
        state = load_state(state_path)
        repaired = maybe_auto_repair_log(task_dir, state, plain_fn)
        return {
            "ok": True,
            "changed": repaired,
            "repaired": repaired,
            "revision": state["revision"],
            "workspace": state["workspace"],
            "time": now_iso(),
        }
