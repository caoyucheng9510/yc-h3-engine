from __future__ import annotations

import json
import re
import secrets

from pathlib import Path

from . import video_common as video

from . import http_util as http
from .fsutil import ensure_real_path, ensure_real_subpath

from .video_common import VALID_PROMPT_MODES

WORKFLOWS_DIR = Path(__file__).parent / "workflows"
REGISTRY_PATH = WORKFLOWS_DIR / "runninghub_registry.json"

def load_registry() -> dict:
    path = ensure_real_path(REGISTRY_PATH, must_exist=True, expect_dir=False)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("workflows"), dict):
        raise ValueError("RunningHub 工作流注册表格式无效")
    workflows = data["workflows"]
    default = data.get("default")
    if not isinstance(default, str) or default not in workflows:
        raise ValueError("RunningHub 注册表缺少有效的默认工作流")
    for spec in workflows.values():
        wid = spec.get("workflow_id") if isinstance(spec, dict) else None
        if not isinstance(spec, dict) or not isinstance(wid, str) or not re.fullmatch("[0-9]+", wid):
            raise ValueError("RunningHub 工作流注册表缺少有效的 workflow_id")
        if spec.get("prompt_mode") not in VALID_PROMPT_MODES:
            raise ValueError("RunningHub 工作流注册表提示词模式无效")
    return data


def get_workflow_spec(name: str | None = None) -> tuple[str, dict]:
    registry = load_registry()
    workflow = name or registry["default"]
    if workflow not in registry["workflows"]:
        raise ValueError(f"未知 RunningHub 工作流 {workflow!r}")
    return workflow, registry["workflows"][workflow]


def workflow_media_caps(spec: dict) -> dict[str, int]:
    nodes = spec.get("nodes") or {}
    return {
        "images": len((nodes.get("images") or {}).get("ids") or []),
        "audios": len((nodes.get("audios") or {}).get("ids") or []),
        "videos": len((nodes.get("videos") or {}).get("ids") or []),
    }


def load_and_verify_graph(spec: dict, workflows_dir: Path = WORKFLOWS_DIR) -> dict:
    raw_graph_file = str(spec.get("graph_file") or "").strip()
    if not raw_graph_file:
        raise ValueError("工作流配置缺少 graph_file")
    graph_path = ensure_real_subpath(workflows_dir, workflows_dir / raw_graph_file)
    graph = json.loads(ensure_real_path(graph_path, must_exist=True, expect_dir=False).read_text(encoding="utf-8"))
    if not isinstance(graph, dict):
        raise ValueError("工作流节点图必须为 JSON 对象")
    nodes = spec.get("nodes") or {}
    required = ("prompt", "length", "steps", "seed", "mystic_lora", "size", "selflift", "images", "audios", "videos")
    if not isinstance(nodes, dict) or not nodes.get("target_node"):
        raise ValueError("RunningHub 工作流缺少目标节点")
    for name in required:
        if not isinstance(nodes.get(name), dict) or not nodes[name]:
            raise ValueError(f"RunningHub 构图需要节点配置 {name}")
    mismatches: list[str] = []

    def check_node(nid: str, expected_type: str, required_inputs: tuple[str, ...]) -> None:
        node = graph.get(str(nid))
        actual = node.get("class_type") if isinstance(node, dict) else None
        if actual != expected_type:
            mismatches.append(f"节点 {nid} 期望 class_type={expected_type}，实际 {actual}")
            return
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if not isinstance(inputs, dict):
            mismatches.append(f"节点 {nid} 缺少 inputs 字典")
            return
        for key_name in required_inputs:
            if key_name not in inputs:
                mismatches.append(f"节点 {nid} 的 inputs 中不存在字段 {key_name!r}")

    for key in ("prompt", "length", "steps", "seed", "mystic_lora"):
        cfg = nodes[key]
        check_node(cfg["id"], cfg["class_type"], (cfg["input"],))
    cfg = nodes["selflift"]
    check_node(cfg["id"], cfg["class_type"], (cfg["transition_step_input"],))
    s_cfg = nodes["size"]
    check_node(nodes["target_node"], s_cfg["class_type"], (s_cfg["width_input"], s_cfg["height_input"]))
    for key in ("images", "audios", "videos"):
        cfg = nodes[key]
        if not isinstance(cfg.get("ids"), list):
            raise ValueError(f"RunningHub {key} 缺少槽位列表")
        for nid in cfg["ids"]:
            check_node(nid, cfg["class_type"], (cfg["input"],))

    if mismatches:
        raise ValueError(f"{graph_path.name} 节点或字段签名不匹配，请同步检查 workflows/runninghub_registry.json：" + "；".join(mismatches))
    return graph


