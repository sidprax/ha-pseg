# MyMeter Utilities (PSE&G & Beyond) for Home Assistant

[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/default)
[![GitHub Release](https://img.shields.io/github/v/release/sidprax/ha-pseg)](https://github.com/sidprax/ha-pseg/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Validate with hassfest](https://github.com/sidprax/ha-pseg/actions/workflows/hassfest.yaml/badge.svg)](https://github.com/sidprax/ha-pseg/actions/workflows/hassfest.yaml)
[![HACS Action](https://github.com/sidprax/ha-pseg/actions/workflows/hacs.yaml/badge.svg)](https://github.com/sidprax/ha-pseg/actions/workflows/hacs.yaml)

Home Assistant integration for **MyMeter** (VertexOne) utility portals. Currently supports **PSE&G New Jersey** (Electricity, Solar Net-Metering, and Natural Gas), with experimental **PSEG Long Island** support. We are actively looking for testers on other MyMeter-powered utilities (electric, gas, and water) to expand support across all public MyMeter instances.

Includes a built-in Lovelace card with 7-day and 14-day history views, solar split/net return bars, kWh / cost switching, and CCF gas support.

![PSEG Energy Card](docs/card.png)

## Features

- **Daily Smart Meter Readings**: Captures daily electricity usage (`sensor.pseg_electricity_consumption`). On PSE&G NJ accounts that also have gas, the electric service is selected before each fetch, so viewing gas in the browser does not change what the integration reads.
- **Actual & Estimated Cost Tracking**: Queries actual dollar billing from the portal alongside kWh consumption (`sensor.pseg_electricity_cost`), exposing both exact portal billing and derived estimates.
- **Dynamic 7-Day Average Rate Derivation**: Automatically calculates your effective electric rate (`$/kWh`) from the weighted average of the latest 7 days where both actual cost and kWh are reported by the portal. You can also supply a custom fixed rate in integration options as an override, or fall back to the default rate (`$0.247/kWh`).
- **Natural Gas (NJ)**: On accounts that also have gas, reads the monthly gas billing periods in CCF (`sensor.pseg_gas_consumption`, statistic `pseg:gas_consumption`), publishes the corresponding energy statistic in therms (`sensor.pseg_gas_energy`, statistic `pseg:gas_energy`; kWh before Home Assistant 2026.10) on PSE&G NJ, and tracks gas billing costs (`sensor.pseg_gas_cost`, statistic `pseg:gas_cost`) using portal Dollar (`$`) data when available or an optional custom gas rate (`$/therm` for PSE&G NJ) in options. See [Natural Gas (NJ)](#natural-gas-nj).
- **Home Assistant Energy Dashboard**: Native Long-Term Statistics (LTS) support for electricity consumption and cost tracking, and for gas consumption and optional cost tracking.
- **Historical Backfill**: Built-in action (`pseg.backfill_history`) to backfill up to 2 years of historical daily usage and billing cost directly into Home Assistant Energy statistics.
- **Outdoor Temperature**: Records daily low, average, and high temperatures reported alongside meter readings (`sensor.pseg_outdoor_temperature`).
- **14-Day History**: Provides 14 days of interval usage and cost data in entity state attributes for local charting.
- **Manual Refresh**: Includes a refresh button (`button.pseg_refresh_data`) to trigger an immediate data fetch.
- **Auto-Registered Lovelace Card**: Bundles `pseg-energy-card` automatically registered into frontend resources and ready to add from the card picker.
- **Diagnostics Download**: Download a debug file with cookies, passwords, and account details removed, ready to attach to an issue. See [Reporting a Problem](#reporting-a-problem).

## Authentication Methods

PSE&G provides electric smart meter interval data and billing cost details through its MySmartEnergy portal ([mysmartenergy.nj.pseg.com](https://mysmartenergy.nj.pseg.com/)), powered by the MyMeter platform.

Depending on your Home Assistant installation type and whether you prefer running background services or keeping your setup lightweight, the integration supports four authentication methods:

### Comparison

| Method | Recommended For | Add-on Needed? | 2FA / OTP Prompts | Cookie Lifespan | Automated Renewal | Initial Setup Effort |
|---|---|---|---|---|---|---|
| [Option 2: Direct MyMeter Automated Sign-In (Recommended)](docs/authentication.md#option-2-direct-mymeter-automated-sign-in-recommended-with-add-on) | **Recommended**. Fully automated hands-off background renewal with zero 2FA prompts. | Yes ([Auth Add-on](https://github.com/sidprax/ha-pseg-auth-addon)) | None | Auto-renewed | Fully automated and silent | Low (one-time email invite) |
| [Option 1: Direct MyMeter Browser Cookie](docs/authentication.md#option-1-direct-mymeter-browser-cookie-manual-no-add-on) | Users who prefer not running any companion add-on and don't mind periodic manual cookie re-entry. | No | None | Kept alive while Home Assistant runs (expires after several minutes without requests if Home Assistant is offline) | Manual re-paste on expiration | Low (one-time email invite) |
| [Option 3: Primary PSE&G Account Automated Sign-In](docs/authentication.md#option-3-primary-pseg-account-automated-sign-in-with-add-on-okta-2fa) | Users who prefer using their existing `pseg.com` login and don't mind entering SMS/Email OTP codes. | Yes ([Auth Add-on](https://github.com/sidprax/ha-pseg-auth-addon)) | SMS or Email OTP on setup and renewal | Auto-renewed | Requires OTP entry when prompted | Very Low (uses existing login) |
| [Option 4: Primary PSE&G Account Session Cookie](docs/authentication.md#option-4-primary-pseg-account-session-cookie-manual-no-add-on) | Quick testing or users who only want to use their primary account without installing the companion add-on. | No | None (handled during browser login) | Kept alive while Home Assistant runs (expires after several minutes without requests if Home Assistant is offline) | Manual re-paste on expiration | Very Low (copy from browser DevTools) |

For detailed step-by-step instructions, screenshots, and tradeoffs for each option, see the [Authentication Guide](docs/authentication.md).

### Other MyMeter Utilities & Testers Wanted

While this integration originated for PSE&G New Jersey, the underlying portal platform is **MyMeter** (VertexOne), which powers customer energy portals for multiple investor-owned, municipal, and cooperative utilities across North America (such as PSEG Long Island, Madison Gas & Electric, Silicon Valley Power, and municipal water/electric providers).

The long-term goal is to make both this integration and the companion add-on work with any public MyMeter instance:

- **Currently Supported**:
  - **PSE&G New Jersey**: Full support for electricity (including net-metered solar grid export) and monthly natural gas (CCF) across all four authentication methods.
  - **PSEG Long Island (Experimental)**: Supported via manual browser cookie.
- **Help Test Other Utilities**:
  If you use PSEG Long Island or another utility powered by MyMeter (electric, gas, or water) and are interested in helping test or expand support, please [open an issue](https://github.com/sidprax/ha-pseg/issues) or comment on [#2](https://github.com/sidprax/ha-pseg/issues/2).

> [!NOTE]
> While the integration domain and companion add-on keep the `pseg` identifier for backwards compatibility with existing setups, the integration is intended to support all public MyMeter instances.

---

## Architecture & Dependencies

This project follows a clean **two-component architecture** to keep the core Home Assistant installation lightweight while enabling automated portal sign-in:

| Component | Responsibility | Repository / Install | Dependencies |
|---|---|---|---|
| **PSE&G Integration** | Fetches hourly/daily usage & cost data from the MySmartEnergy portal; exposes sensors, buttons, and dashboard cards. | This repository (`sidprax/ha-pseg`) via HACS | `beautifulsoup4` (installed automatically by HA Core). Zero external system packages required. |
| **PSE&G Auth Companion Add-on** | *Optional companion service.* Runs an isolated headless browser to automate MyMeter or Okta portal authentication, handle reCAPTCHA challenges, and coordinate sign-in. | [`sidprax/ha-pseg-auth-addon`](https://github.com/sidprax/ha-pseg-auth-addon) via HA Add-on Store | Packaged inside its own Docker container: Chromium, ChromeDriver, FFmpeg, Selenium, and SpeechRecognition. Does not bloat or affect HA Core. |
| **Browser Cookie** | Direct manual authentication without running any companion service. | Built-in | Zero external dependencies. Works on any installation type. |

## Installation

### Step 1: Install the Integration

#### Via HACS (Recommended)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=sidprax&repository=ha-pseg&category=integration)

1. In Home Assistant, open **HACS** > **Integrations**.
2. Click the **+ Explore & Download Repositories** button (or search bar).
3. Search for **MyMeter Energy (PSE&G & Beyond)** (or **PSE&G Energy**).
4. Click **Download**, then restart Home Assistant.

<details>
<summary><b>Custom Repository Fallback (If not yet visible in search index)</b></summary>

*(It can take up to 8 hours for newly merged default repositories to sync across all HACS instances. If you do not see it in search yet, you can add it directly:)*

1. In Home Assistant, open **HACS** > **Integrations**.
2. Click the three dots in the top right and select **Custom repositories**.
3. Add the repository:
   ```text
   https://github.com/sidprax/ha-pseg
   ```
4. Set category to **Integration** and click **Add**.
5. Find **MyMeter Energy (PSE&G & Beyond)**, click **Download**, and restart Home Assistant.
</details>

#### Manual Installation

1. Copy the `custom_components/pseg` directory to your Home Assistant `config/custom_components/` folder.
2. Restart Home Assistant.

### Step 2 (Optional): Install the Companion Add-on (For Automated Sign-In)

If you are connecting via **Option 1 (Direct MyMeter Browser Cookie)** or **Option 4 (Session Cookie)**, skip this step entirely.

This companion add-on is required for automated headless sign-in (**Option 2 (Recommended)** or **Option 3**):

1. Add the companion add-on repository to Home Assistant:

   [![Open your Home Assistant instance and show the add add-on repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fsidprax%2Fha-pseg-auth-addon)

   *Or manually: Go to **Settings** > **Add-ons** > **Add-on Store** > three dots (top right) > **Repositories** > add `https://github.com/sidprax/ha-pseg-auth-addon`.*
2. In the Add-on Store, find **PSE&G Auth Companion**, click **Install**, and **Start**.
3. Enable **Start on boot** and **Watchdog**.

## Configuration

1. In Home Assistant, go to **Settings** > **Devices & Services** > **Add Integration**.
2. Search for **PSE&G Energy (New Jersey)**.
3. Select your portal: **PSE&G New Jersey** (default) or **PSEG Long Island (experimental)**. Long Island supports only a pasted browser cookie, see [PSEG Long Island (Experimental)](docs/authentication.md#pseg-long-island-experimental).
4. Select your preferred authentication method from the menu:
   - **Automated Sign-In: Direct MyMeter (Recommended, Zero 2FA)**
   - **Persistent Browser Cookie: Direct MyMeter (Manual, No Add-on)**
   - **Automated Sign-In: Primary PSE&G Account (Okta 2FA)**
   - **Session Browser Cookie: Primary PSE&G Account**
5. Follow the on-screen prompts for your selected method and click **Submit**.

## Home Assistant Energy Dashboard

The integration natively publishes official Home Assistant External Statistics for both electricity consumption and cost:

1. In Home Assistant, navigate to **Settings** > **Dashboards** > **Energy**.
2. Under **Electricity Grid**, click **Add Consumption**.
3. In the statistic dropdown, select **PSE&G Electricity Consumption** (`pseg:electricity_consumption`).
4. Select **Track costs for this energy consumption** > **Use an entity with total energy costs** and select **PSE&G Electricity Cost** (`pseg:electricity_cost`).
5. Click **Save**.

For **net-metered solar** accounts, the integration also publishes grid export statistics automatically when returned energy is detected:
- Under **Return to grid**, select **PSE&G Electricity Returned** (`pseg:electricity_return`).
- Under **Use a statistic tracking the total compensation**, select **PSE&G Electricity Return Compensation** (`pseg:electricity_return_compensation`).

The Energy Dashboard will automatically display your electric usage (and solar grid export, if applicable) with hourly resolution for the last ~14 days and daily trends across the historical backfill range.

### Multiple Meters

Accounts with more than one active electric or gas meter can import each meter as its own subentry under the same account entry. All meters on an account share one sign-in, session, options, and update schedule. Electric and gas slots are tracked independently.

- **Initial setup**: When two or more active electric meters or two or more active gas meters are found during setup, a selection step lets you choose which meters to import for that fuel. The automatically selected meter is preselected and receives slot 1 if kept; otherwise the first selected meter receives slot 1. With zero or one active meter for a fuel, or if discovery fails during setup, no selection step is shown for that fuel and automatic migration creates the slot 1 subentry after the first successful fetch and discovery, as soon as the meter can be identified without doubt. Until then, that fuel keeps working as before.
- **Adding, removing, and reconfiguring meters**: Open **Settings** > **Devices & Services** > **PSE&G** to add another active electric or gas meter, remove one, or reconfigure an existing meter subentry. Reconfiguring points that subentry to another active, unused meter of the same fuel on the account so the new meter continues the same sensors and long-term statistics history.
- **Entity and statistic IDs**: Slot 1 keeps the default entity IDs (`sensor.pseg_electricity_consumption`, `sensor.pseg_electricity_cost`, `sensor.pseg_meter_id`, `sensor.pseg_latest_reading_date`, and for gas `sensor.pseg_gas_consumption`, `sensor.pseg_gas_energy`, `sensor.pseg_gas_cost`) and statistic IDs (`pseg:electricity_consumption`, `pseg:electricity_cost`, `pseg:electricity_return`, `pseg:electricity_return_compensation`, `pseg:gas_consumption`, `pseg:gas_energy`, `pseg:gas_cost`). Additional meters use slot 2 and above and append `_2`, `_3`, and so on (for example `sensor.pseg_gas_energy_2` and `pseg:gas_energy_2`). Each electric meter gets its own `MyMeter` device and each gas meter gets its own `MyMeter Gas` device, linked to the account device, while connection status, next update, outdoor temperature, and refresh button stay on the account device.
- **Removing a meter**: Removing a meter subentry keeps its stored long-term statistics in Home Assistant. Its slot number is never assigned to a different meter. Adding the same meter again later restores its previous slot. A meter whose slot moved to a replacement gets a new slot if it is added again.
- **Meter replacement**: If discovery reports a configured electric or gas meter as inactive or missing, the integration checks whether automatic switching is unambiguous for that fuel. Automatic switching runs only when there is exactly one active meter of that fuel on the account, no other subentry uses it, only one subentry is affected, and the portal does not show that both meters were in use at the same time: The subentry switches to the new meter and keeps its slot and history. Any remaining recent readings or billing periods of the old meter still in the chart are stored first, without double counting. Otherwise, a repair issue asks you to reconfigure or remove the affected meter. For gas meters, moving a slot to another meter (automatically or via reconfigure) stores a cutoff at the slot's last stored billing period so later updates and backfills only import newer periods and never change the old meter's rows. An empty or failed discovery never counts as a missing meter.

### Natural Gas (NJ)

For New Jersey accounts where Natural Gas is discovered, each imported gas meter has its own subentry and `MyMeter Gas` device. The IDs below are those of slot 1; additional gas meters append `_2`, `_3`, and so on (see [Multiple Meters](#multiple-meters)).

Each meter exposes monthly billing reads in CCF (`pseg:gas_consumption`, matching the number on the bill) and also publishes the same values as energy in `pseg:gas_energy`, in therms (`thm`) on Home Assistant 2026.10 and later. Older versions do not support therms and get kWh instead (`therms x 29.3001`, the US therm Home Assistant uses). The Energy Dashboard displays therms from Home Assistant 2026.11, if all gas sources use `thm`; 2026.10 accepts the statistic but displays kWh. Each reading covers about 30 days and typically lags by about one month. On the first gas update after upgrading, `pseg:gas_energy` is filled from the stored `pseg:gas_consumption` history. If `pseg:gas_energy` is already stored in kWh (from v1.2.4, or from a Home Assistant version before 2026.10), the first gas update with therm support rewrites its history in therms automatically. The values are copied from `pseg:gas_consumption`, which already holds the exact therms, so keep that statistic until the update has run. If you deleted it, run `pseg.backfill_history` afterwards to correct up to 36 months. Add only one of the two (`pseg:gas_consumption` or `pseg:gas_energy`) as a gas source in the Energy Dashboard: Adding both counts gas twice. `pseg:gas_cost` works with either one.

> **`pseg:gas_consumption` is deprecated for PSE&G NJ:** Its `CCF` unit is wrong for these values (see below). It keeps updating for now, but please switch your gas source in the Energy Dashboard to `pseg:gas_energy`, and use `sensor.pseg_gas_energy` instead of `sensor.pseg_gas_consumption` in dashboards. Utilities that report true CCF are not affected.

> **PSE&G NJ gas values are therms:** MyMeter labels them "CCF", but they match the therms on the "Total gas you used" line of your bill, after its CCF and therm conversion factors. They can therefore differ by a few percent from a meter reading. The integration keeps `pseg:gas_consumption` in `CCF` so existing statistics stay intact and publishes `pseg:gas_energy` with the correct energy unit. Converting `pseg:gas_consumption` to another volume unit in Home Assistant (such as cubic meters or cubic feet) is not accurate for PSE&G NJ, because the values are energy, not volume.

For gas cost tracking (`pseg:gas_cost` and `sensor.pseg_gas_cost`), primary PSE&G accounts that expose **Dollar ($)** (`UsageType=3`) in the MyMeter Natural Gas chart automatically publish billing-period dollar amounts from the portal (note: MyMeter's billing-view dollar figures exclude tax, so `pseg:gas_cost` will be slightly lower than the final bill). Invited secondary MyMeter accounts without billing access only receive CCF from the portal; open **Settings** > **Devices & Services** > **PSE&G Energy** > **Configure** and set **Custom Gas Rate** (and optionally **Gas Monthly Base Charge**, prorated by billing-period days) as a fallback to publish estimated `pseg:gas_cost` statistics. For `pseg:gas_cost`, daily updates append only billing periods newer than the last stored one, so a changed custom gas rate or a manual "Adjust a statistic" edit does not alter stored periods; an older period is rewritten only when exact portal Dollar data differs from the stored cost. `sensor.pseg_gas_cost` always uses the current rate.

For PSE&G NJ, enter the gas rate in `$/therm`: Add up the per-therm delivery, balancing and supply charges on a bill and divide by the therms billed; the monthly service charge goes in **Gas Monthly Base Charge**. For utilities that report true CCF, enter it in `$/CCF`.

To apply a corrected rate or monthly base charge to stored periods, run `pseg.backfill_history` with `recompute_gas_cost: true`; a normal backfill keeps stored estimates and fills only missing periods. Select `pseg:gas_cost` under **Track costs** > **Use an entity tracking the total costs** in the Energy Dashboard.

Each period appears on its end date, so each month shows the period that ends in it, as on MyMeter. If you used the earlier gas test version, delete `pseg:gas_consumption` (and `pseg:gas_energy`, if it exists) once in **Developer Tools** > **Statistics** and reload the integration after updating and restarting Home Assistant.

## Historical Backfill

To backfill historical usage data from the PSE&G portal into Home Assistant Long-Term Statistics:

1. In Home Assistant, navigate to **Developer Tools** > **Actions** (or **Services**).
2. Select the `pseg.backfill_history` action.
3. (Optional) Provide a `start_date` and `end_date` (format: `YYYY-MM-DD`). If omitted, it defaults to backfilling the last 2 years of daily electricity data (and up to 36 months of monthly Natural Gas billing periods when gas is discovered) up to today.
4. Click **Perform action**.

Example action YAML:

```yaml
action: pseg.backfill_history
data:
  start_date: "2024-01-01"
  end_date: "2026-10-19"
```

## Lovelace Card

The integration registers `pseg-energy-card` automatically. Add it to any dashboard:

```yaml
type: custom:pseg-energy-card
entity: sensor.pseg_electricity_consumption
```

For a separate Natural Gas card (automatically switches to `Monthly • MM/DD` billing periods in CCF and supports the `$` toggle when gas cost is available):

```yaml
type: custom:pseg-energy-card
entity: sensor.pseg_gas_consumption
```

For PSE&G NJ, use `sensor.pseg_gas_energy` instead to show the same billing periods in therms (kWh before Home Assistant 2026.10).

### Options

| Option | Type | Default | Description |
|---|---|---|---|
| `entity` | string | `sensor.pseg_electricity_consumption` | Primary consumption entity |
| `toggle_entity` | string | `input_boolean.pseg_display_dollars` | Optional helper entity to switch between kWh and dollar view |
| `range_toggle_entity` | string | `input_boolean.pseg_chart_14d` | Optional helper entity to switch between 7-day and 14-day chart view |
| `show_next_update` | boolean | `false` | Display the next scheduled fetch timestamp beside the meter label |
| `connection_status_entity` | string | same account as `entity` | Connection status sensor for the sign-in warning. By default the card uses the one from the same account as `entity`, so with two accounts each card shows its own status. |
| `next_update_entity` | string | same account as `entity` | Next update sensor for `show_next_update`. Defaults to the one from the same account as `entity`. |
| `popup_hash` | string | `null` | URL hash to open a custom popup card on tap. When omitted, tapping opens the standard entity dialog. |

## Entities Provided

- `sensor.pseg_electricity_consumption`: Latest daily electric usage in kWh (contains `history_14d` and daily stats)
- `sensor.pseg_electricity_cost`: Latest daily electricity cost in USD (with `rate_applied`, `rate_source`, `rate_7d_avg`, and `is_exact_portal_cost` attributes)
- `sensor.pseg_gas_consumption`: Latest monthly natural gas billing-period usage in CCF (created when gas service is discovered)
- `sensor.pseg_gas_energy`: The same usage as energy, in therms (`thm`; kWh before Home Assistant 2026.10). Only on PSE&G NJ, where it is recommended over `sensor.pseg_gas_consumption`. The Energy Dashboard uses the statistic `pseg:gas_energy`, not this sensor
- `sensor.pseg_gas_cost`: Latest monthly natural gas billing-period cost in USD (created when gas service is discovered and either portal Dollar (`$`) data or a custom gas rate is available)
- `sensor.pseg_meter_id`: Meter serial number and service classification
- `sensor.pseg_latest_reading_date`: Date of the most recent recorded reading
- `sensor.pseg_outdoor_temperature`: Recorded low, average, and high temperatures
- `sensor.pseg_next_update`: Timestamp of the next scheduled polling attempt
- `button.pseg_refresh_data`: Button to trigger an immediate portal sync (including bypassing the 24-hour gas polling throttle)

## Reporting a Problem

If something isn't working, attach a diagnostics file to your [GitHub issue](https://github.com/sidprax/ha-pseg/issues):

1. Go to **Settings > Devices & Services** and open **PSE&G Energy**.
2. Open the menu (three dots) on your entry and select **Download diagnostics**.
3. Attach the downloaded file to the issue.

The file shows the connection status, sign-in method, whether keep-alive is on, update times, which cookies are present, your latest readings, and discovered usage services and meters. Cookie values, passwords, MFA codes, your username, meter names, meter numbers, and internal meter IDs are removed, and the add-on address keeps only its host and port. Please still look the file over before posting it.

## License

MIT
