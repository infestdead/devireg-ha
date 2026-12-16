/*
 * DEVIreg Smart schedule card.
 *
 * Shows the weekly comfort periods of a thermostat's "Schedule" sensor and
 * edits them through the devireg.set_schedule action. Served by the
 * integration; no build step and no external files.
 *
 *   type: custom:devireg-schedule-card
 *   entity: sensor.bathroom_schedule
 *   title: Bathroom        # optional
 *
 * For thermostats that share a schedule (a zone in the app), list them all;
 * the card shows the first one's week and Save writes to every one:
 *
 *   entities:
 *     - sensor.living_room_schedule
 *     - sensor.kitchen_schedule
 */

const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
const DAY_LABELS = {
  mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun",
};
const MAX_PERIODS = 5;
const STEP = 15; // minutes per tap

const toMinutes = (text) => {
  const [h, m] = String(text).split(":").map(Number);
  return h * 60 + m;
};
const pad = (n) => String(n).padStart(2, "0");
const toText = (minutes) => `${pad(Math.floor(minutes / 60))}:${pad(minutes % 60)}`;
const escapeHtml = (text) =>
  String(text).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

class DeviRegScheduleCard extends HTMLElement {
  setConfig(config) {
    const entities = config && (config.entities || (config.entity ? [config.entity] : []));
    if (!Array.isArray(entities) || !entities.length || entities.some((e) => typeof e !== "string")) {
      throw new Error("Set 'entity' (or 'entities') to DEVIreg Smart schedule sensors");
    }
    this._config = { ...config, entity: entities[0] };
    this._entities = entities;
    this._editing = null; // { day, periods: [[start, end]], copyTo: Set }
    this._error = "";
    this._saving = false;
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this._render();
  }

  set hass(hass) {
    const changed = !this._hass || this._entities.some((id) => this._hass.states[id] !== hass.states[id]);
    this._hass = hass;
    // Don't redraw under the user's fingers while editing
    if (changed && !this._editing) this._render();
  }

  getCardSize() {
    return this._editing ? 9 : 5;
  }

  static getStubConfig(hass) {
    const entity = Object.keys(hass.states).find(
      (id) => id.startsWith("sensor.") && hass.states[id].attributes.schedule && "next_change" in hass.states[id].attributes,
    );
    return { entity: entity || "sensor.example_schedule" };
  }

  _week() {
    const state = this._hass && this._hass.states[this._config.entity];
    return state && state.attributes.schedule ? state.attributes.schedule : null;
  }

  _render() {
    if (!this.shadowRoot || !this._config) return;
    const state = this._hass && this._hass.states[this._config.entity];
    const week = this._week();
    const title = this._config.title || (state && state.attributes.friendly_name) || "Schedule";
    let body;
    if (!state) {
      body = `<div class="msg">Entity ${escapeHtml(this._config.entity)} not found.</div>`;
    } else if (!week) {
      body = `<div class="msg">The schedule hasn't been received from the thermostat yet.</div>`;
    } else if (this._editing) {
      body = this._editorHtml();
    } else {
      body = this._weekHtml(week, state);
    }
    this.shadowRoot.innerHTML = `<style>${STYLE}</style><ha-card><div class="head">${escapeHtml(title)}</div>${body}</ha-card>`;
    this._bind();
  }

  _weekHtml(week, state) {
    const today = DAYS[(new Date().getDay() + 6) % 7];
    const now = new Date();
    const nowPct = ((now.getHours() * 60 + now.getMinutes()) / 1440) * 100;
    const rows = DAYS.map((day) => {
      const blocks = (week[day] || [])
        .map(([start, end]) => {
          const left = (toMinutes(start) / 1440) * 100;
          const width = ((toMinutes(end) - toMinutes(start)) / 1440) * 100;
          return `<div class="block" style="left:${left}%;width:${width}%" title="${start}–${end}"></div>`;
        })
        .join("");
      const marker = day === today ? `<div class="now" style="left:${nowPct}%"></div>` : "";
      const times = (week[day] || []).map(([s, e]) => `${s}–${e}`).join(", ") || "Economy all day";
      return `<button class="row${day === today ? " today" : ""}" data-day="${day}" aria-label="Edit ${DAY_LABELS[day]}: ${times}">
          <span class="day">${DAY_LABELS[day]}</span>
          <span class="bar">${blocks}${marker}</span>
        </button>`;
    }).join("");
    const next = state.attributes.next_change ? new Date(state.attributes.next_change) : null;
    const status = state.state === "comfort" || state.state === "economy"
      ? `Now: <b>${state.state === "comfort" ? "Comfort" : "Economy"}</b>${next ? ` until ${pad(next.getHours())}:${pad(next.getMinutes())}` : ""}`
      : "";
    return `<div class="status">${status}</div>${this._differNote()}
      <div class="scale"><span>0</span><span>6</span><span>12</span><span>18</span><span>24</span></div>
      <div class="rows">${rows}</div>
      <div class="hint">Tap a day to change it. Shaded = comfort, the rest is economy.</div>`;
  }

