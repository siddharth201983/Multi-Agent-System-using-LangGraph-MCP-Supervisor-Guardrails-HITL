"use strict";

/*
 * Sign-in with Amazon Cognito: OAuth 2.0 authorization code flow with PKCE.
 *
 * Why PKCE: this page is public JavaScript, so it can't keep a client secret.
 * Instead it makes a one-time random "code_verifier", sends only its SHA-256
 * hash (the "code_challenge") to the login page, and proves it started the
 * flow by sending the verifier when it swaps the code for tokens. A stolen
 * code is useless without the verifier.
 *
 * Tokens live in sessionStorage (this tab only, gone when it closes). The API
 * gets the ACCESS token; the ID token is only used to show who is signed in.
 *
 * /config.json says which mode the server runs in: "dev" (local, no sign-in)
 * or "cognito".
 */
const TripMateAuth = (() => {
  const TOKENS = "tripmate.tokens";
  const PKCE = "tripmate.pkce";
  let config = null;

  async function loadConfig() {
    if (!config) {
      const response = await fetch("/config.json", { cache: "no-store" });
      if (!response.ok) throw new Error("Could not load the app configuration.");
      config = await response.json();
    }
    return config;
  }

  function base64Url(bytes) {
    let text = "";
    new Uint8Array(bytes).forEach((b) => { text += String.fromCharCode(b); });
    return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  function randomString(length) {
    const bytes = new Uint8Array(length);
    crypto.getRandomValues(bytes);
    return base64Url(bytes);
  }

  async function codeChallenge(verifier) {
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
    return base64Url(digest);
  }

  function redirectUri() {
    return window.location.origin + "/";
  }

  function loginUrl(path, params) {
    return `https://${config.cognitoDomain}${path}?${new URLSearchParams(params)}`;
  }

  async function signIn() {
    const verifier = randomString(64);
    const state = randomString(24);
    sessionStorage.setItem(PKCE, JSON.stringify({ verifier, state }));
    window.location.assign(loginUrl("/oauth2/authorize", {
      response_type: "code",
      client_id: config.clientId,
      redirect_uri: redirectUri(),
      scope: "openid email",
      state,
      code_challenge: await codeChallenge(verifier),
      code_challenge_method: "S256",
    }));
    return new Promise(() => {}); // the page is navigating away
  }

  async function handleCallback() {
    const url = new URL(window.location.href);
    const code = url.searchParams.get("code");
    if (!code) return;
    const saved = JSON.parse(sessionStorage.getItem(PKCE) || "null");
    sessionStorage.removeItem(PKCE);
    // Take ?code=&state= out of the address bar (and out of history).
    history.replaceState(null, "", url.pathname);
    // state must match what we sent: this stops a login CSRF.
    if (!saved || saved.state !== url.searchParams.get("state")) {
      throw new Error("Sign-in failed (state mismatch). Please try again.");
    }
    const response = await fetch(`https://${config.cognitoDomain}/oauth2/token`, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "authorization_code",
        client_id: config.clientId,
        code,
        redirect_uri: redirectUri(),
        code_verifier: saved.verifier,
      }),
    });
    if (!response.ok) throw new Error("Sign-in failed. Please try again.");
    const tokens = await response.json();
    sessionStorage.setItem(TOKENS, JSON.stringify({
      access: tokens.access_token,
      id: tokens.id_token,
      expires: Date.now() + (tokens.expires_in - 60) * 1000,
    }));
  }

  function currentTokens() {
    const tokens = JSON.parse(sessionStorage.getItem(TOKENS) || "null");
    return tokens && tokens.expires > Date.now() ? tokens : null;
  }

  function displayName() {
    // For display only. The API never trusts this; it verifies the access token.
    const tokens = currentTokens();
    if (!tokens || !tokens.id) return "";
    try {
      const payload = JSON.parse(atob(tokens.id.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
      return payload.email || payload["cognito:username"] || "";
    } catch (_) {
      return "";
    }
  }

  async function init() {
    await loadConfig();
    if (config.authMode === "cognito") {
      await handleCallback();
      if (!currentTokens()) await signIn();
    }
    return { mode: config.authMode, user: config.authMode === "cognito" ? displayName() : "local developer" };
  }

  async function authHeaders() {
    await loadConfig();
    if (config.authMode !== "cognito") return {};
    const tokens = currentTokens();
    if (!tokens) return signIn();
    return { Authorization: `Bearer ${tokens.access}` };
  }

  function signOut() {
    sessionStorage.removeItem(TOKENS);
    if (config && config.authMode === "cognito") {
      window.location.assign(loginUrl("/logout", { client_id: config.clientId, logout_uri: redirectUri() }));
    }
  }

  function onUnauthorized() {
    sessionStorage.removeItem(TOKENS);
    if (config && config.authMode === "cognito") signIn();
  }

  return { init, authHeaders, signOut, onUnauthorized, apiBase: () => (config && config.apiBase) || "" };
})();
