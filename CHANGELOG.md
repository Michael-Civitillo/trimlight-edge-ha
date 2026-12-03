# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Local control. A controller can now be set up over your local network, with no Trimlight account, no API credentials and no internet connection. Choose **Local network** when adding the integration, then pick the controller from the list of those found, or type its IP address. The light does everything the cloud-connected one does: on/off, effects, the colour picker and brightness, and it follows changes made in the Trimlight app or by a timer on the next poll. Existing cloud entries keep working unchanged
- A controller's address can be changed with **Reconfigure** on its entry. Adding a controller again under a new address updates the existing entry instead of creating a second one

### Changed
- Adding the integration now starts by asking how to connect: **Local network** or **Trimlight cloud**. The cloud option leads to the same Client ID and Client Secret form as before

### Notes
- The local protocol is not published by Trimlight. This follows the protocol notes from the [ha-trimlight-local](https://github.com/ayomomor/ha-trimlight-local) project
- A controller answers one app at a time. While the Trimlight app is open on a phone, a locally connected light keeps its last known state for about two minutes and then shows as unavailable until the app is closed
- Each poll passes the current time to the controller, as the Trimlight app does when it connects, so a controller set to automatic time follows Home Assistant's clock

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
