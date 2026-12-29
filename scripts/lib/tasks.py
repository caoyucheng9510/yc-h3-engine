"""Serialize order creation per logical target. Never hold a task lock while polling."""
import json
import os
import re
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, ExitStack
from pathlib import Path

from . import chenyu, runninghub, ledger, http_util as http, video_common as video
from .config import api_key, credential_fingerprint
from .fsutil import (atomic_write_json, ensure_real_subpath, file_lock, mkdir_safe,
                     publish_no_clobber, read_bytes_no_follow, resolve_relative_subpath,
                     sha256_bytes, sha256_file)

PROVIDERS = {"chenyu": chenyu, "runninghub": runninghub}
ACTIVE = ("submitting", "ambiguous", "submitted")
_PROGRESS_LOCK = threading.Lock()
_HEARTBEAT_SECONDS = 30.0


def _emit_progress(cfg, task_key: str, message: str) -> None:
    if sys.stderr is None:
        return
    safe = cfg.redact(f"[yc-h3] {task_key[:8]} {message}")
    try:
        with _PROGRESS_LOCK:
            sys.stderr.write(safe + "\n")
            sys.stderr.flush()
    except (OSError, ValueError):
        pass


class Conflict(RuntimeError):
    pass


def limit(cfg, provider, kind="CONCURRENCY"):
    default = 60 if kind == "INFLIGHT" else 10 if provider == "chenyu" else 3
    name = f"YC_H3_{provider.upper()}_MAX_{kind}"
    value = int(cfg.get(name, default))
    if value < 1:
        raise ValueError(f"{name} 必须大于零")
    return value


@contextmanager
def slot(cfg, provider):
    count = limit(cfg, provider)
    with ExitStack() as stack:
        deadline = time.monotonic() + 3600
        while True:
            for i in range(count):
                path = cfg.data_dir / "locks" / f"{provider}-{i}.lock"
                try:
                    stack.enter_context(file_lock(path, timeout=0))
                except TimeoutError:
                    continue
                yield
                return
            if time.monotonic() >= deadline:
                raise Conflict("等待并发槽位超时")
            time.sleep(0.25)


def output_path(value, *, base=None):
    root = Path(base).resolve() if base is not None else Path.cwd().resolve()
    path = resolve_relative_subpath(root, value, label="输出路径 out")
    if path.suffix.lower() != ".mp4" or not path.stem.strip():
        raise ValueError("out 必须是 .mp4 路径")
    if path.exists() and not path.is_file():
        raise ValueError("输出路径不能是目录")
    if not next(p for p in path.parents if p.exists()).is_dir():
        raise ValueError("输出目录无效")
    return path


def managed_output_path(base, value):
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError("输出路径 out 必须是字符串路径")
    root = Path(base).resolve()
    raw = Path(os.fspath(value))
    if raw.is_absolute():
        checked = ensure_real_subpath(root, raw, label="输出路径 out")
        return output_path(checked.relative_to(root), base=root)
    return output_path(raw, base=root)


def task_path(cfg, name):
    if not re.fullmatch("[a-f0-9]{32}", name):
        raise ValueError("无效 task_key")
    return cfg.data_dir / "tasks" / (name + ".json")


def task_lock(cfg, name):
    return file_lock(task_path(cfg, name).with_suffix(".lock"))


def read(cfg, name):
    path = task_path(cfg, name)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if record["task_key"] != name:
        raise Conflict("断点任务键不一致")
    return record


def records(cfg):
    for path in sorted((cfg.data_dir / "tasks").glob("*.json")):
        yield read(cfg, path.stem)


def save(cfg, record, state, **changes):
    record.update(state=state, updated_at=time.time(), **changes)
    if state != "ambiguous":
        record.pop("submit_payload", None)
    atomic_write_json(task_path(cfg, record["task_key"]), cfg.redact(record), allow_nan=False)
    return record


def public(record):
    return {k: v for k, v in record.items() if k not in ("submit_payload", "fingerprint", "request_hash")}


