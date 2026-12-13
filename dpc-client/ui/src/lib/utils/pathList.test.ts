import { describe, it, expect } from 'vitest';
import { appendPickedPath } from './pathList';
import panelRaw from '../components/AgentPermissionsPanel.svelte?raw';

const panel = panelRaw.replace(/\r\n/g, '\n');

describe('appendPickedPath', () => {
  it('appends a new folder and keeps the order', () => {
    expect(appendPickedPath(['/a'], '/b')).toEqual({ list: ['/a', '/b'], added: true });
    expect(appendPickedPath(undefined, '/b')).toEqual({ list: ['/b'], added: true });
  });
  it('adds nothing on cancel, empty or non-string', () => {
    for (const v of [null, undefined, '', '   ', ['/x'], 5]) {
      expect(appendPickedPath(['/a'], v)).toEqual({ list: ['/a'], added: false });
    }
  });
  it('does not add an exact duplicate', () => {
    expect(appendPickedPath(['/a', '/b'], '/b').added).toBe(false);
  });
  it('treats a trailing separator as the same folder, and stores the text as picked', () => {
    expect(appendPickedPath(['C:\\data\\'], 'C:\\data').added).toBe(false);
    expect(appendPickedPath(['/a/b'], '/a/b/').added).toBe(false);
    expect(appendPickedPath(['/a/b'], '/a/bc')).toEqual({ list: ['/a/b', '/a/bc'], added: true });
    expect(appendPickedPath(['/a'], '/b/').list).toEqual(['/a', '/b/']);
  });
  it('ignores empty rows already in the list', () => {
    expect(appendPickedPath([''], '/a')).toEqual({ list: ['', '/a'], added: true });
  });
  it('a row of spaces is no folder, so picking the root still adds it', () => {
    expect(appendPickedPath(['   '], '/')).toEqual({ list: ['   ', '/'], added: true });
    expect(appendPickedPath(['/'], '/').added).toBe(false);
  });
  it('on Windows the slash and the case do not make another folder', () => {
    expect(appendPickedPath(['C:/Data/Music'], 'c:\\data\\music').added).toBe(false);
    // POSIX paths keep their case: two folders.
    expect(appendPickedPath(['/srv/data/Music'], '/srv/data/music').added).toBe(true);
  });
});

describe('Extended Paths buttons sit below the lists', () => {
  it('has no Add Path inside a path-group-header', () => {
    const headers = panel.split('<div class="path-group-header">').slice(1);
    expect(headers.length).toBeGreaterThan(0);
    for (const h of headers) {
      const head = h.slice(0, h.indexOf('</div>'));
      expect(head).not.toContain('Add Path');
    }
  });
  it('renders Add Path and Choose folder for both lists', () => {
    expect((panel.match(/\+ Add Path/g) || []).length).toBe(2);
    expect((panel.match(/Choose folder/g) || []).length).toBe(2);
    expect(panel).toContain("addPath('read_only')");
    expect(panel).toContain("addPath('read_write')");
    expect(panel).toContain("pickFolder('read_only')");
    expect(panel).toContain("pickFolder('read_write')");
  });
});
