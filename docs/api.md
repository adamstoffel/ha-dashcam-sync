# Local API reference

The app serves a small JSON API for the integration (and for you, if you want to script it). Base URL: `http://<app host>:8100/api/v1`. The same routes are served to the ingress panel on port 8099, where Home Assistant has already authenticated you and the Supervisor's ingress proxy is the only client allowed.

- **Authentication.** Every route except `GET /healthz` needs `Authorization: Bearer <token>`. The token is generated on first start, stored in `/data`, and handed to Core only through Supervisor discovery, unless you set the app's optional **Integration token** yourself (at least 32 characters) to add the integration by hand. Credentials (`/cameras/<id>/wifi`) are never served on the ingress port.
- **Versioning.** `GET /info` returns `api_version` (currently `1`) and `release` (the app's version). The integration sends its own release in the `X-Dashcam-Sync-Integration` header, and raises a repair issue if the API versions are incompatible or the releases differ.
- **Errors.** Failures are `{"error": "<message>"}` with a 4xx or 5xx status.
- **Hostile input.** The wizard endpoints that take a host refuse public, loopback and Home Assistant-internal addresses.

## Status and push

| Method and path | Purpose |
| --- | --- |
| `GET /healthz` | Liveness for the Supervisor watchdog. No token. |
| `GET /info` | `api_version`, `app_version` (as installed), `release` (the code's version), `uptime`, `integration` (`connected`, `version`, `app_release`, `matches`: whether the integration is on the push socket and the same release), `instance` (a stable random id that survives token changes), camera count. `GET /status` carries the same `integration` object. |
| `GET /status` | Everything at once: `cameras` (by id), `storage`, `issues`, `network`, `overlap`, and `rev` (see below). |
| `GET /ws` | WebSocket. Sends a `snapshot` (same shape as `/status`) on connect, then pushes events. Send the text `snapshot` to request another. |

Push messages (`{"type": ..., "ts": ..., "rev": ...}`):

**Ordering.** `rev` puts pushes and status reads in one order. A status answer or `snapshot` reflects every push whose `rev` is at most its own. Every sample of state gets its own `rev`, so two answers or pushes never share one. A client that reads the status while pushes are arriving keeps a pushed state only if the push's `rev` is higher than the answer's; otherwise the answer is at least as new.

| `type` | Payload | Meaning |
| --- | --- | --- |
| `camera` | `camera`, `status` | A camera's status changed (state, queue, speed, connected, mode). |
| `hub` | `storage`, `issues`, `network`, `overlap` | Hub-level state changed (pushed when it differs, at most every 30 s). |
| `clip` | `camera`, `clip`, `event_clip`, `thumbnail` | A clip finished downloading and post-processing. |
| `session` | `camera`, `result` (`sync_completed` or `sync_failed`), `clips`, `bytes` or `reason`, `error` | A sync session ended. |
| `safety` | `route_unsafe` (camera ids) | The default route moved onto a hotspot interface, or the network Home Assistant is on with a camera (its adapter's live addresses, paused or not) overlaps another it is on: disconnect the Wi-Fi. |
| `overlap` | `camera`, `report` | The camera-network check result changed. `report` is `null` when the camera's network can no longer be worked out (its IP was removed, say) and the earlier report was dropped. |
| `scan_wifi` | `interface`, `request` | The wizard wants the networks an interface can see; the integration answers with `POST /wizard/wifi-scan-result`. |
| `join_wifi` | `camera` | The panel asked Home Assistant to join this hotspot camera's Wi-Fi; the integration answers with `POST /cameras/{id}/join-result`. |
| `migration` | the `job` fields of `GET /storage/migration` | Progress of a clip move, once per clip and at the end. |
| `options`, `purge_completed`, `issue`, `clip_keep`, `clip_deleted` | varies | Things the integration should re-read. |

## Cameras

| Method and path | Purpose |
| --- | --- |
| `GET /cameras` | Every camera's options (passwords masked on the ingress port) and status. |
| `GET /cameras/{id}` | One camera, plus its overlap report and the last 10 sessions. |
| `PATCH /cameras/{id}` | Change `enabled`, `sync_mode` or `name`; written to the app options and hot-reloaded. |
| `DELETE /cameras/{id}` | Remove a camera from the options. |
| `POST /cameras/{id}/sync` | Start a session now (`409` if the camera is not connected or is paused). |
| `POST /cameras/{id}/restore` | Force `restore()`: put the camera back into recording. |
| `GET /cameras/{id}/wifi` | Hotspot SSID, passphrase, Home Assistant's `static_address` (with the subnet's prefix), the camera's `subnet`, the `camera` address, and `gateway` (always `null`). `static_address`, `subnet` and `camera` are `null` when the camera has no IP set: there is nothing to join, but the `interface` is still there for the kill switch. **Token API only.** |
| `GET /cameras/{id}/overlap` | The last camera-network check (runs one if there is none). Hotspot cameras only. |
| `POST /cameras/{id}/overlap` | Run the check now: does the camera's network overlap a network Home Assistant is on, or Home Assistant's internal networks? Body: `{}` (anything else is ignored). The report: `result` (`no_overlap`, `subnet_overlap`, or `network_unknown` while the Supervisor has not yet given Home Assistant's networks; anything but `no_overlap` is `blocked`), `blocked`, `subnet`, `camera`, `home_address`, `static_address`, `home_networks`, `conflicts` and a `message` for people. |
| `POST /hint` | Arrival hint: poll every 3 s for 5 minutes. Body: `{"camera": "<id>"}` or `{}` for all. |

## Clips and storage

| Method and path | Purpose |
| --- | --- |
| `GET /clips` | List finished clips. Query: `camera`, `kind` (`normal`, `event`, `parking`, `photo`), `day` (`YYYY-MM-DD`, UTC), `limit` (max 1000), `offset`. Newest first. |
| `GET /clip-days?camera=<id>` | Days that have clips, newest first. |
| `GET /clips/{id}` | One clip with its copies (`local`, `network`, `spool`), `path` and `thumbnail`. |
| `GET /clips/{id}/file`, `GET /clips/{id}/thumb` | The file (Range supported) and its thumbnail. |
| `POST /clips/{id}/keep`, `POST /clips/{id}/unkeep` | Protect from, or release to, every expiration rule. |
| `DELETE /clips/{id}` | Delete from every target. |
| `GET /storage` | Health of each target (mounted, writable, free space, clip bytes) and the last purge. |
| `POST /purge` | Run retention. Body: `{"dry_run": true}` returns what would be deleted. |
| `GET /settings` | The `sync`, `storage` and `retention` options. |
| `PATCH /settings` | Change any of them, as `{"sync": {...}, "storage": {...}, "retention": {...}}` with only the keys to change. Each section is validated whole; errors name the field (`retention.min_free_percent: ...`). A storage location change includes the clip-move plan (`migration`). |
| `GET /storage/location` | Current `target`, `local_folder` and `network_folder`, and the network shares and local disks Home Assistant has attached under `/media` or `/share` (`name`, `path`, `usage`, `kind`: `network` or `disk`, `fstype`). |
| `PATCH /storage/location` | Change any of `target`, `local_folder`, `network_folder` (written to the app options). Only new clips follow; the answer includes the plan for moving the existing ones. `409` while clips are being moved. |
| `GET /storage/migration` | `plan`: clips and bytes to move, copies to remove, destinations, and clips that are `unavailable` (files unreachable), `stranded` (on an unattached old disk) or still `processing`, plus `blocked` (why it cannot start). `job`: the running or last move. |
| `POST /storage/migration` | Start moving existing clips to where the current settings put them (`202`). `409` with `nothing_to_move`, `already_running` or the blocking reason. Progress is pushed as `migration` events. |
| `DELETE /storage/migration` | Stop after the clip being moved. An interrupted move can be started again; it continues where it stopped. |
| `GET /sessions?limit=50&camera=<id>` | Recent sync sessions (diagnostics). |

## Options, logs and the setup wizard

| Method and path | Purpose |
| --- | --- |
| `GET /options` | The app options (passwords masked on the ingress port). |
| `GET /logs?lines=300` | The app's recent log lines. |
| `GET /wizard/wifi-scan?interface=` | Networks an interface can see (`ssid`, `signal`, strongest first). The app's own role may not scan, so it asks Home Assistant (a `scan_wifi` push to the integration, up to 25 s); `available: false` with a `reason` (`integration_not_connected`, `no_answer`, or the error) when that is not possible. |
| `POST /wizard/wifi-scan-result` | The integration answers a scan (`request`, `accesspoints` or `error`). Token port only. |
| `POST /wizard/probe` | Detect the driver at `{"host": ..., "driver": "auto"}`. |
| `POST /wizard/block` | Preview a camera's network: `{"camera_ip": ..., "subnet": ..., "static_address": ..., "interface": ..., "ssid": ..., "id": ...}` (all but `camera_ip` optional) gives the same report as the check above. With `interface` and `ssid`, an adapter already joined to that SSID counts as the camera's network, not a home network; `id` (a saved camera) keeps the camera from being compared with itself. Inconsistent settings answer 400 with the reason. |
| `GET /wizard/interfaces` | Wi-Fi interfaces Home Assistant reports (`name`, `enabled`, `connected`, `ssid`, `signal`, `in_use_by`), for choosing a hotspot camera's adapter. |
| `POST /cameras/{id}/join` | Ask Home Assistant to join this hotspot camera's Wi-Fi. Sends a `join_wifi` push to the integration; if none is connected the answer is `manual` straight away. |
| `GET /cameras/{id}/join` | Join progress: `state` (`idle`, `requested`, `joined`, `failed`, `manual`), `reason`, `camera_connected`, and `profile`: the exact values for Settings › System › Network (no password). While the network check refuses the camera's network, `profile` has no `address`, `subnet` or `camera`, and `refused` gives the check's message instead: the panel never offers a refused profile to type in by hand. A request with no answer within 45 s turns `manual`. When the integration reports `joined`, the app re-reads the interface from the Supervisor and probes the camera every 3 s for a while. |
| `POST /cameras/{id}/join-result` | The integration reports the outcome (`state`, `reason`). `connecting` once the Supervisor took the profile; then `joined` only when the interface is up on the camera's network, or `failed` with `wrong_password` (the network is in range but the link never came up), `not_in_range`, or another reason. Token port only. |
| `GET /wizard/storage-test` | Mount health of the configured targets. |
| `POST /wizard/camera` | Validate and save a camera entry (computes `static_address` for hotspot cameras). |
| `POST /wizard/capture-profile` | A redacted, read-only profile of an unsupported camera. |
| `POST /wizard/station` | Novatek: send home Wi-Fi credentials and switch the camera to station mode. |

## Example

```bash
TOKEN=...   # from the app's log on first start, or discovery
curl -s -H "Authorization: Bearer $TOKEN" http://local-dashcam-sync:8100/api/v1/status | jq '.cameras[] | {name, connected, sync_status, clips_remaining}'
curl -s -H "Authorization: Bearer $TOKEN" -X POST http://local-dashcam-sync:8100/api/v1/purge -d '{"dry_run": true}'
```