def delivered(record, *, base=None):
    if record["state"] != "delivered":
        return False
    artifact = record.get("artifact_path")
    if not isinstance(artifact, (str, os.PathLike)) or not os.fspath(artifact):
        return False
    if base is not None:
        try:
            path = managed_output_path(base, artifact)
        except ValueError:
            return False
    else:
        path = Path(artifact)
    return not path.is_symlink() and path.is_file()


def validate_existing(record, plan, force):
    if not record:
        return
    state = record["state"]
    if force:
        if state in ACTIVE:
            raise Conflict("有未决断点，请先恢复原单")
        return
    if record["request_hash"] != plan["request_hash"]:
        raise Conflict("相同任务键已有其他请求，请检查输出路径或 job_key")
    if state in ("failed", "cancelled"):
        raise Conflict(f"断点为 {state}，不自动重试，请确认后单独 gen --force-new")


def reserve(cfg, plan, tag):
    p = plan["quote"]
    provider = p["selected_provider"]
    with file_lock(cfg.data_dir / "locks" / (provider + "-new.lock")):
        if provider == "chenyu":
            count = sum(r["provider"] == provider and r["state"] in ACTIVE for r in records(cfg))
            if count >= limit(cfg, provider, "INFLIGHT"):
                raise Conflict("晨羽在途已满，请先恢复未决任务")
        fields = ("workflow", "task_key", "out", "frames", "width", "height", "aspect",
                  "estimated_points", "estimated_cny", "cny_per_point", "save_last_frame", "upscale_2x")
        record = {k: p.get(k) for k in fields}
        return save(cfg, record, "submitting", submission_id=str(uuid.uuid4()), provider=provider,
                    request_hash=plan["request_hash"], tag=tag, created_at=time.time(),
                    fingerprint=credential_fingerprint(api_key(cfg, provider)))


def prepare_payload(plan, record, key, *, base=None):
    provider = record["provider"]
    names = {}
    # Upload only the exact bytes checked here, even if a source is edited mid-request.
    sources = {}
    for items in plan["media"].values():
        for item in items:
            path = item["path"]
            if base is not None:
                try:
                    path = ensure_real_subpath(base, path, label="参考素材")
                except ValueError as exc:
                    raise Conflict(str(exc)) from None
            if path not in sources:
                try:
                    sources[path] = read_bytes_no_follow(path, label="参考素材")
                except ValueError as exc:
                    raise Conflict(str(exc)) from None
            if sha256_bytes(sources[path]) != item["sha256"]:
                raise Conflict("预检后素材发生变化，请重新报价")
    for slot_name, items in plan["media"].items():
        names[slot_name] = []
        for i, item in enumerate(items):
            path = item["path"]
            suffix = path.suffix.lower()
            raw = sources[path]
            if slot_name == "videos":
                spec = plan["quote"]["video_specs"][i]
                with tempfile.TemporaryDirectory() as tmp:
                    source = Path(tmp) / ("input" + suffix)
                    source.write_bytes(raw)
                    target = Path(tmp) / "normalized.mp4"
                    video.normalize_reference_video(source, target, spec, ffmpeg=video.ffmpeg_bin())
                    if target.stat().st_size > 30_000_000:
                        raise ValueError("规范化视频超过 30 MB")
                    raw, suffix = target.read_bytes(), ".mp4"
            name = http.uploaded(provider, key, f"{slot_name}{i}{suffix}", raw, slot_name[:-1])
            names[slot_name].append(name)
    if provider == "runninghub":
        return PROVIDERS[provider].payload(plan, names)
    return PROVIDERS[provider].payload(plan, names, record["submission_id"])


def submit(cfg, record, key, body, replay=False):
    provider = PROVIDERS[record["provider"]]
    if not replay:
        # The next network call can charge. Only Chenyu supports idempotent replay.
        save(cfg, record, "ambiguous", submit_payload=body if provider is chenyu else None)
    try:
        remote = provider.submit(key, body)
        if not remote or not provider.REMOTE_ID.fullmatch(remote) or key in remote:
            raise ValueError("无有效订单号")
    except Exception as exc:
        if isinstance(exc, http.Rejected) and not replay:
            save(cfg, record, "failed")
            raise
        raise Conflict(f"建单结果不明 ambiguous，请恢复 {record['task_key']}") from None
    record = save(cfg, record, "submitted", remote_task_id=remote, remote_status="submitted")
    _emit_progress(cfg, record["task_key"], f"submitted ({record['provider']} {remote})")
    return record


