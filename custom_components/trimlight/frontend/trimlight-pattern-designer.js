/**
 * Trimlight pattern designer: a dashboard card for Home Assistant.
 *
 * The Trimlight Edge integration serves this file and has the frontend load
 * it, so the card ("Trimlight Pattern Designer") is there to add to a
 * dashboard without a resource being set up. It does what the pattern
 * designer of the Trimlight app does: a palette of colors, a pattern of up to
 * 30 dots with a number of bulbs each, an animation, brightness and speed,
 * and the patterns saved on the controller to load, change and delete.
 *
 * Everything goes through the integration's actions: get_patterns,
 * show_pattern, save_pattern and delete_pattern for the patterns,
 * set_overlays for the snow and lightning the controller plays over a saved
 * one, and get_backup, create_backup and restore_backup for the backup
 * Trimlight's cloud keeps of the controller. The card finds the integration
 * by them, so it holds no domain of its own.
 *
 * A pattern can be shared as a line of text, its share code, and patterns
 * others have shared are in a gallery in the integration's repository on
 * GitHub. The card reads the gallery from there when it is opened, and fills
 * in GitHub's form for adding a pattern to it.
 *
 * Plain custom elements, no dependencies and no build step. The list of saved
 * patterns is read when the light's state changes, after the card's own
 * changes, and every so often while the card shows something about it that
 * can change unseen (see _needsRecheck). The backup is read when its section
 * is opened, and the gallery when it is.
 */

const CARD_TAG = "trimlight-pattern-designer";
const CARD_NAME = "Trimlight Pattern Designer";
const ACTIONS = [
  "show_pattern", "save_pattern", "delete_pattern", "get_patterns",
  "set_overlays", "get_backup", "create_backup", "restore_backup",
];
// The actions that answer with data.
const ANSWERING = ["get_patterns", "get_backup"];

// What the actions take. The same numbers as const.py and pattern.py of the
// integration; tests/test_frontend.py holds the two against each other.
const MAX_COLORS = 30;
const MAX_COUNT = 60;
const MAX_PIXEL_LEN = 90;
const DEFAULT_SPEED = 127;
const DEFAULT_PIXEL_LEN = 10;
const NAME_MAX_LENGTH = 16;
const NAME_CHARACTERS = /^[A-Za-z0-9 ']+$/;
const TYPED_APOSTROPHES = /[\u2018\u2019\u02bc\u0060\u00b4]/g;
const SKIP = "skip";

// How a pattern of colors moves, by the number the actions take for it.
const MODES = [
  "Static", "Chase forward", "Chase backward", "Chase middle to out",
  "Chase out to middle", "Stars", "Breath", "Comet forward", "Comet backward",
  "Comet middle to out", "Comet out to middle", "Wave forward",
  "Wave backward", "Wave middle to out", "Wave out to middle", "Strobe",
  "Solid fade",
];
// The modes Trimlight's guide gives a rule for: more than this many bulbs of
// each color, or the animation does not start.
const COMET_AND_WAVE = [7, 8, 9, 10, 11, 12, 13, 14];
const COMET_AND_WAVE_MIN = 5;

// The controller's built-in animations, by number.
const BUILTINS = [
  "Rainbow Gradual Chase", "Rainbow Comet", "Rainbow Segment", "Rainbow Wave",
  "Rainbow Meteor", "Rainbow Gradual", "Rainbow Jump", "Rainbow Stars",
  "Rainbow Fade In Out", "Rainbow Spin", "Red Stacking", "Green Stacking",
  "Blue Stacking", "Yellow Stacking", "Cyan Stacking", "Purple Stacking",
  "White Stacking", "Full Color Stack", "Red to Green Stack",
  "Green to Blue Stack", "Blue to Yellow Stack", "Yellow to Cyan Stack",
  "Cyan to Purple Stack", "Purple to White Stack", "Red Comet", "Green Comet",
  "Blue Comet", "Yellow Comet", "Cyan Comet", "Purple Comet", "White Comet",
  "Red Meteor", "Green Meteor", "Blue Meteor", "Yellow Meteor", "Cyan Meteor",
  "Purple Meteor", "White Meteor", "Red Wave", "Green Wave", "Blue Wave",
  "Yellow Wave", "Cyan Wave", "Purple Wave", "White Wave", "Red Green Wave",
  "Red Blue Wave", "Red Yellow Wave", "Red Cyan Wave", "Red Purple Wave",
  "Red White Wave", "Green Blue Wave", "Green Yellow Wave", "Green Cyan Wave",
  "Green Purple Wave", "Green White Wave", "Blue Yellow Wave",
  "Blue Cyan Wave", "Blue Purple Wave", "Blue White Wave", "Yellow Cyan Wave",
  "Yellow Purple Wave", "Yellow White Wave", "Cyan Purple Wave",
  "Cyan White Wave", "Purple White Wave", "Red Dot Pulse", "Green Dot Pulse",
  "Blue Dot Pulse", "Yellow Dot Pulse", "Cyan Dot Pulse", "Purple Dot Pulse",
  "White Dot Pulse", "Red Green Blank Pulse", "Green Blue Blank Pulse",
  "Blue Yellow Blank Pulse", "Yellow Cyan Blank Pulse",
  "Cyan Purple Blank Pulse", "Purple White Blank Pulse",
  "Red with Purple Pulse", "Green with Cyan Pulse", "Blue with Yellow Pulse",
  "Yellow with Blue Pulse", "Cyan with Green Pulse",
  "Purple with Purple Pulse", "Red Comet Spin", "Green Comet Spin",
  "Blue Comet Spin", "Yellow Comet Spin", "Cyan Comet Spin",
  "Purple Comet Spin", "White Comet Spin", "Red Dot Spin", "Green Dot Spin",
  "Blue Dot Spin", "Yellow Dot Spin", "Cyan Dot Spin", "Purple Dot Spin",
  "White Dot Spin", "Red Segment Spin", "Green Segment Spin",
  "Blue Segment Spin", "Yellow Segment Spin", "Cyan Segment Spin",
  "Purple Segment Spin", "White Segment Spin", "Red Green Gradual Snake",
  "Red Blue Gradual Snake", "Red Yellow Gradual Snake",
  "Red Cyan Gradual Snake", "Red Purple Gradual Snake",
  "Red White Gradual Snake", "Green Blue Gradual Snake",
  "Green Yellow Gradual Snake", "Green Cyan Gradual Snake",
  "Green Purple Gradual Snake", "Green White Gradual Snake",
  "Blue Yellow Gradual Snake", "Blue Cyan Gradual Snake",
  "Blue Purple Gradual Snake", "Blue White Gradual Snake",
  "Yellow Cyan Gradual Snake", "Yellow Purple Gradual Snake",
  "Yellow White Gradual Snake", "Cyan Purple Gradual Snake",
  "Cyan White Gradual Snake", "Purple White Gradual Snake",
  "Red White Blank Snake", "Green White Blank Snake", "Blue White Blank Snake",
  "Yellow White Blank Snake", "Cyan White Blank Snake",
  "Purple White Blank Snake", "Green Yellow White Snake",
  "Red Green White Snake", "Red Yellow Snake", "Red White Snake",
  "Green White Snake", "Red Stars", "Green Stars", "Blue Stars",
  "Yellow Stars", "Cyan Stars", "Purple Stars", "White Stars",
  "Red Background Stars", "Green Background Stars", "Blue Background Stars",
  "Yellow Background Stars", "Cyan Background Stars",
  "Purple Background Stars", "Red White Background Stars",
  "Green White Background Stars", "Blue White Background Stars",
  "Yellow White Background Stars", "Cyan White Background Stars",
  "Purple White Background Stars", "White White Background Stars",
  "Red Breath", "Green Breath", "Blue Breath", "Yellow Breath", "Cyan Breath",
  "Purple Breath", "White Breath", "Red Yellow Fire", "Red Purple Fire",
  "Green Yellow Fire", "Green Cyan Fire", "Blue Purple Fire", "Blue Cyan Fire",
  "Red Strobe", "Green Strobe", "Blue Strobe", "Yellow Strobe", "Cyan Strobe",
  "Purple Strobe", "White Strobe", "Red Blue White Strobe",
  "Full Color Strobe",
];

// The palette of the Trimlight app, in its order. The last two are not
// colors: black is bulbs that are off as part of the pattern, and a skipped
// section stays off whatever the pattern does (the dot with the X).
const PRESETS = [
  ["#FF0000", "Red"], ["#00FF00", "Green"], ["#0000FF", "Blue"],
  ["#FFFF00", "Yellow"], ["#7800FF", "Purple"], ["#FF2800", "Orange"],
  ["#FFFFFF", "White"], ["#DC6414", "Warm white"], ["#FF0078", "Pink"],
  ["#00FFFF", "Cyan"],
  ["#000000", "Black: bulbs that are off, as part of the pattern"],
  [SKIP, "Skip: bulbs that stay off whatever the pattern does"],
];

// Colors of one's own the card keeps, in this browser, and how many swatches
// it shows next to the palette.
const KEPT_COLORS = 10;
const SHOWN_COLORS = 20;
const STORE_COLORS = "trimlight-pattern-designer.colors";
const STORE_LIGHT = "trimlight-pattern-designer.light";

// How long the card waits after a change before it shows it on the lights,
// and after a change of the light's state before it reads the patterns again.
const LIVE_DELAY = 400;
const LOAD_DELAY = 250;
const MESSAGE_TIME = 10000;
// How often the patterns are read again while the card shows something about
// them that can change without the light's state changing. The integration
// polls the controller every 30 seconds.
const RECHECK_DELAY = 30000;

const HEX = /^#[0-9A-Fa-f]{6}$/;

// Sharing. A share code is a pattern as one line of JSON, marked with the
// version of its form. The gallery is a list of shared patterns in the
// integration's repository, read from GitHub when it is opened; patterns are
// added to it through a form on GitHub, which the card fills in.
const SHARE_VERSION = 1;
const REPOSITORY = "Michael-Civitillo/trimlight-edge-ha";
const GALLERY_URL = `https://raw.githubusercontent.com/${REPOSITORY}/main/patterns/index.json`;
const GALLERY_PAGE = `https://github.com/${REPOSITORY}/blob/main/patterns/README.md`;
const SHARE_FORM = `https://github.com/${REPOSITORY}/issues/new`;
const SHARE_TEMPLATE = "share_pattern.yml";
const MAX_CODE_LENGTH = 4000;
const MAX_GALLERY = 500;
const GALLERY_TEXT = 200;

// The integrations found so far that offer the actions, for the card editor.
const knownDomains = new Set();

const isInt = (value) => Number.isInteger(value);
const clamp = (value, low, high) => Math.min(high, Math.max(low, value));
const percent = (value) => `${Math.round((value / 255) * 100)}%`;

/** A name without the spaces around it, or runs of them inside it. */
const tidyName = (name) => name.split(/\s+/).filter(Boolean).join(" ");

/** What two names are compared by, as the integration's name_key does it. */
const nameKey = (name) =>
  tidyName(name.replace(TYPED_APOSTROPHES, "'")).toLowerCase();

/** What to tell the user when a call to Home Assistant failed. */
function textOf(err) {
  if (err && typeof err === "object" && typeof err.message === "string" && err.message) {
    return err.message;
  }
  if (typeof err === "string" && err) return err;
  return "Home Assistant did not answer. Check the connection and try again.";
}

/** Black or white, whichever contrasts more with a color, as WCAG 2 measures it. */
function inkOn(color) {
  const value = parseInt(color.slice(1), 16);
  const linear = (channel) => {
    const share = channel / 255;
    return share <= 0.04045 ? share / 12.92 : ((share + 0.055) / 1.055) ** 2.4;
  };
  const luminance =
    0.2126 * linear(value >> 16) +
    0.7152 * linear((value >> 8) & 255) +
    0.0722 * linear(value & 255);
  // The contrast with black is (L + 0.05) / 0.05, and with white 1.05 / (L + 0.05).
  return (luminance + 0.05) / 0.05 >= 1.05 / (luminance + 0.05) ? "#000000" : "#FFFFFF";
}

function readColor(value) {
  if (value === SKIP) return SKIP;
  return typeof value === "string" && HEX.test(value) ? value.toUpperCase() : null;
}

/**
 * One saved pattern as get_patterns describes it, checked. A pattern the card
 * cannot show dot by dot keeps its name and is of the kind "other".
 */
function readPattern(raw) {
  if (!raw || typeof raw !== "object" || typeof raw.name !== "string" || !raw.name) {
    return null;
  }
  const pattern = {
    name: raw.name,
    kind: "other",
    inUse: raw.in_use === true,
    snow: raw.snow === true,
    lightning: raw.lightning === true,
  };
  if (Array.isArray(raw.colors) && Array.isArray(raw.counts)) {
    const colors = raw.colors.map(readColor);
    if (
      colors.length === raw.counts.length &&
      colors.length <= MAX_COLORS &&
      colors.every(Boolean) &&
      raw.counts.every((count) => isInt(count) && count > 0)
    ) {
      pattern.kind = "custom";
      pattern.colors = colors;
      pattern.counts = raw.counts.slice();
      if (isInt(raw.mode) && raw.mode >= 0 && raw.mode < MODES.length) {
        pattern.mode = raw.mode;
      }
    }
  } else if (isInt(raw.builtin) && raw.builtin >= 0 && raw.builtin < BUILTINS.length) {
    pattern.kind = "builtin";
    pattern.builtin = raw.builtin;
    if (isInt(raw.pixel_len) && raw.pixel_len >= 1 && raw.pixel_len <= MAX_PIXEL_LEN) {
      pattern.pixelLen = raw.pixel_len;
    }
    pattern.reverse = raw.reverse === true;
  }
  if (isInt(raw.speed) && raw.speed >= 0 && raw.speed <= 255) pattern.speed = raw.speed;
  if (isInt(raw.brightness) && raw.brightness >= 1 && raw.brightness <= 255) {
    pattern.brightness = raw.brightness;
  }
  return pattern;
}

/** The answer of get_patterns for one light, checked. */
function readInfo(raw) {
  if (!raw || typeof raw !== "object" || !Array.isArray(raw.patterns)) return null;
  const patterns = raw.patterns.map(readPattern).filter(Boolean);
  const reserved = Array.isArray(raw.reserved_names)
    ? raw.reserved_names.filter((name) => typeof name === "string")
    : [];
  const reservedKeys = reserved.map(nameKey);
  return {
    patterns,
    // The ones to choose from: not the effect Home Assistant keeps for itself.
    shown: patterns.filter((pattern) => !reservedKeys.includes(nameKey(pattern.name))),
    reserved,
    max: isInt(raw.max_patterns) ? raw.max_patterns : 60,
    count: isInt(raw.count) ? raw.count : raw.patterns.length,
    problem: typeof raw.problem === "string" && raw.problem ? raw.problem : null,
    overlaysProblem:
      typeof raw.overlays_problem === "string" && raw.overlays_problem
        ? raw.overlays_problem
        : null,
    onTimer: raw.on_timer === true,
  };
}

/** A pattern as the card works on it. */
function blankDraft(brightness) {
  return {
    name: "",
    kind: "custom",
    dots: [],
    mode: 0,
    builtin: 0,
    pixelLen: DEFAULT_PIXEL_LEN,
    reverse: false,
    speed: DEFAULT_SPEED,
    brightness,
    snow: false,
    lightning: false,
  };
}

function draftFrom(pattern, brightness) {
  const draft = blankDraft(brightness);
  draft.name = pattern.name;
  if (pattern.kind === "custom") {
    draft.dots = pattern.colors.map((color, at) => ({ color, count: pattern.counts[at] }));
    if (pattern.mode !== undefined) draft.mode = pattern.mode;
  } else if (pattern.kind === "builtin") {
    draft.kind = "builtin";
    draft.builtin = pattern.builtin;
    if (pattern.pixelLen !== undefined) draft.pixelLen = pattern.pixelLen;
    draft.reverse = pattern.reverse;
  }
  if (pattern.speed !== undefined) draft.speed = pattern.speed;
  if (pattern.brightness !== undefined) draft.brightness = pattern.brightness;
  draft.snow = pattern.snow === true;
  draft.lightning = pattern.lightning === true;
  return draft;
}

/** The fields show_pattern and save_pattern take for a draft. */
function fieldsOf(draft) {
  if (draft.kind === "builtin") {
    return {
      builtin: draft.builtin,
      pixel_len: draft.pixelLen,
      reverse: draft.reverse,
      speed: draft.speed,
      brightness: draft.brightness,
    };
  }
  return {
    colors: draft.dots.map((dot) => dot.color),
    counts: draft.dots.map((dot) => dot.count),
    mode: draft.mode,
    speed: draft.speed,
    brightness: draft.brightness,
  };
}

/** A draft as one string, to tell whether it changed: everything about it. */
const serialise = (draft) =>
  JSON.stringify({
    name: draft.name,
    ...fieldsOf(draft),
    snow: draft.snow,
    lightning: draft.lightning,
  });

/** Why a draft cannot be shown or saved as it is, or null. */
function draftProblem(draft) {
  if (draft.kind === "builtin") return null;
  if (!draft.dots.length) return "Tap a color to start the pattern.";
  const over = draft.dots.findIndex((dot) => dot.count > MAX_COUNT);
  if (over >= 0) {
    return (
      `Dot ${over + 1} has ${draft.dots[over].count} bulbs, and Home Assistant` +
      ` can send up to ${MAX_COUNT} for one dot. Lower it, and give the rest` +
      " to a second dot of the same color."
    );
  }
  if (draft.dots.every((dot) => dot.color === SKIP)) {
    return "Add at least one color: a pattern cannot be skipped sections alone.";
  }
  return null;
}

/** The fields that show a saved pattern as it is saved, or null. */
function fieldsOfSaved(pattern) {
  if (pattern.kind === "other") return null;
  const draft = draftFrom(pattern, 255);
  if (draftProblem(draft)) return null;
  const fields = fieldsOf(draft);
  if (pattern.speed === undefined) delete fields.speed;
  if (pattern.brightness === undefined) delete fields.brightness;
  return fields;
}

/**
 * The share code of a draft: what makes the pattern, without the brightness,
 * which is the house's own. It holds the name when there is one, and snow and
 * lightning when they are on.
 */
function shareCode(draft) {
  const code = { trimlight: SHARE_VERSION };
  const name = tidyName(draft.name);
  if (name) code.name = name;
  Object.assign(code, fieldsOf(draft));
  delete code.brightness;
  if (draft.snow) code.snow = true;
  if (draft.lightning) code.lightning = true;
  return JSON.stringify(code);
}

/**
 * A pattern someone shared, checked as a saved one is and held to what the
 * actions take: { pattern } or { problem }. The pattern has no brightness,
 * so a draft made from it keeps the one on the card.
 */
function readShared(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return { problem: "That is not a pattern code." };
  }
  if (raw.trimlight !== undefined && raw.trimlight !== SHARE_VERSION) {
    return {
      problem:
        "That pattern code comes from a newer version of the pattern designer." +
        " Update the Trimlight Edge integration to open it.",
    };
  }
  const pattern = readPattern({ ...raw, name: "shared", in_use: false });
  if (!pattern || pattern.kind === "other") {
    return { problem: "That code has no pattern in it the pattern designer can read." };
  }
  pattern.name =
    typeof raw.name === "string"
      ? tidyName(raw.name.replace(TYPED_APOSTROPHES, "'")).slice(0, 4 * NAME_MAX_LENGTH)
      : "";
  delete pattern.brightness;
  const problem = draftProblem(draftFrom(pattern, 255));
  return problem ? { problem: `That pattern cannot be shown as it is. ${problem}` } : { pattern };
}

