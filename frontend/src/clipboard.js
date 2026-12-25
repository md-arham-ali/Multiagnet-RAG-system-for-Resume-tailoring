// navigator.clipboard is undefined outside a secure context — this app is
// served over plain http on :3000, so anyone opening it on a LAN IP rather
// than localhost hits that. Feature-detect, then fall back to a hidden
// textarea + execCommand, which still works there.
export async function copyText(text) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fall through to the legacy path
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    try {
      ta.select();
      return document.execCommand("copy");
    } finally {
      ta.remove(); // it may hold a token: never left in the page
    }
  } catch {
    return false;
  }
}
