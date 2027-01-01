# Dashcam Sync documentation

Dashcam Sync pulls the clips off a Wi-Fi dashcam into Home Assistant whenever the car is in range. No phone app, no cloud: event clips first, and the camera is always put back into recording.

<img src="images/clips.png" alt="The Dashcam Sync panel listing synced dashcam clips with thumbnails" width="720">

- [What it does](#what-it-does)
- [Two pieces: the app and the integration](#two-pieces-the-app-and-the-integration)
- [What you need](#what-you-need)
- [Honest expectations](#honest-expectations)
- [Install walkthrough](#install-walkthrough)
- [Supported cameras](supported-cameras.md) · [Integration reference](integration.md) · [Troubleshooting](troubleshooting.md)
- [Capturing a device profile](device-profile.md) · [Writing a driver](writing-a-driver.md) · [The app's API](api.md)

## What it does

Most dashcams keep their footage on an SD card that you can only reach through the maker's phone app. Dashcam Sync does that job from Home Assistant instead:

- **It finds the camera when the car arrives.** It watches for the camera every 15 seconds, and every 3 seconds for a few minutes after a hint such as your car's device tracker coming home.
- **It fetches what matters first.** Event clips (a bump or a button press), then parking clips, then the most recent normal driving. Hotspot links are slow, so the order decides what you actually get.
- **Downloads survive a dropped link.** A transfer that stops when the car drives off resumes where it left off next time, on cameras that honour HTTP Range requests; a camera that ignores them sends that file again from the start. Every file is checked against the camera's listing and hashed before it is kept.
- **The camera goes back to recording.** Some cameras (those with a Novatek chip) stop recording while their files are listed; others keep recording throughout. Dashcam Sync switches a stopped camera back to recording after every session. If that fails, because of an error, a crash, a power cut or the car driving off, the restore stays pending and is the first thing it does at the next contact.
- **Clips land where you keep media.** Under `/media/dashcam_sync`, on a NAS share, or both, converted to `.mp4` with a thumbnail. Retention rules delete old normal clips first and keep event clips longest.
- **Home Assistant sees all of it.** A device per camera, sensors for its state and queue, an event for each new clip (for notifications and automations), a live view, and the clips in **Media**.

<img src="images/overview.png" alt="The Overview page showing each camera's state, speed and queue" width="720">

## Two pieces: the app and the integration

Dashcam Sync is two parts, released together from one repository, because Home Assistant installs them in different places:

| Piece | What it does | Where it comes from |
| --- | --- | --- |
| **The app** (formerly called an add-on) | Does the camera work: finds the camera, detects its type, downloads, verifies and converts clips, restores recording, stores and expires clips. It has its own sidebar panel for adding cameras, settings, clips and logs. | **Settings › Apps**, after adding this repository as an app repository. |
| **The integration** | Brings the app into Home Assistant: devices, entities, the clip library in Media, a live camera, actions, repairs and diagnostics. It also asks Home Assistant to join a hotspot camera's Wi-Fi. | **Settings › Marketplace**, after adding this repository as a custom repository of type *Integration*. |

You need both. The integration finds the app by itself once both are installed.

The app is built to ask Home Assistant for as little as possible: it does not use the host network, has no extra privileges, runs under its own AppArmor profile and serves its panel through ingress. Changing the Wi-Fi is left to Home Assistant itself.

## What you need

- **Home Assistant OS** (or a Supervised install) with **Home Assistant 2026.11** or newer. Container and Core installs cannot run apps.
- **A camera that offers its files over Wi-Fi**: see [Supported cameras](supported-cameras.md). Cameras with a Novatek chip, the Viidure `/app` API, or a plain web listing of their files are supported today.
- **A way to reach the camera:**
  - A camera that runs its **own hotspot** needs a Wi-Fi adapter on the Home Assistant machine, with range to where the car parks. Home Assistant joins the camera's network on that adapter while your home network stays on Ethernet.
  - A camera that **joins your home Wi-Fi** needs nothing extra.

## Honest expectations

- Hotspot transfers are slow, often under 1 MB/s. Event clips are the realistic goal; a full day of driving rarely finishes.
- Most cameras powered from a mirror or a cigarette lighter turn off with the car, so they are reachable only while the car is on and within range: in practice, the minutes between arriving and switching off. A camera on a constant supply or in parking mode can also be reached while the car is parked within range.
- Recordings show other people and licence plates. Everything stays on your hardware: no cloud, no telemetry.
- It is in beta. One camera model has been tested on real hardware; see the [README](https://github.com/adamstoffel/ha-dashcam-sync#what-has-and-has-not-been-verified) for what has and has not been verified.

## Install walkthrough

You need two My Home Assistant links: one to add the app repository, one to install the integration.

1. **Add the app repository.** Open <https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fadamstoffel%2Fha-dashcam-sync> and confirm, or add the URL under **Settings › Apps › App store › Repositories**.
2. **Install and start the app.** Open **Dashcam Sync** in the store, install it and start it. It appears in the sidebar.
3. **Install the integration.** Open <https://my.home-assistant.io/redirect/marketplace_repository/?owner=adamstoffel&repository=ha-dashcam-sync&category=integration>, or under **Settings › Marketplace** add `https://github.com/adamstoffel/ha-dashcam-sync` as a custom repository of type *Integration* (it is not in the Marketplace catalog yet). Download **Dashcam Sync** and restart Home Assistant. Until the first stable release, each beta is published as a regular release, so the Marketplace offers it as is; if it offers a version named like a commit instead, see [Troubleshooting](troubleshooting.md).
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
