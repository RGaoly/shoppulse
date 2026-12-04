# Used by start.sh and stop.sh after changing into the ShopPulse repository.
is_shoppulse_process() {
  local candidate="$1" command_line process_dir
  [[ "$candidate" =~ ^[1-9][0-9]*$ ]] || return 1
  kill -0 "$candidate" 2>/dev/null || return 1
  command_line="$(ps -p "$candidate" -o command= 2>/dev/null)" || return 1
  [[ "$command_line" == *" -m uvicorn backend.main:app "* ]] || return 1
  if [ -e "/proc/${candidate}/cwd" ]; then
    process_dir="$(readlink "/proc/${candidate}/cwd")" || return 1
  else
    process_dir="$(lsof -a -p "$candidate" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')" || return 1
  fi
  [ "$process_dir" = "$(pwd -P)" ]
}
