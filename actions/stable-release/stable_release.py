#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Cut periodic stable GitHub releases from proven main builds.

Two subcommands:

release
    Pick the newest commit on the release branch that passed its required
    checks (preferring one whose CI build is marked as soaked in
    production), give it a semver tag, and publish a non-prerelease GitHub
    Release marked Latest. Notes list the merged pull requests grouped by
    area, with highlights and build provenance. When a CI prerelease holds
    the packages built from that exact commit, the same files are copied
    into the stable release, so stable binaries are the ones CI tested.

prune
    Delete old development prereleases so the Releases page stays readable.
    Only prereleases whose tag matches --pattern are considered. The newest
    --keep are always kept, and so is any prerelease younger than
    --min-age-days, any prerelease whose notes hold a line "keep: pinned"
    and any prerelease that is the source of a stable release. Git tags are
    kept, so every build stays traceable to its commit.

Every GitHub call goes through the gh CLI, which reads GH_TOKEN.
Standard library only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import OrderedDict
from pathlib import Path

PINNED_RE = re.compile(r"(^|\n)[ \t]*keep: pinned[ \t]*\r?(\n|$)")
STABLE_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
BAD_CONCLUSIONS = {"failure", "timed_out", "startup_failure", "action_required"}
# Conclusions that carry no verdict on the code; a newer run ending this way
# does not replace an older result.
NO_VERDICT_CONCLUSIONS = {"cancelled", "skipped", "stale"}
# Internal host names and addresses never belong in public release notes.
DEFAULT_REDACT = [
    r"\b(?:qc|sm)\d{2}\b",
    r"\bdpslot\d+\b",
    r"\bn1sdp\b",
    r"\brk1\b",
    r"\bcrowpi\d*\b",
    r"(?<![\w.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\w.])",
]
SECTION_ORDER = [
    "Features and changes",
    "Fixes",
    "Performance",
    "Security",
    "Documentation",
    "Tests",
    "CI and packaging",
    "Dependencies",
]
TYPE_SECTIONS = {
    "feat": "Features and changes",
    "feature": "Features and changes",
    "fix": "Fixes",
    "bugfix": "Fixes",
    "hotfix": "Fixes",
    "perf": "Performance",
    "security": "Security",
    "sec": "Security",
    "docs": "Documentation",
    "doc": "Documentation",
    "test": "Tests",
    "tests": "Tests",
    "qa": "Tests",
    "ci": "CI and packaging",
    "build": "CI and packaging",
    "packaging": "CI and packaging",
    "release": "CI and packaging",
    "chore": "CI and packaging",
    "deps": "Dependencies",
    "dependencies": "Dependencies",
}
NOT_HIGHLIGHT = {"Fixes", "Documentation", "Tests", "CI and packaging", "Dependencies"}


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def gh(*args: str, input_text: str | None = None, check: bool = True) -> str:
    proc = subprocess.run(
        ["gh", *args],
        input=input_text,
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])} failed: {proc.stderr.strip()}")
    return proc.stdout


def api(path: str, *extra: str, check: bool = True):
    out = gh("api", path, *extra, check=check)
    return json.loads(out) if out.strip() else None


def api_paged(path: str, limit: int = 5000) -> list:
    """Return every item of a paginated list endpoint (page by page, so it
    works with any gh version)."""
    sep = "&" if "?" in path else "?"
    items: list = []
    page = 1
    while len(items) < limit:
        data = api(f"{path}{sep}per_page=100&page={page}")
        if isinstance(data, dict):
            batch = data.get("check_runs", data.get("statuses", []))
        else:
            batch = data or []
        items.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return items


