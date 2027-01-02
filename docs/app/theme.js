// Light or dark. Runs before anything is drawn, so a dark page never flashes white. Without a choice
// made with the switch it's what the device uses, and follows that when it changes.
(() => {
  const KEY = 'legendctl-theme', root = document.documentElement, system = matchMedia('(prefers-color-scheme: dark)');
  let chosen = null;
  const read = () => { try { chosen = localStorage.getItem(KEY); } catch {} }; // Blocked storage: it still works until the page is closed.
  const show = () => {
    const dark = ['dark', 'light'].includes(chosen) ? chosen === 'dark' : system.matches, now = dark ? 'dark' : 'light';
    const flip = document.getElementById('dark');
    if (flip) {
      flip.checked = dark;
      flip.parentElement.hidden = !getComputedStyle(root).getPropertyValue('--lift'); // app.css is missing, or still an older one.
    }
    if (root.dataset.theme === now) return;
    root.dataset.theme = now;
    document.querySelector('meta[name=theme-color]')?.setAttribute('content', dark ? '#1d1e22' : '#f3f3f5');
    dispatchEvent(new Event('legendctl-theme'));
  };
  read();
  show();
  system.addEventListener('change', show);
  addEventListener('storage', e => { if (e.key === KEY || e.key === null) { read(); show(); } }); // Changed in another tab.
  // The switch works as soon as it's there. The rest of the page can take a while to load.
  const coming = new MutationObserver(() => { if (document.getElementById('dark')) { coming.disconnect(); show(); } });
  coming.observe(root, { childList: true, subtree: true });
  addEventListener('change', e => {
    if (e.target.id !== 'dark') return;
    chosen = e.target.checked ? 'dark' : 'light';
    try { localStorage.setItem(KEY, chosen); } catch {}
    show();
  });
})();
