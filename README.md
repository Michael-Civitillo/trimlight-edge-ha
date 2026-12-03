# ✨ Trimlight Edge — Home Assistant Integration

[![hacs_badge](https://img.shields.io/badge/HACS-Default-blue.svg)](https://github.com/hacs/integration)
[![GitHub release](https://img.shields.io/github/v/release/Michael-Civitillo/trimlight-edge-ha)](https://github.com/Michael-Civitillo/trimlight-edge-ha/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![hassfest](https://github.com/Michael-Civitillo/trimlight-edge-ha/actions/workflows/validate.yml/badge.svg)](https://github.com/Michael-Civitillo/trimlight-edge-ha/actions/workflows/validate.yml)

I built this integration because I have Trimlight Edge lights on my house and wanted to control them from Home Assistant like everything else. No official HA integration existed, so I made one. 🤷‍♂️

This exposes each of your controllers as a light entity — on/off, color picker, brightness, and switching between your saved effects. It can reach a controller two ways: directly over your **local network**, with no Trimlight account and no internet, or through the **Trimlight cloud** API. If you have Trimlight Edge lights and run Home Assistant, this is for you.

---

## 🎯 What You Can Do

- 💡 Turn lights **on and off**
- 🎨 **Color picker** — pick any color and it applies as a solid static effect
- 🔆 Adjust **brightness**
- 🌈 Switch between any **effects saved on the device** (up to 60)
- 🏠 **Local control** — talk to the controller on your own network, no cloud account needed
- 🔍 All your devices show up automatically — no manual configuration per device
- ⚡ Lights show as unavailable in HA when the controller goes offline

---

## 🔑 Before You Start — Getting API Credentials

Only if you connect through the **Trimlight cloud**. Connecting over your local network needs no credentials at all — skip to [Setup](#️-setup).

The cloud connection requires a **Client ID** and **Client Secret** from Trimlight.

You can now apply for your own credentials directly from Trimlight:

👉 **[Apply for API credentials](https://trimlight.ledhue.com/trimlight/v1/api-credentials/apply)**

This link comes from Trimlight's support article [Does the Edge have an open API?](https://trimlight.com/support/does-the-edge-have-an-open-api). Once you have your Client ID and Client Secret, setup takes about 30 seconds. ⏱️

💬 If that doesn't work for you, you can still email Trimlight support and ask for developer API access — mention you're building a Home Assistant integration. In my case, I was able to obtain my Client Secret from **Ryan Whittaker** at **Ryan@trimlight.net**.

---

## 📦 Installation

### Via HACS (recommended)

This integration is available in the HACS default repository — no custom repo setup required. 🎉

1. Open HACS
2. Search **Trimlight Edge** → **Download**
3. Restart Home Assistant

### Manual

1. Download the [latest release](https://github.com/Michael-Civitillo/trimlight-edge-ha/releases/latest)
2. Copy the `custom_components/trimlight` folder into your HA config:
   ```
   config/custom_components/trimlight/
   ```
3. Restart Home Assistant

---

## ⚙️ Setup

1. **Settings → Devices & Services → Add Integration**
2. Search **Trimlight Edge**
3. Choose how to connect: **Local network** or **Trimlight cloud**

### 🏠 Local network

1. Close the Trimlight app on your phone (a controller answers one app at a time)
2. Pick your controller from the list, or type its IP address if it isn't listed
3. Done 🎉 — add each further controller the same way

Home Assistant finds controllers with a network broadcast, which doesn't cross VLANs and doesn't leave some container setups. If yours isn't listed, typing its address works just as well. Give the controller a **fixed IP address** (a DHCP reservation in your router) so Home Assistant keeps finding it. If its address does change, use **Reconfigure** on the integration entry, or simply add the controller again.

### ☁️ Trimlight cloud

1. Enter your Client ID and Client Secret
2. Done — your devices appear automatically 🎉

### Switching from the cloud to local

Add the controller over the local network, check that the new light works, then remove the cloud entry. The local light is a new entity, so it gets a new entity ID: rename it to the old one (or update your automations) once the cloud entry is gone. Running both at once works, you'll just have two lights for one controller.

---

## 🧠 How It Works

**Through the cloud**, the integration polls the Trimlight cloud API (`trimlight.ledhue.com`) every 30 seconds. Before each poll it asks the device to report its latest state, then fetches the full detail — switch state, current effect, and your saved effects list.

**Over the local network**, it connects straight to the controller (TCP port 8586) every 30 seconds, reads the same state, and disconnects again. It doesn't hold the connection, because a controller serves one app at a time and holding it would lock the Trimlight app out. A controller never confirms a command, so after each one Home Assistant reads the state back and sends the command again if it didn't take.

Turning a light on from off switches the controller to manual mode and then re-activates the effect it was last showing. The second step matters: some controllers accept the switch but stay dark until they are told what to display. The same goes for a light its Trimlight timer has lit, since turning it on from HA takes the controller off its timer.

Cloud authentication uses the official HMAC-SHA256 token scheme from the Trimlight V2 API docs. The local protocol isn't documented by Trimlight; this integration follows the protocol notes published by the [ha-trimlight-local](https://github.com/ayomomor/ha-trimlight-local) project.

---

## 🤖 Example Automations

This is where having your lights in Home Assistant actually pays off — you can tie them into everything else in your smart home.

### 🚨 Flash red when the alarm is triggered
```yaml
automation:
  - alias: "Flash lights red on alarm"
    trigger:
      - platform: state
        entity_id: alarm_control_panel.home
        to: "triggered"
    action:
      - service: light.turn_on
        target:
          entity_id: light.front_house
        data:
          effect: "Red Strobe"
          brightness: 255
```

### 🎄 Switch to a holiday effect on a schedule
```yaml
automation:
  - alias: "Christmas lights on at sunset"
    trigger:
      - platform: sun
        event: sunset
    condition:
      - condition: template
        value_template: "{{ now().month == 12 }}"
    action:
      - service: light.turn_on
        target:
          entity_id: light.front_house
        data:
          effect: "Christmas"
          brightness: 200
      - delay: "04:00:00"
      - service: light.turn_off
        target:
          entity_id: light.front_house
```

### 👋 Turn off when everyone leaves
```yaml
automation:
  - alias: "Lights off when nobody home"
    trigger:
      - platform: state
        entity_id: zone.home
        to: "0"
    action:
      - service: light.turn_off
        target:
          entity_id: light.front_house
```

The point is — once your Trimlight is in HA, it plays nicely with everything else. Presence detection, alarm systems, calendar events, other smart home devices — all from one place. 🏠

---

## ⚠️ Known Limitations

- **Patterns started from the Trimlight app** — HA recognises what is running when it is one of your saved effects. A pattern that isn't saved can't be identified, so HA keeps showing the last effect it knew, and the next time HA turns the light on from off it brings that effect back. Save the pattern as an effect in the Trimlight app if you want HA to recognise it.
- **Changes made outside HA show up on the next poll** — HA learns what the Trimlight app or a timer did only when it next polls, every 30 seconds, and for a minute after its own commands it doesn't take polls into account. Turning a light on from HA in that time, after starting a pattern in the app, can bring back the effect HA last knew in its place.
- **Timers and rotating patterns** — the controller is either off, in manual mode, or on its timer, so turning a light on or off from HA takes it off its Trimlight timer until you select Timer again in the app. HA also shows one saved effect at a time: when it turns a light on from off, or takes it off its timer, a rotation through several effects doesn't carry on.
- **Cloud connection depends on Trimlight's servers** — if their cloud is down, lights connected through it show as unavailable in HA (but still work from the app and their own timers). Lights connected over the local network are unaffected. ☁️
- **Local: one app at a time** — a controller answers a single app. While the Trimlight app is open on a phone, Home Assistant can't reach the controller: the light keeps its last known state for about two minutes, then shows as unavailable until the app is closed, and commands sent meanwhile fail with a message saying so. The other way round, the app may take a second or two to connect when it collides with one of Home Assistant's polls. 📱
- **Local: the protocol is unofficial** — it was worked out from the Trimlight app, not published by Trimlight, and a firmware update could change it. If a controller sends something this integration can't read, turn on debug logging and open an issue with the log: it records the bytes needed to fix it.
- **Local: commands take a few seconds** — each one is read back from the controller to confirm it landed, so a color pick can take several seconds to finish. Home Assistant shows the change right away.
- **Local: the controller's clock follows Home Assistant** — each poll passes the current time, as the Trimlight app does whenever it connects, and a controller set to automatic time takes it. Your timers then run on Home Assistant's clock and time zone.
- **Cloud rate limiting** — the Trimlight API rejects rapid concurrent requests. The integration throttles calls with a 300ms minimum gap. Very fast color changes from the HA UI are smoothed out automatically.
- **"Could not fetch detail" / API error 12006** — occasionally Trimlight's cloud can't parse what a controller has stored, and that device's effect list, brightness, and schedule stay empty in HA (on/off still works). It's caused by the effects saved on the controller — duplicate names or names with unusual characters are known triggers — and only the Trimlight app can fix it. HA raises a repair issue (**Settings → Repairs**) with what to check. 🛠️

---

## 📝 Disclaimer

This is a personal project, not affiliated with or endorsed by Trimlight. Use it at your own risk. I'm not responsible for anything that goes wrong with your lights, your Home Assistant setup, or anything else. It works great for me — but your mileage may vary. 🤞

---

## 🤝 Contributing

Found a bug? Have a Trimlight and want to help test? PRs and issues are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md).

---

## 📄 License

MIT — see [LICENSE](LICENSE).
