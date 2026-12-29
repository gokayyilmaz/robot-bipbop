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

const PIN_HASH_STORAGE_KEY = "bipbop_pin_hash";
const LEGACY_PIN_STORAGE_KEY = "bipbop_pin";
const CATEGORIES = ["Tümü", "Selamlaşma", "Oyun & Eğlence", "Sınıf", "Vedalaşma"];

const app = initializeApp(firebaseConfig);
const db = getDatabase(app);

let pinHash = null;
let currentPresets = {};
let activeCategory = "Tümü";
let editMode = false;
let lastStatus = null;
let serverTimeOffset = 0;
let statusCheckTimer = null;
let unsubs = [];
let volDebounce = null;
let volDragging = false;
let volCooldownUntil = 0;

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
  modalSubmit: $("modal-submit"),
  addPresetForm: $("add-preset-form"),
  newLabel: $("new-label"),
  newText: $("new-text"),
  newEmoji: $("new-emoji"),
  newCategory: $("new-category"),
  newExpression: $("new-expression"),
  toast: $("toast"),
};

function populateCategorySelect() {
  els.newCategory.innerHTML = "";
  for (const cat of CATEGORIES) {
    if (cat === "Tümü") continue;
    const opt = document.createElement("option");
    opt.value = cat;
    opt.textContent = cat;
    els.newCategory.appendChild(opt);
  }
}
populateCategorySelect();

let toastTimer = null;
function showToast(msg, isError = false) {
  els.toast.textContent = msg;
  els.toast.classList.toggle("toast-error", isError);
  els.toast.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => els.toast.classList.add("hidden"), isError ? 3000 : 2000);
}

function isPermissionDenied(err) {
  const code = String(err?.code || "").trim().toUpperCase();
  const msg = String(err?.message || "").toUpperCase();
  return (
    code === "PERMISSION_DENIED" ||
    code === "PERMISSION-DENIED" ||
    msg.includes("PERMISSION_DENIED") ||
    msg.includes("PERMISSION-DENIED") ||
    msg.includes("PERMISSION DENIED") ||
    msg.includes("CLIENT DOESN'T HAVE PERMISSION")
  );
}