def parse_time(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def semver(tag: str):
    m = STABLE_TAG_RE.match(tag)
    return tuple(int(x) for x in m.groups()) if m else None


def redact(text: str, patterns: list[str]) -> str:
    for pat in patterns:
        text = re.sub(pat, "[host]", text, flags=re.IGNORECASE)
    return text


# ---------------------------------------------------------------- candidates


class Candidate:
    def __init__(self, commit: dict):
        self.sha: str = commit["sha"]
        self.short = self.sha[:7]
        self.message: str = commit["commit"]["message"]
        self.title = self.message.splitlines()[0] if self.message else ""
        self.date = parse_time(commit["commit"]["committer"]["date"])
        self.parents = [p["sha"] for p in commit.get("parents", [])]
        self.asset_release: dict | None = None
        self.soaked = False
        self.reasons: list[str] = []
        self.green = False
        self.passed: list[str] = []
        self.run_url = ""
        self.tolerated: list[str] = []
        self.tag: str | None = None

    def age_hours(self) -> float:
        return (now_utc() - self.date).total_seconds() / 3600.0


def evaluate_checks(repo: str, cand: Candidate, required: list[str], tolerated: list[str]) -> None:
    # Every run of every check on the commit, not only the newest: a later
    # run that was cancelled or skipped (a superseded tag build, a queue
    # cleared to make room) says nothing about the code and must not hide an
    # earlier result. Per check name, the newest workflow run that finished
    # it with a verdict decides; matrix legs sharing a name in that run must
    # all pass.
    runs = api_paged(f"repos/{repo}/commits/{cand.sha}/check-runs?filter=all")
    by_name: dict[str, dict] = {}
    for run in runs:
        if run.get("status") != "completed" or run.get("conclusion") in NO_VERDICT_CONCLUSIONS:
            continue
        suite = (run.get("check_suite") or {}).get("id")
        by_name.setdefault(run.get("name", ""), {}).setdefault(suite, []).append(run)
    latest: dict[str, dict] = {}
    for name, suites in by_name.items():
        legs = max(suites.values(), key=lambda rs: max((r.get("started_at") or "") for r in rs))
        bad = [r for r in legs if r.get("conclusion") != "success"]
        latest[name] = bad[0] if bad else legs[0]
    if not latest:
        cand.reasons.append("no check runs")
        return
    failing = []
    for name, run in sorted(latest.items()):
        concl = run.get("conclusion")
        if concl in BAD_CONCLUSIONS:
            if any(re.search(t, name) for t in tolerated):
                cand.tolerated.append(name)
            else:
                failing.append(f"{name}={concl}")
    if failing:
        cand.reasons.append("failed checks: " + ", ".join(failing[:6]))
    missing = []
    for pat in required:
        ok = [n for n, r in latest.items() if re.search(pat, n) and r.get("conclusion") == "success"]
        if not ok:
            missing.append(pat)
        cand.passed.extend(ok)
    if missing:
        cand.reasons.append("required checks not passed: " + ", ".join(missing))
    for run in latest.values():
        url = run.get("details_url") or ""
        m = re.search(r"(https://github\.com/[^/]+/[^/]+/actions/runs/\d+)", url)
        if m:
            cand.run_url = m.group(1)
            break
    cand.passed = sorted(set(cand.passed))
    cand.green = not failing and not missing


def find_release_tag_bump(repo: str, cand: Candidate, commits: list[dict], tags_by_sha: dict, allowed: list[str]) -> str | None:
    """Find the version-bump tag that sits directly on top of the candidate.

    Some repositories build every main commit and then commit a version
    bump that carries the next v* tag. That tag's source is the
    candidate's source with only the version files changed, so it names
    the candidate's code exactly.
    """
    for c in commits:
        if cand.sha not in [p["sha"] for p in c.get("parents", [])]:
            continue
        for tag in tags_by_sha.get(c["sha"], []):
            if not semver(tag):
                continue
            cmp = api(f"repos/{repo}/compare/{cand.sha}...{tag}")
            if cmp.get("behind_by", 1) != 0:
                continue
            files = [f["filename"] for f in cmp.get("files", [])]
            if all(f in allowed for f in files):
                return tag
            cand.reasons.append(f"{tag} changes more than {', '.join(allowed)}: {', '.join(files[:5])}")
    return None


def read_version(repo: str, sha: str, version_file: str, version_regex: str) -> str | None:
    data = api(f"repos/{repo}/contents/{version_file}?ref={sha}", check=False)
    if not data or "content" not in data:
        return None
    import base64

    text = base64.b64decode(data["content"]).decode("utf-8", "replace")
    m = re.search(version_regex, text, flags=re.MULTILINE)
    if not m:
        return None
    m2 = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", m.group(1))
    return ".".join(x or "0" for x in m2.groups()) if m2 else None


def next_patch_tag(base: str | None, prev: tuple | None, existing: set[str]) -> str:
    base_t = tuple(int(x) for x in base.split(".")) if base else (0, 1, 0)
    if prev is None or base_t > prev:
        ver = base_t
    else:
        ver = (prev[0], prev[1], prev[2] + 1)
    while f"v{ver[0]}.{ver[1]}.{ver[2]}" in existing:
        ver = (ver[0], ver[1], ver[2] + 1)
    return f"v{ver[0]}.{ver[1]}.{ver[2]}"


# ------------------------------------------------------------------- notes


def area_of(title: str) -> tuple[str, str]:
    """Return (section, area) for a pull request title."""
    t = title.strip()
    m = re.match(r"^([A-Za-z]+)(?:\(([^)]{1,40})\))?!?:\s", t)
    if m:
        kind = m.group(1).lower()
        scope = (m.group(2) or "").strip().lower()
        if kind in TYPE_SECTIONS:
            return TYPE_SECTIONS[kind], scope
        return "", kind if not scope else f"{kind}"
    m = re.match(r"^([A-Za-z][A-Za-z0-9_./ -]{0,28}?)(?:\s*\([^)]{1,40}\))?:\s", t)
    if m:
        a = m.group(1).strip().lower()
        if a in TYPE_SECTIONS:
            return TYPE_SECTIONS[a], ""
        return "", a
    low = t.lower()
    if low.startswith(("fix ", "fix:", "fixes ", "correct ")):
        return "Fixes", ""
    if low.startswith(("bump ", "update dependency", "build(deps)")):
        return "Dependencies", ""
    return "", ""


def parse_generated(body: str, repo: str) -> list[dict]:
    prs = []
    line_re = re.compile(
        r"^\* (?P<title>.*?) by @(?P<author>[A-Za-z0-9-]+(?:\[bot\])?) in "
        r"https://github\.com/" + re.escape(repo) + r"/pull/(?P<num>\d+)\s*$"
    )
    for line in body.splitlines():
        m = line_re.match(line.strip())
        if m:
            prs.append({"title": m.group("title"), "number": int(m.group("num")), "author": m.group("author")})
    return prs


def merged_prs_until(repo: str, branch: str, until: dt.datetime) -> list[dict]:
    """Pull requests merged into ``branch`` no later than ``until``, newest
    first (the order GitHub's generated notes use)."""
    pulls = api_paged(f"repos/{repo}/pulls?state=closed&base={branch}&sort=created&direction=desc", limit=2000)
    prs = []
    for p in pulls:
        merged = p.get("merged_at")
        if not merged or parse_time(merged) > until:
            continue
        prs.append({"title": p["title"], "number": p["number"], "author": p["user"]["login"], "merged": parse_time(merged)})
    prs.sort(key=lambda p: p["merged"], reverse=True)
    for p in prs:
        del p["merged"]
    return prs


def group_prs(prs: list[dict]) -> "OrderedDict[str, list[dict]]":
    by_section: dict[str, list[dict]] = {}
    by_area: dict[str, list[dict]] = {}
    for pr in prs:
        if pr["author"].endswith("[bot]") and pr["author"].startswith("dependabot"):
            by_section.setdefault("Dependencies", []).append(pr)
            continue
        section, area = area_of(pr["title"])
        if section:
            by_section.setdefault(section, []).append(pr)
        elif area:
            by_area.setdefault(area, []).append(pr)
        else:
            by_section.setdefault("Features and changes", []).append(pr)
    out: "OrderedDict[str, list[dict]]" = OrderedDict()
    # Areas with two or more pull requests get a section of their own,
    # largest first; single ones join the general section.
    for area, items in sorted(by_area.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        if len(items) >= 2:
            out[f"Area: {area}"] = items
        else:
            by_section.setdefault("Features and changes", []).extend(items)
    ordered: "OrderedDict[str, list[dict]]" = OrderedDict()
    for name in SECTION_ORDER:
        if name == "Features and changes":
            ordered.update(out)
        if by_section.get(name):
            ordered[name] = by_section[name]
    for name, items in by_section.items():
        if name not in ordered:
            ordered[name] = items
    return ordered


def render_notes(args, repo: str, tag: str, cand: Candidate, prev_tag: str | None, prev_date, prs: list[dict], assets: list[dict], soak_note: str) -> str:
    name = args.name
    lines: list[str] = []
    lines.append(f"{name} {tag} is a stable release of the {args.branch} branch, cut from a build that passed all of its required checks.")
    lines.append("")
    lines.append("## Highlights")
    lines.append("")
    if args.highlights_file and Path(args.highlights_file).is_file() and Path(args.highlights_file).read_text().strip():
        lines.append(Path(args.highlights_file).read_text().strip())
    else:
        grouped = group_prs(prs)
        since = f" since {prev_tag} ({prev_date:%d %b %Y})" if prev_tag else ""
        if prs:
            top = [f"{k.removeprefix('Area: ')} ({len(v)})" for k, v in grouped.items() if k.startswith("Area: ")][:5]
            sentence = f"{len(prs)} pull request{'s' if len(prs) != 1 else ''} merged{since}."
            if top:
                sentence += " Most active areas: " + ", ".join(top) + "."
            lines.append(sentence)
            picks = []
            for k, v in grouped.items():
                if k in NOT_HIGHLIGHT or re.search(r"\b(ci|tests?|docs?|qa)\b", k.lower()):
                    continue
                picks.extend(p for p in v if not re.search(r"\b(flak\w*|tests?|typo|wip)\b", p["title"], re.IGNORECASE))
            picks.sort(key=lambda p: -p["number"])
            if picks:
                lines.append("")
                for pr in picks[:8]:
                    lines.append(f"- {pr['title']} (#{pr['number']})")
        else:
            lines.append(f"No pull requests were merged{since}; this release refreshes the stable build.")
    lines.append("")
    lines.append("## Provenance")
    lines.append("")
    lines.append(f"- Source: commit [`{cand.short}`](https://github.com/{repo}/commit/{cand.sha}) on `{args.branch}`, {cand.date:%d %b %Y %H:%M} UTC.")
    if tag_points_elsewhere(cand, tag):
        lines.append(f"- The `{tag}` tag is the version-bump commit directly on top of `{cand.short}`; the source is identical apart from the version number.")
    if cand.passed:
        shown = ", ".join(f"`{p}`" for p in cand.passed[:12])
        more = f" and {len(cand.passed) - 12} more" if len(cand.passed) > 12 else ""
        run = f" ([CI run]({cand.run_url}))" if cand.run_url else ""
        lines.append(f"- Checks passed: {shown}{more}{run}.")
    if soak_note:
        lines.append(f"- {soak_note}")
    if assets:
        src = cand.asset_release["tag_name"] if cand.asset_release else ""
        lines.append(f"- Binaries: copied unchanged from the CI build prerelease `{src}`, so they are the files CI built and tested for this commit. Their file names carry that build's version.")
    else:
        lines.append("- Downloads: the source code archives below. Build instructions are in the README.")
    if assets:
        lines.append("")
        lines.append("SHA-256:")
        lines.append("")
        lines.append("```")
        for a in assets:
            if not a.get("meta"):
                lines.append(f"{a['sha256']}  {a['name']}")
        lines.append("```")
    lines.append("")
    lines.append("## Changes")
    lines.append("")
    if prs:
        for section, items in group_prs(prs).items():
            lines.append(f"### {section.removeprefix('Area: ')} ({len(items)})")
            lines.append("")
            for pr in sorted(items, key=lambda p: -p["number"]):
                lines.append(f"- {pr['title']} (#{pr['number']})")
            lines.append("")
    else:
        lines.append("No merged pull requests in this range.")
        lines.append("")
    if prev_tag:
        lines.append(f"**Full changelog**: https://github.com/{repo}/compare/{prev_tag}...{tag}")
    else:
        lines.append(f"**Full history**: https://github.com/{repo}/commits/{tag}")
    if args.asset_release_pattern:
        lines.append("")
        lines.append("Development builds of newer commits stay available as prereleases.")
    return redact("\n".join(lines), args.redact)


def tag_points_elsewhere(cand: Candidate, tag: str) -> bool:
    return getattr(cand, "tag_sha", cand.sha) != cand.sha


# ----------------------------------------------------------------- release


def cmd_release(args) -> int:
    repo = args.repo
    summary: list[str] = []

    releases = api_paged(f"repos/{repo}/releases")
    stable = [r for r in releases if not r["draft"] and not r["prerelease"] and semver(r["tag_name"])]
    stable.sort(key=lambda r: semver(r["tag_name"]), reverse=True)
    released_tags = {r["tag_name"] for r in releases}
    prev = stable[0] if stable else None
    prev_tag = prev["tag_name"] if prev else None
    prev_sha = None
    prev_date = None
    if prev:
        c = api(f"repos/{repo}/commits/{prev_tag}")
        prev_sha = c["sha"]
        prev_date = parse_time(c["commit"]["committer"]["date"])
        log(f"Newest stable release: {prev_tag} ({prev_sha[:7]}, {prev_date:%Y-%m-%d})")
    else:
        log("No stable release yet.")
    if args.make_latest and prev:
        latest = api(f"repos/{repo}/releases/latest", check=False)
        if latest and latest.get("tag_name") != prev_tag:
            log(f"Note: GitHub currently marks {latest.get('tag_name')} as Latest.")

    tags = api_paged(f"repos/{repo}/tags")
    tags_by_sha: dict[str, list[str]] = {}
    for t in tags:
        tags_by_sha.setdefault(t["commit"]["sha"], []).append(t["name"])
    existing_tags = {t["name"] for t in tags}

    commits = api(f"repos/{repo}/commits?sha={args.branch}&per_page={args.max_commits}")
    asset_re = re.compile(args.asset_release_pattern) if args.asset_release_pattern else None
    asset_by_sha: dict[str, dict] = {}
    if asset_re:
        for r in sorted(releases, key=lambda r: r["created_at"], reverse=True):
            if r["draft"] or not asset_re.search(r["tag_name"]):
                continue
            tc = r.get("target_commitish") or ""
            if re.fullmatch(r"[0-9a-f]{40}", tc):
                asset_by_sha.setdefault(tc, r)

    candidates: list[Candidate] = []
    reached_prev = False
    for c in commits:
        if prev_sha and c["sha"] == prev_sha:
            reached_prev = True
            break
        cand = Candidate(c)
        if args.skip_title and re.search(args.skip_title, cand.title):
            continue
        if args.sha and not cand.sha.startswith(args.sha):
            continue
        candidates.append(cand)
    if prev_sha and not reached_prev and not args.sha:
        log(f"Note: {prev_tag} is older than the newest {args.max_commits} commits; considering those only.")

    if args.sha and not candidates:
        log(f"::error::{args.sha} is not among the newest {args.max_commits} commits of {args.branch} after {prev_tag}")
        return 1

    chosen: Candidate | None = None
    soaked_pick: Candidate | None = None
    plain_pick: Candidate | None = None
    evaluated = 0
    for cand in candidates:
        if evaluated >= args.max_candidates:
            break
        evaluated += 1
        cand.asset_release = asset_by_sha.get(cand.sha)
        if cand.asset_release and args.soak_marker:
            body = cand.asset_release.get("body") or ""
            cand.soaked = re.search(args.soak_marker, body) is not None
        if args.require_assets and not cand.asset_release:
            cand.reasons.append("no CI build prerelease with packages")
            summary.append(f"- `{cand.short}` {cand.title[:80]}: skipped ({'; '.join(cand.reasons)})")
            continue
        evaluate_checks(repo, cand, args.required_check, args.tolerated_check)
        age_ok = cand.age_hours() >= args.min_age_hours or bool(args.sha)
        if not age_ok:
            cand.reasons.append(f"only {cand.age_hours():.0f} h on {args.branch} (minimum {args.min_age_hours} h)")
        # Tag resolution.
        tag = None
        if cand.green and age_ok:
            if args.tag:
                tag = args.tag
            elif args.tag_scheme == "bump-tag":
                tag = find_release_tag_bump(repo, cand, commits, tags_by_sha, args.bump_files)
                if not tag:
                    cand.reasons.append("no version-bump tag directly on top of it yet")
            else:
                base = read_version(repo, cand.sha, args.version_file, args.version_regex) if args.version_file else None
                tag = next_patch_tag(base, semver(prev_tag) if prev_tag else None, existing_tags)
            if tag and tag in released_tags:
                cand.reasons.append(f"{tag} already has a release")
                tag = None
        cand.tag = tag
        status = "eligible" if tag else "skipped"
        mark = " [soaked]" if cand.soaked else ""
        detail = f" -> {tag}" if tag else f" ({'; '.join(cand.reasons) or 'not eligible'})"
        summary.append(f"- `{cand.short}`{mark} {cand.title[:80]}: {status}{detail}")
        log(summary[-1])
        if tag:
            if cand.soaked and soaked_pick is None:
                soaked_pick = cand
                break
            if plain_pick is None:
                plain_pick = cand
                if not args.soak_marker or args.sha:
                    break

    chosen = soaked_pick or (None if args.require_soak else plain_pick)
    if chosen is None:
        msg = f"No new stable release for {repo}: no eligible commit after {prev_tag or 'the start'}."
        log(msg)
        write_summary(args, [f"### {args.name}: no stable release this time", "", msg, "", "Candidates:", *summary])
        return 0

    tag = chosen.tag
    if tag in existing_tags:
        tsha = next(t["commit"]["sha"] for t in tags if t["name"] == tag)
        chosen.tag_sha = tsha
    why = "soaked in production" if chosen.soaked else f"newest green commit at least {args.min_age_hours} h old"
    log(f"Chosen: {chosen.short} -> {tag} ({why})")

    soak_note = ""
    if chosen.soaked and chosen.asset_release:
        soak_note = (
            f"Soak: this build (`{chosen.asset_release['tag_name']}`) is the one running in production; "
            f"it was preferred over newer, unproven builds."
        )
    else:
        soak_note = f"Soak: on `{args.branch}` for {chosen.age_hours() / 24:.1f} days before release, with no failed checks."
    if chosen.tolerated:
        soak_note += " Non-blocking checks that did not pass (publishing steps, not tests): " + ", ".join(f"`{t}`" for t in chosen.tolerated) + "."
        soak_note = soak_note.replace(", with no failed checks.", ", with no failed tests.")

    if prev_tag:
        gen = api(
            f"repos/{repo}/releases/generate-notes",
            "-X", "POST",
            "-f", f"tag_name={tag}",
            "-f", f"target_commitish={getattr(chosen, 'tag_sha', chosen.sha)}",
            "-f", f"previous_tag_name={prev_tag}",
        )
        prs = parse_generated(gen.get("body", ""), repo)
    else:
        # Without previous_tag_name GitHub starts from its own idea of the
        # last release, which may be a development prerelease of this same
        # commit (an empty range). A first stable release covers everything
        # merged into the branch up to the chosen commit.
        prs = merged_prs_until(repo, args.branch, chosen.date)

    with tempfile.TemporaryDirectory(prefix="stable-release-") as tmp:
        tmpdir = Path(tmp)
        assets: list[dict] = []
        if chosen.asset_release and chosen.asset_release.get("assets"):
            assets = download_assets(repo, chosen.asset_release, tmpdir, args)
        notes = render_notes(args, repo, tag, chosen, prev_tag, prev_date, prs, assets, soak_note)
        notes_path = tmpdir / "notes.md"
        notes_path.write_text(notes)
        if args.notes_out:
            Path(args.notes_out).write_text(notes)
        title = f"{args.name} {tag}"
        write_summary(
            args,
            [
                f"### {args.name}: {'would release' if args.dry_run else 'released'} {tag}",
                "",
                f"Commit `{chosen.short}` ({why}); {len(prs)} pull requests since {prev_tag or 'the start'}; {len(assets)} binary assets.",
                "",
                "Candidates:",
                *summary,
            ],
        )
        if args.dry_run:
            print(notes)
            log(f"Dry run: would create {title} at {chosen.sha} with {len(assets)} assets.")
            return 0
        publish(repo, tag, chosen, title, notes_path, assets, tag in existing_tags, args)
    log(f"Published {title}: https://github.com/{repo}/releases/tag/{tag}")
    return 0


def download_assets(repo: str, release: dict, tmpdir: Path, args) -> list[dict]:
    names = [a["name"] for a in release["assets"]]
    if args.asset_pattern:
        names = [n for n in names if re.search(args.asset_pattern, n)]
    if not names:
        return []
    dl = tmpdir / "assets"
    dl.mkdir()
    gh("release", "download", release["tag_name"], "-R", repo, "-D", str(dl), *sum((["-p", n] for n in names), []))
    out = []
    digests = {a["name"]: (a.get("digest") or "") for a in release["assets"]}
    for n in sorted(names):
        p = dl / n
        h = hashlib.sha256(p.read_bytes()).hexdigest()
        want = digests.get(n, "")
        if want.startswith("sha256:") and want[7:] != h:
            raise RuntimeError(f"{n}: SHA-256 {h} does not match the source release digest {want}")
        out.append({"name": n, "path": p, "sha256": h})
    sums = dl / "SHA256SUMS.txt"
    sums.write_text("".join(f"{a['sha256']}  {a['name']}\n" for a in out))
    log(f"Copied {len(out)} assets from {release['tag_name']} (SHA-256 verified where GitHub records a digest).")
    return out + [{"name": sums.name, "path": sums, "sha256": hashlib.sha256(sums.read_bytes()).hexdigest(), "meta": True}]


def publish(repo: str, tag: str, cand: Candidate, title: str, notes_path: Path, assets: list[dict], tag_exists: bool, args) -> None:
    # Create a draft first so the public never sees a release without its
    # files; publish and mark Latest only once every upload succeeded.
    create = ["release", "create", tag, "-R", repo, "--title", title, "--notes-file", str(notes_path), "--draft"]
    if tag_exists:
        create.append("--verify-tag")
    else:
        create += ["--target", cand.sha]
    gh(*create)
    try:
        files = [str(a["path"]) for a in assets]
        if files:
            gh("release", "upload", tag, "-R", repo, *files)
        edit = ["release", "edit", tag, "-R", repo, "--draft=false", "--prerelease=false"]
        edit.append("--latest" if args.make_latest else "--latest=false")
        gh(*edit)
    except Exception:
        log("::error::Publishing failed; removing the draft so a rerun starts clean.")
        gh("release", "delete", tag, "-R", repo, "--yes", check=False)
        raise


def write_summary(args, lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    text = redact("\n".join(lines) + "\n", args.redact)
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)


# ------------------------------------------------------------------- prune


def cmd_prune(args) -> int:
    repo = args.repo
    pat = re.compile(args.pattern)
    releases = api_paged(f"repos/{repo}/releases")
    stable_bodies = "\n".join((r.get("body") or "") for r in releases if not r["prerelease"] and not r["draft"])
    devs = [r for r in releases if r["prerelease"] and not r["draft"] and pat.search(r["tag_name"])]
    devs.sort(key=lambda r: r["created_at"], reverse=True)
    cutoff = now_utc() - dt.timedelta(days=args.min_age_days)
    protected = set(args.protect or [])
    doomed = []
    for i, r in enumerate(devs):
        tag = r["tag_name"]
        if i < args.keep or tag in protected:
            continue
        if PINNED_RE.search(r.get("body") or ""):
            continue
        if parse_time(r["created_at"]) > cutoff:
            continue
        if f"`{tag}`" in stable_bodies:
            continue  # the source of a stable release
        doomed.append(tag)
    pinned = sum(1 for r in devs if PINNED_RE.search(r.get("body") or ""))
    log(f"{len(devs)} prereleases match {args.pattern} ({pinned} pinned); keeping the newest {args.keep}, every pinned one and any younger than {args.min_age_days} days.")
    log(f"Would delete {len(doomed)}: {' '.join(doomed) or 'none'}")
    write_summary(args, [f"### Prerelease retention", "", f"{len(devs)} matching prereleases, {pinned} pinned, {len(doomed)} to delete{' (dry run)' if args.dry_run else ''}: {' '.join(doomed) or 'none'}"])
    if args.dry_run or not doomed:
        return 0
    failed = 0
    for tag in doomed:
        cur = api(f"repos/{repo}/releases/tags/{tag}", check=False)
        if not cur or not cur.get("prerelease") or PINNED_RE.search(cur.get("body") or ""):
            log(f"Keeping {tag}: it changed since the listing.")
            continue
        # The git tag stays, so the build remains traceable to its commit.
        proc = subprocess.run(["gh", "release", "delete", tag, "-R", repo, "--yes"], capture_output=True, text=True)
        if proc.returncode == 0:
            log(f"Deleted prerelease {tag} (tag kept)")
        else:
            log(f"::warning::Could not delete {tag}: {proc.stderr.strip()}")
            failed = 1
    return failed


# -------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("release", help="cut a stable release")
    r.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"), required=not os.environ.get("GITHUB_REPOSITORY"))
    r.add_argument("--name", required=True, help="product name used in the release title")
    r.add_argument("--branch", default="main")
    r.add_argument("--required-check", action="append", default=[], help="regex; at least one check run matching it must have succeeded (repeatable)")
    r.add_argument("--tolerated-check", action="append", default=[], help="regex of check runs whose failure does not block a release (repeatable)")
    r.add_argument("--asset-release-pattern", default="", help="regex of CI prerelease tags whose packages are copied when they target the chosen commit")
    r.add_argument("--asset-pattern", default="", help="regex of asset names to copy (default: all)")
    r.add_argument("--require-assets", action="store_true", help="only commits with a CI build prerelease are candidates")
    r.add_argument("--soak-marker", default="", help="regex; a CI build prerelease whose notes match it counts as soaked in production and is preferred")
    r.add_argument("--require-soak", action="store_true", help="release only a soaked build")
    r.add_argument("--min-age-hours", type=float, default=48.0)
    r.add_argument("--tag-scheme", choices=["bump-tag", "next-patch"], default="next-patch")
    r.add_argument("--bump-files", nargs="*", default=["Cargo.toml", "Cargo.lock"], help="files a version-bump commit may change (bump-tag scheme)")
    r.add_argument("--version-file", default="", help="file holding the version (next-patch scheme)")
    r.add_argument("--version-regex", default=r'^version\s*=\s*"([^"]+)"')
    r.add_argument("--skip-title", default=r"^chore: bump version ", help="regex of commit titles that are never candidates")
    r.add_argument("--sha", default="", help="release this commit (manual dispatch); checks still apply")
    r.add_argument("--tag", default="", help="tag to use instead of the scheme's choice")
    r.add_argument("--highlights-file", default="")
    r.add_argument("--notes-out", default="")
    r.add_argument("--no-latest", dest="make_latest", action="store_false")
    r.add_argument("--max-commits", type=int, default=100)
    r.add_argument("--max-candidates", type=int, default=25)
    r.add_argument("--redact", action="append", default=list(DEFAULT_REDACT))
    r.add_argument("--dry-run", action="store_true")
    r.set_defaults(func=cmd_release)

    q = sub.add_parser("prune", help="delete old development prereleases")
    q.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"), required=not os.environ.get("GITHUB_REPOSITORY"))
    q.add_argument("--pattern", required=True, help="regex of prerelease tags to consider")
    q.add_argument("--keep", type=int, default=20)
    q.add_argument("--min-age-days", type=float, default=30.0)
    q.add_argument("--protect", nargs="*", default=["latest", "latest-main"])
    q.add_argument("--redact", action="append", default=list(DEFAULT_REDACT))
    q.add_argument("--dry-run", action="store_true")
    q.set_defaults(func=cmd_prune)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