/** Read a share code as it was pasted, from a chat or an e-mail as well. */
function readCode(text) {
  let body = typeof text === "string" ? text.trim() : "";
  if (!body) return { problem: "Paste a pattern code first." };
  if (body.length > MAX_CODE_LENGTH) return { problem: "That is too long to be a pattern code." };
  // Quotes an app has curled, and the code block it may be in.
  body = body.replace(/[\u201c\u201d\u201e\u201f\u2033]/g, '"');
  const start = body.indexOf("{");
  const end = body.lastIndexOf("}");
  if (start < 0) {
    return { problem: 'That is not a pattern code. A code starts with {"trimlight":' };
  }
  let raw;
  try {
    if (end < start) throw new SyntaxError("The code was cut off.");
    raw = JSON.parse(body.slice(start, end + 1));
  } catch (_err) {
    return { problem: "That pattern code is not complete. Copy all of it, from { to }." };
  }
  return readShared(raw);
}

/** One pattern of the gallery, checked, or null. Its text is shown as text. */
function readGalleryEntry(raw) {
  if (!raw || typeof raw !== "object" || !raw.pattern || typeof raw.pattern !== "object") {
    return null;
  }
  const read = readShared({ ...raw.pattern, name: raw.name });
  const pattern = read.pattern;
  if (
    !pattern ||
    pattern.kind !== "custom" ||
    !pattern.name ||
    pattern.name.length > NAME_MAX_LENGTH ||
    !NAME_CHARACTERS.test(pattern.name)
  ) {
    return null;
  }
  const text = (value) =>
    typeof value === "string" ? tidyName(value).slice(0, GALLERY_TEXT) : "";
  return {
    pattern,
    author: text(raw.author),
    description: text(raw.description),
    occasion: text(raw.occasion) || "Other",
  };
}

// The gallery as read from GitHub, for every card on the page: the read under
// way or done. A read that failed is tried again when asked for.
let galleryRead = null;

function readGallery() {
  if (!galleryRead) {
    galleryRead = fetch(GALLERY_URL, { credentials: "omit", referrerPolicy: "no-referrer" })
      .then((response) => {
        if (!response.ok) throw new Error(`GitHub answered ${response.status}.`);
        return response.json();
      })
      .then((raw) => {
        if (!raw || typeof raw !== "object" || !Array.isArray(raw.patterns)) {
          throw new Error("What GitHub sent is not the gallery.");
        }
        return raw.patterns.slice(0, MAX_GALLERY).map(readGalleryEntry).filter(Boolean);
      })
      .catch((err) => {
        galleryRead = null;
        throw err;
      });
  }
  return galleryRead;
}

/**
 * Draw a pattern along a strip: its colors, repeated. Short patterns are
 * drawn bulb by bulb, a few times over; long ones once, to scale.
 */
function fillStrip(strip, dots) {
  const bulbs = dots.reduce((total, dot) => total + dot.count, 0);
  const times = bulbs && bulbs < 24 ? Math.ceil(24 / bulbs) : 1;
  const asBulbs = bulbs > 0 && bulbs * times <= 60;
  strip.classList.toggle("bulbs", asBulbs);
  if (asBulbs) strip.style.setProperty("--bulbs", String(bulbs * times));
  const parts = [];
  for (let time = 0; time < times; time += 1) {
    for (const dot of dots) {
      const part = document.createElement("i");
      part.style.flex = `${Math.min(dot.count, MAX_PIXEL_LEN)} 0 0`;
      if (dot.color === SKIP) part.className = "off";
      else if (dot.color === "#000000") part.className = "dark";
      else part.style.backgroundColor = dot.color;
      parts.push(part);
    }
  }
  strip.replaceChildren(...parts);
}

function readStore(key) {
  try {
    return window.localStorage.getItem(key);
  } catch (_err) {
    return null;
  }
}

function writeStore(key, value) {
  try {
    window.localStorage.setItem(key, value);
  } catch (_err) {
    // Storage that is switched off or full: the card works without it.
  }
}

function keptColors() {
  try {
    const kept = JSON.parse(readStore(STORE_COLORS) || "[]");
    if (!Array.isArray(kept)) return [];
    return kept
      .map(readColor)
      .filter((color) => color && color !== SKIP)
      .slice(0, KEPT_COLORS);
  } catch (_err) {
    return [];
  }
}

/** Give a select these options, unless it has them already. */
function setOptions(select, options) {
  const key = JSON.stringify(options);
  if (select.dataset.options === key) return;
  select.dataset.options = key;
  select.replaceChildren(...options.map(([value, text]) => new Option(text, value)));
}

function setValue(control, value) {
  const text = String(value);
  if (control.value !== text) control.value = text;
}

/**
 * Hold a button back, or let it go. A held button keeps its place in the Tab
 * order, where a screen reader still finds it, and focus on a button the card
 * holds while the action it started runs stays on it.
 */
function hold(button, held) {
  if (held) button.setAttribute("aria-disabled", "true");
  else button.removeAttribute("aria-disabled");
}

const isHeld = (button) => button.getAttribute("aria-disabled") === "true";

/** Mark a field as one with a problem, for a screen reader, or clear it. */
function markInvalid(field, invalid) {
  if (invalid) field.setAttribute("aria-invalid", "true");
  else field.removeAttribute("aria-invalid");
}

/** Whether focus can be on an element: it is on the page, shown, and not disabled. */
const canFocus = (element) =>
  Boolean(
    element && element.isConnected && !element.disabled && element.getClientRects().length
  );

/** Set an element's text if it changed, so that a live region says only what is new. */
function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

function swatch(color, label) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "swatch";
  button.dataset.color = color;
  button.title = label;
  button.setAttribute("aria-label", label);
  if (color === SKIP) button.classList.add("skip");
  else button.style.backgroundColor = color;
  return button;
}

