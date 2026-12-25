// What a password or name form shows until GET /user/policy answers, and if it
// can't (backend/auth/user_accounts.py:policy). The server's numbers win.
export const POLICY = {
  password_min: 10,
  password_max: 128,
  name_max: 64,
  name_charset: "letters a-z, digits, space, . _ -",
};

// Counted as the server counts: characters, not UTF-16 units.
export const length = (text) => [...text].length;
