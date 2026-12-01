// JARVIS <-> WhatsApp bridge (Baileys: WhatsApp's linked-device protocol, no browser needed).
// Only ever reads and writes ONE chat: the owner's "Message yourself" chat. Talks to JARVIS (Python) with
// JSON lines: events on stdout, commands on stdin.
import baileys, { useMultiFileAuthState, DisconnectReason, fetchLatestBaileysVersion, jidNormalizedUser } from "@whiskeysockets/baileys";
import pino from "pino";
import readline from "node:readline";

const makeWASocket = baileys.default || baileys.makeWASocket || baileys;
const out = o => { try { process.stdout.write(JSON.stringify(o) + "\n"); } catch { process.exit(0); } };
process.stdout.on("error", () => process.exit(0));   // JARVIS went away: just stop
const MARK = "🤖";                    // JARVIS's replies start with this, so they're never treated as requests
const started = Math.floor(Date.now() / 1000) - 5;
let me = null, meLid = null, jarvisChat = process.env.JARVIS_WA_CHAT || null;

const { state, saveCreds } = await useMultiFileAuthState(process.env.JARVIS_WA_SESSION);
let version;
try { ({ version } = await fetchLatestBaileysVersion()); } catch { /* use the library's default */ }
const logger = pino({ level: process.env.JARVIS_WA_LOG || "silent" }, pino.destination(2));   // debug logs -> stderr
const sock = makeWASocket({ version, auth: state, logger, markOnlineOnConnect: false,
                            syncFullHistory: false, browser: ["J.A.R.V.I.S.", "Desktop", "1.0"],
                            connectTimeoutMs: 45_000, keepAliveIntervalMs: 25_000 });
// Never hang silently: if WhatsApp doesn't open the connection in time, exit so JARVIS retries cleanly.
const openTimer = setTimeout(() => { out({ type: "disconnected", reason: "connect timeout" }); process.exit(1); }, 90_000);
sock.ev.on("creds.update", saveCreds);

sock.ev.on("connection.update", ({ connection, lastDisconnect, qr }) => {
  if (qr) out({ type: "qr", qr });
  if (qr) clearTimeout(openTimer);   // waiting for the user to scan: no time limit
  if (connection === "open") {
    clearTimeout(openTimer);
    me = jidNormalizedUser(sock.user.id);
    meLid = sock.user.lid ? jidNormalizedUser(sock.user.lid) : null;
    out({ type: "ready", me, name: sock.user.name || "" });
  }
  if (connection === "close") {
    const code = lastDisconnect?.error?.output?.statusCode;
    out({ type: "disconnected", reason: String(code ?? lastDisconnect?.error ?? "closed") });
    process.exit(code === DisconnectReason.loggedOut ? 3 : 1);   // JARVIS restarts the bridge (unless logged out)
  }
});

const isSelf = jid => !!jid && (jid === jarvisChat || jid === me || (meLid && jid === meLid));
const textOf = m => m.message?.conversation || m.message?.extendedTextMessage?.text || "";

sock.ev.on("messages.upsert", ({ messages }) => {
  for (const m of messages) {
    if (!m.key?.fromMe || !isSelf(m.key.remoteJid)) continue;          // only the owner's own self-chat
    if (Number(m.messageTimestamp || 0) < started) continue;           // ignore old history
    const body = textOf(m).trim();
    if (!body || body.startsWith(MARK)) continue;                      // JARVIS's own replies
    if (!jarvisChat) { jarvisChat = m.key.remoteJid; out({ type: "chat_bound", chat: jarvisChat }); }
    out({ type: "message", text: body });
  }
});

readline.createInterface({ input: process.stdin }).on("line", async line => {
  let cmd; try { cmd = JSON.parse(line); } catch { return; }
  if (cmd.type === "send" && (jarvisChat || me)) {
    try { await sock.sendMessage(jarvisChat || me, { text: `${MARK} ${cmd.text}` }); }
    catch (e) { out({ type: "error", message: String(e) }); }
  } else if (cmd.type === "quit") {
    try { sock.end(undefined); } finally { process.exit(0); }
  }
});
