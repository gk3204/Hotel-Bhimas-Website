// Editable operational settings API (F-A backbone): category option-lists + reg-slip rules.
// Same authHeaders/handle idiom as audit.js / reports.js.
const BASE_URL = import.meta.env.VITE_API_URL || "http://127.0.0.1:8000";

function authHeaders() {
  const token = localStorage.getItem("adminToken");
  return {
    "Content-Type": "application/json",
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
  };
}

async function handle(res) {
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      if (data?.detail) {
        msg = Array.isArray(data.detail) ? data.detail.map((e) => e.msg || e.type).join(". ") : String(data.detail);
      }
    } catch {
      /* ignore */
    }
    throw new Error(msg);
  }
  return res.json();
}

// { families: {expense:[...], ...}, defaults: {...} }
export const getCategories = () =>
  fetch(`${BASE_URL}/settings/categories`, { headers: authHeaders() }).then(handle);

// items: string[] -> { family, items }
export const setCategoryList = (family, items) =>
  fetch(`${BASE_URL}/settings/categories/${encodeURIComponent(family)}`, {
    method: "PUT",
    headers: authHeaders(),
    body: JSON.stringify({ items }),
  }).then(handle);

// { text }
export const getRegistrationRules = () =>
  fetch(`${BASE_URL}/settings/registration-rules`, { headers: authHeaders() }).then(handle);

export const setRegistrationRules = (text) =>
  fetch(`${BASE_URL}/settings/registration-rules`, {
    method: "PUT",
    headers: authHeaders(),
    body: JSON.stringify({ text }),
  }).then(handle);

// v5m - arrival & departure rules: { rules, defaults }
export const getArrivalRules = () =>
  fetch(`${BASE_URL}/settings/arrival-rules`, { headers: authHeaders() }).then(handle);

export const setArrivalRules = (rules) =>
  fetch(`${BASE_URL}/settings/arrival-rules`, {
    method: "PUT",
    headers: authHeaders(),
    body: JSON.stringify({ rules }),
  }).then(handle);

// v5n — front-desk policy: how much KYC the desk must capture, and the no-show go-live cutoff
export const getFrontdeskConfig = () =>
  fetch(`${BASE_URL}/settings/frontdesk-config`, { headers: authHeaders() }).then(handle);

export const updateFrontdeskConfig = (patch) =>
  fetch(`${BASE_URL}/settings/frontdesk-config`, {
    method: "PUT",
    headers: authHeaders(),
    body: JSON.stringify(patch),
  }).then(handle);

// v5r — OTA intake policy: auto-confirm vouchers or hold them for review
export const getOtaConfig = () =>
  fetch(`${BASE_URL}/settings/ota-config`, { headers: authHeaders() }).then(handle);

export const updateOtaConfig = (patch) =>
  fetch(`${BASE_URL}/settings/ota-config`, {
    method: "PUT",
    headers: authHeaders(),
    body: JSON.stringify(patch),
  }).then(handle);

// v8a: which reports the accountant may open (read by the accountant too, saved by the admin)
export const getAccountantAccess = () =>
  fetch(`${BASE_URL}/settings/accountant-access`, { headers: authHeaders() }).then(handle);

// v8z.9: + may the accountant upload the Go-MMT payments file (undefined = leave as it is)
export const setAccountantAccess = (reports, gommtPaymentUpload) =>
  fetch(`${BASE_URL}/settings/accountant-access`, {
    method: "PUT",
    headers: authHeaders(),
    body: JSON.stringify({ reports, gommt_payment_upload: gommtPaymentUpload }),
  }).then(handle);

// v7q: buildings and floors (number + optional name) for Rooms and the desk housekeeping grid.
export const getRoomLayout = () =>
  fetch(`${BASE_URL}/settings/room-layout`, { headers: authHeaders() }).then(handle);

export const setRoomLayout = (config) =>
  fetch(`${BASE_URL}/settings/room-layout`, {
    method: "PUT",
    headers: authHeaders(),
    body: JSON.stringify({ config }),
  }).then(handle);

// v6l: extra-person charge (per night since v7n) — AC / non-AC price before GST, GST % added on top.
export const getExtraPerson = () =>
  fetch(`${BASE_URL}/settings/extra-person`, { headers: authHeaders() }).then(handle);

export const setExtraPerson = (config) =>
  fetch(`${BASE_URL}/settings/extra-person`, {
    method: "PUT",
    headers: authHeaders(),
    body: JSON.stringify({ config }),
  }).then(handle);
