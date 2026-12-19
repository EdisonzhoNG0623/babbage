#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
dest="${BABBAGE_GEN2_INSTALL_DIR:-$HOME/.agents/babbage-gen2}"
skills_dir="${BABBAGE_GEN2_SKILLS_DIR:-$HOME/.agents/skills}"
skills=(babbage-gen2 babbage-gen2-setup babbage-gen2-tickets babbage-gen2-retro babbage-gen2-cleanup)

for skill in "${skills[@]}"; do
    link="$skills_dir/$skill"
    if [[ -e "$link" || -L "$link" ]]; then
        if [[ ! -L "$link" || "$(readlink "$link")" != "$dest/$skill" ]]; then
            printf 'Gen2 skill already exists at %s\n' "$link" >&2
            exit 1
        fi
    fi
done

mkdir -p "$dest/scripts/babbage_gate" "$dest/bin" "$skills_dir"
cp -R "$root/babbage" "$dest/"
install -m 755 "$root/bin/babbage-gen2-ctl" "$dest/bin/"
install -m 644 "$root/scripts/ctl.py" "$dest/scripts/"
install -m 644 "$root"/scripts/babbage_gate/*.py "$dest/scripts/babbage_gate/"
for skill in "${skills[@]}"; do
    cp -R "$root/$skill" "$dest/"
    if [[ ! -L "$skills_dir/$skill" ]]; then
        ln -s "$dest/$skill" "$skills_dir/$skill"
    fi
done
printf 'Babbage Gen2 installed at %s\n' "$dest"
