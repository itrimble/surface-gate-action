# Surface Gate Action

A composite GitHub Action that runs Conductor's release-surface audit from another repository's workflow.

```yaml
- uses: actions/checkout@v4
- uses: itrimble/surface-gate-action@v1.3.0
  with:
    manifest: release-surfaces.toml
    project-root: .
    online: "false"
    run-checks: "false"
```

## Inputs

| Input | Default | Meaning |
|---|---|---|
| `manifest` | `release-surfaces.toml` | Manifest path relative to the caller workspace |
| `project-root` | `.` | Root the manifest paths resolve against |
| `online` | `false` | Enable website and domain HTTP checks |
| `run-checks` | `false` | Run declared `check` commands |
| `validate-only` | `false` | Validate the manifest without auditing |
| `python-version` | `3.12` | Python used by the audit |

## Requirements

- Check out the caller repository first.
- The manifest and project files must be in that checkout.
- `run-checks: "true"` executes commands from the manifest; treat the manifest as trusted.
- The action audits only. It does not build, sign, publish, deploy, or upload.

## Product lifecycle

The manifest may declare `lifecycle = "development" | "staging" | "live" | "archived"`.
The audit enforces it:

- A `development` or `staging` GitHub Pages check requires `<meta name="robots" content="noindex">`.
- A `live` page must not be noindex.
- A non-live manifest cannot require `packaging`, `app_store`, or `gumroad` surfaces.
- A development or staging blog post and social thread must say the product is not yet available, and must not link a store or claim it is out.

## Trailers

A manifest may declare `[surfaces.trailer]`. The audit verifies the rendered
manifest, lifecycle, declared formats, posters, sha256 hashes, duration range,
and pre-launch copy. `scripts/render_trailer.py` is included to produce the
files: one TOML spec renders landscape, portrait, and square cuts with posters.
It needs Python, Pillow, and ffmpeg.

```sh
python3 scripts/render_trailer.py --spec assets/trailer/trailer.toml
```

`scripts/deploy_plan.py` is included for a caller's deploy step. It reads the same manifest and prints the target (`staging`, `production`, or `none`), URL, branch, `noindex`, publish flag, and blocked live surfaces:

```sh
python3 scripts/deploy_plan.py --manifest release-surfaces.toml --json
```

The source of truth is the private `itrimble/conductor` repository. This public repository distributes only the action and the generic audit script.