  // With several thermostats, say when their schedules don't match
  _differNote() {
    if (this._entities.length < 2) return "";
    const weeks = this._entities.map((id) => {
      const state = this._hass.states[id];
      return state && state.attributes.schedule ? JSON.stringify(state.attributes.schedule) : null;
    });
    const missing = this._entities.filter((_, i) => weeks[i] === null);
    if (missing.length) {
      return `<div class="note">No schedule yet from ${missing.map(escapeHtml).join(", ")}.</div>`;
    }
    if (weeks.every((w) => w === weeks[0])) {
      return `<div class="note">Same schedule on all ${this._entities.length} thermostats.</div>`;
    }
    const first = this._hass.states[this._entities[0]];
    const name = (first && first.attributes.friendly_name) || this._entities[0];
    return `<div class="note warn">The thermostats' schedules differ. Showing ${escapeHtml(name)}. Saving a day writes it to all of them.</div>`;
  }

  _editorHtml() {
    const { day, periods, copyTo } = this._editing;
    const stepper = (i, k, label) => `
          <div class="stepper" role="group" aria-label="${label}">
            <button class="step" data-step="-1" data-i="${i}" data-k="${k}" aria-label="${label} 15 minutes earlier">−</button>
            <span class="time" data-time="${i}-${k}" aria-live="polite">${periods[i][k]}</span>
            <button class="step" data-step="1" data-i="${i}" data-k="${k}" aria-label="${label} 15 minutes later">+</button>
          </div>`;
    const list = periods.map((_, i) => `
        <div class="period">
          <div class="times">
            ${stepper(i, 0, `Period ${i + 1} start`)}
            <span class="dash">–</span>
            ${stepper(i, 1, `Period ${i + 1} end`)}
          </div>
          <button class="icon" data-remove="${i}" aria-label="Remove period ${i + 1}">✕</button>
        </div>`).join("");
    const copies = DAYS.filter((d) => d !== day).map((d) => `
        <label class="copy"><input type="checkbox" data-copy="${d}" ${copyTo.has(d) ? "checked" : ""}>${DAY_LABELS[d]}</label>`).join("");
    return `<div class="editor">
        <div class="etitle">${DAY_LABELS[day]}: comfort periods</div>
        ${this._entities.length > 1 ? `<div class="note">Save writes to all ${this._entities.length} thermostats.</div>` : ""}
        ${list || '<div class="msg">No comfort periods: economy all day.</div>'}
        <button class="link" data-add ${this._freeSlot() ? "" : "disabled"}>+ Add period</button>
        <div class="etitle small">Also apply to</div>
        <div class="copies">${copies}</div>
        ${this._error ? `<div class="error">${escapeHtml(this._error)}</div>` : ""}
        <div class="actions">
          <button class="btn" data-cancel>Cancel</button>
          <button class="btn primary" data-save ${this._saving ? "disabled" : ""}>${this._saving ? "Saving…" : "Save"}</button>
        </div>
      </div>`;
  }

  // How far a time may move: start stays after the previous period and
  // before its own end, end stays after its start and before the next period.
  _limits(i, k) {
    const periods = this._editing.periods;
    const [start, end] = periods[i].map(toMinutes);
    if (k === 0) {
      const previousEnd = i > 0 ? toMinutes(periods[i - 1][1]) : 0;
      return [previousEnd, Math.min(end - STEP, 1440 - STEP)];
    }
    const nextStart = i < periods.length - 1 ? toMinutes(periods[i + 1][0]) : 1440;
    return [Math.max(start + STEP, STEP), nextStart];
  }

  _step(i, k, direction) {
    const periods = this._editing.periods;
    const [low, high] = this._limits(i, k);
    const value = toMinutes(periods[i][k]) + direction * STEP;
    if (value < low || value > high) return false;
    periods[i][k] = toText(value);
    this._error = "";
    this._refreshSteppers();
    return true;
  }

