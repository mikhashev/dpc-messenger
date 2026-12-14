import { describe, it, expect } from 'vitest';
import src from './FirewallEditor.svelte?raw';

// The editor has no mount harness, so this reads its source, as the guard tests
// do. The window keeps the stylesheet's box until the person pulls its corner;
// after that the remembered size comes back centred, and the tabs wrap so no tab
// is drawn outside the window.

function rule(selector: string): string {
  const start = src.indexOf(`${selector} {`);
  expect(start).toBeGreaterThan(0);
  const end = src.indexOf('}', start);
  expect(end).toBeGreaterThan(start);
  return src.slice(start, end);
}

describe('the Firewall window resizes and its tabs wrap', () => {
  it('lets the tab row run onto a second line', () => {
    expect(rule('.tabs')).toContain('flex-wrap: wrap');
  });

  it('keeps each tab the width of its label', () => {
    expect(rule('.tab')).toContain('flex: 1 1 auto');
    expect(rule('.tab')).toContain('white-space: nowrap');
  });

  it('anchors the handle to the modal and places a sized box on the overlay', () => {
    expect(rule('.modal')).toContain('position: relative');
    expect(rule('.modal.sized')).toContain('position: absolute');
  });

  it('binds the modal and wires the corner handle to the resize gesture', () => {
    const modalAt = src.indexOf('class="modal"');
    expect(modalAt).toBeGreaterThan(0);
    const modal = src.slice(modalAt, src.indexOf('>', modalAt));
    expect(modal).toContain('bind:this={modalEl}');
    expect(modal).toContain('class:sized={box !== null}');

    const handleAt = src.indexOf('class="resize-handle"');
    expect(handleAt).toBeGreaterThan(0);
    const handle = src.slice(handleAt, src.indexOf('></div>', handleAt));
    expect(handle).toContain('on:pointerdown={beginResize}');
    expect(handle).toContain('on:pointermove={moveResize}');
    expect(handle).toContain('on:pointerup={endResize}');
  });

  it('takes its size through the shared window geometry', () => {
    expect(src).toContain('FIREWALL_WINDOW');
    expect(src).toContain('resizeRect(');
    expect(src).toContain('parseWindowState(');
    expect(src).toContain('saveWindowState(');
  });

  it('keeps every tab, to the last ones that hung outside the window', () => {
    expect(src.match(/class="tab"/g)?.length).toBe(13);
    const row = src.slice(src.indexOf('class="tabs"'), src.indexOf('<div class="modal-body"'));
    expect(row).toContain('Blocked');
    expect(row).toContain('Knowledge Extraction');
  });
});
