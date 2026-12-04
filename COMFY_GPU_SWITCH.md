# Local Comfy GPU selection

The zsh functions `gpu intel` and `gpu nvidia` select the local Comfy
renderer used by Video Queue. `gpu status` checks the selected endpoint.
Intel listens on loopback at port 8189 and NVIDIA defaults to loopback on
8188. Set `COMFY_HOST` explicitly when selecting NVIDIA if it needs
a different bind address.

Both services use the Video Queue `COMFY_ROOT` input and output directories.
Intel uses its own Python environment, temp directory, user directory and
database. The switch stores the canonical `COMFY_BASE_URL` in the Video Queue
user service environment. A preexisting GPU selector file is used only if
that environment has no URL.

Install the boot ordering and Intel worker descriptor limit on machines with the managed Video Queue user service:

```sh
install -Dm644 systemd/user/video-queue.service.d/20-comfy-order.conf \
  "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/video-queue.service.d/20-comfy-order.conf"
install -Dm644 systemd/user/comfyui-8189.service.d/30-xpu-file-limit.conf \
  "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/comfyui-8189.service.d/30-xpu-file-limit.conf"
systemctl --user daemon-reload
```

The B70 worker inherits a soft limit of 65,536 open descriptors at its next start. WSL uses descriptors for shared GPU resources. To verify the effective service limits, run `systemctl --user show comfyui-8189.service -p LimitNOFILESoft -p LimitNOFILE`.

At login the enabled renderer starts before Video Queue. Its HTTP listener can
take longer to become ready. VQ checks `/system_stats` at its configured
`COMFY_BASE_URL` before dispatching Comfy work and retries while it warms up.
The dashboard and independent executors can start during this interval.

Before switching, stop any secondary Video Queue instance on port 8586 and
quiesce direct Comfy clients. Pause the managed Video Queue worker without a
deadline and pause global GPU admission. Wait for active work to finish and
any GPU owner to release its lease. End any gaming hold using its controls.
Run the switch once these conditions are met. The switch checks aggregate
status, stops the old renderer before starting the target, verifies the
target's primary device, and preserves both pauses. Restore the pauses through
their original controls after verifying the result.

If the selected worker is already starting or restarting, `comfy` waits up to
three minutes for its GPU to respond. This also works while VQ owns the GPU.
If Video Queue is offline, `comfy` can recognize an already healthy selected
worker. Starting the already configured, stopped renderer uses its registered systemd unit.
Switching backends or restarting an active renderer requires the existing hold and ownership checks. If an interruption leaves the launcher unable to verify rollback,
inspect service state before reopening admissions.

Local `upp` and `imgen` wrappers can call `_vq_comfy_config` from
`80-video-queue.zsh` to obtain the canonical root and selected URL. The
machine-local wrappers are outside this repository change.

Run the CPU-only launcher tests with
`python3 -m unittest discover -s tests`.


### Native Windows Omni installation

On the B70 workstation, the Intel service has a persistent `60-native-omni.conf` drop-in installed with the native runtime. Its normal loopback URL is `http://127.0.0.1:8189`. `comfy` starts or verifies that service. `comfy status` and `gpu status` check the actual Windows, Omni and DynamicVRAM flags. `comfy restart` uses the existing drained switch boundary to restart only the selected renderer. `comfy logs` reads the private Windows worker log; `comfy events` reads systemd lifecycle events. Removing the native override at a drained boundary returns Intel to the WSL renderer.

The installed VQ launch script delegates a normal manual `vq` or `./run.sh` on 8585 to the same user service used at startup. Alternate ports retain the foreground launch path. Reload an already open interactive shell with `source ~/.zshrc` after changing its function definitions. Start from the normal WSL user session.
