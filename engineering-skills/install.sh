#!/usr/bin/env bash
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ $# -ne 1 || ! -d "$1" ]]; then echo "Usage: $0 /path/to/pipeline-doctor" >&2; exit 2; fi
repo="$(cd -- "$1" && pwd)"
if [[ ! -d "$repo/pipelinedoctor" ]]; then echo "Not a PipelineDoctor checkout: $repo" >&2; exit 2; fi
for platform in .cursor .agents .claude; do
  mkdir -p "$repo/$platform/skills"
  for skill in "$here"/skills/*; do
    name="$(basename "$skill")"
    dest="$repo/$platform/skills/$name"
    if [[ -e "$dest" ]]; then
      if diff -qr "$skill" "$dest" >/dev/null; then continue; fi
      echo "Conflict: $dest — review manually; not overwritten" >&2; exit 3
    fi
    cp -R "$skill" "$dest"
  done
done
if [[ ! -e "$repo/CLAUDE.md" ]]; then printf '# Claude Code instructions\n\nRead and follow AGENTS.md before making changes.\n' > "$repo/CLAUDE.md"; else echo 'Existing CLAUDE.md preserved; ensure it references AGENTS.md.'; fi
echo 'Project skills installed. Copy PRODUCT_BRIEF.md and AGENTS.md separately, merging existing guidance. Start a new agent session.'