  // Update the times and buttons in place, so a held button keeps working
  _refreshSteppers() {
    const root = this.shadowRoot;
    this._editing.periods.forEach((period, i) =>
      [0, 1].forEach((k) => {
        const [low, high] = this._limits(i, k);
        const value = toMinutes(period[k]);
        const text = root.querySelector(`[data-time="${i}-${k}"]`);
        if (text) text.textContent = period[k];
        const minus = root.querySelector(`[data-step="-1"][data-i="${i}"][data-k="${k}"]`);
        const plus = root.querySelector(`[data-step="1"][data-i="${i}"][data-k="${k}"]`);
        if (minus) minus.disabled = value - STEP < low;
        if (plus) plus.disabled = value + STEP > high;
      }),
    );
    const add = root.querySelector("[data-add]");
    if (add) add.disabled = !this._freeSlot();
    const error = root.querySelector(".error");
    if (error && !this._error) error.remove();
  }

  // The widest gap between periods, if another period fits and the day has room
  _freeSlot() {
    const periods = this._editing.periods;
    if (periods.length >= MAX_PERIODS) return null;
    let best = null;
    let from = 0;
    for (const [start, end] of [...periods, ["24:00", "24:00"]]) {
      const gap = [from, toMinutes(start)];
      if (gap[1] - gap[0] >= STEP && (!best || gap[1] - gap[0] > best[1] - best[0])) best = gap;
      from = toMinutes(end);
    }
    return best;
  }

  _stopHold() {
    clearTimeout(this._holdTimer);
    clearInterval(this._holdTimer);
    this._holdTimer = null;
  }

  _bind() {
    const root = this.shadowRoot;
    root.querySelectorAll(".row").forEach((row) =>
      row.addEventListener("click", () => {
        const day = row.dataset.day;
        const periods = (this._week()[day] || []).map((p) => [...p]);
        periods.sort((a, b) => toMinutes(a[0]) - toMinutes(b[0]));
        this._editing = { day, periods, copyTo: new Set() };
        this._error = "";
        this._render();
      }),
    );
    if (!this._editing) return;
    root.querySelectorAll("[data-step]").forEach((button) => {
      const i = Number(button.dataset.i);
      const k = Number(button.dataset.k);
      const direction = Number(button.dataset.step);
      // Press: one step, then repeat while held
      button.addEventListener("pointerdown", (event) => {
        if (event.button !== 0 || button.disabled) return;
        event.preventDefault();
        this._stopHold();
        this._step(i, k, direction);
        this._holdTimer = setTimeout(() => {
          this._holdTimer = setInterval(() => {
            if (!this._step(i, k, direction)) this._stopHold();
          }, 120);
        }, 400);
      });
      ["pointerup", "pointerleave", "pointercancel"].forEach((name) =>
        button.addEventListener(name, () => this._stopHold()),
      );
      // Keyboard (Enter/Space) clicks have no pointer press before them
      button.addEventListener("click", (event) => {
        if (event.detail === 0) this._step(i, k, direction);
      });
      button.addEventListener("contextmenu", (event) => event.preventDefault());
    });
    this._refreshSteppers();
    root.querySelectorAll("[data-remove]").forEach((button) =>
      button.addEventListener("click", () => {
        this._editing.periods.splice(Number(button.dataset.remove), 1);
        this._render();
      }),
    );
    root.querySelectorAll("[data-copy]").forEach((box) =>
      box.addEventListener("change", () => {
        if (box.checked) this._editing.copyTo.add(box.dataset.copy);
        else this._editing.copyTo.delete(box.dataset.copy);
      }),
    );
    const add = root.querySelector("[data-add]");
    if (add) add.addEventListener("click", () => {
      const slot = this._freeSlot();
      if (!slot) return;
      const periods = this._editing.periods;
      periods.push([toText(slot[0]), toText(Math.min(slot[0] + 60, slot[1]))]);
      periods.sort((a, b) => toMinutes(a[0]) - toMinutes(b[0]));
      this._render();
    });
    root.querySelector("[data-cancel]").addEventListener("click", () => {
      this._stopHold();
      this._editing = null;
      this._error = "";
      this._render();
    });
    root.querySelector("[data-save]").addEventListener("click", () => this._save());
  }

  _check(periods) {
    const sorted = [...periods].sort((a, b) => toMinutes(a[0]) - toMinutes(b[0]));
    let previousEnd = -1;
    for (const [start, end] of sorted) {
      const s = toMinutes(start);
      const e = toMinutes(end);
      if (Number.isNaN(s) || Number.isNaN(e)) return "Fill in every time.";
      if (s % 15 || e % 15) return "Times must be on a quarter hour (:00, :15, :30, :45).";
      if (s >= e) return `${start} is not before ${end}.`;
      if (s < previousEnd) return "Periods overlap.";
      previousEnd = e;
    }
    return "";
  }

