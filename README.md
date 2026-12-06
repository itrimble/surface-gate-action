# Surface Gate Action

A composite GitHub Action that runs Conductor's release-surface audit from another repository's workflow.

```yaml
- uses: actions/checkout@v4
- uses: itrimble/surface-gate-action@v1.0.0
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

The source of truth is the private `itrimble/conductor` repository. This public repository distributes only the action and the generic audit script.
