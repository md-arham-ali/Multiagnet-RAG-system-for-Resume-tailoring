// Cleanup that needs the credential being dropped: today, deleting a CV upload
// nobody confirmed (CvStrip). A hook is handed that credential and must send its
// requests with it, since the page may have none left by the time it does.
const hooks = new Set();

export function onSignOut(hook) {
  hooks.add(hook);
  return () => {
    hooks.delete(hook);
  };
}

// Calls every hook at once and settles when they all have. Capped, so a request
// that hangs can't keep the server from hearing about the sign-out.
export function runSignOutHooks(credential, capMs = 3000) {
  const done = Promise.allSettled([...hooks].map((hook) => hook(credential)));
  return Promise.race([done, new Promise((over) => setTimeout(over, capMs))]);
}