  async _save() {
    const { day, periods, copyTo } = this._editing;
    const error = this._check(periods);
    if (error) {
      this._error = error;
      this._render();
      return;
    }
    const schedule = {};
    for (const d of [day, ...copyTo]) schedule[d] = periods.map((p) => [...p]);
    this._saving = true;
    this._error = "";
    this._render();
    try {
      await this._hass.callService("devireg", "set_schedule", { schedule }, { entity_id: this._entities });
      this._editing = null;
    } catch (err) {
      this._error = (err && err.message) || String(err);
    }
    this._saving = false;
    this._render();
  }
}

const STYLE = `
  ha-card { padding: 12px 16px 16px; }
  .head { font-size: 1.2em; font-weight: 500; margin-bottom: 4px; }
  .status { color: var(--secondary-text-color); margin-bottom: 8px; min-height: 1.2em; }
  .scale { display: flex; justify-content: space-between; margin-left: 44px; font-size: 0.75em; color: var(--secondary-text-color); }
  .rows { display: flex; flex-direction: column; gap: 6px; margin-top: 2px; }
  .row { display: flex; align-items: center; gap: 8px; width: 100%; padding: 0; border: 0; background: none; cursor: pointer; color: inherit; font: inherit; text-align: left; }
  .day { width: 36px; flex: none; font-size: 0.9em; }
  .row.today .day { font-weight: 700; color: var(--primary-color); }
  .bar { position: relative; flex: 1; height: 22px; border-radius: 4px; background: var(--secondary-background-color, #e5e5e5); overflow: hidden; }
  .block { position: absolute; top: 0; bottom: 0; background: var(--state-climate-heat-color, var(--primary-color)); opacity: 0.85; }
  .now { position: absolute; top: 0; bottom: 0; width: 2px; background: var(--primary-text-color); }
  .row:focus-visible .bar { outline: 2px solid var(--primary-color); }
  .note { font-size: 0.85em; color: var(--secondary-text-color); margin: -4px 0 8px; }
  .note.warn { color: var(--warning-color, #ffa600); }
  .hint, .msg { font-size: 0.85em; color: var(--secondary-text-color); margin-top: 8px; }
  .editor { display: flex; flex-direction: column; gap: 8px; }
  .etitle { font-weight: 500; }
  .etitle.small { font-size: 0.9em; margin-top: 4px; }
  .period { display: flex; align-items: center; gap: 4px; }
  .times { flex: 1; min-width: 0; display: flex; flex-wrap: wrap; align-items: center; gap: 4px 6px; }
  .stepper { display: flex; align-items: center; border: 1px solid var(--divider-color); border-radius: 8px; overflow: hidden; }
  .step { width: 40px; height: 40px; flex: none; border: 0; background: var(--secondary-background-color, #eee); color: var(--primary-text-color); font-size: 1.3em; line-height: 1; cursor: pointer; touch-action: manipulation; user-select: none; -webkit-user-select: none; }
  .step:disabled { opacity: 0.35; cursor: default; }
  .step:focus-visible { outline: 2px solid var(--primary-color); outline-offset: -2px; }
  .time { min-width: 3.2em; text-align: center; font-variant-numeric: tabular-nums; padding: 0 2px; }
  .dash { color: var(--secondary-text-color); }
  .copies { display: flex; flex-wrap: wrap; gap: 4px 12px; }
  .copy { display: flex; align-items: center; gap: 4px; font-size: 0.9em; }
  .actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 4px; }
  .btn { font: inherit; padding: 8px 16px; border-radius: 4px; border: 1px solid var(--divider-color); background: none; color: var(--primary-text-color); cursor: pointer; }
  .btn.primary { background: var(--primary-color); border-color: var(--primary-color); color: var(--text-primary-color, #fff); }
  .btn:disabled, .link:disabled { opacity: 0.5; cursor: default; }
  .link { align-self: flex-start; font: inherit; border: 0; background: none; color: var(--primary-color); cursor: pointer; padding: 4px 0; }
  .icon { flex: none; width: 40px; height: 40px; border: 0; background: none; color: var(--secondary-text-color); cursor: pointer; font-size: 1em; }
  .error { color: var(--error-color, #db4437); font-size: 0.9em; }
`;

if (!customElements.get("devireg-schedule-card")) {
  customElements.define("devireg-schedule-card", DeviRegScheduleCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "devireg-schedule-card",
    name: "DEVIreg schedule",
    description: "View and edit the weekly schedule of a DEVIreg Smart thermostat.",
  });
}
