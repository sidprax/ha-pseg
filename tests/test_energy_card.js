"use strict";

// Renders the shipped card with synthetic Home Assistant states; no browser
// or network needed. Run with `node --test tests/` (tests/test_energy_card.py
// runs it as part of pytest).
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE = fs.readFileSync(
  path.join(__dirname, "..", "custom_components", "pseg", "frontend", "pseg-energy-card.js"),
  "utf8"
);

// One browser: all cards share window, customElements and localStorage.
function browser() {
  const storage = new Map();
  let Card;
  class Element {
    attachShadow() {
      this.shadowRoot = { innerHTML: "", getElementById: () => null };
    }
    dispatchEvent() {}
  }
  vm.runInNewContext(SOURCE, {
    HTMLElement: Element,
    CustomEvent: class {},
    customElements: { get: () => null, define: (_name, type) => { Card = type; } },
    window: { customCards: [], location: {} },
    localStorage: {
      getItem: (key) => (storage.has(key) ? storage.get(key) : null),
      setItem: (key, value) => storage.set(key, String(value)),
      removeItem: (key) => storage.delete(key),
    },
    console: { error: (...args) => assert.fail(`Unexpected render error: ${args}`) },
  });
  return { Card, storage };
}

function reading(meter) {
  const date = new Date(Date.now() - 86400000).toISOString().slice(0, 10);
  return {
    state: "10",
    attributes: {
      meter: `Meter #${meter}`,
      latest_date: date,
      latest_kwh: 10,
      latest_cost: 2.5,
      history_14d: [{ date, kwh: 10, cost: 2.5 }],
    },
  };
}

function render(Card, entity, hass) {
  const card = new Card();
  card.setConfig({ entity });
  card.hass = hass;
  return card.shadowRoot.innerHTML;
}

// Two accounts, as HA names them: the second account's IDs get a "_2" suffix.
function twoAccounts({ firstStatus = "connected", secondStatus = "connected" } = {}) {
  return {
    states: {
      "sensor.pseg_electricity_consumption": reading("11111111"),
      "sensor.pseg_connection_status": { state: firstStatus, attributes: {} },
      "sensor.pseg_electricity_consumption_2": reading("22222222"),
      "sensor.pseg_connection_status_2": { state: secondStatus, attributes: {} },
    },
    entities: {
      "sensor.pseg_electricity_consumption": { entity_id: "sensor.pseg_electricity_consumption", device_id: "first" },
      "sensor.pseg_connection_status": { entity_id: "sensor.pseg_connection_status", device_id: "first" },
      "sensor.pseg_electricity_consumption_2": { entity_id: "sensor.pseg_electricity_consumption_2", device_id: "second" },
      "sensor.pseg_connection_status_2": { entity_id: "sensor.pseg_connection_status_2", device_id: "second" },
    },
  };
}

const EXPIRED = "Re-authentication required";

test("a second account's card shows that account's own sign-in status", () => {
  const { Card } = browser();
  const hass = twoAccounts({ firstStatus: "connected", secondStatus: "auth_required" });

  assert.match(render(Card, "sensor.pseg_electricity_consumption_2", hass), new RegExp(EXPIRED));
  assert.doesNotMatch(render(Card, "sensor.pseg_electricity_consumption", hass), new RegExp(EXPIRED));
});

test("the first account's expired session doesn't show on the second account's card", () => {
  const { Card } = browser();
  const hass = twoAccounts({ firstStatus: "auth_required", secondStatus: "connected" });

  assert.doesNotMatch(render(Card, "sensor.pseg_electricity_consumption_2", hass), new RegExp(EXPIRED));
  assert.match(render(Card, "sensor.pseg_electricity_consumption", hass), new RegExp(EXPIRED));
});

test("a missing second-account entity doesn't fall back to the first account", () => {
  const { Card } = browser();
  const hass = twoAccounts();
  delete hass.states["sensor.pseg_electricity_consumption_2"];

  const html = render(Card, "sensor.pseg_electricity_consumption_2", hass);
  assert.doesNotMatch(html, /1111/);
  assert.match(html, /Waiting for initial data/);
});

test("an unavailable account doesn't show another account's cached reading", () => {
  const { Card } = browser();
  const hass = twoAccounts();
  render(Card, "sensor.pseg_electricity_consumption", hass); // caches the first account

  hass.states["sensor.pseg_electricity_consumption_2"] = { state: "unavailable", attributes: {} };
  const html = render(Card, "sensor.pseg_electricity_consumption_2", hass);
  assert.doesNotMatch(html, /1111/);
});