async function sha256Hex(str) {
  if (!window.crypto || !crypto.subtle) {
    const err = new Error("Web Crypto API unavailable");
    err.code = "CRYPTO_UNAVAILABLE";
    throw err;
  }
  const data = new TextEncoder().encode(str);
  const digest = await crypto.subtle.digest("SHA-256", data);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

function makeCmdId() {
  return `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

async function sendCommand(payload, successMsg = "") {
  if (!pinHash) return false;
  try {
    const cmdRef = ref(db, `bots/${pinHash}/command`);
    await set(cmdRef, {
      id: makeCmdId(),
      ts: Date.now() + serverTimeOffset,
      ...payload,
    });
    if (successMsg) showToast(successMsg);
    return true;
  } catch (err) {
    console.error("Failed to send command:", err);
    showToast("Komut gönderilemedi, bağlantıyı kontrol et.", true);
    return false;
  }
}

function isStatusFresh(s = lastStatus) {
  const serverNow = Date.now() + serverTimeOffset;
  // Pi sends heartbeat every 5s; mark offline quickly if silent for >12s
  return Boolean(s && s.online === true && serverNow - (s.updated_at || 0) < 12000);
}

function renderStatus() {
  const s = lastStatus;
  const fresh = isStatusFresh(s);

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
  } else if (s.last_error) {
    els.alertBanner.className = "alert-banner alert-warn";
    els.alertBanner.textContent = `ℹ️ ${s.last_error}`;
  } else {
    els.alertBanner.className = "alert-banner hidden";
    els.alertBanner.textContent = "";
  }

  const canSyncVol =
    fresh &&
    typeof s.volume === "number" &&
    !volDragging &&
    Date.now() >= volCooldownUntil;
  if (canSyncVol) {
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
    btn.setAttribute("aria-pressed", String(cat === activeCategory));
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
    .sort((a, b) => (a[1].order ?? 999) - (b[1].order ?? 999));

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
    const wrapper = document.createElement("div");
    wrapper.className = "preset-item";

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "preset-btn";

    const emoji = document.createElement("span");
    emoji.className = "preset-emoji";
    emoji.setAttribute("aria-hidden", "true");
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
      sendCommand(
        {
          type: "speak",
          text: item.text,
          robot_effect: els.toggleRobot.checked,
          intro_beep: els.toggleBeep.checked,
          expression: item.expression || "happy",
        },
        `🗣️ "${item.label || item.text}"`
      );
    });

    wrapper.appendChild(btn);

    if (editMode) {
      const del = document.createElement("button");
      del.type = "button";
      del.className = "preset-del";
      del.textContent = "✕";
      del.title = "Sil";
      del.setAttribute("aria-label", `${item.label || item.text} sözünü sil`);
      del.addEventListener("click", async () => {
        try {
          await remove(ref(db, `bots/${pinHash}/presets/${key}`));
          showToast("Söz silindi");
        } catch (err) {
          console.error("Failed to delete preset:", err);
          showToast("Söz silinemedi.", true);
        }
      });
      wrapper.appendChild(del);
    }

    els.presetGrid.appendChild(wrapper);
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

function closeModal(restoreFocus = false) {
  const wasOpen = !els.addModal.classList.contains("hidden");
  els.addModal.classList.add("hidden");
  els.addPresetForm.reset();
  els.newEmoji.value = "💬";
  els.modalSubmit.disabled = false;
  if (restoreFocus && wasOpen) {
    els.addPresetBtn.focus();
  }
}

function resetUIState() {
  clearTimeout(volDebounce);
  volDebounce = null;
  volDragging = false;
  volCooldownUntil = 0;
  lastStatus = null;
  currentPresets = {};
  editMode = false;
  activeCategory = "Tümü";
  els.editPresetsBtn.classList.remove("active");
  els.editPresetsBtn.setAttribute("aria-pressed", "false");
  els.editPresetsBtn.textContent = "✏️ Düzenle";
  els.speakInput.value = "";
  els.presetGrid.innerHTML = "";
  closeModal(false);
  renderStatus();
}

function handleListenerError(scope, err) {
  console.warn(`Firebase listener error (${scope}):`, err);
  if (isPermissionDenied(err)) {
    localStorage.removeItem(PIN_HASH_STORAGE_KEY);
    cleanupListeners();
    resetUIState();
    pinHash = null;
    els.app.classList.add("hidden");
    els.pinScreen.classList.remove("hidden");
    els.pinError.textContent = "Erişim izni reddedildi. Lütfen tekrar giriş yap.";
  } else {
    showToast("Veri bağlantısında sorun oluştu.", true);
  }
}

function startApp(verifiedHash) {
  pinHash = verifiedHash;
  els.pinScreen.classList.add("hidden");
  els.app.classList.remove("hidden");
  renderCategories();

  cleanupListeners();

  unsubs.push(
    onValue(
      ref(db, ".info/serverTimeOffset"),
      (snap) => {
        serverTimeOffset = Number(snap.val()) || 0;
        renderStatus();
      },
      (err) => console.warn("serverTimeOffset error:", err)
    )
  );

  unsubs.push(
    onValue(
      ref(db, `bots/${pinHash}/status`),
      (snap) => {
        lastStatus = snap.val();
        renderStatus();
      },
      (err) => handleListenerError("status", err)
    )
  );

  unsubs.push(
    onValue(
      ref(db, `bots/${pinHash}/settings`),
      (snap) => {
        const st = snap.val();
        if (!st) return;
        if (typeof st.robot_effect === "boolean") els.toggleRobot.checked = st.robot_effect;
        if (typeof st.intro_beep === "boolean") els.toggleBeep.checked = st.intro_beep;
        if (
          !isStatusFresh() &&
          typeof st.volume === "number" &&
          !volDragging &&
          Date.now() >= volCooldownUntil
        ) {
          els.volSlider.value = String(st.volume);
          els.volLabel.textContent = `🔊 ${st.volume}%`;
        }
      },
      (err) => handleListenerError("settings", err)
    )
  );

  unsubs.push(
    onValue(
      ref(db, `bots/${pinHash}/presets`),
      (snap) => {
        currentPresets = snap.val() || {};
        renderPresets();
      },
      (err) => handleListenerError("presets", err)
    )
  );

  statusCheckTimer = setInterval(renderStatus, 1000);
}

async function verifyHashAndStart(hash, silent = false) {
  try {
    await get(ref(db, `bots/${hash}/settings`));
    localStorage.setItem(PIN_HASH_STORAGE_KEY, hash);
    localStorage.removeItem(LEGACY_PIN_STORAGE_KEY);
    startApp(hash);
    return { ok: true, reason: "" };
  } catch (err) {
    console.warn("PIN hash verification failed:", err);
    const denied = isPermissionDenied(err);
    if (!silent) {
      els.pinError.textContent = denied
        ? "Şifre hatalı."
        : "Bağlantı kurulamadı. İnternet bağlantını kontrol et.";
    }
    return { ok: false, reason: denied ? "permission_denied" : "network" };
  }
}

async function tryUnlock(rawPin, silent = false) {
  const cleaned = rawPin.trim();
  if (!cleaned) return { ok: false, reason: "empty" };
  if (!silent) {
    els.pinSubmit.disabled = true;
    els.pinError.textContent = "";
  }
  try {
    const hash = await sha256Hex(cleaned);
    return await verifyHashAndStart(hash, silent);
  } catch (err) {
    console.warn("PIN hashing failed:", err);
    if (err?.code === "CRYPTO_UNAVAILABLE") {
      els.pinError.textContent =
        "Bu tarayıcı bağlantısı güvenli (HTTPS) olmadığı için şifreleme kullanılamıyor.";
      return { ok: false, reason: "crypto" };
    }
    if (!silent) {
      els.pinError.textContent = "Beklenmeyen bir hata oluştu.";
    }
    return { ok: false, reason: "error" };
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
  resetUIState();
  localStorage.removeItem(PIN_HASH_STORAGE_KEY);
  localStorage.removeItem(LEGACY_PIN_STORAGE_KEY);
  pinHash = null;
  els.pinInput.value = "";
  els.pinError.textContent = "";
  els.app.classList.add("hidden");
  els.pinScreen.classList.remove("hidden");
});

els.speakForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = els.speakInput.value.trim();
  if (!text) return;
  const ok = await sendCommand(
    {
      type: "speak",
      text,
      robot_effect: els.toggleRobot.checked,
      intro_beep: els.toggleBeep.checked,
      expression: "happy",
    },
    "Gönderildi!"
  );
  if (ok) {
    els.speakInput.value = "";
  }
});

els.stopBtn.addEventListener("click", () => {
  sendCommand({ type: "stop" }, "Durduruldu");
});

els.btReconnectBtn.addEventListener("click", () => {
  sendCommand({ type: "bt_reconnect" }, "Bluetooth yeniden bağlanıyor...");
});

function startVolDrag() {
  volDragging = true;
}
function endVolDrag() {
  volDragging = false;
  volCooldownUntil = Date.now() + 900;
}
els.volSlider.addEventListener("pointerdown", startVolDrag);
els.volSlider.addEventListener("touchstart", startVolDrag, { passive: true });
els.volSlider.addEventListener("pointerup", endVolDrag);
els.volSlider.addEventListener("pointercancel", endVolDrag);
els.volSlider.addEventListener("touchend", endVolDrag);
els.volSlider.addEventListener("touchcancel", endVolDrag);
els.volSlider.addEventListener("keydown", (e) => {
  if (
    ["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End", "PageUp", "PageDown"].includes(
      e.key
    )
  ) {
    volCooldownUntil = Date.now() + 900;
  }
});

els.volSlider.addEventListener("input", () => {
  const val = Number(els.volSlider.value);
  els.volLabel.textContent = `🔊 ${val}%`;
  volCooldownUntil = Date.now() + 900;
  clearTimeout(volDebounce);
  volDebounce = setTimeout(async () => {
    if (!pinHash) return;
    try {
      await update(ref(db, `bots/${pinHash}/settings`), { volume: val });
    } catch (err) {
      console.error("Failed to update volume:", err);
      showToast("Ses seviyesi güncellenemedi.", true);
    }
  }, 150);
});

els.toggleRobot.addEventListener("change", async () => {
  if (!pinHash) return;
  const next = els.toggleRobot.checked;
  try {
    await update(ref(db, `bots/${pinHash}/settings`), { robot_effect: next });
  } catch (err) {
    els.toggleRobot.checked = !next;
    console.error("Failed to update robot_effect:", err);
    showToast("Ayar kaydedilemedi.", true);
  }
});

els.toggleBeep.addEventListener("change", async () => {
  if (!pinHash) return;
  const next = els.toggleBeep.checked;
  try {
    await update(ref(db, `bots/${pinHash}/settings`), { intro_beep: next });
  } catch (err) {
    els.toggleBeep.checked = !next;
    console.error("Failed to update intro_beep:", err);
    showToast("Ayar kaydedilemedi.", true);
  }
});

document.querySelectorAll(".sfx-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const name = btn.dataset.sfx;
    sendCommand({ type: "sfx", name }, btn.textContent.trim());
  });
});

document.querySelectorAll(".face-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const expression = btn.dataset.face;
    sendCommand({ type: "face", expression, duration: 4.5 }, btn.textContent.trim());
  });
});

els.editPresetsBtn.addEventListener("click", () => {
  editMode = !editMode;
  els.editPresetsBtn.classList.toggle("active", editMode);
  els.editPresetsBtn.setAttribute("aria-pressed", String(editMode));
  els.editPresetsBtn.textContent = editMode ? "✓ Bitti" : "✏️ Düzenle";
  renderPresets();
});

els.addPresetBtn.addEventListener("click", () => {
  els.addModal.classList.remove("hidden");
  els.newLabel.focus();
});
els.modalClose.addEventListener("click", () => closeModal(true));
els.modalCancel.addEventListener("click", () => closeModal(true));
els.addModal.addEventListener("click", (e) => {
  if (e.target === els.addModal) closeModal(true);
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !els.addModal.classList.contains("hidden")) {
    closeModal(true);
  }
});

els.addPresetForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!pinHash) return;
  const label = els.newLabel.value.trim();
  const text = els.newText.value.trim();
  if (!label || !text) return;
  els.modalSubmit.disabled = true;
  try {
    await push(ref(db, `bots/${pinHash}/presets`), {
      label,
      text,
      emoji: els.newEmoji.value.trim() || "💬",
      category: els.newCategory.value,
      expression: els.newExpression.value,
      order: Date.now(),
    });
    closeModal(true);
    showToast("Yeni söz eklendi!");
  } catch (err) {
    console.error("Failed to add preset:", err);
    showToast("Söz eklenemedi, bağlantıyı kontrol et.", true);
    els.modalSubmit.disabled = false;
  }
});

// Auto-login: prefer stored hash, migrate legacy plaintext PIN once if present
(async function initAuth() {
  const savedHash = localStorage.getItem(PIN_HASH_STORAGE_KEY);
  if (savedHash) {
    if (!/^[0-9a-f]{64}$/i.test(savedHash)) {
      localStorage.removeItem(PIN_HASH_STORAGE_KEY);
    } else {
      const res = await verifyHashAndStart(savedHash, true);
      if (!res.ok && res.reason === "permission_denied") {
        localStorage.removeItem(PIN_HASH_STORAGE_KEY);
      }
      return;
    }
  }
  const legacyPin = localStorage.getItem(LEGACY_PIN_STORAGE_KEY);
  if (legacyPin) {
    const res = await tryUnlock(legacyPin, true);
    if (!res.ok && res.reason === "permission_denied") {
      localStorage.removeItem(LEGACY_PIN_STORAGE_KEY);
      localStorage.removeItem(PIN_HASH_STORAGE_KEY);
    }
  }
})();
