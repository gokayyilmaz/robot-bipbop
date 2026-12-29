import { initializeApp } from "https://www.gstatic.com/firebasejs/10.14.1/firebase-app.js";
import {
  getDatabase,
  ref,
  get,
  set,
  push,
  remove,
  onValue,
  update,
} from "https://www.gstatic.com/firebasejs/10.14.1/firebase-database.js";
import { firebaseConfig } from "./config.js";

const PIN_STORAGE_KEY = "bipbop_pin";
const CATEGORIES = ["Tümü", "Selamlaşma", "Oyun & Eğlence", "Sınıf", "Vedalaşma"];

const app = initializeApp(firebaseConfig);
const db = getDatabase(app);

let pinHash = null;
let currentPresets = {};
let activeCategory = "Tümü";
let editMode = false;
let lastStatus = null;
let statusCheckTimer = null;
let unsubs = [];

const $ = (id) => document.getElementById(id);

const els = {
  pinScreen: $("pin-screen"),
  pinForm: $("pin-form"),
  pinInput: $("pin-input"),
  pinError: $("pin-error"),
  pinSubmit: $("pin-submit"),
  app: $("app"),
  piPill: $("pi-status-pill"),
  btPill: $("bt-status-pill"),
  sleepingPill: $("sleeping-pill"),
  speakingPill: $("speaking-pill"),
  alertBanner: $("alert-banner"),
  speakingIcon: $("speaking-icon"),
  volSlider: $("volume-slider"),
  volLabel: $("vol-label"),
  stopBtn: $("stop-btn"),
  btReconnectBtn: $("bt-reconnect-btn"),
  logoutBtn: $("logout-btn"),
  speakForm: $("speak-form"),
  speakInput: $("speak-input"),
  toggleRobot: $("toggle-robot"),
  toggleBeep: $("toggle-beep"),
  categoryTabs: $("category-tabs"),
  presetGrid: $("preset-grid"),
  editPresetsBtn: $("edit-presets-btn"),
  addPresetBtn: $("add-preset-btn"),
  addModal: $("add-modal"),
  modalClose: $("modal-close"),
  modalCancel: $("modal-cancel"),
  addPresetForm: $("add-preset-form"),
  newLabel: $("new-label"),
  newText: $("new-text"),
  newEmoji: $("new-emoji"),
  newCategory: $("new-category"),
  newExpression: $("new-expression"),
  toast: $("toast"),
};

let toastTimer = null;
function showToast(msg) {
  els.toast.textContent = msg;
  els.toast.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => els.toast.classList.add("hidden"), 2000);
}

