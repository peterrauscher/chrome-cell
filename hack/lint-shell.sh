#!/usr/bin/env bash
# ShellCheck every shell script in the repo: *.sh files plus any file whose shebang runs sh or
# bash (the cell's s6 run scripts have no extension). Tracked and new files, minus ignored ones.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

scripts=()
while IFS= read -r -d '' file; do
  [[ -f "$file" ]] || continue
  if [[ "$file" == *.sh ]] || head -n 1 "$file" | grep -Eq '^#!.*[/ ](ba)?sh( |$)'; then
    scripts+=("$file")
  fi
done < <(git ls-files --cached --others --exclude-standard -z)

printf 'shellcheck %s\n' "${scripts[@]}"
shellcheck --external-sources "${scripts[@]}"
