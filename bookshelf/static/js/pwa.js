// Registers the service worker, which makes Bookshelf installable as an app (PWA), and has it
// keep books on the device for reading offline. Only the installed app keeps books; see sw.js.
// (To try it in a normal tab: localStorage["bookshelf-keep-offline"] = "1".)
(() => {
  let override = false;
  try {
    override = localStorage.getItem("bookshelf-keep-offline") === "1";
  } catch {
    // storage blocked
  }
  // Read once, while loading: later, "fullscreen" may just be a full-screen tab.
  const app =
    override ||
    navigator.standalone === true ||
    (matchMedia("(display-mode: standalone), (display-mode: fullscreen)").matches &&
      !document.fullscreenElement);

  window.bookshelfApp = {
    installed: () => app && "serviceWorker" in navigator && "caches" in window,
    async sync() {
      const registration = await navigator.serviceWorker.ready;
      registration.active?.postMessage({ type: "keep-offline" });
    },
  };

  if (!("serviceWorker" in navigator)) return;
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
    if (!window.bookshelfApp.installed()) return;
    navigator.storage?.persist?.().catch(() => {}); // ask the browser not to clear the books
    window.bookshelfApp.sync();
  });
})();
