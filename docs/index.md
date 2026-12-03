# Dashcam Sync documentation

- [Install walkthrough](#install-walkthrough)
- [Supported cameras](supported-cameras.md)
- [Capturing a device profile](device-profile.md)
- [Writing a driver](writing-a-driver.md)

## Install walkthrough

You need two My Home Assistant links: one to add the app repository, one to install the integration.

1. **Add the app repository.** Open <https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fadamstoffel%2Fha-dashcam-sync> and confirm, or add the URL under **Settings › Apps › App store › Repositories**.
2. **Install and start the app.** Open **Dashcam Sync** in the store, install it and start it. It appears in the sidebar.
3. **Install the integration.** Open <https://my.home-assistant.io/redirect/hacs_repository/?owner=adamstoffel&repository=ha-dashcam-sync&category=integration>, or in HACS add `https://github.com/adamstoffel/ha-dashcam-sync` as a custom repository of type *Integration* (it is not in the default list yet). Download **Dashcam Sync** and restart Home Assistant. Every release so far is a beta: turn on the **Pre-release** switch of the **Dashcam Sync** device in HACS (it is disabled by default; see [Troubleshooting](troubleshooting.md)), or HACS offers the newest commit as an update instead of the newest release.
4. **Confirm discovery.** Under **Settings › Devices & services**, accept **Dashcam Sync discovered**. If nothing is discovered, add the integration manually with host `local-dashcam-sync`, port `8100` and a token you choose: set **Integration token** (32+ characters) on the app's Configuration tab and restart the app. See the app's documentation.
5. **Add your camera.** Open **Dashcam Sync** from the sidebar › **Cameras › Add camera**. Choose **Camera hotspot** (the camera runs its own Wi-Fi) or **Local network**. For a hotspot, pick the Wi-Fi interface, press **Scan** to choose the camera's network, enter its password and the camera's IP; for the local network, enter the camera's address and press **Test**. Name it and press **Save and connect**.

   <img src="images/cameras-wizard.png" alt="The Add camera wizard after detecting a camera" width="640">

6. **Connect.** For a hotspot camera, Home Assistant joins the camera's Wi-Fi on that interface. The wizard checks first that the camera's network is its own: if it overlaps a network Home Assistant is on, the wizard says which and does not save the camera until the camera's network (in its own app) and its IP here are changed. If Home Assistant cannot change the Wi-Fi itself, the wizard shows the exact values to type under **Settings › System › Network**.
7. **Drive.** When the car comes in range the app connects, syncs event clips first, and puts the camera back into recording. The clips appear under **Media › Dashcam Sync**.

### Wi-Fi adapter guidance

A hotspot camera needs a Wi-Fi adapter that Home Assistant OS has a driver for. If the repair issue *No Wi-Fi adapter* appears, the built-in card has no driver: use a supported USB adapter, or use a camera that can join your home network (station mode). Range to the parking spot matters more than anything else for transfer speed. Each hotspot camera needs its own adapter. If the adapter is also enabled under **Settings › System › Network › Network adapter**, turn that off so Home Assistant does not announce itself on the camera's network.

### Which clips do I get?

<img src="images/settings.png" alt="The Settings page with sync, storage and retention options" width="640">

| Sync mode | Fetches |
| --- | --- |
| `events_only` | event and parking clips |
| `events_first` (default) | those, plus normal clips from the last `recent_minutes` (10) and any left partly downloaded |
| `everything` | the whole card, in priority order |

### Storage

Clips go under `/media/dashcam_sync` by default. To use a NAS, a USB drive or an SD card, add it under **Settings › System › Storage › Add storage** (a network share, or *Local disk* with usage *Media*), then choose it in the panel under **Settings › Storage** (in YAML: `storage.target` `network` or `both`, and `network_folder`). Retention defaults: 14 days of normal clips locally (90 on the share), 30 days of parking clips, events kept until space is needed, 200 GB cap locally, 10 % minimum free space.
