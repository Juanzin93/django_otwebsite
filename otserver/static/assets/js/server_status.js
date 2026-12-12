// statusbox.js - sidebar SERVER INFO showbox: status, players and record of each world
// (one <ul class="js-world" data-world="ID"> per world; website_worlds.py)
document.addEventListener("DOMContentLoaded", () => {
  const box = document.getElementById("server-status-box");
  if (!box) return;

  const endpoint = box.dataset.endpoint || "/server_status/";
  const lists = Array.from(box.querySelectorAll(".js-world"));

  function apply(list, data) {
    const set = (sel, html) => { const n = list.querySelector(sel); if (n) n.innerHTML = html; };
    const online = !!(data && data.online);
    set(".js-status", online ? `<span class="ok">ONLINE</span>` : `<span class="bad">OFFLINE</span>`);
    const p = data && data.players ? data.players : {};
    set(".js-players", `${Number(p.online) || 0}`);
    set(".js-peak", `${Number(p.peak) || 0}`);
  }

  async function fetchWorld(list) {
    try {
      const res = await fetch(`${endpoint}?world=${encodeURIComponent(list.dataset.world)}`, { cache: "no-store" });
      apply(list, await res.json());
    } catch {
      apply(list, { online: false, players: { online: 0, max: 0, peak: 0 } });
    }
  }

  const tick = () => lists.forEach(fetchWorld);
  tick();
  setInterval(tick, 60000);
});
