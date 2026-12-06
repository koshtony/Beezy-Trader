/* Passkeys: add one to your account, or sign in with one (WebAuthn, no libraries). */
(function () {
  "use strict";

  const toBuf = (s) => {
    s = s.replace(/-/g, "+").replace(/_/g, "/");
    const bin = atob(s + "===".slice((s.length + 3) % 4));
    return Uint8Array.from(bin, (c) => c.charCodeAt(0)).buffer;
  };
  const toB64 = (buf) => {
    let s = "";
    new Uint8Array(buf).forEach((b) => (s += String.fromCharCode(b)));
    return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  };
  const csrf = () => {
    try { return JSON.parse(document.body.getAttribute("hx-headers"))["X-CSRFToken"]; } catch (e) { return ""; }
  };
  async function post(url, body) {
    const r = await fetch(url, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() },
      body: JSON.stringify(body || {}),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || "Something went wrong. Try again.");
    return data;
  }
  const common = (c) => ({
    id: c.id, rawId: toB64(c.rawId), type: c.type,
    clientExtensionResults: c.getClientExtensionResults ? c.getClientExtensionResults() : {},
    authenticatorAttachment: c.authenticatorAttachment || null,
  });
  function explain(err) {
    if (err && err.name === "NotAllowedError") return "Cancelled, or the passkey wasn't available.";
    if (err && err.name === "InvalidStateError") return "This device already has a passkey for your account.";
    if (err && err.name === "SecurityError") return "Passkeys need https (or localhost while developing).";
    return (err && err.message) || "Something went wrong. Try again.";
  }
  const supported = () => !!(window.PublicKeyCredential && navigator.credentials);

  async function addPasskey(name) {
    const o = await post("/account/passkeys/options/");
    o.challenge = toBuf(o.challenge);
    o.user.id = toBuf(o.user.id);
    (o.excludeCredentials || []).forEach((c) => (c.id = toBuf(c.id)));
    const c = await navigator.credentials.create({ publicKey: o });
    const credential = Object.assign(common(c), {
      response: {
        clientDataJSON: toB64(c.response.clientDataJSON),
        attestationObject: toB64(c.response.attestationObject),
        transports: c.response.getTransports ? c.response.getTransports() : [],
      },
    });
    return post("/account/passkeys/register/", { credential, name });
  }

  async function signIn(next) {
    const o = await post("/account/passkey-login/options/");
    o.challenge = toBuf(o.challenge);
    (o.allowCredentials || []).forEach((c) => (c.id = toBuf(c.id)));
    const c = await navigator.credentials.get({ publicKey: o });
    const credential = Object.assign(common(c), {
      response: {
        clientDataJSON: toB64(c.response.clientDataJSON),
        authenticatorData: toB64(c.response.authenticatorData),
        signature: toB64(c.response.signature),
        userHandle: c.response.userHandle ? toB64(c.response.userHandle) : null,
      },
    });
    return post("/account/passkey-login/verify/", { credential, next });
  }

  document.addEventListener("DOMContentLoaded", () => {
    const msg = document.querySelector("[data-passkey-msg]");
    const say = (t) => { if (msg) msg.textContent = t; };
    const buttons = document.querySelectorAll("[data-passkey-register], [data-passkey-login]");
    if (!supported()) {
      buttons.forEach((b) => (b.disabled = true));
      if (buttons.length) say("This browser doesn't support passkeys.");
      return;
    }
    const reg = document.querySelector("[data-passkey-register]");
    if (reg) reg.addEventListener("click", async () => {
      reg.disabled = true;
      say("Follow your device's prompt…");
      try {
        const nameEl = document.getElementById("passkey-name");
        const r = await addPasskey(nameEl ? nameEl.value.trim() : "");
        say("Passkey “" + r.name + "” added.");
        setTimeout(() => location.reload(), 900);
      } catch (e) { say(explain(e)); reg.disabled = false; }
    });
    const login = document.querySelector("[data-passkey-login]");
    if (login) login.addEventListener("click", async () => {
      login.disabled = true;
      say("Follow your device's prompt…");
      try {
        const r = await signIn(login.dataset.next || "");
        location.href = r.redirect || "/";
      } catch (e) { say(explain(e)); login.disabled = false; }
    });
  });
})();