def restore(cfg, record, key, action, remote):
    provider = PROVIDERS[record["provider"]]
    if record["state"] in ("submitted", "delivered") and not provider.REMOTE_ID.fullmatch(record.get("remote_task_id", "")):
        raise Conflict("断点远端 ID 无效")
    if record["fingerprint"] != credential_fingerprint(key):
        raise Conflict("请恢复建单时的渠道密钥")
    if remote is not None:
        if (record["state"] not in ("ambiguous", "submitting")
                or not provider.REMOTE_ID.fullmatch(remote) or key in remote):
            raise Conflict("只能为未确认订单认领有效的远端 ID")
        record = save(cfg, record, "submitted", remote_task_id=remote, remote_status="submitted")
        _emit_progress(cfg, record["task_key"], f"claimed ({record['provider']} {remote})")
        return record
    if record["state"] == "ambiguous" and provider is chenyu and action != "fetch":
        body = record["submit_payload"]
        if not body or body.get("idempotency_key") != record["submission_id"]:
            raise Conflict("缺少原始幂等键，拒绝重放")
        return submit(cfg, record, key, body, replay=True)
    if record["state"] not in ("submitted", "delivered"):
        raise Conflict(f"断点 {record['state']} 无法续拉，请核对远端并用 --remote-task-id 认领")
    return record


def deliver(cfg, r, url, wanted, key):
    wanted = managed_output_path(cfg.cwd, wanted)
    mkdir_safe(cfg.cwd, wanted.parent, label="输出目录")
    with tempfile.NamedTemporaryFile(dir=wanted.parent, suffix=".mp4", delete=False) as f:
        tmp = Path(f.name)
    try:
        http.download(url, tmp, key)
        info = video.default_ffprobe(tmp)
        common = dict(workflow=r["workflow"], expected_frames=r["frames"])
        size = (r["width"], r["height"]) if r["width"] else None
        if r["provider"] == "chenyu":
            check = video.verify_chenyu_video(info, **common, expected_size=size, aspect=r["aspect"],
                                             upscale_2x=r["upscale_2x"])
        else:
            check = video.verify_runninghub_video(info, **common, width=r["width"], height=r["height"])
        video.verify_video_decode(tmp)
        digest = sha256_file(tmp)
        path = publish_no_clobber(tmp, wanted)
        save(cfg, r, "delivered", artifact_path=str(path), sha256=digest, verification=check)
        return finish_frame(cfg, r)
    finally:
        tmp.unlink(missing_ok=True)


def finish_frame(cfg, r):
    if r.get("save_last_frame") and not Path(r.get("last_frame") or ".").is_file():
        artifact = managed_output_path(cfg.cwd, r["artifact_path"])
        frame = video.last_frame(artifact, r["frames"])
        save(cfg, r, "delivered", last_frame=frame)
    return public(r)