const STYLE = `
  :host { display: block; }
  [hidden] { display: none !important; }
  ha-card {
    display: block; padding: 16px; color: var(--primary-text-color);
    /* The outline of a dot or a swatch: one that shows on any theme, next
       to a color that may be the card's own. */
    --edge: color-mix(in srgb, var(--primary-text-color) 32%, transparent);
  }
  .wrap { container-type: inline-size; }
  .header {
    display: flex; flex-wrap: wrap; align-items: center; gap: 4px 12px; margin-bottom: 4px;
  }
  .title {
    flex: 1 1 auto; min-width: 0;
    font-size: var(--ha-card-header-font-size, 24px); line-height: 1.3;
    color: var(--ha-card-header-color, var(--primary-text-color));
  }
  .light-name { color: var(--secondary-text-color); font-size: 14px; }
  .empty { padding: 16px 0 8px; color: var(--secondary-text-color); }
  h3 {
    display: flex; justify-content: space-between; align-items: baseline; gap: 8px;
    margin: 20px 0 8px; font-size: 14px; font-weight: 500;
    color: var(--primary-text-color);
  }
  h3 span { font-weight: 400; font-size: 12px; color: var(--secondary-text-color); }
  select, input[type="text"], input[type="number"] {
    font: inherit; color: var(--primary-text-color);
    background: var(--card-background-color, #fff);
    border: 1px solid var(--divider-color, #ccc); border-radius: 8px;
    min-height: 40px; padding: 0 10px; box-sizing: border-box; max-width: 100%;
  }
  option { background: var(--card-background-color, #fff); color: var(--primary-text-color); }
  select:focus-visible, input:focus-visible, button:focus-visible {
    outline: 2px solid var(--primary-color); outline-offset: 2px;
  }
  input[type="range"], input[type="checkbox"] { accent-color: var(--primary-color); }
  button { font: inherit; cursor: pointer; -webkit-tap-highlight-color: transparent; }
  button:disabled, button[aria-disabled="true"] { cursor: default; }
  /* Text for a screen reader only. */
  .sr-only {
    position: absolute; width: 1px; height: 1px; margin: -1px; padding: 0; border: 0;
    overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap;
  }
  .field {
    display: grid; grid-template-columns: 76px minmax(0, 1fr) auto;
    align-items: center; gap: 8px; margin-top: 12px;
  }
  .field label { font-size: 14px; color: var(--secondary-text-color); }
  .field input { grid-column: 2 / -1; }
  .field .aside { font-size: 12px; color: var(--secondary-text-color); white-space: nowrap; }
  /* A narrow column of a dashboard: the count goes under the list it counts. */
  @container (max-width: 339px) {
    .field { grid-template-columns: 64px minmax(0, 1fr); }
    .field .aside { grid-column: 2; }
    .field .aside:empty { display: none; }
    .slider { grid-template-columns: 64px minmax(0, 1fr) 40px; }
  }
  .hint { margin: 6px 0 0; font-size: 12px; line-height: 1.4; color: var(--secondary-text-color); }
  .hint.bad { color: var(--error-color, #db4437); }
  .hint:empty { display: none; }
  /* A hint that is a live region stays in place while it is empty, with no
     height, so that what it says next is announced. */
  .hint[aria-live]:empty, .hint[role="alert"]:empty { display: block; margin: 0; }
  .note {
    margin: 12px 0 0; padding: 10px 12px; border-radius: 8px;
    font-size: 13px; line-height: 1.4;
    border-left: 4px solid var(--info-color, #039be5);
    background: color-mix(in srgb, var(--info-color, #039be5) 12%, transparent);
  }
  .note.warning {
    border-left-color: var(--warning-color, #ffa600);
    background: color-mix(in srgb, var(--warning-color, #ffa600) 14%, transparent);
  }
  .kinds {
    display: grid; grid-template-columns: 1fr 1fr; margin-top: 16px;
    border: 1px solid var(--divider-color, #ccc); border-radius: 20px;
  }
  .kinds button {
    min-height: 36px; border: 0; background: transparent; padding: 0 8px;
    color: var(--primary-text-color); font-size: 14px;
  }
  /* Rounded to fit the border around them, which does not clip them, so that
     the focus ring shows whole, over the other button too. */
  .kinds button:first-child { border-radius: 19px 0 0 19px; }
  .kinds button:last-child { border-radius: 0 19px 19px 0; }
  .kinds button:focus-visible { position: relative; z-index: 1; }
  .kinds button[aria-pressed="true"] {
    background: var(--primary-color); color: var(--text-primary-color, #fff); font-weight: 500;
  }
  .palette {
    display: flex; flex-wrap: wrap; gap: 8px; padding: 8px;
    border: 1px solid var(--divider-color, #ccc); border-radius: 12px;
  }
  .palette > span { display: contents; }
  .swatch {
    width: 36px; height: 36px; flex: none; padding: 0; border-radius: 50%;
    box-sizing: border-box; position: relative; border: 1px solid var(--edge);
  }
  .swatch.skip, .dot.skip {
    background: repeating-linear-gradient(135deg, #1c1c1c 0 5px, #3d3d3d 5px 10px);
    color: #fff;
  }
  .swatch.skip::after {
    content: ""; position: absolute; inset: 9px;
    background:
      linear-gradient(45deg, transparent 44%, #fff 44% 56%, transparent 56%),
      linear-gradient(-45deg, transparent 44%, #fff 44% 56%, transparent 56%);
  }
  .swatch.current, .dot.selected {
    box-shadow: 0 0 0 2px var(--card-background-color, #fff), 0 0 0 4px var(--primary-color);
  }
  /* Focus is a dashed ring outside the selection ring, so that the dot the
     next color goes to and the one focus is on can be told apart. */
  .dot:focus-visible, .swatch:focus-visible, .swatch.pick:focus-within {
    outline: 2px dashed var(--primary-text-color); outline-offset: 5px;
  }
  .swatch.pick {
    display: grid; place-items: center; overflow: hidden;
    border: 1px dashed var(--secondary-text-color); color: var(--secondary-text-color);
    background: transparent; cursor: pointer;
  }
  .swatch.pick svg { width: 20px; height: 20px; fill: currentColor; }
  .swatch.pick input {
    position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; padding: 0;
    border: 0; opacity: 0; cursor: pointer;
  }
  .dots { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 8px; }
  @container (min-width: 560px) {
    .dots { grid-template-columns: repeat(10, minmax(0, 1fr)); }
  }
  .dot {
    justify-self: center; width: 100%; max-width: 46px; aspect-ratio: 1; padding: 0;
    display: grid; place-items: center; border-radius: 50%;
    border: 1px solid var(--edge); background: transparent;
    font-size: 14px; font-weight: 600; line-height: 1; color: var(--secondary-text-color);
  }
  .dot.empty { border-style: dashed; }
  .dot.next { border: 2px dashed var(--primary-color); color: var(--primary-color); font-size: 20px; }
  .dot.over { border: 3px solid var(--error-color, #db4437); }
  .editor { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; min-height: 40px; margin-top: 12px; }
  .editor .which { font-size: 14px; font-weight: 500; margin-right: 4px; }
  .editor .tip { font-size: 13px; color: var(--secondary-text-color); }
  .stepper { display: inline-flex; align-items: center; gap: 4px; }
  .stepper label { font-size: 13px; color: var(--secondary-text-color); margin-left: 2px; }
  .tools { display: inline-flex; gap: 8px; margin-left: auto; }
  .stepper input { width: 58px; text-align: center; padding: 0 4px; }
  .round {
    width: 36px; height: 36px; padding: 0; border-radius: 50%;
    border: 1px solid var(--divider-color, #ccc); background: transparent;
    color: var(--primary-text-color); display: inline-grid; place-items: center;
  }
  .round svg { width: 18px; height: 18px; fill: currentColor; }
  .round:disabled, .btn:disabled,
  .round[aria-disabled="true"], .btn[aria-disabled="true"] { opacity: 0.4; }
  .spacer { flex: 1; }
  /* The pattern along the strip, on a dark track: lights at night, where
     white shows and bulbs that are off do not. */
  .track { margin-top: 14px; padding: 6px 8px; border-radius: 10px; background: #141414; }
  .strip { display: flex; height: 12px; border-radius: 6px; overflow: hidden; }
  .strip.bulbs {
    border-radius: 0;
    -webkit-mask: radial-gradient(circle closest-side, #000 82%, transparent 86%) 0 0 / calc(100% / var(--bulbs)) 100%;
    mask: radial-gradient(circle closest-side, #000 82%, transparent 86%) 0 0 / calc(100% / var(--bulbs)) 100%;
  }
  .strip i { min-width: 0; }
  .strip i.dark { background: #262626; }
  .strip i.off { background: repeating-linear-gradient(135deg, #262626 0 3px, #4a4a4a 3px 6px); }
  .slider {
    display: grid; grid-template-columns: 76px minmax(0, 1fr) 40px;
    align-items: center; gap: 8px; min-height: 40px;
  }
  .slider label { font-size: 14px; color: var(--secondary-text-color); }
  .slider input { width: 100%; margin: 0; }
  .slider output { font-size: 13px; text-align: right; color: var(--secondary-text-color); }
  .check { display: flex; align-items: center; gap: 8px; min-height: 40px; font-size: 14px; }
  .check input { width: 18px; height: 18px; margin: 0; flex: none; }
  .wide { width: 100%; }
  .actions, .confirm { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 12px; }
  .confirm span { flex: 1 1 180px; font-size: 14px; }
  .btn {
    min-height: 40px; padding: 0 18px; border-radius: 20px; font-weight: 500; font-size: 14px;
    border: 1px solid var(--divider-color, #ccc); background: transparent; color: var(--primary-color);
  }
  .btn.small { min-height: 36px; padding: 0 12px; font-weight: 400; color: var(--primary-text-color); }
  .btn.filled { border-color: var(--primary-color); background: var(--primary-color); color: var(--text-primary-color, #fff); }
  .btn.danger { color: var(--error-color, #db4437); }
  .btn.danger.filled { border-color: var(--error-color, #db4437); background: var(--error-color, #db4437); color: #fff; }
  .status { display: flex; align-items: flex-start; gap: 8px; margin-top: 12px; font-size: 13px; line-height: 1.4; min-height: 18px; }
  .status.error { color: var(--error-color, #db4437); }
  .status.success { color: var(--success-color, #43a047); }
  .status.idle { min-height: 0; margin-top: 0; }
  .spinner {
    flex: none; width: 14px; height: 14px; margin-top: 2px; border-radius: 50%;
    border: 2px solid var(--divider-color, #ccc); border-top-color: var(--primary-color);
    animation: spin 0.9s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  @media (prefers-reduced-motion: reduce) { .spinner { animation-duration: 3s; } }
  .pair { display: flex; flex-wrap: wrap; gap: 0 24px; }
  .links { display: flex; flex-wrap: wrap; gap: 0 16px; margin: 2px 0 0 84px; }
  @container (max-width: 339px) { .links { margin-left: 72px; } }
  .link {
    border: 0; background: none; padding: 6px 0; font-size: 14px;
    color: var(--primary-color); text-decoration: none;
  }
  .link:hover { text-decoration: underline; }
  .link[aria-expanded="true"] { font-weight: 500; }
  .panel {
    margin-top: 10px; padding: 12px; border-radius: 12px;
    border: 1px solid var(--divider-color, #ccc);
  }
  .panel > .hint:first-child { margin-top: 0; }
  textarea {
    display: block; width: 100%; box-sizing: border-box; margin: 8px 0 0; padding: 8px 10px;
    font: 12px/1.45 var(--code-font-family, ui-monospace, monospace);
    color: var(--primary-text-color); background: var(--card-background-color, #fff);
    border: 1px solid var(--divider-color, #ccc); border-radius: 8px; resize: vertical;
    word-break: break-all;
  }
  textarea:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; }
  .row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 8px; }
  .gallery-list {
    display: grid; gap: 8px; margin-top: 10px; max-height: 440px; overflow-y: auto;
  }
  .item {
    display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center;
    gap: 6px 12px; padding: 8px 10px; border-radius: 10px;
    background: color-mix(in srgb, var(--primary-text-color) 5%, transparent);
  }
  .item .track { grid-column: 1 / -1; margin: 0; padding: 4px 6px; }
  .item .strip { height: 8px; }
  .item-name { font-size: 14px; font-weight: 500; overflow-wrap: anywhere; }
  .item-meta, .item-desc {
    font-size: 12px; line-height: 1.4; color: var(--secondary-text-color); overflow-wrap: anywhere;
  }
  details.more { margin-top: 16px; border-top: 1px solid var(--divider-color, #ccc); }
  details.more > summary { cursor: pointer; padding: 14px 0 4px; font-size: 14px; font-weight: 500; }
  .backup-state { margin: 10px 0 0; font-size: 14px; }
`;

const PLUS = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19,13H13V19H11V13H5V11H11V5H13V11H19V13Z"/></svg>';
const MINUS = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19,13H5V11H19V13Z"/></svg>';

