/* Lightweight i18n runtime — loads per-language YAML dicts via bridge RPC. */
(function () {
  "use strict";

  var dicts = { en: {}, zh: {} };
  var loaded = false;

  function normalizeLocale(raw) {
    var s = String(raw || "").trim().toLowerCase();
    if (!s) return "";
    return s.indexOf("zh") === 0 ? "zh" : "en";
  }

  var currentLang =
    normalizeLocale(
      typeof navigator !== "undefined" ? navigator.language || navigator.userLanguage : ""
    ) || "en";
  var manualOverride = false;
  var listeners = [];

  function t(key, vars) {
    var table = dicts[currentLang] || dicts.en || {};
    var text = Object.prototype.hasOwnProperty.call(table, key)
      ? table[key]
      : dicts.en && Object.prototype.hasOwnProperty.call(dicts.en, key)
        ? dicts.en[key]
        : key;
    if (vars && typeof vars === "object") {
      text = String(text).replace(/\{(\w+)\}/g, function (_, k) {
        return Object.prototype.hasOwnProperty.call(vars, k) && vars[k] != null
          ? String(vars[k])
          : "";
      });
    }
    return text;
  }

  function applyDom(root) {
    var scope = root || document;
    if (!scope) return;
    if (document && document.documentElement) {
      document.documentElement.lang = currentLang === "zh" ? "zh-CN" : "en";
    }
    if (document && loaded) {
      document.title = t("page_title");
    }
    var nodes = scope.querySelectorAll("[data-i18n]");
    for (var i = 0; i < nodes.length; i++) {
      var val = t(nodes[i].getAttribute("data-i18n"));
      if (loaded || val !== nodes[i].getAttribute("data-i18n")) {
        nodes[i].textContent = val;
      }
    }
    var phs = scope.querySelectorAll("[data-i18n-placeholder]");
    for (var j = 0; j < phs.length; j++) {
      var phVal = t(phs[j].getAttribute("data-i18n-placeholder"));
      if (loaded || phVal !== phs[j].getAttribute("data-i18n-placeholder")) {
        phs[j].setAttribute("placeholder", phVal);
      }
    }
    var titles = scope.querySelectorAll("[data-i18n-title]");
    for (var k = 0; k < titles.length; k++) {
      var tVal = t(titles[k].getAttribute("data-i18n-title"));
      if (loaded || tVal !== titles[k].getAttribute("data-i18n-title")) {
        titles[k].setAttribute("title", tVal);
      }
    }
    var arias = scope.querySelectorAll("[data-i18n-aria]");
    for (var m = 0; m < arias.length; m++) {
      var aVal = t(arias[m].getAttribute("data-i18n-aria"));
      if (loaded || aVal !== arias[m].getAttribute("data-i18n-aria")) {
        arias[m].setAttribute("aria-label", aVal);
      }
    }
  }

  function notifyListeners() {
    for (var i = 0; i < listeners.length; i++) {
      try {
        listeners[i](currentLang);
      } catch (err) {
        /* keep i18n listeners isolated */
      }
    }
  }

  function loadCatalog(catalog) {
    if (!catalog || typeof catalog !== "object") return;
    Object.keys(catalog).forEach(function (lang) {
      if (catalog[lang] && typeof catalog[lang] === "object") {
        dicts[lang] = catalog[lang];
      }
    });
    loaded = true;
    applyDom(document);
    notifyListeners();
  }

  function setLang(lang, isManual) {
    var next = normalizeLocale(lang) || "en";
    if (isManual) manualOverride = true;
    var changed = next !== currentLang;
    currentLang = next;
    applyDom(document);
    if (changed) notifyListeners();
    return currentLang;
  }

  function applyHostLocale(locale) {
    if (manualOverride) return currentLang;
    var next = normalizeLocale(locale);
    if (!next) return currentLang;
    return setLang(next, false);
  }

  function toggle() {
    return setLang(currentLang === "zh" ? "en" : "zh", true);
  }

  function onChange(fn) {
    if (typeof fn === "function") listeners.push(fn);
  }

  window.InstaI18n = {
    t: t,
    getLang: function () {
      return currentLang;
    },
    isLoaded: function () {
      return loaded;
    },
    loadCatalog: loadCatalog,
    setLang: setLang,
    applyHostLocale: applyHostLocale,
    toggle: toggle,
    applyDom: applyDom,
    onChange: onChange,
  };
})();
