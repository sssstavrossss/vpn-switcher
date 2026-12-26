// The colours picked on the settings page. They are kept in this browser, so
// each device has its own. This runs before the page is drawn, or the page
// would flash in the default colours first.

(() => {
  const root = document.documentElement;
  const CHOICES = ["theme", "accent"];

  // Reading storage throws when the browser blocks it.
  function saved(name) {
    try {
      return localStorage.getItem(`vpn-${name}`);
    } catch {
      return null;
    }
  }

  function save(name, value) {
    try {
      localStorage.setItem(`vpn-${name}`, value);
    } catch {
      // The choice then lasts until the page is closed.
    }
  }

  function apply() {
    for (const name of CHOICES) {
      const value = saved(name);
      if (value) {
        root.dataset[name] = value;
      }
    }
  }

  root.classList.add("js");
  // The plain buttons come back when a script cannot load. That error does
  // not bubble, so it is caught on the way down.
  function showPlainButtons(event) {
    if (event.target instanceof HTMLScriptElement) {
      root.classList.remove("js");
    }
  }
  addEventListener("error", showPlainButtons, { capture: true });
  apply();
  // The back button can bring up a page from before the choice was made.
  addEventListener("pageshow", apply);

  document.addEventListener("DOMContentLoaded", () => {
    for (const name of CHOICES) {
      for (const input of document.querySelectorAll(`input[name="${name}"]`)) {
        input.checked = input.value === root.dataset[name];
        input.addEventListener("change", () => {
          root.dataset[name] = input.value;
          save(name, input.value);
        });
      }
    }
  });
})();
