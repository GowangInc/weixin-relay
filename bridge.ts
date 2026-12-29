// Trusted extension loaded by the relay's Tern-pane omp process. It exposes a
// private unix socket so the relay can inject the owner's WeChat message into
// this visible session and capture the reply. Owner mode only: no analysis
// turns, no restricted tools — the pane is a full assistant session.
import { createServer, type Socket } from 'node:net';
import { mkdirSync, lstatSync } from 'node:fs';
import { homedir } from 'node:os';
import { randomUUID } from 'node:crypto';
import type { ExtensionAPI, ExtensionContext } from '@oh-my-pi/pi-coding-agent';

type Turn = { socket: Socket; sid: string; model: string; cwd: string;
  prompt: string; matched: boolean; answer?: string };

export default function (pi: ExtensionAPI) {
  const dir = `${homedir()}/.local/state/weixin-relay/ipc`;
  const instance = randomUUID();
  let ctx: ExtensionContext, pending: Turn | undefined;
  const MODEL = 'openai-codex/gpt-6.3-astra';
  const matches = (p: Turn, c: ExtensionContext) => p.sid === c.sessionManager.getSessionId() &&
    p.cwd === c.cwd && p.model === `${c.model?.provider}/${c.model?.id}` && !p.socket.destroyed;
  const info = () => {
    const model = ctx.model;
    return { protocol: 2, sid: ctx.sessionManager.getSessionId(), cwd: ctx.cwd, instance,
      model: `${model?.provider}/${model?.id}`,
      auth: model?.provider === 'openai-codex' && model.id === 'gpt-6.3-astra',
      idle: !pending && ctx.isIdle(), used: ctx.getContextUsage()?.tokens ?? 0 };
  };
  const finish = (status: string) => {
    if (!pending) return;
    const { socket, answer } = pending;
    pending = undefined;
    socket.end(JSON.stringify({ status, text: status === 'done' ? answer : undefined }) + '\n');
  };
  const server = createServer(socket => {
    let line = '';
    socket.on('error', () => socket.destroy());
    socket.on('close', () => { if (pending?.socket === socket) pending = undefined; });
    socket.setTimeout(960000, () => socket.destroy());
    socket.setEncoding('utf8');
    socket.on('data', part => {
      line += part;
      if (line.length > 32000000) return socket.destroy();
      if (!line.includes('\n')) return;
      socket.pause();
      try {
        const req = JSON.parse(line);
        const state = info();
        if (req.op === 'info') return socket.end(JSON.stringify(state) + '\n');
        if (req.sid !== state.sid || req.instance !== instance || !state.auth ||
            req.model !== state.model || req.cwd !== state.cwd)
          return socket.end('{"status":"refused"}\n');
        if (!state.idle || req.op !== 'prompt' || typeof req.text !== 'string' ||
            !req.text.startsWith('WeChat owner:\n'))
          return socket.end('{"status":"refused"}\n');
        pending = { socket, sid: state.sid, model: state.model, cwd: state.cwd,
          prompt: req.text, matched: false };
        void pi.sendUserMessage([{ type: 'text', text: pending.prompt }])
          .catch(() => { if (pending) finish('unknown'); });
      } catch { socket.destroy(); }
    });
  });
  pi.on('session_start', async (_, c) => {
    if (c.agent.kind !== 'main') return;
    ctx = c;
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    const stat = lstatSync(dir);
    if (!stat.isDirectory() || stat.uid !== process.getuid!() || (stat.mode & 0o077)) return;
    server.listen(`${dir}/${instance}.sock`);
  });
  pi.on('message_start', (e, c) => {
    if (!pending || e.message.role !== 'user') return;
    const body = e.message.content;
    const text = typeof body === 'string' ? body : body.find(b => b.type === 'text')?.text;
    if (pending.matched || text !== pending.prompt || !matches(pending, c)) finish('unknown');
    else pending.matched = true;
  });
  pi.on('message_end', (e, c) => {
    const m = e.message;
    if (!pending?.matched || m.role !== 'assistant') return;
    if (!matches(pending, c) || `${m.provider}/${m.model}` !== pending.model) return finish('unknown');
    if (m.stopReason === 'toolUse') return;  // agent loop continues
    if (m.stopReason !== 'stop') { finish('unknown'); c.abort(); return; }
    pending.answer = m.content.filter(b => b.type === 'text').map(b => b.text).join('\n');
  });
  pi.on('agent_end', (e, c) => {
    if (e.yielded === false) return;
    finish(pending?.answer && matches(pending, c) ? 'done' : 'unknown');
  });
  pi.on('session_clear', () => finish('unknown'));
  pi.on('session_switch', (_, c) => { finish('unknown'); ctx = c; });
  pi.on('session_shutdown', () => { finish('unknown'); server.close(); });
}