def build_workflow_graph(
    spec: dict,
    *,
    prompt: str,
    image_names: list[str],
    audio_names: list[str],
    seconds: int | float,
    aspect: str,
    seed: int,
    steps: int | None = None,
    mystic_strength: float = 0.35,
    size: tuple[int, int] | None = None,
    videos: tuple | list = (),
    workflows_dir: Path = WORKFLOWS_DIR,
) -> dict:
    min_sec, max_sec = spec["min_seconds"], spec["max_seconds"]
    if type(seconds) not in (int, float) or not min_sec <= seconds <= max_sec:
        raise ValueError(f"--seconds 必须在 {min_sec}–{max_sec} 之间：{seconds}")

    sizes = spec["sizes"]
    if aspect not in sizes:
        raise ValueError(f"画幅只支持 {', '.join(sizes)}：{aspect}")
    width, height = sizes[aspect] if size is None else size
    if (any(type(n) is not int or n <= 0 or n % 32 for n in (width, height))
            or max(width, height) > spec["max_edge"] or width * height > spec["max_pixels"]):
        raise ValueError(f"宽高须为 32 的正整数倍，最长边不超过 {spec['max_edge']}，总像素不超过 {spec['max_pixels']}")

    graph = load_and_verify_graph(spec, workflows_dir=workflows_dir)
    nodes = spec["nodes"]
    selflift = nodes["selflift"]
    transition_step = graph[selflift["id"]]["inputs"][selflift["transition_step_input"]]
    steps = spec["default_steps"] if steps is None else steps
    if type(transition_step) is not int or type(steps) is not int or not (
        spec["min_steps"] <= steps <= 100 and 1 <= transition_step < steps
    ):
        raise ValueError(f"SelfLift 需要 1 <= transition_step ({transition_step}) < steps（{spec['min_steps']}–100）")
    for slot, value in (("prompt", prompt), ("length", seconds), ("steps", steps), ("seed", seed),
                        ("mystic_lora", mystic_strength)):
        cfg = nodes[slot]
        graph[cfg["id"]]["inputs"][cfg["input"]] = value

    target = graph[nodes["target_node"]]["inputs"]
    size_cfg = nodes["size"]
    target[size_cfg["width_input"]], target[size_cfg["height_input"]] = width, height

    media = {"images": image_names, "audios": audio_names, "videos": videos}
    for slot, values in media.items():
        cfg = nodes[slot]
        if len(values) > len(cfg["ids"]):
            raise ValueError(f"{slot} 最多 {len(cfg['ids'])} 项")
        for index, nid in enumerate(cfg["ids"]):
            if index >= len(values):
                del graph[nid]
                for field, link in list(target.items()):
                    if isinstance(link, list) and link[0] == nid:
                        del target[field]
                continue

            inputs = graph[nid]["inputs"]
            if slot == "videos":
                video = values[index]
                inputs.update(video=video.get("name", ""), force_rate=24, frame_load_cap=video["window"])
                audio_field = f"ref_video_audios.ref_video_audio_{index}"
                if video["use_audio"]:
                    target[audio_field] = [nid, cfg["audio_output_index"]]
                else:
                    target.pop(audio_field, None)
            else:
                inputs[cfg["input"]] = values[index]
    return graph


REMOTE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def account(key):
    data = http.success(http.api("runninghub", key, "/uc/openapi/accountStatus"))
    return {k: http.number(data[k]) for k in ("remainPoint", "remainCoins", "currentTaskCounts", "remainMoney")
            if k in data}


