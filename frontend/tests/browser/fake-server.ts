// A stand-in for the backend, for tests that need an exact order of events. It serves the built
// page and answers as the real server does (backend/app/api, agent/agent_controller.py); a test
// decides what is answered, and when. No package is needed: the WebSocket side only sends text.
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import type { AddressInfo, Socket } from "node:net";
import { extname, join, normalize } from "node:path";
import type { Duplex } from "node:stream";

export type Json = Record<string, unknown>;
type Answer = { status: number; body: unknown };

const text = (description = "") => ({ type: "string", description });

/** GET /api/tools: the real ids, names, order, and the parameters that matter here. */
export const TOOLS = [
  {
    tool_id: "bsc_compile", display_name: "Bluespec compiler", capability: "generator",
    params_schema: { properties: { file: text(), top: { anyOf: [{ type: "string" }, { type: "null" }], default: null } }, required: ["file"] },
  },
  {
    tool_id: "formal_check", display_name: "SymbiYosys formal check", capability: "formal",
    params_schema: {
      properties: {
        files: { type: "array", items: { type: "string" } }, top: text(),
        mode: { type: "string", enum: ["bmc", "prove", "cover"], default: "bmc" },
        depth: { type: "integer", default: 20 },
      },
      required: ["files", "top"],
    },
  },
  {
    tool_id: "soc_generator", display_name: "SoC Generator", capability: "generator",
    params_schema: { properties: { spec_path: { type: "string", default: "spec/soc_spec.json" } } },
  },
  {
    tool_id: "verilator_lint", display_name: "Verilator Lint", capability: "linter",
    params_schema: { properties: { rtl_dir: { type: "string", default: "rtl" }, files: { type: "array", items: { type: "string" } } } },
  },
  {
    tool_id: "verilator_sim", display_name: "Verilator + cocotb", capability: "simulator",
    params_schema: { properties: { tb_dir: { type: "string", default: "tb" }, coverage: { type: "boolean", default: true } } },
  },
];

export type Node = { name: string; path: string; kind: "file" | "dir"; children: Node[] };

/** The tree of GET /api/workspace/tree for these file paths. */
export function treeOf(paths: string[]): Node {
  const root: Node = { name: "workspace", path: "", kind: "dir", children: [] };
  for (const path of paths) {
    let at = root;
    const parts = path.split("/");
    parts.forEach((name, i) => {
      const here = parts.slice(0, i + 1).join("/");
      let next = at.children.find((c) => c.path === here);
      if (!next) {
        next = { name, path: here, kind: i === parts.length - 1 ? "file" : "dir", children: [] };
        at.children.push(next);
      }
      at = next;
    });
  }
  return root;
}

/** One run: a viewer gets all its lines and the result from the start, as from the real server. */
export class FakeRun {
  readonly id: string;
  readonly tool: string;
  readonly params: Json;
  readonly events: string[] = [];
  readonly viewers = new Set<Duplex>();
  ended = false;
  viewerCount = 0;
  /** How often the page asked to stop it. The test then ends it, as the server would. */
  stops = 0;

  constructor(id: string, tool: string, params: Json = {}) {
    this.id = id;
    this.tool = tool;
    this.params = params;
  }

  private emit(event: Json) {
    const data = JSON.stringify(event);
    this.events.push(data);
    for (const v of this.viewers) v.write(frame(data));
  }
  log(...lines: string[]) {
    for (const line of lines) this.emit({ type: "log", line });
  }
  /** The result; the server then closes the viewers' sockets. */
  finish(status: "passed" | "failed", summary: string) {
    this.emit({
      type: "result",
      data: { run_id: this.id, tool_id: this.tool, capability: "linter", status, summary, diagnostics: [], artifacts: {}, metadata: {} },
    });
    this.ended = true;
    this.closeViewers();
  }
  /** The connection is lost while the run goes on. */
  drop() {
    for (const v of this.viewers) v.destroy();
    this.viewers.clear();
  }
  attach(socket: Duplex) {
    this.viewerCount++;
    for (const e of this.events) socket.write(frame(e));
    this.viewers.add(socket);
    socket.on("close", () => this.viewers.delete(socket));
    if (this.ended) this.closeViewers();
  }
  private closeViewers() {
    for (const v of this.viewers) v.end(Buffer.from([0x88, 2, 0x03, 0xe8]));
    this.viewers.clear();
  }
}

