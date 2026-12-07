#!/usr/bin/env python3
"""Audit the declared release surfaces for a project.

The manifest is TOML. The audit is deliberately conservative: a missing
required surface fails the release gate; an optional surface may be absent.
Network checks are opt-in with --online (or online = true in the manifest).
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

MAX_HTML_BYTES = 4 * 1024 * 1024
LIFECYCLES = ("development", "staging", "live", "archived")
PRELAUNCH = ("development", "staging")
STORE_LINK = re.compile(r"(?:apps\.apple\.com|testflight\.apple\.com|gumroad\.com/l/)", re.I)
AVAILABILITY_CLAIM = re.compile(r"\b(?:out now|available now|buy now|download now|on the App Store now)\b", re.I)
NOT_AVAILABLE = re.compile(
    r"(?:not (?:yet )?(?:available|on the App Store|released)|in development|coming soon"
    r"|isn'?t (?:out|available)|is not out|hasn'?t (?:shipped|launched)|not yet shipped)",
    re.I,
)
USER_AGENT = "ConductorSurfaceAudit/1.0"


def load_manifest(path: str | Path) -> dict[str, Any]:
    with Path(path).open("rb") as handle:
        data = tomllib.load(handle)
    if not isinstance(data.get("surfaces"), dict):
        raise ValueError("manifest needs a [surfaces.<name>] table")
    return data


def _text(value: Any) -> str:
    return str(value or "")


def _path(root: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else root / path


def _result(name: str, spec: dict[str, Any], status: str, reasons: list[str], notes: list[str] | None = None) -> dict[str, Any]:
    return {
        "surface": name,
        "required": bool(spec.get("required", False)),
        "status": status,
        "reasons": reasons,
        "notes": notes or [],
    }


def _check_website(name: str, spec: dict[str, Any], version: str, online: bool) -> dict[str, Any]:
    required = bool(spec.get("required", False))
    url = _text(spec.get("url"))
    if not url:
        return _result(name, spec, "fail" if required else "skip", ["no url configured"])
    if not online and not spec.get("online", False):
        return _result(name, spec, "skip", ["offline; website check skipped"])

    expected = [str(item).replace("{version}", version) for item in spec.get("contains", []) or []]
    try:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=20) as response:
            status = getattr(response, "status", 200)
            body = response.read(MAX_HTML_BYTES).decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return _result(name, spec, "fail", [f"request failed: {error}"])

    if status != 200:
        return _result(name, spec, "fail", [f"HTTP {status}"])
    missing = [item for item in expected if item not in body]
    if missing:
        return _result(name, spec, "fail", [f"missing text: {item!r}" for item in missing])
    return _result(name, spec, "pass", [], [f"HTTP 200; {len(expected)} required strings present"])


def _check_github_pages(name: str, spec: dict[str, Any], root: Path, lifecycle: str) -> dict[str, Any]:
    required = bool(spec.get("required", False))
    path_value = _text(spec.get("path", "docs/index.html"))
    path = _path(root, path_value)
    if not path.exists():
        return _result(name, spec, "fail" if required else "skip", [f"missing {path_value}"])
    if path.stat().st_size < int(spec.get("min_bytes", 0)):
        return _result(name, spec, "fail", [f"{path_value} is smaller than min_bytes"])
    text = path.read_text(encoding="utf-8", errors="replace")
    missing = [marker for marker in spec.get("markers", []) or [] if marker not in text]
    if missing:
        return _result(name, spec, "fail", [f"missing marker: {marker!r}" for marker in missing])

    page_noindex = bool(
        re.search(r'<meta[^>]+name=["\']robots["\'][^>]*content=["\'][^"\']*noindex', text, re.I)
    )
    noindex_expected = spec.get("noindex")
    reasons = []
    if noindex_expected is True and not page_noindex:
        reasons.append("noindex is required but the page is indexable")
    if noindex_expected is False and page_noindex:
        reasons.append("noindex is forbidden on a live page")
    if lifecycle in PRELAUNCH and not page_noindex:
        reasons.append(f"lifecycle {lifecycle} requires noindex on the page")
    if lifecycle == "live" and page_noindex:
        reasons.append("lifecycle live must not set noindex")
    if reasons:
        return _result(name, spec, "fail", reasons)
    return _result(name, spec, "pass", [], [f"{path_value} has all markers"])


def _prelaunch_reasons(text: str) -> list[str]:
    """Development copy sells the idea, never a product someone can buy yet."""
    reasons = []
    match = STORE_LINK.search(text)
    if match:
        reasons.append(f"prelaunch copy links to a live store: {match.group(0)}")
    claim = AVAILABILITY_CLAIM.search(text)
    if claim:
        reasons.append(f"prelaunch copy claims availability: {claim.group(0)!r}")
    if not NOT_AVAILABLE.search(text):
        reasons.append("prelaunch copy must say the product is not yet available")
    return reasons


def _check_blog(name: str, spec: dict[str, Any], root: Path, run_checks: bool, lifecycle: str = "live") -> dict[str, Any]:
    required = bool(spec.get("required", False))
    path_value = _text(spec.get("path"))
    if not path_value:
        return _result(name, spec, "fail" if required else "skip", ["no path configured"])
    path = _path(root, path_value)
    if not path.exists():
        return _result(name, spec, "fail" if required else "skip", [f"missing {path_value}"])
    text = path.read_text(encoding="utf-8", errors="replace")
    words = len(text.split())
    if words < int(spec.get("min_words", 0)):
        return _result(name, spec, "fail", [f"{words} words; need {spec.get('min_words')}"])
    reasons = _prelaunch_reasons(text) if lifecycle in PRELAUNCH else []
    if reasons:
        return _result(name, spec, "fail", reasons)
    check = _text(spec.get("check"))
    if check and run_checks:
        completed = subprocess.run(check, shell=True, cwd=root, capture_output=True, text=True, timeout=300)
        if completed.returncode != 0:
            return _result(name, spec, "fail", [f"check failed: {check}"], [completed.stdout[-400:], completed.stderr[-400:]])
    return _result(name, spec, "pass", [], [f"{words} words"] + ([f"check passed: {check}"] if check and run_checks else []))


def _check_social(name: str, spec: dict[str, Any], root: Path, lifecycle: str = "live") -> dict[str, Any]:
    required = bool(spec.get("required", False))
    path_value = _text(spec.get("draft"))
    if not path_value:
        return _result(name, spec, "fail" if required else "skip", ["no draft configured"])
    path = _path(root, path_value)
    if not path.exists():
        return _result(name, spec, "fail" if required else "skip", [f"missing {path_value}"])
    try:
        draft = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return _result(name, spec, "fail", [f"cannot parse {path_value}: {error}"])
    takeaway = _text(draft.get("takeaway"))
    low = int(spec.get("takeaway_min", 12))
    high = int(spec.get("takeaway_max", 200))
    reasons = []
    if not (low <= len(takeaway) <= high):
        reasons.append(f"takeaway length {len(takeaway)} outside {low}-{high}")
    if "http://" in takeaway or "https://" in takeaway:
        reasons.append("takeaway contains a URL")
    posts = draft.get("posts") or draft.get("thread") or []
    if isinstance(posts, str):
        posts = [posts]
    joined = "\n".join(_text(post) for post in posts)
    if not joined.strip():
        reasons.append("no posts")
    if takeaway and takeaway not in joined:
        reasons.append("takeaway does not appear in the thread")
    if lifecycle in PRELAUNCH:
        reasons.extend(_prelaunch_reasons(joined))
    if reasons:
        return _result(name, spec, "fail" if required else "skip", reasons)
    return _result(name, spec, "pass", [], ["takeaway and posts look valid"])


def _check_trailer(name: str, spec: dict[str, Any], root: Path, lifecycle: str) -> dict[str, Any]:
    required = bool(spec.get("required", False))
    directory = _text(spec.get("directory", "assets/trailer"))
    formats = spec.get("formats") or ["landscape", "portrait", "square"]
    manifest_path = _path(root, f"{directory}/trailer-manifest.json")
    if not manifest_path.exists():
        return _result(name, spec, "fail" if required else "skip", [f"missing {directory}/trailer-manifest.json"])
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return _result(name, spec, "fail", [f"cannot parse trailer manifest: {error}"])

    reasons = []
    if _text(manifest.get("lifecycle")).lower() != lifecycle:
        reasons.append(f"trailer lifecycle {manifest.get('lifecycle')!r} does not match {lifecycle!r}")
    minimum = float(spec.get("min_seconds", 10))
    maximum = float(spec.get("max_seconds", 120))
    rendered = manifest.get("formats") or {}
    for fmt in formats:
        entry = rendered.get(fmt)
        if not isinstance(entry, dict):
            reasons.append(f"missing rendered format {fmt!r}")
            continue
        file_name = _text(entry.get("file", f"{fmt}.mp4"))
        path = _path(root, f"{directory}/{file_name}")
        if not path.exists():
            reasons.append(f"missing {directory}/{file_name}")
            continue
        expected = _text(entry.get("sha256"))
        if expected:
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            if actual != expected:
                reasons.append(f"{file_name} sha256 does not match the manifest")
        seconds = float(entry.get("seconds", 0))
        if seconds < minimum or seconds > maximum:
            reasons.append(f"{file_name} is {seconds}s; expected {minimum}-{maximum}s")
        poster_name = _text(entry.get("poster"))
        if poster_name and not _path(root, f"{directory}/{poster_name}").exists():
            reasons.append(f"missing poster {directory}/{poster_name}")
    if lifecycle in PRELAUNCH:
        reasons.extend(_prelaunch_reasons(" ".join(_text(text) for text in manifest.get("captions", []))))
    if reasons:
        return _result(name, spec, "fail", reasons)
    seconds = max((float(rendered.get(fmt, {}).get("seconds", 0)) for fmt in formats), default=0)
    return _result(name, spec, "pass", [], [f"{len(formats)} format(s), {seconds:g}s"])


def _check_packaging(name: str, spec: dict[str, Any], root: Path) -> dict[str, Any]:
    required = bool(spec.get("required", False))
    artifacts = list(spec.get("artifacts", []) or [])
    if not artifacts:
        return _result(name, spec, "fail" if required else "skip", ["no artifacts configured"])
    missing = []
    found = []
    for pattern in artifacts:
        matches = glob.glob(str(_path(root, pattern)))
        if not matches:
            missing.append(pattern)
        found.extend(matches)
    reasons = [f"missing artifact: {item}" for item in missing]
    if spec.get("checksums", False) and found:
        sums = root / "SHA256SUMS"
        sums_text = sums.read_text(encoding="utf-8", errors="replace") if sums.exists() else ""
        for item in found:
            path = Path(item)
            if not path.with_name(path.name + ".sha256").exists() and path.name not in sums_text:
                reasons.append(f"missing checksum for {path.name}")
    if reasons:
        return _result(name, spec, "fail" if required else "skip", reasons)
    return _result(name, spec, "pass", [], [f"{len(found)} artifact(s) present"])


def _check_app_store(name: str, spec: dict[str, Any], root: Path, run_checks: bool) -> dict[str, Any]:
    required = bool(spec.get("required", False))
    metadata_value = _text(spec.get("metadata"))
    if not metadata_value:
        return _result(name, spec, "fail" if required else "skip", ["no metadata path configured"])
    metadata = _path(root, metadata_value)
    if not metadata.exists():
        return _result(name, spec, "fail" if required else "skip", [f"missing {metadata_value}"])
    notes = [f"metadata present: {metadata_value}"]
    check = _text(spec.get("check"))
    if check and run_checks:
        completed = subprocess.run(check, shell=True, cwd=root, capture_output=True, text=True, timeout=300)
        if completed.returncode != 0:
            return _result(name, spec, "fail", [f"check failed: {check}"], [completed.stdout[-400:], completed.stderr[-400:]])
        notes.append(f"check passed: {check}")
    elif spec.get("version") or spec.get("build"):
        notes.append("version/build supplied; add a check command to verify them against App Store Connect")
    return _result(name, spec, "pass", [], notes)



def _check_gumroad(name: str, spec: dict[str, Any], root: Path, version: str, online: bool) -> dict[str, Any]:
    required = bool(spec.get("required", False))
    reasons: list[str] = []
    notes: list[str] = []
    url = _text(spec.get("url"))
    if not url:
        reasons.append("no product url configured")
    elif not online and not spec.get("online", False):
        notes.append("offline; product page check skipped")
    else:
        expected = [str(item).replace("{version}", version) for item in spec.get("contains", []) or []]
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=20) as response:
                status = getattr(response, "status", 200)
                body = response.read(MAX_HTML_BYTES).decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            reasons.append(f"product page request failed: {error}")
        else:
            if status != 200:
                reasons.append(f"product page HTTP {status}")
            missing = [item for item in expected if item not in body]
            if missing:
                reasons.extend(f"product page missing text: {item!r}" for item in missing)
            else:
                notes.append(f"product page HTTP 200; {len(expected)} required strings present")

    files = list(spec.get("files", []) or [])
    found: list[str] = []
    for pattern in files:
        matches = glob.glob(str(_path(root, pattern)))
        if not matches:
            reasons.append(f"missing product file: {pattern}")
        found.extend(matches)

    if spec.get("checksums", False) and found:
        sums = root / "SHA256SUMS"
        sums_text = sums.read_text(encoding="utf-8", errors="replace") if sums.exists() else ""
        for item in found:
            path = Path(item)
            if not path.with_name(path.name + ".sha256").exists() and path.name not in sums_text:
                reasons.append(f"missing checksum for {path.name}")

    if reasons:
        return _result(name, spec, "fail" if required else "skip", reasons, notes)
    return _result(name, spec, "pass", [], notes or ["product page and files look valid"])


def _normalize_dns_value(record_type: str, value: Any) -> str:
    text = str(value or "").strip()
    if record_type == "TXT":
        return text.strip('"').replace('\"', '"')
    if record_type in ("CNAME", "A", "AAAA", "MX", "NS"):
        return text.rstrip(".").lower()
    return text.lower()


def _dns_record_matches(record_type: str, actual: Any, expected: Any) -> bool:
    left = _normalize_dns_value(record_type, actual)
    right = _normalize_dns_value(record_type, expected)
    if record_type == "MX":
        left_host = left.split()[-1] if left.split() else left
        right_host = right.split()[-1] if right.split() else right
        return left_host == right_host
    return left == right


def _check_dns(name: str, spec: dict[str, Any], online: bool) -> dict[str, Any]:
    required = bool(spec.get("required", False))
    if not online:
        return _result(name, spec, "skip", ["offline; DNS check skipped"])
    domain = _text(spec.get("domain"))
    records = spec.get("records") or []
    if not domain or not records:
        return _result(name, spec, "fail" if required else "skip", ["no domain or records configured"])

    resolver = _text(spec.get("resolver", "https://cloudflare-dns.com/dns-query"))
    reasons: list[str] = []
    notes: list[str] = []
    for record in records:
        record_type = _text(record.get("type")).upper()
        record_name = _text(record.get("name", "@"))
        expected = record.get("value")
        fqdn = domain if record_name in ("", "@") else f"{record_name}.{domain}"
        if not record_type or expected is None:
            reasons.append(f"{fqdn}: missing type or value")
            continue
        url = f"{resolver}?name={urllib.parse.quote(fqdn)}&type={record_type}"
        try:
            request = urllib.request.Request(
                url,
                headers={"Accept": "application/dns-json", "User-Agent": USER_AGENT},
            )
            with urllib.request.urlopen(request, timeout=20) as response:
                data = json.loads(response.read(MAX_HTML_BYTES).decode("utf-8", "replace"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
            reasons.append(f"{fqdn} {record_type}: query failed: {error}")
            continue
        status = data.get("Status")
        answers = [answer.get("data") for answer in data.get("Answer", [])]
        if status != 0:
            reasons.append(f"{fqdn} {record_type}: DNS status {status}")
        elif not any(_dns_record_matches(record_type, actual, expected) for actual in answers):
            reasons.append(f"{fqdn} {record_type}: expected {expected!r}, got {answers!r}")
        else:
            notes.append(f"{fqdn} {record_type} -> {expected}")

    if reasons:
        return _result(name, spec, "fail" if required else "skip", reasons, notes)
    return _result(name, spec, "pass", [], notes)

def _check_ci(name: str, spec: dict[str, Any], root: Path) -> dict[str, Any]:
    required = bool(spec.get("required", False))
    path_value = _text(spec.get("path", ".github/workflows"))
    path = _path(root, path_value)
    if not path.exists():
        return _result(name, spec, "fail" if required else "skip", [f"missing {path_value}"])
    workflows = list(path.glob("*.yml")) + list(path.glob("*.yaml"))
    if not workflows:
        return _result(name, spec, "fail" if required else "skip", [f"no workflow files in {path_value}"])
    return _result(name, spec, "pass", [], [f"{len(workflows)} workflow file(s)"])


def audit(manifest: dict[str, Any], root: Path, *, online: bool = False, run_checks: bool = False) -> list[dict[str, Any]]:
    version = _text(manifest.get("version"))
    lifecycle = _text(manifest.get("lifecycle", "live")).lower()
    results = []
    if lifecycle not in LIFECYCLES:
        results.append(_result("lifecycle", {"required": True}, "fail", [f"unknown lifecycle {lifecycle!r}"]))
    for name, spec in manifest.get("surfaces", {}).items():
        if not isinstance(spec, dict):
            results.append(_result(name, {}, "fail", ["surface is not a table"]))
            continue
        if name in ("website", "domain"):
            results.append(_check_website(name, spec, version, online))
        elif name == "github_pages":
            results.append(_check_github_pages(name, spec, root, lifecycle))
        elif name == "blog":
            results.append(_check_blog(name, spec, root, run_checks, lifecycle))
        elif name == "social":
            results.append(_check_social(name, spec, root, lifecycle))
        elif name == "trailer":
            results.append(_check_trailer(name, spec, root, lifecycle))
        elif name == "packaging":
            results.append(_check_packaging(name, spec, root))
        elif name == "app_store":
            results.append(_check_app_store(name, spec, root, run_checks))
        elif name == "gumroad":
            results.append(_check_gumroad(name, spec, root, version, online))
        elif name == "dns":
            results.append(_check_dns(name, spec, online))
        elif name == "ci":
            results.append(_check_ci(name, spec, root))
        else:
            results.append(_result(name, spec, "skip", [f"unknown surface {name!r}"]))

    if lifecycle in ("development", "staging", "archived"):
        for item in results:
            if item["surface"] in ("packaging", "app_store", "gumroad") and item["required"]:
                item["status"] = "fail"
                item["reasons"].append(
                    f"lifecycle {lifecycle} cannot require the live distribution surface {item['surface']}"
                )
    return results


def print_report(manifest: dict[str, Any], results: list[dict[str, Any]]) -> None:
    print(f"project: {manifest.get('project', '?')}  version: {manifest.get('version', '?')}  lifecycle: {manifest.get('lifecycle', 'live')}")
    for result in results:
        flag = "required" if result["required"] else "optional"
        print(f"[{result['status'].upper():5}] {result['surface']} ({flag})")
        for reason in result["reasons"]:
            print(f"         - {reason}")
        for note in result["notes"]:
            print(f"         . {note}")
    failures = [result for result in results if result["required"] and result["status"] == "fail"]
    print(f"\nrequired failures: {len(failures)}")
    sys.exit(1 if failures else 0)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", default="release-surfaces.toml")
    parser.add_argument("--project-root", default=".")
    parser.add_argument("--online", action="store_true", help="enable website/domain HTTP checks")
    parser.add_argument("--run-checks", action="store_true", help="run declared check commands")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--validate", action="store_true", help="validate the manifest only")
    args = parser.parse_args()

    try:
        manifest = load_manifest(args.manifest)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
        print(f"manifest error: {error}", file=sys.stderr)
        return 2

    if args.validate:
        print(f"manifest ok: {args.manifest}")
        for name, spec in manifest.get("surfaces", {}).items():
            print(f"  {name}: required={bool(spec.get('required', False))}")
        return 0

    results = audit(
        manifest,
        Path(args.project_root).resolve(),
        online=args.online,
        run_checks=args.run_checks,
    )
    if args.json:
        payload = {"project": manifest.get("project"), "version": manifest.get("version"), "surfaces": results}
        print(json.dumps(payload, indent=2))
        failures = [result for result in results if result["required"] and result["status"] == "fail"]
        return 1 if failures else 0
    print_report(manifest, results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
