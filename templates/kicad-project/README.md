# PROJECT_NAME

KiCad 10 project. Put `PROJECT_NAME.kicad_pro`, `.kicad_sch` and `.kicad_pcb` at the repository root.

## Release

[`.github/workflows/pcb-release.yml`](.github/workflows/pcb-release.yml) calls the shared pipeline in
[OHNope/kicad-release](https://github.com/OHNope/kicad-release), which documents the tags, the
KiBot outputs and the Google Drive setup.

```bash
git tag v1.0 && git push origin v1.0
```

```bash
git tag v1.0-fab v1.0 && git push origin v1.0-fab
```

`v1.0` publishes the schematic/PCB sources and documents. `v1.0-fab` publishes the Gerbers and
must point at the same commit as `v1.0`.

For Google Drive, set the secret `GDRIVE_TOKEN` and the variable `GDRIVE_FOLDER_ID` in this
repo's Settings → Secrets and variables → Actions.
