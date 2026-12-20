# ✨ Trimlight Edge — Home Assistant Integration

[![hacs_badge](https://img.shields.io/badge/HACS-Default-blue.svg)](https://github.com/hacs/integration)
[![GitHub release](https://img.shields.io/github/v/release/Michael-Civitillo/trimlight-edge-ha)](https://github.com/Michael-Civitillo/trimlight-edge-ha/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![hassfest](https://github.com/Michael-Civitillo/trimlight-edge-ha/actions/workflows/validate.yml/badge.svg)](https://github.com/Michael-Civitillo/trimlight-edge-ha/actions/workflows/validate.yml)

I built this integration because I have Trimlight Edge lights on my house and wanted to control them from Home Assistant like everything else. No official HA integration existed, so I made one. 🤷‍♂️

This connects to the Trimlight cloud API and exposes each of your controllers as a light entity — on/off, color picker, brightness, and switching between your saved effects. It also comes with a [pattern designer](#-pattern-designer) for your dashboard, so you can make your own patterns without opening the Trimlight app. If you have Trimlight Edge lights and run Home Assistant, this is for you.

---

## 🎯 What You Can Do

- 💡 Turn lights **on and off**
- 🎨 **Color picker** — pick any color and it applies as a solid static effect
- 🔆 Adjust **brightness**
- 🌈 Switch between any **effects saved on the device** (up to 60)
- 🎆 **Play a pattern without saving it** — your own colors, or any of the controller's 180 built-in animations, with the [`trimlight_edge.show_pattern`](#-play-a-pattern-without-saving-it) action
- 🖌️ **Design your own patterns on a dashboard** — the [Pattern Designer card](#-pattern-designer) does what the pattern screen of the Trimlight app does: colors, bulbs for each, an animation, brightness and speed. Try a pattern on the lights, save it on the controller, delete it
- ❄️ **Snow and lightning** — have the controller play its snow or lightning effect over any saved effect, from the card or the [`trimlight_edge.set_overlays`](#-snow-lightning-and-backups-from-automations) action
- 🤝 **Share patterns** — send one to a friend as a short code, or open patterns other owners have shared in the [pattern gallery](patterns/README.md), right from the card
- 🗄️ **Back up and restore the controller** through Trimlight's cloud, from the card or from automations
- 💾 **Save and delete effects from automations** with the [`trimlight_edge.save_pattern` and `trimlight_edge.delete_pattern`](#-save-and-delete-patterns-from-automations) actions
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

Trimlight Edge needs Home Assistant 2024.12 or newer.

### Via HACS (recommended)

This integration is available in the HACS default repository — no custom repo setup required. 🎉

1. Open HACS
2. Search **Trimlight Edge** → **Download**
3. Restart Home Assistant

### Manual

1. Download the [latest release](https://github.com/Michael-Civitillo/trimlight-edge-ha/releases/latest)
2. Copy the `custom_components/trimlight_edge` folder into your HA config:
   ```
   config/custom_components/trimlight_edge/
   ```
3. Restart Home Assistant

---

## ⚙️ Setup

1. **Settings → Devices & Services → Add Integration**
2. Search **Trimlight Edge**
3. Enter your Client ID and Client Secret
4. Done — your devices appear automatically 🎉

---

## 🚚 Upgrading from 1.x to 2.0

Version 2.0 changes this integration's internal name (its domain) from `trimlight` to `trimlight_edge`. Home Assistant 2026.12 added a built-in **Trimlight** integration under the old name. It's for the Edge Pro and talks to the controller over your local network, so it isn't this one, which is for the Edge and goes through Trimlight's cloud. With both on the same name, Home Assistant labelled this one "Custom integration that replaces a Core component", and the built-in one couldn't be used while this one was installed.

Your lights keep their names, entity IDs, areas and history, and you aren't asked for your Client ID or Client Secret again. HACS installs 2.0 next to the old version instead of over it, so how the move happens depends on the version you update from:

- **From 1.6.0:** update in HACS and restart Home Assistant. Shortly after it has started, the old version hands your setup to the new one. The move itself needs nothing from you.
- **From 1.5.0 or older:** update in HACS and restart Home Assistant, then go to **Settings → Devices & Services → Add Integration** and pick **Trimlight Edge**. It offers to move your setup; submit. Until the old files are gone, that list can show Trimlight Edge twice. If you're asked for a Client ID, you picked the old one: close it and pick the other.

Then, either way:

1. **Remove the old files.** HACS leaves the old version's folder, `custom_components/trimlight`, behind. **Settings → Repairs** shows *Files from Trimlight Edge 1.x can be removed*; submit it and the folder is deleted for you. Restart Home Assistant when it suits you. Until the folder is gone and Home Assistant has restarted, the built-in Trimlight integration still can't be used. The repair appears once nothing is set up with the old version any more. An entry you had disabled is left where it is, and the repair waits for it: enable it to have it moved (coming from 1.5.0 or older, then add Trimlight Edge as above), or delete it.
2. **Rename the action.** `trimlight.show_pattern` is now `trimlight_edge.show_pattern`. Automations and scripts that use it need that one edit. The old name stops working with the move.
3. **Debug logging,** if you set it up in `configuration.yaml`: `custom_components.trimlight` is now `custom_components.trimlight_edge`.

If HACS can't download 2.0 and the message mentions `custom_components/trimlight/manifest.json`, restart Home Assistant and update again.

Once you're on 2.0, the new [Pattern Designer](#-pattern-designer) card is under **Add card** on your dashboards. Reload the browser tab, or close and reopen the Home Assistant app, if it isn't there yet.

---

## 🧠 How It Works

Every 30 seconds, the integration polls the Trimlight cloud API (`trimlight.ledhue.com`). Before each poll it asks the device to report its latest state, gives the report a moment to arrive, then fetches the full detail — switch state, current effect, and your saved effects list.

Turning a light on from off switches the controller to manual mode and then tells it which effect to show: the one you asked for, or the one it was last showing. The second step is what lights the strip. Measured on a real controller (firmware 1.17.75), a controller that is off and has been asked for its state loses what it is sent for a few seconds, ignores the next command, acts on the one after, and then takes no other for about five seconds, while the cloud answers "success" to all of them. So HA sends a turn-on from off at least nine seconds after its last status request, keeps its poll away while the turn-on goes out, and applies a brightness or a colour only once the strip is on. Some ten seconds later it checks that the controller reports itself on, and sends the turn-on once more if it does not, unless the light has been turned off again in the meantime.

A light its Trimlight timer has lit is also told again what to show, since turning it on from HA takes the controller off its timer.

Authentication uses the official HMAC-SHA256 token scheme from the Trimlight V2 API docs.

---

## 🎨 Pattern Designer

The integration comes with a dashboard card that does what the pattern screen of the Trimlight app does, so you can make, change and delete patterns without opening the app: pick colors, give each a number of bulbs, choose how the pattern moves, try it on the lights, and save it on the controller as one of its effects.

![The Pattern Designer card in light and dark themes: a pattern of red, white and green with a number of bulbs for each, and a pattern with a stretch of bulbs that stay off](images/pattern-designer.png)

*A pattern of your own colors, and one with a stretch of bulbs that stay off. The card follows your light or dark theme.*

**Adding it to a dashboard**

1. Open a dashboard and choose **Edit dashboard**, then **Add card**.
2. Search for **Trimlight** (on newer versions of Home Assistant, under **By card**) and pick **Trimlight Pattern Designer**.
3. Save. The card needs no settings.

![The Add card dialog of a dashboard, with Trimlight Pattern Designer found under By card](images/add-card.png)

There is nothing to download and no resource to add: the integration serves the card itself. If the card isn't in the list right after you installed or updated the integration, restart Home Assistant and reload the browser tab (or close and reopen the Home Assistant app).

With more than one controller, the card has a list to choose the light from. To keep it on one light, or to give it a title of your own, set those in the card's editor or in YAML:

```yaml
type: custom:trimlight-pattern-designer
entity: light.front_house   # leave out to choose the light on the card
title: Roofline patterns    # leave out for "Pattern designer"
```

**Making a pattern**

- **Colors** — tap a color and it becomes the next dot of the pattern. The swatches are the colors of the Trimlight app. **+** opens a color picker for any other color, and the card keeps the ones you picked in that browser. Black is a dark stretch that moves with the pattern. **✕** is for bulbs that stay off whatever the pattern does, like the X dot in the app.
- **Pattern** — up to 30 dots, and the run of them repeats along the strip. Tap a dot to select it. You can then set how many bulbs it has (1 to 60), tap a color to recolor it, put a dot in before it with **Insert**, or take it out with **Remove**. The strip under the dots shows the run the way the lights repeat it.
- **Animation**, **Brightness & speed** — how the pattern moves, as in the app. **Built-in animation** at the top of the card switches to the controller's 180 ready-made animations.
- **Snow & lightning** — tick either one and the controller plays its snow or lightning effect over the pattern whenever it shows it, whether HA, a timer or the Trimlight app has it shown. They go on the controller when you save, so they work on saved patterns, the ones from the app included.
- **Show on lights** plays what is on the card without saving it. With **Show changes on the lights as I make them** switched on, each change goes to the lights as you make it.
- **Save** stores the pattern on the controller under the name you gave it. From then on it is an effect like any other: it is in the light's effect list, automations can select it, and it is among the patterns in the Trimlight app. Saving it again changes that effect, and **Delete** takes it off the controller.

The list at the top of the card has the effects that are saved on the controller, the ones you made in the Trimlight app included. Pick one to change it, show it or delete it.

![Built-in animations on the card: one being tried on the lights, and a saved one opened to change it](images/built-in-animations.png)

*Built-in animations: one being tried on the lights, and a saved one opened to change it.*

**Sharing patterns, and the gallery**

![The card with the gallery open, showing shared patterns by occasion, and a pattern with snow ready to share as a code](images/gallery-and-sharing.png)

*Browsing the gallery, and a pattern with snow ready to share.*

- **Share** (next to **Save**) gives you the pattern as a short code: a line of text that starts with `{"trimlight":1`. **Copy code**, and send it to anyone with the card. They paste it into **Open a pattern code**, under the pattern list, and the pattern is on their card to try. Nothing goes on their lights until they show or save it.
- **Browse the gallery** opens the patterns other Trimlight owners have shared, by occasion. **Open** puts one on your card: try it with **Show on lights**, and **Save** it to keep it. The gallery is in this repository, in [`patterns/`](patterns/README.md), and the card reads it from GitHub only when you open it.
- **Add it to the gallery**, in the **Share** panel, opens a form on GitHub with your pattern's code filled in. Choose an occasion, add a line about it if you like, and submit. It takes a free GitHub account. A check runs on the pattern straight away and says on the issue whether it can go in; once it's added, it's in everyone's card within a few minutes.

**Backup**

![The Backup section of the card: when the controller was last backed up, with Back up now and Restore, and the question the card asks before it restores](images/backup.png)

The **Backup** section at the bottom of the card has Trimlight's cloud back the controller up, and restore it. The cloud keeps one backup of each controller at a time, so a new one replaces the last; the card says when that was and asks first. Restoring puts the controller back the way it was when the backup was made, so patterns saved since then are lost, and the card asks before it does that too. The lights have to be on for either.

Good to know:

- **A light that is off, or on its Trimlight timer, takes ten to twenty seconds** to show or save a pattern, because the controller has to be brought on first (see How It Works). The card says so before you tap. Like every command from HA, this takes the controller off its timer until you select Timer again in the Trimlight app.
- **Deleting takes ten to twenty seconds, and the light has to be on.** HA sends the delete and then reads the controller's list until the effect is gone from it, so what the card reports is what the controller did. An effect that one of the controller's timers or its rotation uses can't be deleted. Take it out of there in the Trimlight app first. Snow and lightning on a pattern are turned off before it's deleted.
- **Names** — a new pattern's name takes up to 16 letters, digits, spaces and apostrophes. Effects that were named in the Trimlight app keep the names they have.
- **A controller holds 60 effects.** The card shows how many are in use.
- **More than 60 bulbs of one color** — use two dots of that color.
- **Comet and wave animations** want more than 5 bulbs of each color, as in the Trimlight app. The card points it out.

---

## 🎆 Play a Pattern Without Saving It

The `trimlight_edge.show_pattern` action plays a pattern on a light straight from the values you give it. Nothing is saved on the controller, so it takes up none of the 60 effect slots, and any of the controller's 180 built-in animations can be played without saving it as an effect first. You'll find the action in the automation editor and under **Developer Tools → Actions**.

A pattern of your own is a run of colors, with a number of bulbs for each, that repeats along the strip:

```yaml
action: trimlight_edge.show_pattern
target:
  entity_id: light.front_house
data:
  colors: ["#FF0000", "#FFFFFF"]
  counts: [4, 4]
  mode: 1
  speed: 60
  brightness: 200
```

Or play one of the built-in animations by its number:

```yaml
action: trimlight_edge.show_pattern
target:
  entity_id: light.front_house
data:
  builtin: 42
  pixel_len: 10
  reverse: false
  speed: 100
  brightness: 200
```

Give either `colors` or `builtin`, not both.

| Field | Goes with | What it takes | If you leave it out |
|---|---|---|---|
| `colors` | your own pattern | 1 to 30 colors, each `"#RRGGBB"` (in quotes) or `[red, green, blue]`. `"skip"` in a color's place is for bulbs that stay off whatever the pattern does | — |
| `counts` | `colors` | bulbs for each color, 1 to 60, one number per color | 1 bulb each |
| `mode` | `colors` | how the pattern moves, 0 to 16 (listed below) | 0, static |
| `builtin` | a built-in animation | its number, 0 to 179 (listed below) | — |
| `pixel_len` | `builtin` | the animation's pixel length, 1 to 90 | 10 |
| `reverse` | `builtin` | `true` to run it the other way | `false` |
| `speed` | both | 0 to 255 | 127 |
| `brightness` | both | 1 to 255 | the brightness the light has |

Modes for a pattern of your own: 0 static · 1 chase forward · 2 chase backward · 3 chase middle to out · 4 chase out to middle · 5 stars · 6 breath · 7 comet forward · 8 comet backward · 9 comet middle to out · 10 comet out to middle · 11 wave forward · 12 wave backward · 13 wave middle to out · 14 wave out to middle · 15 strobe · 16 solid fade.

<details>
<summary>The 180 built-in animations, by number</summary>

| # | Animation | # | Animation | # | Animation |
|---|---|---|---|---|---|
| 0 | Rainbow Gradual Chase | 60 | Yellow Cyan Wave | 120 | Blue White Gradual Snake |
| 1 | Rainbow Comet | 61 | Yellow Purple Wave | 121 | Yellow Cyan Gradual Snake |
| 2 | Rainbow Segment | 62 | Yellow White Wave | 122 | Yellow Purple Gradual Snake |
| 3 | Rainbow Wave | 63 | Cyan Purple Wave | 123 | Yellow White Gradual Snake |
| 4 | Rainbow Meteor | 64 | Cyan White Wave | 124 | Cyan Purple Gradual Snake |
| 5 | Rainbow Gradual | 65 | Purple White Wave | 125 | Cyan White Gradual Snake |
| 6 | Rainbow Jump | 66 | Red Dot Pulse | 126 | Purple White Gradual Snake |
| 7 | Rainbow Stars | 67 | Green Dot Pulse | 127 | Red White Blank Snake |
| 8 | Rainbow Fade In Out | 68 | Blue Dot Pulse | 128 | Green White Blank Snake |
| 9 | Rainbow Spin | 69 | Yellow Dot Pulse | 129 | Blue White Blank Snake |
| 10 | Red Stacking | 70 | Cyan Dot Pulse | 130 | Yellow White Blank Snake |
| 11 | Green Stacking | 71 | Purple Dot Pulse | 131 | Cyan White Blank Snake |
| 12 | Blue Stacking | 72 | White Dot Pulse | 132 | Purple White Blank Snake |
| 13 | Yellow Stacking | 73 | Red Green Blank Pulse | 133 | Green Yellow White Snake |
| 14 | Cyan Stacking | 74 | Green Blue Blank Pulse | 134 | Red Green White Snake |
| 15 | Purple Stacking | 75 | Blue Yellow Blank Pulse | 135 | Red Yellow Snake |
| 16 | White Stacking | 76 | Yellow Cyan Blank Pulse | 136 | Red White Snake |
| 17 | Full Color Stack | 77 | Cyan Purple Blank Pulse | 137 | Green White Snake |
| 18 | Red to Green Stack | 78 | Purple White Blank Pulse | 138 | Red Stars |
| 19 | Green to Blue Stack | 79 | Red with Purple Pulse | 139 | Green Stars |
| 20 | Blue to Yellow Stack | 80 | Green with Cyan Pulse | 140 | Blue Stars |
| 21 | Yellow to Cyan Stack | 81 | Blue with Yellow Pulse | 141 | Yellow Stars |
| 22 | Cyan to Purple Stack | 82 | Yellow with Blue Pulse | 142 | Cyan Stars |
| 23 | Purple to White Stack | 83 | Cyan with Green Pulse | 143 | Purple Stars |
| 24 | Red Comet | 84 | Purple with Purple Pulse | 144 | White Stars |
| 25 | Green Comet | 85 | Red Comet Spin | 145 | Red Background Stars |
| 26 | Blue Comet | 86 | Green Comet Spin | 146 | Green Background Stars |
| 27 | Yellow Comet | 87 | Blue Comet Spin | 147 | Blue Background Stars |
| 28 | Cyan Comet | 88 | Yellow Comet Spin | 148 | Yellow Background Stars |
| 29 | Purple Comet | 89 | Cyan Comet Spin | 149 | Cyan Background Stars |
| 30 | White Comet | 90 | Purple Comet Spin | 150 | Purple Background Stars |
| 31 | Red Meteor | 91 | White Comet Spin | 151 | Red White Background Stars |
| 32 | Green Meteor | 92 | Red Dot Spin | 152 | Green White Background Stars |
| 33 | Blue Meteor | 93 | Green Dot Spin | 153 | Blue White Background Stars |
| 34 | Yellow Meteor | 94 | Blue Dot Spin | 154 | Yellow White Background Stars |
| 35 | Cyan Meteor | 95 | Yellow Dot Spin | 155 | Cyan White Background Stars |
| 36 | Purple Meteor | 96 | Cyan Dot Spin | 156 | Purple White Background Stars |
| 37 | White Meteor | 97 | Purple Dot Spin | 157 | White White Background Stars |
| 38 | Red Wave | 98 | White Dot Spin | 158 | Red Breath |
| 39 | Green Wave | 99 | Red Segment Spin | 159 | Green Breath |
| 40 | Blue Wave | 100 | Green Segment Spin | 160 | Blue Breath |
| 41 | Yellow Wave | 101 | Blue Segment Spin | 161 | Yellow Breath |
| 42 | Cyan Wave | 102 | Yellow Segment Spin | 162 | Cyan Breath |
| 43 | Purple Wave | 103 | Cyan Segment Spin | 163 | Purple Breath |
| 44 | White Wave | 104 | Purple Segment Spin | 164 | White Breath |
| 45 | Red Green Wave | 105 | White Segment Spin | 165 | Red Yellow Fire |
| 46 | Red Blue Wave | 106 | Red Green Gradual Snake | 166 | Red Purple Fire |
| 47 | Red Yellow Wave | 107 | Red Blue Gradual Snake | 167 | Green Yellow Fire |
| 48 | Red Cyan Wave | 108 | Red Yellow Gradual Snake | 168 | Green Cyan Fire |
| 49 | Red Purple Wave | 109 | Red Cyan Gradual Snake | 169 | Blue Purple Fire |
| 50 | Red White Wave | 110 | Red Purple Gradual Snake | 170 | Blue Cyan Fire |
| 51 | Green Blue Wave | 111 | Red White Gradual Snake | 171 | Red Strobe |
| 52 | Green Yellow Wave | 112 | Green Blue Gradual Snake | 172 | Green Strobe |
| 53 | Green Cyan Wave | 113 | Green Yellow Gradual Snake | 173 | Blue Strobe |
| 54 | Green Purple Wave | 114 | Green Cyan Gradual Snake | 174 | Yellow Strobe |
| 55 | Green White Wave | 115 | Green Purple Gradual Snake | 175 | Cyan Strobe |
| 56 | Blue Yellow Wave | 116 | Green White Gradual Snake | 176 | Purple Strobe |
| 57 | Blue Cyan Wave | 117 | Blue Yellow Gradual Snake | 177 | White Strobe |
| 58 | Blue Purple Wave | 118 | Blue Cyan Gradual Snake | 178 | Red Blue White Strobe |
| 59 | Blue White Wave | 119 | Blue Purple Gradual Snake | 179 | Full Color Strobe |

</details>

Good to know:

- **The pattern isn't saved.** The light shows no effect name while it plays. Once the light has been off, turning it on brings back the last saved effect; run the action again to get the pattern back.
- **Brightness goes through the action.** The brightness slider can't dim a pattern, because HA sets a brightness by saving it into an effect and there is no effect here. HA says so instead of guessing. Run the action again with another `brightness`.
- **A light that is off, or on its Trimlight timer, takes ten to twenty seconds.** A controller that is off takes a pattern without lighting up, so the strip is first brought on with the effect it last showed and gets the pattern about nine seconds later, after any wait to keep clear of a poll (see How It Works). A light its timer has lit is handled the same way, because the action takes the controller off its timer first. A light that is already on in manual mode shows the pattern at once. An automation waits for the action to finish, as it does for `light.turn_on`.
- **It takes the controller off its timer**, like every turn-on from HA, until you select Timer again in the Trimlight app.
- **More than 60 bulbs of one color:** list the color twice.

---

## 💾 Save and Delete Patterns From Automations

The designer card works through three actions, and automations and scripts can use them too. They are under **Developer Tools → Actions**, next to `trimlight_edge.show_pattern`.

**`trimlight_edge.save_pattern`** saves a pattern on the controller as one of its effects, and shows it. It takes a `name` and the fields [`trimlight_edge.show_pattern`](#-play-a-pattern-without-saving-it) takes:

```yaml
action: trimlight_edge.save_pattern
target:
  entity_id: light.front_house
data:
  name: Game Day
  colors: ["#FF0000", "#FFFFFF", "#0000FF"]
  counts: [4, 4, 4]
  mode: 1
  speed: 60
  brightness: 200
```

**`trimlight_edge.delete_pattern`** deletes a saved effect by its name:

```yaml
action: trimlight_edge.delete_pattern
target:
  entity_id: light.front_house
data:
  name: Game Day
```

**`trimlight_edge.get_patterns`** changes nothing. It answers with the effects saved on the controller, each in the fields `save_pattern` takes, so a script can read one, change it and save it again:

```yaml
action: trimlight_edge.get_patterns
target:
  entity_id: light.front_house
response_variable: saved
```

```yaml
light.front_house:
  patterns:
    - name: Game Day
      colors: ["#FF0000", "#FFFFFF", "#0000FF"]
      counts: [4, 4, 4]
      mode: 1
      speed: 60
      brightness: 200
      in_use: false        # true when a timer or the rotation uses it
      snow: false          # snow played over it (see set_overlays)
      lightning: false     # lightning played over it
  count: 6                 # effects on the controller, of max_patterns
  max_patterns: 60
  reserved_names: ["HA Color"]
  problem: null            # or why nothing can be saved or deleted right now
  overlays_problem: null   # or why snow and lightning can't be set right now
  on_timer: false
```

Good to know:

- **Saving under a name the controller already has replaces that effect**, so saving a pattern again changes the one effect. Upper and lower case count as the same name. A new name takes up to 16 letters, digits, spaces and apostrophes. The name of an effect the controller already has is taken as it is, so an effect that was named in the Trimlight app can be saved over.
- **A save is refused when it can't be done safely**, with a message that says why: the name is "HA Color", which the color picker keeps for itself; the controller already holds 60 effects and the name is a new one; the effect with that name is of the other kind (a built-in animation isn't saved over a pattern of colors, or the other way round, so delete it first); or the controller's list of effects can't be relied on at that moment.
- **Saving shows the pattern too.** For a light that is off, or on its Trimlight timer, that takes ten to twenty seconds, as for `trimlight_edge.show_pattern`.
- **A delete is sent only to a light that is on**, and never for the effect the lights are showing, for one that a timer or the rotation on the controller uses, or for one with snow or lightning on it (turn those off first with [`trimlight_edge.set_overlays`](#-snow-lightning-and-backups-from-automations)). HA then reads the controller's list until the effect is gone from it, which takes ten to twenty seconds. If the controller still lists the effect, the action fails and says so.

---

## ❄ Snow, Lightning and Backups From Automations

**`trimlight_edge.set_overlays`** turns snow or lightning on or off over a saved effect. Leave one out and it stays as it is:

```yaml
action: trimlight_edge.set_overlays
target:
  entity_id: light.front_house
data:
  name: Winter Night
  snow: true
  lightning: false
```

**`trimlight_edge.create_backup`** has Trimlight's cloud back the controller up, and **`trimlight_edge.restore_backup`** puts it back the way the backup has it:

```yaml
action: trimlight_edge.create_backup
target:
  entity_id: light.front_house
```

**`trimlight_edge.get_backup`** changes nothing. It answers with whether there is a backup, and when it was made:

```yaml
action: trimlight_edge.get_backup
target:
  entity_id: light.front_house
response_variable: backup
```

```yaml
light.front_house:
  backed_up: true
  time: "2026-12-19T19:30:00-05:00"   # null if the time can't be read from the label
  label: "2026-12-19 19:30:00 EST"     # the backup's label, as the cloud has it
```

Good to know:

- **The lights have to be on** for snow and lightning, a backup or a restore: a controller that is off doesn't act on them.
- **Name the effect as the light's effect list has it**, the same as for `trimlight_edge.delete_pattern`.
- **Snow and lightning take ten to twenty seconds.** HA sends them, then reads the controller's report until they show there, so the action fails if the controller didn't take them. The controller keeps one list of them for all its effects, and HA sends it back with every other effect's snow and lightning as they were.
- **A backup is labelled with the time it was made**, in your Home Assistant's time zone when it's one the API takes (the North American ones, Hawaii to Eastern), and in US Eastern time otherwise. It's the same moment either way. A backup replaces the one the cloud had.
- **Restoring takes ten to twenty seconds,** and patterns saved since the backup was made are lost. HA then reads the controller's effects fresh, and nothing can be saved on it until it has.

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

- **Patterns started from the Trimlight app** — HA recognises what is running when it is one of your saved effects. A pattern that isn't saved can't be identified, so HA keeps showing the last effect it knew, and the next time HA turns the light on from off it brings that effect back. Save the pattern as an effect, in the Trimlight app or with the [Pattern Designer](#-pattern-designer), if you want HA to recognise it.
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

[`scripts/trimlight_preview_probe.py`](scripts/trimlight_preview_probe.py) does the same for `trimlight_edge.show_pattern`, whose behaviour was measured with it: about 25 minutes, run the same way, on what your controller does with a pattern that isn't saved.

---

## 📝 Disclaimer

This is a personal project, not affiliated with or endorsed by Trimlight. Trimlight and the Trimlight logo are trademarks of their owner; the logo in this repository is used only to identify the hardware the integration works with, and the MIT license does not cover it. Use it at your own risk. I'm not responsible for anything that goes wrong with your lights, your Home Assistant setup, or anything else. It works great for me — but your mileage may vary. 🤞

---

## 🤝 Contributing

Found a bug? Have a Trimlight and want to help test? PRs and issues are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md).

---

## 📄 License

MIT — see [LICENSE](LICENSE).