test("an unavailable account still shows its own cached reading", () => {
  const { Card } = browser();
  const hass = twoAccounts();
  render(Card, "sensor.pseg_electricity_consumption_2", hass);

  hass.states["sensor.pseg_electricity_consumption_2"] = { state: "unavailable", attributes: {} };
  assert.match(render(Card, "sensor.pseg_electricity_consumption_2", hass), /Meter \.\.\.2222/);
});

test("the cache entry older versions shared between all cards is removed", () => {
  const { Card, storage } = browser();
  storage.set("pseg_last_valid_entity", JSON.stringify(reading("11111111")));
  const hass = twoAccounts();
  hass.states["sensor.pseg_electricity_consumption_2"] = { state: "unavailable", attributes: {} };

  assert.doesNotMatch(render(Card, "sensor.pseg_electricity_consumption_2", hass), /1111/);
  assert.equal(storage.has("pseg_last_valid_entity"), false);
});

test("a single account still falls back from an older default entity ID", () => {
  const { Card } = browser();
  const hass = {
    states: {
      "sensor.pseg_electricity_consumption": reading("11111111"),
      "sensor.pseg_connection_status": { state: "auth_required", attributes: {} },
    },
  };

  const html = render(Card, "sensor.pseg_electricity_yesterday", hass);
  assert.match(html, /Meter \.\.\.1111/);
  assert.match(html, new RegExp(EXPIRED));
});

test("without the entity registry the card keeps using the fixed IDs", () => {
  const { Card } = browser();
  const hass = twoAccounts({ firstStatus: "auth_required" });
  delete hass.entities;

  assert.match(render(Card, "sensor.pseg_electricity_consumption", hass), new RegExp(EXPIRED));
});

test("a configured connection_status_entity overrides the lookup", () => {
  const { Card } = browser();
  const hass = twoAccounts({ firstStatus: "connected", secondStatus: "auth_required" });
  const card = new Card();
  card.setConfig({
    entity: "sensor.pseg_electricity_consumption",
    connection_status_entity: "sensor.pseg_connection_status_2",
  });
  card.hass = hass;

  assert.match(card.shadowRoot.innerHTML, new RegExp(EXPIRED));
});

test("solar accounts with return_kwh render split return bars and net metrics", () => {
  const { Card } = browser();
  const date = new Date(Date.now() - 86400000).toISOString().slice(0, 10);
  const html = render(Card, "sensor.pseg_electricity_consumption", {
    states: {
      "sensor.pseg_electricity_consumption": {
        state: "10",
        attributes: {
          meter: "Meter #1234",
          latest_date: date,
          latest_cost: 2.5,
          history_14d: [{ date, kwh: 10, cost: 2.5, return_kwh: 4, return_cost: 1.0 }],
        },
      },
    },
  });

  assert.match(html, /bar-track-split/);
  assert.match(html, /bar-fill-down/);
  assert.match(html, /6\.00/);
});

test("gas consumption entity renders CCF billing-period mode without return", () => {
  const { Card } = browser();
  const html = render(Card, "sensor.pseg_gas_consumption", {
    states: {
      "sensor.pseg_gas_consumption": {
        state: "42",
        attributes: {
          device_class: "gas",
          unit_of_measurement: "CCF",
          meter: "Gas #9999",
          period_start: "2026-10-01",
          period_end: "2026-10-31",
        },
      },
    },
  });

  assert.match(html, /Usage \(CCF\)/);
  assert.match(html, /Monthly/);
  assert.match(html, /42\.00/);
  assert.doesNotMatch(html, /class="bar-track bar-track-split"/);
});

test("gas consumption card renders multi-period history and supports dollar toggle when cost is present", () => {
  const { Card } = browser();
  const gasState = {
    state: "89.73",
    attributes: {
      device_class: "gas",
      unit_of_measurement: "CCF",
      meter: "Gas #9999",
      period_start: "2026-10-29",
      period_end: "2026-11-30",
      latest_date: "2026-11-30",
      latest_cost: 99.91,
      billing_interval: "monthly",
      history: [
        { date: "2026-10-28", start: "2026-09-30", end: "2026-10-28", ccf: 37.6, cost: 46.84, is_exact_cost: true },
        { date: "2026-11-30", start: "2026-10-29", end: "2026-11-30", ccf: 89.73, cost: 99.91, is_exact_cost: true },
      ],
    },
  };

  const ccfHtml = render(Card, "sensor.pseg_gas_consumption", {
    states: {
      "sensor.pseg_gas_consumption": gasState,
      "input_boolean.pseg_display_dollars": { state: "off", attributes: {} },
    },
  });
  assert.match(ccfHtml, /Monthly/);
  assert.match(ccfHtml, /Usage \(CCF\)/);
  assert.match(ccfHtml, /10\/26/);
  assert.match(ccfHtml, /11\/26/);
  assert.match(ccfHtml, /2026-10-29 to 2026-11-30: 89\.73 CCF/);

  const dollarHtml = render(Card, "sensor.pseg_gas_consumption", {
    states: {
      "sensor.pseg_gas_consumption": gasState,
      "input_boolean.pseg_display_dollars": { state: "on", attributes: {} },
    },
  });
  assert.match(dollarHtml, /Usage \(\$\)/);
  assert.match(dollarHtml, /99\.91/);
  assert.match(dollarHtml, /\$100/);
});