function frame(data: string): Buffer {
  const body = Buffer.from(data);
  const head =
    body.length < 126 ? Buffer.from([0x81, body.length])
    : body.length < 65536 ? Buffer.from([0x81, 126, body.length >> 8, body.length & 255])
    : Buffer.concat([Buffer.from([0x81, 127, 0, 0, 0, 0]), Buffer.from(new Uint32Array([body.length]).buffer).reverse()]);
  return Buffer.concat([head, body]);
}

/** One POST /api/agent/chat, answered by the test. */
export class FakeChat {
  readonly body: { messages: { role: string; content: string }[] } & Json;
  private res: ServerResponse;

  constructor(body: FakeChat["body"], res: ServerResponse) {
    this.body = body;
    this.res = res;
  }
  /** Whether the page has closed the stream. */
  get closed() {
    return this.res.destroyed;
  }
  send(...events: Json[]) {
    if (!this.res.headersSent) this.res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache" });
    for (const event of events) this.res.write(`data: ${JSON.stringify(event)}\n\n`);
  }
  end(...events: Json[]) {
    this.send(...events);
    this.res.end();
  }
  /** The connection is lost before the reply ended. */
  drop() {
    this.res.destroy();
  }
}

const TYPES: Record<string, string> = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml" };

export class FakeServer {
  url = "";
  files: Record<string, string> = { "rtl/a.sv": "module a;\nendmodule\n", "rtl/b.sv": "module b;\nendmodule\n" };
  schema: Answer = { status: 200, body: { name: "soc", clocks: [], blocks: [], connections: [] } };
  runs = new Map<string, FakeRun>();
  /** Replace to refuse or delay an answer, by "METHOD /path"; undefined: answer as usual. */
  answers: Record<string, (req: { query: URLSearchParams; body: Json }) => Promise<Answer | undefined> | Answer | undefined> = {};
  /** Every WebSocket is refused, as by a proxy that lets only plain requests pass. */
  refuseSockets = false;
  private chats: FakeChat[] = [];
  private waiting: ((chat: FakeChat) => void)[] = [];
  private started: FakeRun[] = [];
  private waitingRuns: ((run: FakeRun) => void)[] = [];
  private sockets = new Set<Socket>();
  private dist: string;
  private server = createServer((req, res) => void this.handle(req, res));

  constructor(dist: string) {
    this.dist = dist;
    this.server.on("connection", (s) => {
      this.sockets.add(s);
      s.on("close", () => this.sockets.delete(s));
    });
    this.server.on("upgrade", (req, socket) => {
      socket.on("error", () => {});
      const run = this.runs.get(req.url?.match(/^\/ws\/runs\/(.+)$/)?.[1] ?? "");
      if (!run || this.refuseSockets) return socket.end("HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n"); // as uvicorn for close(4004)
      const accept = createHash("sha1").update(`${req.headers["sec-websocket-key"]}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`).digest("base64");
      socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
      socket.on("data", (d: Buffer) => (d[0] & 15) === 8 && socket.end());
      run.attach(socket);
    });
  }

  async start() {
    await new Promise<void>((ok) => this.server.listen(0, "127.0.0.1", ok));
    this.url = `http://127.0.0.1:${(this.server.address() as AddressInfo).port}`;
    return this;
  }
  async stop() {
    for (const s of this.sockets) s.destroy();
    await new Promise((ok) => this.server.close(ok));
  }

