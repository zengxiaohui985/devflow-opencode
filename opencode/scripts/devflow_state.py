"""DevFlow 确定性状态机：单入口原子维护 task.json 与 logs/flow-log.md。"""
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

SCHEMA_VERSION = 2
STATE_FILE = "task.json"
LEGACY_STATE_FILE = "task.yaml"
LOG_REL = Path("logs") / "flow-log.md"
ALLOWED_AGENTS = {
    "devflow-requirement",
    "devflow-design",
    "devflow-development",
    "devflow-code-review",
    "devflow-delivery",
}
STAGE_FOR_AGENT = {
    "devflow-requirement": "REQUIREMENT_RUNNING",
    "devflow-design": "DESIGN_RUNNING",
    "devflow-development": "DEVELOPMENT_RUNNING",
    "devflow-code-review": "REVIEW_RUNNING",
    "devflow-delivery": "DELIVERY_RUNNING",
}
SENSITIVE_RE = re.compile(
    r"(?i)(token|password|passwd|secret|authorization|bearer|cookie|api[_-]?key)\s*[:=]\s*\S+"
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


def sanitize_text(value, limit=240):
    if value is None:
        return ""
    text = " ".join(str(value).split())
    text = SENSITIVE_RE.sub(r"\1=[REDACTED]", text)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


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
    ensure(re.fullmatch(r"[0-9]+|local-[0-9]{8}-[0-9]{6}", str(task_id or "")),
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
    ensure(root.is_absolute() and root.is_dir(), "必须指定已有任务目录绝对路径")
    root = root.resolve(strict=True)
    ws_root = configured_root_fn()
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
    ensure(isinstance(data.get("revision"), int) and data["revision"] >= 1,
           "task.json 缺少合法 revision", code=5, error_code="STATE_LOG_CONFLICT")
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
        if obj == old_prefix:
            return new_prefix
        if obj.startswith(old_prefix + os.sep) or obj.startswith(old_prefix + "/"):
            return new_prefix + obj[len(old_prefix):]
        return obj
    if isinstance(obj, list):
        return [rewrite_paths(x, old_prefix, new_prefix) for x in obj]
    if isinstance(obj, dict):
        return {k: rewrite_paths(v, old_prefix, new_prefix) for k, v in obj.items()}
    return obj


def sanitize_title(title):
    label = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", str(title or "")).strip().rstrip(" .")
    ensure(label and label.strip("- ."), "标题清理后为空，无法作为目录名")
    return label


def check_idempotency(state, key, payload):
    if not key:
        return None
    last = state.get("last_idempotency")
    if not isinstance(last, dict) or last.get("key") != key:
        return None
    digest = payload_digest(payload)
    if last.get("payload_hash") != digest:
        raise StateError(f"幂等键 {key} 重复但请求内容不一致", code=2, error_code="VALIDATION_ERROR")
    resp = dict(last.get("response") or {})
    resp["changed"] = False
    resp["replayed"] = True
    return resp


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
    if idem_key and response is not None:
        state["last_idempotency"] = {
            "key": idem_key,
            "payload_hash": payload_digest(idem_payload),
            "response": dict(response),
        }
    atomic_write_json(state_path, state)
    append_log_line(task_dir, line, plain_fn)
    return ts


def apply_user_event(task_dir, state, uev, plain_fn):
    etype = uev.get("type")
    ts = now_iso()
    if etype == "confirm_design":
        ensure(state["current_stage"] == "DESIGN_CONFIRMING",
               f"当前阶段 {state['current_stage']} 不处于 DESIGN_CONFIRMING，不能确认设计")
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
            "instruction": instruction,
            "confirmed_at": ts,
        }
        return "设计核查确认通过"
    if etype == "answer":
        ans = sanitize_text(uev.get("answer"), 1000)
        ensure(bool(ans), "答复内容不能为空")
        q = sanitize_text(uev.get("question"), 500)
        state["answers"].append({"question": q, "answer": ans, "answered_at": ts})
        if state["pending_questions"]:
            state["pending_questions"] = state["pending_questions"][1:]
        return f"记录用户答复：{ans[:60]}"
    if etype in ("invalidate_design", "invalidate_requirement"):
        reason = sanitize_text(uev.get("reason") or uev.get("instruction"), 300)
        ensure(bool(reason), "失效操作必须说明原因")
        if state["confirmations"].get("design"):
            state["confirmations"]["design"]["valid"] = False
        for key in ("development", "review", "delivery"):
            if key in state["results"] and isinstance(state["results"][key], dict):
                state["results"][key]["invalidated"] = True
        if etype == "invalidate_requirement" and "design" in state["results"]:
            state["results"]["design"]["invalidated"] = True
        if etype == "invalidate_requirement" and "requirement" in state["results"]:
            state["results"]["requirement"]["invalidated"] = True
        return f"标记下游失效：{reason}"
    if etype == "pause":
        state["status"] = "waiting_user"
        return sanitize_text(uev.get("reason") or "暂停等待开发者指示", 200)
    if etype == "stop":
        state["status"] = "stopped"
        return sanitize_text(uev.get("reason") or "开发者要求停止当前流程", 200)
    raise StateError(f"不支持的 user_event 类型：{etype}")


def verify_design_confirmed_live(task_dir, state, plain_fn):
    conf = state.get("confirmations", {}).get("design")
    ensure(isinstance(conf, dict) and conf.get("confirmed") is True and conf.get("valid") is True,
           "当前设计尚未获得有效人工确认，禁止进入开发或评审", code=2, error_code="PRECONDITION_FAILED")
    snap = state.get("design_snapshot") or {}
    live = compute_design_snapshot(task_dir, snap.get("sql_files") or [], plain_fn)
    ensure(live == conf.get("snapshot_files"),
           "设计文档或 SQL 在确认后发生变化，原确认已失效，需重新核查",
           code=2, error_code="SNAPSHOT_MISMATCH")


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
            exec_id = f"exec-0001-{agent}"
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
        "side_effect_unknown": side_effect_unknown,
        "agent_sessions": {k: v.get("task_id") for k, v in state["agent_sessions"].items()},
        "artifacts": state["artifacts"],
        "repo_state": state["repo_state"],
        "delivery_state": state["delivery_state"],
        "rework_counts": state["rework_counts"],
        "pending_questions": state["pending_questions"],
        "requirement_context": {
            "open_questions": req.get("open_questions", []),
            "read_limits": req.get("read_limits", []),
            "answers": state.get("answers", []),
        } if req and not req.get("invalidated") else None,
        "current_review_reports": [r["report_path"] for r in review.get("reports", [])]
                                  if not review.get("invalidated") else [],
        "last_error": state["last_error"],
        "next_action": state["next_action"],
        "log_sync": log_sync,
        "time": now_iso(),
    }