// Nothing in here comes from the controller or the user: names and colors
// are put in later, as text and as style properties.
const MARKUP = `
  <ha-card>
    <div class="wrap">
      <div class="header">
        <div class="title"></div>
        <span class="light-name"></span>
        <select class="light" aria-label="Light"></select>
      </div>
      <div class="empty" hidden></div>
      <div class="body">
        <div class="notes"></div>
        <div class="field">
          <label for="saved">Pattern</label>
          <select id="saved"></select>
          <span class="aside" id="saved-count"></span>
        </div>
        <div class="links">
          <button type="button" class="link" id="gallery-toggle" aria-expanded="false"
            aria-controls="gallery">Browse the gallery</button>
          <button type="button" class="link" id="import-toggle" aria-expanded="false"
            aria-controls="import">Open a pattern code</button>
        </div>
        <div class="panel" id="gallery" hidden>
          <p class="hint">Patterns other Trimlight owners have shared. The list comes from GitHub.</p>
          <div class="row">
            <select id="occasion" aria-label="Occasion"></select>
            <span class="spacer"></span>
            <a class="link" id="gallery-page" target="_blank" rel="noopener noreferrer">See it on GitHub</a>
          </div>
          <div class="gallery-list" id="gallery-list"></div>
          <p class="hint" id="gallery-hint"></p>
          <button type="button" class="btn small" id="gallery-retry" hidden>Try again</button>
        </div>
        <div class="panel" id="import" hidden>
          <p class="hint">Someone sent you a pattern code? Paste it here to open the pattern.</p>
          <textarea id="import-code" rows="3" spellcheck="false" autocomplete="off"
            aria-label="Pattern code" aria-describedby="import-hint"
            placeholder="Paste a pattern code here"></textarea>
          <div class="row">
            <button type="button" class="btn small" id="import-open">Open it</button>
          </div>
          <p class="hint bad" id="import-hint" role="alert"></p>
        </div>
        <div class="spot" data-place="pick"></div>
        <div class="field">
          <label for="name">Name</label>
          <input id="name" type="text" maxlength="${NAME_MAX_LENGTH}" autocomplete="off"
            autocapitalize="characters" spellcheck="false" placeholder="Name it to save it"
            aria-describedby="name-hint">
        </div>
        <p class="hint" id="name-hint" aria-live="polite"></p>
        <div class="kinds" role="group" aria-label="Kind of pattern">
          <button type="button" data-kind="custom">Your colors</button>
          <button type="button" data-kind="builtin">Built-in animation</button>
        </div>

        <div id="custom">
          <h3>Colors</h3>
          <div class="palette">
            <span id="presets"></span>
            <span id="own"></span>
            <label class="swatch pick" title="Another color">
              ${PLUS}
              <input id="pick" type="color" aria-label="Another color">
            </label>
          </div>
          <h3>Pattern <span id="summary"></span></h3>
          <div class="dots" id="dots"></div>
          <div class="editor">
            <span class="tip" id="editor-tip"></span>
            <span class="which" id="editor-which"></span>
            <span class="stepper" id="stepper">
              <button type="button" class="round" id="fewer" aria-label="One bulb fewer">${MINUS}</button>
              <input id="count" type="number" inputmode="numeric" min="1" max="${MAX_COUNT}" step="1"
                aria-label="Bulbs" aria-describedby="pattern-hint">
              <button type="button" class="round" id="more" aria-label="One bulb more">${PLUS}</button>
              <label for="count">bulbs</label>
            </span>
            <span class="tools" id="tools">
              <button type="button" class="btn small" id="insert"
                title="Put a dot in before this one">Insert</button>
              <button type="button" class="btn small" id="remove"
                title="Take this dot out">Remove</button>
            </span>
          </div>
          <p class="hint bad" id="pattern-hint"></p>
          <div class="track" id="track" aria-hidden="true"><div class="strip" id="strip"></div></div>
          <h3>Animation</h3>
          <select id="mode" class="wide" aria-label="Animation"></select>
          <p class="hint" id="mode-hint"></p>
        </div>

        <div id="builtin" hidden>
          <h3>Animation</h3>
          <select id="builtin-mode" class="wide" aria-label="Built-in animation"></select>
          <div class="slider" style="margin-top: 8px">
            <label for="pixel-len">Length</label>
            <input id="pixel-len" type="range" min="1" max="${MAX_PIXEL_LEN}" step="1">
            <output for="pixel-len" id="pixel-len-out"></output>
          </div>
          <label class="check"><input id="reverse" type="checkbox"> Run it the other way</label>
        </div>

        <h3>Brightness &amp; speed</h3>
        <div class="slider">
          <label for="brightness">Brightness</label>
          <input id="brightness" type="range" min="1" max="255" step="1">
          <output for="brightness" id="brightness-out"></output>
        </div>
        <div class="slider">
          <label for="speed">Speed</label>
          <input id="speed" type="range" min="0" max="255" step="1">
          <output for="speed" id="speed-out"></output>
        </div>

        <h3>Snow &amp; lightning</h3>
        <div class="pair">
          <label class="check"><input id="snow" type="checkbox"> Snow</label>
          <label class="check"><input id="lightning" type="checkbox"> Lightning</label>
        </div>
        <p class="hint" id="overlay-hint"></p>

        <label class="check" style="margin-top: 8px">
          <input id="live" type="checkbox"> Show changes on the lights as I make them
        </label>
        <div class="actions" id="actions">
          <button type="button" class="btn" id="show">Show on lights</button>
          <button type="button" class="btn filled" id="save" aria-describedby="save-why">Save</button>
          <span class="sr-only" id="save-why"></span>
          <span class="spacer"></span>
          <button type="button" class="btn" id="share-toggle" aria-expanded="false"
            aria-controls="share">Share</button>
          <button type="button" class="btn danger" id="delete" aria-describedby="hint">Delete</button>
        </div>
        <div class="spot" data-place="main">
          <div id="feedback">
            <div class="confirm" id="confirm" role="alertdialog" hidden>
              <span id="confirm-text"></span>
              <button type="button" class="btn" id="confirm-no"
                aria-describedby="confirm-text">Cancel</button>
              <button type="button" class="btn filled" id="confirm-yes"
                aria-describedby="confirm-text"></button>
            </div>
            <div class="status" id="status" role="status" aria-live="polite">
              <span class="spinner" id="spinner" hidden></span>
              <span id="status-text"></span>
            </div>
          </div>
        </div>
        <p class="hint" id="hint"></p>
        <div class="panel" id="share" hidden>
          <p class="hint" id="share-hint"></p>
          <textarea id="share-code" rows="3" readonly spellcheck="false"
            aria-label="Pattern code"></textarea>
          <div class="row">
            <button type="button" class="btn small" id="copy">Copy code</button>
            <button type="button" class="btn small" id="to-gallery">Add it to the gallery</button>
          </div>
          <p class="hint" id="to-gallery-hint"></p>
          <div class="spot" data-place="share"></div>
        </div>

        <details class="more" id="backup-box">
          <summary>Backup</summary>
          <p class="hint">
            Trimlight's cloud keeps one backup of the controller at a time.
            Restoring it puts the controller back the way it was when the backup
            was made, so patterns saved since then are lost.
          </p>
          <p class="backup-state" id="backup-state"></p>
          <button type="button" class="btn small" id="backup-retry" hidden>Try again</button>
          <div class="actions" id="backup-actions">
            <button type="button" class="btn" id="backup"
              aria-describedby="backup-hint">Back up now</button>
            <button type="button" class="btn danger" id="restore"
              aria-describedby="backup-hint">Restore</button>
          </div>
          <div class="spot" data-place="backup"></div>
          <p class="hint" id="backup-hint"></p>
        </details>
      </div>
    </div>
  </ha-card>
`;

class TrimlightPatternDesigner extends HTMLElement {
  static getStubConfig() {
    return {};
  }