  /** A run that is on the server, whoever started it. */
  addRun(id: string, tool: string, params: Json = {}): FakeRun {
    const run = new FakeRun(id, tool, params);
    this.runs.set(id, run);
    return run;
  }
  /** The next (or a waiting) chat request of the page. */
  nextChat(): Promise<FakeChat> {
    const chat = this.chats.shift();
    return chat ? Promise.resolve(chat) : new Promise((ok) => this.waiting.push(ok));
  }
  get unreadChats() {
    return this.chats.length;
  }
  /** The next (or a waiting) run started in the Tools pane. */
  nextRun(): Promise<FakeRun> {
    const run = this.started.shift();
    return run ? Promise.resolve(run) : new Promise((ok) => this.waitingRuns.push(ok));
  }

  private async handle(req: IncomingMessage, res: ServerResponse) {
    const url = new URL(req.url ?? "/", "http://x");
    const chunks: Buffer[] = [];
    for await (const c of req) chunks.push(c as Buffer);
    const raw = Buffer.concat(chunks).toString();
    const body = raw ? JSON.parse(raw) : {};
    const json = ({ status, body: b }: Answer) => {
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(b));
    };

    const special = await this.answers[`${req.method} ${url.pathname}`]?.({ query: url.searchParams, body });
    if (special) return json(special);
    if (url.pathname === "/api/tools") return json({ status: 200, body: { tools: TOOLS } });
    if (url.pathname === "/api/workspace/tree") return json({ status: 200, body: treeOf(Object.keys(this.files)) });
    if (url.pathname === "/api/workspace/schema") return json(this.schema);
    if (url.pathname === "/api/workspace/file") {
      const path = url.searchParams.get("path") ?? "";
      return path in this.files
        ? json({ status: 200, body: { path, content: this.files[path] } })
        : json({ status: 404, body: { detail: `File not found: ${path}` } });
    }
    if (url.pathname === "/api/runs" && req.method === "POST") {
      const schema: { required?: string[] } | undefined = TOOLS.find((t) => t.tool_id === body.tool_id)?.params_schema;
      const missing = (schema?.required ?? []).filter((name) => !(name in body.params));
      if (missing.length) {
        return json({ status: 422, body: { detail: missing.map((name) => ({ type: "missing", loc: [name], msg: "Field required" })) } });
      }
      const run = this.addRun(`run${this.runs.size + 1}`, body.tool_id, body.params);
      const next = this.waitingRuns.shift();
      if (next) next(run);
      else this.started.push(run);
      return json({ status: 200, body: { run_id: run.id, tool_id: run.tool } });
    }
    const stopped = url.pathname.match(/^\/api\/runs\/(.+)\/stop$/);
    if (stopped && req.method === "POST") {
      const run = this.runs.get(stopped[1]);
      if (!run) return json({ status: 404, body: { detail: "Run not found" } });
      if (req.headers["content-type"] !== "application/json") return json({ status: 415, body: { detail: "" } }); // as require_trusted_caller
      run.stops++;
      return json({ status: 200, body: { run_id: run.id, stopped: !run.ended } });
    }
    const known = url.pathname.match(/^\/api\/runs\/(.+)$/);
    if (known) {
      const run = this.runs.get(known[1]);
      if (!run) return json({ status: 404, body: { detail: "Run not found" } });
      const events = run.events.map((e) => JSON.parse(e));
      const lines = events.filter((e) => e.type === "log").map((e) => e.line);
      const since = Number(url.searchParams.get("since") ?? 0);
      return json({
        status: 200,
        body: {
          run_id: run.id, tool_id: run.tool, logs: lines.slice(since), seen: lines.length,
          result: events.find((e) => e.type === "result")?.data ?? null,
        },
      });
    }
    if (url.pathname === "/api/agent/chat") {
      const chat = new FakeChat(body, res);
      const next = this.waiting.shift();
      if (next) next(chat);
      else this.chats.push(chat);
      return;
    }
    if (url.pathname.startsWith("/api/")) return json({ status: 404, body: { detail: "Not Found" } });

    const file = normalize(url.pathname === "/" ? "/index.html" : url.pathname);
    try {
      const data = await readFile(join(this.dist, file));
      res.writeHead(200, { "Content-Type": TYPES[extname(file)] ?? "application/octet-stream" });
      res.end(data);
    } catch {
      res.writeHead(404).end();
    }
  }
}