async function sha256Hex(str) {
  const data = new TextEncoder().encode(str);
  const digest = await crypto.subtle.digest("SHA-256", data);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

function makeCmdId() {
  return `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

async function sendCommand(payload) {
  if (!pinHash) return;
  const cmdRef = ref(db, `bots/${pinHash}/command`);
  await set(cmdRef, {
    id: makeCmdId(),
    ts: Date.now(),
    ...payload,
  });
}

function renderStatus() {
  const now = Date.now();
  const s = lastStatus;
  // Pi sends heartbeat every 5s; mark offline quickly if silent for >12s
  const fresh = s && s.online === true && now - (s.updated_at || 0) < 12000;

  if (fresh) {
    els.piPill.className = "pill pill-online";
    els.piPill.innerHTML = `<span class="dot"></span> Pi Çevrimiçi`;
  } else {
    els.piPill.className = "pill pill-offline";
    els.piPill.innerHTML = `<span class="dot"></span> Pi Çevrimdışı`;
  }

  if (fresh && s.bt_connected) {
    const bat = typeof s.bt_battery === "number" ? ` · %${s.bt_battery}` : "";
    els.btPill.className = "pill pill-online";
    els.btPill.textContent = `🔊 Hoparlör Bağlı${bat}`;
  } else if (fresh) {
    els.btPill.className = "pill pill-offline";
    els.btPill.textContent = "🔇 Hoparlör Kopuk";
  } else {
    els.btPill.className = "pill pill-offline";
    els.btPill.textContent = "🔊 BT Bekleniyor";
  }

  const asleep = !fresh || !s.bt_connected || s.asleep === true;
  const speaking = fresh && s.speaking === true && !asleep;
  els.speakingPill.classList.toggle("hidden", !speaking);
  els.sleepingPill.classList.toggle("hidden", !fresh || !asleep);
  els.speakingIcon.classList.toggle("bounce", speaking);

  // Instant clear alert banner for connection problems
  if (!fresh) {
    els.alertBanner.className = "alert-banner";
    els.alertBanner.textContent =
      "⚠️ Bağlantı kesildi — Pi çevrimdışı (hotspot / internet kontrol et). Robot uykuya geçti.";
  } else if (!s.bt_connected) {
    els.alertBanner.className = "alert-banner alert-warn";
    els.alertBanner.textContent =
      "⚠️ Bluetooth hoparlör koptu — robot uykuda, yeniden bağlanmayı deniyor.";
  } else {
    els.alertBanner.className = "alert-banner hidden";
    els.alertBanner.textContent = "";
  }

  if (fresh && typeof s.volume === "number" && document.activeElement !== els.volSlider) {
    els.volSlider.value = String(s.volume);
    els.volLabel.textContent = `🔊 ${s.volume}%`;
  }
}

function renderCategories() {
  els.categoryTabs.innerHTML = "";
  for (const cat of CATEGORIES) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `tab-btn${cat === activeCategory ? " active" : ""}`;
    btn.textContent = cat;
    btn.addEventListener("click", () => {
      activeCategory = cat;
      renderCategories();
      renderPresets();
    });
    els.categoryTabs.appendChild(btn);
  }
}

function renderPresets() {
  els.presetGrid.innerHTML = "";
  const entries = Object.entries(currentPresets || {})
    .filter(([, item]) => item && item.text)
    .sort((a, b) => (a[1].order || 999) - (b[1].order || 999));

  const filtered =
    activeCategory === "Tümü"
      ? entries
      : entries.filter(([, item]) => (item.category || "Selamlaşma") === activeCategory);

  if (filtered.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "Bu kategoride henüz söz yok. '+ Yeni' ile ekleyebilirsin.";
    els.presetGrid.appendChild(empty);
    return;
  }

  for (const [key, item] of filtered) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "preset-btn";

    const emoji = document.createElement("span");
    emoji.className = "preset-emoji";
    emoji.textContent = item.emoji || "💬";

    const label = document.createElement("span");
    label.className = "preset-label";
    label.textContent = item.label || item.text;

    const sub = document.createElement("span");
    sub.className = "preset-sub";
    sub.textContent = item.text;

    btn.append(emoji, label, sub);

    btn.addEventListener("click", () => {
      if (editMode) return;
      sendCommand({
        type: "speak",
        text: item.text,
        robot_effect: els.toggleRobot.checked,
        intro_beep: els.toggleBeep.checked,
        expression: item.expression || "happy",
      });
      showToast(`🗣️ "${item.label || item.text}"`);
    });

    if (editMode) {
      const del = document.createElement("button");
      del.type = "button";
      del.className = "preset-del";
      del.textContent = "✕";
      del.title = "Sil";
      del.addEventListener("click", async (e) => {
        e.stopPropagation();
        await remove(ref(db, `bots/${pinHash}/presets/${key}`));
        showToast("Söz silindi");
      });
      btn.appendChild(del);
    }

    els.presetGrid.appendChild(btn);
  }
}

function cleanupListeners() {
  for (const u of unsubs) u();
  unsubs = [];
  if (statusCheckTimer) {
    clearInterval(statusCheckTimer);
    statusCheckTimer = null;
  }
}

function startApp(verifiedHash) {
  pinHash = verifiedHash;
  els.pinScreen.classList.add("hidden");
  els.app.classList.remove("hidden");
  renderCategories();

  cleanupListeners();

  unsubs.push(
    onValue(ref(db, `bots/${pinHash}/status`), (snap) => {
      lastStatus = snap.val();
      renderStatus();
    })
  );

  unsubs.push(
    onValue(ref(db, `bots/${pinHash}/settings`), (snap) => {
      const st = snap.val();
      if (!st) return;
      if (typeof st.robot_effect === "boolean") els.toggleRobot.checked = st.robot_effect;
      if (typeof st.intro_beep === "boolean") els.toggleBeep.checked = st.intro_beep;
    })
  );

  unsubs.push(
    onValue(ref(db, `bots/${pinHash}/presets`), (snap) => {
      currentPresets = snap.val() || {};
      renderPresets();
    })
  );

  statusCheckTimer = setInterval(renderStatus, 1000);
}

async function tryUnlock(rawPin, silent = false) {
  const cleaned = rawPin.trim();
  if (!cleaned) return false;
  if (!silent) {
    els.pinSubmit.disabled = true;
    els.pinError.textContent = "";
  }
  try {
    const hash = await sha256Hex(cleaned);
    await get(ref(db, `bots/${hash}/settings`));
    localStorage.setItem(PIN_STORAGE_KEY, cleaned);
    startApp(hash);
    return true;
  } catch (err) {
    console.warn("PIN verification failed:", err);
    if (!silent) {
      els.pinError.textContent = "Şifre hatalı veya bağlantı kurulamadı.";
    }
    return false;
  } finally {
    if (!silent) els.pinSubmit.disabled = false;
  }
}

// Event bindings
els.pinForm.addEventListener("submit", (e) => {
  e.preventDefault();
  tryUnlock(els.pinInput.value);
});

els.logoutBtn.addEventListener("click", () => {
  cleanupListeners();
  localStorage.removeItem(PIN_STORAGE_KEY);
  pinHash = null;
  els.pinInput.value = "";
  els.pinError.textContent = "";
  els.app.classList.add("hidden");
  els.pinScreen.classList.remove("hidden");
});

els.speakForm.addEventListener("submit", (e) => {
  e.preventDefault();
  const text = els.speakInput.value.trim();
  if (!text) return;
  sendCommand({
    type: "speak",
    text,
    robot_effect: els.toggleRobot.checked,
    intro_beep: els.toggleBeep.checked,
    expression: "happy",
  });
  els.speakInput.value = "";
  showToast("Gönderildi!");
});

els.stopBtn.addEventListener("click", () => {
  sendCommand({ type: "stop" });
  showToast("Durduruldu");
});

els.btReconnectBtn.addEventListener("click", () => {
  sendCommand({ type: "bt_reconnect" });
  showToast("Bluetooth yeniden bağlanıyor...");
});

let volDebounce = null;
els.volSlider.addEventListener("input", () => {
  const val = Number(els.volSlider.value);
  els.volLabel.textContent = `🔊 ${val}%`;
  clearTimeout(volDebounce);
  volDebounce = setTimeout(() => {
    sendCommand({ type: "volume", value: val });
  }, 150);
});

els.toggleRobot.addEventListener("change", () => {
  if (!pinHash) return;
  update(ref(db, `bots/${pinHash}/settings`), { robot_effect: els.toggleRobot.checked });
});

els.toggleBeep.addEventListener("change", () => {
  if (!pinHash) return;
  update(ref(db, `bots/${pinHash}/settings`), { intro_beep: els.toggleBeep.checked });
});

document.querySelectorAll(".sfx-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const name = btn.dataset.sfx;
    sendCommand({ type: "sfx", name });
    showToast(`${btn.textContent.trim()}`);
  });
});

document.querySelectorAll(".face-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const expression = btn.dataset.face;
    sendCommand({ type: "face", expression, duration: 4.5 });
    showToast(`${btn.textContent.trim()}`);
  });
});

els.editPresetsBtn.addEventListener("click", () => {
  editMode = !editMode;
  els.editPresetsBtn.classList.toggle("active", editMode);
  els.editPresetsBtn.textContent = editMode ? "✓ Bitti" : "✏️ Düzenle";
  renderPresets();
});

function closeModal() {
  els.addModal.classList.add("hidden");
  els.addPresetForm.reset();
  els.newEmoji.value = "💬";
}

els.addPresetBtn.addEventListener("click", () => {
  els.addModal.classList.remove("hidden");
  els.newLabel.focus();
});
els.modalClose.addEventListener("click", closeModal);
els.modalCancel.addEventListener("click", closeModal);
els.addModal.addEventListener("click", (e) => {
  if (e.target === els.addModal) closeModal();
});

els.addPresetForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!pinHash) return;
  const label = els.newLabel.value.trim();
  const text = els.newText.value.trim();
  if (!label || !text) return;
  await push(ref(db, `bots/${pinHash}/presets`), {
    label,
    text,
    emoji: els.newEmoji.value.trim() || "💬",
    category: els.newCategory.value,
    expression: els.newExpression.value,
    order: Date.now(),
  });
  closeModal();
  showToast("Yeni söz eklendi!");
});

// Auto-login if saved PIN exists
const savedPin = localStorage.getItem(PIN_STORAGE_KEY);
if (savedPin) {
  tryUnlock(savedPin, true).then((ok) => {
    if (!ok) localStorage.removeItem(PIN_STORAGE_KEY);
  });
}