def cmd_dispatch(workspace_path, configured_root_fn, plain_fn):
    payload = read_stdin_json()
    ws_root, task_dir, state_path = resolve_task_dir(workspace_path, configured_root_fn, plain_fn)
    probe = load_state(state_path)
    with acquire_lock(ws_root, probe["requirement_id"], plain_fn):
        state = load_state(state_path)
        replayed = check_idempotency(state, payload.get("idempotency_key"), payload)
        if replayed is not None:
            return replayed
        log_repaired = maybe_auto_repair_log(task_dir, state, plain_fn)
        expected = payload.get("expected_revision")
        ensure(expected == state["revision"],
               f"版本冲突：预期 {expected}，实际 {state['revision']}",
               code=3, error_code="REVISION_CONFLICT")
        if state.get("in_flight") and not payload.get("force_recover"):
            raise StateError("当前存在未关闭的在途派发 in_flight，请先核实或记录结果",
                             code=2, error_code="PRECONDITION_FAILED")
        agent = payload.get("agent")
        ensure(agent in ALLOWED_AGENTS, f"未知角色：{agent}")
        stage_from = state["current_stage"]
        notes = []
        if payload.get("user_event"):
            notes.append(apply_user_event(task_dir, state, payload["user_event"], plain_fn))
        actions = payload.get("actions") or ([payload["action"]] if payload.get("action") else [])
        scope = payload.get("scope") or []

        # 阶段前置门禁
        if agent == "devflow-development":
            verify_design_confirmed_live(task_dir, state, plain_fn)
            ensure(state["change_type"] in ("code", "mixed"),
                   f"当前 change_type={state['change_type']} 不允许派发开发角色",
                   code=2, error_code="PRECONDITION_FAILED")
        elif agent == "devflow-code-review":
            verify_design_confirmed_live(task_dir, state, plain_fn)
            if state["change_type"] in ("code", "mixed"):
                dev_res = state["results"].get("development") or {}
                ensure(dev_res.get("ready_for_review") is True and not dev_res.get("invalidated"),
                       "代码开发尚未全部就绪，禁止进入评审", code=2, error_code="PRECONDITION_FAILED")
        elif agent == "devflow-delivery":
            ensure(isinstance(actions, list) and actions, "派发交付角色必须显式指定 actions")
            ensure(set(actions) <= {"api_docs", "collect", "commit", "push"}, f"非法交付动作：{actions}")
            rev_res = state["results"].get("review") or {}
            ensure(rev_res.get("review_passed") is True and not rev_res.get("invalidated"),
                   "评审尚未有效通过，禁止进入交付", code=2, error_code="PRECONDITION_FAILED")
            git_actions = [a for a in actions if a in ("commit", "push")]
            if git_actions:
                ensure(state["change_type"] in ("code", "mixed"),
                       "纯 SQL 任务不允许执行 Git 交付动作", code=2, error_code="PRECONDITION_FAILED")
                auth = payload.get("authorization")
                ensure(isinstance(auth, dict) and sanitize_text(auth.get("instruction")),
                       "Git 提交或推送必须提供本轮开发者明确授权原文", code=2, error_code="PRECONDITION_FAILED")
                auth_actions = set(auth.get("actions") or [])
                ensure(set(git_actions) <= auth_actions,
                       f"本轮授权动作 {sorted(auth_actions)} 未覆盖请求的 {git_actions}",
                       code=2, error_code="PRECONDITION_FAILED")
                if git_actions == ["push"] and scope:
                    for repo_name in scope:
                        rs = state["repo_state"].get(repo_name) or {}
                        ensure(bool(rs.get("commit_hash")) or payload.get("allow_existing_head"),
                               f"仓库 {repo_name} 尚无已记录的 commit_hash，请先核实本地提交",
                               code=2, error_code="PRECONDITION_FAILED")

        next_rev = state["revision"] + 1
        exec_id = f"exec-{next_rev:04d}-{agent}"
        sess = state["agent_sessions"].get(agent)
        trusted_id = None
        if isinstance(sess, dict) and sess.get("requirement_id") == state["requirement_id"] and sess.get("workspace") == state["workspace"]:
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


