"use strict";

// Each editor document owns one key per page. A duplicated tab may inherit
// sessionStorage and history.state, so never use either as a writer identity.
const proofBackups = (() => {
  const legacy = id => `ebkit.proof.pending.v1:${id}`;
  const prefix = id => `ebkit.proof.pending.v2:${id}:`;
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

  function keys(id) {
    return Object.keys(localStorage).filter(k => k === legacy(id) || k.startsWith(prefix(id)));
  }
  function removeBook(id) {
    try {
      for (const k of keys(id)) localStorage.removeItem(k);
    } catch { /* Browser storage may be disabled. */ }
  }

  // Blocks, their line checks, and the page's review bit form one unit. Book
  // metadata can be carried forward independently when another page was saved.
  const groups = [["blocks", "reviewed", "line_reviews", "removedTokens"], ["title"], ["author"], ["toc"]];
  function record(revision, draft, baseline) {
    const original = JSON.parse(baseline);
    const before = {};
    for (const group of groups) {
      if (group.some(k => !same(draft[k], original[k]))) {
        for (const k of group) before[k] = original[k];
      }
    }
    return {revision, page: draft.page, savedAt: new Date().toISOString(), before, draft};
  }
  function recover(saved, revision, current) {
    if (saved.page !== current.page || saved.revision > revision) return null;
    if (!saved.before) return saved.revision === revision ? saved.draft : null;
    const result = {...current};
    for (const group of groups) {
      if (!Object.hasOwn(saved.before, group[0])) continue;
      const matches = value => group.every(k => same(current[k], value[k]));
      if (matches(saved.draft)) continue;
      if (!matches(saved.before)) return null;
      for (const k of group) {
        if (Object.hasOwn(saved.draft, k)) result[k] = saved.draft[k];
        else delete result[k];
      }
    }
    return result;
  }

  function open(id, owner) {
    const key = page => `${prefix(id)}${page}:${owner}`;
    const previous = performance.getEntriesByType("navigation")[0]?.type === "reload" ? history.state?.backupKey : null;
    let restored = null;
    function remove(entry) {
      if (localStorage.getItem(entry.key) !== entry.raw) return false;
      localStorage.removeItem(entry.key);
      return true;
    }
    function releaseSource(page) {
      if (restored?.saved.page !== page) return;
      // Loading another live tab's copy is a copy operation, never a transfer.
      if (restored.key === previous || restored.key === legacy(id)) remove(restored);
      restored = null;
    }
    function write(revision, draft, baseline) {
      const slot = key(draft.page);
      try {
        const raw = JSON.stringify(record(revision, draft, baseline));
        localStorage.setItem(slot, raw);
        if (localStorage.getItem(slot) !== raw) return false;
      } catch { return false; }
      try {
        if (history.state?.backupKey !== slot) history.replaceState({...history.state, backupKey: slot}, "");
        releaseSource(draft.page);
      } catch { /* The new copy was verified even if an older one could not be removed. */ }
      return true;
    }
    function clear(page) {
      try {
        localStorage.removeItem(key(page));
        releaseSource(page);
      } catch { /* Server save succeeded or the edit was undone. */ }
    }
    function list(page) {
      const entries = [];
      for (const slot of keys(id)) {
        const raw = localStorage.getItem(slot);
        if (!raw || slot === key(page)) continue;
        let saved;
        try { saved = JSON.parse(raw); } catch { continue; }
        const draft = saved?.draft;
        if (!draft || !Number.isInteger(saved.revision) || !Number.isInteger(saved.page) ||
            draft.page !== saved.page || !Array.isArray(draft.blocks) || !Array.isArray(draft.toc) ||
            typeof draft.reviewed !== "boolean" || typeof draft.title !== "string" || typeof draft.author !== "string") continue;
        entries.push({key: slot, raw, saved});
      }
      return entries.sort((a, b) => Number(b.saved.page === page) - Number(a.saved.page === page) ||
        Number(b.key === previous) - Number(a.key === previous) || String(b.saved.savedAt).localeCompare(String(a.saved.savedAt)));
    }
    return {write, clear, list, remove, claim(entry) { restored = entry; },
      unchanged(entry) { return localStorage.getItem(entry.key) === entry.raw; }};
  }
  return {open, removeBook, recover};
})();
