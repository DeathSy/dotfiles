// Loaded with `node --require` by monday_mcp.py: the monday token arrives on fd 3 and is put into process.env
// here, so it never appears in the exec environment (`ps eww`) or argv.
"use strict";
const fs = require("fs");
let token = "";
try {
  token = fs.readFileSync(3, "utf8").trim();
  fs.closeSync(3);
} catch (e) {
  token = "";
}
if (!token) {
  process.stderr.write("monday-mcp: no token on fd 3\n");
  process.exit(1);
}
process.env.MONDAY_TOKEN = token;
