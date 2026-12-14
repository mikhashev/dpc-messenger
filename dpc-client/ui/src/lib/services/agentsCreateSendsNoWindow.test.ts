import { describe, expect, it } from 'vitest';
import coreRaw from '../coreService.ts?raw';
import agentsRaw from './agents.ts?raw';
import panelRaw from '../panels/AddAIChatPanel.svelte?raw';

// The backend's create_agent takes no context_window: it reads an agent's window from its alias or
// its host's provider list. A payload carrying one failed with "unexpected keyword argument
// 'context_window'" whenever the chosen host listed a window (an agent on a peer host).

const sources: Record<string, string> = {
  '../coreService.ts': coreRaw,
  './agents.ts': agentsRaw,
  '../panels/AddAIChatPanel.svelte': panelRaw,
};
const read = (rel: string) => sources[rel].replace(/\r\n/g, '\n');

function bodyOf(source: string, head: string): string {
  const start = source.indexOf(head);
  expect(start, `${head} not found`).toBeGreaterThan(-1);
  return source.slice(start, source.indexOf('\n}\n', start));
}

describe('creating an agent sends no context_window', () => {
  it.each([
    ['../coreService.ts', "sendCommand('create_agent'"],
    ['./agents.ts', "sendCmd('create_agent'"],
  ])('%s', (file, send) => {
    const body = bodyOf(read(file), 'export async function createAgent(');
    expect(body).toContain(send);
    expect(body).not.toMatch(/context_window|contextWindow/);
    // The neighbours stay: the host and both retrieval backends still go out.
    expect(body).toContain('compute_host: computeHost');
    expect(body).toContain('retrieval_vector: retrievalVector');
    expect(body).toContain('retrieval_text: retrievalText');
  });

  it('the new-chat panel passes the host, then the retrieval backends, and no window', () => {
    const panel = read('../panels/AddAIChatPanel.svelte');
    const at = panel.indexOf('await createAgent(');
    expect(at).toBeGreaterThan(-1);
    const call = panel.slice(at, panel.indexOf(');', at));
    expect(call).not.toContain('contextWindow');
    expect(call.indexOf('target.computeHost')).toBeLessThan(call.indexOf('selectedRetrievalVector'));
  });
});