def graph(plan, names, seed):
    p = plan["quote"]
    videos = [dict(spec, name=name) for spec, name in zip(p["video_specs"], names["videos"])]
    return build_workflow_graph(plan["spec"], prompt=plan["prompt"], image_names=names["images"],
                                audio_names=names["audios"], seconds=p["seconds"], aspect=p["aspect"],
                                size=(p["width"], p["height"]), seed=seed, steps=p["steps"],
                                mystic_strength=p["mystic_strength"], videos=videos)


def prepare(cfg, spec, args, p):
    if "megapixels" in args or args.get("upscale_2x"):
        raise ValueError("RunningHub 不支持 megapixels 或 upscale_2x")
    aspect, (w, h) = video.jinyu_size(args, spec["sizes"])
    seed = args.get("seed", -1)
    if type(seed) is not int or not -1 <= seed < 2**64:
        raise ValueError("seed 必须是 -1 或 64 位无符号整数")
    rate = cfg.get("RUNNINGHUB_CNY_PER_POINT")
    if rate is not None and not http.number(rate):
        raise ValueError("RUNNINGHUB_CNY_PER_POINT 须为有限正数")
    p.update(seconds=float(p["seconds"]), width=w, height=h, aspect=aspect, steps=args.get("steps", 12), seed=seed,
             mystic_strength=video.validate_mystic_strength(args.get("mystic_strength", 0.35)),
             cny_per_point=http.number(rate))
    if p["steps"] == 12 and "width" not in args and not p["video_specs"]:
        p["estimated_points"] = round(round(p["seconds"] * 37) * 0.23, 1)
        if rate:
            p["estimated_cny"] = round(p["estimated_points"] * float(rate), 8)


def payload(plan, names):
    seed = plan["quote"]["seed"]
    if seed == -1:
        seed = secrets.randbelow(2**31 - 1) + 1
    return {"workflowId": plan["spec"]["workflow_id"], "instanceType": "plus", "addMetadata": False,
            "workflow": json.dumps(graph(plan, names, seed), ensure_ascii=False)}


def submit(key, body):
    reply = http.api("runninghub", key, "/task/openapi/create", body)
    task_id = (reply.get("data") or {}).get("taskId")
    if not task_id and reply["code"] in (400, 401, 403, 421, 422):
        raise http.Rejected(f"RunningHub 拒单 {reply['code']}")
    if reply["code"] == 0 and task_id:
        return str(task_id)


def cancel(key, task_id):
    http.success(http.api("runninghub", key, "/task/openapi/cancel", {"taskId": task_id}))


def poll(key, record):
    reply = http.api("runninghub", key, "/task/openapi/outputs", {"taskId": record["remote_task_id"]})
    code, data = reply["code"], reply.get("data")
    sink = record.get("_status_sink") if isinstance(record, dict) else None
    if code in (804, 813) or code in http.TRANSIENT_HTTP_CODES:
        if isinstance(sink, list) and code in (804, 813):
            sink.append("running" if code == 804 else "queued")
        return None
    if code == 805:
        if data is not None and not isinstance(data, dict):
            raise ValueError("RunningHub 失败响应 data 须为对象")
        if isinstance(sink, list):
            sink.append("failed")
        item = data or {}
    else:
        http.success(reply)
        if data in (None, [], {}):
            if isinstance(sink, list):
                sink.append("processing")
            return None
        if not isinstance(data, list) or not all(isinstance(i, dict) for i in data):
            raise ValueError("RunningHub 输出 data 须为对象列表")
        item = next((i for i in data if str(i.get("fileType")).lower() == "mp4"), None)
        if not item:
            raise ValueError("RunningHub 输出缺少 MP4")
        if isinstance(sink, list):
            sink.append("succeeded")
    points = next((n for k in ("chargedPoint", "consumePoint", "consumePoints")
                   if (n := http.number(item.get(k))) is not None), None)
    rate = record.get("cny_per_point")
    cny = round(points * rate, 8) if rate and points is not None else None
    return ("failed" if code == 805 else "succeeded"), item.get("fileUrl"), cny, points
