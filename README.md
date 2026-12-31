# homeassistant-alphaESS
![Project Stage](https://img.shields.io/badge/project%20stage-in%20production-green.svg?style=for-the-badge)
![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg?style=for-the-badge)


Monitor solar generation, battery storage, grid usage and EV charging in Home Assistant using the AlphaESS OpenAPI.

**Version 0.11.6** requires **Home Assistant 2026.11.0 or newer**. The setup instructions below use Home Assistant 2026.12.

## Upgrading to 0.11.6

- Keep your existing Alpha ESS entry. The default entity ID format is unchanged. [Home Assistant naming](#integration-options) is optional.
- [Startup now happens in stages](#startup-and-availability). Power and energy can appear before schedules, local diagnostics and EV chargers.
- Review the [new read-only entities](#new-read-only-entities) and set the [inverter time zone](#inverter-settings) for any site outside Home Assistant's time zone.
- Daily energy resets begin with the next site day. [Existing statistics stay in place](#currency-and-daily-history-sensors).
- The local **Register Key** sensor has been retired. Remove any dashboard cards or automations that referenced it. See [Local Inverter Support](#local-inverter-support).

## AlphaESS OpenAPI

The integration uses the AlphaESS Open API at [https://open.alphaess.com/](https://open.alphaess.com/), so you first need a developer account there with your inverter registered to it.

1. Navigate to [https://open.alphaess.com/](https://open.alphaess.com/) and choose the option to register an account.
2. Once registered and logged in, follow the instructions in your inverter's manual to find its SN and check code. See an example [here](https://imgur.com/a/Xm5t1s0).
3. Add your inverter to the developer portal using its SN and check code.
4. Home Assistant asks for the AppID and AppSecret the developer portal shows for your account.

Keep the AppSecret, check code and verification code private. Home Assistant masks the AppSecret when you enter it. Keep **Verify SSL Certificate** enabled and protect access to your configuration and backups.

If registering a system does not work, see [Issues with registering systems to the AlphaESS OpenAPI](#issues-with-registering-systems-to-the-alphaess-openapi).

## Installation

### Marketplace

The integration is in the default catalog of the Marketplace, which is built into Home Assistant from 2026.11 and replaces HACS.

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=CharlesGillanders&repository=homeassistant-alphaESS&category=integration)

1. Open **Settings > Marketplace** and search for **AlphaESS**, or use the button above.
2. Open the repository and install it.
3. Go to **Settings > Devices & services > Add integration** and search for **Alpha ESS**, or use this button:

   [![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=alphaess)
4. Enter the AppID and AppSecret from the AlphaESS OpenAPI developer portal.

A first install can be set up straight away. Updates appear under **Settings > Updates**. After installing one, follow the restart prompt. Marketplace takes over installations made through HACS before Home Assistant 2026.11 on its first start, so there is nothing to reinstall.

### Manual installation

1. Make a `custom_components/alphaess` folder in your Home Assistant configuration directory.
2. Copy the contents of this repository's `custom_components/alphaess` folder into it, including the `brand` folder.
3. Restart Home Assistant.
4. Go to **Settings > Devices & services > Add integration** and search for **Alpha ESS**.
5. Enter the AppID and AppSecret for your account on the Alpha ESS OpenAPI developer portal.

## Configuration

Each system bound to your developer account when you set up the integration gets its own inverter entry, listed under the AlphaESS entry in **Settings > Devices & services > Alpha ESS**.

### Integration options

Select **Configure** (the cog) on the Alpha ESS account entry. Saving reloads the integration. Apply or discard any pending schedule changes first.

| Option | Default | What it does |
| --- | --- | --- |
| Verify SSL Certificate | on | Keep this on to verify the AlphaESS cloud server's TLS certificate. |
| Use Home Assistant entity ID format | off | Let Home Assistant use the device and translated entity name when it creates an ID. Existing registered IDs stay unchanged. |
| Full poll interval (seconds) | 60 | Refresh all inverters, including summary, power, daily energy, schedules, chargers and configured local diagnostics. Accepts 10–3600. |
| Alt polling mode (split fast/slow) | off | Rotate through the inverters, one per fast poll, for live power where supported, daily energy and known EV charger status. Full polls still refresh all systems. |
| Fast poll interval (seconds) | 15 | Time between fast polls in split mode. Accepts 10–300. With multiple inverters, each one waits its turn. |
| Assume scheduled charging and discharging are enabled when unknown | off | See [The enable flags are write-only](#the-enable-flags-are-write-only). |

By default, a new entity gets an ID such as `sensor.<sn>_daily_pv_generation`, with the inverter serial in lower case. Turning on **Use Home Assistant entity ID format** also enables device-relative, translated names. Changing the option does not rename registered IDs or reset custom names. Check **Settings > Devices & services > Entities** for the exact ID to use in a dashboard or automation.

### Inverter settings

Select the pencil (**Reconfigure**) on an inverter's row under the Alpha ESS entry.

- **IP Address (optional)** connects to the inverter's dongle. See [Local Inverter Support](#local-inverter-support).
- **Inverter time zone** sets the calendar day for energy readings and the local clock for duration buttons. Home Assistant also uses it for Storion-S5 timestamps that omit the UTC offset. Leave it blank to follow Home Assistant or enter an IANA time zone such as `Australia/Adelaide`.
- **Disable notifications on charge/discharge confirmation** is on by default. Turn it off to get a persistent notification for each duration button, schedule Apply or Discard, Reset and EV charger command, including the ones that fail. Failures are raised in Home Assistant either way.
- **Battery controls** selects which battery settings Home Assistant can change on this inverter. See [Battery control profiles](#battery-control-profiles).
- **Unbind inverter from account** removes the system from both your AlphaESS developer account and Home Assistant.

### Adding an inverter

**Bind Inverter** on the Alpha ESS entry adds a system to your developer account from Home Assistant. Enter its serial number (SN) and check code. AlphaESS sends a verification code to the email or phone registered for the system. Entering that code binds the system and reloads the integration.

### Re-authentication

If AlphaESS rejects your credentials, Home Assistant asks you to reauthenticate. You can also rotate the AppSecret in advance using **Reconfigure** on the **account** entry. Both flows validate the new secret against the existing AppID and keep your inverter settings. To use a different AppID, add a separate Alpha ESS entry.

## Startup and availability

At startup and on reload, the integration reads the account's system list once. For a single inverter that supports live power, Home Assistant shows the first valid power reading while daily energy and summary data load in the background. On a shared account with exactly one configured local logger, the integration prioritises that inverter, then loads each remaining inverter in turn. Each publishes live power as soon as it is available. Connectivity and freshness indicators stay unavailable until a system responds or a read fails.

If the first power reading is missing, the integration checks the other measurements before deciding whether setup can proceed. Shared accounts with no unique local logger and systems prioritising a Storion-S5 still load all measurements together. The Storion-S5 uses the latest available state-of-charge sample from the day's history because it lacks the live power endpoint.

Schedule checks, charger discovery and local diagnostics run in the background. All stages share the same cloud rate limit.

Income sensors wait for a recognised currency or a usable measurement from their own inverter. Empty readings and rejected carryovers alone cannot set the currency.

In split polling mode, each inverter requests a new summary on its first turn after local midnight. **Today's Income** and **Today's Generation** become unavailable while the inverter waits its turn. If that summary request fails, Home Assistant waits for the next full poll to retry. The daily energy counters follow their own source date.

**Wait for the relevant control to become available before sending a command.** Battery and EV writes are blocked while startup is incomplete. Automations that run at Home Assistant startup should wait for their target entity instead of using a fixed delay. A charger or connector that first appears on a later poll is added automatically.

Availability is tracked per inverter. A working system on the same account cannot make another system's missing power data look current. A failed power read can leave daily energy available. If an inverter repeatedly fails, the integration spaces out retries while continuing to poll the others. [Local diagnostics](#local-inverter-support) can still work during a cloud outage.

After three consecutive failures while another inverter still answers, the integration retries that inverter at its first opportunity at least five poll ticks later. If none answers, the next poll retries the whole account, subject to AlphaESS rate limits. Configured local loggers are checked during a cloud outage. A failed logger read clears the old readings.

Routine polls read power near the end to keep readings fresh when AlphaESS slows an account down. If the remaining requests take longer than twice the full poll interval, the oldest readings can still become unavailable. Check **Last Successful Power Update** and **Telemetry Stale** before using power data in an automation.

## New read-only entities

This release adds **22 read-only entity types**. On a fully supported inverter, eight are enabled by default and eleven are optional. Each detected EV charger adds three enabled binary sensors. To enable an optional entity, open **Settings > Devices & services > Entities**, filter for **Alpha ESS** and disabled entities, then open the entity's settings and enable it.

| Entity | Default | What it reports |
| --- | --- | --- |
| Grid Import Power, Grid Export Power | Enabled | Power in each direction in W. A valid reading shows zero in the inactive direction. |
| Battery Charging Power, Battery Discharging Power | Enabled | Power entering and leaving the battery in W. |
| Battery Operating State | Enabled | Charging, discharging or idle, based on battery power. |
| Estimated Stored Energy | Enabled | Estimated energy currently in the battery in kWh. |
| Inverter Cloud Connectivity | Enabled | Whether this inverter returned usable cloud measurements. Its attributes explain battery control and energy availability. |
| Telemetry Stale | Enabled | A problem when power data is missing, the latest power read failed or the last successful reading is older than twice the full poll interval. |
| Battery Charging, Battery Discharging | Optional | Separate on/off indicators for automations. |
| Last Successful Power Update | Optional | When Home Assistant last obtained a usable power reading for this inverter. |
| Last Successful Daily Energy Update | Optional | When Home Assistant last received a dated daily report with a usable counter. |
| Last Successful Summary Update | Optional | When Home Assistant last received a summary with a usable measurement, even if income was missing. |
| Configured Battery Control Profile | Optional | The local **Battery controls** selection. Only the AlphaESS app can confirm the actual working mode. |
| Schedule Data Source | Optional | Periodic, legacy backup, legacy override or none. An inconclusive initial read leaves this unavailable. |
| Schedule Cycle Type | Optional | Daily or weekly for a readable periodic schedule. |
| Charge Period Count, Discharge Period Count | Optional | All periods in each committed periodic list, including those beyond the two editable slots. |
| Pending Schedule Changes | Optional | Whether a local schedule draft awaits Apply or Discard. |
| EV Connected, EV Charging, EV Charger Fault | Enabled per charger | Cable presence, active charging and fault status from that charger's reported state. See [EV charger controls](#ev-charger-controls). |

The Storion-S5 omits the four directional power sensors, Battery Operating State and the two battery direction indicators. For dated Storion-S5 readings, **Last Successful Power Update** shows the sample time. A repeated sample expires after ten minutes or twice the full poll interval, whichever is longer. For samples without a timestamp, Home Assistant uses the time of receipt. Failed reads and gaps longer than twice the full poll interval still mark telemetry stale.

Invalid measurements affect only the readings that depend on them. A measured zero and negative values for signed power remain valid.

### Why a control or reading is unavailable

Open **Inverter Cloud Connectivity** on the inverter's device page and expand **Attributes**.
These details stay on the connectivity entity so you can read them while an affected control or sensor is unavailable.

| Attribute | What to check |
| --- | --- |
| `control_profile` | The battery profile selected in Home Assistant. Confirm the operating mode separately in the AlphaESS app. |
| `schedule_status` | Whether you can edit periodic or legacy schedules. A read-only profile locks the controls even when the inverter is online. If the schedule source changed, discard the draft before editing again. |
| `backup_reserve_status` | Whether the profile permits reserve changes and the timed schedules have been verified off. |
| `solar_to_battery_status`, `solar_to_load_status` | Whether the source date and daily counters support each estimate. Compare the two counters for the same day if they disagree. |
| `today_income_status` | Whether the cloud summary includes a numeric income. A reported zero is valid. |

During startup, these attributes show which readings are still pending. If a request fails, the status identifies the failed request. If AlphaESS replies with missing or inconsistent values, the status identifies the missing field or conflicting counters instead. The optional update timestamps retain their last successful times through failed reads and reset on reload.

An offline status takes precedence over an old reading. A failed power read alone can leave the daily counters usable.
These explanations use the existing poll results. They never enable a control or send a command.

### Estimated Stored Energy

Home Assistant multiplies **Current Capacity** in kWh by the battery state of charge divided by 100.
For example, 9.09 kWh at 60% gives about 5.45 kWh. Current Capacity already reflects
the usable percentage reported by AlphaESS. Applying that percentage again would understate the estimate.

This is a snapshot of stored energy. It includes any backup reserve and does not account for conversion losses.
It cannot tell you how much the battery can deliver to the house. Missing or invalid capacity, missing or
stale charge level, or loss of cloud connectivity makes the estimate unavailable. A fresh 0% level gives 0 kWh.
The Storion-S5 uses its latest usable **State of Charge** sample.

## Charge and discharge schedules

Home Assistant uses `getTimeChargeBySn` and `setTimeChargeBySn` for a
readable periodic schedule. If AlphaESS rejects the periodic read with
`6017`, Automatic uses the older two-slot charge and discharge settings.
If a previously readable schedule loses access, Home Assistant reports the
change immediately and blocks retries until a poll displays the legacy
settings. Review those settings before submitting another change.
A refusal on a periodic **write** leaves the schedule read-only. Per-period
power is available only through the periodic endpoints.

### Battery control profiles

Select **Reconfigure → Battery controls** on the inverter's row. Check the
working mode in the AlphaESS app first. The public API cannot report it.
Selecting a profile changes what Home Assistant can write on this inverter.

| Battery controls | When to use it |
| --- | --- |
| **Automatic** (default) | Keep the existing scheduling behavior. If all five periodic fields are null, monitoring continues and timed controls stay unavailable. |
| **Price-Based Control (read-only)** | Let the AlphaESS app manage the battery. Home Assistant blocks battery reserve and timed schedule changes, including service calls from existing automations, even when the cloud returns a populated schedule. |
| **Self-Consumption Plus (read-only)** | Select this when the AlphaESS app shows Self-Consumption Plus, available on supported Australian systems. Set the daily grid-charging window and optional energy cap in the app. Home Assistant keeps monitoring and blocks schedule and backup reserve changes. |
| **Self-Consumption backup reserve** | Use the app's Self-Consumption mode with both timed schedules disabled. The **Battery Backup Reserve** number and `alphaess.set_backup_reserve` change the legacy discharge cutoff. Timed schedule edits are disabled. |
| **Legacy two-slot scheduling when periodic data is empty** | Use only after confirming the inverter follows the two legacy slots. An explicit five-null periodic read and complete legacy settings allow timed controls to use those slots. A populated legacy response alone cannot establish which settings the inverter follows. |

Update the profile before switching modes in the AlphaESS app. A reserve
or schedule write accepted by the legacy API can have different effects
across inverter models. Verify the first change against the app.

With Self-Consumption Plus, the battery can charge from solar and the grid
during the configured window. It returns to ordinary Self-Consumption when
the window ends or the daily grid-energy cap is reached. The public API does
not document controls for this window or cap. [AlphaESS Self-Consumption Plus guide](https://docs.alphaess.com/apps/alphaess-app/resi/modes/self-consumption-plus.html)

### Editing schedules with Home Assistant entities

Changes to charge/discharge times, cutoff SOC values, enable switches, and
per-slot power values are staged locally. They are not sent while you are still
editing related fields. Times are rounded to the nearest 15 minutes, as required
by AlphaESS.

While a draft is open, the switches show what **Apply** will send. A duration button or legacy reset can update the confirmed schedule immediately. Fields you edited keep their staged values, and the switch's `last_confirmed_state` attribute shows the confirmed setting. Discarding a draft during an outage leaves the connectivity status and retry timer unchanged.

AlphaESS has no "empty" time value — an unused slot is stored as start equal
to end (usually `00:00`–`00:00`). The time entities show such slots as
**unknown** and the period sensors as **Not set**, rather than pretending a
zero-length midnight window is configured. Setting both halves of a slot to
different times brings it to life; the write path already treats equal times
as "slot off". A half you have just staged keeps showing the staged time even
while it still matches the other half, so a half-finished edit does not read as
a lost one.

1. Edit all of the related time, SOC, switch, and power entities.
2. Select **Apply Charge/Discharge Schedule** to send the complete draft.
3. Select **Discard Schedule Changes** instead to abandon the draft and return to
   the latest remote values.

The Apply and Discard buttons are available only while a draft exists. Normal
polling keeps the draft visible instead of resetting an end time while the other
fields are being edited. A failed or conflicted Apply also keeps the draft so it
can be reviewed, retried, or discarded. Drafts are held only for the current
integration session, so apply or discard them before reloading Home Assistant or
the config entry. An entity's Home Assistant `Last changed` timestamp records a
local draft edit; it is not proof that AlphaESS accepted or activated a schedule.
Apply and Discard are temporarily unavailable while an Apply transaction is in
flight. If another entity edit arrives before that transaction finishes, the
accepted snapshot is reported and the newer edit remains pending for another
Apply.

Home Assistant blocks further edits and Apply if the schedule source changes
between the periodic and legacy APIs, even if a later poll switches back.
It also blocks a draft when deleting a period would move a pending edit
to another period. Select **Discard Schedule Changes**, review the current
schedule and start a new draft. If Apply detects an external change to a
legacy schedule, Discard shows the fresh values immediately.

The entity UI exposes the first two charge periods and first two discharge
periods. When a readable periodic schedule already exists, editing those periods
preserves its cycle type, weekday selections, per-period power, and any additional
periods that the UI does not expose. Changing a side's cutoff SOC applies that
limit only to the first two slots represented by Home Assistant; extra app-only
periods keep all of their writable fields unchanged.

Duration charge/discharge buttons and service calls are immediate actions;
they do not create a draft and do not require the Apply button. They still
fail safely when the existing periodic resource cannot form a complete valid
replacement. The charge/discharge services accept optional per-slot power
fields, which are required when the call creates a new periodic slot.

**Reset Charge/Discharge** exists only for backup mode, where it zeroes both
legacy two-slot stores. The periodic schedule cannot be cleared through the
API (empty period lists are rejected), so on periodic-governed systems the
button reports unavailable — clear the schedule in the AlphaESS app instead.

The duration buttons retarget only period/slot 1 of their side, carrying its
existing power and cutoff over, and leave every other period untouched — in
backup mode, slot 2 is likewise preserved from a fresh read. The start rounds
up to the next quarter-hour in the inverter's time zone. On a weekly schedule
the first period must include the **start day**. A press at 23:50 on Thursday
needs a Friday period. If the interval spans a clock change or either endpoint
is in a repeated hour, the button asks you to try again after the change. A press
rejected by the 30-second cooldown fails with a visible error instead of
quietly doing nothing.

The one-sided duration buttons and `setbatterycharge`/`setbatterydischarge`
services cannot initialise a completely empty periodic resource: AlphaESS requires
both a charge list and a discharge list in the same replacement. They require the
opposite list and a valid power for the target slot to exist already. To initialise
both sides, stage the charge and discharge entities (including explicit power and
SOC values) and use Apply. Pending entity drafts are deliberately not consumed by
the immediate buttons or services.

### Driving schedules from an automation (Predbat and similar)

An automation has two surfaces here, and an inverter should use only one of
them:

- **Immediate** — `alphaess.setbatterycharge` / `alphaess.setbatterydischarge`.
  One call is one complete transaction. Every time field is required, so each
  call rewrites both slots of its side: a slot passed as `00:00`–`00:00` is
  removed from a periodic schedule, including one the AlphaESS app created.
- **Staged** — write the time, cutoff SOC, power and switch entities, then press
  **Apply Charge/Discharge Schedule** with `button.press`. This is the surface an
  optimiser should use: a whole plan change becomes a single API write, slots
  that are not named keep their values, and nothing has to be restated.

Do not mix them on one inverter. A service write replaces the remote schedule,
so a draft staged before it fails its next Apply as a conflict.

The examples below use the default serial-prefixed IDs. An existing entity may
also have a device or area in its ID, especially if you opted into
[Home Assistant naming](#integration-options). Look up each ID in the entity
list before copying these examples. If you manually rename or recreate IDs,
update any automations, scripts and dashboards that use them.

| Purpose | Entity |
| --- | --- |
| Charge window 1 | `time.<sn>_charge_start_time_1`, `time.<sn>_charge_end_time_1` |
| Discharge window 1 | `time.<sn>_discharge_start_time_1`, `time.<sn>_discharge_end_time_1` |
| Enable flags | `switch.<sn>_scheduled_charging`, `switch.<sn>_scheduled_discharging` |
| Cutoff SOC | `number.<sn>_charge_cut_off_soc`, `number.<sn>_discharge_to_soc` |
| Per-period power (periodic systems only) | `number.<sn>_charge_power_1`, `number.<sn>_discharge_power_1` |
| Commit or abandon a draft | `button.<sn>_apply_charge_discharge_schedule`, `button.<sn>_discard_schedule_changes` |
| Which store governs the system | `sensor.<sn>_periodic_schedule_read` |
| Last confirmed enable flags (not the working mode) | `binary_sensor.<sn>_recorded_schedule_flags_enabled` |

#### Predbat

Predbat already drives inverters that stage settings and then press an apply
button (`time_button_press`), so it needs no custom service templates — only a
custom inverter definition in `apps.yaml`. Everything not listed is inherited
from Predbat's GivEnergy defaults, and slot 2 is left to the AlphaESS app.

```yaml
  inverter_type: ALPHA
  inverter:
    name: AlphaESS
    has_rest_api: False
    output_charge_control: "none"      # per-period power is not an inverter charge rate
    has_charge_enable_time: True
    has_discharge_enable_time: True
    has_target_soc: True
    has_reserve_soc: False             # Discharge To SOC is a cutoff, not a Predbat reserve
    has_timed_pause: False
    has_ge_inverter_mode: False
    charge_time_entity_is_option: False
    soc_units: "%"
    time_button_press: True            # press Apply once the draft is staged
    write_and_poll_sleep: 2
    support_charge_freeze: False
    support_discharge_freeze: False
    can_span_midnight: False

  # Control
  charge_start_time: time.<sn>_charge_start_time_1
  charge_end_time: time.<sn>_charge_end_time_1
  scheduled_charge_enable: switch.<sn>_scheduled_charging
  charge_limit: number.<sn>_charge_cut_off_soc
  discharge_start_time: time.<sn>_discharge_start_time_1
  discharge_end_time: time.<sn>_discharge_end_time_1
  scheduled_discharge_enable: switch.<sn>_scheduled_discharging
  charge_discharge_update_button: button.<sn>_apply_charge_discharge_schedule

  # Read
  soc_percent: sensor.<sn>_instantaneous_battery_soc
  soc_max: sensor.<sn>_installed_capacity
  inverter_limit: sensor.<sn>_inverter_nominal_power
  battery_rate_max: 5000               # W, from the battery spec; the inverter
                                       # nominal rating is not a battery rate
```

With more than one inverter, Predbat expects the `inverter:` block and each
argument as a list, one entry per inverter. The keys inside `inverter:` belong
to Predbat, not to this integration; check them against your Predbat version.

What this setup depends on:

- **Charge period 1 and discharge period 1 must already exist**, created in the
  AlphaESS app. An unused slot is stored as start equal to end and reads as
  `unknown`, which Predbat cannot parse as a window, and no one-sided write can
  create both sides at once.
- **Leave Scheduled Discharging on** if you do not want Predbat's temporary
  charge-disable step to leave both schedules disabled while it moves a window.
- **Times are rounded to the nearest 15 minutes.** Predbat reads an entity back
  after writing it and warns when the value differs, so keep
  `inverter_clock_skew_start` and `inverter_clock_skew_end` at 0 and expect that
  warning for any window that does not land on a quarter hour. The schedule
  still applies, rounded.
- **Predbat cannot see whether an Apply succeeded.** Home Assistant timestamps a
  button press before the write is attempted, so every press looks successful to
  it. The real outcome — accepted, refused with the API's return code, or
  explicitly unknown after a timeout - is raised in Home Assistant and, where
  relevant, as a persistent notification. Look there when the plan and the
  inverter disagree.
- **Each Apply is one full transaction** (fresh read, then one write), and moving
  a window costs two because Predbat disables the charge flag first. Weigh that
  against the request limits described below.
- **Set both enable switches once before letting Predbat write.** The periodic
  API cannot report whether scheduled charging and discharging are on, so until
  Scheduled Charging and Scheduled Discharging have an answer every write is
  refused — see *The enable flags are write-only* below.

If you drive the services from Predbat instead, note two things about its
service templates: falsy values are dropped before the call, so `enabled: false`
is never sent and the service is rejected for a missing required field; and
`{charge_start_time}` resolves to the entity named by the `charge_start_time`
argument rather than to the plan, defaulting to `00:00:00` when that argument is
absent — which asks this integration to delete the period rather than to move
it.

### Safe writes and external-change conflicts

Before an Apply or immediate action, the integration reads a fresh copy of
the store the system runs on — the app-facing periodic resource, or in
backup mode the legacy two-slot resources — patches only the requested
fields, and serialises writes per inverter.

Periodic writes replace both lists. Home Assistant checks every period's
start and end times and any weekday selections, including periods you
didn't edit. If a period is malformed, correct it in the AlphaESS app
before trying again.

If a refresh finds a changed schedule while Home Assistant still shows the
previous periods, wait for the new values to appear before starting a draft.
When a draft is opened, the integration records the schedule on which it
was based. If the remote schedule changes before Apply, the write is rejected
as a conflict instead of overwriting the newer schedule. Discard the draft,
allow fresh values to load if necessary, review them, and stage the change
again. Immediate actions and services have no long-lived draft, but still start
from a fresh read. If one succeeds while a draft is open, untouched draft fields
are rebased onto the new remote schedule while explicitly staged fields remain
pending. An immediate action uses only its own arguments plus the last confirmed
enable pair; it never consumes staged switch values before Apply.

An immediate action cannot clear a conflict with an earlier app edit. If you
press **Apply** while a service or button is updating the same inverter, Home
Assistant waits for it to finish and checks the updated schedule. Only edits
you had made when you pressed **Apply** are submitted. Later edits stay pending.

The diagnostic binary sensor **Recorded Schedule Flags Enabled** reports whether
either flag in Home Assistant's last confirmed pair is on. Its unique ID remains
compatible with the former **Time Based Control Active** entity so an existing
registry entry is renamed in place and keeps its entity ID
(`binary_sensor.<sn>_time_based_control_active` on such installs). It is
deliberately not a working-mode sensor: AlphaESS OpenAPI exposes no
authoritative way to tell **Time Based Control** from **Self Consumption
(Plus)**.

### The enable flags are write-only

`gridChargeCycle` and `ctrDisCycle` are the scheduled charge/discharge intent
sent with a periodic replacement. They are effectively **write-only**: probing
on issue #267 showed `getTimeChargeBySn` can answer `0` for both regardless of
the inverter's app-selected working mode, while `setTimeChargeBySn` accepts the
explicit pair it is sent.

| sent | recorded schedule intent |
| --- | --- |
| `1 / 0` | scheduled charging on, scheduled discharging off |
| `1 / 1` | both schedules on |
| `0 / 1` | scheduled charging off, scheduled discharging on |
| `0 / 0` | both schedules off |

That pair does not reveal or reliably change the app's overall working mode.
In Self Consumption modes the cloud may still accept and retain schedule edits,
but the inverter may not physically act on them until its mode is changed in the
AlphaESS app.

Two consequences follow, and the integration is built around them.

**The read is never echoed back.** A replacement built from the read could post
an invented `0/0` pair on every write. Snapshots therefore drop both flags, and
every write sends only values that came from the user or the last confirmed pair.

**The switches are the record.** *Scheduled Charging* and *Scheduled
Discharging* store their confirmed values separately from any displayed draft.
On restart, Home Assistant waits for a readable periodic schedule before
restoring those values. An empty or legacy schedule discards the saved periodic
flags. A pending draft never becomes confirmed through a restart. If either
flag is unknown, stage both switch choices and press Apply once to establish
the pair.

If a periodic write loses its reply, Home Assistant keeps only switch values
that would be the same whether the write succeeded or failed. It never
automatically replays the request. Check the AlphaESS app, then explicitly
set both switches and Apply. An explicit disable is sent even when the old
record said both were off. Home Assistant saves a per-inverter safety check
in the config entry so a disabled switch or an older restored state cannot
remove the reserve block after a reload.

When upgrading from v0.9.0, older saved switch values have no record of
which scheduling endpoint supplied them. For a periodic schedule, set both
switches to the intended values and press **Apply Charge/Discharge Schedule**
once if Home Assistant asks for the enable flags. Subsequent restarts restore
values confirmed for the periodic endpoint.

**Or tell the integration to assume.** Systems in the UK and Europe read the
pair back as `0/0` whatever the app shows, so a fresh install there has no
record at all, and every one-sided write — a service call from an automation,
a duration button — is refused until the switches have been set once. The
option **Assume scheduled charging and discharging are enabled when unknown**
(Settings → Devices & Services → AlphaESS → Configure) changes only that
case: a flag Home Assistant has no record of is sent as `1` instead of the
write being refused. A switch you have set always wins, and the pair sent is
recorded as soon as AlphaESS accepts the write, so the assumption is used at
most once per system per session; the log says when it was. Leave it off if
either scheduled charging or scheduled discharging is meant to stay off in
the app, and set the switches instead. It is off by default.

Timed schedule writes require a profile that permits them and a complete
schedule that can be read and safely replaced. A recorded `0/0` pair does not lock them, because the
same flags and schedule contents cannot tell Home Assistant which working mode
the AlphaESS app selected. In legacy backup mode the flags are read-write fields,
but they still are not treated as an overall working-mode endpoint.

The diagnostic sensor `Periodic Schedule Read` reports:

- `readable` - Home Assistant obtained the periodic settings.
- `unreadable` - AlphaESS definitively rejected the GET with error `6017`.
  Automatic can use the two-slot endpoints when the legacy settings are complete.
- `no_schedule_data` - AlphaESS returned null for the cycle type, both enable
  flags and both period lists. Home Assistant checks again on subsequent full
  polls. Repeated identical responses produce one warning per inverter until
  the condition changes.
- `unknown` - the integration has not yet obtained a definitive usable response.

An empty or malformed response, a transient error, or an `unknown` read state
fails closed: schedule entities remain unavailable and writes are refused
until a full periodic read succeeds. The integration never builds a
replacement schedule from anything but a fresh read, because doing so could
erase weekly settings, extra periods, or power values that it cannot see.

### Reporting a schedule problem

**Settings → Devices & Services → AlphaESS → ⋮ → Download diagnostics** answers
most of what a report needs, without anyone having to sign API requests by hand.
Alongside the usual entry and entity data, the `schedule` section carries one
atomic completed-poll snapshot per inverter:

- `control_profile`, `governing_store` and `periodic_read` identify the local selection, scheduling endpoint and latest periodic read result;
- `capabilities` — schedule read/write capability plus the explicit fact that
  working mode is unavailable through OpenAPI;
- `enable_intent` / `enable_last_sent` — the write-only pair, which nothing else
  can report;
- `periodic_snapshot` and `legacy_snapshot` — what each store actually held,
  including an empty period list or a stale window the app no longer shows;
- `draft` — what was staged when that poll completed;
- cooldowns and consecutive poll errors.

`schedule_live` separately reports the current draft, dirty fields, and
in-flight Apply state. Keeping it separate prevents a diagnostics download
during a sequential multi-inverter poll from pretending that live transaction
state and completed-poll data came from the same tick.

The `coordinator.api` section reports the current call spacing and whether the
fast lane is still active, which is what to check when something else is sharing
the same API account. Serials are replaced with `inverter_1`, `inverter_2` and so
on, and credentials, keys and addresses are redacted.

#### Exporting the raw API responses

The diagnostics download carries the parsed entity view. For a redacted
copy of the underlying responses, call `alphaess.export_raw_snapshot` in
**Developer tools > Actions** or use it from a script with
`response_variable`. It uses data already held in Home Assistant and makes
no new requests. The export includes the latest available account, summary,
energy, power, schedule, EV and local dongle reads, plus parsed data, schedule
state and request timing. A rejected call records its return code. A transport
failure records the exception. For a startup issue, check whether the
background reads have completed before interpreting a missing endpoint.

The export replaces known serials with labels such as `inverter_1` and
`ev_charger_1`. It redacts known credentials, register keys, Wi-Fi details
and local dongle serials. Verification and binding codes are excluded from
the request history. Review the export before sharing it, especially if
AlphaESS has added fields or error messages. With one loaded Alpha ESS entry
you can omit the target. Otherwise pass `serial`, `config_entry_id` or
`device_id`.

```yaml
action: alphaess.export_raw_snapshot
data: {}
response_variable: snapshot
```

For the order of reads, edits and writes, temporarily enable integration
debug logging.

```yaml
logger:
  default: warning
  logs:
    custom_components.alphaess: debug
```

Debug logs can include serial numbers, schedule values and parts of API
responses. The integration withholds binding codes and limits long responses.
Turn debug logging off after reproducing the issue. Review logs separately
from the redacted exports and remove private information before posting.

### AlphaESS API limitations

- The periodic API requires at least one complete charge period **and** one
  complete discharge period: an empty list answers `6001` and a missing one
  `10001`. The integration never inserts a fake `00:00-00:00` period. If either
  list would be empty, Apply fails rather than replacing an app-managed schedule
  with incomplete data. AlphaESS itself will happily *store* an empty list, so a
  system with no discharge periods cannot be written to from Home Assistant at
  all until one exists — add a period to that side in the app, or give it one and
  turn its switch off, which is how the API is told to run a single side.
- Both a start and end time must be set before adding a new period. Existing
  weekly periods keep their weekdays when edited. The entity UI has no weekday
  selector, so a period added to a weekly schedule runs on the same days as the
  period it is added alongside — the newer AlphaESS app writes "every day" as a
  weekly schedule covering all seven, so that is usually what you want. Change
  the days in the app if it is not. A weekly schedule with no existing period on
  that side has nothing to copy, and adding one there is refused.
- Existing per-period power values are preserved. Adding a brand-new period
  requires an explicit positive power value for that slot; the inverter's nominal
  `poinv` rating is not a verified battery charge/discharge rate and is never used
  as a fallback.
- Periodic SOC limits must be from 10% through 100%, and every period must contain
  a valid positive power value. Invalid remote data is reported instead of being
  silently clamped or replaced.
- The periodic schedule cannot be cleared through the API (empty period lists
  are rejected), which is why the Reset button works only in backup mode.
  Clear a periodic schedule in the AlphaESS app.
- AlphaESS reports `6008` only as generic `Set failed`. Overlapping charge and
  discharge windows are one documented cause, but the code is not conclusive. The
  log records the periods sent and retains the original API explanation.
- A **discharge** period does not force export to the grid. On the systems
  probed on #267 it governs whether the battery may discharge to support the
  house load during the window; feed-in and export control are not exposed
  through these endpoints.
- A `200` from `setTimeChargeBySn` means the cloud stored the schedule, and the
  next poll re-reads it. The integration does not poll back to confirm that the
  inverter has activated a period; the AlphaESS app's active-period indicator
  and the battery power readings are the check for that.

A network timeout after a POST is not proof of rejection: the server might
have stored the request before the response was lost. Home Assistant reports that
outcome as unknown, retains the duration-button cooldown, and asks you to check the
AlphaESS app before retrying. In periodic mode the schedule lives in a single
store, so there is no partial-write case: a change either landed, was refused
with the API's own return code, or has that explicitly-unknown outcome. Backup
mode writes two separate stores, so a two-sided change there can partially
land; that is reported as a partial-write error naming what already applied.

## EV charger controls

Each charger reported by AlphaESS with its own serial appears as a child
device under the inverter. Each has its own model, serial, status, start and
stop buttons, and readiness indicators. **EV Charger Count** on the primary
charger reports the number discovered. A charger follows its parent when the
parent is disabled or removed.

**The current limit is shared.** AlphaESS accepts a charger serial for
start and stop commands, but its current-setting API takes only the inverter
serial. Home Assistant therefore exposes one **EV Charger Current Setting**
on the primary charger, adjustable from 6 to 32 A in 1 A steps. It cannot set
different limits for individual chargers on the same inverter. Check your
installation's permitted current before changing this setting.

In split polling mode the next refresh reads the limit back from the inverter
whose setting changed, even when another inverter is due for a fast poll. A
failed readback leaves the current unknown until it can be read again.

With default naming, the primary charger keeps IDs such as
`button.<sn>_start_charging`, `button.<sn>_stop_charging` and
`number.<sn>_ev_charger_current_setting`. Here `<sn>` is the inverter
serial in lower case. Additional chargers include their own serial in the
ID. The integration tracks chargers by serial so a reordered API list does
not redirect a button to a different charger.

If Home Assistant cannot identify the original charger reliably, the old
buttons stay unavailable. Use the controls linked to a confirmed serial.
The integration skips serials containing whitespace and reserves inverter
serials for the inverters themselves. A charger with conflicting serial
spellings or multiple reported owners cannot be started or stopped until
Home Assistant can identify it and its parent unambiguously.
An incomplete list or a padded serial cannot resolve an ownership conflict.
The charger count and current setting keep their existing IDs while other
chargers remain. If only a secondary charger can be linked safely during
setup, both shared entities appear under the inverter.

**Can Start Charging** and **Can Stop Charging** are advisory. Once the
inverter is online and the charger is discovered, the buttons send requests
even when the status is missing or already appears to match. AlphaESS
decides whether to accept the command. An account may have permission to
read status without permission to control the charger. After AlphaESS
accepts a start or stop request, Home Assistant requests a fresh status
from that charger. A failed read leaves its status unknown.

**EV Charging** is on while the charger reports charging. **EV Charger
Fault** is on for a reported fault. **EV Connected** is unavailable while
finishing or faulted because those states cannot establish cable presence.
An absent or unrecognised status leaves all three indicators unavailable.

## Energy dashboard setup

In **Settings > Dashboards > Energy**, choose sensors for the same inverter and metering point.
For a battery with total charge and discharge counters, choose **Total**. Use **Standard** for the signed
power direction where Home Assistant offers that choice.

| Energy setting | AlphaESS sensor |
| --- | --- |
| Grid energy consumed / returned | Daily Grid Consumption / Daily Feed-in |
| Grid power | Instantaneous Grid I/O Total (positive on import) |
| Solar production and power | Daily PV Generation and Instantaneous Generation |
| Energy into / out of the battery | Daily Battery Charge / Daily Battery Discharge |
| Battery power | Instantaneous Battery I/O (positive on discharge) |
| Battery capacity | Current Capacity |
| Battery state of charge | Instantaneous Battery SOC or State of Charge on the Storion-S5 |

Use the separate **Grid Import Power**, **Grid Export Power**, **Battery Charging Power** and
**Battery Discharging Power** sensors for displays that need one direction per sensor. Some models
omit live power. In Home Assistant 2027.1 the editor can offer to create energy helpers from
signed power. When using the native daily counters, skip those helpers to avoid counting a flow twice.
Keep existing metering sources if they already cover the same energy.

Use **Estimated Stored Energy** for a gauge or history graph. The dashboard's capacity field needs
the full usable capacity, and its charge and discharge fields need energy totals. Signed power alone
cannot separate solar charging from grid charging. See [Derived solar readings](#derived-solar-readings).
Home Assistant 2027.1 also supports fixed charges in Energy settings. Add each charge only once.

## Currency and daily history sensors

- Monetary sensors report an ISO 4217 currency code, which is what Home
  Assistant's monetary device class accepts. AlphaESS answers `moneyType` with
  either a code or the symbol and has changed which, so a symbol is resolved to
  a code. Home Assistant remembers the confirmed currency for each inverter
  across reloads. If the first usable summary omits the currency, the
  integration uses that saved code, then Home Assistant's configured
  currency if no code has been saved. For ambiguous symbols such as `$`,
  it prefers a matching saved currency, then a matching configured currency,
  then the most common currency for the symbol.
  If AlphaESS reports a conflicting currency, both income readings become
  unavailable until the expected unit is confirmed. If the change was
  intentional, reload the integration to discover the new unit. The
  `Currency Code` diagnostic sensor shows the unit selected for the inverter.
- Daily energy readings and their source date are available as separate sensors.
  - `Daily PV Generation`
  - `Daily Grid Consumption`
  - `Daily Feed-in`
  - `Daily Grid Charge`
  - `Daily Battery Charge`
  - `Daily Battery Discharge`
  - `Daily EV Charging Energy`
  - `Daily Energy Date`

### Site days and Recorder statistics

The integration requests the current date in the [inverter time zone](#inverter-settings).
**Daily Energy Date** shows the date AlphaESS actually returned. If a reading
arrives late, its source date determines the cycle. A missing or invalid date
makes the seven daily energy totals and both derived solar readings unavailable.
After accepting a newer day, the integration rejects older samples and
dates beyond the requested day. Changing a site's time zone keeps the
current day's reset timestamp until the next valid day begins.

When an account first loads after the upgrade, Home Assistant records a one-time
cutoff. These nine totals begin publishing a `last_reset` timestamp when the
source date reaches the next midnight at that inverter's site. This avoids
counting the day's existing energy a second time during a midday upgrade.
Reloading the integration keeps the cutoff. The integration leaves earlier
Recorder history and statistics untouched.

**Today's Income** has its own cutoff and reset cycle. AlphaESS supplies
income in an undated summary, so the integration uses the day it requested
that summary. If the first reading of a new day repeats the previous day's
nonzero amount, Home Assistant waits for it to change before counting it.
Home Assistant saves the last accepted amount on reload, during a clean
shutdown, and when it detects a repeated amount across midnight.
The comparison still applies if a configured inverter temporarily disappears
from the cloud's system list and later returns.
A reported zero is valid, and corrections within a day can reduce the total.

### Derived solar readings

| Reading | Calculation using AlphaESS daily counters |
| --- | --- |
| Solar to Battery | Battery charge (`eCharge`) minus grid charge (`eGridCharge`) |
| Solar to Load | PV generation (`epv`) minus feed-in (`eOutput`) |

These are estimates. **Solar to Load** can include energy used to charge the
battery, and feed-in can include battery exports. Adding **Solar to Load** and
**Solar to Battery** can double count energy.

A missing, non-numeric or negative input, or a component larger than
the corresponding total, makes the derived reading **unavailable**. A valid
difference of zero still reports zero. The source counters remain visible
when available, so you can compare them for the same **Daily Energy Date**.
The derived sensors use Home Assistant's `total` state class so a downward
correction during the day does not start another cycle.

In a diagnostics download, `daily_energy` explains missing derived readings
for each inverter. For example, `grid_charge_exceeds_battery_charge` means
the reported grid charge exceeds total battery charge for that day.
`today_income_reported` distinguishes an accepted **Today's Income**, including
zero, from a missing or withheld value. For a `currency_mismatch`, compare
`Currency Code` with `Reported Income Currency` in the diagnostic data.
The latter appears when the cloud identifies a single currency.

## AlphaESS request limits

The shortest configurable **poll interval** is 10 seconds. A poll can
involve several requests. Each account sends one cloud request at a time.
During setup, the first live power request can start 600 ms after account
discovery started, allowing at least 250 ms after the discovery response.
This applies once per account and only when those two requests are consecutive.
Home Assistant still waits for a valid reading before completing setup.

For routine polling, a different endpoint can start one second after the
previous successful request started, with at least half a second after its
response. For example, a 400 ms read leaves a 600 ms wait.
Consecutive calls to the same endpoint, control operations and calls after
a failure keep the full one-second wait after the response.

If AlphaESS returns `6053` during polling, the integration retries once at
the documented 10-second spacing and keeps that slower pace for the session.
An HTTP 429 also switches the account to the slower pace. The coordinator
respects `Retry-After` and does not replay the rejected HTTP request.
Large accounts and rate limits can extend the time between updates. Cloud
requests have a 15-second timeout. Integration diagnostics report the
shortest observed read gaps and cumulative seconds of waiting saved.
The `startup_power_timing` field shows discovery duration, actual spacing
and the wait saved compared with routine polling on that startup.

Staged Apply avoids the old burst of one full replacement per entity edit, but
the server remains authoritative and may reject an Apply, duration button, or
service call made too soon. The 30-second guard on the duration buttons
prevents accidental double presses.

## Local Inverter Support

Each inverter can be given the local IP address of its AlphaESS dongle, which
Home Assistant must be able to reach (preferably on the same subnet). With an
address set, the integration also reads the dongle directly:

- Diagnostic sensors show the local IP, Wi-Fi, Ethernet, 4G and cloud
  connection status, connected SSID, software and hardware versions and
  device serial number.
- The inverter device shows the dongle's software and hardware versions and
  a link to its web page.
- During cloud outages, including at startup, the integration continues to
  read reachable dongles. Cloud measurements and remote controls become
  unavailable until a later poll succeeds. The dongle does not supply battery
  or power readings.

The local connection uses HTTP on your network. Only configure a trusted
dongle address. The integration reads status and device information in
parallel, with a five-second timeout per request. The **Register Key**
sensor is no longer published. An old registry entry may remain unavailable,
and removing that entity does not erase values from existing backups or
Recorder history.

Ethernet and 4G status come from the dongle's live connection readings.
If the dongle disables an interface in its network selector or supplies no reading for
it, its status sensor is unavailable. The hardware and software versions on
the local page identify the communications dongle.

To set or change the address, select the pencil (**Reconfigure**) on the
inverter's row and fill in **IP Address (optional)**. Clear the field or
enter `0` to stop local polling. Any old local entities become unavailable
and can be removed from the entity list.


## Issues with registering systems to the AlphaESS OpenAPI

There have been a few issues registering systems to the AlphaESS OpenAPI. These are the ones reported so far, and how to resolve them.

### Issue: Unable to register system to AlphaESS OpenAPI (not receiving verification code)

First check the serial, check code and contact details registered with AlphaESS.
Try [Bind Inverter](#adding-an-inverter) from Home Assistant. If you need to
test the request separately, review the
[AlphaESS Postman collection](https://www.postman.com/poshy163/alphaess/collection/tsy43t1/alphaess-open-api?action=share&creator=11219653)
and run `getVerificationCode` in a private workspace. Keep AppID, AppSecret,
systemSN and CheckCode in local-only values and out of shared collections,
screenshots and request logs.

### Issue: Entities becoming unavailable/not working and/or defaulting to 0

Allow the [background startup checks](#startup-and-availability) to finish.
Check the [Inverter Cloud Connectivity attributes](#why-a-control-or-reading-is-unavailable), **Telemetry Stale** and, for daily
readings, **Daily Energy Date**. If only the derived solar readings are
unavailable, [compare the source counters](#derived-solar-readings).
For a persistent issue, review and attach both of the following.

1. The diagnostics download: **Settings > Devices & services > Alpha ESS > ⋮ >
   Download diagnostics**.
2. The [redacted API snapshot](#exporting-the-raw-api-responses) returned by
   `alphaess.export_raw_snapshot`.

Both replace serial numbers with `inverter_1`, `ev_charger_1` and so on, and
redact credentials, keys and addresses. To query the API outside Home Assistant
instead, use the
[Postman collection](https://github.com/CharlesGillanders/alphaess-openAPI/blob/main/AlphaESS%20Open%20API.postman_collection.json)
with private, local credentials. Review the results for credentials, serials
and network information before sharing them.

## Services

The four Alpha ESS actions appear under **Developer tools > Actions**.
They remain registered during an entry reload. Battery actions require a
serial managed by exactly one loaded account and a profile that allows the
requested change. If a target is missing or ambiguous, Home Assistant reports
the problem without sending a command.

`alphaess.setbatterycharge` and `alphaess.setbatterydischarge` are immediate:
each call reads the store that governs the system, replaces the two slots of
its side and writes it back in one transaction, without using or consuming a
staged draft. Everything in
[Charge and discharge schedules](#charge-and-discharge-schedules) applies to
them, in particular:

- Times are rounded to the nearest quarter hour and zero-padded, since the API
  rejects anything else. A slot given as `00:00`–`00:00` is turned off; on a
  periodic schedule that removes the period.
- On a periodic schedule both enable flags must be known, from the Scheduled
  Charging and Scheduled Discharging switches or the *assume* option (see
  [The enable flags are write-only](#the-enable-flags-are-write-only)), and a
  one-sided call cannot create an empty schedule.
- Charge and discharge cutoffs accept whole percentages from 10 to 100.
  Fractional percentages are rejected before the inverter is contacted.
- Power fields accept whole watts from 1 to 100,000. The service rejects
  fractional watts, booleans and values outside that range. Only periodic
  schedules support power fields. Backup mode rejects calls that supply them.
- A call AlphaESS rejects fails with its return code instead of passing
  silently.

### Alpha ESS: Set Battery Charge

`alphaess.setbatterycharge`

| Field | Required | Description |
| --- | --- | --- |
| `serial` | yes | The system's serial number. |
| `enabled` | yes | Scheduled charging on (`true`) or off (`false`). |
| `cp1start`, `cp1end` | yes | Charge period 1, `HH:MM`. |
| `cp2start`, `cp2end` | yes | Charge period 2, `HH:MM`. |
| `chargestopsoc` | yes | Stop charging at this state of charge, 10–100 %. |
| `cp1power`, `cp2power` | no | Charge power for each period in W. Required when the call creates a new period. |

```yaml
action: alphaess.setbatterycharge
data:
  serial: AA123456789
  enabled: true
  cp1start: "01:00"
  cp1end: "04:00"
  cp2start: "13:00"
  cp2end: "16:00"
  chargestopsoc: 100
```

### Alpha ESS: Set Battery Discharge

`alphaess.setbatterydischarge`

| Field | Required | Description |
| --- | --- | --- |
| `serial` | yes | The system's serial number. |
| `enabled` | yes | Scheduled discharging on (`true`) or off (`false`). |
| `dp1start`, `dp1end` | yes | Discharge period 1, `HH:MM`. |
| `dp2start`, `dp2end` | yes | Discharge period 2, `HH:MM`. |
| `dischargecutoffsoc` | yes | Stop discharging at this state of charge, 10–100 %. |
| `dp1power`, `dp2power` | no | Discharge power for each period in W. Required when the call creates a new period. |

```yaml
action: alphaess.setbatterydischarge
data:
  serial: AA123456789
  enabled: true
  dp1start: "17:00"
  dp1end: "21:00"
  dp2start: "00:00"
  dp2end: "00:00"
  dischargecutoffsoc: 10
```

### Set global battery backup reserve

In the AlphaESS app, confirm **Self-Consumption** mode and disable both timed
schedules. In Home Assistant, select **Self-Consumption backup reserve** on
that inverter. Set its **Battery Backup Reserve** number or use this action
in an automation:

```yaml
action: alphaess.set_backup_reserve
data:
  serial: "YOUR_INVERTER_SERIAL"
  reserve: 20
```

The action reads current settings, keeps the disabled timers and their saved
windows, changes `batUseCap`, and checks the discharge settings returned by
AlphaESS. It works with an unconfigured periodic schedule or with valid
periods whose two enable flags explicitly read as disabled. It also supports
systems where AlphaESS refuses the periodic read with `6017`. The portal
documents one legacy discharge update per 24 hours. The integration's
readback verifies the cloud setting. Check **Battery Backup Reserve** in the
app to confirm the effect on your inverter.

If Home Assistant has an enabled timer, an unconfirmed timer change or an
older saved **on** state with no schedule source, a missing or denied periodic
schedule cannot establish that the timer was disabled. Confirm the mode in
the AlphaESS app. If the periodic schedule is available, use **Automatic** to
turn off both schedule switches and Apply before selecting the reserve profile.

If you leave the backup reserve profile, an existing **Battery Backup Reserve**
entity keeps its ID and history and becomes unavailable. Selecting the reserve
profile again makes it usable once the required settings can be read safely.

If an older automation used `setbatterydischarge` with two zero-length
windows solely to change the global reserve, replace that action with
`set_backup_reserve`. The existing discharge action still edits timed
discharge, and its SOC value on periodic systems applies to the periods.

### Alpha ESS: Export Raw Snapshot

`alphaess.export_raw_snapshot` returns the [redacted responses already held
by Home Assistant](#exporting-the-raw-api-responses). No API request is made.
With one loaded Alpha ESS entry you can omit the target. For multiple
entries, select one using any of these fields. On Home Assistant 2027.1 and later,
choosing a device hides the entry and serial fields. Choosing an entry hides the serial field.
Clear the selection to switch targeting methods. A charger selects its entire parent account.

| Field | Description |
| --- | --- |
| `serial` | A system serial managed by the entry to export. |
| `config_entry_id` | The entry to export. |
| `device_id` | An inverter or EV charger device of the entry to export. |

```yaml
action: alphaess.export_raw_snapshot
data: {}
response_variable: snapshot
```

## Testing against a Home Assistant beta

Pull requests and pushes to `main` test Home Assistant 2026.11.0 and the latest stable release.
Once the workflow is on the repository's default branch, open **Actions > CI > Run workflow**,
choose the branch and enter an exact `beta_version` such as `2027.1.0b0`. The manual run adds
that beta to the test matrix. All three versions use the AlphaESS library pinned in the manifest
and require 100% statement coverage.
