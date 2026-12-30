#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
dest="${BABBAGE_GEN2_INSTALL_DIR:-$HOME/.agents/babbage-gen2}"
skills_dir="${BABBAGE_GEN2_SKILLS_DIR:-$HOME/.agents/skills}"
[[ "$dest" = /* ]] || dest="$PWD/$dest"
[[ "$skills_dir" = /* ]] || skills_dir="$PWD/$skills_dir"
skills=(babbage-gen2 babbage-gen2-lite babbage-gen2-setup babbage-gen2-tickets babbage-gen2-retro babbage-gen2-cleanup)
extra=()

mkdir -p "$skills_dir"
seen=$'\n'"$(cd "$skills_dir" && pwd -P)"$'\n'

add_extra() {
    [ -d "$1" ] || return 0
    local real
    real="$(cd "$1" 2>/dev/null && pwd -P)" || return 0
    case "$seen" in *$'\n'"$real"$'\n'*) return 0;; esac
    seen+="$real"$'\n'
    extra+=("$1")
}

if [[ -z "${BABBAGE_GEN2_SKILLS_DIR:-}" ]]; then
    for rel in .claude/skills .codex/skills .gemini/skills .gemini/config/skills .kiro/skills; do
        add_extra "$HOME/$rel"
    done
    for d in "$HOME"/.t3/userdata/providers/antigravity/*/config/skills; do
        add_extra "$d"
    done
fi
if [[ -n "${BABBAGE_GEN2_EXTRA_SKILL_DIRS:-}" ]]; then
    rest_dirs="$BABBAGE_GEN2_EXTRA_SKILL_DIRS:"
    while [[ -n "$rest_dirs" ]]; do
        d="${rest_dirs%%:*}"
        rest_dirs="${rest_dirs#*:}"
        [[ -n "$d" ]] && add_extra "$d"
    done
fi

check_link() {
    local link="$1" expected="$2"
    if [[ -e "$link" || -L "$link" ]]; then
        if [[ ! -L "$link" || "$(readlink "$link")" != "$expected" ]]; then
            printf 'Gen2 skill conflict at %s\n' "$link" >&2
            exit 1
        fi
    fi
}

for skill in "${skills[@]}"; do
    check_link "$skills_dir/$skill" "$dest/$skill"
done
for dir in ${extra[@]+"${extra[@]}"}; do
    for skill in "${skills[@]}"; do
        check_link "$dir/$skill" "$skills_dir/$skill"
    done
done

mkdir -p "$dest/scripts/babbage_gate" "$dest/bin"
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
for dir in ${extra[@]+"${extra[@]}"}; do
    for skill in "${skills[@]}"; do
        if [[ ! -L "$dir/$skill" ]]; then
            ln -s "$skills_dir/$skill" "$dir/$skill"
        fi
    done
done
printf 'Babbage Gen2 installed at %s\n' "$dest"