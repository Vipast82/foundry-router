// Serves Camoucat's own MCP server over HTTP. Camoucat ships it for stdio only, and the Router
// speaks HTTP. The tools, their names and their behaviour are Camoucat's; this file adds the
// transport, the token, and the clean-up of browsers nobody uses any more.
import { createHash, randomUUID, timingSafeEqual } from "node:crypto";
import { createServer as createHttpServer } from "node:http";
import { StreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/streamableHttp.js";
import { isInitializeRequest } from "@modelcontextprotocol/sdk/types.js";
import { createServer, loadLauncher } from "camoucore/mcp";

const PORT = Number(process.env.PORT || 8982);
const TOKEN = process.env.WEB_TOOLS_TOKEN || "";
const IDLE_MS = Number(process.env.IDLE_MINUTES || 15) * 60_000;
const MAX_CLIENTS = Number(process.env.MAX_CLIENTS || 4);
const MAX_BODY = 4 * 1024 * 1024;

if (!TOKEN) {
  console.error("WEB_TOOLS_TOKEN is not set: refusing to start without a token.");
  process.exit(2);
}

const digest = (text) => createHash("sha256").update(text).digest();
const expected = digest(`Bearer ${TOKEN}`);
const authorized = (req) => timingSafeEqual(digest(req.headers.authorization || ""), expected);

const { launcher, browserType } = await loadLauncher("camoucore/camoucat");

/** MCP session id -> its transport, its own set of browsers, and when it was last used. */
const clients = new Map();
let opening = 0;

async function drop(id, why) {
  const client = clients.get(id);
  if (!client) return;
  clients.delete(id);
  console.log(`client ${id.slice(0, 8)} closed (${why}), ${clients.size} left`);
  await client.closeAll();
  await client.transport.close().catch(() => {});
}

async function open() {
  const { server, closeAll } = createServer(launcher, browserType);
  const transport = new StreamableHTTPServerTransport({
    sessionIdGenerator: randomUUID,
    onsessioninitialized: (id) => {
      clients.set(id, { transport, closeAll, used: Date.now(), busy: 0 });
      console.log(`client ${id.slice(0, 8)} connected, ${clients.size} in all`);
    },
    onsessionclosed: (id) => drop(id, "by the client"),
  });
  await server.connect(transport);
  return transport;
}

async function readJson(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > MAX_BODY) throw Object.assign(new Error("request too large"), { status: 413 });
    chunks.push(chunk);
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch {
    throw Object.assign(new Error("not JSON"), { status: 400 });
  }
}

function refuse(res, status, message) {
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify({ jsonrpc: "2.0", error: { code: -32000, message }, id: null }));
}

async function handle(req, res) {
  const path = new URL(req.url, "http://localhost").pathname;
  if (path === "/health") {
    res.writeHead(200, { "content-type": "application/json" });
    return res.end(JSON.stringify({ ok: true }));
  }
  if (!authorized(req)) return refuse(res, 401, "missing or wrong token");
  if (path !== "/mcp") return refuse(res, 404, "the MCP endpoint is /mcp");

  const body = req.method === "POST" ? await readJson(req) : undefined;
  const id = req.headers["mcp-session-id"];
  if (!id) {
    if (!isInitializeRequest(body)) return refuse(res, 400, "no session: send initialize first");
    if (clients.size + opening >= MAX_CLIENTS) {
      return refuse(res, 503, `all ${MAX_CLIENTS} places are taken; idle ones free up by themselves`);
    }
    opening += 1;
    try {
      const transport = await open();
      return await transport.handleRequest(req, res, body);
    } finally {
      opening -= 1;
    }
  }
  const client = clients.get(id);
  // 404 is how MCP says "this session is over, start a new one"
  if (!client) return refuse(res, 404, "this session is closed");
  // The GET stream stays open for as long as the client lives, so it does not count as use
  if (req.method === "POST") {
    client.busy += 1;
    client.used = Date.now();
    res.on("close", () => {
      client.busy -= 1;
      client.used = Date.now();
    });
  }
  return client.transport.handleRequest(req, res, body);
}

const http = createHttpServer((req, res) => {
  handle(req, res).catch((error) => {
    if (!error.status) console.error(error);
    if (res.headersSent) res.end();
    else refuse(res, error.status || 500, error.status ? error.message : "internal error");
  });
});
http.listen(PORT, "0.0.0.0", () => console.log(`Camoucat MCP on port ${PORT}, path /mcp`));

setInterval(() => {
  const now = Date.now();
  for (const [id, client] of clients) {
    if (!client.busy && now - client.used > IDLE_MS) void drop(id, "idle");
  }
}, Math.min(30_000, IDLE_MS)).unref();

async function stop() {
  http.close();
  await Promise.allSettled([...clients.keys()].map((id) => drop(id, "shutting down")));
  process.exit(0);
}
process.on("SIGTERM", stop);
process.on("SIGINT", stop);
