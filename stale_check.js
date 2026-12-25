// Is this page an old copy? An app opened from the home screen can keep showing a page it
// loaded hours ago (switching apps doesn't reload it), and the browser may reuse a saved
// copy for up to 10 minutes. GitHub Pages stamps every file of a deploy with the same
// Last-Modified time, so this page's own stamp (document.lastModified) is compared with
// the live one. When a newer version is out, `onStale(reload)` is called.
function watchForNewVersion(onStale) {
  const page = location.pathname.split('/').pop() || 'index.html';
  const mine = new Date(document.lastModified).getTime();
  let told = false;
  async function check() {
    if (told || document.hidden) return;
    try {
      const res = await fetch(page + '?stale-check=' + Date.now(), { method: 'HEAD', cache: 'no-store' });
      const live = new Date(res.headers.get('last-modified') || 0).getTime();
      // document.lastModified has 1-second precision and local time: allow a little slack
      if (live && mine && live - mine > 5000) {
        told = true;
        onStale(() => { location.href = page + '?v=' + live; });
      }
    } catch {}
  }
  check();
  setInterval(check, 120000);
  document.addEventListener('visibilitychange', check);
}
