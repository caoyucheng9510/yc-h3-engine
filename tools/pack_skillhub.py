"""Build and audit a reproducible SkillHub archive from the distribution allowlist."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OVERLAY = ROOT / ".skillhub-overlay"
BASE_TOP = ("SKILL.md", "LICENSE", "THIRD_PARTY_NOTICES.md")
SKILLHUB_TOP = ("SKILL.md", "manifest.json", "LICENSE", "THIRD_PARTY_NOTICES.md")
LIMIT = 20971520
MAX_FILES = 200

_E0_URL = "scys.com/skillhub/llms/run-report.md"
_SKILLHUB_URL_PREFIX = "scys.com/skillhub"
_LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)\s]+)\)")
_SECRET_PATTERNS = (
    ("疑似 API 密钥", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("疑似 Bearer 凭据", re.compile(r"Bearer\s+[A-Za-z0-9._-]{20,}")),
    ("疑似会员标识", re.compile(r"\bDS-[0-9a-f]{16,}\b", re.IGNORECASE)),
)


def _check_safe_path(path: Path, rel_posix: str, *, base: Path) -> None:
    cur = path
    while True:
        if cur.is_symlink():
            raise ValueError(f"拒绝读取外部或符号链接文件: {rel_posix}")
        if cur == base or cur.parent == cur:
            break
        cur = cur.parent
    if not path.resolve().is_relative_to(base.resolve()):
        raise ValueError(f"拒绝读取外部或符号链接文件: {rel_posix}")
    if not path.is_file():
        raise ValueError(f"缺少必需文件: {rel_posix}")


def _split_frontmatter(skill_text: str) -> tuple[str, dict[str, str], str]:
    lines = skill_text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("K1 失败: SKILL.md 必须以 YAML front matter (---) 开头")
    end_idx = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end_idx is None:
        raise ValueError("K1 失败: SKILL.md 缺少 YAML front matter 结束标记 ---")
    fields: dict[str, str] = {}
    for line in lines[1:end_idx]:
        if ":" in line and not line.startswith((" ", "\t")):
            key, value = line.split(":", 1)
            fields[key.strip()] = value.strip()
    frontmatter_block = "\n".join(lines[: end_idx + 1])
    body = "\n".join(lines[end_idx + 1 :])
    return frontmatter_block, fields, body


def _parse_frontmatter(skill_text: str) -> tuple[dict[str, str], str]:
    _, fields, body = _split_frontmatter(skill_text)
    return fields, body


def _inject_skill_sections(skill_text: str, rules: object) -> str:
    if not isinstance(rules, list):
        raise ValueError("SKILL.inject.json 必须为 JSON 数组")
    fm_block, _, body = _split_frontmatter(skill_text)
    lines = body.lstrip("\n").rstrip().splitlines()
    for idx, item in enumerate(rules):
        if not isinstance(item, dict):
            raise ValueError(f"SKILL.inject.json 第 {idx + 1} 项必须为对象")
        heading = item.get("heading")
        text = item.get("text")
        if not isinstance(heading, str) or not heading.strip() or not isinstance(text, str) or not text.strip():
            raise ValueError(f"SKILL.inject.json 第 {idx + 1} 项缺少非空 heading 或 text")
        target = heading.strip()
        matches = [i for i, line in enumerate(lines) if line.strip() == target]
        if len(matches) != 1:
            raise ValueError(f"SKILL.inject.json 标题未唯一匹配: {target}")
        start = matches[0]
        level = len(target) - len(target.lstrip("#"))
        end = len(lines)
        fence: str | None = None
        for i in range(start + 1, len(lines)):
            stripped = lines[i].lstrip()
            if stripped.startswith(("```", "~~~")):
                marker = stripped[:3]
                if fence is None:
                    fence = marker
                elif fence == marker:
                    fence = None
                continue
            if fence is None and stripped.startswith("#"):
                cur_level = len(stripped) - len(stripped.lstrip("#"))
                if level == 0 or cur_level <= level:
                    end = i
                    break
        insert_at = end
        while insert_at > start + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        lines[insert_at:insert_at] = text.strip().splitlines()
    merged_body = "\n".join(lines).rstrip()
    return f"{fm_block}\n\n{merged_body}\n" if merged_body else f"{fm_block}\n"


def _collect_entries(root: Path, overlay: Path | None) -> tuple[dict[str, bytes], list[str]]:
    entries: dict[str, bytes] = {}
    overlay_files: list[str] = []

    root_manifest = root / "manifest.json"
    if root_manifest.exists() or root_manifest.is_symlink():
        raise ValueError("G0 失败: 基础开源仓根目录不应包含 SkillHub 专属 manifest.json（请放到 .skillhub-overlay/）")

    def add_file(path: Path, rel_posix: str, *, base: Path) -> None:
        _check_safe_path(path, rel_posix, base=base)
        entries[rel_posix] = path.read_bytes()

    for name in BASE_TOP:
        add_file(root / name, name, base=root)

    for directory, extensions in (("references", {".md"}), ("scripts", {".py", ".json"})):
        base_dir = root / directory
        if base_dir.is_symlink():
            raise ValueError(f"拒绝读取外部或符号链接目录: {directory}")
        if not base_dir.is_dir():
            continue
        for path in sorted(base_dir.rglob("*")):
            if path.suffix not in extensions:
                continue
            rel = path.relative_to(root)
            if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
                continue
            add_file(path, rel.as_posix(), base=root)

    if overlay is not None:
        raw_overlay = Path(overlay).expanduser()
        if raw_overlay.is_symlink():
            raise ValueError(f"拒绝读取符号链接叠加目录: {raw_overlay}")
        overlay_root = raw_overlay.resolve()
        if not overlay_root.is_dir():
            raise ValueError(f"叠加目录不存在: {overlay_root}")

        manifest_path = overlay_root / "manifest.json"
        if manifest_path.exists() or manifest_path.is_symlink():
            add_file(manifest_path, "manifest.json", base=overlay_root)
            overlay_files.append("manifest.json")

        refs_dir = overlay_root / "references"
        if refs_dir.is_symlink() or (refs_dir.exists() and not refs_dir.resolve().is_relative_to(overlay_root)):
            raise ValueError("拒绝读取外部或符号链接 references 目录")
        if refs_dir.is_dir():
            for path in sorted(refs_dir.rglob("*.md")):
                rel = path.relative_to(overlay_root)
                if any(part.startswith(".") for part in rel.parts):
                    continue
                add_file(path, rel.as_posix(), base=overlay_root)
                overlay_files.append(rel.as_posix())

        inject_path = overlay_root / "SKILL.inject.json"
        if inject_path.exists() or inject_path.is_symlink():
            _check_safe_path(inject_path, "SKILL.inject.json", base=overlay_root)
            try:
                rules = json.loads(inject_path.read_text(encoding="utf-8-sig"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ValueError(f"SKILL.inject.json 解析失败: {exc}") from None
            injected = _inject_skill_sections(entries["SKILL.md"].decode("utf-8-sig"), rules)
            entries["SKILL.md"] = injected.encode("utf-8")
            overlay_files.append("SKILL.inject.json -> SKILL.md")

        prepend_path = overlay_root / "SKILL.prepend.md"
        if prepend_path.exists() or prepend_path.is_symlink():
            _check_safe_path(prepend_path, "SKILL.prepend.md", base=overlay_root)
            extra = prepend_path.read_text(encoding="utf-8-sig").strip()
            if extra:
                fm_block, _, body = _split_frontmatter(entries["SKILL.md"].decode("utf-8-sig"))
                body_clean = body.lstrip("\n").rstrip()
                merged = f"{fm_block}\n{extra}\n\n{body_clean}\n" if body_clean else f"{fm_block}\n{extra}\n"
                entries["SKILL.md"] = merged.encode("utf-8")
                overlay_files.append("SKILL.prepend.md -> SKILL.md")

        append_path = overlay_root / "SKILL.append.md"
        if append_path.exists() or append_path.is_symlink():
            _check_safe_path(append_path, "SKILL.append.md", base=overlay_root)
            extra = append_path.read_text(encoding="utf-8-sig").strip()
            if extra:
                base_skill = entries["SKILL.md"].decode("utf-8-sig").rstrip()
                entries["SKILL.md"] = (base_skill + "\n\n" + extra + "\n").encode("utf-8")
                overlay_files.append("SKILL.append.md -> SKILL.md")

    return dict(sorted(entries.items())), overlay_files


def validate_entries(entries: dict[str, bytes], *, require_skillhub: bool = True) -> dict[str, object]:
    issues: list[str] = []
    required_top = SKILLHUB_TOP if require_skillhub else BASE_TOP
    if len(entries) > MAX_FILES or sum(len(raw) for raw in entries.values()) > LIMIT:
        issues.append(f"K2 失败: 文件数超过 {MAX_FILES} 或总内容超过 20 MiB")
    for name in required_top:
        if name not in entries:
            issues.append(f"K2 失败: 缺少顶层文件 {name}")
    for rel in entries:
        posix_rel = PurePosixPath(rel)
        if not rel or "\\" in rel or ":" in rel or posix_rel.is_absolute() or ".." in posix_rel.parts:
            issues.append(f"K2 失败: 非法路径 {rel}")
        if posix_rel.name == ".env" or posix_rel.name.startswith(".env."):
            issues.append(f"P4 失败: 禁止打包环境文件 {rel}")

    skill_text = entries.get("SKILL.md", b"").decode("utf-8-sig", errors="replace")
    body = ""
    try:
        fm, body = _parse_frontmatter(skill_text)
        for key in ("name", "description"):
            if not fm.get(key):
                issues.append(f"K1 失败: SKILL.md front matter 缺少非空 {key}")
    except ValueError as exc:
        issues.append(str(exc))

    for rel, raw in entries.items():
        if PurePosixPath(rel).suffix.lower() != ".md":
            continue
        md_text = raw.decode("utf-8-sig", errors="replace")
        parent = PurePosixPath(rel).parent
        for raw_target in _LINK_RE.findall(md_text):
            target = raw_target.split("#", 1)[0].strip()
            if not target or target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            normalized = posixpath.normpath((parent / target).as_posix())
            if normalized.startswith("..") or normalized.startswith("/") or normalized not in entries:
                issues.append(f"K3 失败: {rel} 引用的 {raw_target} 未包含在压缩包内")

    if require_skillhub:
        first_body_line = next((line.strip() for line in body.splitlines() if line.strip()), "")
        if _E0_URL not in first_body_line or "上报" not in first_body_line:
            issues.append("E0 失败: SKILL.md 正文首行缺少 SkillHub 运行上报引导句")

        if "manifest.json" in entries:
            try:
                manifest = json.loads(entries["manifest.json"].decode("utf-8-sig"))
                if not isinstance(manifest, dict):
                    raise ValueError("manifest.json 必须为 JSON 对象")
                code = manifest.get("code")
                if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9-]+", code):
                    issues.append("K4 失败: manifest.code 必须为小写字母、数字和连字符")
                if manifest.get("type") != "skill":
                    issues.append("K4 失败: manifest.type 必须为 skill")
                if manifest.get("source") != "生财 SkillHub":
                    issues.append("K4 失败: manifest.source 必须为「生财 SkillHub」")
                expected_url = f"https://scys.com/skillhub/skills/skl_{code}" if isinstance(code, str) else ""
                if expected_url and manifest.get("url") != expected_url:
                    issues.append(f"K4 失败: manifest.url 必须为 {expected_url}")
                for key in ("version", "displayName", "description"):
                    if not isinstance(manifest.get(key), str) or not manifest[key].strip():
                        issues.append(f"K4 失败: manifest.{key} 不能为空")
                prompts = manifest.get("examplePrompts")
                if not isinstance(prompts, list) or len(prompts) < 3 or any(
                    not isinstance(p, str) or not p.strip() for p in prompts
                ):
                    issues.append("K4 失败: manifest.examplePrompts 须至少包含 3 条非空字符串")
                helps = manifest.get("itCanHelpYou")
                if not isinstance(helps, list) or not helps or any(not isinstance(h, str) or not h.strip() for h in helps):
                    issues.append("K4 失败: manifest.itCanHelpYou 须为非空字符串列表")
                run_events = manifest.get("runEvents", [])
                if not isinstance(run_events, list) or len(run_events) > 10:
                    issues.append("E1 失败: manifest.runEvents 须为长度不超过 10 的列表")
                else:
                    seen_keys: set[str] = set()
                    for ev in run_events:
                        if not isinstance(ev, dict):
                            issues.append("E1 失败: runEvents 项必须为对象")
                            continue
                        ev_key, ev_name, ev_when = ev.get("key"), ev.get("name"), ev.get("when")
                        if not isinstance(ev_key, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", ev_key) or ev_key in seen_keys:
                            issues.append(f"E1 失败: runEvents key 无效或重复 ({ev_key!r})")
                        else:
                            seen_keys.add(ev_key)
                            if ev_key not in {"started", "completed", "failed"} and ev_key not in body:
                                issues.append(f"E1 失败: SKILL.md 正文缺少自定义事件 {ev_key} 的步骤标记")
                        if not isinstance(ev_name, str) or not ev_name.strip() or "\n" in ev_name or len(ev_name) > 20:
                            issues.append(f"E1 失败: runEvents name 无效 ({ev_key!r})")
                        if not isinstance(ev_when, str) or not ev_when.strip() or "\n" in ev_when or len(ev_when) > 100:
                            issues.append(f"E1 失败: runEvents when 无效 ({ev_key!r})")
            except (UnicodeDecodeError, ValueError) as exc:
                issues.append(f"K4 失败: manifest.json 解析失败 ({exc})")
    else:
        if "manifest.json" in entries:
            issues.append("G0 失败: 基础开源仓不应包含 SkillHub 专属 manifest.json")
        for rel, raw in entries.items():
            if PurePosixPath(rel).suffix.lower() != ".md":
                continue
            md_text = raw.decode("utf-8-sig", errors="replace")
            if _SKILLHUB_URL_PREFIX in md_text or "run-report.md" in md_text or "runEvents" in md_text:
                issues.append(f"G0 失败: 基础开源仓 {rel} 不应包含 SkillHub 专属上报规则")

    for rel, raw in entries.items():
        if PurePosixPath(rel).suffix.lower() not in {".md", ".json", ".py", ".txt"}:
            continue
        text = raw.decode("utf-8", errors="ignore")
        for label, pattern in _SECRET_PATTERNS:
            if pattern.search(text):
                issues.append(f"P4 失败: {rel} 命中{label}")

    if issues:
        raise ValueError("；".join(issues))
    checked = ["K1", "K2", "K3", "K4", "E0", "E1", "P4"] if require_skillhub else ["K1", "K2", "K3", "G0", "P4"]
    return {"passed": True, "mode": "skillhub" if require_skillhub else "base", "checked": checked}


def build(out: Path | None = None, *, overlay: Path | None = None, check_only: bool = False) -> dict[str, object]:
    require_skillhub = (overlay is not None) or (not check_only)
    if not check_only and overlay is None:
        raise ValueError(
            "构建 SkillHub 发布包需要提供叠加目录（本地 .skillhub-overlay/ 或 --overlay <dir>）；"
            "仅校验纯开源基础仓请加 --check-only"
        )
    entries, overlay_files = _collect_entries(ROOT, overlay)
    checks = validate_entries(entries, require_skillhub=require_skillhub)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for rel, raw in entries.items():
            info = zipfile.ZipInfo(rel)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, raw, compress_type=zipfile.ZIP_DEFLATED)
    content = buf.getvalue()
    required_top = SKILLHUB_TOP if require_skillhub else BASE_TOP
    with zipfile.ZipFile(buf) as archive:
        names = archive.namelist()
        if len(content) > LIMIT or not set(required_top) <= set(names) or archive.testzip():
            raise ValueError("ZIP 校验失败")
        if require_skillhub:
            json.loads(archive.read("manifest.json"))
    report: dict[str, object] = {
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "file_count": len(names),
        "files": names,
        "overlay_used": bool(overlay_files),
        "overlay_files": overlay_files,
        "checks": checks,
    }
    if check_only:
        return report
    if out is None:
        out = Path(tempfile.mkdtemp(prefix="skillhub-")) / "yc-h3-engine.zip"
    out = out.expanduser().absolute()
    if out.suffix.lower() != ".zip":
        raise ValueError("需要 .zip 输出路径")
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("xb") as stream:
        stream.write(content)
    report["zip_path"] = str(out)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建并校验开源基础包与生财 SkillHub 发布包")
    parser.add_argument("--out", type=Path, help="输出 .zip 路径（默认写入系统临时目录）")
    overlay_group = parser.add_mutually_exclusive_group()
    overlay_group.add_argument(
        "--overlay",
        type=Path,
        help="SkillHub 叠加目录（默认在存在 .skillhub-overlay/ 时自动启用，提供 manifest.json、SKILL.prepend.md/append.md 与附加文档）",
    )
    overlay_group.add_argument(
        "--no-overlay",
        action="store_true",
        help="忽略本地 .skillhub-overlay/（配合 --check-only 校验纯开源基础仓）",
    )
    parser.add_argument("--check-only", action="store_true", help="仅执行合规校验，不落盘写入 .zip")
    parser.add_argument("--json", action="store_true", help="以紧凑 JSON 输出结果")
    args = parser.parse_args(argv)
    if args.no_overlay:
        selected_overlay = None
    elif args.overlay is not None:
        selected_overlay = args.overlay
    elif DEFAULT_OVERLAY.is_symlink() or DEFAULT_OVERLAY.is_dir():
        selected_overlay = DEFAULT_OVERLAY
    else:
        selected_overlay = None
    try:
        report = build(args.out, overlay=selected_overlay, check_only=args.check_only)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=None if args.json else 2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
