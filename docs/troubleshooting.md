# Troubleshooting

Start with the diagnostics download (**Settings › Devices & services › Dashcam Sync › ⋮ › Download diagnostics**; SSIDs, passphrases, tokens and IP addresses are redacted) and the app's **Logs** page.

| Symptom | Likely cause and fix |
| --- | --- |
| "Dashcam Sync discovered" never appears | The integration is not installed yet, or the app is stopped. Install the integration and restart Home Assistant. Otherwise add it manually: set **Integration token** (32+ characters) on the app's Configuration tab, restart the app, then add the integration with host `local-dashcam-sync`, port `8100` and that token. The app's log says `Offered to Home Assistant through Supervisor discovery` when it announced itself. |
| Repair: **No Wi-Fi adapter** | Home Assistant OS has no driver for the card. Use a supported USB adapter, or a camera that can join your home network (LAN mode). |
| The wizard says the camera refused the Wi-Fi password, but it is right | The host log shows `4-Way Handshake failed … WRONG_KEY`, yet a phone connects with the same password. A camera drops a client whose handshake is slow, and a weak signal at Home Assistant's adapter makes it slow (lost frames are resent), so it looks exactly like a wrong password. The integration tries three times; if all fail, bring the car closer or use a USB Wi-Fi adapter with an antenna. Many dashcams also take one client at a time: disconnect your phone and the camera's app. Joining by hand under **Settings › System › Network** retries too, and once joined, the app works the same. |
| The camera never connects | Check the Wi-Fi profile (**Settings › System › Network**), the signal at the parking spot, and the camera's **Network check**. A hotspot camera needs its own adapter. |
| Repair: **paused: its network overlaps yours** | The camera's network overlaps a network Home Assistant is on (usually your home network). Only a camera on a network of its own is supported: change the camera's network in its app or settings, set its IP and subnet in the panel to match, then press **Submit** on the repair to check again. See *The camera's network* in the app's documentation. |
| Repair: **Wi-Fi disconnected: default route moved** | After joining, the default route left the wired interface. The integration already dropped the profile. Make sure the Wi-Fi profile has no gateway and no DNS (join from the camera wizard or **Configure › Re-join a camera's Wi-Fi**, not a hand-made profile). |
| Repair: **camera may be stuck in playback mode** | A session was interrupted before the camera was restored. Press the fix, the **Restore recording** button, or just wait: the app retries on every contact. If the camera is recording, choose **Ignore**. |
| Sync is very slow | Hotspot Wi-Fi is slow (often under 1 MB/s). Improve range, and rely on event clips. The *Download speed* sensor is disabled by default; enable it to watch the rate. |
| Clips are not appearing | Check the **Storage** page: a network share or added disk that is not mounted is refused (the Supervisor leaves an empty folder when one is offline). New clips are spooled locally and shipped when it returns. |
| Repair: **unsupported camera** | No driver recognised it. [Capture a device profile](device-profile.md) and open an issue. |
| The panel says the camera is "away" but it is parked next to the house | The app checks reachability on the camera's ports; confirm the Wi-Fi profile is connected and that nothing blocks the camera's address. |
| Changing `log_level` restarts the app | Intended: it is the only option that does. Everything else is hot-reloaded. |
| The Marketplace offers a Dashcam Sync "update" named like a commit (`8ee1e4a`) | That commit is not a release; do not install it (the app store may not offer a matching app). The Marketplace hides betas published as GitHub prereleases unless the repository's **Pre-release** switch is on, and with no other release it offers the newest commit on `main`. Releases up to 2026.11.0b2 were prereleases; betas are now regular releases until the first stable one, so this goes away once the Marketplace reads the repository again. To see betas published as prereleases (after a stable release exists), or to fix it now, turn Pre-release on: **Settings › Devices & services › Marketplace** › the **Dashcam Sync** device › **Pre-release**. The entity is disabled by default: enable it, then turn it on. |
| Repair: **app and integration are different releases** right after a release | The integration reaches the Marketplace a little before the app reaches the app store. Wait, then check for updates under **Settings › Apps** and update the app too; the repair clears when both are the same release. |

## Getting help

- Questions and ideas: [Discussions](https://github.com/adamstoffel/ha-dashcam-sync/discussions).
- Bugs: [open an issue](https://github.com/adamstoffel/ha-dashcam-sync/issues/new/choose) with the diagnostics file attached.
- Security problems: see [SECURITY.md](../SECURITY.md); please do not use public issues.