test("gas energy entity renders billing periods in its own unit", () => {
  const { Card } = browser();
  for (const unit of ["thm", "kWh"]) {
    // A renamed entity must still be recognized as gas
    const html = render(Card, "sensor.heating_fuel", {
      states: {
        "sensor.heating_fuel": {
          state: "89.73",
          attributes: {
            device_class: "energy",
            unit_of_measurement: unit,
            energy_unit: unit,
            latest_date: "2026-11-30",
            history: [
              { date: "2026-10-28", start: "2026-09-30", end: "2026-10-28", energy: 37.6, cost: 46.84 },
              { date: "2026-11-30", start: "2026-10-29", end: "2026-11-30", energy: 89.73, cost: null },
            ],
          },
        },
      },
    });
    assert.match(html, /Monthly/);
    assert.ok(html.includes(`Usage (${unit})`));
    assert.ok(html.includes(`2026-09-30 to 2026-10-28: 37.6 ${unit} • $46.84`));
    assert.ok(html.includes(`2026-10-29 to 2026-11-30: 89.73 ${unit}`));
    assert.doesNotMatch(html, /CCF/);
  }
});

test("migrated meter device resolves status and next_update through via_device_id", () => {
  const { Card } = browser();
  const nextIso = new Date(Date.now() + 3600000).toISOString();
  const hass = {
    states: {
      "sensor.pseg_electricity_consumption": reading("11111111"),
      "sensor.pseg_electricity_consumption_2": reading("22222222"),
      "sensor.pseg_connection_status": { state: "auth_required", attributes: {} },
      "sensor.pseg_next_update": { state: nextIso, attributes: {} },
    },
    entities: {
      "sensor.pseg_electricity_consumption": {
        entity_id: "sensor.pseg_electricity_consumption",
        device_id: "meter1",
      },
      "sensor.pseg_electricity_consumption_2": {
        entity_id: "sensor.pseg_electricity_consumption_2",
        device_id: "meter2",
      },
      "sensor.pseg_connection_status": {
        entity_id: "sensor.pseg_connection_status",
        device_id: "account1",
      },
      "sensor.pseg_next_update": {
        entity_id: "sensor.pseg_next_update",
        device_id: "account1",
      },
    },
    devices: {
      account1: { id: "account1", via_device_id: null },
      meter1: { id: "meter1", via_device_id: "account1" },
      meter2: { id: "meter2", via_device_id: "account1" },
    },
  };

  assert.match(render(Card, "sensor.pseg_electricity_consumption", hass), new RegExp(EXPIRED));
  assert.match(render(Card, "sensor.pseg_electricity_consumption_2", hass), new RegExp(EXPIRED));

  const card = new Card();
  card.setConfig({ entity: "sensor.pseg_electricity_consumption_2", show_next_update: true });
  card.hass = hass;
  assert.match(card.shadowRoot.innerHTML, /↻/);
});

test("two migrated accounts never cross-show connection status across via_device_id", () => {
  const { Card } = browser();
  const hass = {
    states: {
      "sensor.pseg_electricity_consumption": reading("11111111"),
      "sensor.pseg_electricity_consumption_2": reading("22222222"),
      "sensor.pseg_connection_status": { state: "auth_required", attributes: {} },
      "sensor.pseg_connection_status_2": { state: "connected", attributes: {} },
    },
    entities: {
      "sensor.pseg_electricity_consumption": {
        entity_id: "sensor.pseg_electricity_consumption",
        device_id: "acc1_meter1",
      },
      "sensor.pseg_electricity_consumption_2": {
        entity_id: "sensor.pseg_electricity_consumption_2",
        device_id: "acc2_meter1",
      },
      "sensor.pseg_connection_status": {
        entity_id: "sensor.pseg_connection_status",
        device_id: "account1",
      },
      "sensor.pseg_connection_status_2": {
        entity_id: "sensor.pseg_connection_status_2",
        device_id: "account2",
      },
    },
    devices: {
      account1: { id: "account1", via_device_id: null },
      acc1_meter1: { id: "acc1_meter1", via_device_id: "account1" },
      account2: { id: "account2", via_device_id: null },
      acc2_meter1: { id: "acc2_meter1", via_device_id: "account2" },
    },
  };

  assert.match(render(Card, "sensor.pseg_electricity_consumption", hass), new RegExp(EXPIRED));
  assert.doesNotMatch(render(Card, "sensor.pseg_electricity_consumption_2", hass), new RegExp(EXPIRED));

  // Even if account 2 has no status entity, it must never fall back to account 1
  delete hass.entities["sensor.pseg_connection_status_2"];
  assert.doesNotMatch(render(Card, "sensor.pseg_electricity_consumption_2", hass), new RegExp(EXPIRED));
});

