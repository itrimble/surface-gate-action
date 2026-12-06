#!/usr/bin/env python3
"""Choose the deploy target from a product's lifecycle.

This is the CD half of the release-surface standard: a development product
stages its page with noindex; only a live product deploys to production.
"""
from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path

LIFECYCLES = ("development", "staging", "live", "archived")


def _text(value) -> str:
    return str(value or "")


def plan(manifest: dict) -> dict:
    lifecycle = _text(manifest.get("lifecycle", "live")).lower()
    if lifecycle not in LIFECYCLES:
        return {
            "project": _text(manifest.get("project")),
            "lifecycle": lifecycle,
            "target": "none",
            "url": "",
            "branch": "",
            "noindex": True,
            "publish": False,
            "blocked": ["packaging", "app_store", "gumroad"],
            "note": f"unknown lifecycle {lifecycle!r}",
        }

    deployment = manifest.get("deployment", {}) or {}
    blocked = []
    if lifecycle in ("development", "staging", "archived"):
        blocked = ["packaging", "app_store", "gumroad"]

    if lifecycle in ("development", "staging"):
        target = "staging"
        url = _text(deployment.get("staging_url"))
        branch = _text(deployment.get("staging_branch"))
        note = "stage the page with noindex; keep live store surfaces optional"
    elif lifecycle == "live":
        target = "production"
        url = _text(deployment.get("production_url"))
        branch = _text(deployment.get("production_branch"))
        note = "production deploy; all declared live surfaces must pass"
    else:
        target = "none"
        url = ""
        branch = ""
        note = "archived; do not deploy"

    return {
        "project": _text(manifest.get("project")),
        "lifecycle": lifecycle,
        "target": target,
        "url": url,
        "branch": branch,
        "noindex": lifecycle in ("development", "staging", "archived"),
        "publish": lifecycle == "live",
        "blocked": blocked,
        "note": note,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", default="release-surfaces.toml")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    try:
        with Path(args.manifest).open("rb") as handle:
            manifest = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        print(f"manifest error: {error}", file=sys.stderr)
        return 2

    result = plan(manifest)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"project:   {result['project']}")
        print(f"lifecycle: {result['lifecycle']}")
        print(f"target:    {result['target']}")
        print(f"url:       {result['url'] or '-'}")
        print(f"branch:    {result['branch'] or '-'}")
        print(f"noindex:   {str(result['noindex']).lower()}")
        print(f"publish:   {str(result['publish']).lower()}")
        if result["blocked"]:
            print(f"blocked:   {', '.join(result['blocked'])}")
        print(f"note:      {result['note']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