  static getConfigForm() {
    const filter = knownDomains.size
      ? [...knownDomains].map((integration) => ({ domain: "light", integration }))
      : [{ domain: "light" }];
    return {
      schema: [
        { name: "entity", selector: { entity: { filter } } },
        { name: "title", selector: { text: {} } },
      ],
      computeLabel: (field) =>
        field.name === "entity"
          ? "Light (leave empty to choose on the card)"
          : "Title (optional)",
    };
  }

  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._hass = null;
    this._els = null;
    // The integrations that offer the actions, their lights as the entity
    // registry lists them, and those of them that have a state.
    this._domains = [];
    this._candidates = [];
    this._lights = [];
    this._entityId = "";
    this._domain = "";
    // What get_patterns last answered for the light, and why it could not.
    this._info = null;
    this._loadError = null;
    this._loading = false;
    this._loadAgain = false;
    this._loadTimer = 0;
    this._recheckTimer = 0;
    // The pattern being worked on, what it was when loaded or last saved, and
    // the name of the saved pattern it was loaded from, if any.
    this._draft = blankDraft(255);
    this._baseline = serialise(this._draft);
    this._source = null;
    // A save that went through and has yet to be found in the list.
    this._justSaved = null;
    this._selected = 0;
    this._busy = null;
    this._confirm = null;
    this._message = null;
    this._messageTimer = 0;
    this._live = false;
    this._liveTimer = 0;
    this._liveRunning = false;
    this._liveQueued = false;
    this._liveSent = null;
    this._pickTarget = -1;
    this._pickAdded = false;
    this._kept = keptColors();
    // The panels that are open: the gallery, a code to open, and sharing.
    this._galleryOpen = false;
    this._importOpen = false;
    this._sharing = false;
    this._gallery = {
      loading: false, retrying: false, error: null, entries: null, occasion: "",
    };
    this._galleryDrawn = null;
    this._importProblem = null;
    // The backup Trimlight's cloud holds for the light, read when its section
    // is opened, and the number of the latest read.
    this._backup = null;
    this._backupRead = 0;
  }

  // ------------------------------------------------------------------ //
  // What Home Assistant calls                                          //
  // ------------------------------------------------------------------ //

  setConfig(config) {
    if (!config || typeof config !== "object") {
      throw new Error("The card's configuration is missing");
    }
    if (config.entity != null && typeof config.entity !== "string") {
      throw new Error("'entity' has to be the entity id of a Trimlight light");
    }
    if (config.title != null && typeof config.title !== "string") {
      throw new Error("'title' has to be text");
    }
    this._config = config;
    this._build();
    if (this._hass) {
      this._pickLight();
      this._render();
    }
  }

  set hass(hass) {
    const old = this._hass;
    this._hass = hass;
    if (!this._els || !hass) return;
    if (
      !old ||
      old.services !== hass.services ||
      old.entities !== hass.entities ||
      this._candidates.some(({ entityId }) => {
        const was = old.states[entityId];
        const now = hass.states[entityId];
        return (
          was !== now &&
          (!was || !now || was.attributes.friendly_name !== now.attributes.friendly_name)
        );
      })
    ) {
      this._findLights();
      this._pickLight();
      this._render();
    }
    const entityId = this._entityId;
    if (entityId && old && old.states[entityId] !== hass.states[entityId]) {
      this._render();
      this._loadSoon();
    }
  }

  get hass() {
    return this._hass;
  }

  connectedCallback() {
    this._build();
    if (this._hass) {
      this._render();
      // The list may have changed while the card was off the page.
      if (this._entityId) this._loadSoon();
    }
  }

  disconnectedCallback() {
    for (const timer of ["_loadTimer", "_recheckTimer", "_liveTimer", "_messageTimer"]) {
      clearTimeout(this[timer]);
      this[timer] = 0;
    }
  }

  getCardSize() {
    return 12;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 8, rows: "auto" };
  }

  getLayoutOptions() {
    return { grid_columns: 4, grid_min_columns: 3, grid_rows: "auto" };
  }

  // ------------------------------------------------------------------ //
  // The card's elements, made once                                     //
  // ------------------------------------------------------------------ //

  _build() {
    if (this._els) return;
    const root = this.shadowRoot;
    const style = document.createElement("style");
    style.textContent = STYLE;
    const template = document.createElement("template");
    template.innerHTML = MARKUP;
    root.replaceChildren(style, template.content);

    const find = (selector) => root.querySelector(selector);
    const els = {
      title: find(".title"), lightName: find(".light-name"), light: find(".light"),
      empty: find(".empty"), body: find(".body"), notes: find(".notes"),
      saved: find("#saved"), savedCount: find("#saved-count"),
      name: find("#name"), nameHint: find("#name-hint"), kinds: find(".kinds"),
      custom: find("#custom"), builtin: find("#builtin"),
      presets: find("#presets"), own: find("#own"), pick: find("#pick"),
      summary: find("#summary"), dots: find("#dots"),
      editorTip: find("#editor-tip"), editorWhich: find("#editor-which"),
      stepper: find("#stepper"), fewer: find("#fewer"), count: find("#count"),
      more: find("#more"), tools: find("#tools"), insert: find("#insert"),
      remove: find("#remove"),
      patternHint: find("#pattern-hint"), track: find("#track"), strip: find("#strip"),
      mode: find("#mode"), modeHint: find("#mode-hint"),
      builtinMode: find("#builtin-mode"), pixelLen: find("#pixel-len"),
      pixelLenOut: find("#pixel-len-out"), reverse: find("#reverse"),
      brightness: find("#brightness"), brightnessOut: find("#brightness-out"),
      speed: find("#speed"), speedOut: find("#speed-out"), live: find("#live"),
      actions: find("#actions"), show: find("#show"), save: find("#save"),
      saveWhy: find("#save-why"), delete: find("#delete"), confirm: find("#confirm"),
      confirmText: find("#confirm-text"), confirmYes: find("#confirm-yes"),
      confirmNo: find("#confirm-no"), hint: find("#hint"), status: find("#status"),
      spinner: find("#spinner"), statusText: find("#status-text"),
      feedback: find("#feedback"),
      snow: find("#snow"), lightning: find("#lightning"), overlayHint: find("#overlay-hint"),
      galleryToggle: find("#gallery-toggle"), importToggle: find("#import-toggle"),
      gallery: find("#gallery"), occasion: find("#occasion"),
      galleryPage: find("#gallery-page"), galleryList: find("#gallery-list"),
      galleryHint: find("#gallery-hint"), galleryRetry: find("#gallery-retry"),
      importPanel: find("#import"), importCode: find("#import-code"),
      importOpen: find("#import-open"), importHint: find("#import-hint"),
      shareToggle: find("#share-toggle"), share: find("#share"),
      shareHint: find("#share-hint"), shareCode: find("#share-code"), copy: find("#copy"),
      toGallery: find("#to-gallery"), toGalleryHint: find("#to-gallery-hint"),
      backupBox: find("#backup-box"), backupState: find("#backup-state"),
      backupActions: find("#backup-actions"), backup: find("#backup"),
      restore: find("#restore"), backupHint: find("#backup-hint"),
      backupRetry: find("#backup-retry"), backupSummary: find("#backup-box > summary"),
    };
    this._els = els;

    els.presets.replaceChildren(...PRESETS.map(([color, label]) => swatch(color, label)));
    els.dots.replaceChildren(
      ...Array.from({ length: MAX_COLORS }, (_unused, at) => {
        const dot = document.createElement("button");
        dot.type = "button";
        dot.className = "dot";
        dot.dataset.at = String(at);
        return dot;
      })
    );
    setOptions(els.mode, MODES.map((name, mode) => [String(mode), name]));
    setOptions(
      els.builtinMode,
      BUILTINS.map((name, mode) => [String(mode), `${mode} \u00b7 ${name}`])
    );

    // A held button is pressed like any other: it does nothing then.
    const press = (button, act) =>
      button.addEventListener("click", () => {
        if (!isHeld(button)) act();
      });

    els.light.addEventListener("change", () => this._onLightChosen());
    els.saved.addEventListener("change", () => this._onSavedChosen());
    els.name.addEventListener("input", () => {
      this._draft.name = els.name.value;
      this._edited();
    });
    els.kinds.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-kind]");
      if (!button || this._draft.kind === button.dataset.kind) return;
      this._draft.kind = button.dataset.kind;
      this._edited();
    });
    const onSwatch = (event) => {
      const button = event.target.closest("button[data-color]");
      if (button) this._useColor(button.dataset.color);
    };
    els.presets.addEventListener("click", onSwatch);
    els.own.addEventListener("click", onSwatch);
    els.pick.addEventListener("click", () => this._onPickOpened());
    els.pick.addEventListener("input", () => this._onPicked(false));
    els.pick.addEventListener("change", () => this._onPicked(true));
    els.dots.addEventListener("click", (event) => {
      const dot = event.target.closest("button[data-at]");
      if (!dot) return;
      this._selected = this._within(Number(dot.dataset.at));
      this._render();
    });
    press(els.fewer, () => this._stepCount(-1));
    press(els.more, () => this._stepCount(1));
    els.count.addEventListener("input", () => {
      const count = Number(els.count.value);
      if (!isInt(count) || count < 1) return;
      if (count > MAX_COUNT) els.count.value = String(MAX_COUNT);
      this._setCount(count);
    });
    els.count.addEventListener("change", () => {
      const dot = this._draft.dots[this._selected];
      if (dot) els.count.value = String(dot.count);
    });
    press(els.insert, () => {
      const dots = this._draft.dots;
      const dot = dots[this._selected];
      if (!dot || dots.length >= MAX_COLORS) return;
      dots.splice(this._selected, 0, { color: dot.color, count: 1 });
      this._edited();
    });
    els.remove.addEventListener("click", () => {
      const dots = this._draft.dots;
      if (!dots[this._selected]) return;
      dots.splice(this._selected, 1);
      this._selected = this._within(this._selected);
      this._edited();
    });
    const onNumber = (control, key) => {
      control.addEventListener("input", () => {
        const value = Number(control.value);
        if (!isInt(value) || this._draft[key] === value) return;
        this._draft[key] = value;
        this._edited();
      });
    };
    onNumber(els.mode, "mode");
    onNumber(els.builtinMode, "builtin");
    onNumber(els.pixelLen, "pixelLen");
    onNumber(els.brightness, "brightness");
    onNumber(els.speed, "speed");
    els.reverse.addEventListener("change", () => {
      this._draft.reverse = els.reverse.checked;
      this._edited();
    });
    els.live.addEventListener("change", () => this._onLiveToggled());
    press(els.show, () => this._show());
    press(els.save, () => this._onSave());
    press(els.delete, () => this._onDelete());
    els.confirmYes.addEventListener("click", () => this._answer(true));
    els.confirmNo.addEventListener("click", () => this._answer(false));

    for (const key of ["snow", "lightning"]) {
      els[key].addEventListener("change", () => {
        this._draft[key] = els[key].checked;
        this._edited();
      });
    }

    els.galleryPage.href = GALLERY_PAGE;
    els.galleryToggle.addEventListener("click", () => this._togglePanel("gallery"));
    els.importToggle.addEventListener("click", () => this._togglePanel("import"));
    els.shareToggle.addEventListener("click", () => this._togglePanel("share"));
    els.occasion.addEventListener("change", () => {
      this._gallery.occasion = els.occasion.value;
      this._renderPanels();
    });
    press(els.galleryRetry, () => this._loadGallery());
    els.galleryList.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-entry]");
      if (!button || isHeld(button)) return;
      const entries = this._gallery.entries;
      const entry = button && entries ? entries[Number(button.dataset.entry)] : null;
      if (entry) this._openShared(entry.pattern, "the gallery");
    });
    els.importCode.addEventListener("input", () => {
      if (!this._importProblem) return;
      this._importProblem = null;
      this._renderPanels();
    });
    press(els.importOpen, () => this._onImport());
    els.shareCode.addEventListener("focus", () => els.shareCode.select());
    els.copy.addEventListener("click", () => this._copyCode());
    els.toGallery.addEventListener("click", () => this._toGallery());

    els.backupBox.addEventListener("toggle", () => {
      if (els.backupBox.open) {
        // Read each time it is opened: a backup can be made in the Trimlight
        // app meanwhile, and a read that failed is tried again.
        const backup = this._backupFor(this._entityId);
        if (!(backup && backup.loading)) this._loadBackup();
      } else if (this._confirm && this._confirm.place === "backup") {
        // A question that can no longer be seen is not left holding the card.
        this._confirm = null;
        this._render();
      }
    });
    press(els.backup, () => this._onBackup());
    press(els.restore, () => this._onRestore());
    press(els.backupRetry, () => this._loadBackup());
  }

  // ------------------------------------------------------------------ //
  // Which light                                                        //
  // ------------------------------------------------------------------ //

  _findLights() {
    const hass = this._hass;
    const services = hass.services || {};
    this._domains = Object.keys(services).filter((domain) =>
      ACTIONS.every((action) => services[domain] && action in services[domain])
    );
    for (const domain of this._domains) knownDomains.add(domain);

    const entities = hass.entities || {};
    const candidates = [];
    if (this._domains.length) {
      for (const entityId of Object.keys(entities)) {
        if (!entityId.startsWith("light.")) continue;
        const entry = entities[entityId];
        if (entry && this._domains.includes(entry.platform)) {
          candidates.push({ entityId, domain: entry.platform });
        }
      }
    }
    this._candidates = candidates;
    this._lights = candidates
      .filter(({ entityId }) => hass.states[entityId])
      .map((light) => ({
        ...light,
        name: hass.states[light.entityId].attributes.friendly_name || light.entityId,
      }))
      .sort((a, b) => a.name.localeCompare(b.name));
  }

  /**
   * Put the card on a light: the one its configuration names, or else the
   * one just chosen on the card, the one it is on, the one last chosen in
   * this browser, or the first.
   */
  _pickLight(chosen = "") {
    const lights = this._lights;
    const wanted = this._config.entity || "";
    const named = (entityId) =>
      entityId ? lights.find((light) => light.entityId === entityId) : undefined;
    const light = wanted
      ? named(wanted)
      : named(chosen) || named(this._entityId) || named(readStore(STORE_LIGHT)) || lights[0];
    this._domain = light ? light.domain : "";
    const entityId = light ? light.entityId : "";
    if (entityId === this._entityId) return;
    const first = !this._entityId;
    this._entityId = entityId;
    // The pattern on the card stays, so that it can be saved on another
    // controller. To this light it is a pattern that is not saved yet.
    this._info = null;
    this._loadError = null;
    this._source = null;
    this._justSaved = null;
    this._confirm = null;
    this._stopLive();
    this._live = false;
    this._say(null);
    this._recheckLater();
    if (first && !this._isDirty()) {
      this._draft = blankDraft(this._lightBrightness());
    }
    this._baseline = serialise(blankDraft(this._draft.brightness));
    if (entityId) this._load();
    this._backup = null;
    if (entityId && this._els && this._els.backupBox.open) this._loadBackup();
  }

  _onLightChosen() {
    const entityId = this._els.light.value;
    if (!this._lights.some((light) => light.entityId === entityId)) return;
    writeStore(STORE_LIGHT, entityId);
    this._pickLight(entityId);
    this._render();
  }

  _state() {
    return (this._hass && this._hass.states[this._entityId]) || null;
  }

  _lightBrightness() {
    const state = this._state();
    const brightness = state && state.state === "on" ? state.attributes.brightness : null;
    return isInt(brightness) && brightness >= 1 && brightness <= 255 ? brightness : 255;
  }

  // ------------------------------------------------------------------ //
  // Talking to Home Assistant                                          //
  // ------------------------------------------------------------------ //

  _call(domain, service, data, entityId = this._entityId) {
    return this._hass.callWS({
      type: "call_service",
      domain,
      service,
      service_data: data,
      target: { entity_id: entityId },
      ...(ANSWERING.includes(service) ? { return_response: true } : {}),
    });
  }

  _loadSoon() {
    clearTimeout(this._loadTimer);
    this._loadTimer = setTimeout(() => {
      this._loadTimer = 0;
      // What a save or a delete under way changes is read when it is done.
      if (!this._busy) this._load();
    }, LOAD_DELAY);
  }

  async _load() {
    if (!this._entityId || !this._hass) return;
    if (this._loading) {
      this._loadAgain = true;
      return;
    }
    this._loading = true;
    const entityId = this._entityId;
    try {
      const answer = await this._call(this._domain, "get_patterns", {}, entityId);
      if (entityId !== this._entityId) return;
      const info = readInfo(answer && answer.response && answer.response[entityId]);
      if (!info) throw new Error("Home Assistant's answer was not a list of patterns.");
      this._info = info;
      this._loadError = null;
      this._listed();
    } catch (err) {
      if (entityId === this._entityId) this._loadError = textOf(err);
    } finally {
      this._loading = false;
      if (this._loadAgain || entityId !== this._entityId) {
        this._loadAgain = false;
        this._load();
      }
      this._render();
      this._recheckLater();
    }
  }

  /**
   * Whether what the card shows from the list can change while the light's
   * state stays as it is, so that only reading the list again shows the
   * change: a list that could not be read, or that Home Assistant cannot rely
   * on until a poll goes through, and an open pattern that a timer or the
   * rotation uses, until the Trimlight app lets go of it.
   */
  _needsRecheck() {
    if (!this._entityId || !this._reachable()) return false;
    if (this._loadError || (this._info && this._info.problem)) return true;
    const source = this._sourcePattern();
    return Boolean(source && source.inUse);
  }

  /**
   * Read the list again in a while, if the card shows something from it that
   * can change unseen (see _needsRecheck). Not while the page is hidden, and
   * not while a save or a delete is under way, which reads it when done. A
   * card that is off the page reads it when it is back (connectedCallback).
   */
  _recheckLater() {
    clearTimeout(this._recheckTimer);
    this._recheckTimer = 0;
    if (!this.isConnected || !this._needsRecheck()) return;
    this._recheckTimer = setTimeout(() => {
      this._recheckTimer = 0;
      if (document.visibilityState === "hidden" || this._busy) this._recheckLater();
      else if (this.isConnected && this._needsRecheck()) this._load();
    }, RECHECK_DELAY);
  }

  /** Bring the card in line with a list of saved patterns just read. */
  _listed() {
    const shown = this._info.shown;
    const saved = this._justSaved;
    if (saved) {
      const stored = shown.find((pattern) => nameKey(pattern.name) === saved.key);
      if (stored) {
        this._justSaved = null;
        this._source = stored.name;
        // The name as the controller has it, unless it was changed since.
        if (nameKey(this._draft.name) === saved.key) this._draft.name = stored.name;
        // Snow and lightning as the controller has them: ones that could not
        // be set leave the pattern to save again.
        this._baseline = JSON.stringify({
          name: stored.name,
          ...saved.fields,
          snow: stored.snow,
          lightning: stored.lightning,
        });
      }
    }
    if (this._source === null) return;
    const source = shown.find((pattern) => pattern.name === this._source);
    if (!source) {
      // Deleted somewhere else: what is on the card is not saved any more.
      this._source = null;
      this._baseline = serialise(blankDraft(this._draft.brightness));
    } else if (!this._busy && !this._justSaved && !this._isDirty()) {
      // Changed somewhere else, and not on the card: show it as it is now.
      const fresh = draftFrom(source, this._draft.brightness);
      if (serialise(fresh) !== this._baseline) {
        this._draft = fresh;
        this._baseline = serialise(fresh);
        this._selected = this._within(this._selected);
      }
    } else if (!this._busy && !this._justSaved && !this._info.overlaysProblem) {
      // Snow or lightning the controller has as the card does is saved, such
      // as what a save set but could not see set, so that it is not left to
      // save again. Read only from a list that has the controller's own.
      const base = JSON.parse(this._baseline);
      let caught = false;
      for (const key of ["snow", "lightning"]) {
        if (source[key] === this._draft[key] && base[key] !== source[key]) {
          base[key] = source[key];
          caught = true;
        }
      }
      if (caught) this._baseline = JSON.stringify(base);
    }
  }

  // ------------------------------------------------------------------ //
  // Working on the pattern                                             //
  // ------------------------------------------------------------------ //

  /** The dot a number stands for: one of the pattern's, or the next free one. */
  _within(at) {
    return clamp(at, 0, Math.min(this._draft.dots.length, MAX_COLORS - 1));
  }

  _isDirty() {
    return serialise(this._draft) !== this._baseline;
  }

  /** Whether anything but the snow and lightning changed since the last load or save. */
  _patternDirty() {
    const base = JSON.parse(this._baseline);
    delete base.snow;
    delete base.lightning;
    return (
      JSON.stringify(base) !== JSON.stringify({ name: this._draft.name, ...fieldsOf(this._draft) })
    );
  }

  _sourcePattern() {
    if (this._source === null || !this._info) return null;
    return this._info.shown.find((pattern) => pattern.name === this._source) || null;
  }

  /** After every change to the draft. */
  _edited() {
    // A question asked about the pattern as it was is not one about it now:
    // Replace would save over the pattern named when it was asked.
    this._confirm = null;
    if (this._message && this._message.kind !== "error") this._say(null);
    this._render();
    this._liveSoon();
  }

  _useColor(color) {
    const dots = this._draft.dots;
    const at = this._within(this._selected);
    if (at < dots.length) {
      if (dots[at].color === color) return;
      dots[at].color = color;
    } else {
      dots.push({ color, count: 1 });
      // On to the next free dot, so that tapping colors builds the pattern.
      this._selected = this._within(dots.length);
    }
    this._edited();
  }

  _onPickOpened() {
    this._pickTarget = this._within(this._selected);
    this._pickAdded = false;
    const dot = this._draft.dots[this._pickTarget];
    const start = dot && dot.color !== SKIP ? dot.color : this._kept[0] || "#FF8000";
    this._els.pick.value = start.toLowerCase();
  }

  _onPicked(done) {
    const color = readColor(this._els.pick.value);
    if (!color) return;
    const dots = this._draft.dots;
    // The dot that was selected when the picker opened takes every color
    // tried in it, however the selection has moved since.
    const at = clamp(this._pickTarget < 0 ? this._selected : this._pickTarget, 0, dots.length);
    if (at < dots.length) {
      dots[at].color = color;
    } else if (dots.length < MAX_COLORS) {
      dots.push({ color, count: 1 });
      this._pickTarget = at;
      this._pickAdded = true;
    } else {
      return;
    }
    if (done) {
      this._kept = [color, ...this._kept.filter((kept) => kept !== color)].slice(0, KEPT_COLORS);
      writeStore(STORE_COLORS, JSON.stringify(this._kept));
      if (this._pickAdded) this._selected = this._within(dots.length);
      this._pickTarget = -1;
      this._pickAdded = false;
    }
    this._edited();
  }

  _setCount(count) {
    const dot = this._draft.dots[this._selected];
    if (!dot) return;
    const next = clamp(count, 1, MAX_COUNT);
    if (dot.count === next) return;
    dot.count = next;
    this._edited();
  }

  _stepCount(step) {
    const dot = this._draft.dots[this._selected];
    // A count from the Trimlight app can be over what the actions take; the
    // first step down from there is to the most they do take.
    if (dot) this._setCount(Math.min(dot.count, MAX_COUNT + 1) + step);
    if (dot) this._els.count.value = String(dot.count);
  }

  _onSavedChosen() {
    const value = this._els.saved.value;
    const pattern = value === "" || !this._info ? null : this._info.shown[Number(value)] || null;
    if (!this._isDirty()) {
      this._open(pattern);
      return;
    }
    const name = tidyName(this._draft.name);
    this._ask(
      name ? `Discard the changes to '${name}'?` : "Discard the pattern you started?",
      "Discard",
      false,
      () => this._open(pattern)
    );
  }

  /** Put a saved pattern on the card, or a new one. */
  _open(pattern) {
    const brightness = this._lightBrightness();
    this._draft = pattern ? draftFrom(pattern, brightness) : blankDraft(brightness);
    this._baseline = serialise(this._draft);
    this._source = pattern ? pattern.name : null;
    this._justSaved = null;
    this._selected = this._within(MAX_COLORS);
    if (pattern && pattern.kind === "other") {
      this._say(
        "info",
        `Home Assistant cannot read how '${pattern.name}' is made, so it cannot` +
          " be changed here. It can be shown on the lights, and deleted."
      );
    } else {
      this._say(null);
    }
    this._render();
    this._liveSoon();
    this._recheckLater();
  }

  /**
   * The name the pattern would be saved under, and what saving it would do:
   * the saved pattern it would replace, or why it cannot be saved under it.
   */
  _naming() {
    const info = this._info;
    const patterns = info ? info.patterns : [];
    const typed = this._draft.name;
    // An effect the controller has is saved over under its name as it is,
    // which may be one Home Assistant would not give a pattern.
    let existing = patterns.find((pattern) => pattern.name === typed) || null;
    let send = typed;
    if (!existing) {
      send = tidyName(typed.replace(TYPED_APOSTROPHES, "'"));
      if (!send) return { send, problem: "Give the pattern a name to save it.", quiet: true };
      if (send.length > NAME_MAX_LENGTH) {
        return {
          send,
          problem: `A name can have up to ${NAME_MAX_LENGTH} characters; this one has ${send.length}.`,
        };
      }
      if (!NAME_CHARACTERS.test(send)) {
        return { send, problem: "Use letters, digits, spaces and apostrophes only." };
      }
      existing = patterns.find((pattern) => nameKey(pattern.name) === nameKey(send)) || null;
    }
    if (info && info.reserved.some((name) => nameKey(name) === nameKey(send))) {
      return {
        send,
        problem: `'${send}' is the effect Home Assistant keeps for its color picker. Choose another name.`,
      };
    }
    if (existing) {
      if (existing.kind !== this._draft.kind) {
        const what =
          existing.kind === "other"
            ? "an effect Home Assistant cannot read"
            : existing.kind === "builtin"
              ? "saved as a built-in animation"
              : "saved as a pattern of colors";
        return {
          send,
          problem: `'${existing.name}' is ${what}, and this cannot be saved over it. Choose another name.`,
        };
      }
      return { send, existing };
    }
    if (info && info.count >= info.max) {
      return {
        send,
        problem: `The controller holds ${info.max} patterns, which is all it takes. Delete one to save a new one.`,
      };
    }
    return { send, existing: null };
  }

  // ------------------------------------------------------------------ //
  // Showing, saving, deleting                                          //
  // ------------------------------------------------------------------ //

  /** Whether the light can be sent anything right now. */
  _reachable() {
    const state = this._state();
    return Boolean(state && state.state !== "unavailable");
  }

  /** Whether a pattern sent now has the lights brought on first. */
  _comesOnFirst() {
    const state = this._state();
    return Boolean(
      (state && state.state === "off") || (this._info && this._info.onTimer)
    );
  }

  /** Whether the lights are on. */
  _isOn() {
    const state = this._state();
    return Boolean(state && state.state === "on");
  }

  /**
   * What happened, shown by the part of the card it is about: "main" (the
   * pattern's actions), "pick" (opening a pattern), "share" or "backup".
   */
  _say(kind, text, place = "main") {
    clearTimeout(this._messageTimer);
    this._messageTimer = 0;
    this._message = kind ? { kind, text, place } : null;
    if (kind === "success") {
      this._messageTimer = setTimeout(() => {
        this._messageTimer = 0;
        this._message = null;
        this._renderStatus();
      }, MESSAGE_TIME);
    }
  }

  _ask(text, label, danger, action, place = "main") {
    // Where focus goes back to once the question is answered.
    const opener = this.shadowRoot.activeElement;
    this._confirm = { text, label, danger, action, place, opener };
    // What was said before is about something else.
    if (this._message && this._message.kind !== "error") this._say(null);
    this._render();
    this._els.confirmNo.focus();
  }

  _answer(yes) {
    const confirm = this._confirm;
    if (!confirm) return;
    const els = this._els;
    const had = this.shadowRoot.activeElement;
    this._confirm = null;
    if (yes) confirm.action();
    this._render();
    // Back where the question was asked from, or to what took its place:
    // unless focus was put somewhere else meanwhile.
    if (had && had !== els.confirmNo && had !== els.confirmYes) return;
    const opener = confirm.opener;
    const back = canFocus(opener) ? opener : opener ? this._focusInstead(opener) : null;
    if (canFocus(back)) back.focus();
  }

  /**
   * Run one thing the user asked for, with the card held meanwhile, and say
   * how it went. Returns whether it went through.
   */
  async _run(text, work, done, place = "main") {
    if (this._busy) return false;
    this._stopLive();
    this._confirm = null;
    this._busy = { text, place };
    this._say(null);
    this._render();
    let went = false;
    try {
      await work();
      went = true;
      this._say("success", done, place);
    } catch (err) {
      this._say("error", textOf(err), place);
    } finally {
      this._busy = null;
      this._liveSent = null;
      await this._load();
      this._render();
      // What was changed on the card meanwhile.
      if (this._live && this._isDirty()) this._liveSoon();
    }
    return went;
  }

  _show() {
    const source = this._sourcePattern();
    const wait = this._comesOnFirst()
      ? " The lights are brought on first, which takes ten to twenty seconds."
      : "";
    if (source && !this._isDirty()) {
      // As it is saved: the effect itself, which the light then names.
      return this._run(
        `Showing '${source.name}'.${wait}`,
        () => this._call("light", "turn_on", { effect: source.name }),
        `The lights are showing '${source.name}'.`
      );
    }
    if (draftProblem(this._draft)) return false;
    const fields = fieldsOf(this._draft);
    const later =
      this._draft.snow || this._draft.lightning
        ? " Snow and lightning start once it is saved."
        : "";
    return this._run(
      `Showing the pattern.${wait}`,
      () => this._call(this._domain, "show_pattern", fields),
      `The lights are showing the pattern. It is not saved.${later}`
    );
  }

  _onSave() {
    const naming = this._naming();
    if (naming.problem || draftProblem(this._draft)) return;
    if (naming.existing && naming.existing.name !== this._source) {
      this._ask(
        `Replace the saved pattern '${naming.existing.name}' with this one?`,
        "Replace",
        false,
        () => this._save(naming.send, naming.existing)
      );
      return;
    }
    this._save(naming.send, naming.existing);
  }

  /**
   * Save the pattern under a name, over the saved pattern of that name if
   * there is one, and give it the snow and lightning on the card. When those
   * are all that changed on a saved pattern, the pattern is not saved again.
   */
  _save(name, existing) {
    const draft = this._draft;
    const fields = fieldsOf(draft);
    const had = existing || { snow: false, lightning: false };
    const overlays = {};
    if (draft.snow !== had.snow) overlays.snow = draft.snow;
    if (draft.lightning !== had.lightning) overlays.lightning = draft.lightning;
    const setOverlays = Object.keys(overlays).length > 0;
    const savePattern = !(existing && existing.name === this._source && !this._patternDirty());
    const target = savePattern ? name : existing.name;
    if (!savePattern && !setOverlays) {
      // Nothing to send: the controller's list has the snow and lightning on
      // the card already, such as ones a save set but could not see set.
      const unsure = this._info && this._info.overlaysProblem;
      if (unsure) {
        this._say("error", unsure);
      } else {
        this._baseline = JSON.stringify({
          ...JSON.parse(this._baseline),
          snow: had.snow,
          lightning: had.lightning,
        });
        this._say("info", `'${target}' is saved like this already.`);
      }
      this._render();
      return Promise.resolve(false);
    }
    // The baseline once the snow and lightning alone are saved.
    const after = JSON.stringify({ ...JSON.parse(this._baseline), ...overlays });
    const wait = this._comesOnFirst()
      ? " The lights are brought on first, which takes ten to twenty seconds."
      : "";
    const more = setOverlays
      ? " Then its snow and lightning are set, which takes ten to twenty seconds more."
      : "";
    return this._run(
      savePattern
        ? `Saving '${name}'.${wait}${more}`
        : `Saving the snow and lightning of '${target}'.${wait} This takes ten to twenty seconds.`,
      async () => {
        if (savePattern) {
          await this._call(this._domain, "save_pattern", { name, ...fields });
          this._justSaved = { key: nameKey(name), fields };
        } else if (!this._isOn()) {
          // The controller takes snow and lightning only while it is on.
          await this._call("light", "turn_on", { effect: target });
        }
        if (setOverlays) {
          await this._call(this._domain, "set_overlays", { name: target, ...overlays });
          // Shown again, so that what changed plays from now on.
          await this._call("light", "turn_on", { effect: target });
          if (!savePattern && this._source === target) this._baseline = after;
        }
      },
      savePattern
        ? `Saved '${name}'. It is one of the light's effects now, and the lights are showing it.`
        : `Saved the snow and lightning of '${target}'. The lights are showing it.`
    );
  }

  _onDelete() {
    const source = this._sourcePattern();
    if (!source) return;
    const too = source.snow || source.lightning ? " Its snow and lightning go with it." : "";
    this._ask(
      `Delete '${source.name}' from the controller?${too} It cannot be brought back.`,
      "Delete",
      true,
      () => this._delete(source)
    );
  }

  async _delete(pattern) {
    const name = pattern.name;
    const state = this._state();
    // The controller is not sent a delete for the effect it is showing. The
    // lights are first shown the same pattern as one that is not saved, so
    // they look as they did, and the effect is then free to go.
    const stand = state && state.attributes.effect === name ? fieldsOfSaved(pattern) : null;
    // Snow and lightning keep an effect from being deleted: they are turned
    // off first.
    const off = {};
    if (pattern.snow) off.snow = false;
    if (pattern.lightning) off.lightning = false;
    const offFirst = Object.keys(off).length > 0;
    const went = await this._run(
      `Deleting '${name}'.` +
        (offFirst ? " Its snow and lightning are turned off first." : "") +
        " Home Assistant waits to see it gone from the controller, which takes" +
        (offFirst ? " ten to twenty seconds for each." : " ten to twenty seconds."),
      async () => {
        if (offFirst) await this._call(this._domain, "set_overlays", { name, ...off });
        if (stand) await this._call(this._domain, "show_pattern", stand);
        await this._call(this._domain, "delete_pattern", { name });
      },
      `Deleted '${name}'.`
    );
    if (went && this._source === null && tidyName(this._draft.name) === tidyName(name)) {
      this._open(null);
      this._say("success", `Deleted '${name}'.`);
      this._render();
    }
  }

  // ------------------------------------------------------------------ //
  // Sharing, the gallery, and patterns others shared                   //
  // ------------------------------------------------------------------ //

  _togglePanel(which) {
    if (which === "share") {
      this._sharing = !this._sharing;
    } else {
      // One of the two at a time: both are for opening a pattern.
      const open = which === "gallery" ? !this._galleryOpen : !this._importOpen;
      this._galleryOpen = which === "gallery" && open;
      this._importOpen = which === "import" && open;
      this._importProblem = null;
      if (this._galleryOpen && !this._gallery.entries) this._loadGallery();
    }
    this._render();
    if (which === "import" && this._importOpen) this._els.importCode.focus();
  }

  async _loadGallery() {
    const gallery = this._gallery;
    if (gallery.loading) return;
    gallery.loading = true;
    // Read again after it failed: Try again stays, held, until it is read.
    gallery.retrying = Boolean(gallery.error);
    gallery.error = null;
    this._keepFocus(() => this._renderPanels());
    try {
      gallery.entries = await readGallery();
    } catch (err) {
      // A network error says nothing more than that it failed.
      const why = err instanceof TypeError ? "." : `: ${textOf(err)}`;
      gallery.error =
        `The gallery could not be read from GitHub${why}` +
        " Check the connection and try again, or see it on GitHub.";
    } finally {
      gallery.loading = false;
      gallery.retrying = false;
      this._keepFocus(() => this._renderPanels());
    }
  }

  /** Open a pattern someone shared as one that is not saved yet. */
  _openShared(pattern, from) {
    if (this._busy) return;
    const go = () => {
      const brightness = this._lightBrightness();
      this._draft = draftFrom(pattern, brightness);
      this._baseline = serialise(blankDraft(brightness));
      this._source = null;
      this._justSaved = null;
      this._selected = this._within(MAX_COLORS);
      this._galleryOpen = false;
      this._importOpen = false;
      if (from === "the code") this._els.importCode.value = "";
      const what = pattern.name ? `'${pattern.name}'` : "the pattern";
      this._say(
        "info",
        `Opened ${what} from ${from}. It is not saved yet: try it with Show on` +
          " lights, and Save it to keep it.",
        "pick"
      );
      this._render();
      this._liveSoon();
      this._recheckLater();
    };
    if (!this._isDirty()) {
      go();
      return;
    }
    const name = tidyName(this._draft.name);
    this._ask(
      name ? `Discard the changes to '${name}'?` : "Discard the pattern you started?",
      "Discard",
      false,
      go,
      "pick"
    );
  }

  _onImport() {
    const read = readCode(this._els.importCode.value);
    this._importProblem = read.problem || null;
    if (read.pattern) this._openShared(read.pattern, "the code");
    else this._renderPanels();
  }

  async _copyCode() {
    const area = this._els.shareCode;
    const code = area.value;
    if (!code) return;
    let copied = false;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(code);
        copied = true;
      }
    } catch (_err) {
      copied = false;
    }
    if (!copied) {
      // Over plain http, the browser keeps the clipboard from scripts.
      area.focus();
      area.select();
      try {
        copied = document.execCommand("copy");
      } catch (_err) {
        copied = false;
      }
    }
    this._say(
      copied ? "success" : "info",
      copied ? "Copied the pattern code." : "The code is selected: copy it from there.",
      "share"
    );
    this._render();
  }

  /** The name a pattern goes into the gallery under, or why it cannot. */
  _galleryName() {
    const draft = this._draft;
    if (draftProblem(draft)) return { problem: "" };
    if (draft.kind !== "custom") {
      return { problem: "The gallery takes patterns of colors, not built-in animations." };
    }
    const name = tidyName(draft.name.replace(TYPED_APOSTROPHES, "'"));
    if (!name) return { problem: "Name the pattern to add it to the gallery." };
    if (name.length > NAME_MAX_LENGTH || !NAME_CHARACTERS.test(name)) {
      return {
        problem:
          `To add it to the gallery, give it a name of up to ${NAME_MAX_LENGTH}` +
          " letters, digits, spaces and apostrophes.",
      };
    }
    return { name };
  }

  _toGallery() {
    const { name } = this._galleryName();
    if (!name) return;
    const params = new URLSearchParams({
      template: SHARE_TEMPLATE,
      title: `Pattern: ${name}`,
      code: shareCode(this._draft),
    });
    window.open(`${SHARE_FORM}?${params}`, "_blank", "noopener,noreferrer");
    this._say(
      "info",
      "GitHub opens in a new tab with the form filled in: choose an occasion," +
        " add a line about the pattern if you like, and submit it.",
      "share"
    );
    this._render();
  }

  // ------------------------------------------------------------------ //
  // The backup                                                         //
  // ------------------------------------------------------------------ //

  _backupFor(entityId) {
    return this._backup && this._backup.entityId === entityId ? this._backup : null;
  }

  async _loadBackup() {
    const entityId = this._entityId;
    if (!entityId || !this._hass) return;
    this._backupRead += 1;
    const read = this._backupRead;
    // Read again after it failed: Try again stays, held, until it is read.
    const was = this._backupFor(entityId);
    this._backup = { entityId, loading: true, retrying: Boolean(was && was.error) };
    this._keepFocus(() => this._renderBackup());
    let backup;
    try {
      const answer = await this._call(this._domain, "get_backup", {}, entityId);
      const raw = answer && answer.response && answer.response[entityId];
      if (!raw || typeof raw !== "object") {
        throw new Error("Home Assistant's answer was not a backup.");
      }
      backup = {
        entityId,
        backedUp: raw.backed_up === true,
        time: typeof raw.time === "string" && raw.time ? raw.time : null,
        label: typeof raw.label === "string" && raw.label ? raw.label : null,
      };
    } catch (err) {
      backup = { entityId, error: textOf(err) };
    }
    if (read !== this._backupRead || entityId !== this._entityId) return;
    this._backup = backup;
    this._keepFocus(() => this._renderBackup());
  }

  /** When a backup was made, written the way the user reads times, or "". */
  _when(backup) {
    const date = backup.time ? new Date(backup.time) : null;
    if (date && !Number.isNaN(date.getTime())) {
      const hass = this._hass;
      const locale = hass && hass.locale;
      const options = { dateStyle: "medium", timeStyle: "short" };
      // The user's profile can have times shown in the server's zone.
      if (locale && locale.time_zone === "server" && hass.config && hass.config.time_zone) {
        options.timeZone = hass.config.time_zone;
      }
      try {
        return date.toLocaleString((locale && locale.language) || undefined, options);
      } catch (_err) {
        return date.toLocaleString();
      }
    }
    return backup.label || "";
  }

  _onBackup() {
    const backup = this._backupFor(this._entityId);
    const go = async () => {
      await this._run(
        "Backing up the controller. This takes a few seconds.",
        () => this._call(this._domain, "create_backup", {}),
        "Backed up the controller.",
        "backup"
      );
      this._loadBackup();
    };
    // Made without asking only when the cloud is known to hold none: it
    // keeps one, and a new one takes the place of the one it has.
    if (backup && !backup.loading && !backup.error && !backup.backedUp) {
      go();
      return;
    }
    const when = backup && backup.backedUp ? this._when(backup) : "";
    this._ask(
      backup && backup.backedUp
        ? `Replace the backup${when ? ` from ${when}` : ""} with a new one? The cloud keeps only one.`
        : "The cloud may already hold a backup of this controller, and a new one" +
            " replaces it. Back up now?",
      "Back up",
      false,
      go,
      "backup"
    );
  }

  _onRestore() {
    const backup = this._backupFor(this._entityId);
    if (!backup || !backup.backedUp) return;
    const when = this._when(backup);
    this._ask(
      `Restore the backup${when ? ` from ${when}` : ""}? The controller goes back` +
        " the way it was then, and patterns saved since are lost.",
      "Restore",
      true,
      () =>
        this._run(
          "Restoring the backup. Home Assistant then reads the controller's" +
            " patterns again, which takes ten to twenty seconds.",
          () => this._call(this._domain, "restore_backup", {}),
          "Restored the backup.",
          "backup"
        ),
      "backup"
    );
  }

  // ------------------------------------------------------------------ //
  // Changes shown on the lights as they are made                       //
  // ------------------------------------------------------------------ //

  _onLiveToggled() {
    this._live = this._els.live.checked;
    this._liveSent = null;
    this._stopLive();
    if (this._live) this._sendLive();
    this._render();
  }

  _stopLive() {
    clearTimeout(this._liveTimer);
    this._liveTimer = 0;
    this._liveQueued = false;
  }

  _liveSoon() {
    clearTimeout(this._liveTimer);
    this._liveTimer = 0;
    if (!this._live) return;
    this._liveTimer = setTimeout(() => {
      this._liveTimer = 0;
      this._sendLive();
    }, LIVE_DELAY);
  }

  async _sendLive() {
    if (!this._live || this._busy) return;
    if (this._liveRunning) {
      // One at a time: the newest change goes out when this one is through.
      this._liveQueued = true;
      return;
    }
    if (!this._reachable() || draftProblem(this._draft)) return;
    const fields = fieldsOf(this._draft);
    const sent = JSON.stringify(fields);
    if (sent === this._liveSent) return;
    this._liveRunning = true;
    this._renderStatus();
    const entityId = this._entityId;
    try {
      await this._call(this._domain, "show_pattern", fields, entityId);
      if (entityId === this._entityId) this._liveSent = sent;
    } catch (err) {
      if (entityId === this._entityId) {
        this._live = false;
        this._liveQueued = false;
        this._say("error", `Changes are no longer shown on the lights: ${textOf(err)}`);
      }
    } finally {
      this._liveRunning = false;
      if (this._liveQueued) {
        this._liveQueued = false;
        this._liveSoon();
      }
      this._render();
    }
  }

  // ------------------------------------------------------------------ //
  // Drawing                                                            //
  // ------------------------------------------------------------------ //

  _render() {
    if (this._els && this._hass) this._keepFocus(() => this._draw());
  }

  /**
   * Draw the card, or part of it, and give focus a place near where it was
   * if the control that had it is hidden, disabled or made again: focus that
   * drops to the page leaves a keyboard user at its top.
   */
  _keepFocus(draw) {
    const had = this.shadowRoot.activeElement;
    const could = canFocus(had);
    draw();
    if (could && !canFocus(had)) {
      const next = this._focusInstead(had);
      if (canFocus(next)) next.focus();
    }
  }

  /** Where focus goes from a control that can no longer have it, or null. */
  _focusInstead(had) {
    const els = this._els;
    const first = (...elements) => elements.find(canFocus) || null;
    // A question that is open has it.
    if (this._confirm) return els.confirmNo;
    // Once one is answered, _answer puts it back where it was asked from.
    if (had === els.confirmNo || had === els.confirmYes) return null;
    if (had.classList.contains("swatch")) {
      // The colors of one's own are made again when they change.
      const same = [...els.presets.children, ...els.own.children].find(
        (button) => button.dataset.color === had.dataset.color
      );
      return first(same, els.pick);
    }
    if (els.stepper.contains(had) || els.tools.contains(had)) {
      // The dot that is selected now, after the last one was removed.
      return first(els.dots.children[this._selected]);
    }
    if (els.gallery.contains(had)) {
      // The gallery closes once a pattern is opened from it.
      if (els.gallery.hidden) return first(els.name);
      return first(
        els.occasion,
        els.galleryList.querySelector("button"),
        els.galleryPage,
        els.galleryToggle
      );
    }
    if (els.importPanel.contains(had)) return first(els.name);
    if (els.backupBox.contains(had)) return first(els.backup, els.restore, els.backupSummary);
    // Delete, once the pattern is gone.
    if (els.actions.contains(had)) return first(els.saved, els.name);
    if (els.custom.contains(had) || els.builtin.contains(had)) {
      return first(els.kinds.querySelector('[aria-pressed="true"]'));
    }
    return null;
  }

  _draw() {
    const els = this._els;
    if (!els || !this._hass) return;
    const config = this._config;
    els.title.textContent = config.title || "Pattern designer";
    const choose = !config.entity && this._lights.length > 1;
    els.light.hidden = !choose;
    els.lightName.hidden = choose || !this._entityId;
    if (choose) {
      setOptions(els.light, this._lights.map(({ entityId, name }) => [entityId, name]));
      setValue(els.light, this._entityId);
      els.light.disabled = Boolean(this._busy);
    } else {
      const light = this._lights.find(({ entityId }) => entityId === this._entityId);
      els.lightName.textContent = light ? light.name : "";
    }

    let nothing = null;
    if (!this._domains.length) {
      nothing =
        "The Trimlight Edge integration is not set up, or it is a version from" +
        " before the pattern designer.";
    } else if (config.entity && !this._entityId) {
      nothing = `${config.entity} is not a Trimlight light.`;
    } else if (!this._entityId) {
      nothing = "No Trimlight lights found.";
    }
    els.empty.hidden = !nothing;
    els.empty.textContent = nothing || "";
    els.body.hidden = Boolean(nothing);
    if (nothing) return;

    this._renderNotes();
    this._renderSaved();
    this._renderDraft();
    this._renderActions();
    this._renderPanels();
    this._renderBackup();
    this._renderStatus();
  }

  _renderNotes() {
    const notes = [];
    const info = this._info;
    if (!this._reachable()) {
      notes.push([
        "warning",
        "The controller is offline, or Trimlight's cloud cannot be reached." +
          " Nothing can be shown or saved until it is back.",
      ]);
    } else {
      if (this._loadError && !info) {
        notes.push([
          "warning",
          `The patterns saved on the controller could not be read: ${this._loadError}`,
        ]);
      }
      if (info && info.problem) {
        notes.push([
          "warning",
          `${info.problem} Patterns can be shown meanwhile, but not saved or deleted.`,
        ]);
      }
      if (info && info.onTimer) {
        notes.push([
          "info",
          "These lights are on their Trimlight timer. Showing or saving a" +
            " pattern from here takes the controller off its timer, until" +
            " Timer is selected again in the Trimlight app.",
        ]);
      }
    }
    const key = JSON.stringify(notes);
    const box = this._els.notes;
    if (box.dataset.notes === key) return;
    box.dataset.notes = key;
    box.replaceChildren(
      ...notes.map(([kind, text]) => {
        const note = document.createElement("div");
        note.className = `note ${kind}`;
        note.textContent = text;
        return note;
      })
    );
  }

  _renderSaved() {
    const els = this._els;
    const info = this._info;
    const shown = info ? info.shown : [];
    setOptions(els.saved, [
      ["", "New pattern"],
      ...shown.map((pattern, at) => [String(at), pattern.name]),
    ]);
    // While a question about leaving the pattern is open, the choice stands.
    if (!this._confirm) {
      const at = shown.findIndex((pattern) => pattern.name === this._source);
      setValue(els.saved, at < 0 ? "" : at);
    }
    els.saved.disabled = Boolean(this._busy || this._confirm) || !info;
    els.savedCount.textContent = info ? `${info.count} of ${info.max} saved` : "";
  }

  _renderDraft() {
    const els = this._els;
    const draft = this._draft;
    const dots = draft.dots;
    const custom = draft.kind === "custom";

    setValue(els.name, draft.name);
    const naming = this._naming();
    let nameHint = "";
    if (naming.problem) nameHint = naming.quiet ? "" : naming.problem;
    else if (naming.existing && naming.existing.name !== this._source) {
      nameHint = `Saving replaces the saved pattern '${naming.existing.name}'.`;
    } else if (!naming.existing && this._source !== null) {
      nameHint = `Saving under this name makes a new pattern; '${this._source}' stays as it is.`;
    }
    setText(els.nameHint, nameHint);
    els.nameHint.classList.toggle("bad", Boolean(naming.problem));
    markInvalid(els.name, Boolean(naming.problem) && !naming.quiet);

    for (const button of els.kinds.children) {
      button.setAttribute("aria-pressed", String(button.dataset.kind === draft.kind));
    }
    els.custom.hidden = !custom;
    els.builtin.hidden = custom;

    // The palette, with the color of the selected dot marked.
    const at = this._within(this._selected);
    this._selected = at;
    const selected = dots[at] || null;
    const presets = PRESETS.map(([color]) => color);
    const own = [...this._kept];
    for (const dot of dots) {
      if (!presets.includes(dot.color) && !own.includes(dot.color)) own.push(dot.color);
    }
    own.length = Math.min(own.length, SHOWN_COLORS);
    const ownKey = own.join(" ");
    if (els.own.dataset.colors !== ownKey) {
      els.own.dataset.colors = ownKey;
      els.own.replaceChildren(...own.map((color) => swatch(color, color)));
    }
    for (const button of [...els.presets.children, ...els.own.children]) {
      button.classList.toggle("current", Boolean(selected) && button.dataset.color === selected.color);
    }

    // The dots.
    let bulbs = 0;
    for (let index = 0; index < MAX_COLORS; index += 1) {
      const button = els.dots.children[index];
      const dot = dots[index];
      const skip = Boolean(dot) && dot.color === SKIP;
      button.className =
        "dot" +
        (dot ? "" : index === dots.length ? " next" : " empty") +
        (skip ? " skip" : "") +
        (dot && dot.count > MAX_COUNT ? " over" : "") +
        (index === at ? " selected" : "");
      button.textContent = dot ? String(dot.count) : index === dots.length ? "+" : "";
      button.style.backgroundColor = dot && !skip ? dot.color : "";
      button.style.color = dot && !skip ? inkOn(dot.color) : "";
      button.setAttribute("aria-pressed", String(index === at));
      button.setAttribute(
        "aria-label",
        dot
          ? `Dot ${index + 1}: ${dot.count} ${dot.count === 1 ? "bulb" : "bulbs"}, ` +
              (skip ? "skipped" : dot.color)
          : `Dot ${index + 1}: empty`
      );
      if (dot) bulbs += dot.count;
    }
    els.summary.textContent = dots.length
      ? `${dots.length} of ${MAX_COLORS} dots \u00b7 ${bulbs} ${bulbs === 1 ? "bulb" : "bulbs"}, then it repeats`
      : "";

    // The row under the dots: the selected one's bulbs, or what to do next.
    els.editorTip.hidden = Boolean(selected);
    els.editorWhich.hidden = !selected;
    els.stepper.hidden = !selected;
    els.tools.hidden = !selected;
    if (selected) {
      els.editorWhich.textContent = `Dot ${at + 1}`;
      if (this.shadowRoot.activeElement !== els.count) setValue(els.count, selected.count);
      hold(els.fewer, selected.count <= 1);
      hold(els.more, selected.count >= MAX_COUNT);
      hold(els.insert, dots.length >= MAX_COLORS);
      markInvalid(els.count, selected.count > MAX_COUNT);
    } else {
      els.editorTip.textContent = dots.length
        ? `Tap a color to add it as dot ${at + 1}, or tap a dot to change it.`
        : "Tap a color to start the pattern.";
    }
    const problem = custom && dots.length ? draftProblem(draft) : null;
    els.patternHint.textContent = problem || "";

    this._renderStrip(dots);

    setValue(els.mode, draft.mode);
    const thin =
      COMET_AND_WAVE.includes(draft.mode) &&
      dots.some((dot) => dot.color !== SKIP && dot.count <= COMET_AND_WAVE_MIN);
    els.modeHint.textContent = thin
      ? `Trimlight's guide: comet and wave need more than ${COMET_AND_WAVE_MIN} bulbs of each color to run.`
      : "";
    setValue(els.builtinMode, draft.builtin);
    setValue(els.pixelLen, draft.pixelLen);
    els.pixelLenOut.textContent = String(draft.pixelLen);
    els.reverse.checked = draft.reverse;
    setValue(els.brightness, draft.brightness);
    els.brightnessOut.textContent = percent(draft.brightness);
    setValue(els.speed, draft.speed);
    els.speedOut.textContent = percent(draft.speed);

    els.snow.checked = draft.snow;
    els.lightning.checked = draft.lightning;
    const info = this._info;
    let overlayHint = "The controller plays them over the pattern whenever it shows it.";
    if (info && info.overlaysProblem) overlayHint = info.overlaysProblem;
    else if ((draft.snow || draft.lightning) && (this._source === null || this._isDirty())) {
      overlayHint += " They start once the pattern is saved.";
    }
    els.overlayHint.textContent = overlayHint;
  }

  /** The pattern as it lies along the strip: its colors, repeated. */
  _renderStrip(dots) {
    const strip = this._els.strip;
    const key = dots.map((dot) => `${dot.color}*${dot.count}`).join(" ");
    if (strip.dataset.pattern === key) return;
    strip.dataset.pattern = key;
    this._els.track.hidden = !dots.length;
    fillStrip(strip, dots);
  }

  _renderActions() {
    const els = this._els;
    const info = this._info;
    const state = this._state();
    const source = this._sourcePattern();
    const dirty = this._isDirty();
    const problem = draftProblem(this._draft);
    const naming = this._naming();
    const asking = this._confirm;
    const ready = this._reachable() && !this._busy;
    const on = Boolean(state && state.state === "on");
    const changeable = Boolean(info && !info.problem);

    els.actions.hidden = Boolean(asking) && asking.place === "main";
    els.backupActions.hidden = Boolean(asking) && asking.place === "backup";
    els.confirm.hidden = !asking;
    if (asking) {
      els.confirmText.textContent = asking.text;
      els.confirmYes.textContent = asking.label;
      els.confirmYes.classList.toggle("danger", asking.danger);
      // Read with the question, which each of its buttons is described by.
      els.confirm.setAttribute("aria-label", asking.label);
    }
    els.live.checked = this._live;
    els.live.disabled = !this._reachable();
    hold(els.show, !ready || !((source && !dirty) || !problem));
    const saveHeld =
      !ready || !changeable || Boolean(problem) || Boolean(naming.problem) ||
      Boolean(source && !dirty);
    hold(els.save, saveHeld);
    // Why Save is held, for a screen reader to say on it. While the card is
    // busy, the status line says what it is doing.
    let saveWhy = "";
    if (saveHeld && !this._busy) {
      if (!this._reachable()) saveWhy = "Nothing can be saved while the controller is offline.";
      else if (!info) saveWhy = "The patterns saved on the controller have not been read.";
      else if (info.problem) saveWhy = info.problem;
      else if (problem) saveWhy = problem;
      else if (naming.problem) saveWhy = naming.problem;
      else saveWhy = "Nothing has changed since it was saved.";
    }
    setText(els.saveWhy, saveWhy);
    els.delete.hidden = !source;
    hold(els.delete, !ready || !changeable || !on || Boolean(source && source.inUse));

    const hints = [];
    if (source && source.inUse) {
      hints.push(
        `'${source.name}' cannot be deleted while a timer or the rotation of` +
          " patterns on the controller uses it. Take it out of there in the" +
          " Trimlight app first."
      );
    } else if (source && state && state.state === "off") {
      hints.push("To delete a pattern, turn the lights on first.");
    }
    if (state && state.state === "off") {
      hints.push(
        "The lights are off. Showing or saving a pattern turns them on first," +
          " which takes ten to twenty seconds."
      );
    }
    els.hint.textContent = hints.join(" ");
  }

  /** The gallery, the code to open, and the panel for sharing the pattern. */
  _renderPanels() {
    const els = this._els;
    if (!els) return;
    els.galleryToggle.setAttribute("aria-expanded", String(this._galleryOpen));
    els.importToggle.setAttribute("aria-expanded", String(this._importOpen));
    els.gallery.hidden = !this._galleryOpen;
    els.importPanel.hidden = !this._importOpen;
    setText(els.importHint, this._importProblem || "");
    markInvalid(els.importCode, Boolean(this._importProblem));
    hold(els.importOpen, Boolean(this._busy));
    if (this._galleryOpen) this._renderGallery();

    els.shareToggle.setAttribute("aria-expanded", String(this._sharing));
    els.share.hidden = !this._sharing;
    if (!this._sharing) return;
    const problem = draftProblem(this._draft);
    const code = problem ? "" : shareCode(this._draft);
    if (els.shareCode.value !== code) els.shareCode.value = code;
    els.shareCode.hidden = !code;
    els.copy.disabled = !code;
    els.shareHint.textContent = problem
      ? `There is nothing to share yet. ${problem}`
      : "Anyone can open the pattern from this code in their own pattern designer." +
        " Send it, or post it.";
    const gallery = this._galleryName();
    els.toGallery.disabled = !gallery.name;
    els.toGalleryHint.textContent = gallery.name
      ? "Opens a form on GitHub with the code filled in. It takes a free GitHub account."
      : gallery.problem;
  }

  _renderGallery() {
    const els = this._els;
    const gallery = this._gallery;
    const entries = gallery.entries || [];
    // In the gallery's own order, which goes through the year.
    const occasions = [...new Set(entries.map((entry) => entry.occasion))];
    if (gallery.occasion && !occasions.includes(gallery.occasion)) gallery.occasion = "";
    setOptions(els.occasion, [
      ["", "All occasions"],
      ...occasions.map((occasion) => [occasion, occasion]),
    ]);
    setValue(els.occasion, gallery.occasion);
    els.occasion.hidden = !entries.length;
    // Try again stays, held, while it is read again, so that focus on it stays.
    els.galleryRetry.hidden = !gallery.error && !gallery.retrying;
    hold(els.galleryRetry, gallery.loading);
    let hint = "";
    if (gallery.loading) hint = "Reading the gallery from GitHub\u2026";
    else if (gallery.error) hint = gallery.error;
    else if (gallery.entries && !entries.length) {
      hint = "Nothing has been shared yet. Be the first: Share, under the pattern.";
    }
    els.galleryHint.textContent = hint;

    const drawn = this._galleryDrawn;
    if (!drawn || drawn.entries !== gallery.entries || drawn.occasion !== gallery.occasion) {
      this._galleryDrawn = { entries: gallery.entries, occasion: gallery.occasion };
      const items = [];
      entries.forEach((entry, at) => {
        if (gallery.occasion && entry.occasion !== gallery.occasion) return;
        items.push(this._galleryItem(entry, at));
      });
      els.galleryList.replaceChildren(...items);
    }
    for (const button of els.galleryList.querySelectorAll("button")) {
      hold(button, Boolean(this._busy));
    }
  }

  /** One pattern of the gallery. Its text goes in as text. */
  _galleryItem(entry, at) {
    const pattern = entry.pattern;
    const make = (tag, className, text) => {
      const element = document.createElement(tag);
      if (className) element.className = className;
      if (text) element.textContent = text;
      return element;
    };
    const item = make("div", "item");
    const about = make("div");
    const meta = [entry.occasion, MODES[pattern.mode || 0]];
    if (pattern.snow) meta.push("snow");
    if (pattern.lightning) meta.push("lightning");
    about.append(
      make("div", "item-name", pattern.name),
      make(
        "div",
        "item-meta",
        meta.join(" \u00b7 ") + (entry.author ? ` \u00b7 by ${entry.author}` : "")
      )
    );
    if (entry.description) about.append(make("div", "item-desc", entry.description));
    const open = make("button", "btn small", "Open");
    open.type = "button";
    open.dataset.entry = String(at);
    open.setAttribute("aria-label", `Open ${pattern.name}`);
    const track = make("div", "track");
    track.setAttribute("aria-hidden", "true");
    const strip = make("div", "strip");
    fillStrip(
      strip,
      pattern.colors.map((color, index) => ({ color, count: pattern.counts[index] }))
    );
    track.append(strip);
    item.append(about, open, track);
    return item;
  }

  _renderBackup() {
    const els = this._els;
    if (!els) return;
    const backup = this._backupFor(this._entityId);
    let text = "";
    if (backup && backup.loading) text = "Reading the backup\u2026";
    else if (backup && backup.error) text = `The backup could not be read: ${backup.error}`;
    else if (backup && !backup.backedUp) text = "There is no backup of this controller yet.";
    else if (backup) {
      const when = this._when(backup);
      text = when ? `Last backed up ${when}.` : "Backed up. The cloud does not say when.";
    }
    els.backupState.textContent = text;
    const on = this._isOn();
    const ready = this._reachable() && !this._busy && on;
    hold(els.backup, !ready || Boolean(backup && backup.loading));
    hold(els.restore, !ready || !(backup && backup.backedUp));
    // Try again after a read that failed, held while it is read again.
    els.backupRetry.hidden = !(backup && (backup.error || (backup.loading && backup.retrying)));
    hold(els.backupRetry, Boolean(backup && backup.loading));
    els.backupHint.textContent =
      this._reachable() && !on
        ? "Turn the lights on to back up or restore: the controller takes neither while it is off."
        : "";
  }

  _renderStatus() {
    const els = this._els;
    if (!els) return;
    const busy =
      this._busy || (this._liveRunning ? { text: "Showing the change on the lights." } : null);
    // The question and the status line go by the part of the card they are
    // about, and back under the pattern's actions when there is neither. A
    // message about another part waits while a question is open.
    const confirm = this._confirm;
    const place =
      (confirm && confirm.place) ||
      (this._busy && this._busy.place) ||
      (this._message && this._message.place) ||
      "main";
    const message = busy || !this._message || this._message.place !== place ? null : this._message;
    const spot = this.shadowRoot.querySelector(`.spot[data-place="${place}"]`);
    if (spot && els.feedback.parentNode !== spot) spot.append(els.feedback);
    els.spinner.hidden = !busy;
    els.status.className =
      `status${message ? ` ${message.kind}` : ""}` + (busy || message ? "" : " idle");
    els.statusText.textContent = busy ? busy.text : message ? message.text : "";
  }
}

function defineCard() {
  if (!customElements.get(CARD_TAG)) {
    customElements.define(CARD_TAG, TrimlightPatternDesigner);
  }
}

// Home Assistant loads this file next to its own, and while it starts it puts
// a registry of its own in the place of the browser's (a stand-in for scoped
// registries). A card defined before that is one the dashboard cannot find:
// "Custom element doesn't exist". So on Home Assistant's page the card is
// defined once Home Assistant's own root element is, by which time the
// registry in place is the one the dashboard asks.
if (document.querySelector("home-assistant") && !customElements.get("home-assistant")) {
  customElements.whenDefined("home-assistant").then(defineCard);
} else {
  defineCard();
}

window.customCards = window.customCards || [];
if (!window.customCards.some((card) => card.type === CARD_TAG)) {
  window.customCards.push({
    type: CARD_TAG,
    name: CARD_NAME,
    description:
      "Design patterns for Trimlight Edge lights: colors, bulbs for each, an" +
      " animation, brightness, speed, snow and lightning. Save them, share them," +
      " and open patterns others have shared.",
    preview: false,
    documentationURL: "https://github.com/Michael-Civitillo/trimlight-edge-ha#-pattern-designer",
  });
}
