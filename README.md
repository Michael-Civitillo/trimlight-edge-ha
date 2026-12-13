# ✨ Trimlight Edge — Home Assistant Integration

[![hacs_badge](https://img.shields.io/badge/HACS-Default-blue.svg)](https://github.com/hacs/integration)
[![GitHub release](https://img.shields.io/github/v/release/Michael-Civitillo/trimlight-edge-ha)](https://github.com/Michael-Civitillo/trimlight-edge-ha/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![hassfest](https://github.com/Michael-Civitillo/trimlight-edge-ha/actions/workflows/validate.yml/badge.svg)](https://github.com/Michael-Civitillo/trimlight-edge-ha/actions/workflows/validate.yml)

I built this integration because I have Trimlight Edge lights on my house and wanted to control them from Home Assistant like everything else. No official HA integration existed, so I made one. 🤷‍♂️

This connects to the Trimlight cloud API and exposes each of your controllers as a light entity — on/off, color picker, brightness, and switching between your saved effects. If you have Trimlight Edge lights and run Home Assistant, this is for you.

---

## 🎯 What You Can Do

- 💡 Turn lights **on and off**
- 🎨 **Color picker** — pick any color and it applies as a solid static effect
- 🔆 Adjust **brightness**
- 🌈 Switch between any **effects saved on the device** (up to 60)
- 🔍 All your devices show up automatically — no manual configuration per device
- ⚡ Lights show as unavailable in HA when the controller goes offline

---

## 🔑 Before You Start — Getting API Credentials

This integration requires a **Client ID** and **Client Secret** from Trimlight.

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
3. Enter your Client ID and Client Secret
4. Done — your devices appear automatically 🎉

---

## 🧠 How It Works

Every 30 seconds, the integration polls the Trimlight cloud API (`trimlight.ledhue.com`). Before each poll it asks the device to report its latest state, gives the report a moment to arrive, then fetches the full detail — switch state, current effect, and your saved effects list.

Turning a light on from off switches the controller to manual mode and then tells it which effect to show: the one you asked for, or the one it was last showing. The second step is what lights the strip. Measured on a real controller (firmware 1.17.75), a controller that is off and has been asked for its state loses what it is sent for a few seconds, ignores the next command, acts on the one after, and then takes no other for about five seconds, while the cloud answers "success" to all of them. So HA sends a turn-on from off at least nine seconds after its last status request, keeps its poll away while the turn-on goes out, and applies a brightness or a colour only once the strip is on. Some ten seconds later it checks that the controller reports itself on, and sends the turn-on once more if it does not, unless the light has been turned off again in the meantime.

A light its Trimlight timer has lit is also told again what to show, since turning it on from HA takes the controller off its timer.

Authentication uses the official HMAC-SHA256 token scheme from the Trimlight V2 API docs.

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
- **Turning on from off takes a few seconds** — a controller that is off has to be sent its commands spaced out (see How It Works). A plain turn-on, or one that names an effect, waits up to nine seconds when HA has just polled the controller, and is otherwise sent at once. One that sets a brightness or a colour takes about ten seconds more: the strip comes on with the effect first and takes the brightness or colour after. An automation waits for `light.turn_on` to finish, so put actions that shouldn't wait before it, or in a `parallel:` block. A light that is already on is not delayed.
- **Changes made outside HA show up on the next poll** — HA learns what the Trimlight app or a timer did only when it next polls, every 30 seconds, and for a minute after its own commands it doesn't take polls into account. Turning a light on from HA in that time, after starting a pattern in the app, can bring back the effect HA last knew in its place. And if you switch a light off in the app within about 40 seconds of a `light.turn_on` from HA (a brightness, effect or colour change counts too), HA may turn it on again, once: it can't tell that apart from a command the controller never acted on.
- **Timers and rotating patterns** — the controller is either off, in manual mode, or on its timer, so turning a light on or off from HA takes it off its Trimlight timer until you select Timer again in the app. HA also shows one saved effect at a time: when it turns a light on from off, or takes it off its timer, a rotation through several effects doesn't carry on.
- **Cloud only** — there's no local API. Everything goes through Trimlight's servers. If their cloud is down, your lights will show as unavailable in HA (but will still work from the app and their own timers). ☁️
- **Rate limiting** — the Trimlight API rejects rapid concurrent requests. The integration throttles calls with a 300ms minimum gap. Very fast color changes from the HA UI are smoothed out automatically.
- **"Could not fetch detail" / API error 12006** — occasionally Trimlight's cloud can't parse what a controller has stored, and that device's effect list, brightness, and schedule stay empty in HA (on/off still works). It's caused by the effects saved on the controller — duplicate names or names with unusual characters are known triggers — and only the Trimlight app can fix it. HA raises a repair issue (**Settings → Repairs**) with what to check. 🛠️

---

## 🔬 When the Lights Don't Do What HA Says

Trimlight's cloud answers "success" to a command whether or not the controller carries it out, so HA's log can't show why a strip stayed dark. [`scripts/trimlight_lab.py`](scripts/trimlight_lab.py) can: it sends your controller a few hundred timed command sequences directly, reads back what it reports after each one, and writes a report of which sequences light the strip and which leave it dark. The turn-on behaviour described above was measured with it.

```bash
python3 trimlight_lab.py --quick
```

It needs Python 3.9 or newer and nothing else, and asks for your Client ID and Client Secret (they are never written to disk). The quick run takes two to three hours; the lights switch on and off throughout, and the integration should be disabled meanwhile so its polling stays out of the results. When it ends it puts back what it changed, names anything it couldn't, and leaves a zip of its records you can attach to an issue.

---

## 📝 Disclaimer

This is a personal project, not affiliated with or endorsed by Trimlight. Trimlight and the Trimlight logo are trademarks of their owner; the logo in this repository is used only to identify the hardware the integration works with, and the MIT license does not cover it. Use it at your own risk. I'm not responsible for anything that goes wrong with your lights, your Home Assistant setup, or anything else. It works great for me — but your mileage may vary. 🤞

---

## 🤝 Contributing

Found a bug? Have a Trimlight and want to help test? PRs and issues are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md).

---

## 📄 License

MIT — see [LICENSE](LICENSE).