def wait_result(cfg, record, key, wanted, single):
    provider = PROVIDERS[record["provider"]]
    name = record["task_key"]
    started = time.monotonic()
    deadline = started + 3600
    last_emit = started
    last_status = record.get("remote_status")
    completed = None
    while True:
        status_sink: list[str] = []
        probe = dict(record, _status_sink=status_sink)
        try:
            result = provider.poll(key, probe)
        except http.Transient:
            if single:
                raise
            result = None
        remote_status = status_sink[-1] if status_sink else None
        with task_lock(cfg, name):
            current = read(cfg, name)
            if current["submission_id"] != record["submission_id"] or current["state"] in ("failed", "cancelled"):
                raise Conflict("断点已改变或订单已终止")
            if delivered(current, base=cfg.cwd):
                return finish_frame(cfg, current)
            if result:
                state, url, cny, points = result
                if state != "succeeded":
                    save(cfg, current, state, remote_status=remote_status or state,
                         actual_cny=cny, actual_points=points)
                    ledger.append(cfg, current)
                    _emit_progress(cfg, name, f"{state} ({int(time.monotonic() - started)}s)")
                    raise RuntimeError(f"远端订单 {state}")
                if not single and provider is chenyu and cny is None and not completed:
                    completed = result
                    deadline = min(deadline, time.monotonic() + 20)
                if single or cny is not None or provider is runninghub or time.monotonic() >= deadline:
                    # Settlement-only responses may omit the first success response's URL.
                    completed = (state, url or (completed and completed[1]), cny, points)
                    break
            elif remote_status and remote_status != current.get("remote_status"):
                save(cfg, current, "submitted", remote_status=remote_status)
            if single or time.monotonic() >= deadline:
                if completed:
                    break
                raise Conflict(f"任务尚未完成，请 jobs resume {name}")
        now = time.monotonic()
        shown_status = remote_status or last_status or "submitted"
        if (remote_status and remote_status != last_status) or (now - last_emit >= _HEARTBEAT_SECONDS):
            _emit_progress(cfg, name, f"{shown_status} ({int(now - started)}s)")
            last_emit = now
        if remote_status:
            last_status = remote_status
        time.sleep(min(5, max(0, deadline - time.monotonic())))
    with task_lock(cfg, name):
        current = read(cfg, name)
        if current["submission_id"] != record["submission_id"] or current["state"] in ("failed", "cancelled"):
            raise Conflict("断点已改变或订单已终止")
        if delivered(current, base=cfg.cwd):
            return finish_frame(cfg, current)
        _, url, cny, points = completed
        # A later fetch can omit settlement already observed before a failed download.
        save(cfg, current, "submitted",
             remote_status="succeeded",
             actual_cny=cny if cny is not None else current.get("actual_cny"),
             actual_points=points if points is not None else current.get("actual_points"))
        ledger.append(cfg, current)
        _emit_progress(cfg, name, "downloading & verifying")
        delivered_record = deliver(cfg, current, url, wanted, key)
        _emit_progress(cfg, name, f"delivered ({int(time.monotonic() - started)}s)")
        return delivered_record


def execute(cfg, name, *, plan=None, tag=None, force=False, action="resume", out=None, remote=None):
    checked_out = None
    if out is not None:
        checked_out = output_path(out, base=cfg.cwd)
        if cfg.redact(str(checked_out)) != str(checked_out):
            raise ValueError("输出路径含凭据")
    original = read(cfg, name)
    if not plan and not original:
        raise Conflict("找不到任务断点")
    provider = plan["quote"]["selected_provider"] if plan else original["provider"]
    key = api_key(cfg, provider)
    with slot(cfg, provider):
        with task_lock(cfg, name):
            record = read(cfg, name)
            if plan:
                validate_existing(record, plan, force)
                if force and (record or {}).get("submission_id") != plan.get("previous_id"):
                    raise Conflict("预检后任务已被替换，请重新确认")
            if record and not force:
                if record["provider"] != provider:
                    raise Conflict("通道不匹配")
                if delivered(record, base=cfg.cwd) and remote is None:
                    return dict(finish_frame(cfg, record), reused=True)
                record = restore(cfg, record, key, action, remote)
            else:
                if not plan or plan["quote"].get("checkpoint"):
                    raise Conflict("原断点已变化")
                record = reserve(cfg, plan, tag)
                try:
                    body = prepare_payload(plan, record, key, base=cfg.cwd)
                except Exception:
                    save(cfg, record, "failed")
                    raise
                submit(cfg, record, key, body)
            wanted = checked_out if checked_out is not None else managed_output_path(cfg.cwd, record["out"])
        return wait_result(cfg, record, key, wanted, action == "fetch")


def cancel(cfg, name, reason):
    with task_lock(cfg, name):
        record = read(cfg, name)
        if not record:
            raise Conflict("找不到任务断点")
        if record["provider"] == "chenyu":
            raise Conflict("晨羽按次 API 不支持取消")
        if record["state"] != "submitted":
            raise Conflict("仅可取消已提交的订单")
        key = api_key(cfg, "runninghub")
        if credential_fingerprint(key) != record["fingerprint"]:
            raise Conflict("请恢复建单时的密钥")
        runninghub.cancel(key, record["remote_task_id"])
        return public(save(cfg, record, "cancelled", remote_status="cancelled", reason=cfg.redact(reason)))
