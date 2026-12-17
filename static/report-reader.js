(() => {
  "use strict";
  const target = location.pathname + "/actividad";
  const visit = Array.from(crypto.getRandomValues(new Uint8Array(12)), n => n.toString(16).padStart(2, "0")).join("");
  const chapterTimes = new Map();
  const placeTimes = new Map();
  const depths = new Map();
  const reportRoot = document.getElementById("page") || document.querySelector("main") || document.body;
  const routed = reportRoot.id === "page";
  const lastInputLimit = 120_000;
  let previous = performance.now();
  let lastInput = previous;
  let total = 0;
  let chapter = "";
  let place = "";
  let visible = !document.hidden;
  let sequence = 1;
  let started = false;
  let starting = false;
  let disabled = false;
  let scrollQueued = false;
  let platform = navigator.userAgentData?.platform || "";
  let model = "";
  let sentModel = "";

  const seconds = map => Object.fromEntries([...map].map(([key, ms]) => [key, Math.floor(ms / 1_000)]));
  const text = (value, limit = 100) => (value ?? "").replace(/\s+/g, " ").trim().slice(0, limit);
  const snapshot = () => ({
    visit, chapter, active: Math.floor(total / 1_000),
    chapters: seconds(chapterTimes), places: seconds(placeTimes), scrolls: Object.fromEntries(depths),
    client: {platform, model, viewport: innerWidth + "×" + innerHeight,
      orientation: innerHeight >= innerWidth ? "Vertical" : "Horizontal"}
  });

  function settle() {
    const time = performance.now();
    const elapsed = visible ? Math.max(0, Math.min(time, lastInput + lastInputLimit) - previous) : 0;
    if (chapter) {
      total += elapsed;
      chapterTimes.set(chapter, (chapterTimes.get(chapter) || 0) + elapsed);
      if (place) {
        const key = chapter + " · " + place;
        placeTimes.set(key, (placeTimes.get(key) || 0) + elapsed);
      }
    }
    previous = time;
  }

  function measure() {
    const cards = reportRoot.querySelectorAll(routed ? ".card, .hero" : "[data-track-section], section");
    const best = [...cards].map(card => {
      const rect = card.getBoundingClientRect();
      return {card, amount: Math.max(0, Math.min(innerHeight, rect.bottom) - Math.max(0, rect.top)) * rect.width};
    }).filter(r => r.amount > 0).sort((a,b) => b.amount-a.amount)[0];
    place = best ? text(best.card.querySelector("h2,h1")?.textContent, 80) : "";
    if (!routed && best) {
      chapter = text(best.card.getAttribute("data-track-section") || place || document.title);
      if (!chapterTimes.has(chapter)) chapterTimes.set(chapter, 0);
      place = "";
    }
    if (chapter) {
      const available = document.documentElement.scrollHeight - innerHeight;
      const pct = available > 1 ? Math.max(0, Math.min(100, Math.round(100 * scrollY / available))) : 100;
      const previousDepth = depths.get(chapter) || 0;
      depths.set(chapter, Math.max(previousDepth, pct));
      return [25, 50, 75, 90, 100].some(level => previousDepth < level && pct >= level);
    }
    return false;
  }

  function route() {
    settle();
    chapter = text(document.querySelector('#nav [aria-current="page"]')?.textContent ||
      document.querySelector("#page h1")?.textContent || document.title);
    if (!chapterTimes.has(chapter)) chapterTimes.set(chapter, 0);
    measure();
  }

  async function start() {
    if (started || starting || disabled || !visible) return;
    starting = true;
    const openingModel = model;
    try {
      const response = await fetch(target, {
        method: "POST", headers: {"Content-Type":"application/json"}, credentials: "same-origin",
        body: JSON.stringify({...snapshot(), sequence:1, kind:"start",
          screen: screen.width + "×" + screen.height,
          touch: navigator.maxTouchPoints > 0,
          tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
          referrer: document.referrer}),
      });
      started = response.ok;
      if (started) {
        sentModel = openingModel;
        recordModel();
      }
      if (response.status === 403) disabled = true;
    } catch {
      // The next periodic report retries opening the visit with the same identifier.
    } finally {
      starting = false;
    }
  }

  function send(kind, label = "", leaving = false) {
    if (disabled) return;
    if (!started) { void start(); return; }
    const body = JSON.stringify({...snapshot(), sequence: ++sequence, kind, label});
    if (leaving && navigator.sendBeacon?.(target, new Blob([body], {type:"application/json"}))) return;
    fetch(target, {method:"POST", credentials:"same-origin", keepalive:true,
      headers:{"Content-Type":"application/json"}, body}).then(response => {
      if (response.status === 403) disabled = true;
    }).catch(() => {});
  }

  function recordModel() {
    if (!started || !model || model === sentModel) return;
    sentModel = model;
    send("device_info");
  }

  function view(open) {
    if (visible === open) return;
    settle();
    visible = open;
    if (open) lastInput = performance.now();
    send(open ? "visible" : "hidden", "", !open);
  }

  route();
  void start();
  navigator.userAgentData?.getHighEntropyValues?.(["model"]).then(hints => {
    platform = hints.platform || platform;
    model = hints.model || "";
    recordModel();
  }).catch(() => { /* El navegador puede reservar el modelo. */ });
  window.addEventListener("hashchange", () => requestAnimationFrame(() => {
    route();
    lastInput = performance.now();
    send("chapter");
  }));
  window.addEventListener("scroll", () => {
    if (scrollQueued) return;
    scrollQueued = true;
    requestAnimationFrame(() => {
      scrollQueued = false;
      settle();
      lastInput = performance.now();
      const previousChapter = chapter;
      const milestone = measure();
      if (chapter !== previousChapter) send("chapter");
      else if (milestone) send("scroll");
    });
  }, {passive:true});
  window.addEventListener("resize", () => { settle(); measure(); });
  document.addEventListener("visibilitychange", () => view(!document.hidden));
  window.addEventListener("focus", () => view(!document.hidden));
  window.addEventListener("blur", () => view(false));
  window.addEventListener("pagehide", () => {
    settle();
    visible = false;
    send("exit", "", true);
  });
  window.addEventListener("pageshow", () => view(!document.hidden));
  window.addEventListener("beforeprint", () => {
    settle();
    send("print_open", "", true);
  });
  window.addEventListener("afterprint", () => {
    settle();
    send("print_close", "", true);
  });
  document.addEventListener("copy", () => {
    const selection = window.getSelection();
    if (selection && !selection.isCollapsed && reportRoot.contains(selection.anchorNode)) {
      settle();
      send("copy_selection");
    }
  });
  for (const event of ["keydown", "pointerdown", "touchstart"]) {
    document.addEventListener(event, () => {
      settle();
      lastInput = performance.now();
    }, {passive:true});
  }
  document.addEventListener("click", event => {
    const button = event.target.closest?.("#page button, #page summary, #page a[href^='#']");
    if (!button) return;
    const {choice, question, zone, base} = button.dataset;
    const label = choice || question || zone || base || text(button.textContent, 100);
    if (label) send(button.tagName === "SUMMARY" ? "details" : "click", text(label, 120));
  }, true);
  document.addEventListener("change", event => {
    if (event.target.matches("#page select")) {
      send("filter", text(event.target.getAttribute("aria-label")) + " · " +
        text(event.target.selectedOptions[0]?.textContent, 70));
    }
  }, true);
  setInterval(() => {
    if (!visible || performance.now() - lastInput > lastInputLimit + 15_000) return;
    settle();
    measure();
    send("heartbeat");
  }, 12_000);
})();
