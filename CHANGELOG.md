# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.0.0] - Unreleased

🎉 **You can now design your own light patterns right in Home Assistant, no Trimlight app needed, and share them with other Trimlight owners.** That's the big news in 2.0. The other news is housekeeping: the integration has a new name under the hood, and that takes a minute of your time when you update.

### 🎨 Meet the Pattern Designer

Want a new look for the house? You don't have to reach for the Trimlight app anymore. There's a new **Trimlight Pattern Designer** card for your dashboard, and it does what the app's pattern screen does:

- 🖌️ **Pick your colors:** the swatches you know from the Trimlight app, or any color you like
- 💡 **Decide how many bulbs each color gets,** and leave some bulbs off if you want gaps
- 💫 **Choose how it moves:** chase, comet, wave, stars, strobe and more, at the speed and brightness you want. Or pick one of the controller's 180 built-in animations
- 👀 **Try it on your lights** before you save anything
- 💾 **Save it,** and it's one of your light's effects from then on: in the effect list, in your automations, and in the Trimlight app too
- 🧹 **Change or delete what's already there,** including the patterns you made in the Trimlight app

<img src="https://raw.githubusercontent.com/Michael-Civitillo/trimlight-edge-ha/v2.0.0/images/pattern-designer.png" alt="The Trimlight Pattern Designer card in light and dark themes" width="640">

There's nothing extra to install. Once you've updated and restarted, open a dashboard, choose **Edit dashboard**, then **Add card**, and search for **Trimlight**. If the card isn't there yet, reload the browser tab or reopen the Home Assistant app.

### ❄️ Let it snow

Tick **Snow** or **Lightning**, save, and the controller plays its snow or lightning effect on top of your pattern, every time it shows it. It works on any saved pattern, the ones you made in the Trimlight app too.

### 🤝 Share your patterns

Made something you're proud of? Tap **Share** and you get a pattern code you can send to anyone with the card. They paste it into **Open a pattern code**, and your pattern is on their card, ready to try.

Want everyone to see it? **Add it to the gallery** opens a GitHub form with your pattern already filled in. Once it's in, it shows up under **Browse the gallery** in every Pattern Designer card. The gallery starts with a dozen patterns to get you going: Christmas, Halloween, the Fourth of July and more.

<img src="https://raw.githubusercontent.com/Michael-Civitillo/trimlight-edge-ha/v2.0.0/images/gallery-and-sharing.png" alt="The gallery of shared patterns in the card, and a pattern with snow ready to share" width="640">

### 💾 Back it up

The card's new **Backup** section has Trimlight's cloud back up your controller, and puts it back the way it was if you need to. Handy before a big clean-out of old patterns.

### 🤖 For automations

