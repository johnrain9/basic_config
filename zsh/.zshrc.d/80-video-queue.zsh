# Set the caller's local comfy_root and comfy_url for a Video Queue launch.
_vq_comfy_config() {
  local tooling_dir
  tooling_dir="$(dot_repo_dir basic_config)" || return 1
  comfy_root="$(python3 "$tooling_dir/scripts/gpu_backend.py" root)" || return 1
  comfy_root="${comfy_root:-$HOME/ComfyUI}"
  comfy_url="$(python3 "$tooling_dir/scripts/gpu_backend.py" url)" || return 1
}

vq() {
  local repo="$HOME/projects/video_queue"

  if [[ ! -d "$repo" ]]; then
    echo "video_queue repo not found at $repo" >&2
    return 1
  fi

  local comfy_root comfy_url
  _vq_comfy_config || return 1
  export VIDEO_QUEUE_ROOT="$repo"
  export WORKFLOW_DEFS_DIR="$repo/workflow_defs_v2"
  export COMFY_ROOT="$comfy_root"
  export COMFY_BASE_URL="$comfy_url"
  export PORT="${PORT:-8585}"
  export VIDEO_QUEUE_API="http://127.0.0.1:${PORT}"

  cd "$repo" || return 1
  ./run.sh "$@"
}
