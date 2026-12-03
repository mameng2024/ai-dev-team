"use strict";
/* Shared display-mode controller: system / light / dark.
   The preference is persisted in localStorage and mirrored to every same-origin
   iframe by the browser's storage event. The explicit dark palette must not depend
   on the OS setting, so pages use [data-theme="dark"] rather than a media query. */
(function () {
  var KEY = "aidt.theme";
  var VALID = { system: 1, light: 1, dark: 1 };
  var media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function read() {
    try {
      var value = localStorage.getItem(KEY);
      return VALID[value] ? value : "system";
    } catch (err) {
      return "system";
    }
  }

  function resolve(mode) {
    if (mode === "system") return media && media.matches ? "dark" : "light";
    return mode;
  }

  function apply() {
    var mode = read();
    var theme = resolve(mode);
    var root = document.documentElement;
    root.dataset.theme = theme;
    root.dataset.themeMode = mode;
    root.style.colorScheme = theme;
    document.querySelectorAll("[data-theme-select]").forEach(function (select) {
      if (select.value !== mode) select.value = mode;
    });
    window.dispatchEvent(new CustomEvent("aidt-theme", {
      detail: { mode: mode, theme: theme }
    }));
  }

  function set(mode) {
    if (!VALID[mode]) mode = "system";
    try {
      localStorage.setItem(KEY, mode);
    } catch (err) {
      /* private mode / blocked storage: still apply for this document */
    }
    apply();
  }

  var FKEY = "aidt.font";
  var FVALID = { small: 1, standard: 1, large: 1 };

  function fread() {
    try {
      var value = localStorage.getItem(FKEY);
      return FVALID[value] ? value : "standard";
    } catch (err) {
      return "standard";
    }
  }

  function fapply() {
    var size = fread();
    document.documentElement.dataset.font = size;
    document.querySelectorAll("[data-font-select]").forEach(function (select) {
      if (select.value !== size) select.value = size;
    });
  }

  function fset(size) {
    if (!FVALID[size]) size = "standard";
    try {
      localStorage.setItem(FKEY, size);
    } catch (err) {
      /* same fallback as the theme preference */
    }
    fapply();
  }

  function bind() {
    document.querySelectorAll("[data-theme-select]").forEach(function (select) {
      select.value = read();
      if (select.dataset.themeBound === "1") return;
      select.dataset.themeBound = "1";
      select.addEventListener("change", function () { set(select.value); });
    });
    document.querySelectorAll("[data-font-select]").forEach(function (select) {
      select.value = fread();
      if (select.dataset.fontBound === "1") return;
      select.dataset.fontBound = "1";
      select.addEventListener("change", function () { fset(select.value); });
    });
    apply();
    fapply();
  }

  if (media && media.addEventListener) {
    media.addEventListener("change", function () {
      if (read() === "system") apply();
    });
  }
  window.addEventListener("storage", function (event) {
    if (event.key === KEY) apply();
    if (event.key === FKEY) fapply();
  });
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind);
  } else {
    bind();
  }
  window.AIDTTheme = {
    get: read,
    set: set,
    apply: apply,
    resolved: function () { return resolve(read()); }
  };
  window.AIDTFont = { get: fread, set: fset, apply: fapply };
})();