test("migrated gas meter devices resolve status via account device and stay isolated from meter 1 and electric", () => {
  const { Card } = browser();
  const nextIso = new Date(Date.now() + 3600000).toISOString();
  const gasReading = (meterNum, ccf, cost) => ({
    state: String(ccf),
    attributes: {
      device_class: "gas",
      unit_of_measurement: "CCF",
      meter: `${meterNum} (PGBRSGH)`,
      period_start: "2026-10-29",
      period_end: "2026-11-30",
      latest_date: "2026-11-30",
      latest_cost: cost,
      billing_interval: "monthly",
      history: [
        {
          date: "2026-11-30",
          start: "2026-10-29",
          end: "2026-11-30",
          ccf,
          cost,
          is_exact_cost: cost !== null,
        },
      ],
    },
  });
  const hass = {
    states: {
      "sensor.pseg_electricity_consumption": reading("11111111"),
      "sensor.pseg_gas_consumption": gasReading("33333333", 41.5, 55.25),
      "sensor.pseg_gas_consumption_2": gasReading("44444444", 12.25, null),
      "sensor.pseg_connection_status": { state: "auth_required", attributes: {} },
      "sensor.pseg_next_update": { state: nextIso, attributes: {} },
      "input_boolean.pseg_display_dollars": { state: "on", attributes: {} },
    },
    entities: {
      "sensor.pseg_electricity_consumption": {
        entity_id: "sensor.pseg_electricity_consumption",
        device_id: "elec1",
      },
      "sensor.pseg_gas_consumption": {
        entity_id: "sensor.pseg_gas_consumption",
        device_id: "gas1",
      },
      "sensor.pseg_gas_consumption_2": {
        entity_id: "sensor.pseg_gas_consumption_2",
        device_id: "gas2",
      },
      "sensor.pseg_connection_status": {
        entity_id: "sensor.pseg_connection_status",
        device_id: "account1",
      },
      "sensor.pseg_next_update": {
        entity_id: "sensor.pseg_next_update",
        device_id: "account1",
      },
    },
    devices: {
      account1: { id: "account1", via_device_id: null },
      elec1: { id: "elec1", via_device_id: "account1" },
      gas1: { id: "gas1", via_device_id: "account1" },
      gas2: { id: "gas2", via_device_id: "account1" },
    },
  };

  // Render meter 1 and electric first so their caches exist
  const html1 = render(Card, "sensor.pseg_gas_consumption", hass);
  assert.match(html1, /Meter \.\.\.3333/);
  assert.match(html1, /55\.25/);
  assert.match(html1, new RegExp(EXPIRED));
  render(Card, "sensor.pseg_electricity_consumption", hass);

  // Meter 2 shows its own reading (and falls back to CCF when it has no cost, never meter 1's cost)
  const card2 = new Card();
  card2.setConfig({ entity: "sensor.pseg_gas_consumption_2", show_next_update: true });
  card2.hass = hass;
  const html2 = card2.shadowRoot.innerHTML;
  assert.match(html2, /Meter \.\.\.4444/);
  assert.match(html2, /12\.25/);
  assert.match(html2, /Usage \(CCF\)/);
  assert.match(html2, new RegExp(EXPIRED));
  assert.match(html2, /↻/);
  assert.doesNotMatch(html2, /3333|55\.25|1111/);

  // If meter 2 is missing (before cache), a fresh card must never show meter 1 or electric
  const { Card: FreshCard } = browser();
  render(FreshCard, "sensor.pseg_gas_consumption", hass);
  render(FreshCard, "sensor.pseg_electricity_consumption", hass);
  const missingHass = { ...hass, states: { ...hass.states } };
  delete missingHass.states["sensor.pseg_gas_consumption_2"];
  const missingHtml = render(FreshCard, "sensor.pseg_gas_consumption_2", missingHass);
  assert.match(missingHtml, /Waiting for initial data/);
  assert.doesNotMatch(missingHtml, /3333|1111|41\.5/);
});
