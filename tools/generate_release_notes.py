"""为 GitHub Release 自动生成中文发布说明。

生成策略（双保险）：
1. 优先从仓库根目录的 CHANGELOG.md 提取对应版本（## [vX.Y.Z] 或 ## vX.Y.Z）章节；
2. 若 CHANGELOG.md 中未写该版本章节，则自动从上一个 git tag 到当前提交收集非 merge 提交，
   按 Conventional Commits 前缀分类生成更新列表；
3. 自动附带本次构建产出的下载说明（便携版 ZIP / 安装版 EXE / SHA256SUMS.txt 及文件大小）
   与 Full Changelog 对比链接。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run_git(*args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        return ""
    return res.stdout.strip()


def _resolve_repo_slug(explicit_repo: str | None) -> str:
    if explicit_repo:
        return explicit_repo.strip()
    env_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if env_repo:
        return env_repo
    url = _run_git("config", "--get", "remote.origin.url")
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$", url)
    if m:
        return m.group(1)
    return "quensol/MaaDeltaForce"


def _find_previous_tag(current_tag: str) -> str | None:
    """找到按版本顺序排在 current_tag 之前的最近一个 v* 标签。"""
    raw = _run_git("tag", "-l", "v*", "--sort=-v:refname")
    tags = [t.strip() for t in raw.splitlines() if t.strip()]
    if not tags:
        return None
    if current_tag in tags:
        idx = tags.index(current_tag)
        return tags[idx + 1] if idx + 1 < len(tags) else None
    return tags[0]


def _extract_changelog_section(changelog_path: Path, tag: str, version: str) -> str | None:
    if not changelog_path.is_file():
        return None
    text = changelog_path.read_text(encoding="utf-8")
    candidates = {tag.lower(), version.lower(), f"v{version}".lower()}
    lines = text.splitlines()
    start_idx: int | None = None
    for i, line in enumerate(lines):
        m = re.match(r"^##\s+\[?([^\]\s]+)\]?(?:\s|$)", line.strip())
        if m and m.group(1).lower() in candidates:
            start_idx = i + 1
            break
    if start_idx is None:
        return None

    body_lines: list[str] = []
    for line in lines[start_idx:]:
        if re.match(r"^##\s+", line):
            break
        body_lines.append(line)

    body = "\n".join(body_lines).strip()
    return body or None


_COMMIT_GROUPS: list[tuple[str, tuple[str, ...]]] = [
    ("### ✨ 新增功能", ("feat",)),
    ("### 🐛 问题修复", ("fix",)),
    ("### ⚡ 性能与优化", ("perf", "refactor", "style")),
    ("### 📦 构建与发布", ("build", "ci")),
    ("### 📚 文档与资源", ("docs", "assets")),
    ("### 🔧 其他改动", ("chore", "test", "revert")),
]

_CC_RE = re.compile(r"^(?P<type>[a-zA-Z]+)(?:\((?P<scope>[^)]+)\))?(?P<breaking>!)?:\s*(?P<subject>.+)$")


def _generate_from_git_commits(current_tag: str, prev_tag: str | None) -> str:
    target_ref = current_tag if _run_git("rev-parse", "-q", "--verify", f"refs/tags/{current_tag}") else "HEAD"
    rev_range = f"{prev_tag}..{target_ref}" if prev_tag else target_ref
    raw = _run_git("log", "--no-merges", "--pretty=format:%h%x09%s", rev_range)
    commits = [line.split("\t", 1) for line in raw.splitlines() if "\t" in line]

    if not commits:
        return "### 🔧 更新内容\n- 例行维护与打包发布。"

    grouped: dict[str, list[str]] = {title: [] for title, _ in _COMMIT_GROUPS}
    other_title = _COMMIT_GROUPS[-1][0]

    for sha, subject in commits:
        if subject.lower().startswith("chore(release): bump version"):
            continue
        m = _CC_RE.match(subject)
        if m:
            ctype = m.group("type").lower()
            scope = m.group("scope")
            desc = m.group("subject").strip()
            prefix = f"**{scope}**：" if scope else ""
            item = f"- {prefix}{desc} (`{sha}`)"
            placed = False
            for title, types in _COMMIT_GROUPS:
                if ctype in types:
                    grouped[title].append(item)
                    placed = True
                    break
            if not placed:
                grouped[other_title].append(item)
        else:
            grouped[other_title].append(f"- {subject} (`{sha}`)")

    sections: list[str] = []
    for title, _ in _COMMIT_GROUPS:
        items = grouped[title]
        if items:
            sections.append(title + "\n" + "\n".join(items))

    if not sections:
        return "### 🔧 更新内容\n- 版本号更新与构建发布。"
    return "\n\n".join(sections)


def _format_size(num_bytes: int) -> str:
    mb = num_bytes / (1024 * 1024)
    if mb >= 1:
        return f"{mb:.1f} MB"
    kb = num_bytes / 1024
    return f"{kb:.1f} KB"


def _build_download_section(release_dir: Path, version: str) -> str:
    portable_zip = release_dir / f"MaaDeltaForce-v{version}-win64-portable.zip"
    app_update_zip = release_dir / f"MaaDeltaForce-v{version}-app-update.zip"
    installer_exe = release_dir / f"MaaDeltaForce-Setup-v{version}-win64.exe"
    checksums = release_dir / "SHA256SUMS.txt"

    lines = ["### 📥 下载说明"]
    zip_size = f"（{_format_size(portable_zip.stat().st_size)}）" if portable_zip.is_file() else ""
    lines.append(
        f"- **便携免安装版（推荐）**：`{portable_zip.name}`{zip_size} — 解压后双击 `MaaDeltaForce.exe` 即可运行，内置独立运行环境，无需额外安装 Python 或依赖。"
    )
    if installer_exe.is_file() or not release_dir.exists():
        exe_size = f"（{_format_size(installer_exe.stat().st_size)}）" if installer_exe.is_file() else ""
        lines.append(
            f"- **Windows 安装版**：`{installer_exe.name}`{exe_size} — 按向导安装，支持桌面快捷方式与卸载。"
        )
    if app_update_zip.is_file():
        upd_size = f"（{_format_size(app_update_zip.stat().st_size)}）"
        lines.append(
            f"- **应用内热更包**：`{app_update_zip.name}`{upd_size} — 供软件内置「检查更新」秒级增量升级使用（首次安装请下载上方便携版或安装版）。"
        )
    if checksums.is_file() or not release_dir.exists():
        lines.append(f"- **文件校验**：SHA-256 哈希见 `{checksums.name}`。")
    return "\n".join(lines)


def build_release_notes(
    tag: str,
    version: str,
    release_dir: Path,
    changelog_path: Path,
    repo_slug: str,
) -> str:
    prev_tag = _find_previous_tag(tag)
    changelog_body = _extract_changelog_section(changelog_path, tag, version)
    if changelog_body:
        body = changelog_body
        source = "CHANGELOG.md"
    else:
        body = _generate_from_git_commits(tag, prev_tag)
        source = "git log"

    parts = [
        f"## MaaDeltaForce {tag} 更新说明",
        body,
        "---",
        _build_download_section(release_dir, version),
    ]
    if prev_tag:
        parts.append(
            f"**Full Changelog**: https://github.com/{repo_slug}/compare/{prev_tag}...{tag}"
        )
    else:
        parts.append(f"**Commit History**: https://github.com/{repo_slug}/commits/{tag}")

    print(f"[ReleaseNotes] Generated notes for {tag} from {source} (prev_tag={prev_tag or 'none'})")
    return "\n\n".join(parts) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate GitHub Release notes")
    parser.add_argument("--tag", required=True, help="Release tag, e.g. v1.0.1")
    parser.add_argument("--version", help="Release version without v, e.g. 1.0.1")
    parser.add_argument("--release-dir", default=str(ROOT / "release"), help="Directory containing built artifacts")
    parser.add_argument("--changelog", default=str(ROOT / "CHANGELOG.md"), help="Path to CHANGELOG.md")
    parser.add_argument("--repo", default="", help="GitHub repo slug owner/name")
    parser.add_argument("--output", required=True, help="Output Markdown path")
    args = parser.parse_args()

    tag = args.tag.strip()
    version = (args.version or tag).lstrip("v").strip()
    repo_slug = _resolve_repo_slug(args.repo)

    content = build_release_notes(
        tag=tag,
        version=version,
        release_dir=Path(args.release_dir),
        changelog_path=Path(args.changelog),
        repo_slug=repo_slug,
    )

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    print(f"[ReleaseNotes] Written to {out_path} ({len(content)} chars)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