Saving, deleting and listing patterns, snow and lightning, and backups all work as actions too. A pattern sent from an automation can now have bulbs that stay off. The README shows [how to use the card](https://github.com/Michael-Civitillo/trimlight-edge-ha#-pattern-designer) and the new actions for [patterns](https://github.com/Michael-Civitillo/trimlight-edge-ha#-save-and-delete-patterns-from-automations) and for [snow, lightning and backups](https://github.com/Michael-Civitillo/trimlight-edge-ha#-snow-lightning-and-backups-from-automations).

One heads-up: saving a pattern uses the same commands the color picker has used all along. Deleting a pattern, bulbs that stay off, snow and lightning, and backups are new, and so far they've been tested against a simulated controller, not on real lights. If any of them acts up on yours, please [open an issue](https://github.com/Michael-Civitillo/trimlight-edge-ha/issues).

### 🏷️ Why the new name?

Short version: two integrations ended up with the same name.

Home Assistant 2026.12 added a **Trimlight** integration of its own. It isn't this one. It's for the Edge Pro and talks to the controller over your home network, while this one is for the Edge and goes through Trimlight's cloud. But it goes by the same internal name this integration has always had: `trimlight` (Home Assistant calls that the *domain*).

Home Assistant can't run two integrations under one name. So it started labelling this one a "Custom integration that replaces a Core component", and the built-in one couldn't be used at all while this one was installed. The fix was to give this integration a name of its own, and from 2.0 on that name is `trimlight_edge`. Now the two can live side by side.

On the surface nothing changes. It's still **Trimlight Edge**, your lights keep their names, entity IDs, areas and history, and you won't be asked for your Client ID or Client Secret again.

### 🚚 Updating from 1.x

Renames are a hassle, so the update does nearly all of the moving for you. You'll need Home Assistant 2024.12 or newer for 2.0.

1. **Update in HACS and restart Home Assistant.**
   - **On 1.6.0?** Nothing more to do here. Your setup moves over by itself shortly after Home Assistant has started.
   - **On 1.5.0 or older?** One more step: go to **Settings → Devices & Services → Add Integration**, pick **Trimlight Edge**, and submit when it offers to move your setup. If it asks for a Client ID, you picked the old version: close it and pick the other Trimlight Edge in the list.
2. **Let Home Assistant clean up.** HACS leaves the old version's files behind. **Settings → Repairs** shows *Files from Trimlight Edge 1.x can be removed*: submit it, and restart Home Assistant when it suits you. After that restart, the old name is free for Home Assistant's own Trimlight integration.
3. **Rename one action, if you use it.** `trimlight.show_pattern` is now `trimlight_edge.show_pattern`, and the old name no longer works, so change it in your automations and scripts. If you set up debug logging for this integration in `configuration.yaml`, that's `custom_components.trimlight_edge` now.

The README has [the full upgrade guide](https://github.com/Michael-Civitillo/trimlight-edge-ha#-upgrading-from-1x-to-20).

### 🛟 If something goes wrong

- **HACS can't download the update,** and the message mentions `custom_components/trimlight/manifest.json`: restart Home Assistant and update again.
- **The clean-up doesn't show up under Repairs:** something is still set up with the old version. Coming from 1.5.0 or older, check that you did the extra part of step 1. Otherwise it's most likely an entry you once disabled: enable it or delete it.
- **Anything else:** please [open an issue](https://github.com/Michael-Civitillo/trimlight-edge-ha/issues).

Have fun with it! ✨

## [1.6.0] - 2026-12-14

Home Assistant 2026.12 added a built-in Trimlight integration, for the Edge Pro controller over the local network. It has the same domain as this integration, `trimlight`, so Home Assistant now labels this one "Custom integration that replaces a Core component", and the built-in one cannot be used while this one is installed. The label goes away when this integration changes its domain, which it will in 2.0.0, to `trimlight_edge`. This release prepares for that move. It changes nothing else, and does nothing until 2.0.0 is installed.

### Added
- This version hands its entry over to 2.0.0 when it finds that version installed. HACS will put 2.0.0 in a folder of its own, `custom_components/trimlight_edge`, and leave this version's folder where it is, so after that update Home Assistant still runs this version for the entry it has, and nothing would start the new one. Once Home Assistant has started, this version now passes the entry's Client ID and Client Secret to the new integration, which takes over from there. It does so once each time Home Assistant runs, also for an entry it cannot set up itself, and not for one that is disabled. Until the new integration has taken over, and if it cannot, the lights keep working from this version

### Coming in 2.0.0
- Install this release before 2.0.0. Going from 1.5.0 or older straight to 2.0.0 skips the hand-over, and the integration then has to be added again by hand under its new name
- The `trimlight.show_pattern` action will be called `trimlight_edge.show_pattern`, so automations and scripts that use it will need that one change. Entity ids such as `light.front_house` are not part of the domain and are meant to stay as they are
- The folder `custom_components/trimlight` will be left over, because HACS does not remove it. Once 2.0.0 has taken over, delete it and restart Home Assistant. Until it is gone, the built-in Trimlight integration still cannot be used

## [1.5.0] - 2026-12-13

### Added
- A `trimlight.show_pattern` action that plays a pattern on a light without saving it on the controller: your own colors with a number of bulbs for each, or any of the controller's 180 built-in animations by its number. The [README](https://github.com/Michael-Civitillo/trimlight-edge-ha#-play-a-pattern-without-saving-it) has the fields and examples. Closes [#29]

### Changed
- Log lines and error messages now name a controller by the last four characters of its device id (for example `…4e2a`) instead of the whole id, so a log pasted into a bug report no longer carries it. Debug logging of request bodies and device entries masks the id the same way. Device ids stored by Home Assistant are unchanged.
- A new Trimlight entry is titled with the last four characters of its Client ID (`Trimlight (…9c1d)`) instead of the whole of it. Home Assistant prints an entry's title in its own log lines, so the full Client ID reached pasted logs the same way device ids did. An existing entry that still has the old default title is retitled the same way the next time it is set up; one you renamed yourself is left alone.

### Thanks
- [@dstamen](https://github.com/dstamen) for suggesting the action and laying out how it could work ([#29])

[#29]: https://github.com/Michael-Civitillo/trimlight-edge-ha/issues/29

## [1.4.1] - 2026-12-09

These fixes come from measurements on a real controller (firmware 1.17.75). `scripts/trimlight_lab.py` sent it timed sequences of commands directly, 161 of them over eight hours, and recorded what the strip did after each. A controller that is on did everything it was sent. One that is off, and has been asked for its state the way Home Assistant asks every 30 seconds, did not: it lost what it was sent in the seconds after that request, did nothing with the next command it received, acted on the one after that, and then took no other for about five seconds. The cloud answered "success" to every one of them.

### Fixed
- Turning a light on from off with an effect and a brightness now lights it. That is what an automation calling `light.turn_on` with both sends, and on the measured controller it left the strip dark every time (0 of 13 tries) while Home Assistant showed the light on. Home Assistant sent "power on, save the brightness, show the effect" back to back; the save took the one place a command had, and the strip was never told to show anything. It now brings the strip on first with the power-on and the effect, gives the controller seven seconds, and then sets the brightness the way it does for a light that is already on. A turn-on sent in those two steps, five seconds apart, lit at the new brightness in 5 of 5 tries. The same applies to turning on from off with a brightness alone, or with a colour
- A turn-on from off is no longer lost when it comes just after a status poll. A power-on sent two seconds after the controller was asked for its state did nothing in 41 of 41 tries. A turn-on from off now waits until nine seconds have passed since that controller was last asked, the distance every turn-on that worked had (38 of 38), and the poll is held back while the turn-on is being sent and for a few seconds after it, because a status request between the power-on and the effect command left the strip dark the one time that was tried. Where a turn-on fell between two polls is the likely reason an automation lit the lights on some nights and not on others
- Home Assistant now checks that a turn-on took. The first status report asked for at least ten seconds after the turn-on is looked at, and if the controller still says it is off, the turn-on is sent once more, as a turn-on from off, with a warning in the log. If the controller reports off after that as well, the light is shown as off instead of being held as on for the rest of the minute. Turning the light off meanwhile calls a second try off, whether it is still waiting or already going out
- A command that follows a turn-on from off closely (a second `light.turn_on`, a brightness change, a turn-off) is held until the controller has had seven seconds to come on, then sent. A command up to three seconds behind the one that brought the strip on was dropped in 24 of 24 tries; from five seconds on it was acted on in 11 of 11
- An effect asked for right after a turn-off sent to a light that was already off is now the one the strip shows. A script that switches everything off before it sets a scene does this. By the pattern above, that turn-off takes the place of the one command the controller ignores, so the power-on behind it is acted on and the effect command falls in the seconds the controller takes nothing: the strip would come on with the effect it showed before. After such a turn-off the effect is now sent a second time once the controller has had its seven seconds, which makes that turn-on take seven seconds longer. This follows from what was measured for the other commands; a turn-off sent first was not among the sequences tried
- A light Home Assistant has no effect to show on is sent the power-on twice when it is turned on from off, so that the one the controller acts on is a power-on. A power-on arriving second lit the strip with what it last showed in 3 of 3 tries, and a single power-on lit nothing in 18 of 18. Two power-ons in a row were not among the sequences tried, so this one rests on those two results
- A poll now shows the controller's current state instead of the one before it. The detail was read 0.3 seconds after asking the controller to report, which is too soon: read that quickly the cloud still held the report before, and read a second later it held the new one. So a light switched from the Trimlight app took two polls to change in Home Assistant. It now waits a second and a half between the two requests

### Changed
- Turning a light on from off can take longer to finish. A plain turn-on, or one with only an effect, is sent at once unless the controller was asked for its state in the last nine seconds, in which case it waits out the rest. One with a brightness or a colour takes about ten seconds more: the strip comes on with the effect first and takes the brightness or colour after. An automation waits for `light.turn_on` to finish, so actions listed after it start that much later; put them before it, or in a `parallel` block, if that matters. A light that is already on is sent its commands at once, as before
- If a light is switched off in the Trimlight app within about 40 seconds of a `light.turn_on` from Home Assistant, a brightness, effect or colour change on a light that is already on included, Home Assistant may turn it on again, once. It cannot tell that apart from a command the controller never acted on
- While a turn-on from off is being sent, the 30-second poll is skipped for every controller on the account, and resumes a few seconds after

### Added
- `scripts/trimlight_lab.py`, the script the measurements were made with, for anyone whose controller behaves differently from the one measured. It needs only Python 3.9 or newer, talks to the Trimlight cloud directly with your Client ID and Client Secret, runs a few hundred timed command sequences against the controller (two to three hours with `--quick`, about seven by default), and writes a report of which sequences light the strip and which do not. It puts back what it changed and names anything it could not. `--selftest` checks its diagnoses against simulated controllers, one of which behaves the way the measured one did

## [1.4.0] - 2026-11-27

### Fixed
- Turning a light on from off now lights the strip. A plain "turn on" only switched the controller to manual mode and trusted it to bring back its last pattern. Some controllers do, but on others the cloud accepts the command, Home Assistant shows the light on, and the strip stays dark until you pick an effect or a colour. Turning on from off now ends the same way picking an effect does, by telling the controller which effect to show: the one it was last showing. A light that is already on in manual mode is still only sent the power-on, so nothing that is running gets restarted or replaced. Home Assistant goes by its last poll, which can be up to 30 seconds old, or about 90 seconds within a minute of Home Assistant's own last command, so a pattern started from the Trimlight app just before can still be replaced
- Turning on a light that its Trimlight timer already has lit no longer risks leaving it dark. The power-on takes the controller off its timer, which is a change of mode just as turning on from off is, so the effect the controller reports running is shown again afterwards
- When Home Assistant does not know what a light was last showing, turning it on from off no longer leaves it dark. An effect is picked for it from the controller's timer schedule, preferring the entry that is on now and then today's (the first in the rotation, when an entry cycles through several), otherwise the first saved effect, and never the "HA Color" slot. The effect shows in Home Assistant straight away so you can change it. A light that is already on with a pattern Home Assistant cannot identify is left as it is, even if you turn it on again
- Home Assistant no longer forgets which effect a light was showing when it restarts while the light is off. It keeps no effect, colour or brightness for a light that is off, so a restart during the day, when outdoor lights usually are off, forgot the effect: the next turn-on from Home Assistant had nothing to bring back, and turning it on with a brightness was refused. The remembered effect is only used to turn the light back on; if the light is lit some other way in the meantime, Home Assistant goes by what the controller reports
- Changing only the brightness no longer repaints the strip a solid colour when the effect Home Assistant remembered, its own "HA Color" included, has since been deleted or renamed in the Trimlight app. The change is refused with an explanation naming the effect
- A turn-on from off that also asks for a brightness Home Assistant cannot apply still switches the light on before reporting the problem, instead of doing nothing. This covers a light with no saved effect loaded yet, and a light whose effect Home Assistant had to pick: the brightness is not written into a picked effect, because your timer runs that same saved effect and would show it at the new brightness from then on

### Changed
- Turning a light on from off shows the effect Home Assistant has for it. If you start a pattern from the Trimlight app that is not one of your saved effects, Home Assistant cannot identify it, and the next time it turns the light on from off it brings back the last effect it knew. Saving the pattern as an effect in the Trimlight app is what lets Home Assistant recognise it
- When Home Assistant turns a light on from off, or takes it off its timer, it shows one saved effect. If the controller was rotating through several effects, the rotation does not carry on until it is started again from the Trimlight app or by the timer
- Debug logging now records every command sent to the Trimlight cloud with the result code it answered, and the `currentEffect` each poll returned, so "Home Assistant says on but the lights are dark" can be traced from the log

## [1.3.1] - 2026-11-07

### Fixed
- A timer whose window ends at midnight now drives the light's on/off state. The API reports that as `24:00`, which was treated as an out-of-range value, so the whole window was discarded and Home Assistant fell back to reporting the light on around the clock. A carried `23:60` means the same instant and is read the same way

## [1.3.0] - 2026-11-07

### Changed
- The README and the setup dialog now link to Trimlight's [API credentials application form](https://trimlight.ledhue.com/trimlight/v1/api-credentials/apply), published in their support article [Does the Edge have an open API?](https://trimlight.com/support/does-the-edge-have-an-open-api), so you can obtain a Client ID and Client Secret yourself instead of having to email Trimlight support

### Fixed
- Setting the brightness back to the value the device last reported (for example 255 → 100 → 255 within one poll interval) now applies on the device. The re-save was skipped whenever the requested brightness matched the effect's cached brightness, which is stale until the next poll, so the device kept the previous value while Home Assistant showed the new one
- A device whose detail reports its saved effects as `null`, leaves them out, or includes malformed entries no longer breaks the light entity (it failed to be added at all) and no longer blocks picking a color: the list is treated as loaded and empty
- The light's brightness reflects the device's current effect as soon as the entity is created instead of showing full brightness until the first poll
- On a host that has been up for less than a minute when the integration loads, the first polls are no longer mistaken for being inside a command cooldown and ignored
- The setup form trims whitespace or a trailing newline pasted around the Client ID and Client Secret, checks for an already-configured account before contacting the cloud, and logs unexpected validation errors instead of silently reporting "unknown"
- Timeouts are named in error messages and logs, which used to end in `failed: ` with nothing after the colon
- Retrying setup with the same Client ID after a failed attempt no longer dead-ends on a dialog reading `already_in_progress`. The duplicate check now runs without claiming the in-progress flow, so a wrong secret can simply be corrected
- The setup form keeps the Client ID and Client Secret you pasted when it comes back with an error, instead of emptying both fields on every retry
- Turning the light on from Home Assistant now always powers the controller on. Home Assistant's idea of whether the light was already on comes from a poll up to 30 seconds old, so a plain "turn on" could send nothing at all and leave the lights off while Home Assistant showed them on. Picking an effect or a colour was the only way to actually turn them on
- The brightness slider no longer replaces a running pattern with solid white. Controllers report the running pattern on `currentEffect` without an id, so the running effect is now identified by its content and re-saved with the new brightness. When it genuinely cannot be identified, the command is refused with an explanation instead of repainting the strip
- The colour picker now shows the colour the strip is actually displaying, read back from `currentEffect`, instead of whatever Home Assistant last sent. A colour set in the Trimlight app, or one surviving a restart, is no longer silently reapplied from a stale value
- A timed-out colour save no longer forgets which effect slot to reuse, so the retry updates the existing "HA Color" effect rather than creating a duplicate. Duplicate effect names are a documented cause of API error 12006. Only an outright rejection from the cloud now invalidates the cached slot
- The test fixtures now match what controllers really return, notably that `switchState` appears only on the device detail and never in the device list
- After a restart, what the controller reports now wins over the values Home Assistant saved before it. Lights changed from the Trimlight app while Home Assistant was down no longer show stale brightness or colour. The saved values still stand in while a detail fetch is failing
- Credentials rejected with API error 10002 or 12001 now prompt you to re-enter them, as 10001 already did. Only 10001 was recognised, so a live account answering `12001: Invalid API authentication` was treated as a temporary glitch and retried indefinitely while the integration stayed broken
- Selecting an effect now shows that effect's brightness straight away. Measured on a real controller, activating an effect applies its stored brightness, but the slider kept the previous value for up to 90 seconds until the optimistic window expired and a poll landed
- The effect list no longer empties when a controller answers a poll without reporting its saved effects. The last known list is kept, since a controller does not lose its effects spontaneously. An explicitly empty list is still taken at face value, because you may have deleted them all
- `strings.json` and `translations/en.json` are now pinned together by a test. Hassfest validates the first while a running Home Assistant serves the second, so editing one alone used to pass CI and quietly ship the old wording

## [1.2.2] - 2026-10-15

### Fixed
- Picking a color no longer fails with `API error 12008: Effect category [2] does not exist`. The Trimlight cloud now only accepts category `0` (built-in) and `1` (custom) when saving an effect — the values the API documentation's field tables define, whereas its request examples show `1`/`2`, which is where the old value came from — so the "HA Color" effect is saved as category `1`; an existing "HA Color" slot is corrected the next time a color is picked. Re-saving a saved effect for a brightness change now derives the category from the effect itself (built-in effects carry `pixelLen`, custom ones `pixels`) instead of echoing whatever the device reported, so that path can't send a rejected value either ([#23])
- When the Trimlight cloud can't parse what a controller has stored (`API error 12006: Device data could not be parsed`), Home Assistant now raises a repair issue for that device explaining what to check in the Trimlight app — users have traced this to duplicate or unusually named saved effects — instead of only logging "Could not fetch detail" while the effect list stays empty. The issue clears itself once the device's data loads again, and on/off keeps working meanwhile ([#22])
- While a device's effect list has never loaded, picking a color or changing brightness now fails with a clear error instead of creating a new "HA Color" effect blind, which could leave duplicate effects on the controller — one of the things that breaks the cloud's parsing ([#22])

### Thanks
- [@cmwillett](https://github.com/cmwillett) for reporting the effect-category rejection and pinpointing the fix ([#23])
- [@CptSugarFree](https://github.com/CptSugarFree) for reporting the unparseable device data failure ([#22])
- [@trevornorcross](https://github.com/trevornorcross) and [@cmwillett](https://github.com/cmwillett) for tracing it to duplicate and oddly named effects ([#22])

[#22]: https://github.com/Michael-Civitillo/trimlight-edge-ha/issues/22
[#23]: https://github.com/Michael-Civitillo/trimlight-edge-ha/issues/23

## [1.2.1] - 2026-09-03

### Fixed
- Selecting a built-in effect together with a brightness, or moving the brightness slider while a built-in effect is running, no longer fails with `API error 20000: The parameter [pixelLen] is required`. Re-saving the effect now forwards the built-in effect's `pixelLen` and `reverse` fields; previously only the `pixels` array of custom effects was sent, so the cloud rejected every built-in effect re-save and the requested effect and brightness never applied ([#18])

### Thanks
- [@CptSugarFree](https://github.com/CptSugarFree) for reporting the built-in effect brightness failure ([#18])

[#18]: https://github.com/Michael-Civitillo/trimlight-edge-ha/issues/18

## [1.2.0] - 2026-07-02

### Fixed
- Changing brightness no longer replaces the running effect with a solid color — the running effect is re-saved with the new brightness instead. Brightness combined with an effect in one call now applies to that effect.
- Failed on/off/effect/color commands now surface as errors in Home Assistant instead of reporting success while the lights stay unchanged, and the optimistic state is rolled back so HA doesn't show a wrong state for a minute afterwards. Selecting an effect that doesn't exist on the device fails the service call instead of being logged and ignored.
- Lights now show as unavailable when the Trimlight cloud can't be reached (as the README always promised) instead of staying "available" with frozen state.
- Weekday/weekend timer schedules no longer report the light as on for the whole non-scheduled day (e.g. all Saturday for a weekdays-only schedule); the same applies to calendar events outside their date range.
- Rapid color changes no longer race to create duplicate "HA Color" effects on the controller: each light's commands are serialized, a failed activation no longer discards the known-good color slot, and a timed-out effect *create* is not retried (the retry could land twice).
- The effect, color, and brightness shown in HA survive a restart, and brightness changes made in the Trimlight app now flow back into HA.
- Devices added to the Trimlight account appear in HA on the next poll — no reload needed.
- Rejected API credentials now trigger Home Assistant's re-authentication flow instead of failing silently forever.
- Malformed API payloads (a device without an id, an empty detail response) no longer fail the whole update cycle, and schedule times with out-of-range values are rejected instead of silently wrapped into a wrong window.
- An effect id of 0 from the API is no longer treated as invalid.

### Changed
- The Client Secret field in the setup form is now a password input.
- Polling skips the detail fetch for offline devices, and the best-effort shadow notify is no longer retried, keeping the poll cycle short when devices or the cloud misbehave.
- Now requires Home Assistant 2024.8 or newer.

### Internal
- The coordinator lives on `entry.runtime_data` and receives the config entry; the light platform declares `PARALLEL_UPDATES`.
- Test dependencies are pinned for reproducible CI; added a ruff configuration and CI lint job; workflows run with least-privilege permissions; releases are gated on the test suite and their notes contain only the released version's changelog section.

## [1.1.6] - 2026-06-27

### Fixed
- Retry backoff no longer holds the API lock: a failing cloud request used to block every other request (including a user pressing on/off) behind its full retry budget. The backoff now waits outside the lock, so commands stay responsive during a transient outage.
- Timer schedules that wrap past midnight are now read against the correct day. A weekday/weekend window like 22:00 → 02:00 kept its after-midnight hours attributed to the wrong day, which could drop the window and misreport the light's state.
- Disabled calendar events are now ignored when deriving timer state, matching how disabled daily schedules are already skipped. A disabled calendar event covering the current time no longer reports the light as on.
- While a device's detail fetch is failing, the carried-forward schedule is flagged stale and timer mode falls back to "on" instead of deriving on/off from a schedule that may no longer match the device.

### Internal
- Unified the daily and calendar schedule-evaluation paths into a single window-voting helper to remove the duplicated loops.

## [1.1.5] - 2026-06-26

### Fixed
- Transient cloud errors (502/504, timeouts, dropped connections) are now retried with backoff instead of failing the whole update, so a brief blip from `trimlight.ledhue.com` no longer flips the integration to "unavailable" ([#12])
- A device that's temporarily offline no longer loses its effect list and timer schedule in Home Assistant — the last-known detail is kept while only the live fields (connectivity, switch state) refresh, so the entity restores cleanly when the device comes back ([#12])
- The "Could not fetch detail for device" warning is now logged once per outage instead of on every 30-second poll, so an offline device no longer floods the log ([#12])

### Thanks
- [@jeffnewbold](https://github.com/jeffnewbold) for reporting the offline/error-fetching-data behaviour ([#12])

[#12]: https://github.com/Michael-Civitillo/trimlight-edge-ha/issues/12

## [1.1.4] - 2026-06-26

### Fixed
- Lights on a timer schedule now show as off in Home Assistant once the schedule turns them off — the device keeps reporting timer mode (`switchState=2`) whether the lights are currently lit or not, so the running state is now derived from the schedule's on/off windows instead of treating timer mode as always on ([#10])

### Thanks
- [@CptSugarFree](https://github.com/CptSugarFree) for reporting that timer-mode lights showed as on after the schedule turned them off ([#10])

[#10]: https://github.com/Michael-Civitillo/trimlight-edge-ha/issues/10

## [1.1.3] - 2026-06-23

### Fixed
- Effect dropdown no longer lags one selection behind — the active effect is now published to Home Assistant as soon as the command completes instead of on the next poll ([#7])
- Lights no longer flip to "off" in HA a minute or two after being turned on — turning on now sets the device's switch state to manual so the cloud shadow reports the device as on (previously `view_effect`/`save_effect` left the persisted switch state untouched) ([#7])
- Plain on/off toggle now lets the device resume the effect it was last showing instead of forcing the first saved effect or a stale "HA Color" slot, which could leave the strip static white ([#7])
- Color-to-color changes now repaint the physical lights — re-saving the "HA Color" slot updates the stored values but only `view_effect` makes the controller repaint, so a second solid color (e.g. red → blue) was silently ignored on the device while HA showed the new color ([#8])

### Thanks
- [@CptSugarFree](https://github.com/CptSugarFree) for reporting the effect-sync and "device shows off" issues ([#7])
- [@trevornorcross](https://github.com/trevornorcross) for reporting and precisely diagnosing the solid-color repaint bug ([#8])

[#7]: https://github.com/Michael-Civitillo/trimlight-edge-ha/issues/7
[#8]: https://github.com/Michael-Civitillo/trimlight-edge-ha/issues/8

## [1.1.2] - 2026-06-12

### Fixed
- Wrap network and HTTP errors in `TrimlightApiError` so failures surface cleanly instead of leaking raw exceptions
- Use the HA-configured timezone when sending the device's current date
- Recover automatically from a stale cached color effect id
- Drop a redundant device fetch during setup
- Harden effect list parsing and device payload handling against unexpected responses

### Changed
- README now documents how to obtain the API client secret

## [1.1.1] - 2026-05-19

### Added
- Brand icon and logo bundled with the integration for HA 2026.3+ local brand support — the Trimlight Edge logo now shows in the "Add Integration" picker and across the HA frontend

## [1.1.0] - 2026-03-28

### Added
- **Color picker** — pick any color from HA's color wheel and it applies as a solid static effect on the device
- **Brightness control** — brightness slider works with color picker and saved effects
- Rapid color change optimization — skips redundant API calls when the color slot is already active
- API request rate limiting (300ms minimum gap) to prevent server error 20000
- Connectivity check on startup (`ConfigEntryNotReady`) for graceful retry on boot
- Named constants for all API values (no more magic numbers)

### Changed
- Replaced deprecated `async_timeout` with Python 3.11+ `asyncio.timeout`
- Removed unused `preview_effect` API method (broken on firmware 1.17.4171)
- Improved error handling with `_LOGGER.exception()` for full stack traces
- Cleaner coordinator logging (merged data keys instead of full dumps)
- Uses `Platform.LIGHT` constant instead of string literal
- Added `integration_type`, `issue_tracker` to manifest for HACS compliance

### Fixed
- Color picker not working due to wrong effect category (was 1, device uses 2)
- Brightness changes resetting the active color
- Colors stopping after ~3 changes due to API rate limiting
- `set_switch_state(MANUAL)` clearing active effects after `view_effect`
- Pixel count exceeding API maximum in solid color effects

## [1.0.0] - 2025-03-22

### Added
- Initial release
- Cloud polling via `trimlight.ledhue.com` every 30 seconds
- Light entities with on/off, brightness, and effect selection
- Support for multiple devices per Trimlight account
- Availability tracking (online/offline)
- Config flow UI for entering Client ID and Client Secret
- HACS compatibility