def _finalize_pending_dir(task_dir, state, title, plain_fn):
    req_id = state["requirement_id"]
    if task_dir.name != f".pending-{req_id}" or not title:
        return task_dir, False
    allowed = {STATE_FILE, "logs", "01-requirement", ".DS_Store"}
    actual = {p.name for p in task_dir.iterdir() if not p.name.startswith(".task.json.")}
    ensure(actual <= allowed, f"临时目录含其他阶段或未知内容，停止定名：{sorted(actual - allowed)}")
    for item in task_dir.rglob("*"):
        plain_fn(item)
    label = sanitize_title(title)
    target = task_dir.with_name(f"{req_id}-{label}")
    ensure(not plain_fn(target).exists(), f"正式目录已存在，禁止覆盖：{target}")
    old_str = str(task_dir.resolve())
    task_dir.rename(target)
    new_str = str(target.resolve())
    for key in ("workspace", "agent_sessions", "artifacts", "results"):
        state[key] = rewrite_paths(state[key], old_str, new_str)
    return target, True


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
        if report["type"] == "code":
            ensure(not state["repo_state"][name].get("changed_this_round"),
                   f"本轮修改的仓库不得沿用旧报告：{name}")


def cmd_record(workspace_path, configured_root_fn, plain_fn):
    payload = read_stdin_json()
    ws_root, task_dir, state_path = resolve_task_dir(workspace_path, configured_root_fn, plain_fn)
    probe = load_state(state_path)
    with acquire_lock(ws_root, probe["requirement_id"], plain_fn):
        state = load_state(state_path)
        exec_id = payload.get("execution_id")
        replayed = check_idempotency(state, exec_id, payload)
        if replayed is not None:
            return replayed
        log_repaired = maybe_auto_repair_log(task_dir, state, plain_fn)
        expected = payload.get("expected_revision")
        ensure(expected == state["revision"],
               f"版本冲突：预期 {expected}，实际 {state['revision']}",
               code=3, error_code="REVISION_CONFLICT")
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
        ensure(isinstance(rstatus, str) and rstatus.strip(), "缺少角色返回的 status，禁止试写")
        if agent == "devflow-requirement":
            ensure(rstatus in ("completed", "blocked", "failed", "stopped"), "无效的需求提取状态")
            if rstatus == "completed":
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
                state["results"]["requirement"] = {
                    "status": rstatus,
                    "summary": sanitize_text(result.get("summary"), 500),
                    "document": doc,
                    "open_questions": result.get("open_questions") or [],
                    "read_limits": result.get("read_limits") or [],
                    "invalidated": False,
                }
                if task_dir.name == f".pending-{state['requirement_id']}":
                    if state["requirement_title"]:
                        task_dir, finalized = _finalize_pending_dir(task_dir, state, state["requirement_title"], plain_fn)
                        state_path = task_dir / STATE_FILE
                        state["status"] = "active"
                        next_action = "定名完成，自动派发 devflow-design"
                    else:
                        state["status"] = "waiting_user"
                        state["pending_questions"] = ["请提供本需求的正式标题以便为临时目录定名"]
                        next_action = "向开发者询问正式标题"
                else:
                    state["status"] = "active"
                    next_action = "需求提取完成，自动派发 devflow-design"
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
                for r in repos:
                    name = r.get("name")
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
                state["results"]["design"] = {
                    "status": rstatus,
                    "summary": sanitize_text(result.get("summary"), 500),
                    "change_type": ctype,
                    "design_version": state["design_version"],
                    "invalidated": False,
                }
                state["current_stage"] = "DESIGN_CONFIRMING"
                state["status"] = "waiting_user"
                extra["design_version"] = state["design_version"]
                extra["snapshot_files"] = snap_files
                next_action = "向开发者展示设计摘要、设计文档与 SQL 路径，等待明确核查确认"
            elif rstatus == "waiting_user":
                q = sanitize_text(result.get("question"), 500)
                ensure(bool(q), "waiting_user 必须提供 question")
                state["pending_questions"] = [q]
                state["status"] = "waiting_user"
                next_action = "向开发者转问单个设计问题"
            else:
                state["status"] = rstatus if rstatus in ("blocked", "failed", "stopped") else "blocked"
                state["last_error"] = sanitize_text(result.get("reason") or result.get("summary"), 300)
                next_action = f"设计阶段状态 {rstatus}，暂停汇报"

        elif agent == "devflow-development":
            if state["results"].get("review", {}).get("review_passed"):
                state["results"]["review"]["invalidated"] = True
            repos = result.get("repositories") or []
            for r in repos:
                name = r.get("name")
                if not name:
                    continue
                cur = state["repo_state"].get(name, {"name": name})
                cur["dev_status"] = r.get("status")
                cur["current_branch"] = r.get("current_branch")
                cur["changed"] = bool(r.get("changed"))
                cur["changed_this_round"] = bool(r.get("changed_this_round"))
                cur["validation"] = r.get("validation")
                cur["self_review"] = r.get("self_review")
                cur["dev_blockers"] = r.get("blockers") or []
                state["repo_state"][name] = cur
            ready = bool(result.get("ready_for_review"))
            if ready:
                ensure(rstatus == "completed", "仅 status=completed 时允许 ready_for_review=true")
                expected_repos = {r["name"] for r in (state.get("design_snapshot") or {}).get("repositories") or []}
                reported_repos = {r.get("name") for r in repos if r.get("name")}
                ensure(expected_repos <= reported_repos,
                       f"开发结果缺少目标仓库：{sorted(expected_repos - reported_repos)}")
                ensure(all(not (state["repo_state"][n].get("dev_blockers")) for n in expected_repos),
                       "存在未决仓库阻塞，不能标记 ready_for_review")
            state["results"]["development"] = {
                "status": rstatus,
                "summary": sanitize_text(result.get("summary"), 500),
                "ready_for_review": ready,
                "invalidated": False,
            }
            if rstatus == "completed" and ready:
                state["status"] = "active"
                next_action = "开发就绪，派发 devflow-code-review 独立评审"
            elif rstatus == "design_revision_required":
                state["status"] = "waiting_user"
                state["last_error"] = sanitize_text(result.get("reason") or result.get("summary"), 300)
                next_action = "需修订设计，退回 devflow-design 并重新核查"
            elif rstatus == "waiting_user":
                state["pending_questions"] = [sanitize_text(result.get("question"), 500)]
                state["status"] = "waiting_user"
                next_action = "向开发者转问开发问题或编译授权"
            else:
                state["status"] = rstatus if rstatus in ("blocked", "failed", "stopped") else "blocked"
                state["last_error"] = sanitize_text(result.get("reason") or result.get("summary"), 300)
                next_action = f"开发状态 {rstatus}，保留已完成仓库进度并汇报"

        elif agent == "devflow-code-review":
            reports = result.get("reports") or []
            findings = result.get("findings") or []
            verified_reports = []
            for rep in reports:
                rp = check_file_in_subdir(task_dir, rep.get("report_path"), "03-review", plain_fn, "评审 HTML 报告")
                entry = dict(rep)
                entry["report_path"] = rp
                verified_reports.append(entry)
            passed = result.get("review_passed") is True
            if passed:
                ensure(rstatus == "completed", "仅 status=completed 时允许 review_passed=true")
                ensure(not result.get("blockers"), "存在未解决的评审阻塞项，不能通过")
                ensure(len(verified_reports) >= 1, "评审通过必须至少包含 1 份有效 HTML 报告")
                has_blocking = any(
                    f.get("severity") in ("Blocker", "Major") and f.get("state") in ("new", "unresolved")
                    for f in findings
                )
                ensure(not has_blocking and not any(f.get("state") == "needs_decision" for f in findings),
                       "存在阻塞或待决定问题，禁止标记 review_passed=true")
                check_review_coverage(state, verified_reports)

            is_re_review = in_flight.get("action") == "re_review"
            hit_limit = set()
            counted = set()
            for f in findings:
                rc_id = f.get("root_cause_id")
                fscope = f.get("scope") or "global"
                if not rc_id:
                    continue
                key = f"{fscope}::{rc_id}"
                if f.get("state") == "resolved":
                    continue
                if (is_re_review and key not in counted and f.get("state") == "unresolved"
                        and f.get("severity") in ("Blocker", "Major")):
                    counted.add(key)
                    state["rework_counts"][key] = state["rework_counts"].get(key, 0) + 1
                if state["rework_counts"].get(key, 0) >= 2 or f.get("stop_auto_retry") is True:
                    hit_limit.add(key)

            existing_paths = set(state["artifacts"]["review_reports"])
            for r in verified_reports:
                if r["report_path"] not in existing_paths:
                    state["artifacts"]["review_reports"].append(r["report_path"])
                    existing_paths.add(r["report_path"])
            state["results"]["review"] = {
                "status": rstatus,
                "summary": sanitize_text(result.get("summary"), 500),
                "review_passed": passed,
                "reports": verified_reports,
                "findings_count": len(findings),
                "invalidated": False,
            }
            extra["rework_limit_reached"] = sorted(hit_limit)
            if passed:
                state["status"] = "active"
                next_action = "评审通过，自动派发 devflow-delivery 执行非 Git 交付"
            elif rstatus == "design_revision_required":
                state["status"] = "waiting_user"
                next_action = "评审指出设计或 SQL 问题，立即退回 devflow-design 修订并重新核查"
            elif hit_limit or rstatus == "waiting_user":
                state["status"] = "waiting_user"
                if result.get("question"):
                    state["pending_questions"] = [sanitize_text(result["question"], 500)]
                next_action = "已达同根因两轮返工上限或需人工决定，停止自动返工并转问开发者"
            elif rstatus == "changes_requested":
                state["status"] = "active"
                next_action = "评审要求代码返工，续派 devflow-development 修复"
            else:
                state["status"] = rstatus if rstatus in ("blocked", "failed", "stopped") else "blocked"
                state["last_error"] = sanitize_text(result.get("reason") or result.get("summary"), 300)
                next_action = f"评审状态 {rstatus}，保留现场并汇报"

        elif agent == "devflow-delivery":
            req_actions = set(in_flight.get("actions") or result.get("actions") or [])
            api_status = result.get("api_docs_status")
            if "api_docs" in req_actions and api_status:
                state["delivery_state"]["api_docs_status"] = api_status
                if api_status == "completed":
                    api_doc = check_file_in_subdir(task_dir, (result.get("artifacts") or {}).get("api_document"),
                                                   "04-delivery", plain_fn, "前端接口文档合并件")
                    api_merge = result.get("api_merge")
                    ensure(isinstance(api_merge, dict) and api_merge.get("output_sha256"),
                           "api_docs=completed 必须提供含 output_sha256 的 api_merge")
                    actual_sha = sha256(Path(api_doc).read_bytes()).hexdigest()
                    ensure(actual_sha == api_merge["output_sha256"],
                           "04-delivery/接口文档.md 内容摘要与 api_merge.output_sha256 不一致")
                    state["artifacts"]["api_document"] = api_doc
                    state["delivery_state"]["api_merge"] = api_merge
            if "collect" in req_actions and result.get("collect_status"):
                state["delivery_state"]["collect_status"] = result["collect_status"]

            for r in result.get("repositories") or []:
                name = r.get("name")
                if not name:
                    continue
                cur = state["repo_state"].get(name, {"name": name})
                for k in ("remote", "remote_branch", "commit_message", "commit_hash",
                          "commit_status", "push_status", "pushed_head", "retry_from"):
                    if r.get(k) is not None:
                        cur[k] = r[k]
                state["repo_state"][name] = cur

            blockers = result.get("blockers") or []
            state["results"]["delivery"] = {
                "status": rstatus,
                "summary": sanitize_text(result.get("summary"), 500),
                "actions": sorted(req_actions),
                "blockers_count": len(blockers),
                "invalidated": False,
            }

            if state["change_type"] == "sql_only":
                if state["delivery_state"]["collect_status"] == "completed" and not blockers and rstatus == "completed":
                    state["current_stage"] = "COMPLETED"
                    state["status"] = "completed"
                    next_action = "纯 SQL 需求成果汇总完成，流程结束"
                else:
                    state["status"] = rstatus if rstatus in ("blocked", "failed", "stopped") else "blocked"
                    next_action = "纯 SQL 交付未完成，汇报阻塞项"
            else:
                expected_repos = [r["name"] for r in (state.get("design_snapshot") or {}).get("repositories") or []]
                all_delivered = bool(expected_repos) and all(
                    (state["repo_state"].get(n) or {}).get("push_status") in ("completed", "no_changes")
                    or ((state["repo_state"].get(n) or {}).get("commit_status") == "no_changes"
                        and (state["repo_state"].get(n) or {}).get("push_status") in (None, "not_requested", "no_changes"))
                    for n in expected_repos
                )
                if all_delivered and not blockers and rstatus == "completed":
                    state["current_stage"] = "COMPLETED"
                    state["status"] = "completed"
                    next_action = "全部仓库与成果已交付完成，流程结束"
                elif rstatus in ("completed", "partial") or state["delivery_state"]["collect_status"] == "completed":
                    state["current_stage"] = "WAITING_COMMIT"
                    state["status"] = "waiting_user"
                    next_action = "仍有待提交或待推送仓库，汇报进展并等待开发者明确 Git 指令"
                else:
                    state["status"] = rstatus if rstatus in ("blocked", "failed", "stopped", "waiting_user") else "blocked"
                    state["last_error"] = sanitize_text(result.get("reason") or result.get("summary"), 300)
                    next_action = f"交付状态 {rstatus}，保留已成功对象并汇报"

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


def cmd_user_event(workspace_path, configured_root_fn, plain_fn):
    payload = read_stdin_json()
    ws_root, task_dir, state_path = resolve_task_dir(workspace_path, configured_root_fn, plain_fn)
    probe = load_state(state_path)
    with acquire_lock(ws_root, probe["requirement_id"], plain_fn):
        state = load_state(state_path)
        replayed = check_idempotency(state, payload.get("idempotency_key"), payload)
        if replayed is not None:
            return replayed
        log_repaired = maybe_auto_repair_log(task_dir, state, plain_fn)
        expected = payload.get("expected_revision")
        ensure(expected == state["revision"],
               f"版本冲突：预期 {expected}，实际 {state['revision']}",
               code=3, error_code="REVISION_CONFLICT")
        stage_from = state["current_stage"]
        note = apply_user_event(task_dir, state, payload, plain_fn)
        next_action = payload.get("next_action") or note
        response = {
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
